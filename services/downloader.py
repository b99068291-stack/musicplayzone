import os
import shutil
import logging
import asyncio
import urllib.request
import yt_dlp
from pathlib import Path
from urllib.parse import urlparse
from telegram.ext import Application
from core.config import BASE_DOWNLOAD_DIR, COOKIES_FILE, LOCAL_API_URL, PROGRESS_UPDATE_SECONDS, EXECUTOR
from utils.helpers import cookie_file_is_usable, alert_admins_live, make_progress_bar, format_size
from locales.language import _t

logger = logging.getLogger("PlayZoneEnterpriseBot")

YTDLP_CACHE_DIR = BASE_DOWNLOAD_DIR / ".yt_cache"

_YT_FALLBACK_TRIGGERS = (
    "sign in",
    "not a bot",
    "403",
    "forbidden",
    "cookie",
    "po token",
    "requested format is not available",
    "http error",
    "unable to download",
    "fragment",
)


def _is_youtube_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return any(d in host for d in ("youtube.com", "youtu.be", "youtube-nocookie.com"))


def _build_youtube_extractor_args(has_cookies: bool, client_tier: int = 0) -> dict:
    if has_cookies:
        clients = ["tv", "web_safari", "mweb", "web"]
    elif client_tier == 1:
        clients = ["ios", "android_vr", "web_embedded", "tv"]
    else:
        clients = ["android_vr", "tv", "web_safari", "mweb"]
    return {
        "youtube": {
            "player_client": clients,
        }
    }


def _ensure_cache_dir() -> str | bool:
    try:
        YTDLP_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        return str(YTDLP_CACHE_DIR)
    except Exception:
        return False


def get_ydl_options(
    job_dir: Path | None = None,
    progress_data: dict | None = None,
    mode: str = "video",
    resolution: str = "720",
    use_cookies: bool = True,
    outtmpl: str | Path | None = None,
    progress_hook=None,
    extract_mp3: bool = False,
    max_fs_override: str | None = None,
    url: str = "",
    client_tier: int = 0,
    for_web: bool = False,
):
    has_cookies = use_cookies and cookie_file_is_usable(COOKIES_FILE)

    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "playlist_items": "1",
        "retries": 10,
        "fragment_retries": 10,
        "extractor_retries": 5,
        "file_access_retries": 5,
        "socket_timeout": 30,
        "cachedir": _ensure_cache_dir(),
        "updatetime": False,
        "concurrent_fragment_downloads": 16,
        "buffersize": 1024 * 1024,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "js_runtimes": {"deno": {}, "node": {}},
        "remote_components": ["ejs:github"],
        "extractor_args": _build_youtube_extractor_args(has_cookies, client_tier),
        "http_headers": {
            "Accept-Language": "en-US,en;q=0.9",
        },
    }

    if _is_youtube_url(url):
        opts["http_chunk_size"] = 10 * 1024 * 1024

    proxy_url = os.getenv("PROXY_URL", "").strip()
    if proxy_url:
        opts["proxy"] = proxy_url
    else:
        # إجبار الاتصال عبر IPv4 لتجنب حظر نطاقات IPv6 في السيرفرات السحابية
        opts["source_address"] = "0.0.0.0"

    # تفعيل aria2c (16 اتصالاً متوازياً) لتسريع التحميل بشكل كبير
    # يُعطَّل تلقائياً فقط إذا كان البروكسي من نوع socks لأن aria2c لا يدعم socks
    if shutil.which("aria2c") and not proxy_url.lower().startswith("socks"):
        aria2_args = [
            "-x", "16",
            "-s", "16",
            "-k", "1M",
            "--file-allocation=none",
            "--max-connection-per-server=16",
            "--min-split-size=1M",
        ]
        if proxy_url:
            aria2_args.extend(["--all-proxy", proxy_url])
        opts["external_downloader"] = {"default": "aria2c"}
        opts["external_downloader_args"] = {"aria2c": aria2_args}

    if max_fs_override:
        max_fs = max_fs_override
        video_max_fs = "43M" if max_fs_override in ("49M", "50M") else max_fs_override
    elif not LOCAL_API_URL:
        max_fs = "50M"
        video_max_fs = "43M"
    else:
        max_fs = "2000M"
        video_max_fs = "1900M"

    if mode == "raw_audio":
        if for_web:
            opts["format"] = (
                f"bestaudio[acodec=opus][filesize<?{max_fs}]/"
                f"bestaudio[ext=m4a][filesize<?{max_fs}]/"
                f"bestaudio/best"
            )
        else:
            opts["format"] = "bestaudio/best"
    elif mode == "audio":
        opts["format"] = "bestaudio/best"
        if extract_mp3:
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
    elif mode == "raw_video" or resolution == "best":
        opts["format"] = (
            f"bestvideo[vcodec^=avc1][filesize<?{video_max_fs}]+bestaudio[acodec^=mp4a]/"
            f"best[ext=mp4][filesize<?{max_fs}]/"
            f"bestvideo+bestaudio/best"
        )
        opts["merge_output_format"] = "mp4"
        opts["postprocessor_args"] = {"ffmpeg": ["-c:a", "aac", "-b:a", "320k"]}
    else:
        target_res = resolution if resolution and str(resolution).isdigit() else "720"
        audio_bitrate = "192k" if for_web else "320k"
        opts["format"] = (
            f"bestvideo[vcodec^=avc1][height<={target_res}][filesize<?{video_max_fs}]+bestaudio[acodec^=mp4a]/"
            f"best[ext=mp4][height<={target_res}][filesize<?{max_fs}]/"
            f"bestvideo+bestaudio/best"
        )
        opts["merge_output_format"] = "mp4"
        opts["postprocessor_args"] = {"ffmpeg": ["-c:a", "aac", "-b:a", audio_bitrate]}

    if has_cookies:
        opts["cookiefile"] = str(COOKIES_FILE)

    if outtmpl:
        opts["outtmpl"] = str(outtmpl)
    elif job_dir:
        opts["outtmpl"] = str(job_dir / "playzone_stream.%(ext)s")

    if progress_hook is not None:
        opts["progress_hooks"] = [progress_hook]
    elif progress_data is not None:
        opts["progress_hooks"] = [download_hook(progress_data)]

    return opts


def _is_yt_retryable_error(url: str, err: Exception) -> bool:
    if not _is_youtube_url(url):
        return False
    msg = str(err).lower()
    return any(trigger in msg for trigger in _YT_FALLBACK_TRIGGERS)


def _cleanup_partial_files(job_dir: Path | None, outtmpl: str | Path | None = None):
    if job_dir and job_dir.exists():
        for p in job_dir.iterdir():
            if p.is_file() and p.name.startswith("playzone_stream"):
                try:
                    p.unlink(missing_ok=True)
                except Exception:
                    pass
    if outtmpl:
        try:
            out_path = Path(outtmpl)
            prefix = out_path.name.split(".")[0]
            if prefix and out_path.parent.exists():
                for p in out_path.parent.glob(f"{prefix}.*"):
                    if p.is_file():
                        p.unlink(missing_ok=True)
        except Exception:
            pass


def extract_metadata(url: str):
    opts = get_ydl_options(mode="video", use_cookies=True, url=url)
    opts["skip_download"] = True
    opts["extract_flat"] = False
    opts.pop("format", None)
    opts.pop("merge_output_format", None)
    opts.pop("postprocessor_args", None)
    opts.pop("external_downloader", None)
    opts.pop("external_downloader_args", None)
    used_cookies = "cookiefile" in opts

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    except Exception as e:
        if not _is_yt_retryable_error(url, e):
            raise
        fallback_tier = 0 if used_cookies else 1
        logger.warning(f"Metadata failed (cookies={used_cookies}), retrying fallback tier={fallback_tier}: {e}")
        fallback_opts = get_ydl_options(mode="video", use_cookies=False, url=url, client_tier=fallback_tier)
        fallback_opts["skip_download"] = True
        fallback_opts["extract_flat"] = False
        fallback_opts.pop("format", None)
        fallback_opts.pop("merge_output_format", None)
        fallback_opts.pop("postprocessor_args", None)
        fallback_opts.pop("external_downloader", None)
        fallback_opts.pop("external_downloader_args", None)
        with yt_dlp.YoutubeDL(fallback_opts) as ydl:
            return ydl.extract_info(url, download=False)


def search_youtube(query: str, limit: int = 30):
    opts = {
        "quiet": True,
        "extract_flat": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "nocheckcertificate": True,
        "socket_timeout": 20,
        "cachedir": _ensure_cache_dir(),
    }
    proxy_url = os.getenv("PROXY_URL", "").strip()
    if proxy_url:
        opts["proxy"] = proxy_url
    else:
        opts["source_address"] = "0.0.0.0"

    if cookie_file_is_usable(COOKIES_FILE):
        opts["cookiefile"] = str(COOKIES_FILE)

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


def execute_download(
    url: str,
    mode: str,
    job_dir: Path | None,
    progress_data: dict | None,
    resolution: str = "720",
    outtmpl: str | Path | None = None,
    progress_hook=None,
    extract_mp3: bool = False,
    max_fs_override: str | None = None,
    for_web: bool = False,
):
    opts = get_ydl_options(
        job_dir=job_dir,
        progress_data=progress_data,
        mode=mode,
        resolution=resolution,
        use_cookies=True,
        outtmpl=outtmpl,
        progress_hook=progress_hook,
        extract_mp3=extract_mp3,
        max_fs_override=max_fs_override,
        url=url,
        client_tier=0,
        for_web=for_web,
    )
    used_cookies = "cookiefile" in opts

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=True)
    except Exception as e:
        if _is_yt_retryable_error(url, e):
            _cleanup_partial_files(job_dir, outtmpl)
            fallback_tier = 0 if used_cookies else 1
            logger.warning(f"Download failed (cookies={used_cookies}), retrying fallback tier={fallback_tier}: {e}")
            fallback_opts = get_ydl_options(
                job_dir=job_dir,
                progress_data=progress_data,
                mode=mode,
                resolution=resolution,
                use_cookies=False,
                outtmpl=outtmpl,
                progress_hook=progress_hook,
                extract_mp3=extract_mp3,
                max_fs_override=max_fs_override,
                url=url,
                client_tier=fallback_tier,
                for_web=for_web,
            )
            try:
                with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                    return ydl.extract_info(url, download=True)
            except Exception as e2:
                if used_cookies and _is_yt_retryable_error(url, e2):
                    _cleanup_partial_files(job_dir, outtmpl)
                    logger.warning(f"Fallback tier=0 failed, retrying tier=1: {e2}")
                    tier1_opts = get_ydl_options(
                        job_dir=job_dir,
                        progress_data=progress_data,
                        mode=mode,
                        resolution=resolution,
                        use_cookies=False,
                        outtmpl=outtmpl,
                        progress_hook=progress_hook,
                        extract_mp3=extract_mp3,
                        max_fs_override=max_fs_override,
                        url=url,
                        client_tier=1,
                        for_web=for_web,
                    )
                    with yt_dlp.YoutubeDL(tier1_opts) as ydl:
                        return ydl.extract_info(url, download=True)
                logger.error(f"Download fallback failed for {url}: {e2}")
                raise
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
    url = "https://www.youtube.com/watch?v=BaW_jenozKc"
    opts = get_ydl_options(mode="video", use_cookies=True, url=url)
    opts["skip_download"] = True
    opts["extract_flat"] = False
    opts.pop("format", None)
    opts.pop("merge_output_format", None)
    opts.pop("postprocessor_args", None)
    opts.pop("external_downloader", None)
    opts.pop("external_downloader_args", None)
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


async def youtube_health_monitor(app: Application):
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(6 * 3600)
        try:
            if not cookie_file_is_usable(COOKIES_FILE):
                await alert_admins_live(
                    app.bot,
                    "⚠️ <b>تنبيه من السيرفر:</b>\nملف `cookies.txt` غير صالح أو انتهت صلاحيته. يرجى تجديده عبر الأمر /setcookie لمنع توقف التحميل.",
                )
                continue
            await loop.run_in_executor(EXECUTOR, _run_health_probe)
        except Exception as e:
            err_msg = str(e).lower()
            if "sign in" in err_msg or "cookie" in err_msg or "not a bot" in err_msg:
                await alert_admins_live(
                    app.bot,
                    "⚠️ <b>تنبيه من السيرفر:</b>\nيوتيوب يطلب تسجيل الدخول. ملف الكوكيز الحالي محظور.",
                )