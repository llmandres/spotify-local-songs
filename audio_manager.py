import os
import io
import stat
import shutil
import subprocess
import tempfile
from PIL import Image, ImageOps
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, APIC, TIT2, TPE1, TALB, ID3NoHeaderError

AUDIO_EXTENSIONS = ('.mp3', '.m4a', '.aac', '.wav', '.flac', '.ogg', '.opus', '.webm', '.wma')

# Hide the console window ffmpeg would otherwise flash in the windowed exe
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


_FORBIDDEN_CHARS = set('\\/:*?"<>|')


def safe_filename(name):
    """Make a string safe to use as a Windows file name (without extension)."""
    cleaned = "".join(c for c in name if c not in _FORBIDDEN_CHARS and ord(c) >= 32)
    return " ".join(cleaned.split()).strip(" .")[:150]


def make_writable(path):
    try:
        mode = os.stat(path).st_mode
        if not mode & stat.S_IWRITE:
            os.chmod(path, mode | stat.S_IWRITE)
    except OSError:
        pass


def is_real_mp3(path):
    try:
        MP3(path)
        return True
    except Exception:
        return False


def convert_to_mp3(src, dst, keep_metadata=True):
    """Re-encode any audio file into a real MP3 Spotify can play. Raises on failure."""
    cmd = [
        'ffmpeg', '-y', '-i', src,
        '-vn', '-ar', '44100', '-ac', '2', '-b:a', '192k',
        '-map_metadata', '0' if keep_metadata else '-1',
        '-id3v2_version', '3' if keep_metadata else '0',
        '-f', 'mp3', dst,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=300, creationflags=_NO_WINDOW)
    except FileNotFoundError:
        raise RuntimeError("This file is not a real MP3 and FFmpeg is not installed (or not on PATH) to convert it.")
    if result.returncode != 0 or not os.path.isfile(dst):
        err = result.stderr.decode('utf-8', errors='replace').strip().splitlines()
        raise RuntimeError(f"FFmpeg could not convert the file: {err[-1] if err else 'unknown error'}")


def prepare_cover(image_path, size=500):
    """Load an image, center-crop it to a square and return JPEG bytes."""
    with Image.open(image_path) as img:
        img = ImageOps.exif_transpose(img)
        img = ImageOps.fit(img.convert("RGB"), (size, size), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        return buf.getvalue()


def _join_text(tags, key):
    parts = []
    for fr in tags.getall(key):
        if fr.text:
            parts.extend(str(t) for t in fr.text if t)
    return '/'.join(parts)


class AudioMetadata:
    def __init__(self, filepath):
        self.filepath = filepath
        self.title = os.path.splitext(os.path.basename(filepath))[0]
        self.artist = ""
        self.album = ""
        self.image_data = None
        self.load()

    def load(self):
        # Read ID3 directly so tags still load when the audio stream itself is odd
        try:
            tags = ID3(self.filepath)
        except ID3NoHeaderError:
            return
        except Exception as e:
            print(f"Error loading {self.filepath}: {e}")
            return

        title = _join_text(tags, 'TIT2')
        if title.strip():
            self.title = title
        self.artist = _join_text(tags, 'TPE1')
        self.album = _join_text(tags, 'TALB')

        apics = tags.getall('APIC')
        front = [a for a in apics if a.type == 3]
        if front or apics:
            self.image_data = (front or apics)[0].data

    def save(self, title, artist, album, new_image_path=None, new_filepath=None):
        dest_path = new_filepath if new_filepath else self.filepath
        src_abs = os.path.abspath(self.filepath)
        dest_abs = os.path.abspath(dest_path)
        renaming = src_abs != dest_abs
        same_file_other_case = renaming and os.path.normcase(src_abs) == os.path.normcase(dest_abs)

        if renaming and not same_file_other_case and os.path.exists(dest_path):
            return False, f"Another file named \"{os.path.basename(dest_path)}\" already exists in this folder. Use a different title."

        temp_dir = tempfile.mkdtemp()
        temp_path = os.path.join(temp_dir, "temp_edit.mp3")

        try:
            cover_data = prepare_cover(new_image_path) if new_image_path and os.path.exists(new_image_path) else None

            # Files that are really M4A/WebM/etc. renamed to .mp3 can't take ID3 tags; convert them
            if is_real_mp3(self.filepath):
                shutil.copyfile(self.filepath, temp_path)
            else:
                convert_to_mp3(self.filepath, temp_path)

            try:
                tags = ID3(temp_path)
            except ID3NoHeaderError:
                tags = ID3()

            for key in ('TIT2', 'TPE1', 'TALB'):
                tags.delall(key)
            tags.add(TIT2(encoding=1, text=title))
            tags.add(TPE1(encoding=1, text=artist))
            tags.add(TALB(encoding=1, text=album))

            if cover_data is None and self.image_data and not tags.getall('APIC'):
                # Conversion may drop the embedded cover; keep the one we already had
                cover_data = self.image_data

            if cover_data is not None:
                tags.delall('APIC')
                tags.add(APIC(encoding=0, mime='image/jpeg', type=3, desc='Cover', data=cover_data))

            tags.save(temp_path, v2_version=3)

            make_writable(self.filepath)
            if renaming and not same_file_other_case:
                shutil.move(temp_path, dest_path)
                try:
                    os.remove(self.filepath)
                except OSError:
                    print(f"Warning: Could not remove old file {self.filepath} because it is in use.")
            else:
                os.replace(temp_path, self.filepath)
                if same_file_other_case:
                    os.rename(self.filepath, dest_path)

            self.filepath = dest_path
            self.title = title
            self.artist = artist
            self.album = album
            if cover_data is not None:
                self.image_data = cover_data

            return True, ""
        except Exception as e:
            print(f"Error saving {self.filepath}: {e}")
            return False, str(e)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


def get_mp3_files(folder_path):
    if not os.path.isdir(folder_path):
        return []
    files = [os.path.join(folder_path, f) for f in os.listdir(folder_path) if f.lower().endswith('.mp3')]
    return sorted(files, key=lambda p: os.path.basename(p).lower())
