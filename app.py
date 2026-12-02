import ipaddress
import os
import re
import shutil
import socket
import tempfile
import traceback
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from flask import Flask, Response, jsonify, render_template, request, send_from_directory
import yt_dlp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
COOKIE_FILE = os.path.join(BASE_DIR, "cookies.txt")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

app = Flask(__name__)

ALLOWED_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
}

SUPPORTED_QUALITIES = {"1080", "720", "2160", "audio"}
SUPPORTED_BROWSERS = {"chrome", "edge", "brave", "firefox"}
MAX_FILENAME_LENGTH = 80
RECENT_FILES_LIMIT = 10
PROXY_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def has_ffmpeg() -> bool:
    """Return True if ffmpeg.exe exists locally or ffmpeg is available on PATH."""
    return (
        os.path.exists("ffmpeg.exe")
        or os.path.exists(os.path.join(BASE_DIR, "ffmpeg.exe"))
        or shutil.which("ffmpeg") is not None
    )


def is_supported_host(host: str) -> bool:
    """Return True for supported YouTube, Instagram, and Pinterest hosts."""
    if host in ALLOWED_HOSTS:
        return True
    return (
        host == "pinterest.com"
        or host.endswith(".pinterest.com")
        or host == "pin.it"
        or host.endswith(".pin.it")
    )


def validate_media_url(raw_url: str) -> tuple:
    """Validate that raw_url uses HTTP(S) and targets YouTube, Instagram, or Pinterest."""
    url = (raw_url or "").strip()
    if not url:
        return False, "URL is required."

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False, "Please provide a valid http:// or https:// URL."

    host = (parsed.hostname or "").lower()
    if not is_supported_host(host):
        return (
            False,
            "Only YouTube (youtube.com, youtu.be), Instagram (instagram.com), and Pinterest (pinterest.com, pin.it) URLs are supported.",
        )

    return True, url


def parse_browser(raw_browser) -> tuple:
    """Validate optional browser cookie source."""
    browser = str(raw_browser or "").strip().lower()
    if browser in ("", "none"):
        return True, ""
    if browser not in SUPPORTED_BROWSERS:
        return False, f"Unsupported browser '{browser}'. Choose from: chrome, edge, brave, firefox."
    return True, browser


def apply_cookie_options(opts: dict, browser: str) -> None:
    """Attach cookiefile (if cookies.txt exists) or cookiesfrombrowser to yt_dlp options."""
    if os.path.isfile(COOKIE_FILE):
        opts["cookiefile"] = COOKIE_FILE
    elif browser:
        opts["cookiesfrombrowser"] = (browser,)


def format_duration(duration, fallback: str = "") -> str:
    """Format duration in seconds as MM:SS or HH:MM:SS."""
    if isinstance(duration, (int, float)) and duration >= 0:
        total = int(round(duration))
        hours, remainder = divmod(total, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours > 0:
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"
    return str(fallback or "")


def extract_thumbnail_url(info: dict) -> str:
    """Return primary thumbnail URL or fall back to the last entry in info['thumbnails']."""
    thumb = (info.get("thumbnail") or "").strip()
    if thumb:
        return thumb
    thumbnails = info.get("thumbnails")
    if isinstance(thumbnails, list):
        for entry in reversed(thumbnails):
            if isinstance(entry, dict) and entry.get("url"):
                return str(entry["url"]).strip()
    return ""


def is_safe_proxy_url(raw_url: str) -> tuple:
    """Validate that a thumbnail URL is public HTTP(S) and does not target local/private addresses."""
    url = (raw_url or "").strip()
    if not url:
        return False, "Missing thumbnail URL."
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "Invalid thumbnail URL."

    host = parsed.hostname.lower()
    if host in ("localhost", "localhost.localdomain"):
        return False, "Blocked local thumbnail host."

    try:
        resolved = socket.getaddrinfo(host, None)
        for item in resolved:
            ip = ipaddress.ip_address(item[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False, "Blocked non-public thumbnail address."
    except socket.gaierror:
        return False, "Could not resolve thumbnail host."

    return True, url


def build_download_error_response(exc: yt_dlp.utils.DownloadError):
    """Return a clean JSON error response for yt_dlp DownloadError exceptions."""
    message = str(exc).strip()
    if "no video formats found" in message.lower():
        return (
            jsonify({"status": "error", "error": "This Pinterest link is an image-only Pin, not a video."}),
            400,
        )
    if "ffmpeg" in message.lower() and not has_ffmpeg():
        message = (
            f"{message} (FFmpeg is missing from PATH. Install on Windows with: winget install Gyan.FFmpeg)"
        )
    return jsonify({"status": "error", "error": f"Extraction failed: {message}"}), 400


def sanitize_filename(title: str, video_id: str, ext: str, max_length: int = MAX_FILENAME_LENGTH) -> str:
    """Sanitize a media title to at most max_length characters with the video ID appended."""
    safe_title = yt_dlp.utils.sanitize_filename(title or "", restricted=True)
    clean_title = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]+', "_", safe_title)
    clean_title = re.sub(r"_+", "_", clean_title).strip(" ._-")
    if not clean_title:
        clean_title = "video"

    clean_id = re.sub(r"[^A-Za-z0-9_-]+", "", video_id or "") or "media"
    clean_ext = re.sub(r"[^A-Za-z0-9]+", "", ext or "").lower() or "mp4"

    suffix = f"_{clean_id}.{clean_ext}"
    max_title_len = max(1, max_length - len(suffix))
    truncated_title = clean_title[:max_title_len].rstrip(" ._-") or "video"
    return f"{truncated_title}{suffix}"


def build_ydl_options(quality: str, browser: str, output_dir: str) -> dict:
    """Build yt_dlp options for the requested quality, optional cookies, and target directory."""
    opts = {
        "outtmpl": os.path.join(output_dir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "windowsfilenames": True,
        "restrictfilenames": True,
        "ffmpeg_location": os.getcwd(),
        "quiet": True,
        "no_warnings": True,
    }

    if quality == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    elif quality == "1080":
        opts["format"] = "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best[ext=mp4]/best"
        opts["merge_output_format"] = "mp4"
    elif quality == "720":
        opts["format"] = "bestvideo[height<=720]+bestaudio/best[height<=720]/best[ext=mp4]/best"
        opts["merge_output_format"] = "mp4"
    else:  # "2160" -> best available / 4K MP4
        opts["format"] = (
            "bestvideo[height<=2160]+bestaudio/best[height<=2160]/"
            "bestvideo+bestaudio/best[ext=mp4]/best"
        )
        opts["merge_output_format"] = "mp4"

    apply_cookie_options(opts, browser)

    return opts


def find_output_file(output_dir: str, quality: str) -> str:
    """Locate the final downloaded/post-processed file inside output_dir."""
    candidates = [
        entry.path
        for entry in os.scandir(output_dir)
        if entry.is_file() and not entry.name.endswith((".part", ".ytdl"))
    ]
    if not candidates:
        raise FileNotFoundError("Download finished but no output file was produced.")

    expected_ext = ".mp3" if quality == "audio" else ".mp4"
    for path in candidates:
        if path.lower().endswith(expected_ext):
            return path

    candidates.sort(key=os.path.getmtime, reverse=True)
    return candidates[0]


def list_recent_files(limit: int = RECENT_FILES_LIMIT) -> list:
    """Return metadata for up to `limit` most recently downloaded files in downloads/."""
    entries = []
    for entry in os.scandir(DOWNLOAD_DIR):
        if not entry.is_file() or entry.name == ".gitkeep" or entry.name.endswith((".part", ".ytdl")):
            continue
        stat = entry.stat()
        entries.append((stat.st_mtime, entry.name, stat.st_size))

    entries.sort(key=lambda item: item[0], reverse=True)

    return [
        {
            "name": name,
            "size_mb": round(size_bytes / (1024 * 1024), 2),
            "timestamp": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S"),
        }
        for mtime, name, size_bytes in entries[:limit]
    ]


@app.route("/", methods=["GET"])
def index():
    return render_template(
        "index.html",
        ffmpeg_installed=has_ffmpeg(),
        files=list_recent_files(),
    )


@app.route("/download", methods=["POST"])
def download():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"status": "error", "error": "Request body must be valid JSON."}), 400

    valid, url_or_err = validate_media_url(payload.get("url", ""))
    if not valid:
        return jsonify({"status": "error", "error": url_or_err}), 400

    quality = str(payload.get("quality") or "1080").strip().lower()
    if quality not in SUPPORTED_QUALITIES:
        return (
            jsonify(
                {
                    "status": "error",
                    "error": f"Unsupported quality '{quality}'. Choose from: 1080, 720, 2160, audio.",
                }
            ),
            400,
        )

    browser_ok, browser_or_err = parse_browser(payload.get("browser", ""))
    if not browser_ok:
        return jsonify({"status": "error", "error": browser_or_err}), 400
    browser = browser_or_err

    if quality == "audio" and not has_ffmpeg():
        return (
            jsonify(
                {
                    "status": "error",
                    "error": "FFmpeg is required for MP3 audio extraction. Install it with: winget install Gyan.FFmpeg",
                }
            ),
            400,
        )

    try:
        with tempfile.TemporaryDirectory(dir=DOWNLOAD_DIR) as tmp_dir:
            opts = build_ydl_options(quality, browser, tmp_dir)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url_or_err, download=True)

            if not info:
                return jsonify({"status": "error", "error": "Failed to extract media information."}), 400

            downloaded_path = find_output_file(tmp_dir, quality)
            ext = os.path.splitext(downloaded_path)[1].lstrip(".") or ("mp3" if quality == "audio" else "mp4")
            title = info.get("title") or "Untitled"
            video_id = info.get("id") or "media"

            final_filename = sanitize_filename(title, video_id, ext, max_length=MAX_FILENAME_LENGTH)
            destination = os.path.join(DOWNLOAD_DIR, final_filename)
            shutil.move(downloaded_path, destination)

        return jsonify(
            {
                "status": "success",
                "title": title,
                "filename": final_filename,
                "folder_path": DOWNLOAD_DIR,
                "download_url": f"/downloads/{final_filename}",
            }
        )
    except yt_dlp.utils.DownloadError as exc:
        return build_download_error_response(exc)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"status": "error", "error": f"Unexpected server error: {exc}"}), 500


@app.route("/preview", methods=["POST"])
def preview():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"status": "error", "error": "Request body must be valid JSON."}), 400

    valid, url_or_err = validate_media_url(payload.get("url", ""))
    if not valid:
        return jsonify({"status": "error", "error": url_or_err}), 400

    browser_ok, browser_or_err = parse_browser(payload.get("browser", ""))
    if not browser_ok:
        return jsonify({"status": "error", "error": browser_or_err}), 400

    opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    apply_cookie_options(opts, browser_or_err)

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url_or_err, download=False)

        if not info:
            return jsonify({"status": "error", "error": "Failed to extract media preview."}), 400

        return jsonify(
            {
                "status": "success",
                "title": info.get("title") or "Untitled",
                "thumbnail": extract_thumbnail_url(info),
                "duration_string": format_duration(info.get("duration"), info.get("duration_string", "")),
                "uploader": info.get("uploader") or info.get("channel") or info.get("creator") or "Unknown",
                "extractor_key": info.get("extractor_key") or info.get("extractor") or "",
            }
        )
    except yt_dlp.utils.DownloadError as exc:
        return build_download_error_response(exc)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"status": "error", "error": f"Unexpected server error: {exc}"}), 500


@app.route("/thumbnail-proxy", methods=["GET"])
def thumbnail_proxy():
    ok, url_or_err = is_safe_proxy_url(request.args.get("url", ""))
    if not ok:
        return jsonify({"status": "error", "error": url_or_err}), 400

    req = Request(
        url_or_err,
        headers={
            "User-Agent": PROXY_USER_AGENT,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
    )
    try:
        with urlopen(req, timeout=10) as resp:
            content_type = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
            if not content_type.startswith("image/"):
                return jsonify({"status": "error", "error": "Remote URL did not return an image."}), 400
            image_bytes = resp.read(10 * 1024 * 1024)
            return Response(
                image_bytes,
                status=200,
                mimetype=content_type,
                headers={"Cache-Control": "public, max-age=300"},
            )
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        return jsonify({"status": "error", "error": f"Failed to fetch thumbnail: {exc}"}), 502


@app.errorhandler(500)
def handle_internal_error(err):
    traceback.print_exc()
    return jsonify({"status": "error", "error": f"Internal server error: {err}"}), 500


@app.route("/files", methods=["GET"])
def files():
    return jsonify({"status": "success", "files": list_recent_files()})


@app.route("/downloads/<path:filename>", methods=["GET"])
def serve_download(filename):
    if filename == ".gitkeep":
        return jsonify({"status": "error", "error": "File not available."}), 404
    return send_from_directory(DOWNLOAD_DIR, filename, as_attachment=True)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
