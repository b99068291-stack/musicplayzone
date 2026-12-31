import os
import time
import base64
import uuid
import shutil
import logging
import asyncio
import urllib.request
import yt_dlp
from pathlib import Path
from urllib.parse import urlparse
from telegram.ext import Application
from core.config import COOKIES_FILE, LOCAL_API_URL, PROGRESS_UPDATE_SECONDS, EXECUTOR
from utils.helpers import cookie_file_is_usable, alert_admins_live, make_progress_bar, format_size
from locales.language import _t

logger = logging.getLogger("PlayZoneEnterpriseBot")

YTDLP_CACHE_DIR = Path("/tmp/yt_dlp_cache")
YTDLP_CACHE_DIR.mkdir(parents=True, exist_ok=True)

_YT_FALLBACK_TRIGGERS = (
    "sign in",
    "not a bot",
    "403",
    "forbidden",
    "cookie",
    "po token",
    "requested format is not available",
)

# تخطي الكوكيز المرفوضة مؤقتاً لمنع التأخير المزدوج، مع إعادة التفعيل فوراً عند رفع ملف جديد
_BAD_COOKIE_STATE = {"mtime": 0.0, "until": 0.0}


def bootstrap_cookies_from_env():
    """استعادة ملف cookies.txt تلقائياً من متغير البيئة YOUTUBE_COOKIES_B64 عند إقلاع السيرفر"""
    raw_b64 = os.getenv("YOUTUBE_COOKIES_B64", "").strip()
    if not raw_b64:
        return
    try:
        decoded = base64.b64decode(raw_b64).decode("utf-8", errors="ignore")
        if decoded.strip():
            COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
            COOKIES_FILE.write_text(decoded, encoding="utf-8")
            logger.info("✅ تم تحميل cookies.txt من المتغير البيئي YOUTUBE_COOKIES_B64 بنجاح.")
    except Exception as e:
        logger.warning(f"فشل فك تشفير YOUTUBE_COOKIES_B64: {e}")


bootstrap_cookies_from_env()


def _is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(d in host for d in ("youtube.com", "youtu.be", "youtube-nocookie.com"))


def _cookies_temporarily_skipped() -> bool:
    try:
        if not COOKIES_FILE.exists():
            return True
        mtime = COOKIES_FILE.stat().st_mtime
        if mtime != _BAD_COOKIE_STATE["mtime"]:
            return False
        return time.time() < _BAD_COOKIE_STATE["until"]
    except Exception:
        return False


def _mark_cookies_temporarily_bad(cooldown_seconds: int = 300):
    try:
        if COOKIES_FILE.exists():
            _BAD_COOKIE_STATE["mtime"] = COOKIES_FILE.stat().st_mtime
            _BAD_COOKIE_STATE["until"] = time.time() + cooldown_seconds
    except Exception:
        pass


def _build_youtube_extractor_args(has_cookies: bool) -> dict:
    # إزالة web_safari (HLS البطيء) والاكتفاء بالعملاء السريعين
    clients = ["tv", "web"] if has_cookies else ["android_vr", "tv", "web"]
    args = {
        "youtube": {
            "player_client": clients,
        }
    }
    pot_url = os.getenv("POT_PROVIDER_URL", "").strip()
    if pot_url:
        args["youtubepot-bgutilhttp"] = {"base_url": [pot_url]}
    return args


def get_ydl_options(
    job_dir: Path | None = None,
    progress_data: dict | None = None,
    mode: str = "video",
    resolution: str = "720",
    use_cookies: bool = True,
    url: str = "",
):
    is_yt = _is_youtube_url(url) if url else True
    allow_cookies = use_cookies and (not is_yt or not _cookies_temporarily_skipped())
    has_cookies = allow_cookies and cookie_file_is_usable(COOKIES_FILE, require_youtube=is_yt)

    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "playlist_items": "1",
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 2,
        "file_access_retries": 3,
        "socket_timeout": 20,
        "cachedir": str(YTDLP_CACHE_DIR),
        "concurrent_fragment_downloads": 10,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "js_runtimes": {"deno": {}, "node": {}},
        "remote_components": ["ejs:github"],
        "extractor_args": _build_youtube_extractor_args(has_cookies),
        "http_headers": {
            "Accept-Language": "en-US,en;q=0.9",
        },
    }

    proxy_url = os.getenv("PROXY_URL", "").strip()
    if proxy_url:
        opts["proxy"] = proxy_url
    else:
        opts["source_address"] = "0.0.0.0"

    if mode == "audio":
        opts["format"] = "bestaudio/best"
    else:
        max_fs = "50M" if not LOCAL_API_URL else "2000M"

        # الاعتماد كلياً على ترميز H.264 (avc1) المدعوم من تيليجرام وآيفون لتجنب مشكلة تشغيل الصوت دون الصورة
        if resolution == "best":
            opts["format"] = (
                f"bestvideo[vcodec^=avc1][filesize<?{max_fs}]+bestaudio[acodec^=mp4a]/"
                f"best[ext=mp4][filesize<?{max_fs}]/"
                f"best"
            )
        else:
            opts["format"] = (
                f"bestvideo[vcodec^=avc1][height<={resolution}][filesize<?{max_fs}]+bestaudio[acodec^=mp4a]/"
                f"best[ext=mp4][height<={resolution}][filesize<?{max_fs}]/"
                f"best"
            )

        opts["merge_output_format"] = "mp4"
        opts["postprocessor_args"] = {"ffmpeg": ["-c:a", "aac", "-b:a", "320k"]}

    if has_cookies:
        opts["cookiefile"] = str(COOKIES_FILE)
    if job_dir:
        opts["outtmpl"] = str(job_dir / "playzone_stream.%(ext)s")
    if progress_data is not None:
        opts["progress_hooks"] = [download_hook(progress_data)]
    return opts


def _should_retry_without_cookies(url: str, err: Exception, used_cookies: bool) -> bool:
    if not used_cookies or not _is_youtube_url(url):
        return False
    msg = str(err).lower()
    return any(trigger in msg for trigger in _YT_FALLBACK_TRIGGERS)


def extract_metadata(url: str):
    opts = get_ydl_options(mode="video", use_cookies=True, url=url)
    opts["skip_download"] = True
    opts["extract_flat"] = False
    opts.pop("format", None)
    used_cookies = "cookiefile" in opts

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    except Exception as e:
        if _should_retry_without_cookies(url, e, used_cookies):
            _mark_cookies_temporarily_bad()
            logger.warning(f"Metadata failed with cookies, retrying without cookies: {e}")
            fallback_opts = get_ydl_options(mode="video", use_cookies=False, url=url)
            fallback_opts["skip_download"] = True
            fallback_opts["extract_flat"] = False
            fallback_opts.pop("format", None)
            with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                return ydl.extract_info(url, download=False)
        raise


def search_youtube(query: str, limit: int = 30):
    opts = {
        "quiet": True,
        "extract_flat": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "nocheckcertificate": True,
        "cachedir": str(YTDLP_CACHE_DIR),
        "socket_timeout": 15,
    }
    proxy_url = os.getenv("PROXY_URL", "").strip()
    if proxy_url:
        opts["proxy"] = proxy_url
    else:
        opts["source_address"] = "0.0.0.0"

    combined_entries = []
    seen_ids = set()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            res = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            entries = res.get("entries", []) if res else []
        for entry in entries:
            if entry and entry.get("id") and entry["id"] not in seen_ids:
                combined_entries.append(entry)
                seen_ids.add(entry["id"])
    except Exception as e:
        logger.warning(f"Engine ytsearch failed: {e}")
    return {"entries": combined_entries}


def download_hook(progress_data: dict):
    def hook(d):
        lang = progress_data.get("lang", "ar")
        if d.get("status") == "downloading":
            downloaded = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            speed = d.get("speed") or 0
            if total:
                percent = downloaded / total * 100
                progress_data["text"] = _t(
                    "msg_dl_progress",
                    lang,
                    bar=make_progress_bar(percent),
                    percent=f"{percent:.1f}",
                    downloaded=format_size(downloaded, lang),
                    total=format_size(total, lang),
                    speed=format_size(speed, lang),
                )
            else:
                progress_data["text"] = _t(
                    "msg_dl_progress_no_total",
                    lang,
                    downloaded=format_size(downloaded, lang),
                )
        elif d.get("status") == "finished":
            progress_data["text"] = _t("msg_dl_finished", lang)
    return hook


async def run_progress_updates(message, progress_data: dict, stop_event: asyncio.Event):
    from handlers.admin import edit_message_smart
    last_text = ""
    while not stop_event.is_set():
        text = progress_data.get("text", "")
        if text and text != last_text:
            try:
                await edit_message_smart(message, text, reply_markup=None)
                last_text = text
            except Exception:
                pass
        await asyncio.sleep(PROGRESS_UPDATE_SECONDS)


def execute_download(url: str, mode: str, job_dir: Path, progress_data: dict, resolution: str = "720"):
    opts = get_ydl_options(job_dir, progress_data, mode, resolution, use_cookies=True, url=url)
    used_cookies = "cookiefile" in opts

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=True)
    except Exception as e:
        if _should_retry_without_cookies(url, e, used_cookies):
            _mark_cookies_temporarily_bad()
            logger.warning(f"Download failed with cookies, retrying without cookies: {e}")
            fallback_opts = get_ydl_options(job_dir, progress_data, mode, resolution, use_cookies=False, url=url)
            with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                return ydl.extract_info(url, download=True)
        logger.error(f"Download failed for {url}: {e}")
        raise


def download_thumbnail_safely(thumb_url: str, output_path: Path) -> Path | None:
    from utils.helpers import is_public_host
    try:
        if not thumb_url or not is_public_host(urlparse(thumb_url).hostname or ""):
            return None
        req = urllib.request.Request(
            thumb_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
            },
        )
        with urllib.request.urlopen(req, timeout=6) as response:
            data = response.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            return None
        output_path.write_bytes(data)
        return output_path if output_path.exists() else None
    except Exception:
        return None


def _run_health_probe():
    test_url = "https://www.youtube.com/watch?v=BaW_jenozKc"
    opts = get_ydl_options(mode="video", use_cookies=True, url=test_url)
    opts["skip_download"] = True
    opts["extract_flat"] = False
    opts.pop("format", None)
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(test_url, download=False)


async def youtube_health_monitor(app: Application):
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            if not cookie_file_is_usable(COOKIES_FILE, require_youtube=True):
                await alert_admins_live(
                    app.bot,
                    "⚠️ <b>تنبيه من السيرفر:</b>\nملف <code>cookies.txt</code> غير صالح أو انتهت صلاحية كوكيز يوتيوب فيه. أرسل ملف <code>cookies.txt</code> الجديد مباشرة هنا في المحادثة لتحديثه.",
                )
                continue
            await loop.run_in_executor(EXECUTOR, _run_health_probe)
        except Exception as e:
            err_msg = str(e).lower()
            if "sign in" in err_msg or "cookie" in err_msg or "not a bot" in err_msg:
                await alert_admins_live(
                    app.bot,
                    "⚠️ <b>تنبيه من السيرفر:</b>\nيوتيوب يطلب تسجيل الدخول (أو الـ IP محظور). يرجى تجديد ملف <code>cookies.txt</code> أو التحقق من <code>PROXY_URL</code>.",
                )