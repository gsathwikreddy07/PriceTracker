from contextlib import closing
import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import patch

from bs4 import BeautifulSoup
from products import parse_product


OFFER = """
<span id="productTitle">Sample</span>
<div id="corePrice_feature_div">
  <span class="a-price"><span class="a-offscreen">$129.99</span></span>
  <span class="a-text-price"><span class="a-offscreen">$65</span></span>
</div>
<div id="corePriceDisplay_desktop_feature_div">
  <span class="apex-basisprice-value"><span class="a-offscreen">$159.99</span></span>
</div>
"""


class TrackerTests(unittest.TestCase):
    def test_offers(self):
        product = parse_product(OFFER, "USD")
        self.assertEqual(product.price, Decimal("129.99"))
        self.assertEqual(product.list_price, Decimal("159.99"))
        with self.assertRaises(ValueError):
            parse_product(OFFER, "INR")
        unavailable = '<span id="productTitle">Sample</span><div id="availability">Currently unavailable</div>'
        self.assertIsNone(parse_product(unavailable, "USD").price)

    def test_upgrade_and_accounts(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, MYSQL_DATABASE="", GMAIL_ADDRESS=""), \
                patch("flask.Flask.auto_find_instance_path", return_value=folder):
            with closing(sqlite3.connect(folder + "/tracker.sqlite3")) as db, db:
                db.executescript("""
                    CREATE TABLE tracking (product_url TEXT,target_price REAL,email TEXT,created_at TEXT);
                    INSERT INTO tracking VALUES ('https://amazon.in/dp/B000000000', 100,'old@example.org','2025-01-01');
                    CREATE TABLE price_history (id INTEGER PRIMARY KEY,product_key TEXT,checked_at INTEGER,price REAL);
                    INSERT INTO price_history VALUES (1,'amazon.in/B000000000',1000,110);
                """)
            import importlib.util
            from pathlib import Path
            spec = importlib.util.spec_from_file_location("isolated_tracker", Path(__file__).with_name("reg.py"))
            tracker = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(tracker)
            tracker.initialize_products()
            self.assertEqual(tracker.query("SELECT price FROM price_history"), [(110,)])
            self.assertEqual(tracker.query("SELECT target_price FROM tracking"), [(100,)])
            self.assertEqual(tracker.session_secret(), tracker.app.secret_key)
            tracker.app.testing = True
            client = tracker.app.test_client()

            def token(path):
                page = BeautifulSoup(client.get(path).data, "html.parser")
                return page.select_one('input[name="csrf_token"]')["value"]

            self.assertEqual(client.get("/analysis").status_code, 302)
            self.assertEqual(client.post("/login").status_code, 400)
            for user in ("alpha", "beta"):
                email = user + "@example.org"
                signup = dict(csrf_token=token("/register"), username=user, email=email, pwd1="testing",
                              pwd2="testing", fname="A", lname="B")
                self.assertEqual(client.post("/register", data=signup).status_code, 302)
                login = dict(username=user, password="testing", role="user", remember="on", csrf_token=token("/login"))
                self.assertEqual(client.post("/login", data=login).location, "/index")
                self.assertNotIn(b"Sample", client.get("/analysis").data)
                with patch.object(tracker, "fetch_product", return_value=parse_product(OFFER, "USD")):
                    for target in ("99.99", "110.01"):
                        form = dict(csrf_token=token("/index"), product_url="https://www.amazon.com/dp/B012345678",
                                    target_price=target, email=email)
                        response = client.post("/add-to-tracking", data=form)
                        self.assertIn(b"$129.99", response.data)
                page = client.get("/analysis").data
                self.assertIn(b"$110.01", page)
                self.assertNotIn(b"$99.99", page)
                client.post("/logout", data=dict(csrf_token=token("/index")))
            self.assertEqual(tracker.query("SELECT COUNT(*) FROM tracking WHERE user_id IS NOT NULL"), [(2,)])
            self.assertEqual(tracker.query("SELECT COUNT(*) FROM products"), [(2,)])
            self.assertEqual(tracker.query("PRAGMA foreign_key_check"), [])

            def sign_in(user):
                login = dict(username=user, password="testing", role="user", csrf_token=token("/login"))
                self.assertEqual(client.post("/login", data=login).location, "/index")

            def change(action, key="amazon.com/B012345678", **data):
                return client.post("/product/" + action, data=dict(key=key, csrf_token=token("/index"), **data))

            sign_in("alpha")
            self.assertEqual(change("delete", key="amazon.in/B000000000").status_code, 404)
            self.assertEqual(change("edit", target_price="129.99").status_code, 302)
            self.assertIn(b"At target", client.get("/analysis").data)
            self.assertEqual(change("edit", target_price="-1").status_code, 400)
            self.assertEqual(change("edit", target_price="130.25").status_code, 302)
            self.assertIn(b"$130.25", client.get("/index").data)
            self.assertEqual(change("pause").status_code, 302)
            self.assertIn(b"Resume", client.get("/index").data)
            sign_in("beta")
            self.assertIn(b"$110.01", client.get("/index").data)
            self.assertNotIn(b"$130.25", client.get("/index").data)
            change("pause")
            with patch.object(tracker, "fetch_product", return_value=parse_product(OFFER, "USD")) as fetch:
                tracker.periodic_scrape()
                self.assertEqual(fetch.call_count, 1)  # Only the legacy listing is active.
                change("resume")
                tracker.periodic_scrape()
                self.assertEqual(fetch.call_count, 3)
                self.assertEqual(change("refresh").status_code, 302)
            with patch.object(tracker, "fetch_product", side_effect=ValueError("Missing offer")):
                change("refresh")
                self.assertIn(b"Missing offer", client.get("/activity").data)
            self.assertIn(b"$129.99", client.get("/index").data)
            self.assertEqual(client.get("/analysis?period=custom&start=invalid").status_code, 400)
            self.assertIn(b"USD,110.01", client.get("/analysis?period=1&csv=1").data)
            with closing(sqlite3.connect(tracker.database)) as db, db:
                db.executemany("INSERT INTO price_history(product_key,checked_at,price) VALUES(?,?,?)",
                               [("amazon.com/B012345678", tracker.now_ms()-i*10000, 90+i%20) for i in range(1520)])
            page = client.get("/analysis?period=7")
            self.assertIn(b"$90.00", page.data)
            self.assertIn(b"$129.99", page.data)
            self.assertEqual(change("delete").status_code, 302)
            self.assertNotIn(b"Sample", client.get("/index").data)
            self.assertEqual(change("refresh").status_code, 404)
            self.assertGreater(tracker.query("SELECT COUNT(*) FROM price_history")[0][0], 1500)
            profile = dict(fname="New", lname="Name", csrf_token=token("/profile"))
            self.assertEqual(client.post("/profile", data=profile).status_code, 302)
            self.assertIn(b'New', client.get("/profile").data)
            change_password = dict(action="password", current="testing", new="different1",
                                   confirm="different1", csrf_token=token("/profile"))
            self.assertEqual(client.post("/profile", data=change_password).location, "/login")
            self.assertEqual(client.get("/index").status_code, 302)
