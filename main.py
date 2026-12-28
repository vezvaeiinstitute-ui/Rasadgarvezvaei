import hashlib
import html
import json
import os
import re
import time
from pathlib import Path
from datetime import datetime, timezone

import feedparser
import requests

ROOT = Path(__file__).parent
STATE_DIR = ROOT / ".state"
STATE_FILE = STATE_DIR / "sent.json"
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "RasadPouya/1.0 (+RSS monitoring)"})

def clean(value):
    value = re.sub(r"<[^>]+>", " ", str(value or ""))
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()

def load_state():
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return set(data if isinstance(data, list) else [])
    except (OSError, ValueError):
        return set()

def save_state(items):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # Keep a bounded history to avoid unbounded cache growth.
    STATE_FILE.write_text(json.dumps(list(items)[-5000:], ensure_ascii=False), encoding="utf-8")

def item_id(entry):
    raw = entry.get("id") or entry.get("guid") or entry.get("link") or (
        entry.get("title", "") + entry.get("published", "")
    )
    return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()

def send_telegram(text, url):
    payload = {
        "chat_id": CHAT_ID,
        "text": text + "\n\n<a href=\"" + html.escape(url, quote=True) + "\">مشاهده گزارش اصلی</a>\n#رصد_پویا",
        "parse_mode": "HTML",
        "disable_web_page_preview": False
    }
    response = SESSION.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        json=payload,
        timeout=20
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError("Telegram API rejected the message")

def main():
    if not TOKEN or not CHAT_ID:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID repository secrets")

    sent = load_state()
    candidates = []
    now = time.time()
    max_age = int(CONFIG.get("max_age_hours", 36)) * 3600

    for feed_cfg in CONFIG.get("feeds", []):
        if not feed_cfg.get("enabled", True):
            continue
        try:
            feed = feedparser.parse(feed_cfg["url"])
            for entry in feed.entries[:40]:
                uid = item_id(entry)
                if uid in sent:
                    continue
                title = clean(entry.get("title"))
                summary = clean(entry.get("summary") or entry.get("description"))
                link = entry.get("link", "")
                if not title or not link.startswith(("http://", "https://")):
                    continue
                published = entry.get("published_parsed") or entry.get("updated_parsed")
                if published:
                    published_ts = time.mktime(published)
                    if now - published_ts > max_age:
                        continue
                text = (title + " " + summary).lower()
                keywords = [k.lower() for k in CONFIG.get("keywords", [])]
                # Prioritize items with a configured editorial keyword; retain a small
                # baseline of general international headlines if there is no match.
                matched = any(k in text for k in keywords)
                candidates.append((0 if matched else 1, uid, title, summary, link,
                                   feed_cfg.get("region", "جهان"),
                                   feed_cfg.get("topic", "بین‌الملل")))
        except Exception as exc:
            print(f"Feed error ({feed_cfg.get('url', 'unknown')}): {exc}")

    candidates.sort(key=lambda x: (x[0], x[1]))
    limit = int(CONFIG.get("max_items_per_run", 12))
    published_ids = []
    for _, uid, title, summary, link, region, topic in candidates[:limit]:
        body = summary[:850] if summary else title
        message = (
            f"🌐 رصد خبر | {html.escape(region)} | {html.escape(topic)}\n"
            f"<b>{html.escape(title)}</b>\n\n"
            f"{html.escape(body)}"
        )
        try:
            send_telegram(message, link)
            published_ids.append(uid)
            print(f"Published: {title}")
            time.sleep(1.2)
        except Exception as exc:
            print(f"Telegram publish failed: {exc}")
            raise

    save_state(sent.union(published_ids))
    print(f"Finished. New posts: {len(published_ids)}; candidates: {len(candidates)}")

if __name__ == "__main__":
    main()
