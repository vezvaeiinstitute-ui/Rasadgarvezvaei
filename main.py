import hashlib
import difflib
import unicodedata
import html
import json
import os
import re
import time
from pathlib import Path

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
    STATE_FILE.write_text(json.dumps(list(items)[-5000:], ensure_ascii=False), encoding="utf-8")

def item_id(entry):
    raw = entry.get("id") or entry.get("guid") or entry.get("link") or (
        entry.get("title", "") + entry.get("published", "")
    )
    return hashlib.sha256(str(raw).encode("utf-8")).hexdigest()

def normalize_headline(value):
    value = unicodedata.normalize("NFKC", clean(value)).lower()
    value = value.replace("ي", "ی").replace("ك", "ک")
    value = re.sub(r"[\u064b-\u065f\u0670]", "", value)
    value = re.sub(r"[^\w\u0600-\u06FF ]", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value

def duplicate_headline(value, previous_titles):
    normalized = normalize_headline(value)
    if not normalized:
        return True
    words = set(normalized.split())
    for previous in previous_titles:
        if normalized == previous:
            return True
        old_words = set(previous.split())
        if not words or not old_words:
            continue
        sequence_ratio = difflib.SequenceMatcher(None, normalized, previous).ratio()
        overlap = len(words & old_words) / max(1, min(len(words), len(old_words)))
        if sequence_ratio >= 0.88 or (overlap >= 0.82 and sequence_ratio >= 0.76):
            return True
    return False

def polish_persian(value):
    """Lightweight Persian copy-editing without changing the reported facts."""
    value = clean(value)
    replacements = [
        ("به اشتراک گذاشته شده توسط", "منتشرشده از سوی"),
        ("عکس های", "تصاویر"),
        ("عکس‌های", "تصاویر"),
        ("هواپیماهای بدون سرنشین", "پهپادها"),
        ("ایالات متحده", "آمریکا"),
        ("رژیم اسرائیل", "رژیم صهیونیستی"),
        ("می کنند", "می‌کنند"),
        ("می کند", "می‌کند"),
        ("می شود", "می‌شود"),
        ("می شوند", "می‌شوند"),
        ("نمی کند", "نمی‌کند"),
        ("نمی شود", "نمی‌شود"),
    ]
    for old, new in replacements:
        value = value.replace(old, new)
    value = re.sub(r"\s+([،؛:!?؟])", r"\1", value)
    value = re.sub(r"([،؛:])(?=\S)", r"\1 ", value)
    value = re.sub(r"^[«\"'“”]+|[«\"'“”]+$", "", value).strip()
    value = re.sub(r"[.。]+$", "", value).strip()
    return value

def editorial_headline(value):
    """Prepare a clean Persian headline and remove image/video promo labels."""
    title = polish_persian(value)
    # RSS feeds sometimes wrap titles in Markdown bold markers.
    title = re.sub(r"\*{1,2}|_{1,2}", "", title)
    # Remove trailing media labels such as (+تصاویر)، (+فیلم) or (+فیلم و تصاویر).
    media_label = r"(?:تصاویر?|عکس(?:ها)?|فیلم|ویدئو|ویدیو)"
    title = re.sub(
        rf"\s*\(?\s*\+?\s*{media_label}(?:\s*(?:و|،|\+)\s*{media_label})*\s*[)）]?\s*$",
        "",
        title,
        flags=re.IGNORECASE,
    )
    title = re.sub(r"\s*[–—-]\s*$", "", title)
    title = re.sub(r"\s{2,}", " ", title)
    return title.strip(" ،؛:-")
def persian_quality_ok(value):
    value = clean(value)
    if not value:
        return False
    persian = len(re.findall(r"[\u0600-\u06FF]", value))
    letters = len(re.findall(r"[A-Za-z\u0600-\u06FF]", value))
    if letters == 0 or persian / letters < 0.88:
        return False
    # Reject common machine-translation debris and malformed fragments.
    bad = ("به یک", "منجر به شکستگی", "در مواجهه با نابودی", "به جشن گرفته می‌شود",
           "از او می خواهند تا کار را به پایان برساند")
    if any(fragment in value for fragment in bad):
        return False
    if len(value) > 80 and not re.search(r"[،؛.!؟]", value):
        return False
    return True

def infer_region(title, summary, default_region="جهان"):
    text = (title + " " + summary).lower()
    rules = [
        ("آمریکا", ["آمریکا", "ایالات متحده", "کاخ سفید", "کنگره آمریکا", "پنتاگون", "واشنگتن", "ترامپ"]),
        ("رژیم صهیونیستی", ["رژیم صهیونیستی", "اسرائیل", "تل‌آویو", "نتانیاهو", "کنست", "ارتش اسرائیل"]),
        ("اروپا", ["اتحادیه اروپا", "اروپا", "ناتو", "فرانسه", "آلمان", "بریتانیا", "انگلیس", "ایتالیا", "لهستان", "اسپانیا"]),
        ("غرب آسیا", ["فلسطین", "غزه", "لبنان", "حزب‌الله", "حزب الله", "سوریه", "عراق", "یمن", "اردن", "عربستان", "قطر", "ترکیه", "ایران", "خلیج فارس"]),
        ("چین", ["چین", "پکن", "شی جین‌پینگ", "تایوان"]),
        ("روسیه", ["روسیه", "مسکو", "پوتین", "اوکراین"]),
        ("آفریقا", ["آفریقا", "سودان", "لیبی", "نیجر", "مالی", "اتیوپی", "کنگو", "صومالی", "ساحل آفریقا"]),
        ("آمریکای لاتین", ["آمریکای لاتین", "ونزوئلا", "کوبا", "برزیل", "مکزیک", "آرژانتین", "شیلی", "کلمبیا", "نیکاراگوئه"]),
        ("سازمان‌های بین‌المللی", ["سازمان ملل", "شورای امنیت", "آژانس بین‌المللی انرژی اتمی", "دیوان بین‌المللی", "بانک جهانی", "صندوق بین‌المللی پول"])
    ]
    best_region = default_region
    best_hits = 0
    for region, terms in rules:
        hits = sum(1 for term in terms if term in text)
        if hits > best_hits:
            best_region = region
            best_hits = hits
    return best_region

def strategic_score(title, summary, feed_cfg, config):
    text = (title + " " + summary).lower()
    excluded = [x.lower() for x in config.get("exclude_keywords", [])]
    if any(x in text for x in excluded):
        return -1
    terms = [x.lower() for x in config.get("strategic_keywords", config.get("keywords", []))]
    hits = sum(1 for term in terms if term in text)
    if hits == 0:
        return -1
    source = (feed_cfg.get("source") or "").lower()
    preferred = ("العهد", "المنار", "المیادین", "المسیره", "النجباء", "صابرین",
                 "تسنیم", "فارس", "پرس‌تی‌وی", "ایرنا")
    source_bonus = 2 if any(name in source for name in preferred) else 0
    region_bonus = 1 if feed_cfg.get("region") in ("آمریکا", "رژیم صهیونیستی", "غرب آسیا") else 0
    return hits * 3 + source_bonus + region_bonus

def channel_address():
    response = SESSION.get(
        f"https://api.telegram.org/bot{TOKEN}/getChat",
        params={"chat_id": CHAT_ID},
        timeout=20
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError("Telegram getChat failed")
    username = result.get("result", {}).get("username")
    return f"@{username}" if username else None

def send_telegram(title, lead, address):
    # Telegram HTML formatting: bold headline, marked lead, and channel handle.
    message = f"🔺️ <b>{html.escape(title)}</b>"
    if lead:
        message += "\n\n▫️ " + html.escape(lead)
    if address:
        message += "\n\n" + html.escape(address)
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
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
    seen_links = set()
    known_titles = [value[len("headline:"):] for value in sent if value.startswith("headline:")]
    now = time.time()
    max_age = int(CONFIG.get("max_age_hours", 36)) * 3600

    for feed_cfg in CONFIG.get("feeds", []):
        if not feed_cfg.get("enabled", True):
            continue
        try:
            feed = feedparser.parse(feed_cfg["url"])
            source_code = feed_cfg.get("language", "en")
            for entry in feed.entries[:40]:
                uid = item_id(entry)
                if uid in sent:
                    continue
                title = clean(entry.get("title"))
                summary = clean(entry.get("summary") or entry.get("description") or " ".join(
                    part.get("value", "") for part in entry.get("content", [])
                ))
                link = entry.get("link", "")
                if not title or not link.startswith(("http://", "https://")):
                    continue
                if link in seen_links:
                    continue
                seen_links.add(link)
                published = entry.get("published_parsed") or entry.get("updated_parsed")
                if published:
                    published_ts = time.mktime(published)
                    if now - published_ts > max_age:
                        continue

                if source_code != "fa":
                    print(f"Skipped non-Persian publishing feed: {feed_cfg.get('source', 'unknown')}")
                    continue

                fa_title = editorial_headline(title)
                fa_summary = polish_persian(summary or "")
                if len(fa_title) < 18 or len(fa_title) > 180 or not persian_quality_ok(fa_title):
                    print(f"Held low-quality headline: {title[:100]}")
                    continue
                if fa_summary and not persian_quality_ok(fa_summary):
                    print(f"Held low-quality summary: {title[:100]}")
                    continue
                normalized_title = normalize_headline(fa_title)
                if duplicate_headline(fa_title, known_titles):
                    print(f"Skipped duplicate headline: {fa_title[:100]}")
                    continue
                known_titles.append(normalized_title)
                score = strategic_score(fa_title, fa_summary or "", feed_cfg, CONFIG)
                if score < 0:
                    print(f"Held non-strategic item: {title[:100]}")
                    continue
                published_ts = time.mktime(published) if published else 0
                candidates.append((-score, -published_ts, uid, fa_title, fa_summary or "", link,
                                   infer_region(fa_title, fa_summary or "", feed_cfg.get("region", "جهان")),
                                   feed_cfg.get("topic", "بین‌الملل")))
        except Exception as exc:
            print(f"Feed error ({feed_cfg.get('url', 'unknown')}): {exc}")

    candidates.sort(key=lambda x: (x[0], x[1], x[2]))
    limit = int(CONFIG.get("max_items_per_run", 6))
    published_ids = []
    address = channel_address()
    if not address:
        print("Warning: this Telegram channel has no public username; channel address omitted.")
    for _, _, uid, title, summary, link, region, topic in candidates[:limit]:
        lead = summary[:850].strip() if summary else ""
        try:
            send_telegram(title, lead, address)
            published_ids.extend([uid, "headline:" + normalize_headline(title)])
            print(f"Published Persian: {title}")
            time.sleep(1.2)
        except Exception as exc:
            print(f"Telegram publish failed: {exc}")
            raise

    save_state(sent.union(published_ids))
    print(f"Finished. New Persian posts: {len(published_ids)}; candidates: {len(candidates)}")
    print(f"Verification-only feeds configured: {len(CONFIG.get('verification_feeds', []))}; automatic cross-source verification is not enabled.")

if __name__ == "__main__":
    main()
