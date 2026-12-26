import os
import uuid
import shutil
import logging
import asyncio
import tempfile
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse
import yt_dlp
from telegram.ext import Application
from core.config import COOKIES_FILE, LOCAL_API_URL, PROGRESS_UPDATE_SECONDS, EXECUTOR
from utils.helpers import cookie_file_is_usable, alert_admins_live, make_progress_bar, format_size
from locales.language import _t

logger = logging.getLogger("PlayZoneEnterpriseBot")


def _is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(
        d in host
        for d in ("youtube.com", "youtu.be", "youtube-nocookie.com")
    )


def _is_youtube_retryable_error(err: Exception) -> bool:
    msg = str(err).lower()
    markers = (
        "sign in to confirm",
        "not a bot",
        "cookies",
        "login required",
        "requested format is not available",
        "this video is not available",
        "failed to extract",
        "http error 403",
        "http error 429",
    )
    return any(m in msg for m in markers)


def _build_youtube_extractor_args(clients: list[str], use_cookies: bool) -> dict:
    yt_args = {"player_client": list(clients)}
    po_token = os.getenv("YT_PO_TOKEN", "").strip()
    if po_token:
        yt_args["po_token"] = [p.strip() for p in po_token.split(",") if p.strip()]
    visitor_data = os.getenv("YT_VISITOR_DATA", "").strip()
    if visitor_data and not use_cookies:
        yt_args["visitor_data"] = [visitor_data]
    return yt_args


@contextmanager
def _temp_cookiefile(source: Path, domain_filter: str | None = None):
    """إنشاء نسخة مؤقتة من ملف الكوكيز لكل عملية لمنع تلف الملف الأصلي عند التزامن"""
    if not cookie_file_is_usable(source, domain_filter=domain_filter):
        yield None
        return

    fd, tmp_name = tempfile.mkstemp(prefix="pz_cookies_", suffix=".txt")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(source, tmp_path)
        yield str(tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def get_ydl_options(
    job_dir: Path | None = None,
    progress_data: dict | None = None,
    mode: str = "video",
    resolution: str = "720",
    use_cookies: bool = True,
    cookiefile_override: str | None = None,
    player_clients: list[str] | None = None,
    is_youtube: bool = True,
):
    clients = player_clients or (["web", "web_safari"] if use_cookies else ["android_vr"])
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "playlist_items": "1",
        "retries": 15,
        "fragment_retries": 15,
        "socket_timeout": 45,
        "cachedir": False,
        "concurrent_fragment_downloads": 10,
        "no_check_certificate": True,
        "js_runtimes": {"node": {}},
        "remote_components": ["ejs:github"],
        "extractor_args": {
            "youtube": _build_youtube_extractor_args(clients, use_cookies),
        },
    }

    # لا نفرض User-Agent سطح مكتب على يوتيوب حتى لا يتعارض مع عملاء الهاتف/TV
    if not is_youtube:
        opts["http_headers"] = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        }

    proxy_url = os.getenv("PROXY_URL", "").strip()
    if proxy_url:
        opts["proxy"] = proxy_url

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

    if use_cookies:
        if cookiefile_override:
            opts["cookiefile"] = cookiefile_override
        elif cookie_file_is_usable(COOKIES_FILE):
            opts["cookiefile"] = str(COOKIES_FILE)

    if job_dir:
        opts["outtmpl"] = str(job_dir / "playzone_stream.%(ext)s")
    if progress_data is not None:
        opts["progress_hooks"] = [download_hook(progress_data)]
    return opts


def _build_attempts(url: str) -> list[tuple[bool, list[str], str]]:
    if _is_youtube_url(url):
        attempts = []
        if cookie_file_is_usable(COOKIES_FILE, domain_filter="youtube.com"):
            attempts.append((True, ["web", "web_safari"], "web+كوكيز"))
            attempts.append((True, ["tv"], "tv+كوكيز"))
        attempts.append((False, ["android_vr"], "android_vr"))
        attempts.append((False, ["tv_embedded", "ios", "mweb"], "fallback"))
        return attempts
    has_cookies = cookie_file_is_usable(COOKIES_FILE)
    return [(has_cookies, ["web"], "default")]


def extract_metadata(url: str):
    is_yt = _is_youtube_url(url)
    domain_filter = "youtube.com" if is_yt else None
    last_error = None

    for use_cookies, clients, label in _build_attempts(url):
        try:
            with _temp_cookiefile(COOKIES_FILE, domain_filter=domain_filter) as tmp_cookie:
                if use_cookies and not tmp_cookie:
                    continue
                opts = get_ydl_options(
                    mode="video",
                    use_cookies=use_cookies,
                    cookiefile_override=tmp_cookie,
                    player_clients=clients,
                    is_youtube=is_yt,
                )
                opts["skip_download"] = True
                opts["extract_flat"] = False
                opts.pop("format", None)

                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(url, download=False)
        except Exception as e:
            last_error = e
            if not is_yt or not _is_youtube_retryable_error(e):
                raise
            logger.warning(f"محاولة استخراج البيانات فشلت ({label}): {e}")

    if last_error:
        raise last_error
    raise RuntimeError("فشل استخراج بيانات الرابط")


def search_youtube(query: str, limit: int = 30):
    proxy_url = os.getenv("PROXY_URL", "").strip()
    combined_entries = []
    seen_ids = set()

    for use_cookies in (False, True):
        if use_cookies and not cookie_file_is_usable(COOKIES_FILE, domain_filter="youtube.com"):
            continue
        try:
            with _temp_cookiefile(COOKIES_FILE, domain_filter="youtube.com") as tmp_cookie:
                opts = {
                    "quiet": True,
                    "extract_flat": True,
                    "no_warnings": True,
                    "ignoreerrors": True,
                    "js_runtimes": {"node": {}},
                    "remote_components": ["ejs:github"],
                    "extractor_args": {
                        "youtube": _build_youtube_extractor_args(
                            ["web", "mweb"], use_cookies
                        ),
                    },
                }
                if proxy_url:
                    opts["proxy"] = proxy_url
                if use_cookies and tmp_cookie:
                    opts["cookiefile"] = tmp_cookie

                with yt_dlp.YoutubeDL(opts) as ydl:
                    res = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
                    entries = res.get("entries", []) if res else []
                for entry in entries:
                    if entry and entry.get("id") and entry["id"] not in seen_ids:
                        combined_entries.append(entry)
                        seen_ids.add(entry["id"])
                if combined_entries:
                    break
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
    is_yt = _is_youtube_url(url)
    domain_filter = "youtube.com" if is_yt else None
    last_error = None

    for use_cookies, clients, label in _build_attempts(url):
        try:
            for leftover in job_dir.glob("playzone_stream.*"):
                leftover.unlink(missing_ok=True)

            with _temp_cookiefile(COOKIES_FILE, domain_filter=domain_filter) as tmp_cookie:
                if use_cookies and not tmp_cookie:
                    continue
                opts = get_ydl_options(
                    job_dir=job_dir,
                    progress_data=progress_data,
                    mode=mode,
                    resolution=resolution,
                    use_cookies=use_cookies,
                    cookiefile_override=tmp_cookie,
                    player_clients=clients,
                    is_youtube=is_yt,
                )
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(url, download=True)
        except Exception as e:
            last_error = e
            if not is_yt or not _is_youtube_retryable_error(e):
                raise
            logger.warning(f"محاولة التحميل فشلت ({label}): {e}")

    if last_error:
        raise last_error
    raise RuntimeError("فشل تحميل المقطع")


def download_thumbnail_safely(thumb_url: str, output_path: Path) -> Path | None:
    from utils.helpers import is_public_host

    try:
        if not thumb_url or not is_public_host(urlparse(thumb_url).hostname or ""):
            return None
        req = urllib.request.Request(thumb_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as response:
            data = response.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            return None
        output_path.write_bytes(data)
        return output_path if output_path.exists() else None
    except Exception:
        return None


def _check_youtube_health_sync():
    proxy_url = os.getenv("PROXY_URL", "").strip()
    with _temp_cookiefile(COOKIES_FILE, domain_filter="youtube.com") as tmp_cookie:
        opts = {
            "quiet": True,
            "extract_flat": False,
            "skip_download": True,
            "js_runtimes": {"node": {}},
            "remote_components": ["ejs:github"],
            "extractor_args": {
                "youtube": _build_youtube_extractor_args(["web", "web_safari"], bool(tmp_cookie)),
            },
        }
        if proxy_url:
            opts["proxy"] = proxy_url
        if tmp_cookie:
            opts["cookiefile"] = tmp_cookie

        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info("https://www.youtube.com/watch?v=BaW_jenozKc", download=False)


async def youtube_health_monitor(app: Application):
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            if not cookie_file_is_usable(COOKIES_FILE, domain_filter="youtube.com"):
                await alert_admins_live(
                    app.bot,
                    "⚠️ <b>تنبيه من السيرفر:</b>\nملف `cookies.txt` غير صالح أو انتهت صلاحيته. يرجى تجديده عبر الأمر /setcookie لمنع توقف التحميل.",
                )
                continue
            await asyncio.to_thread(_check_youtube_health_sync)
        except Exception as e:
            if "Sign in" in str(e) or "cookie" in str(e).lower():
                await alert_admins_live(
                    app.bot,
                    "⚠️ <b>تنبيه من السيرفر:</b>\nيوتيوب يطلب تسجيل الدخول. ملف الكوكيز الحالي محظور.",
                )