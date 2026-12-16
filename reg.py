import tempfile
from statistics import linear_regression, median
import hashlib
import time
import os
import re
import secrets
import smtplib
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlsplit

import click
import mysql.connector
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from collections import deque
from threading import Lock
from products import fetch_product, symbol
from flask import Flask, url_for, Response, abort, flash, redirect, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__, static_folder="templates/static")


def session_secret():
    if os.getenv("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    folder = Path(app.instance_path)
    folder.mkdir(exist_ok=True)
    key = folder / "session.key"
    if not key.exists():
        with tempfile.NamedTemporaryFile(dir=folder) as temp:
            temp.write(secrets.token_bytes(32))
            temp.flush()
            try:
                os.link(temp.name, key)
            except FileExistsError:
                pass
    return key.read_bytes()


app.secret_key = session_secret()
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True)
app.jinja_env.globals.update(symbol=symbol)
login_attempts = {}
login_lock = Lock()


@app.context_processor
def form_token():
    return {"csrf_token": session.setdefault("csrf", secrets.token_hex(32))}


@app.before_request
def protect_routes():
    if request.endpoint in {"index", "analysis", "add_to_tracking", "manage", "profile", "activity", "compare"}:
        if ("username" not in session or not query("SELECT 1 FROM user WHERE username=?", (session["username"],))
                or query("SELECT 1 FROM suspended WHERE owner_key=?", (current_owner(),))):
            session.clear()
            return redirect(url_for("login", listing=request.args.get("listing")))
    if request.method == "POST":
        token = session.get("csrf")
        if not token or not secrets.compare_digest(token.encode(), request.form.get("csrf_token", "").encode()):
            return render_template("error.html", message="Form expired. Reload the page and try again."), 400



database = Path(app.instance_path) / "tracker.sqlite3"
mysql_db = os.getenv("MYSQL_DATABASE")
sender = os.getenv("GMAIL_ADDRESS")
password = os.getenv("GMAIL_APP_PASSWORD")


def connect():
    if mysql_db:
        return mysql.connector.connect(
            host=os.getenv("MYSQL_HOST", "localhost"), database=mysql_db,
            user=os.getenv("MYSQL_USER", "root"), password=os.getenv("MYSQL_PASSWORD", "")
        )
    database.parent.mkdir(exist_ok=True)
    db = sqlite3.connect(database)
    db.execute("PRAGMA foreign_keys=ON")
    return db


def initialize_sqlite():
    with closing(connect()) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS local_admin (
            id INTEGER PRIMARY KEY CHECK (id=1), password_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user (
            id INTEGER PRIMARY KEY, fname TEXT, lname TEXT,
            username TEXT UNIQUE, email TEXT UNIQUE, password TEXT
        );
        CREATE TABLE IF NOT EXISTS tracking (
            product_url TEXT, target_price REAL, email TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)


def initialize_history():
    identity = "BIGINT PRIMARY KEY AUTO_INCREMENT" if mysql_db else "INTEGER PRIMARY KEY"
    query(f"""CREATE TABLE IF NOT EXISTS price_history (
        id {identity}, product_key VARCHAR(64) NOT NULL,
        checked_at BIGINT NOT NULL, price DECIMAL(14,2) NOT NULL
    )""")
    if not mysql_db:
        query("CREATE INDEX IF NOT EXISTS history_lookup ON price_history(product_key, checked_at)")


def product_key(url):
    parts = urlsplit(url)
    if parts.hostname in {"flipkart.com","www.flipkart.com"}:
        item = re.search(r"/p/(itm[a-z0-9]+)(?:/|$)", parts.path, re.I)
        if item:
            return "flipkart.com/" + item[1].lower()
        from urllib.parse import parse_qs
        pid = parse_qs(parts.query).get("pid", [""])[0]
        if re.fullmatch("[a-zA-Z0-9]{6,32}", pid):
            return "flipkart.com/" + pid.upper()
    match = re.search(r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?:/|$)", parts.path, re.I)
    if match and parts.hostname:
        return parts.hostname.removeprefix("www.") + "/" + match[1].upper()
    return hashlib.sha256(url.encode()).hexdigest()


def record_price(cursor, key, price):
    sql = "INSERT INTO price_history (product_key,checked_at,price) VALUES (?,?,?)"
    cursor.execute(sql.replace("?", "%s") if mysql_db else sql, (key, time.time_ns() // 1000000, str(price)))


def query(sql, params=()):
    with closing(connect()) as db, closing(db.cursor()) as cursor:
        if mysql_db:
            sql = sql.replace("?", "%s")
        cursor.execute(sql, params)
        if cursor.description:
            return cursor.fetchall()
        db.commit()


def save_target(cursor, owner, key, url, target, email, created=None):
    sql = """INSERT INTO tracking (owner_key,product_key,product_url,target_price,email,created_at)
             VALUES (?,?,?,?,?,COALESCE(?, CURRENT_TIMESTAMP))"""
    if mysql_db:
        sql += """ ON DUPLICATE KEY UPDATE product_url=VALUES(product_url),
                   target_price=VALUES(target_price), email=VALUES(email), created_at=VALUES(created_at)"""
    else:
        sql += """ ON CONFLICT(owner_key,product_key) DO UPDATE SET product_url=excluded.product_url,
                   target_price=excluded.target_price, email=excluded.email, created_at=excluded.created_at"""
    execute(cursor, sql, (owner, key, url, target, email, created))


def initialize_targets():
    if not mysql_db and query("PRAGMA foreign_key_list(tracking)"):
        return
    with closing(connect()) as db, closing(db.cursor()) as cursor:
        if not mysql_db:
            cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("SELECT * FROM tracking LIMIT 0")
        columns = {col[0] for col in cursor.description}
        cursor.fetchall()
        for name in ("owner_key", "product_key"):
            if name not in columns:
                cursor.execute(f"ALTER TABLE tracking ADD COLUMN {name} VARCHAR(64)")
        if mysql_db:
            cursor.execute("SHOW INDEX FROM tracking WHERE Key_name='one_target'")
            if not cursor.fetchall():
                cursor.execute("CREATE UNIQUE INDEX one_target ON tracking(owner_key, product_key)")
        else:
            cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_target ON tracking(owner_key, product_key)")
        order = "created_at"
        if not mysql_db:
            order += ", rowid"
        elif "id" in columns:
            order += ", id"
        cursor.execute(f"""SELECT product_url,target_price,email,created_at FROM tracking
                           WHERE owner_key IS NULL ORDER BY {order}""")
        legacy = cursor.fetchall()
        if legacy:
            cursor.execute("SELECT email,username FROM user")
            accounts = {email.strip().lower(): account_key(username) for email, username in cursor.fetchall()}
            cursor.execute("DELETE FROM tracking WHERE owner_key IS NULL")
            for url, target, email, created in legacy:
                owner = accounts.get(email.strip().lower(), guest_key(email))
                save_target(cursor, owner, product_key(url), url, target, email, created)
        db.commit()


def account_key(username):
    return hashlib.sha256(("account:" + username).encode()).hexdigest()


def guest_key(email):
    return hashlib.sha256(("guest:" + email.strip().lower()).encode()).hexdigest()


def current_owner():
    return account_key(session["username"])


def execute(cursor, sql, params=()):
    cursor.execute(sql.replace("?", "%s") if mysql_db else sql, params)


def ensure_product(cursor, key, url):
    marketplace, _, asin = key.partition("/")
    if marketplace == "flipkart.com":
        asin = None
    elif not asin:
        marketplace = urlsplit(url).hostname or "unknown"
    sql = """INSERT INTO products(product_key,marketplace,asin,source_url,currency)
             VALUES(?,?,?,?,?)"""
    sql += " ON DUPLICATE KEY UPDATE product_key=product_key" if mysql_db else " ON CONFLICT DO NOTHING"
    execute(cursor, sql, (key, marketplace, asin or None, url,
                          "USD" if marketplace.endswith(".com") else "INR"))


def initialize_products():
    query("""CREATE TABLE IF NOT EXISTS products (
        product_key VARCHAR(64) PRIMARY KEY, marketplace VARCHAR(255), asin VARCHAR(10),
        source_url TEXT, currency CHAR(3) NOT NULL, title TEXT, image_url TEXT,
        current_price DECIMAL(14,2), list_price DECIMAL(14,2), availability TEXT,
        last_checked BIGINT, UNIQUE(marketplace,asin)
    )""")
    with closing(connect()) as db, closing(db.cursor()) as cursor:
        if not mysql_db:
            cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("""SELECT t.product_key, MIN(t.product_url) FROM tracking t
                          LEFT JOIN products p ON p.product_key=t.product_key
                          WHERE p.product_key IS NULL GROUP BY t.product_key""")
        for key, url in cursor.fetchall():
            ensure_product(cursor, key, url)
        cursor.execute("""SELECT DISTINCT h.product_key FROM price_history h
                          LEFT JOIN products p ON p.product_key=h.product_key WHERE p.product_key IS NULL""")
        for (key,) in cursor.fetchall():
            ensure_product(cursor, key, "")
        if not mysql_db and not cursor.execute("PRAGMA foreign_key_list(tracking)").fetchall():
            cursor.execute("""CREATE TABLE targets_new (
                user_id INTEGER REFERENCES user(id),
                owner_key VARCHAR(64) NOT NULL, product_key VARCHAR(64) NOT NULL REFERENCES products(product_key),
                product_url TEXT NOT NULL, target_price DECIMAL(14,2) NOT NULL CHECK(target_price>0),
                email TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(owner_key,product_key))""")
            cursor.execute("""INSERT INTO targets_new SELECT NULL,owner_key,product_key,product_url,
                           target_price,email,created_at FROM tracking""")
            cursor.execute("SELECT id,username FROM user")
            for user_id, username in cursor.fetchall():
                cursor.execute("UPDATE targets_new SET user_id=? WHERE owner_key=?", (user_id, account_key(username)))
            cursor.execute("DROP TABLE tracking")
            cursor.execute("ALTER TABLE targets_new RENAME TO tracking")
            cursor.execute("""CREATE TABLE readings_new (
                id INTEGER PRIMARY KEY, product_key VARCHAR(64) NOT NULL REFERENCES products(product_key),
                checked_at BIGINT NOT NULL, price DECIMAL(14,2) NOT NULL)""")
            cursor.execute("INSERT INTO readings_new SELECT id,product_key,checked_at,price FROM price_history")
            cursor.execute("DROP TABLE price_history")
            cursor.execute("ALTER TABLE readings_new RENAME TO price_history")
            cursor.execute("CREATE INDEX history_lookup ON price_history(product_key,checked_at)")
        db.commit()


def store_product(cursor, key, url, product):
    ensure_product(cursor, key, url)
    execute(cursor, """UPDATE products SET title=?, image_url=?, currency=?, current_price=?,
            list_price=?, availability=?, last_checked=?, source_url=? WHERE product_key=?""",
            (product.title, product.image, product.currency, str(product.price) if product.price else None,
             str(product.list_price) if product.list_price else None, product.availability,
             time.time_ns() // 1000000, url, key))
    if product.price:
        record_price(cursor, key, product.price)


def check_login(table, username, supplied):
    rows = query(f"SELECT password, username FROM {table} WHERE username=?", (username,))
    if not rows or not supplied:
        return None
    stored, name = rows[0]
    if stored.startswith(("scrypt:", "pbkdf2:")):
        return name if check_password_hash(stored, supplied) else None
    if mysql_db and secrets.compare_digest(stored.encode(), supplied.encode()):
        query(f"UPDATE {table} SET password=? WHERE username=? AND password=?",
              (generate_password_hash(supplied), name, stored))
        return name


@app.cli.command("set-admin")
@click.password_option(confirmation_prompt=True)
def set_admin(password):
    """Set the local SQLite administrator password without exposing it in shell history."""
    if mysql_db or os.getenv("ADMIN_PASSWORD"):
        raise click.ClickException("This installation uses MySQL or ADMIN_PASSWORD. Configure that source instead.")
    if len(password) < 12:
        raise click.ClickException("Use at least 12 characters.")
    query("INSERT INTO local_admin (id, password_hash) VALUES (1,?) "
          "ON CONFLICT(id) DO UPDATE SET password_hash=excluded.password_hash",
          (generate_password_hash(password),))
    click.echo("Use the Admin account type and username admin.")


@app.route("/")
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.path == "/" and request.method == "GET" and session.get("username"):
        return redirect("/index")
    if request.method == "GET":
        if request.args.get("listing"):
            session["listing"] = request.args["listing"][:1500]
        return render_template("login.html")
    address = request.remote_addr
    with login_lock:
        now = time.monotonic()
        attempts = login_attempts.setdefault(address, deque())
        while attempts and attempts[0] <= now - 60:
            attempts.popleft()
        if len(attempts) >= 10:
            return render_template("error.html", message="Too many attempts. Try again in one minute."), 429
        attempts.append(now)
    username = request.form["username"]
    supplied = request.form["password"]
    admin = request.form["role"] == "admin"
    if admin and not mysql_db:
        configured = os.getenv("ADMIN_PASSWORD", "")
        if configured:
            valid = username == "admin" and secrets.compare_digest(supplied.encode(), configured.encode())
        else:
            rows = query("SELECT password_hash FROM local_admin WHERE id=1")
            valid = username == "admin" and rows and check_password_hash(rows[0][0], supplied)
    else:
        valid = check_login("admin" if admin else "user", username, supplied)
    if valid and not admin and query("SELECT 1 FROM suspended WHERE owner_key=?", (account_key(valid),)):
        valid = None
    if valid:
        with login_lock:
            login_attempts.pop(address, None)
        listing = session.get("listing")
        session.clear()
        session.permanent = "remember" in request.form
        if admin:
            session["admin"] = True
            return redirect("/admin_dashboard")
        session["username"] = valid
        return redirect(url_for("index", listing=listing) if listing else "/index")
    return render_template("error.html", message="Invalid username or password."), 401


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "GET":
        return render_template("Registration.html")
    form = request.form
    if not all(form[field].strip() for field in ("fname", "lname", "username")) or not re.fullmatch(
            r"[^@\s]+@[^@\s]+\.[^@\s]+", form["email"].strip()):
        return render_template("error.html", message="Enter a name, username and valid email address."), 400
    if not form["pwd1"] or form["pwd1"] != form["pwd2"]:
        return render_template("error.html", message="Enter matching passwords."), 400
    try:
        query("INSERT INTO user (fname,lname,username,email,password) VALUES (?,?,?,?,?)",
              (form["fname"], form["lname"], form["username"].strip(), form["email"].strip().lower(),
               generate_password_hash(form["pwd1"])))
    except (sqlite3.IntegrityError, mysql.connector.IntegrityError):
        return render_template("error.html", message="Username or email already registered."), 409
    return redirect("/login")


@app.route("/admin_dashboard", methods=["GET", "POST"])
def admin_dashboard():
    if not session.get("admin"):
        if session.get("username"):
            flash("Administrator access is required.")
            return redirect("/index")
        return redirect("/login")
    if request.method == "POST":
        action = request.form.get("action")
        if action == "retry":
            key = request.form["key"]
            rows = query("""SELECT source_url FROM products WHERE product_key=?
                          AND EXISTS (SELECT 1 FROM tracking WHERE product_key=?)""", (key, key))
            if not rows:
                abort(404)
            success = refresh(key, rows[0][0], "Admin")
            flash("Listing refreshed." if success else "Check failed again. See the latest result.")
        elif action in ("suspend", "restore"):
            name = request.form["username"]
            if not query("SELECT 1 FROM user WHERE username=?", (name,)):
                abort(404)
            owner = account_key(name)
            if action == "suspend":
                insert = "INSERT IGNORE" if mysql_db else "INSERT OR IGNORE"
                query(insert + " INTO suspended(owner_key) VALUES(?)", (owner,))
                flash("Account suspended. Scheduled tracking stopped for this user.")
            else:
                query("DELETE FROM suspended WHERE owner_key=?", (owner,))
                flash("Account restored.")
        else:
            abort(400)
        return redirect("/admin_dashboard")

    blocked = {row[0] for row in query("SELECT owner_key FROM suspended")}
    users = {}
    for first, last, username, email in query("SELECT fname,lname,username,email FROM user ORDER BY username"):
        owner = account_key(username)
        users[owner] = dict(name=f"{first} {last}", username=username, email=email,
                            blocked=owner in blocked, total=0)
    trackers = []
    active = 0
    rows = query("""SELECT t.owner_key,t.product_key,t.active,t.target_price,p.title,p.currency,
                    p.current_price,p.availability,p.last_checked FROM tracking t JOIN products p
                    ON p.product_key=t.product_key ORDER BY t.created_at DESC""")
    for owner, key, enabled, target, title, currency, price, stock, checked in rows:
        person = users.get(owner)
        if person:
            person["total"] += 1
        state = "Suspended" if owner in blocked else "Active" if enabled else "Paused"
        active += state == "Active"
        trackers.append(dict(user=person["username"] if person else "Legacy guest", key=key,
                             state=state, target=target, title=title or key, currency=currency,
                             price=price, stock=stock, checked=checked))
    success, failed = query("""SELECT COUNT(CASE WHEN result IN ('Available','Out of stock') THEN 1 END),
                               COUNT(CASE WHEN result NOT IN ('Available','Out of stock') THEN 1 END)
                               FROM scrape_logs WHERE checked_at>=?""", (now_ms()-86400000,))[0]
    failures = query("""SELECT l.checked_at,l.product_key,p.title,l.result,l.source,
                     EXISTS(SELECT 1 FROM tracking t WHERE t.product_key=l.product_key),
                     (SELECT result FROM scrape_logs n WHERE n.product_key=l.product_key ORDER BY id DESC LIMIT 1)
                     FROM scrape_logs l LEFT JOIN products p ON p.product_key=l.product_key
                     WHERE l.result NOT IN ('Available','Out of stock') ORDER BY l.id DESC LIMIT 100""")
    if mysql_db:
        size = query("SELECT SUM(data_length+index_length) FROM information_schema.tables WHERE table_schema=DATABASE()")[0][0]
    else:
        size = database.stat().st_size
    job = scheduler.get_job("prices") if scheduler.running else None
    upcoming = job.next_run_time.timestamp()*1000 if job and job.next_run_time else None
    return render_template("admin_dashboard.html", users=users.values(), trackers=trackers, active=active,
                           paused=sum(p["state"] == "Paused" for p in trackers),
                           suspended=sum(p["state"] == "Suspended" for p in trackers),
                           unique=len({row[1] for row in rows}),
                           size=round(float(size or 0)/1024, 1), success=success, failed=failed,
                           failures=failures, last=last_run, upcoming=upcoming)


@app.get("/compare")
def compare():
    items = tracked_products()
    keys = request.args.getlist("product")[:2]
    owned = {item["product_key"]: item for item in items}
    if not keys:
        keys = list(owned)[:2]
    choices = [owned.get(key) for key in keys]
    selected = [owned[key] for key in dict.fromkeys(keys) if key in owned]
    difference = cheaper = None
    if len(selected) == 2 and selected[0]["currency"] == selected[1]["currency"]:
        if all(p["current_price"] and p["result"] == "Available" for p in selected):
            delta = selected[0]["current_price"] - selected[1]["current_price"]
            difference = abs(delta)
            cheaper = 1 if delta < 0 else 2
    return render_template("compare.html", items=items, choices=choices, selected=selected,
                           difference=difference, cheaper=cheaper)


def forecast(key):
    # Daily medians limit the influence of repeated manual refreshes and price spikes.
    today = datetime.now().date()
    start = datetime.combine(today-timedelta(days=29), datetime.min.time())
    days = {}
    for ts, price in query("""SELECT checked_at,price FROM price_history
                              WHERE product_key=? AND checked_at>=? ORDER BY checked_at""",
                           (key, int(start.timestamp()*1000))):
        day = datetime.fromtimestamp(ts/1000).date()
        days.setdefault(day, []).append(float(price))
    if len(days) < 7 or max(days) < today-timedelta(days=1):
        return None
    dates = [(day-start.date()).days for day in days]
    values = [median(prices) for prices in days.values()]
    line = linear_regression(dates, values)
    estimate = line.intercept + line.slope * 30
    if estimate <= 0:
        return None
    return dict(price=estimate, days=len(days))


def alert(url, target, email, price):
    if not sender or not password or price >= float(target):
        return
    message = EmailMessage()
    message["From"] = sender
    message["To"] = email
    message["Subject"] = "Price drop alert"
    message.set_content(f"{url} is now ₹{price}, below your target of ₹{target}.")
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=10) as server:
            server.starttls()
            server.login(sender, password)
            server.send_message(message)
    except OSError:
        app.logger.exception("Email delivery failed")


@app.post("/add-to-tracking")
def add_to_tracking():
    url = request.form["product_url"].strip()
    email = request.form.get("email", "").strip() or query("SELECT email FROM user WHERE username=?", (session["username"],))[0][0]
    target = target_price()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return render_template("error.html", message="Enter a valid email address."), 400
    if target is None:
        return render_template("error.html", message="Enter a positive target price."), 400
    try:
        key = product_key(url)
    except ValueError:
        return render_template("error.html", message="Invalid URL."), 400
    product = read_listing(key, url, "Added")
    if not product:
        return render_template("error.html", message="Check the full Amazon or Flipkart product URL or try again later."), 422
    with closing(connect()) as db, closing(db.cursor()) as cursor:
        store_product(cursor, key, url, product)
        log_check(cursor, key, "Available" if product.price else "Out of stock", "Added")
        owner = current_owner()
        save_target(cursor, owner, key, url, target, email)
        if not mysql_db:
            cursor.execute("""UPDATE tracking SET user_id=(SELECT id FROM user WHERE username=?)
                              WHERE owner_key=? AND product_key=?""", (session["username"], owner, key))
        db.commit()
    session["selected_alert"] = [key, target]
    if product.price:
        alert(url, target, email, float(product.price))
    return render_template("price_display.html", product=product, target_price=target,
                           alerts_enabled=bool(sender and password))


scheduler = BackgroundScheduler()
last_run = None


def initialize_monitor():
    query("CREATE TABLE IF NOT EXISTS suspended (owner_key VARCHAR(64) PRIMARY KEY)")
    with closing(connect()) as db, closing(db.cursor()) as cursor:
        cursor.execute("SELECT * FROM tracking LIMIT 0")
        columns = {field[0] for field in cursor.description}
        cursor.fetchall()
        if "active" not in columns:
            cursor.execute("ALTER TABLE tracking ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        db.commit()
    identity = "BIGINT PRIMARY KEY AUTO_INCREMENT" if mysql_db else "INTEGER PRIMARY KEY"
    query(f"""CREATE TABLE IF NOT EXISTS scrape_logs (
        id {identity}, product_key VARCHAR(64), checked_at BIGINT,
        result VARCHAR(120), source VARCHAR(16))""")
    if not mysql_db:
        query("CREATE INDEX IF NOT EXISTS log_lookup ON scrape_logs(product_key,id)")


def now_ms():
    return time.time_ns() // 1000000


@app.template_filter("stamp")
def stamp(value):
    return datetime.fromtimestamp(value / 1000).strftime("%d %b, %H:%M") if value else "—"


@app.template_filter("money")
def money(value, currency):
    return f"{symbol(currency)}{value:,.2f}" if value is not None else "—"


def tracked_products():
    with closing(connect()) as db, closing(db.cursor()) as cursor:
        execute(cursor, """SELECT p.*,t.active,t.target_price,
            (SELECT MIN(price) FROM price_history h WHERE h.product_key=p.product_key) AS low,
            (SELECT price FROM price_history h WHERE h.product_key=p.product_key
             ORDER BY checked_at DESC,id DESC LIMIT 1 OFFSET 1) AS previous,
            (SELECT result FROM scrape_logs l WHERE l.product_key=p.product_key
             ORDER BY id DESC LIMIT 1) AS result
            FROM tracking t JOIN products p ON p.product_key=t.product_key
            WHERE t.owner_key=? ORDER BY t.created_at DESC""", (current_owner(),))
        names = [field[0] for field in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]


@app.route("/index")
def index():
    return render_template("index.html", items=tracked_products())


def log_check(cursor, key, result, source):
    execute(cursor, "INSERT INTO scrape_logs(product_key,checked_at,result,source) VALUES(?,?,?,?)",
            (key, now_ms(), result, source))


def read_listing(key, url, source):
    try:
        return fetch_product(url)
    except (ValueError, requests.RequestException) as error:
        reason = str(error)[:110] if isinstance(error, ValueError) else "Store request failed"
        if isinstance(error, requests.HTTPError):
            reason = f"Store HTTP {error.response.status_code}"
        with closing(connect()) as db, closing(db.cursor()) as cursor:
            log_check(cursor, key, reason, source)
            db.commit()
        return None


def refresh(key, url, source):
    product = read_listing(key, url, source)
    if product is None:
        return False
    with closing(connect()) as db, closing(db.cursor()) as cursor:
        store_product(cursor, key, url, product)
        log_check(cursor, key, "Available" if product.price else "Out of stock", source)
        db.commit()
    if product.price and source == "Scheduled":
        for target, email in query("SELECT target_price,email FROM tracking WHERE product_key=? AND active=1 AND owner_key NOT IN (SELECT owner_key FROM suspended)", (key,)):
            alert(url, target, email, float(product.price))
    return True


def periodic_scrape():
    global last_run
    last_run = now_ms()
    for key, url in query("""SELECT product_key,source_url FROM products
            WHERE product_key IN (SELECT product_key FROM tracking WHERE active=1 AND owner_key NOT IN (SELECT owner_key FROM suspended))"""):
        try:
            refresh(key, url, "Scheduled")
        except Exception:
            app.logger.exception("Scheduled check failed for %s", key)


def target_price():
    value = request.form.get("target_price", type=float)
    if value and 0 < value < 10**12 and round(value, 2) == value:
        return value


@app.post("/product/<action>")
def manage(action):
    key = request.form["key"]
    params = (current_owner(), key)
    where = " WHERE owner_key=? AND product_key=?"
    owned = query("SELECT product_url FROM tracking" + where, params)
    if not owned:
        abort(404)
    if action == "delete":
        query("DELETE FROM tracking" + where, params)
        flash("Product removed from your tracker.")
    elif action in ("pause", "resume"):
        query("UPDATE tracking SET active=?" + where, (int(action == "resume"), *params))
        flash("Tracking paused." if action == "pause" else "Tracking resumed.")
    elif action == "edit":
        target = target_price()
        if not target:
            return render_template("error.html", message="Enter a positive target with up to two decimals."), 400
        query("UPDATE tracking SET target_price=?" + where, (target, *params))
        flash("Target updated.")
    elif action == "refresh":
        ok = refresh(key, owned[0][0], "Manual")
        flash("Product refreshed." if ok else "Refresh failed. See Activity for details.")
    else:
        abort(404)
    return redirect("/index")


@app.get("/activity")
def activity():
    events = query("""SELECT p.title,l.checked_at,l.result,l.source FROM scrape_logs l
        JOIN products p ON p.product_key=l.product_key JOIN tracking t ON t.product_key=l.product_key
        WHERE t.owner_key=? ORDER BY l.id DESC LIMIT 100""", (current_owner(),))
    job = scheduler.get_job("prices") if scheduler.running else None
    upcoming = job.next_run_time.timestamp() * 1000 if job and job.next_run_time else None
    return render_template("activity.html", events=events, last=last_run, upcoming=upcoming)


@app.route("/profile", methods=["GET", "POST"])
def profile():
    user = session["username"]
    if request.method == "POST":
        form = request.form
        if form.get("action") == "password":
            if not check_login("user", user, form["current"]) or len(form["new"]) < 8 or form["new"] != form["confirm"]:
                flash("Check your current password and enter matching new passwords of at least 8 characters.")
            else:
                query("UPDATE user SET password=? WHERE username=?", (generate_password_hash(form["new"]), user))
                session.clear()
                flash("Password changed. Sign in again.")
                return redirect("/login")
        else:
            first, last = form["fname"].strip(), form["lname"].strip()
            if first and last:
                query("UPDATE user SET fname=?, lname=? WHERE username=?", (first, last, user))
                flash("Profile updated.")
            else:
                flash("Enter both names.")
        return redirect("/profile")
    person = query("SELECT fname,lname,email FROM user WHERE username=?", (user,))[0]
    return render_template("profile.html", person=person)


@app.route("/analysis", methods=["GET", "POST"])
def analysis():
    items = tracked_products()
    fallback = session.get("selected_alert", [None])[0]
    key = request.args.get("product", fallback)
    item = next((p for p in items if p["product_key"] == key), items[0] if items else None)
    if not item:
        return render_template("analysis.html", items=[])
    period = request.args.get("period", "all")
    end = now_ms() + 1
    start = 0
    if period in ("1", "7", "30"):
        start = end - int(period) * 86400000
    elif period == "custom":
        try:
            start = int(datetime.strptime(request.args["start"], "%Y-%m-%d").timestamp()*1000)
            end = int((datetime.strptime(request.args["end"], "%Y-%m-%d") + timedelta(days=1)).timestamp()*1000)
            if start >= end:
                raise ValueError
        except (KeyError, ValueError, OverflowError, OSError):
            return render_template("error.html", message="Choose a valid start and end date."), 400
    params = (item["product_key"], start, end)
    clause = " FROM price_history WHERE product_key=? AND checked_at>=? AND checked_at<?"
    low, high, avg, count = query("SELECT MIN(price),MAX(price),AVG(price),COUNT(*)" + clause, params)[0]
    if request.args.get("csv"):
        rows = query("SELECT checked_at,price" + clause + " ORDER BY checked_at,id", params)
        lines = ["Time (UTC),Price,Currency,Target"]
        for ts, price in rows:
            date = datetime.fromtimestamp(ts/1000, timezone.utc).isoformat()
            lines.append(f"{date},{price},{item['currency']},{item['target_price']}")
        return Response("\n".join(lines), mimetype="text/csv", headers={"Content-Disposition":"attachment; filename=prices.csv"})
    # Keep exact extrema in every bucket for long time ranges.
    if count > 1500:
        first, final = query("SELECT MIN(checked_at),MAX(checked_at)" + clause, params)[0]
        width = max(1, (final-first)//600)
        rows = query("""SELECT checked_at,price FROM (SELECT checked_at,price,
            ROW_NUMBER() OVER (PARTITION BY FLOOR((checked_at-?)/?) ORDER BY price,id) AS lo,
            ROW_NUMBER() OVER (PARTITION BY FLOOR((checked_at-?)/?) ORDER BY price DESC,id DESC) AS hi"""
            + clause + ") AS samples WHERE lo=1 OR hi=1 ORDER BY checked_at", (first,width,first,width,*params))
    else:
        rows = query("SELECT checked_at,price" + clause + " ORDER BY checked_at,id", params)
    recent_rows = rows[-50:]
    if count > 1500:
        recent_rows = query("SELECT checked_at,price" + clause + " ORDER BY checked_at DESC,id DESC LIMIT 50", params)[::-1]
        first_row = query("SELECT checked_at,price" + clause + " ORDER BY checked_at,id LIMIT 1", params)[0]
        rows = [first_row] + rows + [recent_rows[-1]]
    recent = [dict(x=int(ts), y=float(value)) for ts,value in recent_rows]
    readings = [dict(x=int(ts), y=float(value)) for ts,value in rows]
    advice = "Collecting data"
    if readings:
        latest = readings[-1]["y"]
        target = float(item["target_price"])
        if not item["current_price"]:
            advice = "Unavailable now · check again later"
        elif item["result"] and item["result"] != "Available":
            advice = "Refresh before buying"
        elif latest == target:
            advice = "At target"
        elif latest < target:
            advice = "Below target · consider buying"
        elif count > 1 and latest == float(low) and low != high:
            advice = "Period low · compare against your target"
        elif latest <= target * 1.05:
            advice = "Within 5% of target"
        elif latest > float(avg):
            advice = "Above average · consider waiting"
        elif count > 1:
            advice = "Above target"
    return render_template("analysis.html", items=items, item=item, period=period, readings=readings,
                           low=low, high=high, avg=avg, count=count, advice=advice, recent=recent, prediction=forecast(item["product_key"]))


if not mysql_db:
    initialize_sqlite()
initialize_history()
initialize_targets()
initialize_products()
initialize_monitor()


def run():
    scheduler.add_job(periodic_scrape, "interval", minutes=5, id="prices", coalesce=True, max_instances=1, next_run_time=datetime.now())
    scheduler.start()
    from waitress import serve
    try:
        serve(app, host="127.0.0.1", port=int(os.getenv("PORT", "5001")))
    finally:
        scheduler.shutdown()


if __name__ == "__main__":
    run()
