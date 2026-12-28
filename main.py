import hashlib
import html
import json
import os
import re
import time
from pathlib import Path

import feedparser
import requests
import argostranslate.package
import argostranslate.translate

ROOT = Path(__file__).parent
STATE_DIR = ROOT / ".state"
STATE_FILE = STATE_DIR / "sent.json"
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "RasadPouya/1.0 (+RSS monitoring)"})
TRANSLATORS = {}
PACKAGE_INDEX_UPDATED = False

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

def get_translator(source_code):
    global PACKAGE_INDEX_UPDATED
    if source_code in TRANSLATORS:
        return TRANSLATORS[source_code]

    languages = argostranslate.translate.get_installed_languages()
    source = next((lang for lang in languages if lang.code == source_code), None)
    target = next((lang for lang in languages if lang.code == "fa"), None)
    if source and target:
        translation = source.get_translation(target)
        if translation:
            TRANSLATORS[source_code] = translation
            return translation

    if not PACKAGE_INDEX_UPDATED:
        argostranslate.package.update_package_index()
        PACKAGE_INDEX_UPDATED = True

    available = argostranslate.package.get_available_packages()
    package = next((p for p in available
                    if p.from_code == source_code and p.to_code == "fa"), None)

    if package is not None:
        argostranslate.package.install_from_path(package.download())
    elif source_code == "ar":
        # No direct Arabic->Persian package is listed; use Argos' offline pivot via English.
        for from_code, to_code in (("ar", "en"), ("en", "fa")):
            pivot_package = next((p for p in available
                                  if p.from_code == from_code and p.to_code == to_code), None)
            if pivot_package is None:
                print(f"Missing offline translation package: {from_code}->{to_code}")
                TRANSLATORS[source_code] = None
                return None
            installed = argostranslate.translate.get_installed_languages()
            from_installed = next((lang for lang in installed if lang.code == from_code), None)
            to_installed = next((lang for lang in installed if lang.code == to_code), None)
            if not (from_installed and to_installed and from_installed.get_translation(to_installed)):
                argostranslate.package.install_from_path(pivot_package.download())
    else:
        print(f"No offline translation model available for {source_code}->fa; item will be held.")
        TRANSLATORS[source_code] = None
        return None

    languages = argostranslate.translate.get_installed_languages()
    source = next((lang for lang in languages if lang.code == source_code), None)
    target = next((lang for lang in languages if lang.code == "fa"), None)
    translation = source.get_translation(target) if source and target else None
    TRANSLATORS[source_code] = translation
    return translation

def translate_to_persian(value, source_code):
    value = clean(value)
    if not value:
        return ""
    if source_code == "fa":
        return value
    translator = get_translator(source_code)
    if translator is None:
        return None
    translated = clean(translator.translate(value))
    if not translated:
        return None
    # Hold items that appear not to have been translated.
    if re.search(r"[A-Za-z]", translated):
        return None
    return translated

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
        ("خواهد شد", "خواهد شد"),
        ("،", "،"),
    ]
    for old, new in replacements:
        value = value.replace(old, new)
    value = re.sub(r"\\s+([،؛:!?؟])", r"\\1", value)
    value = re.sub(r"([،؛:])(?=\\S)", r"\\1 ", value)
    value = re.sub(r"^[«\"'“”]+|[«\"'“”]+$", "", value).strip()
    value = re.sub(r"[.。]+$", "", value).strip()
    return value

def editorial_headline(value):
    """Turn a translated source title into a concise, publishable Persian headline."""
    title = polish_persian(value)
    # Remove common machine-translation clutter while preserving attribution and facts.
    title = re.sub(r"\\s+[–—-]\\s*$", "", title)
    title = re.sub(r"\\s{2,}", " ", title)
    return title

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
            source_code = feed_cfg.get("language", "en")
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

                fa_title = translate_to_persian(title, source_code)
                fa_summary = translate_to_persian(summary, source_code) if summary else ""
                if fa_title is None or (summary and fa_summary is None):
                    print(f"Held untranslated item: {title[:100]}")
                    continue

                fa_title = editorial_headline(fa_title)\n                fa_summary = polish_persian(fa_summary or "")\n                if len(fa_title) < 12 or len(fa_title) > 240:\n                    print(f"Held low-quality headline: {title[:100]}")\n                    continue\n                text = (fa_title + " " + (fa_summary or "")).lower()
                keywords = [k.lower() for k in CONFIG.get("keywords", [])]
                matched = any(k in text for k in keywords)
                candidates.append((0 if matched else 1, uid, fa_title, fa_summary or "", link,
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
            print(f"Published Persian: {title}")
            time.sleep(1.2)
        except Exception as exc:
            print(f"Telegram publish failed: {exc}")
            raise

    save_state(sent.union(published_ids))
    print(f"Finished. New Persian posts: {len(published_ids)}; candidates: {len(candidates)}")

if __name__ == "__main__":
    main()
