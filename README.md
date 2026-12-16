# Price Tracker

Run these commands from the project directory on macOS or Linux.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python app.py
```

Open http://127.0.0.1:5001/ and register a user. For subsequent launches run only the last command. Set PORT to change the port.

SQLite creates instance/tracker.sqlite3 automatically. Set ADMIN_PASSWORD before launch to enable the local admin account with username admin. To use an existing MySQL installation instead, set MYSQL_DATABASE, MYSQL_HOST, MYSQL_USER and MYSQL_PASSWORD. The existing user, admin and tracking tables are required. The user password column must accommodate hashes (VARCHAR(255)).

Sign in to add products and view price history. Remember me keeps the signed session cookie across browser restarts. Flask uses SECRET_KEY if set, otherwise it creates instance/session.key. Keep this file private. Login requests are limited to ten failed attempts per minute per client IP in each server process. Legacy MySQL credentials are upgraded to hashes on successful login. Both user and admin password columns need VARCHAR(255).

Enter a full HTTPS Amazon India (INR), Flipkart (INR) or Amazon US (USD) product URL. Targets accept two decimal places. The tracker records the main offer, title, image, stock status and marked list price when present. It skips mismatched currencies and keeps past observations when an item is unavailable. Each successful price check adds a timestamped reading. Prices are checked on submission, server startup and every five minutes.

On startup the app creates the products table and associates existing targets and history by marketplace and ASIN. SQLite also adds foreign keys to products and links matching account targets to user IDs. Legacy guest records remain stored separately. MySQL requires CREATE, ALTER and INDEX privileges. Back up the database before upgrading.

Run the isolated regression tests with `.venv/bin/python -m unittest discover`.

Keep the app running for five-minute checks. Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD before launch for Gmail alerts. Each successful check strictly below the latest target can send an email.

## Using the tracker

- Open Products to add an Amazon or Flipkart link, edit a target, pause or resume scheduled checks, refresh manually, or remove your tracker. Search by title or ASIN and filter by status.
- Price history is shared per marketplace and ASIN. Pausing or deleting your tracker preserves past readings. Other active trackers can still add readings for that listing. Manual refresh works while paused.
- Activity shows scheduler status, recent checks and failures for your tracked products. The scheduler starts with python app.py. Run one scheduler process per database.
- History offers time ranges, period statistics, the target line and a CSV export with UTC timestamps. Custom dates use the server's local timezone. Large charts sample interval highs and lows, while exports include all readings. Recommendations compare recorded prices within the selected range.
- Profile lets you edit your name, change your password and choose a light or dark theme on this device.

The upgrade adds tracking.active and scrape_logs at startup. MySQL 8 or later is required for the long-range chart queries.

## Administration and deployment

For local SQLite run `.venv/bin/python -m flask --app app set-admin` in the project directory. Enter a password of at least 12 characters twice. Select Admin at sign-in and use username `admin`. An existing ADMIN_PASSWORD setting takes precedence. MySQL installations use their admin table.

Users can be suspended and restored from the Users tab. Suspended trackers keep their prior pause settings. Products lists each user's target separately. Failed checks shows up to 100 recent failures. Retry rechecks a tracked listing and records its new price when available. Checks that report out of stock count as successful requests.

The app runs Waitress on loopback, port 5001 by default. Use a single process so there is one scheduler. Keep the instance directory persistent and private, and back up SQLite before upgrades. For an HTTPS deployment, put a TLS reverse proxy in front of Waitress and configure a stable SECRET_KEY. Python 3.10+ is required.

## Comparison, forecasts and browser extension

Choose two tracked listings in Compare. Verify model, storage, condition and seller before acting on a price difference. Comparison requires successful available offers in the same currency. Flipkart prices depend on the listing's structured product data.

History estimates tomorrow's price with a linear fit to daily median observations over the last 30 days. It needs seven distinct days and a reading today or yesterday. The forecast uses all recent observations independently of the chart range.

For Chrome or Edge, open the browser's extensions page, enable Developer mode and choose Load unpacked. Select this project's extension directory. Open an Amazon India, Amazon US or Flipkart product and choose Price Tracker in the extensions menu. Set a target opens the local app at http://localhost:5001 with the product link filled in. Sign in if needed, then enter a price and submit. The extension reads the current tab only when invoked.
