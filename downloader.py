from __future__ import annotations

import logging
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path

import requests
import yt_dlp

from config import AppConfig

LOGGER = logging.getLogger("tg-dlp.download")

QUALITY_MAP = {
    "SD(480p)": "bestvideo[height<=480]",
    "HD(720p)": "bestvideo[height<=720]",
    "Best": "bestvideo",
    "FullHD(1080p)": "bestvideo[height<=1080]",
    "2K(1440p)": "bestvideo[height<=1440]",
    "4K(2160p)": "bestvideo[height<=2160]",
    "8K(4320p)": "bestvideo[height<=4320]",
}
CODEC_MAP = {
    "Best": "",
    "AVC (h.264)": "[vcodec^=avc1]",
}

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp", ".tiff"}
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".flv"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac"}
TEMP_SUFFIXES = {".part", ".ytdl", ".temp", ".tmp"}


@dataclass(slots=True)
class DownloadResult:
    files: list[Path]
    folder: Path
    title: str = ""
    kind: str = "media"


class YDLLogger:
    def debug(self, message: str) -> None:
        if message and message.strip():
            # yt-dlp sends ordinary status chatter through debug(); keep useful lines only.
            if "Destination:" in message or "Merging formats" in message or "[download]" in message:
                LOGGER.info(message.strip())

    def warning(self, message: str) -> None:
        LOGGER.warning(message.strip())

    def error(self, message: str) -> None:
        LOGGER.error(message.strip())


def _profile_path(config: AppConfig, browser: str) -> Path | None:
    configured = config.waterfox_profile if browser == "waterfox" else config.librewolf_profile
    if configured:
        return Path(configured).expanduser()
    home = Path.home()
    candidates: list[Path] = []
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA", home))
        candidates = [appdata / "Waterfox", appdata / "LibreWolf"]
    elif os.uname().sysname == "Darwin":
        support = home / "Library" / "Application Support"
        candidates = [support / "Waterfox", support / "LibreWolf"]
    else:
        candidates = [home / ".waterfox", home / ".librewolf"]
    candidate = candidates[0 if browser == "waterfox" else 1]
    return candidate if candidate.exists() else None


def cookie_option(config: AppConfig, browser: str) -> tuple | None:
    browser = (browser or "none").lower().strip()
    if browser in {"", "none", "off"}:
        return None
    if browser in {"waterfox", "librewolf"}:
        profile = _profile_path(config, browser)
        if profile is None:
            raise RuntimeError(
                f"Не найден профиль {browser}. Укажи {browser.upper()}_PROFILE в token.env."
            )
        # yt-dlp reads these Firefox-compatible browsers using Firefox cookie storage.
        return ("firefox", str(profile), None, None)
    if browser not in {"firefox", "chrome", "brave"}:
        raise RuntimeError(f"Неизвестный браузер для cookies: {browser}")
    return (browser, None, None, None)


def build_ydl_options(config: AppConfig, prefs: dict, job_dir: Path, progress_callback=None,
                      host_cookie_browser: str = "none") -> dict:
    """Translate the exact quality/codec/audio controls from Universal Downloader."""
    options = {
        "outtmpl": str(job_dir / "%(title).160B [%(id)s].%(ext)s"),
        "quiet": True,
        "no_warnings": False,
        "noprogress": True,
        "logger": YDLLogger(),
        "overwrites": False,
        "continuedl": True,
        "windowsfilenames": os.name == "nt",
        "writethumbnail": False,
        "ignoreerrors": False,
        "merge_output_format": "mp4",
        "playlistend": max(1, config.max_files_per_job),
    }

    if config.proxy:
        options["proxy"] = config.proxy

    if prefs.get("audio_only"):
        options["format"] = "bestaudio/best"
        options["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    else:
        quality = QUALITY_MAP.get(prefs.get("quality", "Best"), "bestvideo")
        codec = prefs.get("codec", "Best")
        if codec == "AVC (h.264)":
            video_selector = f"{quality}[vcodec^=avc1]"
            options["format"] = f"{video_selector}+bestaudio/{video_selector}/best"
        elif codec == "VP9 / AV1":
            vp9 = f"{quality}[vcodec^=vp9]"
            av1 = f"{quality}[vcodec^=av01]"
            options["format"] = f"{vp9}+bestaudio/{av1}+bestaudio/{quality}+bestaudio/best"
        else:
            options["format"] = f"{quality}+bestaudio/best"

    if progress_callback:
        def progress_hook(data):
            if data.get("status") == "downloading":
                raw = data.get("_percent_str") or data.get("percent")
                if raw is not None:
                    try:
                        clean = re.sub(r"\x1b\[[0-9;]*m", "", str(raw)).replace("%", "").strip()
                        progress_callback(max(0, min(100, int(float(clean)))))
                    except (TypeError, ValueError):
                        pass
            elif data.get("status") == "finished":
                progress_callback(100)
        options["progress_hooks"] = [progress_hook]

    # The browser is selected by the host console and shared by every Telegram client.
    cookie = cookie_option(config, host_cookie_browser)
    if cookie:
        options["cookiesfrombrowser"] = cookie
    return options


def _is_tiktok_host(host: str | None) -> bool:
    host = (host or "").lower().split(":", 1)[0]
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def _is_tiktok_photo_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if not _is_tiktok_host(parsed.hostname):
        return False
    # TikTok photo-mode links use /@username/photo/<post-id>.
    return bool(re.search(r"/(?:@[\w.-]+|share)/photo/\d+(?:/|$)", parsed.path, re.IGNORECASE))


def _resolve_tiktok_short_url(url: str, config: AppConfig) -> str:
    """Resolve TikTok share links so photo posts can be routed to gallery-dl."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    short_link = host in {"vm.tiktok.com", "vt.tiktok.com"} or parsed.path.startswith("/t/")
    if not short_link:
        return url

    proxies = {"http": config.proxy, "https": config.proxy} if config.proxy else None
    try:
        response = requests.get(
            url, allow_redirects=True, stream=True, timeout=(10, 20), proxies=proxies,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36"},
        )
        final_url = response.url
        response.close()
        return final_url if _is_tiktok_host(urllib.parse.urlparse(final_url).hostname) else url
    except requests.RequestException as exc:
        LOGGER.info("Could not pre-resolve TikTok share URL (%s); passing original URL to extractor", exc)
        return url


def _gallery_dl_cookie_args(config: AppConfig, browser: str) -> list[str]:
    browser = (browser or "none").lower().strip()
    if browser in {"", "none", "off"}:
        return []
    if browser in {"firefox", "chrome", "brave", "librewolf"}:
        if browser == "librewolf" and config.librewolf_profile:
            return ["--cookies-from-browser", f"librewolf:{Path(config.librewolf_profile).expanduser()}"]
        return ["--cookies-from-browser", browser]
    if browser == "waterfox":
        profile = _profile_path(config, browser)
        if profile is None:
            raise RuntimeError(
                "Не найден профиль Waterfox. Укажи WATERFOX_PROFILE в token.env "
                "или запусти Waterfox хотя бы один раз."
            )
        # Waterfox uses Firefox-compatible cookies.sqlite; gallery-dl reads it as Firefox.
        return ["--cookies-from-browser", f"firefox:{profile}"]
    raise RuntimeError(f"Неизвестный браузер cookies для gallery-dl: {browser}")


def _download_tiktok_photo_post(
    url: str, config: AppConfig, job_dir: Path, host_cookie_browser: str = "none"
) -> DownloadResult:
    """Download all still images from a TikTok photo carousel using gallery-dl."""
    command = [
        sys.executable, "-m", "gallery_dl", "--config-ignore", "--no-colors",
        "--quiet", "--directory", str(job_dir), "--filename", "{num:>03}.{extension}",
        "--retries", "3", "--http-timeout", "30",
        "-o", "extractor.tiktok.audio=false",
        "-o", "extractor.tiktok.videos=false",
    ]
    if config.proxy:
        command.extend(["--proxy", config.proxy])
    command.extend(_gallery_dl_cookie_args(config, host_cookie_browser))
    command.append(url)

    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=600, check=False,
    )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("TikTok слишком долго отдавал фотографии. Попробуй повторить загрузку позже.") from exc

    output = "\n".join(part for part in (completed.stdout, completed.stderr) if part).strip()
    if completed.returncode != 0:
        lowered = output.lower()
        if "no module named gallery_dl" in lowered or "no module named gallery-dl" in lowered:
            raise RuntimeError("Для скачивания TikTok-фотографий не установлен gallery-dl. Выполни: pip install -U gallery-dl")
        if "login required" in lowered or "authorization" in lowered or "403" in lowered or "cookies" in lowered:
            raise RuntimeError(
                "TikTok не разрешил получить фотографии. Проверь доступность публикации и cookies хоста "
                "(команда cookie firefox/chrome/brave/waterfox/librewolf)."
            )
        if "429" in lowered or "too many requests" in lowered:
            raise RuntimeError("TikTok временно ограничил запросы. Подожди немного и попробуй снова.")
        detail = output[-1200:] if output else f"gallery-dl завершился с кодом {completed.returncode}"
        raise RuntimeError("Не удалось получить фотографии из TikTok. Подробности: " + detail)

    files = [
        path for path in job_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
        and path.suffix.lower() not in TEMP_SUFFIXES
    ]
    files.sort(key=lambda item: item.name.casefold())
    if not files:
        raise RuntimeError(
            "TikTok не вернул изображения. Возможно, публикация удалена, закрыта, "
            "недоступна в твоём регионе или требует cookies авторизованного хоста."
        )

    LOGGER.info("TikTok photo post downloaded | images=%s | host_cookies=%s | folder=%s",
                len(files), host_cookie_browser, job_dir)
    return DownloadResult(files=files, folder=job_dir, title="TikTok photo post", kind="photo_gallery")


def _download_direct_image(url: str, config: AppConfig, job_dir: Path) -> Path | None:
    parsed = urllib.parse.urlparse(url)
    if Path(parsed.path).suffix.lower() not in IMAGE_EXTENSIONS:
        return None
    proxies = {"http": config.proxy, "https": config.proxy} if config.proxy else None
    headers = {"User-Agent": "Mozilla/5.0 (compatible; tg-dlp/1.0)"}
    response = requests.get(url, stream=True, timeout=(15, 120), proxies=proxies, headers=headers)
    response.raise_for_status()
    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
    if content_type and not content_type.startswith("image/"):
        return None
    suffix = Path(parsed.path).suffix.lower()
    if not suffix:
        suffix = mimetypes.guess_extension(content_type) or ".jpg"
    file_path = job_dir / f"image{suffix}"
    with file_path.open("wb") as target:
        for chunk in response.iter_content(chunk_size=1024 * 256):
            if chunk:
                target.write(chunk)
    return file_path


def download_url(url: str, config: AppConfig, prefs: dict, job_id: str | None = None,
                 progress_callback=None, host_cookie_browser: str = "none") -> DownloadResult:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Нужна корректная ссылка, начинающаяся с http:// или https://")

    folder_name = job_id or uuid.uuid4().hex[:12]
    job_dir = config.download_dir / folder_name
    job_dir.mkdir(parents=True, exist_ok=True)

    # TikTok photo-mode posts are not supported by yt-dlp. Resolve short share
    # links first, then use gallery-dl for the full image carousel.
    resolved_url = _resolve_tiktok_short_url(url, config)
    if _is_tiktok_photo_url(resolved_url):
        return _download_tiktok_photo_post(resolved_url, config, job_dir, host_cookie_browser)

    direct_image = _download_direct_image(url, config, job_dir)
    if direct_image:
        return DownloadResult(files=[direct_image], folder=job_dir, title=direct_image.name)

    options = build_ydl_options(config, prefs, job_dir, progress_callback, host_cookie_browser)
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)

    files = [
        path for path in job_dir.iterdir()
        if path.is_file() and path.suffix.lower() not in TEMP_SUFFIXES
        and not path.name.endswith((".description", ".json", ".txt", ".jpg.webp"))
    ]
    files.sort(key=lambda item: item.name.casefold())
    if not files:
        raise RuntimeError("yt-dlp завершился, но не вернул готовых файлов.")
    title = info.get("title", "") if isinstance(info, dict) else ""
    return DownloadResult(files=files, folder=job_dir, title=title)


def cleanup_job(folder: Path) -> None:
    try:
        shutil.rmtree(folder, ignore_errors=True)
    except OSError:
        LOGGER.warning("Не удалось удалить временную папку %s", folder)
