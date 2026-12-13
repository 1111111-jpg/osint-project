import re
import sqlite3
from datetime import datetime
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from flask import Flask, flash, redirect, render_template, request, url_for

app = Flask(__name__)
app.secret_key = "osint-price-tracker-secret"
DB_NAME = "tracker.db"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def get_db():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                currency TEXT NOT NULL,
                original_price REAL NOT NULL,
                current_price REAL NOT NULL,
                discount_pct REAL NOT NULL,
                availability TEXT NOT NULL,
                checked_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                price REAL NOT NULL,
                recorded_at TEXT NOT NULL,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            )
            """
        )


def parse_price_and_currency(text):
    if not text:
        return None, None
    cleaned = text.strip()

    currency = "USD"
    for sym, code in [
        ("BHD", "BHD"),
        ("BD", "BHD"),
        ("SAR", "SAR"),
        ("AED", "AED"),
        ("€", "EUR"),
        ("EUR", "EUR"),
        ("£", "GBP"),
        ("GBP", "GBP"),
        ("$", "USD"),
        ("USD", "USD"),
    ]:
        if sym in cleaned.upper():
            currency = code
            break

    # Match numbers like 1,299.99 or 49,95 or 45.000
    match = re.search(r"(\d[\d.,]*)", cleaned)
    if not match:
        return None, currency

    num_str = match.group(1)
    # Handle European decimal comma (e.g., 49,99) vs thousand comma (e.g., 1,299.99)
    if "," in num_str and "." in num_str:
        if num_str.rfind(",") > num_str.rfind("."):
            num_str = num_str.replace(".", "").replace(",", ".")
        else:
            num_str = num_str.replace(",", "")
    elif "," in num_str:
        parts = num_str.split(",")
        if len(parts[-1]) == 2:
            num_str = num_str.replace(",", ".")
        else:
            num_str = num_str.replace(",", "")

    try:
        return float(num_str), currency
    except ValueError:
        return None, currency


def format_price(value, currency):
    if currency == "BHD":
        return f"{value:.3f} BHD"
    symbols = {"USD": "$", "EUR": "€", "GBP": "£"}
    if currency in symbols:
        return f"{symbols[currency]}{value:.2f}"
    return f"{value:.2f} {currency}"


def scrape_product(url):
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    # 1. Product Name
    name = None
    og_title = soup.find("meta", property="og:title")
    if og_title and og_title.get("content"):
        name = og_title["content"].strip()
    elif soup.find("h1"):
        name = soup.find("h1").get_text(" ", strip=True)
    elif soup.title:
        name = soup.title.get_text(" ", strip=True)
    else:
        name = urlparse(url).path.strip("/").split("/")[-1] or url

    # 2. Current Price (OpenGraph / Schema.org / Common CSS selectors)
    current_price = None
    currency = "USD"

    meta_price = soup.find("meta", property="product:price:amount") or soup.find(
        "meta", property="og:price:amount"
    )
    meta_curr = soup.find("meta", property="product:price:currency") or soup.find(
        "meta", property="og:price:currency"
    )
    if meta_price and meta_price.get("content"):
        try:
            current_price = float(meta_price["content"].replace(",", "."))
            if meta_curr and meta_curr.get("content"):
                currency = meta_curr["content"].strip().upper()
        except ValueError:
            pass

    if current_price is None:
        price_selectors = [
            "[itemprop='price']",
            ".price .current",
            ".sale-price",
            ".special-price",
            ".product-price",
            ".price_color",
            ".a-price .a-offscreen",
            ".price",
            "[class*='price']",
        ]
        for sel in price_selectors:
            el = soup.select_one(sel)
            if el:
                raw = el.get("content") or el.get_text(" ", strip=True)
                val, curr = parse_price_and_currency(raw)
                if val is not None and val > 0:
                    current_price = val
                    currency = curr
                    break

    if current_price is None:
        # Fallback regex scan across page text
        body_text = soup.get_text(" ", strip=True)
        fallback = re.search(
            r"((?:BHD|BD|SAR|AED|USD|EUR|GBP|\$|€|£)\s*\d[\d.,]*|\d[\d.,]*\s*(?:BHD|BD|SAR|AED|USD|EUR|GBP))",
            body_text,
            re.IGNORECASE,
        )
        if fallback:
            current_price, currency = parse_price_and_currency(fallback.group(1))

    if current_price is None:
        raise ValueError("Could not detect a public price on this page.")

    # 3. Original / Strike-through Price (if discounted on page)
    original_price = current_price
    old_selectors = [
        "del",
        "s",
        ".old-price",
        ".was-price",
        ".compare-price",
        ".regular-price",
        "[class*='compare']",
        "[class*='strike']",
    ]
    for sel in old_selectors:
        el = soup.select_one(sel)
        if el:
            val, _ = parse_price_and_currency(el.get_text(" ", strip=True))
            if val is not None and val > current_price:
                original_price = val
                break

    # 4. Availability
    page_lower = soup.get_text(" ", strip=True).lower()
    if any(k in page_lower for k in ["out of stock", "sold out", "currently unavailable"]):
        availability = "Out of Stock"
    else:
        availability = "In Stock"

    discount_pct = (
        round(((original_price - current_price) / original_price) * 100, 1)
        if original_price > current_price
        else 0.0
    )

    return {
        "name": name[:120],
        "currency": currency,
        "original_price": original_price,
        "current_price": current_price,
        "discount_pct": discount_pct,
        "availability": availability,
    }


@app.route("/", methods=["GET"])
def index():
    alerts = []
    items = []
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM products ORDER BY id DESC").fetchall()
        for r in rows:
            hist = conn.execute(
                "SELECT price, recorded_at FROM price_history WHERE product_id = ? ORDER BY id ASC",
                (r["id"],),
            ).fetchall()

            history_prices = [h["price"] for h in hist]
            history_times = [h["recorded_at"] for h in hist]

            # Alert if price dropped compared to the previous check or original price
            if len(history_prices) >= 2 and history_prices[-1] < history_prices[-2]:
                diff = round(
                    ((history_prices[-2] - history_prices[-1]) / history_prices[-2]) * 100,
                    1,
                )
                alerts.append(
                    f"Price Drop: {r['name']} dropped by {diff}% "
                    f"({format_price(history_prices[-2], r['currency'])} → "
                    f"{format_price(history_prices[-1], r['currency'])})"
                )
            elif r["discount_pct"] > 0:
                alerts.append(
                    f"Discount Detected: {r['name']} is {r['discount_pct']}% off "
                    f"({format_price(r['current_price'], r['currency'])})"
                )

            if r["availability"] == "Out of Stock":
                alerts.append(f"Stock Alert: {r['name']} is currently Out of Stock.")

            items.append(
                {
                    "id": r["id"],
                    "url": r["url"],
                    "name": r["name"],
                    "currency": r["currency"],
                    "original_price": format_price(r["original_price"], r["currency"]),
                    "current_price": format_price(r["current_price"], r["currency"]),
                    "has_discount": r["discount_pct"] > 0,
                    "discount_pct": r["discount_pct"],
                    "discount_pct_display": f"-{r['discount_pct']}%",
                    "availability": r["availability"],
                    "checked_at": r["checked_at"],
                    "history_prices": history_prices,
                    "history_times": history_times,
                }
            )

    return render_template("index.html", items=items, alerts=alerts)


@app.route("/add", methods=["POST"])
def add_product():
    url = request.form.get("url", "").strip()
    if not url:
        flash("Please enter a valid product URL.")
        return redirect(url_for("index"))

    try:
        data = scrape_product(url)
    except Exception as exc:
        flash(f"Failed to scrape URL: {exc}")
        return redirect(url_for("index"))

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    with get_db() as conn:
        existing = conn.execute("SELECT * FROM products WHERE url = ?", (url,)).fetchone()
        if existing:
            orig = max(existing["original_price"], data["original_price"], data["current_price"])
            disc = (
                round(((orig - data["current_price"]) / orig) * 100, 1)
                if orig > data["current_price"]
                else 0.0
            )
            conn.execute(
                """
                UPDATE products
                SET name = ?, currency = ?, original_price = ?, current_price = ?,
                    discount_pct = ?, availability = ?, checked_at = ?
                WHERE id = ?
                """,
                (
                    data["name"],
                    data["currency"],
                    orig,
                    data["current_price"],
                    disc,
                    data["availability"],
                    now,
                    existing["id"],
                ),
            )
            product_id = existing["id"]
            flash(f"Updated existing product: {data['name']}")
        else:
            cur = conn.execute(
                """
                INSERT INTO products
                (url, name, currency, original_price, current_price, discount_pct, availability, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    url,
                    data["name"],
                    data["currency"],
                    data["original_price"],
                    data["current_price"],
                    data["discount_pct"],
                    data["availability"],
                    now,
                ),
            )
            product_id = cur.lastrowid
            flash(f"Now tracking: {data['name']}")

        conn.execute(
            "INSERT INTO price_history (product_id, price, recorded_at) VALUES (?, ?, ?)",
            (product_id, data["current_price"], now),
        )

    return redirect(url_for("index"))


@app.route("/refresh/<int:product_id>", methods=["POST"])
def refresh_product(product_id):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if not row:
            flash("Product not found.")
            return redirect(url_for("index"))

        try:
            data = scrape_product(row["url"])
        except Exception as exc:
            flash(f"Re-check failed: {exc}")
            return redirect(url_for("index"))

        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        orig = max(row["original_price"], data["original_price"], data["current_price"])
        disc = (
            round(((orig - data["current_price"]) / orig) * 100, 1)
            if orig > data["current_price"]
            else 0.0
        )

        conn.execute(
            """
            UPDATE products
            SET name = ?, currency = ?, original_price = ?, current_price = ?,
                discount_pct = ?, availability = ?, checked_at = ?
            WHERE id = ?
            """,
            (
                data["name"],
                data["currency"],
                orig,
                data["current_price"],
                disc,
                data["availability"],
                now,
                product_id,
            ),
        )
        conn.execute(
            "INSERT INTO price_history (product_id, price, recorded_at) VALUES (?, ?, ?)",
            (product_id, data["current_price"], now),
        )
        flash(f"Re-checked {data['name']}.")

    return redirect(url_for("index"))


@app.route("/delete/<int:product_id>", methods=["POST"])
def delete_product(product_id):
    with get_db() as conn:
        conn.execute("DELETE FROM price_history WHERE product_id = ?", (product_id,))
        conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
    flash("Product removed.")
    return redirect(url_for("index"))


if __name__ == "__main__":
    init_db()
    app.run(debug=True)