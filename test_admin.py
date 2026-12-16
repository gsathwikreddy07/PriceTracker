import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup
from werkzeug.security import generate_password_hash

from products import parse_flipkart, parse_product
from test_phase1 import OFFER


LISTING = """<script type="application/ld+json">
[{"@type":"Product","name":"Sample","offers":{"priceCurrency":"INR","price":499,"availability":"InStock"}}]
</script>"""


class AdminTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with patch.dict(os.environ, MYSQL_DATABASE="", GMAIL_ADDRESS=""), patch(
                "flask.Flask.auto_find_instance_path", return_value=folder.name):
            spec = importlib.util.spec_from_file_location("admin_test", Path(__file__).with_name("reg.py"))
            self.app = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.app)
        self.app.app.testing = True
        self.app.query("INSERT INTO user(username,password,email) VALUES(?,?,?)",
                       ("tester",generate_password_hash("example-password"),"tester@example.org"))
        self.user = self.app.app.test_client()
        self.admin = self.app.app.test_client()
        with patch.dict(os.environ, ADMIN_PASSWORD="test-admin"):
            result = self.post(self.admin, "/login", username="admin", role="admin", password="test-admin")
            self.assertEqual(result.location, "/admin_dashboard")
        self.user.get("/index?listing=https://www.amazon.in/dp/B008IFXQFU", follow_redirects=True)
        result = self.post(self.user, "/login", username="tester", role="user", password="example-password")
        self.assertIn("listing=",result.location)
        self.assertIn(b"B008IFXQFU",self.user.get(result.location).data)

    def post(self, client, path, **fields):
        page = BeautifulSoup(client.get("/login").data, "html.parser")
        fields["csrf_token"] = page.select_one("[name=csrf_token]")["value"]
        return client.post(path,data=fields)

    def add(self, url, product):
        with patch.object(self.app, "fetch_product", return_value=product):
            result = self.post(self.user, "/add-to-tracking", product_url=url,target_price="450")
            self.assertEqual(result.status_code,200)

    def test_admin(self):
        self.assertEqual(self.user.get("/admin_dashboard").status_code,302)
        self.assertEqual(self.post(self.user,"/admin_dashboard",action="suspend",username="tester").status_code,302)
        self.assertEqual(self.admin.post("/admin_dashboard",data={"action":"restore"}).status_code,400)
        self.add("https://www.flipkart.com/test/p/itm123",parse_flipkart(LISTING))
        self.assertIn(b"Sample", self.admin.get("/admin_dashboard").data)
        self.post(self.admin,"/admin_dashboard",action="suspend",username="tester")
        self.assertEqual(self.user.get("/index").location,"/login")
        self.assertEqual(self.post(self.user,"/login",username="tester",role="user",password="example-password").status_code,401)
        with patch.object(self.app,"fetch_product") as fetch:
            self.app.periodic_scrape()
            fetch.assert_not_called()
        self.post(self.admin,"/admin_dashboard",action="restore",username="tester")
        with patch.object(self.app,"fetch_product",side_effect=ValueError("Unavailable page")):
            self.app.periodic_scrape()
        self.assertIn(b"Retry",self.admin.get("/admin_dashboard").data)
        with patch.object(self.app,"fetch_product",return_value=parse_flipkart(LISTING)):
            self.post(self.admin,"/admin_dashboard",action="retry",key="flipkart.com/itm123")
        self.assertIn(b"Recovered",self.admin.get("/admin_dashboard").data)
        self.assertEqual(self.post(self.admin,"/admin_dashboard",action="retry",key="bogus").status_code,404)

    def test_comparison_and_prediction(self):
        self.add("https://www.flipkart.com/test/p/itm123",parse_flipkart(LISTING))
        self.add("https://amazon.in/dp/B008IFXQFU",parse_product(OFFER.replace("$","₹"),"INR"))
        url = "/compare?product=flipkart.com/itm123&product=amazon.in/B008IFXQFU"
        page = BeautifulSoup(self.user.get(url).data, "html.parser")
        self.assertIn("Listing 2 is ₹369.01 cheaper", page.get_text())
        self.assertEqual([opt["value"] for opt in page.select("option[selected]")],
                         ["flipkart.com/itm123", "amazon.in/B008IFXQFU"])
        same = self.user.get("/compare?product=flipkart.com/itm123&product=flipkart.com/itm123")
        self.assertIn(b"Choose two different products", same.data)
        self.add("https://amazon.com/dp/B008IFXQFU",parse_product(OFFER,"USD"))
        self.assertIn(b"different currencies",self.user.get("/compare?product=amazon.com/B008IFXQFU&product=flipkart.com/itm123").data)
        self.assertIsNone(parse_flipkart(LISTING.replace("InStock","OutOfStock")).price)
        key = "flipkart.com/itm123"
        self.assertIsNone(self.app.forecast(key))
        for day in range(1,8):
            self.app.query("INSERT INTO price_history(product_key,checked_at,price) VALUES(?,?,?)",
                           (key,self.app.now_ms()-day*86400000,499+day))
        self.assertAlmostEqual(self.app.forecast(key)["price"],498)
        self.assertIn("₹498.00".encode(),self.user.get("/analysis?product="+key).data)
