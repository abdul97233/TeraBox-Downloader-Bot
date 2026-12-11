import logging
log = logging.getLogger(__name__)
import asyncio
import os
import re
import shutil
import subprocess
import time
from io import BytesIO
from urllib.parse import parse_qs, urlparse

import aiohttp
import cv2
import requests
from telethon import TelegramClient

# --- Round-robin load balancer for TG_API_BASES ---
_ttl_round_robin_index = 0
_ttl_bases = None
_ttl_lock = asyncio.Lock()


def set_ttl_bases(bases: list[str]):
    """Set the list of TG API base URLs for round-robin balancing."""
    global _ttl_bases
    _ttl_bases = bases


def ttl_next_base() -> str:
    """Return next base URL in round-robin order (thread-safe-ish)."""
    global _ttl_round_robin_index
    if not _ttl_bases:
        return ""
    n = len(_ttl_bases)
    idx = _ttl_round_robin_index % n
    _ttl_round_robin_index += 1
    return _ttl_bases[idx]


async def ttl_next_base_async() -> str:
    """Async-safe round-robin base URL selector."""
    global _ttl_round_robin_index
    async with _ttl_lock:
        if not _ttl_bases:
            return ""
        n = len(_ttl_bases)
        idx = _ttl_round_robin_index % n
        _ttl_round_robin_index += 1
        return _ttl_bases[idx]


VIDEO_EXTENSIONS = (
    # Common
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".wmv", ".m4v",
    ".mpg", ".mpeg", ".3gp", ".ts", ".vob", ".ogv", ".mts", ".m2ts",
    ".divx", ".asf", ".rm", ".rmvb",
    # Mobile / 3GPP
    ".3g2", ".3gp2", ".3gpp2",
    # Flash
    ".f4v", ".f4p", ".swf",
    # MPEG variants
    ".mpe", ".mpv", ".m2v", ".m2p", ".mpg4", ".mpeg1", ".mpeg2", ".mpeg4",
    # QuickTime
    ".qt", ".hdmov",
    # Raw codec streams
    ".h264", ".h265", ".hevc",
    # Camcorder / DVD
    ".mod", ".tod", ".dav", ".hdv",
    # Samsung / Sony
    ".svi",
    # Ogg variants
    ".ogm", ".ogg",
    # Other
    ".amv", ".drc", ".dv", ".roq", ".nsv", ".xvid", ".mng", ".mxg",
    ".tp", ".trp", ".ps", ".pva",
    # Professional / broadcast
    ".mxf", ".yuv", ".viv", ".m4p",
)

PHOTO_EXTENSIONS = (
    # Standard
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
    # High quality / RAW
    ".tiff", ".tif", ".svg", ".ico", ".heic", ".heif", ".avif",
    # RAW camera
    ".raw", ".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2",
    # Other
    ".jpe", ".jfif", ".pjpeg", ".pjp",
    # Bitmap variants
    ".dib", ".rle",
    # Modern formats
    ".jxl", ".jxr",
    # Professional / legacy
    ".tga", ".pcx", ".exr", ".psd", ".xcf",
    # Netpbm family
    ".pnm", ".ppm", ".pgm", ".pbm",
    # OpenGL textures
    ".ktx",
    # Additional camera RAW
    ".pef", ".mrw", ".srf", ".sr2", ".dcr", ".erf",
)

SUPPORTED_EXTENSIONS = VIDEO_EXTENSIONS + PHOTO_EXTENSIONS

WATERMARK_TEXT = "@TERA_NTM_BOT"


def set_watermark_text(text):
    """Live-update the watermark text (used by /configset)."""
    global WATERMARK_TEXT
    text = str(text or "").strip()
    if not text or len(text) > 40 or "'" in text or "\n" in text:
        raise ValueError("Watermark must be 1-40 chars, no quotes/newlines.")
    WATERMARK_TEXT = text
    return WATERMARK_TEXT


def get_watermark_text():
    return WATERMARK_TEXT
FFMPEG_PATH = shutil.which("ffmpeg")
BUNDLE_DIR = os.path.dirname(os.path.abspath(__file__))
FONT_PATH = os.path.join(BUNDLE_DIR, "font.ttf")


def _ensure_font():
    """Download font if not present. Updates FONT_PATH globally."""
    global FONT_PATH
    if os.path.isfile(FONT_PATH):
        return
    font_urls = [
        "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSans/NotoSans-Regular.ttf",
        "https://github.com/dejavu-fonts/dejavu-fonts/raw/main/ttf/DejaVuSans.ttf",
    ]
    for url in font_urls:
        try:
            import urllib.request
            urllib.request.urlretrieve(url, FONT_PATH)
            if os.path.isfile(FONT_PATH) and os.path.getsize(FONT_PATH) > 1000:
                log.info(f"Font downloaded: {FONT_PATH}")
                return
        except Exception as e:
            log.info(f"Font download failed from {url}: {e}")
    # Fallback: try system fonts
    for f in ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
              "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
              "/usr/share/fonts/TTF/DejaVuSans.ttf"]:
        if os.path.isfile(f):
            FONT_PATH = f
            return
    FONT_PATH = None


_ensure_font()


def caption_name(name: str) -> str:
    """Make an API filename safe inside Markdown backticks."""
    return str(name or "file").replace("`", "'")


def add_watermark(input_path: str, job=None) -> str | bool:
    """Add watermark to video using ffmpeg. Returns watermarked file path or False.

    job (optional): utils.jobs job dict — enables /cancel to kill ffmpeg.
    """
    if not FFMPEG_PATH:
        log.info("ffmpeg not found, skipping watermark")
        return False

    output_path = input_path + ".wm.mp4"
    try:
        if FONT_PATH:
            drawtext = (
                f"drawtext=text='{WATERMARK_TEXT}':"
                f"fontfile='{FONT_PATH}':"
                "fontcolor=white@0.7:"
                "fontsize=24:"
                "borderw=2:"
                "bordercolor=black@0.5:"
                "x=10:"
                "y=10"
            )
        else:
            drawtext = (
                f"drawtext=text='{WATERMARK_TEXT}':"
                "fontcolor=white@0.7:"
                "fontsize=24:"
                "borderw=2:"
                "bordercolor=black@0.5:"
                "x=10:"
                "y=10"
            )

        cmd = [
            FFMPEG_PATH, "-y", "-i", input_path,
            "-vf", drawtext,
            "-c:a", "copy",
            "-preset", "veryfast",
            "-crf", "24",
            "-threads", "0",
            output_path,
        ]
        _t0 = time.time()
        if job is not None:
            from utils.jobs import ffmpeg_run
            rc, _out, err = ffmpeg_run(cmd, timeout=300, job=job)
        else:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=300
            )
            rc, err = result.returncode, result.stderr
        if rc == 0 and os.path.isfile(output_path):
            os.replace(output_path, input_path)
            log.info(f"Watermark done in {time.time() - _t0:.0f}s")
            return input_path
        else:
            log.info(f"ffmpeg watermark error: {(err or '')[:200]}")
            if os.path.exists(output_path):
                os.unlink(output_path)
            return False
    except (asyncio.CancelledError, TimeoutError):
        raise
    except Exception as e:
        from utils.logx import safe_exc
        log.info(f"Watermark failed: {safe_exc(e)}")
        if os.path.exists(output_path):
            os.unlink(output_path)
        return False


def get_video_info(file_path: str) -> dict:
    """Extract duration, width, height and thumbnail from a video file using OpenCV."""
    info = {"duration": 0, "width": 0, "height": 0, "thumbnail": None}
    cap = None
    try:
        if not os.path.isfile(file_path) or os.path.getsize(file_path) < 1024:
            return info
        cap = cv2.VideoCapture(file_path)
        if not cap.isOpened():
            return info
        fps = cap.get(cv2.CAP_PROP_FPS)
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        try:
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        except Exception:
            w, h = 0, 0
        try:
            duration = int(frames / fps) if fps and fps > 0 and frames == frames else 0
        except Exception:
            duration = 0
        # Generate thumbnail at 10% of video (unique name: no cross-task clobber)
        try:
            total_frames = int(frames) if frames and frames == frames and frames > 0 else 0
        except Exception:
            total_frames = 0
        if total_frames > 0:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(total_frames * 0.1))
            ret, frame = cap.read()
            if ret and frame is not None:
                base = os.path.basename(file_path)
                safe = "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in base)[:80]
                thumb_path = os.path.join(os.path.dirname(file_path), f"{safe}.thumb.jpg")
                if cv2.imwrite(thumb_path, frame):
                    info["thumbnail"] = thumb_path
        info.update({"duration": duration, "width": w, "height": h})
    except Exception as e:
        from utils.logx import safe_exc
        log.info(f"get_video_info error: {safe_exc(e)}")
    finally:
        try:
            if cap is not None:
                cap.release()
        except Exception:
            pass
    return info


def escape_markdown(text: str) -> str:
    """Escape Telegram legacy Markdown ("Markdown", not MarkdownV2).

    Legacy mode only parses *, _, ` and [..](..) — escaping anything else
    (e.g. \\-, \\.) renders a stray backslash in the message.
    """
    if text is None:
        return ""
    return re.sub(r"([*_`\[\]])", r"\\\1", str(text))


class _ProgressFileWrapper:
    """Wraps a file object so requests calls `callback(read_bytes, total)`
    as data is read during an upload."""

    def __init__(self, fileobj, callback, total, loop):
        self._f = fileobj
        self._cb = callback
        self._total = total
        self._loop = loop
        self._read = 0
        self._last_callback = 0

    def __len__(self):
        return self._total

    def read(self, size=-1):
        data = self._f.read(size)
        if data:
            self._read += len(data)
            if self._cb and self._total > 0:
                now = time.time()
                if now - self._last_callback >= 2.0:
                    self._last_callback = now
                    try:
                        future = asyncio.run_coroutine_threadsafe(
                            self._cb(self._read, self._total, "Uploading"), self._loop
                        )
                        future.result(timeout=5)
                    except Exception:
                        pass
        return data


def _bot_api_send(base_url, token, chat_id, file_path, caption, filename, progress_callback=None, loop=None,
                   duration=0, width=0, height=0, thumb=None):
    """Upload a local file to a chat via the Telegram Bot HTTP API.

    Video files are sent with sendVideo so Telegram renders them as
    playable media (with streaming) instead of a generic document/file.
    """
    # Select next base URL via round-robin for load balancing
    base_url = ttl_next_base() or base_url
    ext = os.path.splitext(filename)[1].lower()
    is_video = ext in VIDEO_EXTENSIONS
    is_photo = ext in PHOTO_EXTENSIONS

    if is_photo:
        endpoint = "sendPhoto"
        file_field = "photo"
        data = {
            "chat_id": chat_id,
            "caption": caption,
            "parse_mode": "Markdown",
        }
    elif is_video:
        endpoint = "sendVideo"
        file_field = "video"
        data = {
            "chat_id": chat_id,
            "caption": caption,
            "parse_mode": "Markdown",
            "supports_streaming": "true",
            "spoiler": "true",
        }
        if duration:
            data["duration"] = str(duration)
        if width:
            data["width"] = str(width)
        if height:
            data["height"] = str(height)
    else:
        endpoint = "sendDocument"
        file_field = "document"
        data = {
            "chat_id": chat_id,
            "caption": caption,
            "parse_mode": "Markdown",
        }

    url = f"{base_url.rstrip('/')}/bot{token}/{endpoint}"
    total = os.path.getsize(file_path)

    last_err = "unknown"
    for attempt in (1, 2):
        files_dict = {}
        try:
            with open(file_path, "rb") as raw:
                wrapped = _ProgressFileWrapper(raw, progress_callback, total, loop)
                files_dict[file_field] = (filename, wrapped)
                if thumb and is_video and os.path.isfile(thumb):
                    files_dict["thumb"] = ("thumb.jpg", open(thumb, "rb"), "image/jpeg")
                try:
                    resp = requests.post(url, files=files_dict, data=data, timeout=300)
                finally:
                    if "thumb" in files_dict:
                        try:
                            files_dict["thumb"][1].close()
                        except Exception:
                            pass
        except Exception as e:
            from utils.logx import safe_exc
            last_err = safe_exc(e)
            log.info(f"Upload attempt {attempt}/2 failed: {last_err}")
            continue
        try:
            result = resp.json()
        except Exception:
            try:
                result = {"ok": False, "description": resp.text[:200]}
            except Exception:
                result = {"ok": False, "description": "unreadable response"}
        if result.get("ok"):
            return result
        last_err = str(result.get("description", "not ok"))[:200]
        log.info(f"Upload attempt {attempt}/2 not ok: {last_err}")
    return {"ok": False, "description": last_err}


async def send_document_via_api(base_url, token, chat_id, file_path, caption, filename, progress_callback=None,
                                 duration=0, width=0, height=0, thumb=None):
    """Async wrapper around the Bot API upload (runs in a thread)."""
    # Select next base URL via round-robin for load balancing
    base_url = ttl_next_base() or base_url
    loop = asyncio.get_event_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(
                None, _bot_api_send, base_url, token, chat_id, file_path, caption, filename, progress_callback, loop,
                duration, width, height, thumb
            ),
            timeout=330,
        )
    except asyncio.TimeoutError:
        log.info("Bot API upload timed out after 330s (thread may still be running)")
        return {"ok": False, "description": "upload timeout"}


def check_url_patterns(url: str) -> bool:
    """
    Check if the given URL matches any of the known URL patterns for code hosting services.

    Parameters:
    url (str): The URL to be checked.

    Returns:
    bool: True if the URL matches a known pattern, False otherwise.
    """
    patterns = [
        # Primary
        r"terabox\.com",
        r"terabox\.app",
        r"terabox\.fun",
        r"terabox\.best",
        r"terabox\.ap",
        r"terabox\.club",
        r"terabox\.click",
        r"terabox\.me",
        r"terabox\.site",
        r"terabox\.pro",
        r"terabox\.xyz",
        r"teraboxapp\.com",
        r"teraboxlink\.com",
        r"teraboxlinke\.com",
        r"teraboxshare\.com",
        r"teraboxsharefile\.com",
        r"teraboxurl\.com",
        r"teraboxfree\.com",
        r"teraboxmod\.app",
        # Share domains
        r"terasharelink\.com",
        r"terasharefile\.com",
        r"terashareus\.com",
        r"terafileshare\.com",
        r"terasharedrive\.com",
        # 1024 variants
        r"tera1024box\.com",
        r"1024tera\.com",
        r"1024tera\.co",
        r"1024terabox\.com",
        r"1024-terabox\.com",
        r"1024box\.com",
        # 4fun variants
        r"4funbox\.com",
        r"4funbox\.co",
        r"4funbox\.in",
        # Mirror / legacy
        r"mirrobox\.com",
        r"nephobox\.com",
        r"freeterabox\.com",
        r"momerybox\.com",
        r"tibibox\.com",
        r"gibibox\.com",
        r"pebibox\.com",
        r"fancybox\.in",
        r"dubox\.com",
        r"bestclouddrive\.com",
        r"playduo\.link",
        r"theteraboxmod\.app",
        r"teraboxdownloader\.com",
        r"teradownloader\.com",
    ]

    for pattern in patterns:
        if re.search(pattern, url):
            return True

    return False


def extract_code_from_url(url: str) -> str | None:
    """
    Extracts the code from a URL.

    Parameters:
        url (str): The URL to extract the code from.

    Returns:
        str: The extracted code, or None if the URL does not contain a code.
    """
    pattern1 = r"/s/(\w+)"
    pattern2 = r"surl=(\w+)"

    match = re.search(pattern1, url)
    if match:
        return match.group(1)

    match = re.search(pattern2, url)
    if match:
        return match.group(1)

    return None


# ---- URL extraction (clean + multi-link aware) ----

_URL_CANDIDATE_RE = re.compile(r"https?://[^\s<>\"'`\\]+")
# Chars that commonly trail a URL in copied text: "link), link1 | https://..."
_TRAIL_CHARS = ".,;:!?)]}>'\"|«»"


def _clean_candidate_url(candidate: str) -> str:
    u = candidate.strip()
    while u and u[-1] in _TRAIL_CHARS:
        u = u[:-1]
    return u


def _iter_terabox_urls(string: str) -> list[str]:
    """Extract clean, unique TeraBox URLs from any text.

    Handles: multiple links on one line, comma/pipe/semicolon/newline
    separated lists, trailing punctuation, markdown-wrapped links.
    Dedupes by share code (same file via different mirror domains = 1 link).
    """
    if not string:
        return []
    out, seen_urls, seen_codes = [], set(), set()
    text = str(string).replace("\r", "\n")
    # Split on separators users paste between links (keep URL chars intact)
    for chunk in re.split(r"[,;|•·]+", text):
        for candidate in _URL_CANDIDATE_RE.findall(chunk):
            clean = _clean_candidate_url(candidate)
            if not clean or clean in seen_urls:
                continue
            if not check_url_patterns(clean):
                continue
            seen_urls.add(clean)
            code = extract_code_from_url(clean)
            if code:
                if code in seen_codes:
                    continue  # same file via another mirror domain
                seen_codes.add(code)
            out.append(clean)
    return out[:20]  # hard safety cap


def get_urls_from_string(string: str) -> str | None:
    """
    Extracts the first clean TeraBox URL from a given string.

    Parameters:
        string (str): The input string.

    Returns:
        str: The first URL found in the input string, or None if no URLs were found.
    """
    urls = _iter_terabox_urls(string)
    return urls[0] if urls else None


def get_all_urls_from_string(string: str) -> list[str]:
    """
    Extracts all clean, unique TeraBox URLs from a given string.

    Parameters:
        string (str): The input string.

    Returns:
        list: List of all valid TeraBox URLs found in the input string.
    """
    return _iter_terabox_urls(string)


def extract_surl_from_url(url: str) -> str:
    """
    Extracts the surl from a URL.

    Parameters:
        url (str): The URL to extract the surl from.

    Returns:
        str: The extracted surl, or None if the URL does not contain a surl.
    """
    parsed_url = urlparse(url)
    query_params = parse_qs(parsed_url.query)
    surl = query_params.get("surl", [])

    if surl:
        return surl[0]
    else:
        return False


def get_formatted_size(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024 * 1024:
        size = size_bytes / (1024 * 1024 * 1024)
        unit = "GB"
    elif size_bytes >= 1024 * 1024:
        size = size_bytes / (1024 * 1024)
        unit = "MB"
    elif size_bytes >= 1024:
        size = size_bytes / 1024
        unit = "KB"
    else:
        size = size_bytes
        unit = "b"
    return f"{size:.2f} {unit}"


def convert_seconds(seconds: int) -> str:
    """
    Convert seconds into a human-readable format.

    Parameters:
        seconds (int): The number of seconds to convert.

    Returns:
        str: The seconds converted to a human-readable format.
    """
    seconds = int(seconds)
    hours = seconds // 3600
    remaining_seconds = seconds % 3600
    minutes = remaining_seconds // 60
    remaining_seconds_final = remaining_seconds % 60

    if hours > 0:
        return f"{hours}h:{minutes}m:{remaining_seconds_final}s"
    elif minutes > 0:
        return f"{minutes}m:{remaining_seconds_final}s"
    else:
        return f"{remaining_seconds_final}s"


async def is_user_on_chat(bot: TelegramClient, chat_id: int, user_id: int) -> bool:
    """
    Check if a user is present in a specific chat.

    Parameters:
        bot (TelegramClient): The Telegram client instance.
        chat_id (int): The ID of the chat.
        user_id (int): The ID of the user.

    Returns:
        bool: True if the user is present in the chat, False otherwise.
    """
    try:
        check = await bot.get_permissions(chat_id, user_id)
        return check
    except:
        return False


async def download_file(
    url: str,
    filename: str,
    callback=None,
    retries: int = 3,
) -> str | bool:
    for attempt in range(1, retries + 1):
        try:
            timeout = aiohttp.ClientTimeout(total=3600, connect=15, sock_read=60)
            connector = aiohttp.TCPConnector(
                limit=10, force_close=False,
                ttl_dns_cache=300, keepalive_timeout=60,
                enable_cleanup_closed=True,
            )
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                "Accept": "*/*",
                "Accept-Encoding": "identity",
                "Connection": "keep-alive",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://terabox.com/",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "cross-site",
                "Upgrade-Insecure-Requests": "1",
                "sec-ch-ua": '"Chromium";v="125", "Google Chrome";v="125"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
            }
            session = aiohttp.ClientSession(connector=connector, headers=headers)
            try:
                async with session:
                    async with session.get(url, timeout=timeout) as response:
                        if response.status != 200:
                            from utils.logx import redact_url
                            log.info(f"HTTP {response.status} on attempt {attempt}/{retries}: {redact_url(url)}")
                            if attempt < retries:
                                await asyncio.sleep(3 * attempt)
                                continue
                            return False
                        total = int(response.headers.get("Content-Length", 0))
                        downloaded = 0
                        if total > 0:
                            with open(filename, "wb") as f:
                                f.truncate(total)
                        with open(filename, "r+b" if total > 0 else "wb") as file:
                            async for chunk in response.content.iter_chunked(2097152):
                                file.write(chunk)
                                downloaded += len(chunk)
                                if callback:
                                    await callback(downloaded, total, "Downloading")
            except aiohttp.ClientError as e:
                if attempt < retries:
                    from utils.logx import safe_exc
                    log.info(f"Connection error on attempt {attempt}/{retries}: {safe_exc(e)}")
                    try:
                        if os.path.exists(filename):
                            os.remove(filename)
                    except Exception:
                        pass
                    await asyncio.sleep(5 * attempt)
                    continue
                raise

            # Verify download is complete (sparse pre-allocation means == matters)
            if total > 0 and os.path.isfile(filename):
                actual = os.path.getsize(filename)
                if actual != total:
                    log.info(f"Incomplete download: {actual}/{total} bytes")
                    try:
                        os.remove(filename)
                    except Exception:
                        pass
                    if attempt < retries:
                        await asyncio.sleep(5 * attempt)
                        continue
                    return False

            return filename

        except asyncio.TimeoutError:
            log.info(f"Download timeout on attempt {attempt}/{retries}")
            if attempt < retries:
                await asyncio.sleep(2)
                continue
            return False
        except Exception as e:
            from utils.logx import safe_exc
            log.info(f"Error downloading file on attempt {attempt}/{retries}: {safe_exc(e)}")
            if attempt < retries:
                await asyncio.sleep(2)
                continue
            return False

    return False


def download_image_to_bytesio(url: str, filename: str) -> BytesIO | None:
    """
    Downloads an image from a URL and returns it as a BytesIO object.

    Args:
        url (str): The URL of the image to download.
        filename (str): The filename to save the image as.

    Returns:
        BytesIO: The image data as a BytesIO object, or None if the download failed.
    """
    try:
        response = requests.get(url, timeout=15)
        if response.status_code == 200:
            image_bytes = BytesIO(response.content)
            image_bytes.name = filename
            return image_bytes
        else:
            return None
    except:
        return None


def bytesio_from_file(path: str, filename: str) -> BytesIO | None:
    """Wrap a LOCAL file as BytesIO (for OpenCV thumbnails)."""
    try:
        with open(path, "rb") as f:
            bio = BytesIO(f.read())
        bio.name = filename
        return bio
    except Exception:
        return None


# ─── Subtitle Support ───

SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx"}

def check_embedded_subtitles(file_path: str) -> list[dict]:
    """Check for embedded subtitle tracks in a video file using ffprobe.
    Returns list of dicts: [{index, language, codec, title}, ...]"""
    try:
        import subprocess, json
        cmd = [
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_streams", "-select_streams", "s", file_path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            return []
        data = json.loads(result.stdout)
        subs = []
        for stream in data.get("streams", []):
            subs.append({
                "index": stream.get("index"),
                "language": stream.get("tags", {}).get("language", "und"),
                "codec": stream.get("codec_name"),
                "title": stream.get("tags", {}).get("title", ""),
            })
        return subs
    except Exception:
        return []

def extract_subtitle(file_path: str, stream_index: int, output_path: str) -> bool:
    """Extract a specific subtitle stream to a file."""
    try:
        import subprocess
        cmd = [
            "ffmpeg", "-y", "-i", file_path,
            "-map", f"0:{stream_index}",
            "-c:s", "srt",
            output_path
        ]
        result = subprocess.run(cmd, capture_output=True, timeout=60)
        return result.returncode == 0 and os.path.isfile(output_path)
    except Exception:
        return False

def extract_all_subtitles(file_path: str, output_dir: str) -> list[str]:
    """Extract all embedded subtitles to separate .srt files."""
    subs = check_embedded_subtitles(file_path)
    extracted = []
    for sub in subs:
        idx = sub["index"]
        lang = sub["language"]
        out_path = os.path.join(output_dir, f"{os.path.splitext(os.path.basename(file_path))[0]}.{lang}.srt")
        if extract_subtitle(file_path, idx, out_path):
            extracted.append(out_path)
    return extracted

# OpenSubtitles integration (requires API key - using free tier)
OPENSUBTITLES_BASE = "https://api.opensubtitles.com/api/v1"
OPENSUBTITLES_USER_AGENT = "TeraBoxBot/1.0"

def search_subtitles_opensubtitles(query: str, lang: str = "en", limit: int = 5) -> list[dict]:
    """Search subtitles on OpenSubtitles. Requires API key for full access."""
    try:
        import requests
        params = {
            "query": query,
            "languages": lang,
            "type": "movie",
        }
        headers = {"User-Agent": OPENSUBTITLES_USER_AGENT}
        resp = requests.get(f"{OPENSUBTITLES_BASE}/subtitles", params=params, headers=headers, timeout=15)
        if resp.status_code != 200:
            return []
        data = resp.json()
        results = []
        for item in data.get("data", [])[:limit]:
            attrs = item.get("attributes", {})
            results.append({
                "file_id": item.get("id"),
                "title": attrs.get("feature_details", {}).get("title", ""),
                "language": attrs.get("language", lang),
                "download_count": attrs.get("download_count", 0),
                "rating": attrs.get("ratings", 0),
            })
        return results
    except Exception:
        return []

def download_subtitle_opensubtitles(file_id: str, output_path: str) -> bool:
    """Download a subtitle file from OpenSubtitles by file_id."""
    try:
        import requests
        headers = {"User-Agent": OPENSUBTITLES_USER_AGENT}
        resp = requests.post(
            f"{OPENSUBTITLES_BASE}/download",
            json={"file_id": file_id},
            headers=headers,
            timeout=30
        )
        if resp.status_code != 200:
            return False
        data = resp.json()
        download_link = data.get("link")
        if not download_link:
            return False
        # Download the actual subtitle file (usually a zip)
        sub_resp = requests.get(download_link, timeout=30)
        if sub_resp.status_code != 200:
            return False
        # Handle zip or direct .srt
        import zipfile, io
        if download_link.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(sub_resp.content)) as z:
                for name in z.namelist():
                    if name.endswith((".srt", ".ass", ".vtt")):
                        with open(output_path, "wb") as f:
                            f.write(z.read(name))
                        return True
        else:
            with open(output_path, "wb") as f:
                f.write(sub_resp.content)
            return True
        return False
    except Exception:
        return False

def get_subtitle_for_video(file_path: str, preferred_langs=("en", "hi", "ne")) -> str | None:
    """Main entry: try embedded, then OpenSubtitles, return path to .srt or None."""
    # 1. Check embedded
    embedded = check_embedded_subtitles(file_path)
    if embedded:
        # Try to find preferred language
        for lang in preferred_langs:
            for sub in embedded:
                if sub["language"].lower().startswith(lang[:2]):
                    out_path = os.path.join(
                        os.path.dirname(file_path),
                        f"{os.path.splitext(os.path.basename(file_path))[0]}.{sub['language']}.srt"
                    )
                    if extract_subtitle(file_path, sub["index"], out_path):
                        return out_path
        # Extract first available
        first = embedded[0]
        out_path = os.path.join(
            os.path.dirname(file_path),
            f"{os.path.splitext(os.path.basename(file_path))[0]}.{first['language']}.srt"
        )
        if extract_subtitle(file_path, first["index"], out_path):
            return out_path

    # 2. Try OpenSubtitles (if API key available)
    # Skip for now - requires API key
    # query = os.path.splitext(os.path.basename(file_path))[0]
    # results = search_subtitles_opensubtitles(query)
    # ...

    return None

def attach_subtitle_to_send(file_path: str, subtitle_path: str | None) -> dict | None:
    """Prepare file dict for send_file with subtitle attached.
    Returns dict with 'subtitle' key if subtitle exists."""
    if subtitle_path and os.path.isfile(subtitle_path):
        return {"subtitle": subtitle_path}
    return None
