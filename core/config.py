import os
import base64
from pathlib import Path
import threading
from concurrent.futures import ThreadPoolExecutor
import asyncio

TOKEN = os.getenv("TELEGRAM_TOKEN")
LOCAL_API_URL = os.getenv("TELEGRAM_API_URL") 

BASE_DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "./downloads"))
BASE_DOWNLOAD_DIR.mkdir(exist_ok=True)

DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
DATA_DIR.mkdir(exist_ok=True)

DB_FILE = DATA_DIR / "bot_database.db"
DB_LOCK = threading.Lock()

DEFAULT_MAX_SIZE = (2000 * 1024 * 1024) if LOCAL_API_URL else (50 * 1024 * 1024)
MAX_TELEGRAM_SIZE = int(os.getenv("MAX_TELEGRAM_SIZE", str(DEFAULT_MAX_SIZE)))
COOKIES_FILE = Path(os.getenv("COOKIES_FILE", "cookies.txt"))

PROGRESS_UPDATE_SECONDS = float(os.getenv("PROGRESS_UPDATE_SECONDS", "3.0"))
REQUEST_EXPIRE_SECONDS = int(os.getenv("REQUEST_EXPIRE_SECONDS", str(15 * 60)))
OLD_DOWNLOADS_EXPIRE_SECONDS = int(os.getenv("OLD_DOWNLOADS_EXPIRE_SECONDS", str(60 * 60)))
MAX_THUMBNAIL_BYTES = int(os.getenv("MAX_THUMBNAIL_BYTES", str(2 * 1024 * 1024)))

MAX_WORKERS = int(os.getenv("MAX_WORKERS", str(os.cpu_count() or 2)))
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(MAX_WORKERS)
EXECUTOR = ThreadPoolExecutor(max_workers=max(4, MAX_WORKERS * 2))

BOT_USERNAME = os.getenv("BOT_USERNAME", "@P1ay_Z0ne_Bot")
WEBSITE_PLAYZONE = "https://p1ayz0ne.pages.dev"
FACEBOOK_PLAYZONE = "https://www.facebook.com/share/18goJYQebr/?mibextid=wwXIfr"
INSTAGRAM_PLAYZONE = "https://www.instagram.com/p1ay.zone?igsh=MW9uYTB1dTZxZnpocQ%3D%3D&utm_source=qr"
THREADS_PLAYZONE = "https://www.threads.com/@p1ay.zone?igshid=NTc4MTIwNjQ2YQ=="
TELEGRAM_BOT_PLAYZONE = f"https://t.me/{BOT_USERNAME.replace('@', '')}"
# 🌟 الرابط المباشر الفعلي المعتمد بعد التفعيل من منصة HilltopAds
HILLTOPADS_LINK = "https://bony-teaching.com/TwZD7z"

# 🌟 الرابط المباشر الفعلي المستخرج من منصة Adsterra (تم تحديثه برابطك الفعلي)
ADSTERRA_LINK = "https://www.effectivecpmnetwork.com/jgv39bh2p?key=8ffb7ed8cb605d90c6d07e1f7a698646"


def load_cookies_from_env():
    """إنشاء وتحديث ملف cookies.txt تلقائياً من متغير البيئة عند كل تشغيل أو إعادة نشر"""
    raw_b64 = os.getenv("COOKIES_BASE64", "").strip()
    raw_txt = os.getenv("COOKIES_TXT", "").strip()

    if raw_b64:
        try:
            if (raw_b64.startswith('"') and raw_b64.endswith('"')) or (
                raw_b64.startswith("'") and raw_b64.endswith("'")
            ):
                raw_b64 = raw_b64[1:-1].strip()
            clean_b64 = "".join(raw_b64.split())
            clean_b64 += "=" * (-len(clean_b64) % 4)
            decoded_bytes = base64.b64decode(clean_b64)
            COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
            COOKIES_FILE.write_bytes(decoded_bytes)
            print(f"✅ تم تحميل ملف الكوكيز ({COOKIES_FILE}) من متغير COOKIES_BASE64 بنجاح.", flush=True)
            return
        except Exception as e:
            print(f"❌ فشل فك تشفير COOKIES_BASE64: {e}", flush=True)

    if raw_txt:
        try:
            if (raw_txt.startswith('"') and raw_txt.endswith('"')) or (
                raw_txt.startswith("'") and raw_txt.endswith("'")
            ):
                raw_txt = raw_txt[1:-1]
            if "\n" not in raw_txt and "\\n" in raw_txt:
                raw_txt = raw_txt.replace("\\n", "\n").replace("\\t", "\t")
            COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
            COOKIES_FILE.write_text(raw_txt, encoding="utf-8")
            print(f"✅ تم تحميل ملف الكوكيز ({COOKIES_FILE}) من متغير COOKIES_TXT بنجاح.", flush=True)
        except Exception as e:
            print(f"❌ فشل كتابة COOKIES_TXT: {e}", flush=True)


load_cookies_from_env()