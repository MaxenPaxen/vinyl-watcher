#!/usr/bin/env python3
"""
Vinyl watcher for Your Best Friend Jippy.

Checks the shop every 5 minutes and sends a push notification to your phone
(through the free app ntfy) when a vinyl is new or back in stock.

    python vinyl_watcher.py --test    send a test notification
    python vinyl_watcher.py --once    check one time, then stop
    python vinyl_watcher.py           keep checking until you press Ctrl+C

Needs Python 3.9 or newer. Nothing else to install.
"""

import json
import os
import random
import re
import secrets
import sys
import time
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

# ---------- Settings you can change ----------

SHOP_URL = os.environ.get("SHOP_URL", "https://yourbestfriendjippy.com/collections/all")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
MINUTES_BETWEEN_CHECKS = 5

# A product with one of these in its name or link counts as vinyl.
VINYL = re.compile(r"\b(vinyl|lp|2lp|records?|7 ?inch|10 ?inch|12 ?inch)\b|\b(7|10|12)[\"”″]", re.I)

# New products that are clearly clothes or merch are ignored.
MERCH = re.compile(
    r"\b(shirt|tee|hoodie|jumper|sweater|cap|hat|beanie|bucket|pin|sticker|poster|mug|tote|socks?)\b", re.I
)

# Warn once if this many checks in a row fail (6 x 5 minutes = half an hour).
FAILURES_BEFORE_WARNING = 6

# ---------- Files saved next to the script ----------

FOLDER = Path(__file__).resolve().parent
TOPIC_FILE = FOLDER / "ntfy_topic.txt"   # your private channel name
STATE_FILE = FOLDER / "last_seen.json"   # what the shop looked like last time


def log(text):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {text}", flush=True)


# ---------- 1. Read the shop page ----------

class ShopParser(HTMLParser):
    """Collects the text, title and picture inside every /products/... link."""

    def __init__(self):
        super().__init__()
        self.products = {}
        self.current = None
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            self.current = None
            path = urlsplit(attrs.get("href") or "").path
            match = re.search(r"/products/([^/]+)/?$", path)
            if match:
                self.current = self.products.setdefault(
                    match.group(1), {"path": path, "title": "", "text": "", "image": ""}
                )
        elif self.current is not None:
            if tag in ("h2", "h3", "h4"):
                self.in_title = True
            elif tag == "img" and not self.current["image"]:
                self.current["image"] = attrs.get("src") or ""

    def handle_endtag(self, tag):
        if tag == "a":
            self.current = None
            self.in_title = False
        elif tag in ("h2", "h3", "h4"):
            self.in_title = False

    def handle_data(self, data):
        if self.current is not None:
            self.current["text"] += " " + data
            if self.in_title:
                self.current["title"] += data


def read_products(html):
    parser = ShopParser()
    parser.feed(html)
    products = {}
    for slug, raw in parser.products.items():
        text = " ".join(raw["text"].split())
        title = " ".join(raw["title"].split()) or slug.replace("-", " ")
        price = re.search(r"[$€£]\s?\d[\d.,]*", text)
        products[slug] = {
            "title": title,
            "price": price.group(0) if price else "",
            "in_stock": not re.search(r"sold\s*out", text, re.I),
            "vinyl": bool(VINYL.search(title) or VINYL.search(slug.replace("-", " "))),
            "url": urljoin(SHOP_URL, raw["path"]),
            "image": urljoin(SHOP_URL, raw["image"]) if raw["image"] else "",
        }
    return products


def fetch_products():
    request = urllib.request.Request(
        SHOP_URL, headers={"User-Agent": "vinyl-watcher/1.0 (personal stock alert)"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        html = response.read().decode("utf-8", errors="replace")
    products = read_products(html)
    if not products:
        # An empty shop is far more likely to be an error page or a redesign.
        raise RuntimeError("the page loaded, but no products were found on it")
    return products


# ---------- 2. Compare with last time ----------

def find_news(old, new):
    """Returns a list of (kind, product). old is None on the very first run."""
    news = []
    for slug, product in new.items():
        before = (old or {}).get(slug)
        if product["vinyl"]:
            if product["in_stock"] and not (before and before["in_stock"]):
                news.append(("back" if before else "available", product))
            elif before is None and old is not None:
                news.append(("listed", product))
        elif old is not None and before is None and not MERCH.search(product["title"]):
            news.append(("maybe", product))
    return news


def merge(old, new):
    """Remember products that left the page, so we notice when they return."""
    merged = {slug: {**product, "in_stock": False} for slug, product in (old or {}).items()}
    merged.update(new)
    return merged


# ---------- 3. Send notifications ----------

def get_topic():
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if topic:
        return topic
    if TOPIC_FILE.exists():
        topic = TOPIC_FILE.read_text(encoding="utf-8").strip()
    if not topic:
        topic = "jippy-vinyl-" + secrets.token_hex(6)
        TOPIC_FILE.write_text(topic + "\n", encoding="utf-8")
    return topic


def notify(title, message, priority=3, tags=(), url=SHOP_URL, image=""):
    body = {
        "topic": get_topic(), "title": title, "message": message,
        "priority": priority, "tags": list(tags), "click": url,
    }
    if image.startswith("https://"):
        body["attach"] = image
        body["filename"] = "cover.jpg"
    request = urllib.request.Request(
        NTFY_SERVER, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    urllib.request.urlopen(request, timeout=30).close()


def announce(kind, product):
    title, priority, tags = {
        "available": ("Jippy vinyl for sale!", 5, ["cd", "rotating_light"]),
        "back": ("Jippy vinyl back in stock!", 5, ["cd", "rotating_light"]),
        "listed": ("New Jippy vinyl listed (sold out for now)", 4, ["eyes"]),
        "maybe": ("New item in the Jippy shop, could be vinyl", 4, ["eyes"]),
    }[kind]
    log(f"{title} {product['title']} {product['price']}")
    notify(title, f"{product['title']} {product['price']}".strip(),
           priority, tags, product["url"], product["image"])


# ---------- 4. Put it together ----------

def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        log("last_seen.json was damaged, starting fresh.")
        return None


def save_state(state):
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(STATE_FILE)


def check():
    old = load_state()
    new = fetch_products()
    for kind, product in find_news(old, new):
        announce(kind, product)
    # Saved last: if a notification fails, the next check tries it again.
    save_state(merge(old, new))

    vinyls = [p for p in new.values() if p["vinyl"]]
    in_stock = sum(p["in_stock"] for p in vinyls)
    log(f"Checked {len(new)} products: {len(vinyls)} vinyl, {in_stock} in stock.")


def main():
    argument = sys.argv[1] if len(sys.argv) > 1 else ""
    if argument not in ("", "--once", "--test"):
        sys.exit(__doc__)

    log(f"Your ntfy topic: {get_topic()}")

    if argument == "--test":
        notify("Vinyl watcher works!", "Tap me to open the shop.", 4, ["tada"])
        log("Test notification sent.")
        return
    if argument == "--once":
        check()
        return

    log(f"Checking every {MINUTES_BETWEEN_CHECKS} minutes. Press Ctrl+C to stop.")
    failures = 0
    while True:
        try:
            check()
            failures = 0
        except Exception as error:  # keep running through wifi drops etc.
            failures += 1
            log(f"Check failed ({failures} in a row): {error}")
            if failures == FAILURES_BEFORE_WARNING:
                try:
                    notify("Vinyl watcher has a problem",
                           f"{failures} checks in a row failed: {error}", 4, ["warning"])
                except Exception:
                    log("Could not send the warning either. Is the internet down?")
        time.sleep(MINUTES_BETWEEN_CHECKS * 60 + random.uniform(0, 20))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped.")
