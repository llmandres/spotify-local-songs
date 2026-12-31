import io
import os
import queue
import shutil
import subprocess
import threading
import tkinter as tk
import tkinter.font as tkfont
from collections import deque
from tkinter import filedialog, messagebox

import customtkinter as ctk
from PIL import Image, ImageOps, ImageDraw, ImageTk, ImageEnhance
from mutagen.mp3 import MP3

import theme as T
from audio_manager import (AudioMetadata, get_mp3_files, convert_to_mp3, is_real_mp3,
                           make_writable, safe_filename, AUDIO_EXTENSIONS)
from config_manager import load_config, save_config
from youtube_downloader import download_audio, find_ffmpeg, find_js_runtime, HAS_EJS, CHROMIUM_BROWSERS

SIDEBAR_W = 330
HERO_H = 250
COOKIE_CHOICES = ["No cookies", "Firefox", "Chrome", "Edge", "Brave", "Opera", "Vivaldi", "cookies.txt file…"]


def _fmt_duration(seconds):
    seconds = int(round(seconds or 0))
    return f"{seconds // 60}:{seconds % 60:02d}"


def _fmt_size(n):
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{n / 1024:.0f} KB"


class SpotifyLocalFileManager(ctk.CTk):
    def __init__(self):
        super().__init__(fg_color=T.BG)
        T.load_fonts(self)
        self.scale = ctk.ScalingTracker.get_widget_scaling(self)

        self.title("Spotify Local Song")
        self.geometry("1240x820")
        self.minsize(1020, 700)
        ico = T.resource_path("assets", "icon.ico")
        if os.path.isfile(ico):
            try:
                self.iconbitmap(ico)
            except Exception:
                pass

        self.cfg = load_config()
        self.current_folder = self.cfg.get("last_folder", "")
        if self.current_folder and not os.path.isdir(self.current_folder):
            self.current_folder = ""

        # library state
        self.tracks = []              # list of paths in display order
        self.meta = {}                # path -> {"title", "artist", "thumb", "mtime"}
        self.rows = {}                # path -> row widgets
        self.selected_path = None
        self.scan_generation = 0

        # editor state
        self.current_audio = None
        self.new_image_path = None
        self.cover_pil = None
        self.accent = (83, 83, 83)
        self.track_info = ""
        self._hero_cache_key = None
        self._hero_photo = None
        self._hero_hover_photo = None
        self._cover_rect = None
        self._hero_job = None
        self.busy = False

        # downloads
        self.dl_queue = deque()
        self.dl_active = None

        # worker -> UI thread messages
        self._ui_queue = queue.Queue()

        self._fonts()
        self._build()
        self._bind_shortcuts()
        self.after(60, self._drain_ui_queue)
        threading.Thread(target=self._check_environment, daemon=True).start()

        if self.current_folder:
            self._load_folder(self.current_folder)
        else:
            self._update_empty_state()
            self._schedule_hero()

    # ------------------------------------------------------------------ utils
    def S(self, v):
        return int(round(v * self.scale))

    def _fonts(self):
        px = lambda size, family: tkfont.Font(root=self, family=family, size=-self.S(size))
        self.f_row_title = px(14, T.FONT_MEDIUM)
        self.f_row_sub = px(13, T.FONT_REGULAR)
        self.f_small = px(12, T.FONT_REGULAR)
        self.f_hero_kicker = px(13, T.FONT_SEMIBOLD)
        self.f_hero_meta_bold = px(14, T.FONT_BOLD)
        self.f_hero_meta = px(14, T.FONT_REGULAR)
        self.f_hero_cover = px(14, T.FONT_BOLD)
        self.hero_title_fonts = [tkfont.Font(root=self, family=T.FONT_BLACK, size=-self.S(s), weight="bold"
                                             if T.FONT_BLACK == T.FONT_BOLD else "normal")
                                 for s in (64, 52, 42, 34, 28)]

    def _post(self, fn, *args):
        """Run fn(*args) on the UI thread (safe to call from workers)."""
        self._ui_queue.put((fn, args))

    def _drain_ui_queue(self):
        try:
            while True:
                fn, args = self._ui_queue.get_nowait()
                try:
                    fn(*args)
                except Exception as e:
                    print(f"UI callback error: {e}")
        except queue.Empty:
            pass
        self.after(60, self._drain_ui_queue)

    @staticmethod
    def _elide(text, fnt, max_w):
        if fnt.measure(text) <= max_w:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fnt.measure(text[:mid].rstrip() + "…") <= max_w:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo].rstrip() + "…"

    @staticmethod
    def _elide_left(text, fnt, max_w):
        if fnt.measure(text) <= max_w:
            return text
        i = 0
        while i < len(text) and fnt.measure("…" + text[i:]) > max_w:
            i += 1
        return "…" + text[i:]

    def _ghost_button(self, master, text="", icon=None, command=None, width=0, height=36, **kw):
        return ctk.CTkButton(
            master, text=text, image=T.icon(icon, 16, T.TEXT) if icon else None, compound="left",
            width=width, height=height, corner_radius=height // 2, border_width=1, border_color=T.BORDER,
            fg_color="transparent", hover_color=T.ELEVATED_HOVER, text_color=T.TEXT,
            text_color_disabled=T.MUTED, font=T.font(14, "semibold"), command=command, **kw)

    def _icon_button(self, master, icon, command, size=34, tooltip=None, fg="transparent"):
        img = T.icon(icon, 16, T.SUBTEXT)
        btn = ctk.CTkButton(master, text="" if img else tooltip or "?", image=img, width=size, height=size,
                            corner_radius=size // 2, fg_color=fg, hover_color=T.ELEVATED_HOVER,
                            text_color=T.SUBTEXT, command=command)
        return btn

    def _primary_button(self, master, text, icon=None, command=None, height=44, width=0):
        return ctk.CTkButton(
            master, text=text, image=T.icon(icon, 16, T.ON_GREEN) if icon else None, compound="left",
            height=height, width=width, corner_radius=height // 2, fg_color=T.GREEN, hover_color=T.GREEN_HOVER,
            text_color=T.ON_GREEN, text_color_disabled=T.MUTED, font=T.font(15, "bold"), command=command)

    def _focus_ring(self, entry, frame=None):
        target = frame or entry
        entry.bind("<FocusIn>", lambda e: target.configure(border_color=T.BORDER_FOCUS), add="+")
        entry.bind("<FocusOut>", lambda e: target.configure(border_color=T.BORDER), add="+")

    # ------------------------------------------------------------------ layout
    def _build(self):
        self.grid_columnconfigure(0, weight=0, minsize=SIDEBAR_W)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_topbar()
        self._build_sidebar()
        self._build_main()
        self._build_bottombar()
        self._build_toast()

    def _build_topbar(self):
        bar = ctk.CTkFrame(self, fg_color=T.BG, height=72, corner_radius=0)
        bar.grid(row=0, column=0, columnspan=2, sticky="ew")
        bar.grid_columnconfigure(1, weight=1)
        bar.grid_columnconfigure(0, minsize=self.S(SIDEBAR_W + 8))

        # brand
        brand = ctk.CTkFrame(bar, fg_color="transparent", width=SIDEBAR_W)
        brand.grid(row=0, column=0, sticky="w", padx=(20, 0), pady=12)
        logo = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
        ImageDraw.Draw(logo).ellipse((0, 0, 127, 127), fill=T.GREEN)
        glyph = T.icon_pil("music", 64, T.ON_GREEN)
        if glyph is not None:
            g = glyph.resize((64, 64), Image.LANCZOS)
            logo.paste(g, (32, 34), g)
        ctk.CTkLabel(brand, text="", image=ctk.CTkImage(logo, logo, size=(34, 34))).pack(side="left")
        txt = ctk.CTkFrame(brand, fg_color="transparent")
        txt.pack(side="left", padx=(12, 0))
        ctk.CTkLabel(txt, text="Local Songs", font=T.font(18, "black"), text_color=T.TEXT,
                     height=20, anchor="w").pack(anchor="w")
        ctk.CTkLabel(txt, text="for Spotify Local Files", font=T.font(12), text_color=T.MUTED,
                     height=16, anchor="w").pack(anchor="w")

        # link input
        center = ctk.CTkFrame(bar, fg_color="transparent")
        center.grid(row=0, column=1, sticky="ew", padx=(4, 16))
        center.grid_columnconfigure(0, weight=1)

        self.url_box = ctk.CTkFrame(center, fg_color=T.ELEVATED, corner_radius=24, height=48,
                                    border_width=1, border_color=T.BORDER)
        self.url_box.grid(row=0, column=0, sticky="ew")
        self.url_box.grid_columnconfigure(1, weight=1)
        link_img = T.icon("link", 18, T.SUBTEXT)
        ctk.CTkLabel(self.url_box, text="" if link_img else "▶", image=link_img, width=24,
                     text_color=T.SUBTEXT).grid(row=0, column=0, padx=(18, 4))
        self.entry_url = ctk.CTkEntry(
            self.url_box, fg_color=T.ELEVATED, border_width=0, height=44, text_color=T.TEXT,
            placeholder_text="Paste a YouTube or YouTube Music link and press Enter",
            placeholder_text_color=T.MUTED, font=T.font(15))
        self.entry_url.grid(row=0, column=1, sticky="ew", padx=(4, 4), pady=2)
        self._focus_ring(self.entry_url, self.url_box)
        self.entry_url.bind("<Return>", lambda e: self._queue_download(), add="+")
        self.btn_paste = ctk.CTkButton(
            self.url_box, text="Paste", width=64, height=32, corner_radius=16, fg_color="transparent",
            hover_color=T.ELEVATED_HOVER, text_color=T.SUBTEXT, font=T.font(13, "semibold"),
            command=self._paste_url)
        self.btn_paste.grid(row=0, column=2, padx=(0, 8))

        self.btn_download = self._primary_button(center, "Download", "download", self._queue_download, height=48)
        self.btn_download.grid(row=0, column=1, padx=(10, 0))

        # cookies
        right = ctk.CTkFrame(bar, fg_color="transparent")
        right.grid(row=0, column=2, sticky="e", padx=(0, 20))
        lock = T.icon("lock", 14, T.MUTED)
        ctk.CTkLabel(right, text="" if lock else "", image=lock, width=16).grid(row=0, column=0, rowspan=2, padx=(0, 8))
        ctk.CTkLabel(right, text="SIGN-IN COOKIES", font=T.font(10, "bold"), text_color=T.MUTED,
                     height=14, anchor="w").grid(row=0, column=1, sticky="w", padx=(10, 0))
        self.cookie_menu = ctk.CTkOptionMenu(
            right, values=COOKIE_CHOICES, width=168, height=30, corner_radius=8,
            fg_color=T.ELEVATED, button_color=T.ELEVATED, button_hover_color=T.ELEVATED_HOVER,
            text_color=T.TEXT, font=T.font(13, "semibold"), dropdown_font=T.font(13),
            dropdown_fg_color=T.CARD, dropdown_hover_color=T.ELEVATED_HOVER, dropdown_text_color=T.TEXT,
            command=self._on_cookie_choice, dynamic_resizing=False)
        self.cookie_menu.grid(row=1, column=1, sticky="w")
        self._sync_cookie_menu()

    def _build_sidebar(self):
        side = ctk.CTkFrame(self, fg_color=T.PANEL, corner_radius=10, width=SIDEBAR_W)
        side.grid(row=1, column=0, sticky="nsew", padx=(8, 4))
        side.grid_propagate(False)
        side.grid_columnconfigure(0, weight=1)
        side.grid_rowconfigure(4, weight=1)
        self.sidebar = side

        head = ctk.CTkFrame(side, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=(20, 12), pady=(16, 6))
        head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(head, text="Your Library", font=T.font(17, "bold"), text_color=T.TEXT,
                     anchor="w").grid(row=0, column=0, sticky="w")
        self.btn_refresh = self._icon_button(head, "refresh", self._refresh_library, tooltip="⟳")
        self.btn_refresh.grid(row=0, column=1, padx=2)
        self.btn_import = self._icon_button(head, "add", self._import_files, tooltip="+", fg=T.ELEVATED)
        self.btn_import.grid(row=0, column=2, padx=(2, 0))

        # folder card
        card = ctk.CTkFrame(side, fg_color=T.ELEVATED, corner_radius=10)
        card.grid(row=1, column=0, sticky="ew", padx=12, pady=(6, 10))
        card.grid_columnconfigure(1, weight=1)
        folder_img = T.icon("folder", 20, T.GREEN)
        ctk.CTkLabel(card, text="" if folder_img else "▣", image=folder_img, width=28,
                     text_color=T.GREEN).grid(row=0, column=0, rowspan=2, padx=(14, 6), pady=10)
        self.lbl_folder_name = ctk.CTkLabel(card, text="No folder", font=T.font(14, "bold"),
                                            text_color=T.TEXT, anchor="w", height=18)
        self.lbl_folder_name.grid(row=0, column=1, sticky="sw", pady=(10, 0))
        self.lbl_folder_path = ctk.CTkLabel(card, text="Choose where your MP3s live", font=T.font(12),
                                            text_color=T.MUTED, anchor="w", height=16)
        self.lbl_folder_path.grid(row=1, column=1, sticky="nw", pady=(0, 10))
        self.btn_open_folder = self._icon_button(card, "open_external", self._open_folder, size=30, tooltip="↗")
        self.btn_open_folder.grid(row=0, column=2, rowspan=2, padx=(0, 2))
        self.btn_change_folder = ctk.CTkButton(
            card, text="Change", width=64, height=28, corner_radius=14, fg_color="transparent",
            border_width=1, border_color="#3e3e3e", hover_color=T.ELEVATED_HOVER, text_color=T.TEXT,
            font=T.font(12, "semibold"), command=self._select_folder)
        self.btn_change_folder.grid(row=0, column=3, rowspan=2, padx=(0, 12))

        # search
        sbox = ctk.CTkFrame(side, fg_color=T.ELEVATED, corner_radius=8, height=38,
                            border_width=1, border_color=T.BORDER)
        sbox.grid(row=2, column=0, sticky="ew", padx=12, pady=(0, 6))
        sbox.grid_columnconfigure(1, weight=1)
        s_img = T.icon("search", 14, T.MUTED)
        ctk.CTkLabel(sbox, text="" if s_img else "⌕", image=s_img, width=18,
                     text_color=T.MUTED).grid(row=0, column=0, padx=(12, 2))
        self.entry_search = ctk.CTkEntry(sbox, fg_color=T.ELEVATED, border_width=0,
                                         height=34, placeholder_text="Search in library",
                                         placeholder_text_color=T.MUTED, text_color=T.TEXT, font=T.font(13))
        self.entry_search.grid(row=0, column=1, sticky="ew", padx=(2, 8), pady=1)
        self._focus_ring(self.entry_search, sbox)
        self.entry_search.bind("<KeyRelease>", lambda e: self._apply_filter(), add="+")

        lh = ctk.CTkFrame(side, fg_color="transparent")
        lh.grid(row=3, column=0, sticky="ew", padx=(20, 20), pady=(6, 2))
        lh.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(lh, text="SONGS", font=T.font(11, "bold"), text_color=T.MUTED, height=16,
                     anchor="w").grid(row=0, column=0, sticky="w")
        self.lbl_count = ctk.CTkLabel(lh, text="", font=T.font(12), text_color=T.MUTED, height=16)
        self.lbl_count.grid(row=0, column=1, sticky="e")

        self.song_list = ctk.CTkScrollableFrame(
            side, fg_color=T.PANEL, corner_radius=0, scrollbar_button_color="#3a3a3a",
            scrollbar_button_hover_color="#5a5a5a")
        self.song_list.grid(row=4, column=0, sticky="nsew", padx=(6, 4), pady=(0, 10))
        self.list_empty = ctk.CTkLabel(self.song_list, text="", font=T.font(13), text_color=T.MUTED,
                                       justify="center", wraplength=240)

        self.thumb_size = self.S(44)
        self._placeholder_thumb = ImageTk.PhotoImage(T.placeholder_cover(self.thumb_size, self.S(4)), master=self)

    def _build_main(self):
        main = ctk.CTkFrame(self, fg_color=T.PANEL, corner_radius=10)
        main.grid(row=1, column=1, sticky="nsew", padx=(4, 8))
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(1, weight=1)
        self.main = main

        self.hero = tk.Canvas(main, height=self.S(HERO_H), bg=T.PANEL, highlightthickness=0, bd=0)
        self.hero.grid(row=0, column=0, sticky="new")
        self.hero.bind("<Configure>", lambda e: self._schedule_hero())
        self.hero.bind("<Motion>", self._hero_motion)
        self.hero.bind("<Leave>", lambda e: self._hero_hover(False))
        self.hero.bind("<Button-1>", self._hero_click)

        # editor form
        form = ctk.CTkFrame(main, fg_color="transparent")
        form.grid(row=1, column=0, sticky="nsew", padx=32, pady=(18, 24))
        form.grid_columnconfigure((0, 1), weight=1, uniform="cols")
        self.form = form

        def field(row, col, label, colspan=1, big=False):
            ctk.CTkLabel(form, text=label, font=T.font(12, "bold"), text_color=T.SUBTEXT, height=18,
                         anchor="w").grid(row=row, column=col, columnspan=colspan, sticky="w",
                                          padx=(0 if col == 0 else 8, 0 if col + colspan == 2 else 8),
                                          pady=(0, 6))
            e = ctk.CTkEntry(form, height=48 if big else 42, corner_radius=8, fg_color=T.ELEVATED,
                             border_width=1, border_color=T.BORDER, text_color=T.TEXT,
                             font=T.font(18 if big else 15, "semibold" if big else "regular"))
            e.grid(row=row + 1, column=col, columnspan=colspan, sticky="ew",
                   padx=(0 if col == 0 else 8, 0 if col + colspan == 2 else 8), pady=(0, 16))
            self._focus_ring(e)
            e.bind("<KeyRelease>", lambda ev: self._on_form_edit(), add="+")
            return e

        self.entry_title = field(0, 0, "Title", colspan=2, big=True)
        self.entry_artist = field(2, 0, "Artist")
        self.entry_album = field(2, 1, "Album")

        file_row = ctk.CTkFrame(form, fg_color="transparent")
        file_row.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 18))
        f_img = T.icon("music", 13, T.MUTED)
        if f_img:
            ctk.CTkLabel(file_row, text="", image=f_img, width=16).pack(side="left")
        self.lbl_filename = ctk.CTkLabel(file_row, text="", font=T.font(12), text_color=T.MUTED, anchor="w")
        self.lbl_filename.pack(side="left", padx=(6, 0))
        self.lbl_dirty = ctk.CTkLabel(file_row, text="", font=T.font(12, "semibold"), text_color=T.AMBER)
        self.lbl_dirty.pack(side="right")

        actions = ctk.CTkFrame(form, fg_color="transparent")
        actions.grid(row=5, column=0, columnspan=2, sticky="ew")
        self.btn_save = self._primary_button(actions, "Save changes", "save", self._save_changes, width=156)
        self.btn_save.pack(side="left")
        self.btn_revert = self._ghost_button(actions, "Revert", "undo", self._revert, height=44)
        self.btn_revert.pack(side="left", padx=(10, 0))
        self.btn_cover = self._ghost_button(actions, "Change cover", "photo", self._change_cover, height=44)
        self.btn_cover.pack(side="left", padx=(10, 0))
        self.btn_reveal = self._ghost_button(actions, "Show file", "folder_open", self._reveal_file, height=44)
        self.btn_reveal.pack(side="right")

        # empty state (shown instead of the form)
        empty = ctk.CTkFrame(main, fg_color="transparent")
        empty.grid(row=1, column=0, sticky="nsew", padx=32, pady=(18, 24))
        self.empty = empty
        self.empty_title = ctk.CTkLabel(empty, text="", font=T.font(22, "bold"), text_color=T.TEXT, anchor="w")
        self.empty_title.pack(anchor="w")
        self.empty_body = ctk.CTkLabel(empty, text="", font=T.font(14), text_color=T.SUBTEXT, anchor="w",
                                       justify="left", wraplength=620)
        self.empty_body.pack(anchor="w", pady=(6, 18))
        eb = ctk.CTkFrame(empty, fg_color="transparent")
        eb.pack(anchor="w")
        self.empty_primary = self._primary_button(eb, "Choose folder", "folder", self._select_folder)
        self.empty_primary.pack(side="left")
        self.empty_secondary = self._ghost_button(eb, "Import audio files", "add", self._import_files, height=44)
        self.empty_secondary.pack(side="left", padx=(10, 0))

        tips = ctk.CTkFrame(empty, fg_color=T.CARD, corner_radius=10)
        tips.pack(anchor="w", fill="x", pady=(28, 0))
        ctk.CTkLabel(tips, text="Shortcuts", font=T.font(13, "bold"), text_color=T.TEXT,
                     anchor="w").pack(anchor="w", padx=18, pady=(14, 4))
        for keys, desc in (("Ctrl + L", "Paste a link"), ("Ctrl + F", "Search library"),
                           ("Ctrl + S", "Save changes"), ("↑ / ↓", "Move between songs")):
            r = ctk.CTkFrame(tips, fg_color="transparent")
            r.pack(anchor="w", fill="x", padx=18, pady=2)
            ctk.CTkLabel(r, text=keys, font=T.font(12, "semibold"), text_color=T.TEXT, fg_color=T.ELEVATED,
                         corner_radius=6, width=80, height=24).pack(side="left")
            ctk.CTkLabel(r, text=desc, font=T.font(13), text_color=T.SUBTEXT).pack(side="left", padx=12)
        ctk.CTkFrame(tips, fg_color="transparent", height=10).pack()

    def _build_bottombar(self):
        bar = ctk.CTkFrame(self, fg_color=T.BG, height=72, corner_radius=0)
        bar.grid(row=2, column=0, columnspan=2, sticky="ew")
        bar.grid_columnconfigure(1, weight=1)
        bar.grid_propagate(False)
        bar.grid_rowconfigure(0, weight=1)

        left = ctk.CTkFrame(bar, fg_color="transparent", width=SIDEBAR_W - 20)
        left.grid(row=0, column=0, sticky="w", padx=(20, 0))
        self.status_icon = ctk.CTkLabel(left, text="", width=40, height=40, corner_radius=6, fg_color=T.ELEVATED)
        self.status_icon.grid(row=0, column=0, rowspan=2, padx=(0, 12))
        self.status_title = ctk.CTkLabel(left, text="Ready", font=T.font(14, "semibold"), text_color=T.TEXT,
                                         anchor="w", height=18)
        self.status_title.grid(row=0, column=1, sticky="sw")
        self.status_sub = ctk.CTkLabel(left, text="", font=T.font(12), text_color=T.SUBTEXT, anchor="w", height=16)
        self.status_sub.grid(row=1, column=1, sticky="nw")
        self._set_status_icon("music")

        center = ctk.CTkFrame(bar, fg_color="transparent")
        center.grid(row=0, column=1, sticky="ew", padx=30)
        center.grid_columnconfigure(1, weight=1)
        self.progress_frame = center
        self.lbl_progress_l = ctk.CTkLabel(center, text="", font=T.font(11), text_color=T.SUBTEXT, width=40)
        self.lbl_progress_l.grid(row=0, column=0)
        self.progress = ctk.CTkProgressBar(center, height=4, corner_radius=2, fg_color="#4d4d4d",
                                           progress_color=T.GREEN, mode="determinate")
        self.progress.grid(row=0, column=1, sticky="ew", padx=8)
        self.lbl_progress_r = ctk.CTkLabel(center, text="", font=T.font(11), text_color=T.SUBTEXT, width=60)
        self.lbl_progress_r.grid(row=0, column=2)
        self.btn_cancel = ctk.CTkButton(
            center, text="Cancel", width=70, height=28, corner_radius=14, fg_color="transparent",
            border_width=1, border_color="#4d4d4d", hover_color=T.ELEVATED_HOVER, text_color=T.TEXT,
            font=T.font(12, "semibold"), command=self._cancel_download)
        self.btn_cancel.grid(row=0, column=3, padx=(8, 0))
        center.grid_remove()

        right = ctk.CTkFrame(bar, fg_color="transparent")
        right.grid(row=0, column=2, sticky="e", padx=(0, 20))
        self.chip_ffmpeg = self._chip(right, "FFmpeg")
        self.chip_ffmpeg.pack(side="left", padx=4)
        self.chip_js = self._chip(right, "JS runtime")
        self.chip_js.pack(side="left", padx=4)

    def _chip(self, master, text):
        chip = ctk.CTkButton(master, text=f"●  {text}", width=0, height=26, corner_radius=13,
                             fg_color=T.ELEVATED, hover_color=T.ELEVATED_HOVER, text_color=T.MUTED,
                             font=T.font(12, "semibold"), command=self._show_env_help)
        return chip

    def _build_toast(self):
        self.toast = ctk.CTkFrame(self, fg_color="#f2f2f2", corner_radius=8)
        self.toast_lbl = ctk.CTkLabel(self.toast, text="", font=T.font(14, "semibold"), text_color="#000000",
                                      compound="left", padx=6)
        self.toast_lbl.pack(padx=14, pady=8)
        self._toast_job = None

    def _toast(self, text, kind="ok"):
        color = {"ok": "#f2f2f2", "warn": "#ffd28a", "error": "#ffb3ba"}[kind]
        glyph = {"ok": "check", "warn": "info", "error": "error"}[kind]
        self.toast.configure(fg_color=color)
        self.toast_lbl.configure(text=f"  {text}", image=T.icon(glyph, 16, "#000000"), fg_color=color)
        self.toast.place(relx=0.5, rely=1.0, y=-86, anchor="s")
        self.toast.lift()
        if self._toast_job:
            self.after_cancel(self._toast_job)
        self._toast_job = self.after(3600, self.toast.place_forget)

    def _set_status_icon(self, name, color=T.SUBTEXT):
        img = T.icon(name, 20, color)
        self.status_icon.configure(image=img, text="" if img else "♪")

    def _set_status(self, title, sub="", icon="music", color=T.SUBTEXT):
        self.status_title.configure(text=title)
        self.status_sub.configure(text=self._elide(sub, self.f_row_sub, self.S(SIDEBAR_W - 90)))
        self._set_status_icon(icon, color)

    def _idle_status(self):
        if self.dl_active:
            return
        if not self.current_folder:
            self._set_status("Ready", "Choose a folder to get started")
        else:
            n = len(self.tracks)
            self._set_status("Ready", f"{n} song{'s' if n != 1 else ''} in {os.path.basename(self.current_folder)}")

    # ------------------------------------------------------------------ shortcuts
    def _bind_shortcuts(self):
        self.bind_all("<Control-s>", lambda e: (self._save_changes(), "break")[1])
        self.bind_all("<Control-f>", lambda e: self.entry_search.focus_set())
        self.bind_all("<Control-l>", lambda e: (self.entry_url.focus_set(), self._paste_url(only_if_empty=True)))
        self.bind_all("<Control-o>", lambda e: self._select_folder())
        self.bind_all("<Control-i>", lambda e: self._import_files())
        self.bind_all("<F5>", lambda e: self._refresh_library())
        self.bind_all("<Up>", lambda e: self._move_selection(-1))
        self.bind_all("<Down>", lambda e: self._move_selection(1))
        self.entry_search.bind("<Escape>", lambda e: (self.entry_search.delete(0, "end"), self._apply_filter()),
                               add="+")
        self.entry_search.bind("<Return>", lambda e: self._move_selection(1, from_search=True), add="+")

    def _move_selection(self, step, from_search=False):
        if isinstance(self.focus_get(), tk.Entry) and not from_search:
            return
        visible = [p for p in self.tracks if self.rows.get(p) and self.rows[p]["visible"]]
        if not visible:
            return
        if self.selected_path in visible and not from_search:
            i = max(0, min(len(visible) - 1, visible.index(self.selected_path) + step))
        else:
            i = 0
        self._select(visible[i])
        self.focus_set()

    # ------------------------------------------------------------------ environment
    def _check_environment(self):
        ffmpeg = find_ffmpeg()
        js_name, _ = find_js_runtime()
        self._post(self._show_environment, ffmpeg, js_name)

    def _show_environment(self, ffmpeg, js_name):
        self.env = (ffmpeg, js_name)
        self.chip_ffmpeg.configure(text="●  FFmpeg", text_color=T.GREEN if ffmpeg else T.RED)
        if js_name and HAS_EJS:
            self.chip_js.configure(text=f"●  {js_name.capitalize()}", text_color=T.GREEN)
        else:
            self.chip_js.configure(text="●  JS runtime" if not js_name else f"●  {js_name.capitalize()}",
                                   text_color=T.RED if not js_name else T.AMBER)
        if not ffmpeg or not js_name:
            self._toast("YouTube downloads need some setup – click the red badge below", "warn")

    def _show_env_help(self):
        ffmpeg, js_name = getattr(self, "env", (None, None))
        lines = [
            f"FFmpeg: {'found' if ffmpeg else 'MISSING'}",
            f"JavaScript runtime: {js_name or 'MISSING'}",
            f"yt-dlp challenge solver (yt-dlp-ejs): {'installed' if HAS_EJS else 'not bundled, will fetch from GitHub'}",
            "",
            "YouTube requires yt-dlp to solve a JavaScript challenge before it allows downloads. "
            "That needs a JavaScript runtime (Deno is recommended).",
            "",
            "Install from a terminal, then restart this app:",
            "    winget install Gyan.FFmpeg",
            "    winget install DenoLand.Deno",
            "",
            "Node.js 22 or newer also works instead of Deno.",
        ]
        messagebox.showinfo("Download requirements", "\n".join(lines))

    # ------------------------------------------------------------------ cookies
    def _sync_cookie_menu(self):
        cfile = (self.cfg.get("yt_cookie_file") or "").strip()
        browser = (self.cfg.get("yt_cookie_browser") or "").strip().lower()
        if cfile and os.path.isfile(cfile):
            self.cookie_menu.set("cookies.txt: " + self._elide(os.path.basename(cfile), self.f_row_sub, self.S(70)))
        elif browser and browser.capitalize() in COOKIE_CHOICES:
            self.cookie_menu.set(browser.capitalize())
        else:
            self.cookie_menu.set("No cookies")

    def _on_cookie_choice(self, choice):
        if choice == "cookies.txt file…":
            path = filedialog.askopenfilename(title="Choose a Netscape-format cookies.txt",
                                              filetypes=[("cookies.txt", "*.txt"), ("All files", "*.*")])
            if path:
                self.cfg["yt_cookie_file"] = path
                self._toast("Using cookies from " + os.path.basename(path))
        else:
            self.cfg["yt_cookie_file"] = ""
            self.cfg["yt_cookie_browser"] = "" if choice == "No cookies" else choice.lower()
            if choice.lower() in CHROMIUM_BROWSERS:
                self._toast(f"{choice} usually locks its cookies on Windows. Firefox works best.", "warn")
        save_config(self.cfg)
        self._sync_cookie_menu()

    def _cookie_settings(self):
        cfile = (self.cfg.get("yt_cookie_file") or "").strip()
        if cfile and os.path.isfile(cfile):
            return cfile, None
        browser = (self.cfg.get("yt_cookie_browser") or "").strip().lower()
        return None, browser or None

    # ------------------------------------------------------------------ folder & library
    def _select_folder(self):
        folder = filedialog.askdirectory(title="Choose your Spotify local files folder",
                                         initialdir=self.current_folder or None)
        if folder:
            self._load_folder(folder)

    def _open_folder(self):
        if self.current_folder and os.path.isdir(self.current_folder):
            os.startfile(self.current_folder)

    def _load_folder(self, folder, keep_selection=None):
        self.current_folder = folder
        self.cfg["last_folder"] = folder
        save_config(self.cfg)
        self.lbl_folder_name.configure(text=self._elide(os.path.basename(folder) or folder,
                                                        self.f_row_title, self.S(118)))
        self.lbl_folder_path.configure(text=self._elide_left(os.path.normpath(folder), self.f_small, self.S(118)))

        self.tracks = get_mp3_files(folder)
        self._rebuild_list()
        if keep_selection and keep_selection in self.tracks:
            self._select(keep_selection)
        else:
            self._clear_editor()
        self._start_scan()
        self._idle_status()

    def _refresh_library(self):
        if self.current_folder and os.path.isdir(self.current_folder):
            self._load_folder(self.current_folder, keep_selection=self.selected_path)
            self._toast("Library refreshed")

    def _start_scan(self):
        self.scan_generation += 1
        gen = self.scan_generation
        paths = list(self.tracks)
        size = self.thumb_size
        radius = self.S(4)

        def work():
            batch = []
            for p in paths:
                if gen != self.scan_generation:
                    return
                try:
                    mtime = os.path.getmtime(p)
                except OSError:
                    continue
                cached = self.meta.get(p)
                if cached and cached["mtime"] == mtime:
                    continue
                m = AudioMetadata(p)
                thumb = big = None
                if m.image_data:
                    try:
                        with Image.open(io.BytesIO(m.image_data)) as im:
                            rgb = im.convert("RGB")
                            thumb = T.rounded(ImageOps.fit(rgb, (size, size), Image.LANCZOS), radius)
                            big = ImageOps.fit(rgb, (160, 160), Image.LANCZOS)
                    except Exception:
                        thumb = big = None
                batch.append((p, {"title": m.title, "artist": m.artist, "thumb": thumb, "big": big,
                                  "mtime": mtime}))
                if len(batch) >= 20:
                    self._post(self._apply_scan, gen, batch)
                    batch = []
            if batch:
                self._post(self._apply_scan, gen, batch)

        threading.Thread(target=work, daemon=True).start()

    def _apply_scan(self, gen, batch):
        if gen != self.scan_generation:
            return
        for path, info in batch:
            self.meta[path] = info
            self._update_row(path)
        self._apply_filter()
        if not self.current_audio:
            self._schedule_hero(force=True)

    def _folder_mosaic(self):
        """2x2 grid of library covers, like a Spotify playlist image."""
        covers = [self.meta[p]["big"] for p in self.tracks if self.meta.get(p, {}).get("big") is not None][:4]
        if not covers:
            return None
        if len(covers) < 4:
            return covers[0]
        img = Image.new("RGB", (320, 320))
        for i, c in enumerate(covers):
            img.paste(c, ((i % 2) * 160, (i // 2) * 160))
        return img

    def _rebuild_list(self):
        for row in self.rows.values():
            row["frame"].destroy()
        self.rows.clear()
        self.list_empty.pack_forget()

        if not self.current_folder:
            self.list_empty.configure(text="No folder selected yet.")
            self.list_empty.pack(pady=40)
        elif not self.tracks:
            self.list_empty.configure(text="This folder has no MP3s yet.\nPaste a link above or import files.")
            self.list_empty.pack(pady=40)

        for path in self.tracks:
            self._create_row(path)
        self.lbl_count.configure(text=str(len(self.tracks)) if self.tracks else "")
        self._apply_filter()

    def _create_row(self, path):
        parent = self.song_list
        frame = tk.Frame(parent, bg=T.PANEL, height=self.S(58), cursor="hand2")
        frame.pack_propagate(False)
        frame.grid_propagate(False)
        thumb = tk.Label(frame, image=self._placeholder_thumb, bg=T.PANEL, bd=0)
        thumb.place(x=self.S(8), rely=0.5, anchor="w")
        title = tk.Label(frame, text="", font=self.f_row_title, fg=T.TEXT, bg=T.PANEL, anchor="w", bd=0)
        title.place(x=self.S(8) + self.thumb_size + self.S(12), rely=0.5, y=-self.S(1), anchor="sw")
        sub = tk.Label(frame, text="", font=self.f_row_sub, fg=T.SUBTEXT, bg=T.PANEL, anchor="w", bd=0)
        sub.place(x=self.S(8) + self.thumb_size + self.S(12), rely=0.5, y=self.S(2), anchor="nw")
        row = {"frame": frame, "thumb": thumb, "title": title, "sub": sub, "photo": None,
               "visible": False, "search": ""}
        self.rows[path] = row
        for w in (frame, thumb, title, sub):
            w.bind("<Enter>", lambda e, p=path: self._row_hover(p, True))
            w.bind("<Leave>", lambda e, p=path: self._row_hover(p, False))
            w.bind("<Button-1>", lambda e, p=path: self._select(p))
        self._update_row(path)

    def _update_row(self, path):
        row = self.rows.get(path)
        if not row:
            return
        info = self.meta.get(path)
        title = info["title"] if info else os.path.splitext(os.path.basename(path))[0]
        artist = (info["artist"] if info else "") or "Unknown artist"
        max_w = self.S(SIDEBAR_W - 120)
        row["title"].configure(text=self._elide(title, self.f_row_title, max_w))
        row["sub"].configure(text=self._elide(artist, self.f_row_sub, max_w))
        row["search"] = f"{title} {artist} {os.path.basename(path)}".lower()
        if info and info.get("thumb") is not None:
            row["photo"] = ImageTk.PhotoImage(info["thumb"], master=self)
            row["thumb"].configure(image=row["photo"])
        else:
            row["photo"] = None
            row["thumb"].configure(image=self._placeholder_thumb)
        self._paint_row(path)

    def _paint_row(self, path, hover=False):
        row = self.rows.get(path)
        if not row:
            return
        active = path == self.selected_path
        bg = T.ROW_ACTIVE if active else (T.ROW_HOVER if hover else T.PANEL)
        for w in (row["frame"], row["thumb"], row["title"], row["sub"]):
            w.configure(bg=bg)
        row["title"].configure(fg=T.GREEN if active else T.TEXT)

    def _row_hover(self, path, on):
        self._paint_row(path, on)

    def _apply_filter(self):
        raw = self.entry_search.get().strip()
        q = raw.lower()
        shown = 0
        for path in self.tracks:
            row = self.rows.get(path)
            if not row:
                continue
            match = not q or all(part in row["search"] for part in q.split())
            row["frame"].pack_forget()
            row["visible"] = match
            if match:
                shown += 1
        for path in self.tracks:
            row = self.rows[path]
            if row["visible"]:
                row["frame"].pack(fill="x", padx=(0, 4), pady=0)
        if q and self.tracks:
            self.lbl_count.configure(text=f"{shown} of {len(self.tracks)}")
            if not shown:
                self.list_empty.configure(text=f"No songs match “{raw}”")
                self.list_empty.pack(pady=40)
            else:
                self.list_empty.pack_forget()
        elif self.tracks:
            self.lbl_count.configure(text=str(len(self.tracks)))
            self.list_empty.pack_forget()

    def _scroll_into_view(self, path):
        row = self.rows.get(path)
        if not row or not row["visible"]:
            return
        try:
            canvas = self.song_list._parent_canvas
            self.update_idletasks()
            total = self.song_list.winfo_height()
            if total <= 0:
                return
            y = row["frame"].winfo_y()
            h = row["frame"].winfo_height()
            top, bottom = canvas.yview()
            view_top, view_bottom = top * total, bottom * total
            if y < view_top:
                canvas.yview_moveto(y / total)
            elif y + h > view_bottom:
                canvas.yview_moveto((y + h - (view_bottom - view_top)) / total)
        except Exception:
            pass

    # ------------------------------------------------------------------ editor
    def _select(self, path):
        if self.busy:
            return
        if not os.path.isfile(path):
            self._toast("That file no longer exists", "error")
            self._refresh_library()
            return
        if path == self.selected_path and self._is_dirty():
            self._paint_row(path)  # keep unsaved edits when the list is rebuilt
            return
        if self._is_dirty():
            if not messagebox.askyesno("Unsaved changes", "Discard your unsaved changes to this song?"):
                return
        previous = self.selected_path
        self.selected_path = path
        if previous:
            self._paint_row(previous)
        self._paint_row(path)
        self._scroll_into_view(path)

        self.current_audio = AudioMetadata(path)
        self.new_image_path = None
        self.cover_pil = None
        if self.current_audio.image_data:
            try:
                with Image.open(io.BytesIO(self.current_audio.image_data)) as im:
                    self.cover_pil = im.convert("RGB")
            except Exception:
                self.cover_pil = None
        self.accent = T.accent_from_image(self.cover_pil) if self.cover_pil else (83, 83, 83)

        parts = []
        try:
            parts.append(_fmt_duration(MP3(path).info.length))
        except Exception:
            pass
        try:
            parts.append(_fmt_size(os.path.getsize(path)))
        except OSError:
            pass
        self.track_info = " • ".join(parts)

        for e, v in ((self.entry_title, self.current_audio.title), (self.entry_artist, self.current_audio.artist),
                     (self.entry_album, self.current_audio.album)):
            e.delete(0, "end")
            e.insert(0, v)
        self._update_empty_state()
        self._on_form_edit()
        self._schedule_hero(force=True)

    def _clear_editor(self):
        if self.selected_path:
            old = self.selected_path
            self.selected_path = None
            self._paint_row(old)
        self.current_audio = None
        self.new_image_path = None
        self.cover_pil = None
        self.accent = (83, 83, 83)
        for e in (self.entry_title, self.entry_artist, self.entry_album):
            e.delete(0, "end")
        self._update_empty_state()
        self._schedule_hero(force=True)

    def _update_empty_state(self):
        if self.current_audio:
            self.empty.grid_remove()
            self.form.grid()
            return
        self.form.grid_remove()
        self.empty.grid()
        if not self.current_folder:
            self.empty_title.configure(text="Start by choosing your music folder")
            self.empty_body.configure(text="Pick the folder Spotify reads your local files from. Every song you "
                                           "edit, import or download will be saved there as a properly tagged MP3.")
            self.empty_primary.configure(text="Choose folder", image=T.icon("folder", 16, T.ON_GREEN),
                                         command=self._select_folder)
            self.empty_secondary.pack_forget()
        else:
            self.empty_title.configure(text="Select a song to edit it")
            self.empty_body.configure(text="Change the title, artist, album or cover art of any track – or paste a "
                                           "YouTube link above to add a new one.")
            self.empty_primary.configure(text="Paste a link", image=T.icon("link", 16, T.ON_GREEN),
                                         command=lambda: (self.entry_url.focus_set(),
                                                          self._paste_url(only_if_empty=True)))
            self.empty_secondary.pack(side="left", padx=(10, 0))

    def _form_values(self):
        return self.entry_title.get().strip(), self.entry_artist.get().strip(), self.entry_album.get().strip()

    def _is_dirty(self):
        if not self.current_audio:
            return False
        a = self.current_audio
        return self._form_values() != (a.title.strip(), a.artist.strip(), a.album.strip()) \
            or bool(self.new_image_path)

    def _on_form_edit(self):
        if not self.current_audio:
            return
        title = self.entry_title.get().strip()
        name = safe_filename(title)
        current = os.path.basename(self.current_audio.filepath)
        target = f"{name}.mp3" if name else current
        if target.lower() == current.lower():
            self.lbl_filename.configure(text=f"Saved as  {current}")
        else:
            self.lbl_filename.configure(text=f"Will be renamed  {current}  →  {target}")
        dirty = self._is_dirty()
        self.lbl_dirty.configure(text="● Unsaved changes" if dirty else "")
        can_save = dirty and not self.busy
        self.btn_save.configure(state="normal" if can_save else "disabled",
                                fg_color=T.GREEN if can_save else T.ELEVATED,
                                image=T.icon("save", 16, T.ON_GREEN if can_save else T.MUTED))
        self.btn_revert.configure(state="normal" if dirty and not self.busy else "disabled")
        self._schedule_hero()

    def _revert(self):
        if self.current_audio:
            self.new_image_path = None
            path = self.current_audio.filepath
            self.current_audio = None  # skip the unsaved-changes prompt
            self.selected_path = None
            self._select(path)

    def _change_cover(self):
        if not self.current_audio or self.busy:
            return
        path = filedialog.askopenfilename(
            title="Choose cover art",
            filetypes=[("Images", "*.jpg *.jpeg *.png *.webp *.bmp *.gif"), ("All files", "*.*")])
        if not path:
            return
        try:
            with Image.open(path) as im:
                im = ImageOps.exif_transpose(im)
                self.cover_pil = ImageOps.fit(im.convert("RGB"), (600, 600), Image.LANCZOS)
        except Exception as e:
            messagebox.showerror("Couldn't open image", str(e))
            return
        self.new_image_path = path
        self.accent = T.accent_from_image(self.cover_pil)
        self._on_form_edit()
        self._schedule_hero(force=True)

    def _reveal_file(self):
        if self.current_audio and os.path.isfile(self.current_audio.filepath):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(self.current_audio.filepath)])

    def _save_changes(self):
        if not self.current_audio or self.busy or not self._is_dirty():
            return
        title, artist, album = self._form_values()
        if not title:
            self._toast("Title can't be empty", "error")
            self.entry_title.focus_set()
            return
        name = safe_filename(title)
        new_path = os.path.join(self.current_folder, f"{name}.mp3") if name else None
        audio, image = self.current_audio, self.new_image_path
        old_path = audio.filepath

        self._set_busy(True, "Saving…")

        def work():
            ok, err = audio.save(title, artist, album, image, new_path)
            self._post(self._save_done, ok, err, old_path, audio.filepath)

        threading.Thread(target=work, daemon=True).start()

    def _save_done(self, ok, err, old_path, new_path):
        self._set_busy(False)
        if not ok:
            messagebox.showerror("Couldn't save",
                                 "Make sure the song isn't playing in Spotify or open in another program.\n\n"
                                 f"Details: {err}")
            return
        self.meta.pop(old_path, None)
        self.meta.pop(new_path, None)
        self.current_audio = None
        self.selected_path = None
        self._load_folder(self.current_folder, keep_selection=new_path)
        self._toast("Changes saved")

    def _set_busy(self, busy, text=""):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for w in (self.entry_title, self.entry_artist, self.entry_album, self.btn_cover):
            w.configure(state=state)
        if busy:
            self.btn_save.configure(state="disabled", text=text or "Saving…")
            self.btn_revert.configure(state="disabled")
        else:
            self.btn_save.configure(text="Save changes")
            self._on_form_edit()

    # ------------------------------------------------------------------ hero
    def _schedule_hero(self, force=False):
        if force:
            self._hero_cache_key = None
        if self._hero_job:
            self.after_cancel(self._hero_job)
        self._hero_job = self.after(16, self._render_hero)

    def _hero_background(self, w, h):
        S = self.S
        pad = S(28)
        cover_px = h - 2 * pad - S(6)
        cover_src, accent = self.cover_pil, self.accent
        if not self.current_audio:
            cover_src = self._folder_mosaic() if self.current_folder else None
            accent = T.accent_from_image(cover_src) if cover_src is not None else (83, 83, 83)
        key = (w, h, id(self.cover_pil), self.accent, bool(self.current_audio),
               tuple(self.tracks[:4]) if not self.current_audio else None, cover_src is not None)
        if key == self._hero_cache_key:
            return
        self._hero_cache_key = key

        top = accent
        bottom = T.hex_to_rgb(T.PANEL)
        grad = Image.linear_gradient("L").resize((1, h))
        grad = grad.point(lambda v: int(255 * (v / 255) ** 0.85))
        img = Image.composite(Image.new("RGB", (1, h), bottom), Image.new("RGB", (1, h), top), grad)
        img = img.resize((w, h)).convert("RGBA")

        # rounded top corners to match the panel
        r = S(10)
        corner = Image.new("L", (w, h), 0)
        cd = ImageDraw.Draw(corner)
        cd.rectangle((0, 0, w, h), fill=255)
        cd.rectangle((0, 0, r, r), fill=0)
        cd.rectangle((w - r, 0, w, r), fill=0)
        cd.pieslice((0, 0, 2 * r, 2 * r), 180, 270, fill=255)
        cd.pieslice((w - 2 * r - 1, 0, w - 1, 2 * r), 270, 360, fill=255)
        bg = Image.new("RGBA", (w, h), T.hex_to_rgb(T.BG) + (255,))
        bg.paste(img, (0, 0), corner)
        img = bg

        x0, y0 = pad, h - pad - cover_px
        self._cover_rect = (x0, y0, x0 + cover_px, y0 + cover_px)
        img.alpha_composite(T.shadow((w, h), (x0, y0 + S(8), x0 + cover_px, y0 + cover_px + S(8)),
                                     S(6), S(16), 170))
        if cover_src is not None:
            cover = T.rounded(ImageOps.fit(cover_src, (cover_px, cover_px), Image.LANCZOS), S(6))
        else:
            cover = T.placeholder_cover(cover_px, S(6), base=(51, 51, 51))
        img.alpha_composite(cover, (x0, y0))
        self._hero_photo = ImageTk.PhotoImage(img, master=self)

        # hover overlay for the cover ("Choose photo")
        hover = ImageEnhance.Brightness(cover.convert("RGB")).enhance(0.45).convert("RGBA")
        hover.putalpha(cover.getchannel("A"))
        glyph = T.icon_pil("edit", S(40), "#ffffff")
        if glyph is not None:
            g = glyph.resize((S(40), S(40)), Image.LANCZOS)
            hover.alpha_composite(g, ((cover_px - g.width) // 2, (cover_px - g.height) // 2 - S(14)))
        self._hero_hover_photo = ImageTk.PhotoImage(hover, master=self)

    def _render_hero(self):
        self._hero_job = None
        c = self.hero
        w, h = c.winfo_width(), c.winfo_height()
        if w < 50 or h < 50:
            return
        self._hero_background(w, h)
        c.delete("all")
        c.create_image(0, 0, image=self._hero_photo, anchor="nw")

        x0, y0, x1, y1 = self._cover_rect
        c.create_image(x0, y0, image=self._hero_hover_photo, anchor="nw", state="hidden", tags="hover")
        c.create_text((x0 + x1) // 2, (y0 + y1) // 2 + self.S(22), text="Choose photo", fill="#ffffff",
                      font=self.f_hero_cover, state="hidden", tags="hover")

        tx = x1 + self.S(28)
        avail = max(50, w - tx - self.S(28))
        bottom = y1 - self.S(4)

        if self.current_audio:
            title, artist, album = self._form_values()
            title = title or "Untitled"
            kicker = "Song"
            meta = [(artist or "Unknown artist", self.f_hero_meta_bold, T.TEXT)]
            rest = " • ".join(x for x in (album, self.track_info) if x)
            if rest:
                meta.append((" • " + rest, self.f_hero_meta, T.SUBTEXT))
        elif self.current_folder:
            title = os.path.basename(self.current_folder) or self.current_folder
            kicker = "Local folder"
            n = len(self.tracks)
            meta = [(f"{n} song{'s' if n != 1 else ''}", self.f_hero_meta_bold, T.TEXT),
                    (" • " + os.path.normpath(self.current_folder), self.f_hero_meta, T.SUBTEXT)]
        else:
            title = "Local Songs"
            kicker = "Welcome"
            meta = [("Tag, fix and download MP3s for Spotify Local Files", self.f_hero_meta, T.SUBTEXT)]

        x = tx
        for text, fnt, color in meta:
            text = self._elide(text, fnt, max(10, tx + avail - x))
            c.create_text(x, bottom, text=text, fill=color, font=fnt, anchor="sw")
            x += fnt.measure(text)

        tfont = self.hero_title_fonts[-1]
        for f in self.hero_title_fonts:
            if f.measure(title) <= avail:
                tfont = f
                break
        shown = self._elide(title, tfont, avail)
        title_bottom = bottom - self.f_hero_meta.metrics("linespace") - self.S(10)
        c.create_text(tx - self.S(2), title_bottom, text=shown, fill=T.TEXT, font=tfont, anchor="sw")
        c.create_text(tx, title_bottom - tfont.metrics("linespace") - self.S(2), text=kicker,
                      fill=T.TEXT, font=self.f_hero_kicker, anchor="sw")

    def _in_cover(self, e):
        r = self._cover_rect
        return bool(self.current_audio and r and r[0] <= e.x <= r[2] and r[1] <= e.y <= r[3])

    def _hero_motion(self, e):
        self._hero_hover(self._in_cover(e))

    def _hero_hover(self, on):
        on = bool(on and self.current_audio and not self.busy)
        self.hero.itemconfigure("hover", state="normal" if on else "hidden")
        self.hero.configure(cursor="hand2" if on else "")

    def _hero_click(self, e):
        if self._in_cover(e):
            self._change_cover()

    # ------------------------------------------------------------------ import
    def _import_files(self):
        if not self.current_folder:
            self._select_folder()
            if not self.current_folder:
                return
        patterns = " ".join(f"*{ext}" for ext in AUDIO_EXTENSIONS)
        paths = filedialog.askopenfilenames(title="Import audio files",
                                            filetypes=[("Audio files", patterns), ("All files", "*.*")])
        if not paths:
            return
        folder = self.current_folder
        self._set_status("Importing…", f"0 of {len(paths)}", "import", T.GREEN)

        def work():
            added, skipped, errors = [], [], []
            for i, src in enumerate(paths, 1):
                name = safe_filename(os.path.splitext(os.path.basename(src))[0]) or "track"
                dest = os.path.join(folder, f"{name}.mp3")
                self._post(self._set_status, "Importing…", f"{i} of {len(paths)} · {name}", "import", T.GREEN)
                if os.path.exists(dest):
                    skipped.append(os.path.basename(dest))
                    continue
                try:
                    # Many ".mp3" downloads are really M4A/WebM; Spotify and ID3 tags need a real MP3
                    if src.lower().endswith(".mp3") and is_real_mp3(src):
                        shutil.copyfile(src, dest)
                    else:
                        convert_to_mp3(src, dest)
                    make_writable(dest)
                    added.append(dest)
                except Exception as e:
                    if os.path.exists(dest):
                        try:
                            os.remove(dest)
                        except OSError:
                            pass
                    errors.append(f"{os.path.basename(src)}: {e}")
            self._post(self._import_done, added, skipped, errors)

        threading.Thread(target=work, daemon=True).start()

    def _import_done(self, added, skipped, errors):
        self._idle_status()
        if self.current_folder:
            self._load_folder(self.current_folder, keep_selection=added[0] if len(added) == 1 else self.selected_path)
        if added:
            self._toast(f"Imported {len(added)} song{'s' if len(added) != 1 else ''}")
        if skipped:
            messagebox.showinfo("Already in your library", "These files were skipped:\n\n" + "\n".join(skipped))
        if errors:
            messagebox.showerror("Some files couldn't be imported", "\n".join(errors))

    # ------------------------------------------------------------------ downloads
    def _paste_url(self, only_if_empty=False):
        if only_if_empty and self.entry_url.get().strip():
            return
        try:
            text = self.clipboard_get().strip()
        except tk.TclError:
            return
        if text.startswith(("http://", "https://", "www.", "youtu", "music.youtube")):
            self.entry_url.delete(0, "end")
            self.entry_url.insert(0, text)

    def _queue_download(self):
        url = self.entry_url.get().strip()
        if not url:
            self._paste_url()
            url = self.entry_url.get().strip()
            if not url:
                self.entry_url.focus_set()
                return
        if not self.current_folder:
            self._toast("Choose a music folder first", "warn")
            self._select_folder()
            if not self.current_folder:
                return
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        self.entry_url.delete(0, "end")
        self.dl_queue.append(url)
        if self.dl_active:
            self._toast(f"Added to queue ({len(self.dl_queue)} waiting)")
            self._update_download_ui(None, None)
        else:
            self._start_next_download()
        return "break"

    def _start_next_download(self):
        if self.dl_active or not self.dl_queue:
            return
        url = self.dl_queue.popleft()
        cookiefile, browser = self._cookie_settings()
        self.dl_active = {"url": url, "title": None, "folder": self.current_folder}
        self.progress_frame.grid()
        self._update_download_ui(None, "Starting…")

        cancel = download_audio(
            url, self.current_folder,
            on_success=lambda title, path, note: self._post(self._download_done, title, path, note),
            on_error=lambda msg: self._post(self._download_failed, msg),
            on_progress=lambda frac, text, title: self._post(self._update_download_ui, frac, text, title),
            cookiefile=cookiefile, cookies_browser=browser)
        self.dl_active["cancel"] = cancel

    def _update_download_ui(self, fraction, text, title=None):
        a = self.dl_active
        if not a:
            return
        if title:
            a["title"] = title
        if text:
            a["text"] = text
        name = a.get("title") or a["url"]
        waiting = f" · {len(self.dl_queue)} more queued" if self.dl_queue else ""
        self._set_status(self._elide(name, self.f_row_title, self.S(SIDEBAR_W - 90)),
                         f"{a.get('text', '')}{waiting}", "download", T.GREEN)
        if fraction is None and text:
            if self.progress.cget("mode") != "indeterminate":
                self.progress.configure(mode="indeterminate")
                self.progress.start()
            self.lbl_progress_l.configure(text="")
            self.lbl_progress_r.configure(text="")
        elif fraction is not None:
            if self.progress.cget("mode") != "determinate":
                self.progress.stop()
                self.progress.configure(mode="determinate")
            self.progress.set(fraction)
            self.lbl_progress_l.configure(text=f"{fraction * 100:.0f}%")
            self.lbl_progress_r.configure(text="MP3 192k")

    def _finish_download_ui(self):
        self.progress.stop()
        self.progress.configure(mode="determinate")
        self.progress.set(0)
        self.dl_active = None
        if not self.dl_queue:
            self.progress_frame.grid_remove()
            self._idle_status()
        self.after(250, self._start_next_download)

    def _download_done(self, title, path, note):
        folder = self.dl_active.get("folder") if self.dl_active else None
        self._finish_download_ui()
        self._toast(f"Added “{title}”" + (f" – {note}" if note else ""), "warn" if note else "ok")
        if folder and os.path.normcase(folder) == os.path.normcase(self.current_folder or ""):
            select = path if not self._is_dirty() else self.selected_path
            if not self._is_dirty():
                self.current_audio = None
                self.selected_path = None
            self._load_folder(self.current_folder, keep_selection=select)

    def _download_failed(self, msg):
        url = self.dl_active["url"] if self.dl_active else ""
        self._finish_download_ui()
        if msg is None:
            self._toast("Download cancelled", "warn")
            return
        messagebox.showerror("Download failed", f"{url}\n\n{msg}")

    def _cancel_download(self):
        if self.dl_active and self.dl_active.get("cancel"):
            self.dl_active["cancel"].set()
            self._update_download_ui(None, "Cancelling…")
