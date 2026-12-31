import os
import re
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

_PROXY_RETRY_TRIGGERS = _YT_FALLBACK_TRIGGERS + (
    "proxy",
    "tunnel",
    "timed out",
    "timeout",
    "connection",
    "reset by peer",
    "407",
    "429",
    "502",
    "503",
)

_BAD_COOKIE_STATE = {"mtime": 0.0, "until": 0.0}
_ACTIVE_PROXY_INDEX = 0


def _get_proxy_list() -> list[str]:
    raw = os.getenv("PROXY_URL", "").strip()
    if not raw:
        return []
    return [p.strip() for p in re.split(r"[\s,]+", raw) if p.strip()]


def _mask_proxy(proxy_url: str) -> str:
    try:
        parsed = urlparse(proxy_url)
        return f"{parsed.hostname}:{parsed.port}"
    except Exception:
        return "proxy"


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
            print("✅ تم تحميل cookies.txt من المتغير البيئي YOUTUBE_COOKIES_B64 بنجاح.", flush=True)
    except Exception as e:
        print(f"⚠️ فشل فك تشفير YOUTUBE_COOKIES_B64: {e}", flush=True)


bootstrap_cookies_from_env()
_BOOT_PROXIES = _get_proxy_list()
if _BOOT_PROXIES:
    print(f"🌐 تم تفعيل PROXY_URL بعدد {len(_BOOT_PROXIES)} بروكسي للتبديل التلقائي.", flush=True)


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


def _build_extractor_args() -> dict:
    args = {}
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
    proxy_override: str | None = None,
):
    is_yt = _is_youtube_url(url) if url else True
    allow_cookies = use_cookies and (not is_yt or not _cookies_temporarily_skipped())
    has_cookies = allow_cookies and cookie_file_is_usable(COOKIES_FILE, require_youtube=is_yt)

    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "playlist_items": "1",
        "retries": 4,
        "fragment_retries": 4,
        "extractor_retries": 1,
        "file_access_retries": 3,
        "socket_timeout": 15,
        "cachedir": str(YTDLP_CACHE_DIR),
        "concurrent_fragment_downloads": 10,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "js_runtimes": {"deno": {}, "node": {}},
        "remote_components": ["ejs:github"],
        "http_headers": {
            "Accept-Language": "en-US,en;q=0.9",
        },
    }

    extractor_args = _build_extractor_args()
    if extractor_args:
        opts["extractor_args"] = extractor_args

    chosen_proxy = proxy_override
    if chosen_proxy is None and is_yt:
        proxies = _get_proxy_list()
        if proxies:
            chosen_proxy = proxies[_ACTIVE_PROXY_INDEX % len(proxies)]

    if chosen_proxy:
        opts["proxy"] = chosen_proxy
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


def _should_rotate_proxy(err: Exception) -> bool:
    msg = str(err).lower()
    return any(trigger in msg for trigger in _PROXY_RETRY_TRIGGERS)


def _run_with_proxy_rotation(url: str, download: bool, build_opts_fn):
    global _ACTIVE_PROXY_INDEX
    proxies = _get_proxy_list() if _is_youtube_url(url) else []

    if not proxies:
        opts = build_opts_fn(True, "")
        used_cookies = "cookiefile" in opts
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=download)
        except Exception as e:
            if _should_retry_without_cookies(url, e, used_cookies):
                _mark_cookies_temporarily_bad()
                logger.warning(f"Failed with cookies, retrying without cookies: {e}")
                fallback_opts = build_opts_fn(False, "")
                with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                    return ydl.extract_info(url, download=download)
            raise

    start_idx = _ACTIVE_PROXY_INDEX % len(proxies)
    last_err = None

    for offset in range(len(proxies)):
        idx = (start_idx + offset) % len(proxies)
        proxy = proxies[idx]
        proxy_tag = _mask_proxy(proxy)

        opts = build_opts_fn(True, proxy)
        used_cookies = "cookiefile" in opts
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                result = ydl.extract_info(url, download=download)
                _ACTIVE_PROXY_INDEX = idx
                return result
        except Exception as e:
            last_err = e
            if _should_retry_without_cookies(url, e, used_cookies):
                _mark_cookies_temporarily_bad()
                logger.warning(f"[{proxy_tag}] Failed with cookies, retrying without cookies")
                try:
                    fallback_opts = build_opts_fn(False, proxy)
                    with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                        result = ydl.extract_info(url, download=download)
                        _ACTIVE_PROXY_INDEX = idx
                        return result
                except Exception as e2:
                    last_err = e2

            if _should_rotate_proxy(last_err) and offset < len(proxies) - 1:
                logger.warning(f"[{proxy_tag}] Blocked/Failed, rotating to next proxy ({offset + 2}/{len(proxies)})")
                continue
            break

    raise last_err


def extract_metadata(url: str):
    def _build(use_cookies: bool, proxy: str):
        opts = get_ydl_options(mode="video", use_cookies=use_cookies, url=url, proxy_override=proxy)
        opts["skip_download"] = True
        opts["extract_flat"] = False
        opts.pop("format", None)
        return opts

    return _run_with_proxy_rotation(url, download=False, build_opts_fn=_build)


def search_youtube(query: str, limit: int = 30):
    opts = {
        "quiet": True,
        "extract_flat": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "nocheckcertificate": True,
        "cachedir": str(YTDLP_CACHE_DIR),
        "socket_timeout": 15,
        "source_address": "0.0.0.0",
    }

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
    def _build(use_cookies: bool, proxy: str):
        return get_ydl_options(job_dir, progress_data, mode, resolution, use_cookies=use_cookies, url=url, proxy_override=proxy)

    try:
        return _run_with_proxy_rotation(url, download=True, build_opts_fn=_build)
    except Exception as e:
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
    return extract_metadata(test_url)


async def youtube_health_monitor(app: Application):
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            if not cookie_file_is_usable(COOKIES_FILE, require_youtube=True) and not _get_proxy_list():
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