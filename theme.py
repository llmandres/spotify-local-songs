"""Colors, fonts and icons shared by the UI."""
import os
import sys
import colorsys

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageFont, ImageFilter


def resource_path(*parts):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


# --- Palette ---------------------------------------------------------------
BG = "#000000"            # window background, gaps between panels
PANEL = "#121212"         # sidebar / main panels
CARD = "#1a1a1a"
ELEVATED = "#1f1f1f"      # inputs, chips
ELEVATED_HOVER = "#2a2a2a"
ROW_HOVER = "#1f1f1f"
ROW_ACTIVE = "#2a2a2a"
BORDER = "#2e2e2e"
BORDER_FOCUS = "#a7a7a7"
TEXT = "#ffffff"
SUBTEXT = "#b3b3b3"
MUTED = "#7c7c7c"
GREEN = "#1ed760"
GREEN_HOVER = "#3be477"
GREEN_PRESSED = "#169c46"
ON_GREEN = "#000000"
RED = "#f3727f"
AMBER = "#ffa42b"

# --- Fonts -----------------------------------------------------------------
FONT_REGULAR = "Segoe UI"
FONT_MEDIUM = "Segoe UI Semibold"
FONT_SEMIBOLD = "Segoe UI Semibold"
FONT_BOLD = "Segoe UI"
FONT_BLACK = "Segoe UI Black"

_FONT_FILES = ("Figtree-Regular.ttf", "Figtree-Medium.ttf", "Figtree-SemiBold.ttf",
               "Figtree-Bold.ttf", "Figtree-ExtraBold.ttf")


def load_fonts(root):
    """Register the bundled Figtree font; fall back to Segoe UI if that fails."""
    global FONT_REGULAR, FONT_MEDIUM, FONT_SEMIBOLD, FONT_BOLD, FONT_BLACK
    for name in _FONT_FILES:
        path = resource_path("assets", "fonts", name)
        if os.path.isfile(path):
            try:
                if sys.platform.startswith("win"):
                    # enumerable=True so Tk can see the family by name
                    ctk.FontManager.windows_load_font(path, private=True, enumerable=True)
                else:
                    ctk.FontManager.load_font(path)
            except Exception:
                pass

    import tkinter.font as tkfont
    families = set(tkfont.families(root))
    if "Figtree" in families:
        FONT_REGULAR = "Figtree"
        FONT_BOLD = "Figtree"
        FONT_MEDIUM = "Figtree Medium" if "Figtree Medium" in families else "Figtree"
        FONT_SEMIBOLD = "Figtree SemiBold" if "Figtree SemiBold" in families else "Figtree"
        FONT_BLACK = "Figtree ExtraBold" if "Figtree ExtraBold" in families else "Figtree"


def font(size, weight="regular"):
    family = {"regular": FONT_REGULAR, "medium": FONT_MEDIUM, "semibold": FONT_SEMIBOLD,
              "bold": FONT_BOLD, "black": FONT_BLACK}[weight]
    return ctk.CTkFont(family=family, size=size, weight="bold" if weight == "bold" else "normal")


def font_file(weight="regular"):
    name = {"regular": "Figtree-Regular.ttf", "semibold": "Figtree-SemiBold.ttf",
            "bold": "Figtree-Bold.ttf", "black": "Figtree-ExtraBold.ttf"}[weight]
    return resource_path("assets", "fonts", name)


# --- Icons (Segoe MDL2 / Fluent glyphs rendered to images) ------------------
ICON_GLYPHS = {
    "add": "\uE710",
    "refresh": "\uE72C",
    "search": "\uE721",
    "folder": "\uE8B7",
    "folder_open": "\uE838",
    "download": "\uE896",
    "music": "\uE8D6",
    "save": "\uE74E",
    "undo": "\uE7A7",
    "close": "\uE711",
    "check": "\uE73E",
    "error": "\uE783",
    "info": "\uE946",
    "photo": "\uE91B",
    "edit": "\uE70F",
    "link": "\uE71B",
    "lock": "\uE72E",
    "paste": "\uE77F",
    "open_external": "\uE8A7",
    "import": "\uE8B5",
}

_icon_font_path = None
for _candidate in ("SegoeIcons.ttf", "segmdl2.ttf"):
    _p = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", _candidate)
    if os.path.isfile(_p):
        _icon_font_path = _p
        break

_icon_cache = {}


def icon_pil(name, px, color):
    """Return a PIL RGBA image of the glyph, or None when no icon font exists."""
    if not _icon_font_path or name not in ICON_GLYPHS:
        return None
    key = ("pil", name, px, color)
    if key in _icon_cache:
        return _icon_cache[key]
    scale = 4
    size = px * scale
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    try:
        fnt = ImageFont.truetype(_icon_font_path, int(size * 0.9))
    except OSError:
        return None
    draw = ImageDraw.Draw(img)
    draw.text((size / 2, size / 2), ICON_GLYPHS[name], font=fnt, fill=color, anchor="mm")
    _icon_cache[key] = img
    return img


def icon(name, size=16, color=TEXT):
    """CTkImage for a glyph (DPI-aware), or None if unavailable."""
    key = ("ctk", name, size, color)
    if key in _icon_cache:
        return _icon_cache[key]
    pil = icon_pil(name, size, color)
    if pil is None:
        return None
    img = ctk.CTkImage(light_image=pil, dark_image=pil, size=(size, size))
    _icon_cache[key] = img
    return img


# --- Image helpers -----------------------------------------------------------
def hex_to_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def rgb_to_hex(rgb):
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(c))) for c in rgb)


def accent_from_image(img, fallback=(83, 83, 83)):
    """Pick a vivid but dark-enough color from cover art for the hero gradient."""
    try:
        small = img.convert("RGB").resize((48, 48))
        quant = small.quantize(colors=6, method=Image.Quantize.MEDIANCUT)
        palette = quant.getpalette()
        best, best_score = None, -1
        for count, idx in quant.getcolors():
            r, g, b = palette[idx * 3: idx * 3 + 3]
            h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
            if v < 0.08:
                continue
            score = count * (0.25 + s) * (0.4 + v)
            if score > best_score:
                best, best_score = (h, s, v), score
        if best is None:
            return fallback
        h, s, v = best
        s = min(max(s, 0.28), 0.75) if s > 0.06 else s
        v = 0.50
        r, g, b = colorsys.hsv_to_rgb(h, s, v)
        return int(r * 255), int(g * 255), int(b * 255)
    except Exception:
        return fallback


def rounded(img, radius):
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=radius, fill=255)
    out = img.convert("RGBA")
    out.putalpha(mask)
    return out


def placeholder_cover(px, radius=0, base=(40, 40, 40)):
    """A neutral square with a music note, used when a track has no artwork."""
    img = Image.new("RGB", (px, px), base)
    top = tuple(min(255, c + 22) for c in base)
    grad = Image.linear_gradient("L").resize((px, px))
    img = Image.composite(Image.new("RGB", (px, px), base), Image.new("RGB", (px, px), top), grad)
    glyph = icon_pil("music", max(8, px // 3), "#7c7c7c")
    if glyph is not None:
        g = glyph.resize((px // 3, px // 3), Image.LANCZOS)
        img.paste(g, ((px - g.width) // 2, (px - g.height) // 2), g)
    return rounded(img, radius) if radius else img.convert("RGBA")


def shadow(size, rect, radius, blur, opacity=150):
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).rounded_rectangle(rect, radius=radius, fill=(0, 0, 0, opacity))
    return layer.filter(ImageFilter.GaussianBlur(blur))
