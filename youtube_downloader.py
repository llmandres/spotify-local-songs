"""Download a single YouTube / YouTube Music track as a Spotify-friendly MP3.

YouTube now requires yt-dlp to solve JavaScript challenges before it hands out
audio formats. That needs two things:

* the ``yt-dlp-ejs`` package (the solver scripts; installed with ``yt-dlp[default]``)
* a JavaScript runtime on PATH: Deno (preferred), Node.js 22+, QuickJS or Bun

Without them YouTube only returns thumbnails/storyboards and every download
fails with "Requested format is not available".
"""
import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.request

import yt_dlp
from mutagen.id3 import ID3, TIT2, TPE1, TALB, APIC, error as ID3Error
from mutagen.mp3 import MP3
from PIL import Image, ImageOps

from audio_manager import make_writable, safe_filename, _NO_WINDOW

try:
    from yt_dlp.cookies import CookieLoadError
except ImportError:  # older yt-dlp
    CookieLoadError = None

try:
    import yt_dlp_ejs  # noqa: F401
    HAS_EJS = True
except ImportError:
    HAS_EJS = False

# Order matters: yt-dlp tries them in this order
_JS_RUNTIME_BINARIES = (("deno", "deno"), ("node", "node"), ("quickjs", "qjs"), ("bun", "bun"))

# Chromium browsers on Windows encrypt cookies with a key only the browser itself can read
CHROMIUM_BROWSERS = {"chrome", "edge", "brave", "opera", "vivaldi", "chromium"}

# Player clients that usually still answer when YouTube says "confirm you're not a bot"
FALLBACK_PLAYER_CLIENTS = ["web_embedded", "tv_simply", "mweb"]

_JUNK_TITLE_RE = re.compile(
    r"\s*[\(\[]\s*(official\s*(music\s*)?(video|audio|visuali[sz]er|lyric(s)?\s*video)|"
    r"lyric(s)?(\s*video)?|audio|visuali[sz]er|hd|hq|4k|mv|m/v|video\s*oficial|"
    r"official|clip\s*officiel)\s*[\)\]]",
    re.IGNORECASE,
)


class DownloadCancelled(Exception):
    pass


# ----------------------------------------------------------------------------
# Environment checks
# ----------------------------------------------------------------------------

def find_ffmpeg():
    return shutil.which("ffmpeg")


def _node_is_supported(path):
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True,
                             timeout=5, creationflags=_NO_WINDOW).stdout.strip()
        return int(out.lstrip("v").split(".")[0]) >= 22
    except Exception:
        return False


def find_js_runtime():
    """Return (name, path) of the first usable JS runtime, or (None, None)."""
    for name, binary in _JS_RUNTIME_BINARIES:
        path = shutil.which(binary)
        if not path:
            continue
        if name == "node" and not _node_is_supported(path):
            continue
        return name, path
    return None, None


def _js_runtime_options():
    try:
        from yt_dlp.globals import supported_js_runtimes
        supported = set(supported_js_runtimes.value.keys())
    except Exception:
        return {}

    runtimes = {}
    for name, binary in _JS_RUNTIME_BINARIES:
        if name not in supported:
            continue
        path = shutil.which(binary)
        if path:
            runtimes[name] = {"path": path}
    opts = {}
    if runtimes:
        opts["js_runtimes"] = runtimes
    if not HAS_EJS:
        # Fall back to fetching the challenge solver scripts from GitHub
        opts["remote_components"] = {"ejs:github"}
    return opts


# ----------------------------------------------------------------------------
# Metadata helpers
# ----------------------------------------------------------------------------

def _clean_title(title):
    cleaned = _JUNK_TITLE_RE.sub("", title or "").strip(" -|")
    return cleaned or (title or "").strip()


def _guess_tags(info):
    """Work out (title, artist, album) from the yt-dlp info dict."""
    raw_title = info.get("track") or info.get("title") or "Unknown Title"
    artist = info.get("artist") or info.get("creator")
    if not artist and info.get("artists"):
        artist = ", ".join(info["artists"])
    title = _clean_title(raw_title)

    if not artist and not info.get("track") and " - " in title:
        # "Artist - Song" is the de-facto naming scheme for music uploads
        maybe_artist, maybe_title = title.split(" - ", 1)
        if maybe_artist.strip() and maybe_title.strip():
            artist, title = maybe_artist.strip(), _clean_title(maybe_title)

    if not artist:
        artist = info.get("uploader") or info.get("channel") or ""
        artist = re.sub(r"\s*-\s*Topic$", "", artist)
        artist = re.sub(r"VEVO$", "", artist).strip()

    album = info.get("album") or title
    return title, artist, album


def _get_cover_jpeg(info, size=640):
    """Download the best thumbnail and center-crop it to a square cover."""
    thumbs = [t for t in (info.get("thumbnails") or []) if t.get("url")]
    thumbs.sort(key=lambda t: (t.get("preference") or 0, (t.get("width") or 0) * (t.get("height") or 0)),
                reverse=True)
    urls = [t["url"] for t in thumbs]
    if info.get("thumbnail"):
        urls.insert(0, info["thumbnail"])

    for url in urls[:6]:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
            with Image.open(io.BytesIO(raw)) as img:
                img = _trim_letterbox(img.convert("RGB"))
                img = ImageOps.fit(img, (size, size), Image.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=90)
                return buf.getvalue()
        except Exception:
            continue
    return None


def _trim_letterbox(img):
    """Remove the black bars YouTube adds around 4:3 / square artwork."""
    try:
        gray = img.convert("L").point(lambda p: 255 if p > 24 else 0)
        box = gray.getbbox()
        if not box:
            return img
        left, top, right, bottom = box
        w, h = img.size
        # Only strip bars that run the full length of an edge, never crop into the artwork
        if top <= 2 and bottom >= h - 2 and (right - left) >= h * 0.9:
            return img.crop((left, 0, right, h))
        if left <= 2 and right >= w - 2 and (bottom - top) >= w * 0.5:
            return img.crop((0, top, w, bottom))
    except Exception:
        pass
    return img


def _write_spotify_tags(filepath, title, artist, album, cover_jpeg_bytes=None):
    audio = MP3(filepath, ID3=ID3)
    try:
        audio.add_tags()
    except ID3Error:
        pass
    tags = audio.tags
    tags.clear()
    tags.add(TIT2(encoding=1, text=title))
    tags.add(TPE1(encoding=1, text=artist))
    tags.add(TALB(encoding=1, text=album))
    if cover_jpeg_bytes:
        tags.add(APIC(encoding=0, mime="image/jpeg", type=3, desc="Cover", data=cover_jpeg_bytes))
    # Spotify reads ID3v2.3 most reliably
    audio.save(v2_version=3)


def _unique_path(folder, name):
    base = os.path.join(folder, f"{name}.mp3")
    if not os.path.exists(base):
        return base
    i = 2
    while os.path.exists(os.path.join(folder, f"{name} ({i}).mp3")):
        i += 1
    return os.path.join(folder, f"{name} ({i}).mp3")


# ----------------------------------------------------------------------------
# Error messages
# ----------------------------------------------------------------------------

def _is_cookie_error(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if CookieLoadError is not None and isinstance(exc, CookieLoadError):
            return True
        msg = str(exc).lower()
        if "cookie" in msg and any(k in msg for k in ("load", "decrypt", "copy", "database", "dpapi")):
            return True
        exc = exc.__cause__ or exc.__context__ or getattr(exc, "exc_info", (None, None))[1]
    return False


def _is_bot_check(msg):
    low = str(msg).lower()
    return "sign in to confirm" in low and "not a bot" in low


def _friendly_error(msg):
    low = msg.lower()
    msg = re.sub(r"^ERROR:\s*", "", msg.strip())
    hints = []
    if "sign in to confirm" in low or "not a bot" in low:
        hints.append("YouTube is blocking this connection. Wait a few minutes and try again, or "
                     "sign in: load a cookies.txt file, or pick 'Firefox' under Sign-in cookies "
                     "(Firefox must be installed and logged into YouTube).")
    if "requested format is not available" in low or "n challenge" in low or "only images are available" in low:
        runtime, _ = find_js_runtime()
        if not runtime:
            hints.append("No JavaScript runtime was found. Install Deno (winget install DenoLand.Deno) "
                         "or Node.js 22+, then restart the app.")
        if not HAS_EJS:
            hints.append("The yt-dlp-ejs package is missing: pip install -U \"yt-dlp[default]\"")
    if "private video" in low or "video unavailable" in low:
        hints.append("This video is private, removed or region-locked.")
    if "ffmpeg" in low or "ffprobe" in low:
        hints.append("Install FFmpeg (winget install Gyan.FFmpeg) and make sure it is on your PATH.")
    if "http error 403" in low:
        hints.append("YouTube refused the request. Update yt-dlp (pip install -U \"yt-dlp[default]\") "
                     "and try again.")
    if hints:
        msg += "\n\n" + "\n".join(f"• {h}" for h in hints)
    return msg


class _QuietLogger:
    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass


# ----------------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------------

def download_audio(url, output_folder, on_success=None, on_error=None, on_progress=None,
                   cookiefile=None, cookies_browser=None, cancel_event=None):
    """Download one track in a background thread.

    on_progress(fraction_or_None, text, title_or_None) is called from the worker thread.
    on_success(title, final_path, note) / on_error(message_or_None_if_cancelled) likewise.
    Returns a threading.Event; set it to cancel.
    """
    cancel_event = cancel_event or threading.Event()

    state = {"title": None}

    def report(fraction, text):
        if on_progress:
            on_progress(fraction, text, state["title"])

    def progress_hook(d):
        if cancel_event.is_set():
            raise DownloadCancelled()
        if not state["title"]:
            state["title"] = (d.get("info_dict") or {}).get("title")
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            frac = min(done / total, 1.0) if total else None
            speed = d.get("speed")
            extra = f" · {speed / 1048576:.1f} MB/s" if speed else ""
            report(frac * 0.85 if frac is not None else None,
                   f"Downloading{f' {frac * 100:.0f}%' if frac is not None else '…'}{extra}")
        elif d.get("status") == "finished":
            report(0.86, "Converting to MP3…")

    def pp_hook(d):
        if cancel_event.is_set():
            raise DownloadCancelled()
        if d.get("status") == "started" and d.get("postprocessor") == "ExtractAudio":
            report(0.88, "Converting to MP3…")

    def build_opts(temp_dir, use_cookies, player_clients=None):
        opts = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
            "noplaylist": True,
            "playlist_items": "1",
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "logger": _QuietLogger(),
            "retries": 5,
            "fragment_retries": 5,
            "windowsfilenames": True,
            # Trust the Windows certificate store instead of certifi's bundle, so HTTPS works
            # behind antivirus web shields / corporate proxies that re-sign traffic
            "compat_opts": {"no-certifi"},
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [pp_hook],
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
            # Encode straight to the format Spotify likes, in a single pass
            "postprocessor_args": {"extractaudio": ["-ar", "44100", "-ac", "2", "-map_metadata", "-1"]},
        }
        opts.update(_js_runtime_options())
        if player_clients:
            opts["extractor_args"] = {"youtube": {"player_client": player_clients}}
            # These clients often only offer audio muxed with video; 720p already has the best audio
            opts["format"] = "bestaudio/best[height<=720]/best"
        if use_cookies:
            if cookiefile and os.path.isfile(cookiefile):
                opts["cookiefile"] = cookiefile
            elif cookies_browser:
                opts["cookiesfrombrowser"] = (cookies_browser,)
        return opts

    def extract(temp_dir, use_cookies):
        try:
            with yt_dlp.YoutubeDL(build_opts(temp_dir, use_cookies)) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as e:
            if not _is_bot_check(e) or cancel_event.is_set():
                raise
            report(None, "YouTube blocked the request, trying another way…")
            opts = build_opts(temp_dir, use_cookies, FALLBACK_PLAYER_CLIENTS)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        if info.get("_type") == "playlist" and info.get("entries"):
            info = next(e for e in info["entries"] if e)
        return info

    def run():
        temp_dir = tempfile.mkdtemp(prefix="spotify_dl_")
        wants_cookies = bool((cookiefile and os.path.isfile(cookiefile)) or cookies_browser)
        cookie_note = ""
        try:
            if not find_ffmpeg():
                raise RuntimeError("FFmpeg was not found.")

            report(None, "Fetching video info…")
            try:
                info = extract(temp_dir, wants_cookies)
            except DownloadCancelled:
                raise
            except Exception as e:
                if not wants_cookies or not _is_cookie_error(e) or cancel_event.is_set():
                    raise
                # Browser cookies could not be read (Chrome/Edge lock them on Windows): go without
                cookie_note = f"Couldn't read {cookies_browser or 'cookie'} cookies, downloaded without them."
                report(None, "Cookies unavailable, retrying without them…")
                info = extract(temp_dir, False)

            mp3_path = None
            for dl in info.get("requested_downloads") or []:
                if dl.get("filepath") and os.path.isfile(dl["filepath"]):
                    mp3_path = dl["filepath"]
            if not mp3_path:
                candidates = [os.path.join(temp_dir, f) for f in os.listdir(temp_dir) if f.lower().endswith(".mp3")]
                mp3_path = candidates[0] if candidates else None
            if not mp3_path:
                raise FileNotFoundError("yt-dlp finished but no MP3 was produced.")

            if cancel_event.is_set():
                raise DownloadCancelled()

            report(0.94, "Adding cover art and tags…")
            title, artist, album = _guess_tags(info)
            _write_spotify_tags(mp3_path, title, artist, album, _get_cover_jpeg(info))

            name = safe_filename(title) or info.get("id") or "download"
            final_path = _unique_path(output_folder, name)
            shutil.move(mp3_path, final_path)
            make_writable(final_path)

            report(1.0, "Done")
            if on_success:
                on_success(title, final_path, cookie_note)
        except DownloadCancelled:
            if on_error:
                on_error(None)
        except Exception as e:
            if on_error:
                # yt-dlp may wrap our DownloadCancelled in its own error type
                on_error(None if cancel_event.is_set() else _friendly_error(str(e)))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    threading.Thread(target=run, daemon=True).start()
    return cancel_event
