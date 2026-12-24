import asyncio
import base64
import http.cookiejar
import json
import logging
import os
import re
import struct
import subprocess
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Awaitable, Callable, Tuple
from urllib.parse import quote, unquote, urljoin, urlparse, urlunparse, urlsplit, urlunsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import yt_dlp
from yt_dlp.utils import DownloadError

logger = logging.getLogger(__name__)
ProgressCallback = Callable[[dict], Awaitable[None]]

TRANSCODE_FOR_TELEGRAM = (str(os.getenv("TRANSCODE_FOR_TELEGRAM", "1")).lower() not in {"0", "false", "no"})
FFMPEG_CRF = os.getenv("FFMPEG_CRF", "23")
FFMPEG_PRESET = os.getenv("FFMPEG_PRESET", "veryfast")
YTDLP_COOKIES_FILE = os.getenv("YTDLP_COOKIES_FILE", "").strip()
YTDLP_COOKIES_FROM_BROWSER = os.getenv("YTDLP_COOKIES_FROM_BROWSER", "").strip()
YTDLP_FORMAT = os.getenv(
    "YTDLP_FORMAT",
    "bv*[height<=480]+ba/b[height<=480]/best[height<=480]/best",
).strip()
YTDLP_DOWNLOAD_SECTIONS = os.getenv("YTDLP_DOWNLOAD_SECTIONS", "").strip()
YTDLP_TIKTOK_APP_INFO = os.getenv(
    "YTDLP_TIKTOK_APP_INFO",
    "musical_ly/35.1.3/2023501030/1233",
).strip()
YTDLP_TIKTOK_API_HOSTNAME = os.getenv(
    "YTDLP_TIKTOK_API_HOSTNAME",
    "api16-normal-c-alisg.tiktokv.com",
).strip()
YTDLP_TIKTOK_RETRIES = int(os.getenv("YTDLP_TIKTOK_RETRIES", "10"))
YTDLP_YOUTUBE_PLAYER_CLIENT = os.getenv("YTDLP_YOUTUBE_PLAYER_CLIENT", "android").strip()
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:138.0) Gecko/20100101 Firefox/138.0"
)
FLIXGAZE_PLAYER_RE = re.compile(
    r'const\s+pathId="(?P<path>[^"]+)",\s*domainId="(?P<domain>[^"]+)",\s*videoId="(?P<video>[^"]+)"',
    re.IGNORECASE,
)
DRAMATIP_KEY = base64.b64decode("QC6Ir2trghxRAyyyWZEOEFR4GgLhnfQ4A19I3QBlQkc=")
GOODSHORT_OFFLINE_KEY = bytes.fromhex("0b89258a7355bd7b0dc6e53a8b728b39")
_cached_goodshort_key: bytes | None = None
DRAMATIP_PATH_RE = re.compile(
    r"^/(?:([a-z]{2}(?:-[a-zA-Z]{2})?)/)?series/([^/]+)(?:/episode-(\d+))?/?$",
    re.IGNORECASE,
)
DRAMABOX_PATH_RE = re.compile(
    r"^/(?:([a-z]{2}(?:-[a-zA-Z]{2})?)/)?(?:movie/(\d+)(?:/([^/?#]+))?|ep/(\d+)(?:_([^/?#]+))?/(\d+)_Episode-(\d+))/?$",
    re.IGNORECASE,
)
SUIKORA_PATH_RE = re.compile(
    r"^/(?:([a-z]{2}(?:-[a-zA-Z]{2})?)/)?drama/([^/?#]+)(?:/(\d+))?/?$",
    re.IGNORECASE,
)
NEKOANIME_PATH_RE = re.compile(
    r"^/([^/?#]+)(?:/(\d+(?:\.\d+)?))?/?$",
    re.IGNORECASE,
)
NEKOANIME_RESERVED_SLUGS = {
    "terms",
    "privacy",
    "directorio",
    "animes",
    "login",
    "register",
    "contacto",
    "calendario",
    "emision",
    "peliculas",
    "ovas",
    "assets",
    "nekomedia",
    "buscar",
    "search",
}
MIN_VALID_EPISODE_BYTES = 500_000

def _mp4_needs_faststart_remux(file_path: Path) -> bool:
    """Return True if an MP4 is fragmented (fMP4) or has its moov atom after mdat."""
    if not file_path.is_file() or file_path.suffix.lower() != ".mp4":
        return False
    boxes: list[str] = []
    try:
        with open(file_path, "rb") as fh:
            pos = 0
            for _ in range(12):
                hdr = fh.read(8)
                if len(hdr) < 8:
                    break
                size, box = struct.unpack(">I4s", hdr)
                if size == 1:
                    ext = fh.read(8)
                    if len(ext) < 8:
                        break
                    size = struct.unpack(">Q", ext)[0]
                boxes.append(box.decode("latin1", errors="replace"))
                if size == 0:
                    break
                pos += size
                fh.seek(pos)
    except Exception:
        return False
    if "moof" in boxes or "styp" in boxes:
        return True
    if "mdat" in boxes and ("moov" not in boxes or boxes.index("mdat") < boxes.index("moov")):
        return True
    return False


def ensure_faststart_mp4(file_path: Path) -> bool:
    """Losslessly remux fMP4 or non-faststart MP4 files so iOS/Swiftfin/Jellyfin play instantly."""
    if not _mp4_needs_faststart_remux(file_path):
        return False
    orig_size = file_path.stat().st_size
    tmp_path = file_path.with_name(f".{file_path.stem}.faststart.mp4")
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(file_path),
                "-c", "copy",
                "-movflags", "+faststart",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size >= orig_size * 0.85:
            os.replace(tmp_path, file_path)
            logger.info("faststart_remux_ok file=%s", file_path.name)
            return True
        logger.warning("faststart_remux_failed file=%s rc=%s err=%s", file_path.name, proc.returncode, (proc.stderr or "")[:200])
    except Exception as e:
        logger.warning("faststart_remux_error file=%s error=%s", file_path.name, e)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
    return False


async def probe_video_metadata(input_path: Path) -> dict[str, int]:
    """Return width/height/duration metadata for Telegram uploads."""
    try:
        src = input_path.expanduser().resolve()
        cmd = [
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height:format=duration",
            "-of", "default=noprint_wrappers=1:nokey=0",
            str(src),
        ]
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate()
        if process.returncode != 0:
            return {}

        metadata: dict[str, int] = {}
        for line in stdout.decode(errors="ignore").splitlines():
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            try:
                if key in {"width", "height"}:
                    metadata[key] = int(float(value))
                elif key == "duration":
                    metadata[key] = max(1, int(float(value)))
            except (TypeError, ValueError):
                continue
        return metadata
    except Exception as e:
        logger.warning(f"Could not probe video metadata for {input_path}: {e}")
        return {}


async def transcode_to_telegram_mp4(input_path: Path) -> Tuple[bool, str, Path]:
    """Transcode to a Telegram-friendly MP4 (H.264/AAC, yuv420p).

    Many sources deliver AV1/HEVC which some Telegram clients show as a still frame + audio.
    The explicit scale/setsar filter preserves the display aspect ratio for vertical videos.
    """
    if not TRANSCODE_FOR_TELEGRAM:
        return True, "transcode disabled", input_path

    try:
        src = input_path.expanduser().resolve()
        if not src.exists() or not src.is_file():
            return False, "input file not found", input_path

        out_path = src.with_name(f"{src.stem}_tg.mp4")
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(src),
            "-c:v",
            "libx264",
            "-preset",
            str(FFMPEG_PRESET),
            "-crf",
            str(FFMPEG_CRF),
            "-vf",
            "scale=trunc(iw*sar/2)*2:trunc(ih/2)*2,setsar=1",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(out_path),
        ]

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()
        if process.returncode != 0:
            msg = stderr.decode(errors="ignore").strip()[-800:]
            return False, f"ffmpeg transcode failed: {msg}", input_path

        if not out_path.exists() or out_path.stat().st_size == 0:
            return False, "ffmpeg produced empty output", input_path

        return True, "transcoded", out_path
    except Exception as e:
        logger.error(f"Error transcoding video: {e}")
        return False, f"transcode error: {e}", input_path

def safe_quote_url(url: str) -> str:
    """Ensures URL path is safely ASCII-encoded for HTTP request lines without double-encoding."""
    p = urlsplit(url)
    unquoted_path = unquote(p.path)
    safe_path = quote(unquoted_path, safe="/:@&=+$,-_.!~*'()")
    return urlunsplit((p.scheme, p.netloc, safe_path, p.query, p.fragment))


def extract_first_url(text: str | None) -> str | None:
    """Extracts the first HTTP/HTTPS URL from a string, handling accents and surrounding text."""
    if not text:
        return None
    m = re.search(r"https?://[^\s<>\"'`]+", text, re.IGNORECASE)
    if m:
        raw = m.group(0).rstrip(".,;!?:)]}\"'")
        return safe_quote_url(raw)
    return None


def extract_all_urls(text: str | None) -> list[str]:
    """Extracts all unique HTTP/HTTPS URLs from a string in order of appearance."""
    if not text:
        return []
    matches = re.findall(r"https?://[^\s<>\"'`]+", text, re.IGNORECASE)
    seen = set()
    urls = []
    for m in matches:
        raw = m.rstrip(".,;!?:)]}\"'")
        clean = safe_quote_url(raw)
        if clean and clean not in seen:
            seen.add(clean)
            urls.append(clean)
    return urls


def validate_url(url: str) -> bool:
    """Validate URL to ensure it's from a trusted domain."""
    trusted_base_domains = {
        'instagram.com',
        'facebook.com',
        'tiktok.com',
        'youtube.com',
        'x.com',
        'reddit.com',
        'redd.it',
        'dailymotion.com',
        'flixgaze.com',
        'dramatip.net',
        'dramaboxdb.com',
        'suikora.com',
        'nekoanime.mx',
    }
    trusted_exact_hosts = {
        'youtu.be',
    }

    try:
        parsed = urlparse(url)
        if parsed.scheme not in ('http', 'https'):
            return False

        host = (parsed.netloc or '').lower()
        # Strip credentials/port if present
        if '@' in host:
            host = host.split('@', 1)[1]
        if ':' in host:
            host = host.split(':', 1)[0]

        if host in trusted_exact_hosts:
            return True

        return any(host == base or host.endswith(f".{base}") for base in trusted_base_domains)
    except Exception:
        return False

def ensure_directories(*dirs: Path) -> bool:
    """
    Ensure all required directories exist and are accessible.
    Returns True if all directories are ready to use, False otherwise.
    """
    try:
        for dir_path in dirs:
            # Convert to absolute path
            abs_path = dir_path.expanduser().resolve()
            # Create directory and parents if they don't exist
            abs_path.mkdir(parents=True, exist_ok=True)
            # Verify write permissions by trying to create a test file
            test_file = abs_path / '.write_test'
            try:
                test_file.touch()
                test_file.unlink()
            except (PermissionError, OSError):
                logger.error(f"No hay permisos de escritura en el directorio: {abs_path}")
                return False
        return True
    except Exception as e:
        logger.error(f"Error al crear/verificar directorios: {e}")
        return False

def _fetch_text(url: str, referer: str | None = None) -> str:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    if referer:
        headers["Referer"] = safe_quote_url(referer)

    safe_url = safe_quote_url(url)
    request = Request(safe_url, headers=headers)
    with urlopen(request, timeout=20) as response:
        return response.read().decode("utf-8", errors="ignore")


def _resolve_flixgaze_stream(url: str) -> tuple[str, dict[str, str]]:
    page = _fetch_text(url)
    match = FLIXGAZE_PLAYER_RE.search(page)
    if not match:
        raise ValueError("No se pudo extraer el reproductor de FlixGaze")

    path_id = match.group("path")
    domain_id = match.group("domain").replace("\\/", "/")
    video_id = match.group("video")
    stream_url = f"{domain_id}/{path_id}/{video_id}.m3u8"
    return stream_url, {"Referer": url, "User-Agent": DEFAULT_USER_AGENT}


def _decrypt_dramatip_enc(enc: str) -> str:
    raw = base64.b64decode(enc)
    iv = raw[:12]
    ciphertext = raw[12:]
    aesgcm = AESGCM(DRAMATIP_KEY)
    decrypted = aesgcm.decrypt(iv, ciphertext, None)
    return decrypted.decode("utf-8")


def _resolve_dramatip_episode_stream(
    netloc: str,
    book_id: str,
    slug: str,
    lang: str,
    episode: int,
) -> tuple[str, dict[str, str], str]:
    series_url = f"https://{netloc}/{lang}/series/{slug}"
    api_url = f"https://{netloc}/api/episode-source/{book_id}/{episode}?lang={lang}&refresh=1"
    api_req = Request(
        api_url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": series_url,
            "Accept": "application/json, text/plain, */*",
        },
    )
    enc = None
    try:
        with urlopen(api_req, timeout=15) as api_resp:
            data = json.loads(api_resp.read().decode("utf-8"))
            chain = data.get("descriptor", {}).get("chain", [])
            if chain and chain[0].get("enc"):
                enc = chain[0]["enc"]
    except Exception as e:
        logger.warning(f"Error consultando API episode-source de DramaTip para ep {episode}: {e}")

    if not enc:
        raise ValueError(f"No se pudo obtener el token de reproducción del episodio {episode}")

    stream_url = _decrypt_dramatip_enc(enc)
    safe_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", slug)
    custom_title = f"{safe_slug} - S01E{episode:02d}"
    # Do not pass Referer to CDN HLS streams: acfs1.goodreels.com rejects Referer: https://dramatip.net/ with HTTP 403
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
    }
    return stream_url, headers, custom_title


def get_dramatip_series_info(url: str) -> dict | None:
    """Extracts series metadata, bookId, and list of all available episodes from a DramaTip URL."""
    parsed = urlparse(url)
    match = DRAMATIP_PATH_RE.match(parsed.path)
    if not match:
        return None

    lang_match, slug, ep_match = match.groups()
    lang = lang_match or "es"
    netloc = (parsed.netloc or "dramatip.net").lower()

    series_url = f"https://{netloc}/{lang}/series/{slug}"
    try:
        html = _fetch_text(series_url, referer=f"https://{netloc}/")
    except Exception as e:
        logger.warning(f"Error obteniendo página de serie DramaTip: {e}")
        return None

    book_match = re.search(r'bookId[\'":\s\\]+(\d+)', html)
    if not book_match:
        return None
    book_id = book_match.group(1)

    serials = re.findall(r'serial_number[\'":\s\\]+(\d+)', html)
    links = re.findall(r'/series/[^/]+/episode-(\d+)', html)
    all_eps = set(map(int, serials + links))
    if not all_eps:
        all_eps = {1}
    episodes = sorted(list(all_eps))

    title_match = re.search(r'<h1[^>]*>([^<]+)</h1>', html)
    title = title_match.group(1).strip() if title_match else slug.replace("-", " ").title()
    poster_match = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', html, re.I)
    poster_url = poster_match.group(1).strip() if poster_match else ""

    return {
        "book_id": book_id,
        "slug": slug,
        "lang": lang,
        "title": title,
        "poster_url": poster_url,
        "episodes": episodes,
        "total_episodes": len(episodes),
        "series_url": series_url,
        "current_episode": int(ep_match) if ep_match else None,
        "netloc": netloc,
    }


def _resolve_dramatip_stream(url: str) -> tuple[str, dict[str, str], str]:
    parsed = urlparse(url)
    match = DRAMATIP_PATH_RE.match(parsed.path)
    if not match:
        raise ValueError(
            "URL de DramaTip no válida. Formato esperado: https://dramatip.net/es/series/<slug> o .../episode-<num>"
        )

    lang_match, slug, ep_match = match.groups()
    lang = lang_match or "es"
    episode = int(ep_match) if ep_match else 1
    netloc = (parsed.netloc or "dramatip.net").lower()

    series_url = f"https://{netloc}/{lang}/series/{slug}"
    html = _fetch_text(series_url, referer=f"https://{netloc}/")

    book_match = re.search(r'bookId[\'":\s\\]+(\d+)', html)
    if not book_match:
        raise ValueError("No se pudo obtener el identificador de la serie en DramaTip")
    book_id = book_match.group(1)

    try:
        return _resolve_dramatip_episode_stream(netloc, book_id, slug, lang, episode)
    except Exception:
        # Fallback a datos incrustados en HTML si la API falla
        enc = None
        if episode == 1:
            m = re.search(r'sourceFirst[\'":\s\\]+[^{]*\{[^}]*\"enc\":\"([^\"]+)\"', html)
            if m:
                enc = m.group(1)
        elif episode == 2:
            m = re.search(r'nextSourceFirst[\'":\s\\]+[^{]*\{[^}]*\"enc\":\"([^\"]+)\"', html)
            if m:
                enc = m.group(1)

        if not enc:
            raise ValueError(f"No se pudo obtener el token de reproducción del episodio {episode}")

        stream_url = _decrypt_dramatip_enc(enc)
        safe_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", slug)
        custom_title = f"{safe_slug} - S01E{episode:02d}"
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
        }
        return stream_url, headers, custom_title


def _normalize_slug(slug: str) -> str:
    unquoted = unquote(slug)
    normalized = unicodedata.normalize("NFKD", unquoted).encode("ascii", "ignore").decode("ascii")
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", normalized).strip("_")
    return safe or "series"


def get_platform_folder(platform: str) -> str:
    """Return canonical directory name for a platform."""
    mapping = {
        "youtube": "youtube",
        "facebook": "facebook",
        "tiktok": "tiktok",
        "dramatip": "dramatip",
        "dramabox": "dramabox",
        "suikora": "suikora",
        "nekoanime": "nekoanime",
        "instagram": "instagram",
        "dailymotion": "dailymotion",
        "reddit": "reddit",
        "x_twitter": "twitter",
        "twitter": "twitter",
        "flixgaze": "flixgaze",
    }
    return mapping.get((platform or "").lower(), (platform or "other").lower())


def notify_jellyfin_library_refresh() -> bool:
    """Trigger a Jellyfin library refresh if JELLYFIN_URL and JELLYFIN_API_KEY are configured."""
    base_url = (os.getenv("JELLYFIN_URL") or "").strip().rstrip("/")
    api_key = (os.getenv("JELLYFIN_API_KEY") or "").strip()
    if not base_url or not api_key:
        return False

    library_ids_raw = (os.getenv("JELLYFIN_LIBRARY_IDS") or os.getenv("JELLYFIN_LIBRARY_ID") or "").strip()
    library_ids = [lid.strip() for lid in library_ids_raw.split(",") if lid.strip()]
    endpoints = (
        [
            f"{base_url}/Items/{lid}/Refresh?Recursive=true&ImageRefreshMode=Default&MetadataRefreshMode=Default&ReplaceAllImages=false&ReplaceAllMetadata=false"
            for lid in library_ids
        ]
        if library_ids
        else [f"{base_url}/Library/Refresh"]
    )

    headers = {
        "Authorization": f'MediaBrowser Client="MediaBot", Device="mediabot", DeviceId="mediabot", Version="1.0.0", Token="{api_key}"',
    }
    ok_any = False
    for endpoint in endpoints:
        try:
            req = Request(endpoint, data=b"", headers=headers, method="POST")
            with urlopen(req, timeout=10) as resp:
                if 200 <= resp.status < 300:
                    ok_any = True
                    logger.info("jellyfin_refresh_triggered endpoint=%s status=%s", endpoint, resp.status)
        except Exception as e:
            logger.warning("jellyfin_refresh_failed endpoint=%s error=%s", endpoint, e)
    return ok_any


def extract_series_slug(url: str, platform: str) -> str | None:
    """Extract normalized series slug if URL belongs to a series on Dramatip or DramaBox."""
    if not url:
        return None
    try:
        parsed = urlparse(url)
        path = parsed.path
        if platform == "dramatip":
            match = DRAMATIP_PATH_RE.match(path)
            if match:
                _, slug, _ = match.groups()
                return _normalize_slug(slug)
        elif platform == "dramabox":
            match = DRAMABOX_PATH_RE.match(path)
            if match:
                _, m_book_id, m_slug, ep_book_id, ep_slug, _, _ = match.groups()
                raw_slug = m_slug or ep_slug or m_book_id or ep_book_id
                if raw_slug:
                    return _normalize_slug(raw_slug)
        elif platform == "suikora":
            match = SUIKORA_PATH_RE.match(path)
            if match:
                _, slug, _ = match.groups()
                return _normalize_slug(slug)
        elif platform == "nekoanime":
            match = NEKOANIME_PATH_RE.match(path)
            if match:
                slug, _ = match.groups()
                if slug.lower() not in NEKOANIME_RESERVED_SLUGS:
                    return _normalize_slug(slug)
    except Exception:
        pass
    return None


def get_dramabox_series_info(url: str) -> dict | None:
    """Extracts series metadata, bookId, and list of all available episodes from a DramaBox URL."""
    parsed = urlparse(url)
    match = DRAMABOX_PATH_RE.match(parsed.path)
    if not match:
        return None

    lang_match, m_book_id, m_slug, ep_book_id, ep_slug, ch_id, ep_num = match.groups()
    lang = lang_match or "es"
    book_id = m_book_id or ep_book_id
    raw_slug = m_slug or ep_slug or "series"
    slug = _normalize_slug(raw_slug)
    netloc = (parsed.netloc or "dramaboxdb.com").lower()

    movie_url = f"https://{netloc}/{lang}/movie/{book_id}/{raw_slug}" if raw_slug else f"https://{netloc}/{lang}/movie/{book_id}"
    try:
        html = _fetch_text(movie_url, referer=f"https://{netloc}/")
    except Exception as e:
        logger.warning(f"Error obteniendo página de serie DramaBox: {e}")
        return None

    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
    if not m:
        return None

    try:
        data = json.loads(m.group(1))
        props = data.get("props", {}).get("pageProps", {})
        book_info = props.get("bookInfo", {})
        chapter_list = props.get("chapterList", [])
    except Exception as e:
        logger.warning(f"Error parseando datos __NEXT_DATA__ de DramaBox: {e}")
        return None

    book_name = book_info.get("bookName") or slug.replace("-", " ").title()
    poster_url = (book_info.get("cover") or book_info.get("bookCover") or "").strip()
    if not poster_url:
        pm = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', html, re.I)
        if pm:
            poster_url = pm.group(1).strip()
    chapters: dict[int, dict] = {}
    episodes: list[int] = []
    unlocked_count = 0
    for idx, ch in enumerate(chapter_list):
        ep_no = ch.get("index", idx) + 1
        episodes.append(ep_no)
        is_unlock = bool(ch.get("unlock"))
        if is_unlock:
            unlocked_count += 1
        chapters[ep_no] = {
            "id": str(ch.get("id")),
            "name": ch.get("name"),
            "unlock": is_unlock,
            "mp4": ch.get("mp4"),
            "m3u8": ch.get("m3u8Url"),
            "duration": ch.get("duration"),
        }

    return {
        "platform": "dramabox",
        "book_id": book_id,
        "slug": slug,
        "raw_slug": raw_slug,
        "lang": lang,
        "title": book_name,
        "poster_url": poster_url,
        "episodes": sorted(episodes),
        "total_episodes": len(episodes),
        "unlocked_count": unlocked_count,
        "chapters": chapters,
        "series_url": movie_url,
        "current_episode": int(ep_num) if ep_num else None,
        "netloc": netloc,
    }


def _resolve_dramabox_episode_stream(
    netloc: str,
    book_id: str,
    slug: str,
    raw_slug: str,
    lang: str,
    episode: int,
    chapters: dict | None = None,
    ch_id: str | None = None,
) -> tuple[str, dict[str, str], str]:
    ch = (chapters or {}).get(episode)
    stream_url = None
    if ch:
        stream_url = ch.get("mp4") or ch.get("m3u8")

    if not stream_url:
        if not ch_id and ch:
            ch_id = ch.get("id")
        if not ch_id:
            info = get_dramabox_series_info(f"https://{netloc}/{lang}/movie/{book_id}/{raw_slug}")
            if info and info.get("chapters", {}).get(episode):
                ch = info["chapters"][episode]
                stream_url = ch.get("mp4") or ch.get("m3u8")
                ch_id = ch.get("id")
        if not stream_url and ch_id:
            ep_url = f"https://{netloc}/{lang}/ep/{book_id}_{raw_slug}/{ch_id}_Episode-{episode}"
            try:
                ep_html = _fetch_text(ep_url, referer=f"https://{netloc}/{lang}/movie/{book_id}/{raw_slug}")
                m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', ep_html, re.DOTALL)
                if m:
                    props = json.loads(m.group(1)).get("props", {}).get("pageProps", {})
                    stream_url = props.get("freeSource")
            except Exception as e:
                logger.warning(f"Error consultando preview de capítulo {episode} en DramaBox: {e}")

    if not stream_url:
        raise ValueError(f"No se pudo obtener el enlace de reproducción para el capítulo {episode} en DramaBox.")

    custom_title = f"{slug} - S01E{episode:02d}"
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    return stream_url, headers, custom_title


def _resolve_dramabox_stream(url: str) -> tuple[str, dict[str, str], str]:
    parsed = urlparse(url)
    match = DRAMABOX_PATH_RE.match(parsed.path)
    if not match:
        raise ValueError(
            "URL de DramaBox no válida. Formato esperado: https://www.dramaboxdb.com/es/movie/<id>/<slug> o .../ep/<id>_<slug>/<ch_id>_Episode-<num>"
        )

    lang_match, m_book_id, m_slug, ep_book_id, ep_slug, ch_id, ep_num = match.groups()
    lang = lang_match or "es"
    book_id = m_book_id or ep_book_id
    raw_slug = m_slug or ep_slug or "series"
    slug = _normalize_slug(raw_slug)
    netloc = (parsed.netloc or "dramaboxdb.com").lower()
    episode = int(ep_num) if ep_num else 1

    info = get_dramabox_series_info(f"https://{netloc}/{lang}/movie/{book_id}/{raw_slug}")
    chapters = info.get("chapters", {}) if info else {}
    return _resolve_dramabox_episode_stream(
        netloc=netloc,
        book_id=book_id,
        slug=slug,
        raw_slug=raw_slug,
        lang=lang,
        episode=episode,
        chapters=chapters,
        ch_id=ch_id,
    )


def _fetch_suikora_page_with_cookies(
    page_url: str,
    referer: str,
    timeout: int = 20,
) -> tuple[str, str]:
    cj = http.cookiejar.CookieJar()
    opener = build_opener(HTTPCookieProcessor(cj))
    req = Request(
        page_url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": referer,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    cookie_header = "; ".join(f"{c.name}={c.value}" for c in cj)
    return html, cookie_header


def get_suikora_series_info(url: str) -> dict | None:
    """Extracts series metadata, dramaId, cookies, and episode server hashes from a Suikora URL."""
    parsed = urlparse(url)
    match = SUIKORA_PATH_RE.match(parsed.path)
    if not match:
        return None

    lang_match, raw_slug, ep_match = match.groups()
    lang = lang_match or "es"
    netloc = (parsed.netloc or "suikora.com").lower()
    ep_to_fetch = int(ep_match) if ep_match else 1
    episode_page_url = f"https://{netloc}/{lang}/drama/{raw_slug}/{ep_to_fetch}"

    try:
        html, cookie_header = _fetch_suikora_page_with_cookies(
            episode_page_url,
            referer=f"https://{netloc}/{lang}/drama/{raw_slug}",
        )
    except Exception as e:
        logger.warning(f"Error obteniendo página de serie Suikora: {e}")
        return None

    unescaped = html.replace('\\"', '"')
    marker = '"episodesWithServers":'
    idx = unescaped.find(marker)
    if idx == -1:
        return None

    try:
        decoder = json.JSONDecoder()
        episodes_raw, _ = decoder.raw_decode(unescaped[idx + len(marker):])
    except Exception as e:
        logger.warning(f"Error parseando episodesWithServers de Suikora: {e}")
        return None

    if not isinstance(episodes_raw, list) or not episodes_raw:
        return None

    chapters: dict[int, dict] = {}
    for ep_item in episodes_raw:
        if not isinstance(ep_item, dict):
            continue
        ep_num = ep_item.get("number")
        servers = ep_item.get("servers") or []
        if not isinstance(ep_num, int) or not isinstance(servers, list) or not servers:
            continue
        chosen = next(
            (s for s in servers if isinstance(s, dict) and (s.get("type") or "").lower() == "hls" and (s.get("hash") or s.get("url"))),
            None,
        ) or next(
            (s for s in servers if isinstance(s, dict) and (s.get("hash") or s.get("url"))),
            None,
        )
        if chosen:
            chapters[ep_num] = {
                "hash": chosen.get("hash") or "",
                "url": chosen.get("url") or "",
                "type": (chosen.get("type") or "").lower(),
                "subtitle_url": chosen.get("subtitleUrl") or "",
            }

    if not chapters:
        return None

    drama_id_match = re.search(r'"dramaId"\s*:\s*(\d+)', unescaped)
    drama_id = drama_id_match.group(1) if drama_id_match else raw_slug

    title_match = re.search(r'<meta\s+property="og:image:alt"\s+content="([^"]+)"', html, re.I)
    if not title_match:
        title_match = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html, re.I)
    if title_match:
        title = re.sub(
            r'\s*(?:cap\s+\d+\s*-\s*drama.*|-\s*full\s+cap.*)?\|\s*Suikora\s*$',
            '',
            title_match.group(1),
            flags=re.I,
        ).strip()
    else:
        title = raw_slug.replace("-", " ").title()

    poster_match = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', html, re.I)
    poster_url = poster_match.group(1).strip() if poster_match else ""
    safe_slug = _normalize_slug(raw_slug)
    episodes = sorted(chapters.keys())

    return {
        "platform": "suikora",
        "book_id": str(drama_id),
        "slug": safe_slug,
        "raw_slug": raw_slug,
        "lang": lang,
        "title": title,
        "poster_url": poster_url,
        "episodes": episodes,
        "total_episodes": len(episodes),
        "chapters": chapters,
        "series_url": f"https://{netloc}/{lang}/drama/{raw_slug}",
        "current_episode": int(ep_match) if ep_match else None,
        "netloc": netloc,
        "cookie_header": cookie_header,
    }


def _resolve_suikora_episode_stream(
    netloc: str,
    slug: str,
    raw_slug: str,
    lang: str,
    episode: int,
    chapters: dict[int, dict] | None = None,
    cookie_header: str = "",
) -> tuple[str, dict[str, str], str]:
    chapters = chapters or {}
    ch = chapters.get(episode)
    if not ch:
        info = get_suikora_series_info(f"https://{netloc}/{lang}/drama/{raw_slug}/{episode}")
        if info:
            ch = info.get("chapters", {}).get(episode)
            if not cookie_header:
                cookie_header = info.get("cookie_header", "")

    if not ch:
        raise ValueError(f"No se encontró el capítulo {episode} en Suikora.")

    stream_url = (ch.get("url") or "").strip()
    source_hash = (ch.get("hash") or "").strip()
    referer = f"https://{netloc}/{lang}/drama/{raw_slug}/{episode}"

    if not stream_url and source_hash:
        api_url = f"https://{netloc}/api/source/{quote(source_hash, safe='')}"
        for attempt in range(2):
            headers_req = {
                "User-Agent": DEFAULT_USER_AGENT,
                "Referer": referer,
                "Accept": "application/json",
            }
            if cookie_header:
                headers_req["Cookie"] = cookie_header
            try:
                req = Request(api_url, headers=headers_req)
                with urlopen(req, timeout=20) as resp:
                    payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                stream_url = (payload.get("url") or "").strip()
                if stream_url:
                    break
            except Exception as e:
                if attempt == 0:
                    try:
                        _, cookie_header = _fetch_suikora_page_with_cookies(
                            referer,
                            referer=f"https://{netloc}/{lang}/drama/{raw_slug}",
                        )
                    except Exception:
                        pass
                else:
                    logger.warning(f"Error consultando /api/source de Suikora para ep {episode}: {e}")

    if not stream_url:
        raise ValueError(f"No se pudo obtener el enlace de reproducción para el capítulo {episode} en Suikora.")

    if stream_url.startswith("/"):
        stream_url = f"https://{netloc}{stream_url}"

    safe_slug = _normalize_slug(slug)
    custom_title = f"{safe_slug} - S01E{episode:02d}"
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
    }
    return stream_url, headers, custom_title


def _resolve_suikora_stream(url: str) -> tuple[str, dict[str, str], str]:
    parsed = urlparse(url)
    match = SUIKORA_PATH_RE.match(parsed.path)
    if not match:
        raise ValueError(
            "URL de Suikora no válida. Formato esperado: https://suikora.com/es/drama/<slug> o .../<num>"
        )

    lang_match, raw_slug, ep_match = match.groups()
    lang = lang_match or "es"
    episode = int(ep_match) if ep_match else 1
    netloc = (parsed.netloc or "suikora.com").lower()

    info = get_suikora_series_info(url)
    if not info:
        raise ValueError("No se pudo obtener la información de la serie en Suikora.")

    return _resolve_suikora_episode_stream(
        netloc=netloc,
        slug=info["slug"],
        raw_slug=raw_slug,
        lang=lang,
        episode=episode,
        chapters=info.get("chapters", {}),
        cookie_header=info.get("cookie_header", ""),
    )


def _format_episode_number(ep: int | float | str) -> str:
    """Format episode number for filenames (01..99 for ints, plain string for decimals like 12.5)."""
    if isinstance(ep, int):
        return f"{ep:02d}"
    if isinstance(ep, float) and ep.is_integer():
        return f"{int(ep):02d}"
    return str(ep)


def _parse_nekoanime_episode_number(raw: int | float | str) -> int | float:
    val = float(raw)
    return int(val) if val.is_integer() else val


def _nekoanime_post_form(opener, url: str, netloc: str, fields: dict[str, str]) -> dict:
    boundary = "----WebKitFormBoundaryNekoAnimeBot77"
    body = (
        b"".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
            for k, v in fields.items()
        )
        + f"--{boundary}--\r\n".encode("utf-8")
    )
    req = Request(
        safe_quote_url(url),
        data=body,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": safe_quote_url(url),
            "Origin": f"https://{netloc}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with opener.open(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def get_nekoanime_series_info(url: str) -> dict | None:
    """Extracts series metadata and list of all available episodes from a NekoAnime URL."""
    parsed = urlparse(url)
    match = NEKOANIME_PATH_RE.match(parsed.path)
    if not match:
        return None

    raw_slug, ep_match = match.groups()
    if not raw_slug or raw_slug.lower() in NEKOANIME_RESERVED_SLUGS:
        return None

    netloc = (parsed.netloc or "nekoanime.mx").lower()
    series_url = f"https://{netloc}/{raw_slug}/"

    try:
        html = _fetch_text(series_url)
    except Exception as e:
        logger.error(f"Error consultando página de NekoAnime ({series_url}): {e}")
        return None

    li_match = re.search(r"var\s+li\s*=\s*(\[\[.*?\]\])\s*;", html, re.S)
    if not li_match:
        return None

    try:
        raw_episodes = json.loads(li_match.group(1))
    except Exception as e:
        logger.error(f"Error parseando lista de episodios de NekoAnime ({series_url}): {e}")
        return None

    if not isinstance(raw_episodes, list) or not raw_episodes:
        return None

    episodes: list[int | float] = []
    chapters: dict[int | float, dict] = {}
    for entry in raw_episodes:
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        try:
            ep_num = _parse_nekoanime_episode_number(entry[1])
        except (TypeError, ValueError):
            continue
        if ep_num not in chapters:
            episodes.append(ep_num)
            chapters[ep_num] = {
                "id": entry[0],
                "episode": ep_num,
                "thumb": entry[2] if len(entry) > 2 else "",
            }

    if not episodes:
        return None

    episodes.sort()

    title_match = re.search(
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.I,
    ) or re.search(
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']',
        html,
        re.I,
    )
    if title_match:
        title = re.sub(r"\s*[-|]\s*NekoAnime.*$", "", title_match.group(1), flags=re.I).strip()
    else:
        title = raw_slug.replace("-", " ").title()

    poster_match = re.search(
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.I,
    ) or re.search(
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        html,
        re.I,
    )
    poster_url = poster_match.group(1).strip() if poster_match else ""
    if poster_url.startswith("//"):
        poster_url = f"https:{poster_url}"

    safe_slug = _normalize_slug(raw_slug)
    current_ep = _parse_nekoanime_episode_number(ep_match) if ep_match else None

    return {
        "platform": "nekoanime",
        "book_id": safe_slug,
        "slug": safe_slug,
        "raw_slug": raw_slug,
        "lang": "es",
        "title": title,
        "poster_url": poster_url,
        "episodes": episodes,
        "total_episodes": len(episodes),
        "chapters": chapters,
        "series_url": series_url,
        "current_episode": current_ep,
        "netloc": netloc,
    }


def _resolve_nekoanime_episode_stream(
    netloc: str,
    slug: str,
    raw_slug: str,
    episode: int | float,
) -> tuple[str, dict[str, str], str]:
    ep_path = str(int(episode)) if isinstance(episode, float) and episode.is_integer() else str(episode)
    ep_url = f"https://{netloc}/{raw_slug}/{ep_path}/"

    cj = http.cookiejar.CookieJar()
    opener = build_opener(HTTPCookieProcessor(cj))
    req = Request(
        safe_quote_url(ep_url),
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": f"https://{netloc}/{raw_slug}/",
        },
    )
    with opener.open(req, timeout=20) as resp:
        html = resp.read().decode("utf-8", errors="replace")

    nekocode_match = re.search(
        r'<meta[^>]+property=["\']nekocode["\'][^>]+content=["\']([^"\']+)["\']',
        html,
        re.I,
    ) or re.search(
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']nekocode["\']',
        html,
        re.I,
    )
    if not nekocode_match:
        raise ValueError(f"No se encontró el token nekocode para el episodio {ep_path} en NekoAnime.")

    nekocode = nekocode_match.group(1).strip()
    info = _nekoanime_post_form(
        opener,
        ep_url,
        netloc,
        {"FirstGet": "true", "InfoApi": "true", "nekocode": nekocode},
    )
    servers_raw = info.get("servers")
    servers = json.loads(servers_raw) if isinstance(servers_raw, str) else (servers_raw or [])
    random_api_key = (info.get("randomApiKey") or "").strip()

    if not servers or not random_api_key:
        raise ValueError(f"No hay servidores disponibles para el episodio {ep_path} en NekoAnime.")

    stream_url = ""
    for srv in servers:
        if not isinstance(srv, list) or len(srv) < 3:
            continue
        try:
            media = _nekoanime_post_form(
                opener,
                ep_url,
                netloc,
                {
                    "srvid": str(srv[2]),
                    "src": str(srv[0]),
                    "nekocode": random_api_key,
                },
            )
        except Exception as e:
            logger.warning(f"Error consultando servidor {srv[0]} de NekoAnime para ep {ep_path}: {e}")
            continue

        if media.get("local") and media.get("server") and media.get("id"):
            sl = media.get("slash", "/")
            stream_url = (
                f"{media['server']}{sl}{media['type']}{sl}"
                f"{media['id']}{sl}{media['numbercod']}{sl}{media['session']}{sl}"
            )
            break

    if not stream_url:
        raise ValueError(f"No se pudo obtener el stream HLS/MP4 para el episodio {ep_path} en NekoAnime.")

    cookie_header = "; ".join(f"{c.name}={c.value}" for c in cj)
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": f"https://{netloc}/",
        "Origin": f"https://{netloc}",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header

    safe_slug = _normalize_slug(slug)
    ep_label = _format_episode_number(episode)
    custom_title = f"{safe_slug} - S01E{ep_label}"
    return stream_url, headers, custom_title


def _resolve_nekoanime_stream(url: str) -> tuple[str, dict[str, str], str]:
    parsed = urlparse(url)
    match = NEKOANIME_PATH_RE.match(parsed.path)
    if not match:
        raise ValueError(
            "URL de NekoAnime no válida. Formato esperado: https://nekoanime.mx/<slug>/ o .../<num>/"
        )

    raw_slug, ep_match = match.groups()
    if not raw_slug or raw_slug.lower() in NEKOANIME_RESERVED_SLUGS:
        raise ValueError(
            "URL de NekoAnime no válida. Formato esperado: https://nekoanime.mx/<slug>/ o .../<num>/"
        )

    netloc = (parsed.netloc or "nekoanime.mx").lower()
    if ep_match:
        episode: int | float = _parse_nekoanime_episode_number(ep_match)
    else:
        info = get_nekoanime_series_info(url)
        episode = info["episodes"][0] if info and info.get("episodes") else 1

    return _resolve_nekoanime_episode_stream(
        netloc=netloc,
        slug=_normalize_slug(raw_slug),
        raw_slug=raw_slug,
        episode=episode,
    )


def _ensure_series_poster(
    series_base_dir: Path,
    poster_url: str | None = None,
    fallback_video: Path | None = None,
) -> Path | None:
    """Save poster.jpg in series_base_dir for Jellyfin/Swiftfin thumbnails."""
    poster_path = series_base_dir / "poster.jpg"
    if poster_path.exists() and poster_path.stat().st_size > 1024:
        return poster_path

    if poster_url:
        try:
            req = Request(poster_url, headers={"User-Agent": DEFAULT_USER_AGENT})
            with urlopen(req, timeout=15) as resp:
                raw = resp.read()
            if raw and len(raw) > 1024:
                if raw[:2] == b"\xff\xd8":
                    poster_path.write_bytes(raw)
                    return poster_path
                with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as tmp:
                    tmp.write(raw)
                    tmp_path = Path(tmp.name)
                try:
                    proc = subprocess.run(
                        ["ffmpeg", "-y", "-i", str(tmp_path), "-q:v", "2", str(poster_path)],
                        capture_output=True,
                        timeout=20,
                    )
                    if proc.returncode == 0 and poster_path.exists() and poster_path.stat().st_size > 1024:
                        return poster_path
                finally:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except Exception:
                        pass
        except Exception as e:
            logger.warning(f"No se pudo descargar poster de serie ({poster_url}): {e}")

    if fallback_video and fallback_video.exists():
        try:
            proc = subprocess.run(
                ["ffmpeg", "-y", "-ss", "00:00:05", "-i", str(fallback_video), "-vframes", "1", "-q:v", "2", str(poster_path)],
                capture_output=True,
                timeout=20,
            )
            if proc.returncode == 0 and poster_path.exists() and poster_path.stat().st_size > 1024:
                return poster_path
        except Exception as e:
            logger.warning(f"No se pudo extraer miniatura de {fallback_video.name}: {e}")

    return None


async def download_series(
    series_info: dict,
    output_dir: Path,
    progress_callback: Callable[[dict], Awaitable[None]] | None = None,
    episode_done_callback: Callable[[int, bool, float, int, str], None] | None = None,
) -> tuple[int, int, list[Path]]:
    """
    Downloads all episodes of a series into output_dir/<safe_slug>/.
    Returns: (successful_count: int, total_count: int, downloaded_paths: list[Path])
    """
    platform = series_info.get("platform", "dramatip")
    default_netlocs = {
        "dramatip": "dramatip.net",
        "dramabox": "dramaboxdb.com",
        "suikora": "suikora.com",
        "nekoanime": "nekoanime.mx",
    }
    netloc = series_info.get("netloc", default_netlocs.get(platform, "dramatip.net"))
    book_id = series_info.get("book_id")
    slug = series_info.get("slug", "series")
    raw_slug = series_info.get("raw_slug", slug)
    lang = series_info.get("lang", "es")
    episodes = series_info.get("episodes", [])
    chapters = series_info.get("chapters", {})
    total = len(episodes)
    safe_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", slug)

    series_base_dir = output_dir.expanduser().resolve() / safe_slug
    series_dir = series_base_dir / "Season 01"
    if not ensure_directories(series_dir):
        raise ValueError(f"Error: No se puede acceder al directorio {series_dir}")

    poster_url = (series_info.get("poster_url") or "").strip()
    if poster_url:
        await asyncio.to_thread(_ensure_series_poster, series_base_dir, poster_url, None)

    safe_dir = str(series_dir)
    successful_count = 0
    downloaded_paths: list[Path] = []
    loop = asyncio.get_running_loop()

    for ep in episodes:
        ep_label = _format_episode_number(ep)
        target_name = f"{safe_slug} - S01E{ep_label}.mp4"
        target_path = series_dir / target_name

        candidate_paths = [
            target_path,
            series_base_dir / target_name,
            series_base_dir / f"{safe_slug}-capitulo-{ep}.mp4",
            series_dir / f"{safe_slug}-capitulo-{ep}.mp4",
            output_dir / f"{safe_slug}-capitulo-{ep}.mp4",
            output_dir.parent / safe_slug / "Season 01" / target_name,
            output_dir.parent / safe_slug / target_name,
            output_dir.parent / f"{safe_slug}-capitulo-{ep}.mp4",
        ]
        found_existing = next(
            (p for p in candidate_paths if p.exists() and p.stat().st_size >= MIN_VALID_EPISODE_BYTES),
            None,
        )

        if found_existing:
            logger.info(f"Capítulo {ep} ya existe ({found_existing.stat().st_size} bytes en {found_existing.name}), omitiendo descarga.")
            successful_count += 1
            downloaded_paths.append(found_existing)
            if progress_callback:
                try:
                    await progress_callback({
                        "episode": ep,
                        "total_episodes": total,
                        "percent": 100,
                        "completed_count": successful_count,
                        "status": "finished",
                    })
                except Exception:
                    pass
            continue

        if target_path.exists():
            logger.warning(
                f"Capítulo {ep} existente parece truncado ({target_path.stat().st_size} bytes < {MIN_VALID_EPISODE_BYTES}), re-descargando."
            )
            try:
                target_path.unlink()
            except Exception:
                pass

        t_ep_start = time.time()
        try:
            if progress_callback:
                try:
                    await progress_callback({
                        "episode": ep,
                        "total_episodes": total,
                        "percent": 0,
                        "completed_count": successful_count,
                        "status": "downloading",
                    })
                except Exception:
                    pass

            last_err: Exception | None = None
            custom_title = f"{safe_slug} - S01E{ep_label}"
            for attempt in range(1, 4):
                try:
                    if platform == "dramabox":
                        stream_url, headers, custom_title = _resolve_dramabox_episode_stream(
                            netloc=netloc,
                            book_id=book_id,
                            slug=safe_slug,
                            raw_slug=raw_slug,
                            lang=lang,
                            episode=ep,
                            chapters=chapters,
                        )
                    elif platform == "suikora":
                        stream_url, headers, custom_title = _resolve_suikora_episode_stream(
                            netloc=netloc,
                            slug=safe_slug,
                            raw_slug=raw_slug,
                            lang=lang,
                            episode=ep,
                            chapters=chapters,
                            cookie_header=series_info.get("cookie_header", ""),
                        )
                    elif platform == "nekoanime":
                        stream_url, headers, custom_title = _resolve_nekoanime_episode_stream(
                            netloc=netloc,
                            slug=safe_slug,
                            raw_slug=raw_slug,
                            episode=ep,
                        )
                    else:
                        stream_url, headers, custom_title = _resolve_dramatip_episode_stream(
                            netloc=netloc,
                            book_id=book_id,
                            slug=slug,
                            lang=lang,
                            episode=ep,
                        )
                    outtmpl = f"{safe_dir}/{custom_title}.%(ext)s"

                    def ep_hook(info: dict) -> None:
                        if not progress_callback:
                            return
                        st = info.get("status")
                        total_b = info.get("total_bytes") or info.get("total_bytes_estimate")
                        down_b = info.get("downloaded_bytes") or 0
                        pct = int(down_b * 100 / total_b) if total_b else 0
                        if st == "finished":
                            pct = 100
                        payload = {
                            "episode": ep,
                            "total_episodes": total,
                            "percent": pct,
                            "completed_count": successful_count,
                            "status": st,
                        }
                        asyncio.run_coroutine_threadsafe(progress_callback(payload), loop)

                    await asyncio.to_thread(_run_ytdlp_download, stream_url, outtmpl, headers, ep_hook)
                    last_err = None
                    break
                except Exception as attempt_err:
                    last_err = attempt_err
                    if attempt < 3:
                        logger.warning(
                            f"Reintentando capítulo {ep} de {slug} (intento {attempt + 1}/3) tras error: {attempt_err}"
                        )
                        await asyncio.sleep(3 * attempt)

            if last_err is not None:
                raise last_err

            ep_path = None
            if target_path.exists() and target_path.stat().st_size > 0:
                ep_path = target_path
            else:
                candidates = [p for p in Path(safe_dir).glob(f"{custom_title}.*") if p.is_file() and p.stat().st_size > 0]
                if candidates:
                    ep_path = max(candidates, key=lambda x: x.stat().st_mtime)

            if ep_path:
                await asyncio.to_thread(ensure_faststart_mp4, ep_path)
                successful_count += 1
                downloaded_paths.append(ep_path)
                ep_duration = time.time() - t_ep_start
                ep_size = ep_path.stat().st_size
                if episode_done_callback:
                    try:
                        episode_done_callback(ep, True, ep_duration, ep_size, "")
                    except Exception:
                        pass
            else:
                if episode_done_callback:
                    try:
                        episode_done_callback(ep, False, time.time() - t_ep_start, 0, "Archivo no encontrado tras descarga")
                    except Exception:
                        pass

            if progress_callback:
                try:
                    await progress_callback({
                        "episode": ep,
                        "total_episodes": total,
                        "percent": 100,
                        "completed_count": successful_count,
                        "status": "finished",
                    })
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"Error descargando capítulo {ep} de {slug}: {e}")
            if episode_done_callback:
                try:
                    episode_done_callback(ep, False, time.time() - t_ep_start, 0, str(e))
                except Exception:
                    pass

    if downloaded_paths:
        await asyncio.to_thread(_ensure_series_poster, series_base_dir, poster_url, downloaded_paths[0])

    return successful_count, total, downloaded_paths


def _prepare_download_target(url: str) -> tuple[str, dict[str, str], str | None]:
    host = (urlparse(url).netloc or "").lower()
    if host == "www.flixgaze.com" or host.endswith(".flixgaze.com"):
        stream_url, headers = _resolve_flixgaze_stream(url)
        return stream_url, headers, None
    if host == "dramatip.net" or host.endswith(".dramatip.net"):
        return _resolve_dramatip_stream(url)
    if host == "dramaboxdb.com" or host.endswith(".dramaboxdb.com"):
        return _resolve_dramabox_stream(url)
    if host == "suikora.com" or host.endswith(".suikora.com"):
        return _resolve_suikora_stream(url)
    if host == "nekoanime.mx" or host.endswith(".nekoanime.mx"):
        return _resolve_nekoanime_stream(url)
    return url, {}, None


def _build_yt_dlp_command(url: str, outtmpl: str, headers: dict[str, str]) -> list[str]:
    cmd = [
        'yt-dlp',
        '--no-warnings',
        '--restrict-filenames',
        # Prefer a Telegram/server-friendly format by default; override with YTDLP_FORMAT.
        '-f', YTDLP_FORMAT,
        '--merge-output-format', 'mp4',
        '-o', outtmpl,
        '--no-cache-dir',
        '--no-progress',
    ]

    host = (urlparse(url).netloc or "").lower()
    skip_cookies = (
        host == "dailymotion.com"
        or host.endswith(".dailymotion.com")
        or host == "dai.ly"
        or host.endswith(".dai.ly")
    )

    if not skip_cookies:
        if YTDLP_COOKIES_FILE:
            cmd.extend(['--cookies', YTDLP_COOKIES_FILE])
        elif YTDLP_COOKIES_FROM_BROWSER:
            cmd.extend(['--cookies-from-browser', YTDLP_COOKIES_FROM_BROWSER])

    if YTDLP_DOWNLOAD_SECTIONS:
        cmd.extend(['--download-sections', YTDLP_DOWNLOAD_SECTIONS])

    if YTDLP_YOUTUBE_PLAYER_CLIENT and (host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")):
        cmd.extend(['--extractor-args', f'youtube:player_client={YTDLP_YOUTUBE_PLAYER_CLIENT}'])

    for key, value in headers.items():
        cmd.extend(['--add-header', f'{key}:{value}'])

    cmd.append(url)
    return cmd


def _format_download_error(stderr_text: str) -> str:
    compact = " ".join(stderr_text.split())[-1500:]

    if 'There is no video in this post' in stderr_text or ('[Instagram]' in stderr_text and 'No video formats found' in stderr_text):
        return 'La publicación de Instagram no contiene video ni audio descargable; parece ser una foto sin música.'

    if 'Requested content is not available, rate-limit reached or login required' in stderr_text:
        message = 'Instagram pidió autenticación o bloqueó temporalmente la extracción anónima.'
        if YTDLP_COOKIES_FILE or YTDLP_COOKIES_FROM_BROWSER:
            return f'{message} Revisa que las cookies montadas sigan vigentes.\n\nDetalle: {compact}'
        return (
            message
            + ' Configura YTDLP_COOKIES_FILE con un cookies.txt exportado del navegador '
            + 'o YTDLP_COOKIES_FROM_BROWSER si el contenedor tiene acceso al perfil del navegador.\n\n'
            + f'Detalle: {compact}'
        )

    if 'Unsupported URL' in stderr_text:
        return f'yt-dlp no pudo extraer una fuente descargable para esta URL.\n\nDetalle: {compact}'

    if 'Not found.' in stderr_text and '[dailymotion]' in stderr_text:
        return f'Dailymotion respondió que el video ya no existe o no está disponible públicamente.\n\nDetalle: {compact}'

    return f'Error: {compact}'


def _parse_time_to_seconds(value: str) -> float:
    parts = [float(part) for part in value.split(":")]
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def _parse_download_sections(value: str) -> list[tuple[float | None, float | None]]:
    ranges: list[tuple[float | None, float | None]] = []
    for section in value.split(","):
        section = section.strip()
        if not section:
            continue
        if section.startswith("*"):
            section = section[1:]
        if "-" not in section:
            continue
        start, end = section.split("-", 1)
        ranges.append((
            _parse_time_to_seconds(start) if start else None,
            _parse_time_to_seconds(end) if end else None,
        ))
    return ranges


def _get_goodshort_aes_key(netloc: str = "dramatip.net") -> bytes:
    global _cached_goodshort_key
    if _cached_goodshort_key is not None:
        return _cached_goodshort_key
    try:
        req = Request(
            f"https://{netloc}/api/goodshort-key",
            headers={
                "User-Agent": DEFAULT_USER_AGENT,
                "Referer": f"https://{netloc}/",
            },
        )
        with urlopen(req, timeout=10) as resp:
            key = resp.read()
            if len(key) == 16:
                _cached_goodshort_key = key
                return key
    except Exception as e:
        logger.warning(f"No se pudo obtener /api/goodshort-key, usando llave por defecto: {e}")
    _cached_goodshort_key = GOODSHORT_OFFLINE_KEY
    return _cached_goodshort_key


def _download_goodshort_hls(url: str, outtmpl: str, headers: dict[str, str], progress_hook) -> bool:
    """
    Downloads and decrypts GoodReels / GoodShort HLS streams that use
    #EXT-X-KEY:METHOD=AES-128,URI="local://offline-key/..." encryption.
    Returns True if handled, False if caller should fall back to yt-dlp.
    """
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    if not (host.endswith(".goodreels.com") or host == "goodreels.com"):
        return False

    req_headers = {"User-Agent": (headers or {}).get("User-Agent", DEFAULT_USER_AGENT)}
    m3u8_text = None
    active_url = url
    try:
        with urlopen(Request(url, headers=req_headers), timeout=15) as resp:
            m3u8_text = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        if re.search(r"(^|\.)acfs\d*\.goodreels\.com$", host, re.IGNORECASE):
            fallback_url = urlunparse(parsed._replace(netloc="v2-akm.goodreels.com"))
            with urlopen(Request(fallback_url, headers=req_headers), timeout=15) as resp:
                m3u8_text = resp.read().decode("utf-8", errors="ignore")
                active_url = fallback_url
        else:
            raise

    if not m3u8_text or "#EXT-X-STREAM-INF" in m3u8_text:
        return False

    segments: list[tuple[str, bool, bytes | None]] = []
    encrypted = False
    current_iv: bytes | None = None
    needs_key = False

    for raw_line in m3u8_text.splitlines():
        line = raw_line.strip()
        if line.startswith("#EXT-X-KEY:"):
            if "METHOD=NONE" in line:
                encrypted = False
                current_iv = None
            elif "METHOD=AES-128" in line:
                encrypted = True
                needs_key = True
                iv_m = re.search(r"IV=0x([0-9a-fA-F]+)", line)
                current_iv = bytes.fromhex(iv_m.group(1).zfill(32)) if iv_m else None
        elif line and not line.startswith("#"):
            seg_url = urljoin(active_url, line)
            segments.append((seg_url, encrypted, current_iv))

    if not segments:
        return False

    aes_key = _get_goodshort_aes_key() if needs_key else b""
    target_mp4 = (
        outtmpl.replace("%(ext)s", "mp4")
        .replace("%(title).100B", "video")
        .replace("%(title)s", "video")
        .replace("%(id)s", "stream")
    )
    total_segs = len(segments)

    with tempfile.TemporaryDirectory() as tmp:
        ts_path = os.path.join(tmp, "merged.ts")
        with open(ts_path, "wb") as out_f:
            for idx, (seg_url, is_enc, iv) in enumerate(segments):
                with urlopen(Request(seg_url, headers=req_headers), timeout=20) as seg_resp:
                    raw = seg_resp.read()
                if is_enc:
                    iv_bytes = iv if iv is not None else idx.to_bytes(16, "big")
                    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv_bytes))
                    decryptor = cipher.decryptor()
                    dec = decryptor.update(raw) + decryptor.finalize()
                    if dec:
                        pad_len = dec[-1]
                        if 1 <= pad_len <= 16 and dec.endswith(bytes([pad_len]) * pad_len):
                            dec = dec[:-pad_len]
                    out_f.write(dec)
                else:
                    out_f.write(raw)

                if progress_hook:
                    try:
                        progress_hook({
                            "status": "downloading",
                            "downloaded_bytes": idx + 1,
                            "total_bytes": total_segs,
                        })
                    except Exception:
                        pass

        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                ts_path,
                "-c",
                "copy",
                "-bsf:a",
                "aac_adtstoasc",
                target_mp4,
            ],
            check=True,
        )

    if progress_hook:
        try:
            progress_hook({
                "status": "finished",
                "downloaded_bytes": total_segs,
                "total_bytes": total_segs,
            })
        except Exception:
            pass

    return True


def _build_ytdlp_options(
    url: str,
    outtmpl: str | None = None,
    headers: dict[str, str] | None = None,
    progress_hook=None,
) -> dict:
    ydl_opts: dict = {
        "restrictfilenames": True,
        "format": YTDLP_FORMAT,
        "merge_output_format": "mp4",
        "cachedir": False,
        "noprogress": True,
        "updatetime": False,
        "progress_hooks": [progress_hook] if progress_hook else [],
        "http_headers": headers or {},
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 45,
        "retries": 5,
        "fragment_retries": 10,
    }
    parsed_host = (urlparse(url).netloc or "").lower()
    skip_cookies = (
        parsed_host == "dailymotion.com"
        or parsed_host.endswith(".dailymotion.com")
        or parsed_host == "dai.ly"
        or parsed_host.endswith(".dai.ly")
        or parsed_host == "nekoanime.mx"
        or parsed_host.endswith(".nekoanime.mx")
    )
    if outtmpl:
        ydl_opts["outtmpl"] = outtmpl
    if not skip_cookies:
        if YTDLP_COOKIES_FILE:
            ydl_opts["cookiefile"] = YTDLP_COOKIES_FILE
        elif YTDLP_COOKIES_FROM_BROWSER:
            ydl_opts["cookiesfrombrowser"] = tuple(YTDLP_COOKIES_FROM_BROWSER.split(":"))
    if YTDLP_DOWNLOAD_SECTIONS:
        ranges = _parse_download_sections(YTDLP_DOWNLOAD_SECTIONS)
        if ranges:
            ydl_opts["download_ranges"] = yt_dlp.utils.download_range_func(None, ranges)

    extractor_args: dict[str, dict[str, list[str]]] = {}
    if YTDLP_YOUTUBE_PLAYER_CLIENT and (
        parsed_host == "youtu.be"
        or parsed_host == "youtube.com"
        or parsed_host.endswith(".youtube.com")
    ):
        extractor_args["youtube"] = {"player_client": [YTDLP_YOUTUBE_PLAYER_CLIENT]}

    if parsed_host == "vt.tiktok.com" or parsed_host.endswith(".tiktok.com"):
        tiktok_args: dict[str, list[str]] = {}
        if YTDLP_TIKTOK_APP_INFO:
            # Force yt-dlp to try TikTok's mobile API before falling back to brittle webpage data.
            tiktok_args["app_info"] = [YTDLP_TIKTOK_APP_INFO]
        if YTDLP_TIKTOK_API_HOSTNAME:
            tiktok_args["api_hostname"] = [YTDLP_TIKTOK_API_HOSTNAME]
        if tiktok_args:
            extractor_args["tiktok"] = tiktok_args

    if extractor_args:
        ydl_opts["extractor_args"] = extractor_args

    return ydl_opts


def _run_ytdlp_download(url: str, outtmpl: str, headers: dict[str, str], progress_hook) -> dict | None:
    if _download_goodshort_hls(url, outtmpl, headers, progress_hook):
        return None

    ydl_opts = _build_ytdlp_options(url, outtmpl=outtmpl, headers=headers, progress_hook=progress_hook)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        return info if isinstance(info, dict) else None


def _run_ytdlp_extract_info(url: str, headers: dict[str, str]) -> dict:
    ydl_opts = _build_ytdlp_options(url, outtmpl=None, headers=headers, progress_hook=None)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        return info if isinstance(info, dict) else {}


INSTAGRAM_SHORTCODE_RE = re.compile(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)", re.IGNORECASE)
INSTAGRAM_MOBILE_UA = (
    "Instagram 275.0.0.27.98 Android (33/13; 420dpi; 1080x2400; "
    "xiaomi/Redmi; 2201116SG; veux; qcom; en_US; 458229237)"
)


def _extract_instagram_shortcode(url: str) -> str | None:
    """Extracts the Instagram post/reel shortcode from a URL."""
    m = INSTAGRAM_SHORTCODE_RE.search(urlparse(url).path or "")
    return m.group(1) if m else None


def _instagram_shortcode_to_media_id(shortcode: str) -> int:
    """Converts an Instagram base64 shortcode into its numeric media_id."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    media_id = 0
    for ch in shortcode:
        media_id = media_id * 64 + alphabet.index(ch)
    return media_id


def _extract_instagram_photo_audio_assets(item: dict) -> dict | None:
    """Extracts highest-res image URL and audio stream metadata from an Instagram API item."""
    if not isinstance(item, dict):
        return None

    # 1. Image URL (single photo or first photo of a carousel)
    image_url = None
    candidates = (item.get("image_versions2") or {}).get("candidates") or []
    if not candidates and item.get("carousel_media"):
        for media in item["carousel_media"]:
            cands = (media.get("image_versions2") or {}).get("candidates") or []
            if cands:
                candidates = cands
                break
    if candidates:
        best_img = max(
            candidates,
            key=lambda c: (c.get("width") or 0) * (c.get("height") or 0),
        )
        image_url = best_img.get("url")

    if not image_url:
        return None

    # 2. Audio URL + start offset + duration
    audio_url = None
    start_ms = 0
    duration_ms = 0

    music_metadata = item.get("music_metadata") or {}
    clips_metadata = item.get("clips_metadata") or {}

    music_info = music_metadata.get("music_info") or clips_metadata.get("music_info") or {}
    if music_info:
        asset = music_info.get("music_asset_info") or {}
        consumption = music_info.get("music_consumption_info") or {}
        audio_url = (
            asset.get("progressive_download_url")
            or asset.get("fast_start_progressive_download_url")
            or asset.get("web_30s_preview_download_url")
        )
        start_ms = consumption.get("audio_asset_start_time_in_ms") or 0
        duration_ms = consumption.get("overlap_duration_in_ms") or asset.get("duration_in_ms") or 0

    if not audio_url:
        orig_sound = (
            music_metadata.get("original_sound_info")
            or clips_metadata.get("original_sound_info")
            or {}
        )
        if orig_sound:
            audio_url = orig_sound.get("progressive_download_url")
            duration_ms = orig_sound.get("duration_in_ms") or 0

    if not audio_url:
        return None

    username = (item.get("user") or {}).get("username") or "instagram"
    safe_user = re.sub(r"[^A-Za-z0-9_.-]+", "_", username).strip("_") or "instagram"

    start_sec = max(0.0, float(start_ms) / 1000.0)
    duration_sec = float(duration_ms) / 1000.0 if duration_ms and duration_ms > 0 else 0.0

    return {
        "image_url": image_url,
        "audio_url": audio_url,
        "start_sec": start_sec,
        "duration_sec": duration_sec,
        "username": safe_user,
    }


def _fetch_instagram_media_info(shortcode: str) -> dict | None:
    """Queries Instagram's media info API using yt-dlp's authenticated InstagramIE (with curl_cffi), falling back to urllib."""
    media_id = _instagram_shortcode_to_media_id(shortcode)

    # Primary path: reuse yt-dlp's initialized InstagramIE (handles curl_cffi TLS impersonation & web API headers)
    try:
        opts: dict = {"quiet": True, "no_warnings": True}
        if YTDLP_COOKIES_FILE and Path(YTDLP_COOKIES_FILE).is_file():
            opts["cookiefile"] = str(YTDLP_COOKIES_FILE)
        with yt_dlp.YoutubeDL(opts) as ydl:
            ie = ydl.get_info_extractor("Instagram")
            ie.initialize()
            data = ie._download_json(
                f"{ie._API_BASE_URL}/media/{media_id}/info/",
                shortcode,
                impersonate=getattr(ie, "_can_impersonate", False) and getattr(ie, "_is_web_app", False),
                headers=ie._api_headers,
                fatal=False,
            )
            items = (data or {}).get("items") or []
            if items:
                return items[0]
    except Exception as e:
        logger.warning("InstagramIE media info fallback failed for %s: %s", shortcode, e)

    api_url = f"https://i.instagram.com/api/v1/media/{media_id}/info/"

    handlers = []
    if YTDLP_COOKIES_FILE and Path(YTDLP_COOKIES_FILE).is_file():
        cj = http.cookiejar.MozillaCookieJar(YTDLP_COOKIES_FILE)
        cj.load(ignore_discard=True, ignore_expires=True)
        handlers.append(HTTPCookieProcessor(cj))

    opener = build_opener(*handlers)
    req = Request(
        api_url,
        headers={
            "User-Agent": INSTAGRAM_MOBILE_UA,
            "X-IG-App-ID": "936619743392459",
            "Accept": "*/*",
        },
    )
    with opener.open(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    items = payload.get("items") or []
    return items[0] if items else None


def _download_binary_file(url: str, dest: Path) -> None:
    req = Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
    with urlopen(req, timeout=30) as resp, open(dest, "wb") as fh:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            fh.write(chunk)


async def _download_instagram_photo_with_audio(
    url: str,
    output_dir: Path,
    progress_callback: ProgressCallback | None = None,
) -> Path | None:
    """Detects an Instagram photo post with background audio and renders an MP4 video with ffmpeg."""
    shortcode = _extract_instagram_shortcode(url)
    if not shortcode:
        return None

    try:
        item = await asyncio.to_thread(_fetch_instagram_media_info, shortcode)
    except Exception as exc:
        logger.warning("Failed to fetch Instagram media info for %s: %s", shortcode, exc)
        return None

    assets = _extract_instagram_photo_audio_assets(item) if item else None
    if not assets:
        return None

    out_path = output_dir.expanduser().resolve() / f"Photo_by_{assets['username']}-{shortcode}.mp4"

    with tempfile.TemporaryDirectory(prefix="ig_photo_audio_") as tmpdir:
        tmp = Path(tmpdir)
        img_path = tmp / "photo.jpg"
        audio_path = tmp / "audio.m4a"

        await asyncio.to_thread(_download_binary_file, assets["image_url"], img_path)
        await asyncio.to_thread(_download_binary_file, assets["audio_url"], audio_path)

        cmd = [
            "ffmpeg",
            "-y",
            "-loop",
            "1",
            "-framerate",
            "2",
            "-i",
            str(img_path),
            "-ss",
            f"{assets['start_sec']:.3f}",
            "-i",
            str(audio_path),
        ]
        if assets["duration_sec"] > 0:
            cmd.extend(["-t", f"{assets['duration_sec']:.3f}"])
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-tune",
                "stillimage",
                "-preset",
                str(FFMPEG_PRESET),
                "-crf",
                str(FFMPEG_CRF),
                "-vf",
                "scale='min(1080,iw)':-2,pad=ceil(iw/2)*2:ceil(ih/2)*2,setsar=1",
                "-r",
                "10",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                "-shortest",
                str(out_path),
            ]
        )

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()
        if process.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
            err_msg = stderr.decode(errors="ignore").strip()[-600:]
            logger.error("ffmpeg failed rendering Instagram photo+audio %s: %s", shortcode, err_msg)
            return None

    if progress_callback:
        try:
            size = out_path.stat().st_size
            await progress_callback(
                {
                    "status": "finished",
                    "downloaded_bytes": size,
                    "total_bytes": size,
                }
            )
        except Exception:
            pass

    logger.info(
        "Rendered Instagram photo+audio %s -> %s (%.2f MB)",
        shortcode,
        out_path.name,
        out_path.stat().st_size / (1024 * 1024),
    )
    return out_path


def _summarize_media_info(
    raw_info: dict | None,
    url: str,
    file_path: Path | None = None,
    probed: dict | None = None,
) -> dict:
    """Build a compact, JSON-serializable metadata summary from yt-dlp info and ffprobe."""
    info = raw_info if isinstance(raw_info, dict) else {}
    probed_meta = probed if isinstance(probed, dict) else {}
    fallback_stem = file_path.stem if file_path else "video"
    title = info.get("title") or (info.get("description") or "").splitlines()[0:1]
    if isinstance(title, list):
        title = title[0] if title else fallback_stem
    title = str(title or fallback_stem).strip()

    author = (
        info.get("uploader")
        or info.get("uploader_id")
        or info.get("channel")
        or info.get("creator")
        or ""
    )
    description = str(info.get("description") or "")
    if len(description) > 4000:
        description = description[:4000]

    duration = info.get("duration")
    if duration is None:
        duration = probed_meta.get("duration")

    return {
        "id": str(info.get("id") or fallback_stem),
        "title": title,
        "author": str(author),
        "duration": float(duration) if duration is not None else None,
        "width": info.get("width") or probed_meta.get("width"),
        "height": info.get("height") or probed_meta.get("height"),
        "description": description,
        "webpage_url": str(info.get("webpage_url") or url),
        "extractor": str(info.get("extractor_key") or info.get("extractor") or ""),
    }


async def extract_video_metadata(url: str) -> Tuple[bool, str, dict]:
    """Extract media metadata using the bot's download engine without saving the video."""
    if not validate_url(url):
        return False, "URL no válida o dominio no soportado", {}

    try:
        effective_url, headers, custom_title = _prepare_download_target(url)
        raw_info = await asyncio.to_thread(_run_ytdlp_extract_info, effective_url, headers)
        summary = _summarize_media_info(raw_info, url)
        if custom_title and not raw_info.get("title"):
            summary["title"] = custom_title
        return True, "Metadatos extraídos", summary
    except DownloadError as e:
        return False, _format_download_error(str(e)), {}
    except Exception as e:
        logger.error(f"Error extracting video metadata: {e}")
        return False, f"Error: {str(e)}", {}


async def download_video_with_metadata(
    url: str,
    output_dir: Path,
    progress_callback: ProgressCallback | None = None,
) -> Tuple[bool, str, Path, dict]:
    """
    Download video from supported platforms using the bot's engine and return metadata.
    Returns: (success: bool, message: str, file_path: Path, metadata: dict)
    """
    if not validate_url(url):
        return False, "URL no válida o dominio no soportado", Path(), {}

    if not ensure_directories(output_dir):
        return False, f"Error: No se puede acceder al directorio {output_dir}", Path(), {}

    try:
        safe_dir = str(output_dir.expanduser().resolve())
        allowed_extensions = {'.mp4', '.mkv', '.webm', '.mov'}
        before_files = {p for p in output_dir.iterdir() if p.is_file() and p.suffix.lower() in allowed_extensions} if output_dir.exists() else set()

        effective_url, headers, custom_title = _prepare_download_target(url)
        if custom_title:
            outtmpl = f"{safe_dir}/{custom_title}.%(ext)s"
        else:
            outtmpl = f"{safe_dir}/%(title).200B-%(id)s.%(ext)s"
        loop = asyncio.get_running_loop()

        def hook(info: dict) -> None:
            if not progress_callback:
                return
            clean = {
                "status": info.get("status"),
                "downloaded_bytes": info.get("downloaded_bytes"),
                "total_bytes": info.get("total_bytes") or info.get("total_bytes_estimate"),
                "speed": info.get("speed"),
                "eta": info.get("eta"),
                "filename": info.get("filename"),
            }
            asyncio.run_coroutine_threadsafe(progress_callback(clean), loop)

        last_download_error: DownloadError | None = None
        raw_info: dict | None = None
        max_attempts = max(1, YTDLP_TIKTOK_RETRIES if "tiktok.com" in (urlparse(effective_url).netloc or "").lower() else 3)
        for attempt in range(1, max_attempts + 1):
            try:
                raw_info = await asyncio.to_thread(_run_ytdlp_download, effective_url, outtmpl, headers, hook)
                last_download_error = None
                break
            except DownloadError as e:
                last_download_error = e
                error_text = str(e)
                transient_tiktok_error = (
                    "[TikTok]" in error_text
                    and "Unable to extract universal data for rehydration" in error_text
                )
                if not transient_tiktok_error or attempt >= max_attempts:
                    raise
                logger.warning(
                    "TikTok extraction failed with universal-data error; retrying attempt %s/%s",
                    attempt + 1,
                    max_attempts,
                )
                await asyncio.sleep(2 * attempt)

        if last_download_error is not None:
            raise last_download_error

        candidate_files = [p for p in output_dir.iterdir() if p.is_file() and p.suffix.lower() in allowed_extensions]
        if not candidate_files:
            return False, "No se encontró el archivo de video descargado", Path(), {}

        new_files = [p for p in candidate_files if p not in before_files]
        latest_file = max(new_files, key=lambda x: x.stat().st_mtime) if new_files else max(candidate_files, key=lambda x: x.stat().st_mtime)
        await asyncio.to_thread(ensure_faststart_mp4, latest_file)
        probed = await probe_video_metadata(latest_file)
        metadata = _summarize_media_info(raw_info, url, file_path=latest_file, probed=probed)
        if custom_title and not (raw_info or {}).get("title"):
            metadata["title"] = custom_title
        return True, "Descarga exitosa", latest_file, metadata

    except DownloadError as e:
        err_str = str(e)
        host = (urlparse(url).netloc or "").lower()
        if (
            ("instagram.com" in host or "instagr.am" in host)
            and (
                "No video formats found" in err_str
                or "There is no video in this post" in err_str
            )
        ):
            logger.info("Instagram post has no video formats; checking for photo with audio...")
            try:
                fallback_path = await _download_instagram_photo_with_audio(
                    url,
                    output_dir,
                    progress_callback=progress_callback,
                )
                if fallback_path and fallback_path.exists():
                    probed = await probe_video_metadata(fallback_path)
                    shortcode = _extract_instagram_shortcode(url) or fallback_path.stem
                    metadata = _summarize_media_info(
                        {"id": shortcode, "title": fallback_path.stem, "webpage_url": url, "extractor": "InstagramPhotoAudio"},
                        url,
                        file_path=fallback_path,
                        probed=probed,
                    )
                    return True, "Foto con audio convertida a video exitosamente", fallback_path, metadata
            except Exception as fallback_exc:
                logger.warning("Instagram photo+audio fallback failed: %s", fallback_exc)
        return False, _format_download_error(err_str), Path(), {}
    except Exception as e:
        logger.error(f"Error downloading video: {e}")
        return False, f"Error: {str(e)}", Path(), {}


async def download_video(url: str, output_dir: Path, progress_callback: ProgressCallback | None = None) -> Tuple[bool, str, Path]:
    """
    Download video from supported platforms using yt-dlp.
    Returns: (success: bool, message: str, file_path: Path)
    """
    ok, msg, file_path, _ = await download_video_with_metadata(
        url=url,
        output_dir=output_dir,
        progress_callback=progress_callback,
    )
    return ok, msg, file_path
