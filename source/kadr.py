"""Кадр — a local Windows video splitter."""
import base64
import ctypes
import gc
import json
import logging
import math
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from tkinter import filedialog, font as tkfont, messagebox, ttk

from appearance import (ACCENT, BG, BORDER, ERROR, FIELD, MUTED, PANEL, PRIMARY_TEXT, SIDEBAR,
                        WHITE, Palette, draw_icon)
from controls import Slider, scroll_panel
from motion import PageMotion, Transition, blend
from trim import TrimPanel
from playback import preview_size
from publisher_ui import (AUTO, AUTO_OFF, DELAYED, PUBLISH_MODES, SHORTS, Publisher,
                          check_youtube_format, privacy_options)
from project_gallery import ProjectGallery, SavedClip
from ready_clips import ReadyClips
from expanded import check_url, download, qualities, read_project, save_project
from media import (BANNER_EXTENSIONS, EXPORT_CONTAINERS, EXPORT_FORMATS, EXPORT_QUALITIES,
                   EXPORT_RATES, EXPORT_SIZES, Banner, ExportCancelled, LowerVideo, Picture, clip_bounds,
                   clip_count, export, inspect, inspect_banner, lower_clip_start, output_size, preview_still, timestamp)

FONT = "Segoe UI"
AD_SCOPES = ("Выбранные фрагменты", "Все фрагменты")


def parse_time(value):
    value = value.strip().replace(",", ".")
    if re.fullmatch(r"\d{1,7}(\.\d{1,3})?", value):
        return float(value)
    if re.fullmatch(r"(\d{1,4}:)?\d{1,4}:[0-5]?\d(\.\d{1,3})?", value):
        parts = value.split(":")
        if len(parts) == 2 or int(parts[1]) < 60:
            seconds = 0
            for part in parts:
                seconds = seconds * 60 + float(part)
            return seconds
    raise ValueError("Укажите секунды или время в формате ММ:СС.")


def rounded(canvas, x0, y0, x1, y1, radius, fill, tags=()):
    coordinates = []
    for x, y, angle in ((x1-radius, y0+radius, -90), (x1-radius, y1-radius, 0),
                        (x0+radius, y1-radius, 90), (x0+radius, y0+radius, 180)):
        for step in range(0, 91, 5):
            radians = math.radians(angle + step)
            coordinates.extend((x + math.cos(radians)*radius, y + math.sin(radians)*radius))
    canvas.create_polygon(coordinates, fill=fill, outline="", tags=tags)



class Button(tk.Canvas):
    def __init__(self, parent, text, command, palette, primary=False, nav=False, icon=None, danger=False):
        self.palette = palette
        self.text, self.command = text, command
        self.primary, self.nav = primary, nav
        self.icon, self.danger = icon, danger
        self.disabled = self.hovered = self.selected = self.focused = self.pressed = False
        self.font = tkfont.Font(family=FONT, size=10, weight="bold" if primary or nav else "normal")
        width = self.font.measure(text) + (52 if icon else 36 if primary else 28)
        height = max(37 if primary or nav else 33, self.font.metrics("linespace") + 13)
        super().__init__(parent, width=width, height=height, bg=parent.cget("bg"),
                         highlightthickness=0, takefocus=True, cursor="hand2")
        self.motion = Transition(self)
        self.surface = None
        self.surface_target = None
        self.bind("<Configure>", lambda _: self.redraw())
        self.bind("<Enter>", lambda _: self.flag("hovered", True))
        self.bind("<Leave>", lambda _: self.flag("hovered", False))
        self.bind("<FocusIn>", lambda _: self.flag("focused", True))
        self.bind("<FocusOut>", lambda _: self.flag("focused", False))
        self.bind("<ButtonPress-1>", self.press)
        self.bind("<ButtonRelease-1>", self.release)
        self.bind("<Key-space>", self.activate)
        self.bind("<Return>", self.activate)

    def flag(self, name, value):
        if getattr(self, name) == value:
            return
        setattr(self, name, value)
        self.redraw()

    def press(self, _event):
        if not self.disabled:
            self.focus_set()
            self.flag("pressed", True)

    def release(self, event):
        armed = self.pressed
        self.flag("pressed", False)
        if armed and 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
            self.activate()

    def activate(self, _event=None):
        if not self.disabled:
            self.command()
        return "break"

    def state(self, flags):
        disabled = "disabled" in flags
        if disabled == self.disabled:
            return
        self.disabled = disabled
        if disabled:
            self.pressed = False
        self.configure(takefocus=not self.disabled, cursor="" if self.disabled else "hand2")
        self.redraw()

    def instate(self, flags):
        return flags == ["disabled"] and self.disabled

    def theme_redraw(self):
        self.motion.stop()
        self.surface = self.surface_target = None
        self.redraw()

    def color_surface(self, target):
        if self.surface is None or self.disabled or not self.winfo_ismapped():
            self.motion.stop()
            self.surface = self.surface_target = target
        elif target != self.surface_target:
            source = self.surface
            self.surface_target = target

            def paint(progress):
                self.surface = blend(source, target, progress)
                self.itemconfigure("surface", fill=self.surface)

            self.motion.play(85 if self.pressed else 145, paint)
        return self.surface

    def redraw(self):
        self.delete("all")
        width, height = self.winfo_width(), self.winfo_height()
        if width < 5 or height < 5:
            return
        if self.disabled:
            fill = None if self.nav else "#eef0f4"
            color = "#777f8f"
        elif self.primary:
            fill = "#194ab0" if self.pressed else "#124ac4" if self.hovered else ACCENT
            color = PRIMARY_TEXT
        elif self.nav:
            fill = "#d9e5ff" if self.selected else "#e5e9f1" if self.hovered else self.cget("bg")
            color = "#1546af" if self.selected else WHITE
        else:
            fill = "#e1e5ee" if self.pressed or self.hovered else "#eef1f6"
            color = ERROR if self.danger else WHITE
        radius = min(12, (height - 4) / 2)
        inset = 0
        if self.focused and not self.disabled:
            rounded(self, 0, 0, width, height, radius, self.palette.color("#668be2"))
            inset = 2
        if not self.primary and not self.disabled:
            border = "#668be2" if self.selected else BORDER
            rounded(self, inset, inset, width-inset, height-inset, radius, self.palette.color(border))
            inset += 1
        target = self.cget("bg") if fill is None else self.palette.color(fill)
        rounded(self, inset, inset, width-inset, height-inset, max(0, radius - inset),
                self.color_surface(target), tags=("surface",))
        if self.icon:
            start = 13 if self.nav else max(11, (width - self.font.measure(self.text) - 24) / 2)
            draw_icon(self, self.icon, start, height / 2 - 8, self.palette.color(color))
            text_x = start + 24
        else:
            text_x = 14 if self.nav else width / 2
        self.create_text(text_x, height/2,
                         text=self.text, fill=self.palette.color(color),
                         anchor="w" if self.nav or self.icon else "center", font=self.font)



class App:
    def __init__(self, root):
        global FONT
        FONT = "Segoe UI Variable Text" if "Segoe UI Variable Text" in tkfont.families(root) else "Segoe UI"
        self.root = root
        self.preferences = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "KadrNext" / "duration.txt"
        self.palette = Palette(self.read_theme())
        self.color = self.palette.color
        self.trim = None
        self.project_id = None
        self.project_name = ""
        self.saved_clips = []
        self.recent_clips = []
        self.auto_export_job = None
        self.auto_ready_offer = None
        self.excluded = set()
        self.ad_offsets = {}
        self.ad_all_offset = None
        self.ad_kind = "video"
        self.ad_bounds = None
        self.overrides = {}
        self.gains = (100, 100)
        self.export_layout = EXPORT_FORMATS[0]
        self.export_quality = "Стандартное"
        self.export_resolution, self.export_rate = "Авто", "Как в видео"
        self.export_container = "MP4"
        self.picture = Picture()
        self.plan_length = None
        self.lower = None
        self.source = None
        self.ad = None
        self.length = 0
        self.output = None
        self.result = None
        self.busy = False
        self.cancelled = None
        self.settings_preview_cancel = None
        self.settings_photo = None
        self.confirmation = None
        self.events = queue.Queue()
        self.controls = []
        self.insertion_index = 0

        root.title("Кадр 1.16.21 · нарезка видео")
        root.configure(bg=self.color(BG))
        root.minsize(1000, 780)
        root.geometry("1150x820")
        icon = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "kadr.ico"
        if icon.is_file():
            root.iconbitmap(str(icon))
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.setup_styles()
        self.publisher = Publisher(self)
        self.build()
        root.after_idle(self.publisher.ensure)
        self.poll_id = self.root.after(70, self.drain)

    def theme_path(self):
        return self.preferences.with_name("appearance.json")

    def read_theme(self):
        try:
            data = json.loads(self.theme_path().read_text(encoding="utf-8"))
            if data.get("theme") == "dark":
                return "dark"
        except (OSError, ValueError, AttributeError):
            pass
        return "light"

    def select_theme(self, name):
        self.theme_value.set(name)
        self.choose_theme()

    def refresh_theme_buttons(self):
        for name, button in self.theme_buttons.items():
            button.selected = name == self.palette.name
            button.redraw()

    def choose_theme(self):
        name = self.theme_value.get()
        try:
            save_project(self.theme_path(), {"theme": name})
        except OSError:
            self.theme_value.set(self.palette.name)
            self.refresh_theme_buttons()
            messagebox.showerror("Кадр", "Не удалось сохранить тему.", parent=self.root)
            return
        self.palette.change(self.root, name)
        self.refresh_theme_buttons()
        self.setup_styles()
        self.set_native_theme()
        if self.trim:
            self.trim.draw()
            self.trim.draw_frame()

    def set_native_theme(self):
        try:
            parent = ctypes.windll.user32.GetParent
            parent.argtypes = (ctypes.c_void_p,)
            parent.restype = ctypes.c_void_p
            inner = self.root.winfo_id()
            window = parent(inner) or inner
            value = ctypes.c_int(self.palette.name == "dark")
            ctypes.windll.dwmapi.DwmSetWindowAttribute(ctypes.c_void_p(window), 20,
                                                       ctypes.byref(value), ctypes.sizeof(value))
        except (AttributeError, OSError):
            pass

    def setup_styles(self):
        style = ttk.Style(self.root)
        if style.theme_use() != "clam":
            style.theme_use("clam")
        c = self.color
        style.configure(".", font=(FONT, 10), background=c(PANEL), foreground=c(WHITE),
                        bordercolor=c(BORDER), focuscolor=c(ACCENT),
                        selectbackground=c("#e8efff"), selectforeground=c("#1745ad"))
        for kind in ("TEntry", "TCombobox", "TSpinbox"):
            style.configure(kind, fieldbackground=c(FIELD), foreground=c(WHITE), insertcolor=c(WHITE),
                            bordercolor=c(BORDER), lightcolor=c(FIELD), darkcolor=c(FIELD), padding=8,
                            arrowcolor=c(WHITE), background=c(FIELD))
            style.map(kind, fieldbackground=[("disabled", c(BG)), ("readonly", c(FIELD))],
                      foreground=[("disabled", c(MUTED)), ("readonly", c(WHITE))],
                      selectbackground=[("readonly", c("#e8efff"))],
                      selectforeground=[("readonly", c("#1745ad"))],
                      bordercolor=[("focus", c(ACCENT))])
        for kind in ("TCheckbutton", "TRadiobutton", "Trim.TCheckbutton"):
            style.configure(kind, background=c(PANEL), foreground=c(WHITE),
                            indicatorbackground=c(FIELD), indicatorforeground=c(ACCENT))
            style.map(kind, background=[("active", c(FIELD))],
                      foreground=[("disabled", c(MUTED)), ("active", c(WHITE))],
                      indicatorbackground=[("selected", c("#e8efff"))])
        style.configure("Treeview", background=c(PANEL), fieldbackground=c(PANEL), foreground=c(WHITE),
                        rowheight=36, borderwidth=0, relief="flat",
                        bordercolor=c(PANEL), lightcolor=c(PANEL), darkcolor=c(PANEL))
        style.configure("Treeview.Heading", background=c(BG), foreground=c(MUTED), borderwidth=0,
                        relief="flat", padding=(9, 8), font=(FONT, 9, "bold"))
        style.map("Treeview", background=[("selected", c("#e8efff"))],
                  foreground=[("selected", c("#1745ad"))])
        style.map("Treeview.Heading", background=[("active", c(FIELD))])
        style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns",
                     "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        style.configure("Vertical.TScrollbar", background=c("#dfe3eb"), troughcolor=c(PANEL),
                        bordercolor=c(PANEL), lightcolor=c("#dfe3eb"), darkcolor=c("#dfe3eb"), width=9,
                        gripcount=0, borderwidth=0)
        style.map("Vertical.TScrollbar", background=[("pressed", c(ACCENT)), ("active", c(MUTED))])
        style.configure("Horizontal.TProgressbar", background=c(ACCENT), troughcolor=c("#edf0f5"),
                        bordercolor=c(PANEL), lightcolor=c(ACCENT), darkcolor=c(ACCENT), thickness=4)
        style.configure("Export.TCombobox", padding=(5, 3))
        self.root.option_add("*TCombobox*Listbox.background", c(PANEL))
        self.root.option_add("*TCombobox*Listbox.foreground", c(WHITE))
        self.root.option_add("*TCombobox*Listbox.selectBackground", c("#e8efff"))
        self.root.option_add("*TCombobox*Listbox.selectForeground", c("#1745ad"))

    def label(self, parent, value, size=10, color=MUTED, bold=False, bg=None, **kwargs):
        return tk.Label(parent, text=value, font=(FONT, size, "bold" if bold else "normal"),
                        fg=self.color(color), bg=self.color(bg) if bg else parent.cget("bg"), anchor="w", justify="left", **kwargs)

    def card(self, parent, **kwargs):
        frame = tk.Frame(parent, bg=self.color(PANEL), padx=18, pady=14, **kwargs)
        surface = tk.Canvas(frame, bg=parent.cget("bg"), highlightthickness=0, takefocus=False)
        surface.place(relwidth=1, relheight=1, bordermode="outside")
        surface.tk.call("lower", surface._w)

        def draw(_event=None):
            surface.delete("all")
            width, height = surface.winfo_width(), surface.winfo_height()
            if min(width, height) > 25:
                rounded(surface, 0, 0, width, height, 16, self.color(BORDER))
                rounded(surface, 1, 1, width-1, height-1, 15, self.color(PANEL))

        surface.theme_redraw = draw
        surface.bind("<Configure>", draw)
        return frame

    def button(self, parent, value, callback, tracked=True, primary=False, nav=False, icon=None, danger=False):
        button = Button(parent, value, callback, self.palette, primary=primary, nav=nav, icon=icon, danger=danger)
        if tracked:
            self.controls.append(button)
        return button

    def confirm(self, title, message, action, *, danger=False):
        if self.confirmation is not None:
            return False
        previous_focus = self.root.focus_get()
        approved = False
        panel = self.confirmation = self.card(self.root)

        def finish(answer):
            nonlocal approved
            approved = answer
            panel.destroy()

        self.label(panel, title, 16, WHITE, True, wraplength=412).pack(fill="x")
        self.label(panel, message, 11, wraplength=412).pack(fill="x", pady=(8, 16))
        row = tk.Frame(panel, bg=self.color(PANEL))
        row.pack(fill="x")
        accept = self.button(row, action, lambda: finish(True), False, primary=not danger, danger=danger)
        cancel = self.button(row, "Отмена", lambda: finish(False), False)
        accept.pack(side="right")
        cancel.pack(side="right", padx=(0, 8))

        def choose_focus(event):
            (accept if event.widget is cancel else cancel).focus_set()
            return "break"

        def dismiss(_event):
            finish(False)
            return "break"

        for button in (accept, cancel):
            button.bind("<Tab>", choose_focus)
            button.bind("<Shift-Tab>", choose_focus)
            button.bind("<Escape>", dismiss)
        panel.place(relx=.5, rely=.5, anchor="center", width=452, y=10)
        panel.lift()
        Transition(panel).play(165, lambda progress: panel.place_configure(y=round(10 * (1 - progress))))
        panel.update_idletasks()
        if panel.winfo_viewable():
            panel.grab_set()
            cancel.focus_set()
        try:
            self.root.wait_window(panel)
        finally:
            self.confirmation = None
            if previous_focus and previous_focus.winfo_exists():
                previous_focus.focus_set()
        return approved

    def build(self):
        sidebar = tk.Frame(self.root, bg=self.color(SIDEBAR), width=212, padx=17, pady=24)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        brand = tk.Frame(sidebar, bg=self.color(SIDEBAR))
        brand.pack(fill="x", padx=6, pady=(0, 26))
        self.mark(brand, 34).pack(side="left", padx=(0, 10))
        self.label(brand, "Кадр", 21, WHITE, True).pack(side="left")
        self.nav = {}
        for key, title in (("import", "Загрузка файла"), ("links", "Загрузка по ссылке"),
                           ("editor", "Редактор"), ("projects", "Мои проекты"),
                           ("queue", "Публикации"),
                           ("settings", "Настройки")):
            button = self.button(sidebar, title, lambda page=key: self.show_page(page), nav=True, icon=key)
            if key in ("queue", "settings"):
                tk.Frame(sidebar, height=1, bg=self.color(BORDER)).pack(fill="x", pady=(8, 7), padx=5)
            button.pack(fill="x", pady=2)
            self.nav[key] = button

        workspace = tk.Frame(self.root, bg=self.color(BG), padx=32, pady=24)
        workspace.pack(side="left", fill="both", expand=True)
        self.page_motion = PageMotion(workspace)
        self.pages = {}
        for name in self.nav:
            page = tk.Frame(workspace, bg=self.color(BG))
            page.place(relwidth=1, relheight=1)
            self.pages[name] = page
        self.build_import(self.pages["import"])
        self.build_editor(self.pages["editor"])
        self.build_links(self.pages["links"])
        self.build_projects(self.pages["projects"])
        self.build_settings(self.pages["settings"])
        self.publisher.build_queue(self.pages["queue"])
        self.root.after_idle(self.set_native_theme)
        self.show_page("import")
        self.refresh()

    def mark(self, parent, size):
        mark = tk.Canvas(parent, width=size, height=size, bg=parent.cget("bg"),
                         highlightthickness=0)
        def draw():
            mark.delete("all")
            rounded(mark, 0, 0, size, size, round(size * .25), self.color(ACCENT))
            ink = self.color(PRIMARY_TEXT)
            mark.create_polygon(size*.36, size*.29, size*.36, size*.71, size*.58, size*.50,
                                fill=ink, outline="")
            mark.create_line(size*.67, size*.31, size*.67, size*.69, fill=ink, width=2)

        mark.theme_redraw = draw
        draw()
        return mark

    def heading(self, parent, title, subtitle):
        self.label(parent, title, 26, WHITE, True).pack(fill="x")
        self.label(parent, subtitle, 11).pack(fill="x", pady=(4, 14))

    def build_import(self, page):
        self.heading(page, "Загрузка файла", "Добавьте видео, чтобы открыть редактор.")
        card = self.card(page)
        card.pack(fill="both", expand=True)
        middle = tk.Frame(card, bg=self.color(PANEL))
        middle.place(relx=.5, rely=.46, anchor="center")
        self.mark(middle, 66).pack(pady=(0, 19))
        self.label(middle, "Выберите видео с компьютера", 18, WHITE, True).pack()
        self.label(middle, "Поддерживаются файлы MP4.", 11).pack(pady=(5, 21))
        actions = tk.Frame(middle, bg=self.color(PANEL))
        actions.pack()
        self.button(actions, "Выбрать файл…", lambda: self.choose("source"), primary=True).pack(side="left")
        self.button(actions, "Загрузить по ссылке", lambda: self.show_page("links")).pack(side="left", padx=(8, 0))
        self.import_status = self.label(card, "", 10)
        self.import_status.pack(side="bottom", pady=12)

    def build_editor(self, page):
        tabs = tk.Frame(page, bg=self.color(BG))
        tabs.pack(fill="x", pady=(0, 11))
        self.montage_tab = self.button(tabs, "Монтаж", self.show_edit_panel, False, nav=True, icon="editor")
        self.export_tab = self.button(tabs, "Настройки", self.show_export_panel, False, nav=True, icon="settings")
        self.lower_tab = self.button(tabs, "Второе видео", self.show_lower_panel, False, nav=True)
        self.ready_tab = self.button(tabs, "Готовые ролики", self.show_ready_panel, False, nav=True, icon="projects")
        for tab in (self.montage_tab, self.export_tab, self.lower_tab, self.ready_tab):
            tab.pack(side="left", padx=(0, 8))
        source = self.card(page)
        source.pack(fill="x", pady=(0, 11))
        self.mark(source, 42).pack(side="left", padx=(0, 12))
        self.button(source, "Новый проект…", lambda: self.choose("source")).pack(side="right", padx=(8, 0))
        self.reset_button = self.button(source, "Сбросить правки…", self.reset_edits, False)
        self.reset_button.pack(side="right", padx=(8, 0))
        description = tk.Frame(source, bg=self.color(PANEL))
        description.pack(side="left", fill="x", expand=True)
        self.source_title = self.label(description, "Исходное видео", 10, MUTED, True)
        self.source_title.pack(fill="x")
        self.source_label = self.label(description, "Выберите MP4", 11, WHITE)
        self.source_label.pack(fill="x", pady=(2, 0))

        footer = self.card(page)
        footer.pack(side="bottom", fill="x", pady=(13, 0))
        self.progress = ttk.Progressbar(footer, mode="determinate", maximum=100)
        self.footer_row = tk.Frame(footer, bg=self.color(PANEL))
        row = self.footer_row
        row.pack(fill="x")
        self.status = self.label(row, "Выберите видео для начала", wraplength=310)
        self.status.pack(side="left", fill="x", expand=True)
        self.stop = self.button(row, "Отменить", self.cancel, False)
        self.open_output = self.button(row, "Открыть папку", self.show_output, False)
        section = tk.Frame(page, bg=self.color(BG))
        section.pack(fill="both", expand=True)
        self.editor_motion = PageMotion(section)
        self.montage_page = columns = tk.Frame(section, bg=self.color(BG))
        self.export_page = tk.Frame(section, bg=self.color(BG))
        self.ready_page = tk.Frame(section, bg=self.color(BG))
        self.lower_page = tk.Frame(section, bg=self.color(BG))
        self.build_lower_panel()
        for panel in (columns, self.export_page, self.lower_page, self.ready_page):
            panel.place(relwidth=1, relheight=1)
        inspector = self.card(columns, width=340)
        inspector.pack(side="right", fill="y")
        inspector.pack_propagate(False)
        row = tk.Frame(inspector, bg=self.color(PANEL))
        row.pack(fill="x", pady=(0, 9))
        self.edit_tab = self.button(row, "Изображение", self.show_picture_panel, False, nav=True)
        self.edit_tab.pack(side="left", fill="x", expand=True)
        self.ad_tab = self.button(row, "Реклама", self.show_ad_panel, False, nav=True)
        self.ad_tab.pack(side="left", fill="x", expand=True, padx=(5, 0))
        inspector_body = tk.Frame(inspector, bg=self.color(PANEL))
        inspector_body.pack(fill="both", expand=True)
        self.inspector_motion = PageMotion(inspector_body)
        self.edit_panel = right = tk.Frame(inspector_body, bg=self.color(PANEL))
        self.ad_panel = tk.Frame(inspector_body, bg=self.color(PANEL))
        for panel in (right, self.ad_panel):
            panel.place(relwidth=1, relheight=1)
        clips = self.card(columns)
        clips.pack(side="left", fill="both", expand=True, padx=(0, 13))

        head = tk.Frame(clips, bg=self.color(PANEL))
        head.pack(fill="x")
        self.label(head, "Фрагменты", 16, WHITE, True).pack(side="left")
        self.count_label = self.label(head, "0", 18, ACCENT, True)
        self.count_label.pack(side="right")
        self.clip_picker = ttk.Combobox(clips, state="readonly", width=26, style="Export.TCombobox")
        self.clip_picker.bind("<<ComboboxSelected>>", self.select_clip)
        self.hint = self.label(clips, "Список появится после выбора видео.", wraplength=430)
        self.hint.pack(fill="x", pady=(2, 5))
        self.trim_host = tk.Frame(clips, bg=self.color(PANEL))
        self.trim_host.pack(fill="both", expand=True, pady=(0, 6))
        self.clip_toggle = self.button(head, "Исключить", self.toggle_clip, False)

        self.length_input = tk.StringVar(value=self.read_default())
        self.length_input.trace_add("write", lambda *_: self.update_plan())
        self.build_picture_panel(right)
        ad_body, _, bind_ad_scroll = scroll_panel(self.ad_panel)
        self.build_ad_panel(ad_body)
        bind_ad_scroll()
        self.build_project_settings(self.export_page)
        self.ready = ReadyClips(self, self.ready_page)
        self.show_edit_panel()

    def build_picture_panel(self, panel):
        self.label(panel, "Изображение", 16, WHITE, True).pack(fill="x", pady=(0, 9))
        self.picture_inputs = []
        row = tk.Frame(panel, bg=self.color(PANEL))
        row.pack(fill="x")
        self.label(row, "Поворот", color=WHITE).pack(side="left")
        self.rotation = tk.StringVar(value="0°")
        picker = ttk.Combobox(row, textvariable=self.rotation, values=("0°", "90°", "180°", "270°"),
                              state="readonly", width=9)
        picker.pack(side="right")
        picker.bind("<<ComboboxSelected>>", lambda _: self.change_picture(True))
        self.picture_inputs.append(picker)
        self.mirrored = tk.BooleanVar()
        mirror = ttk.Checkbutton(panel, text="Отразить по горизонтали", variable=self.mirrored,
                                 command=lambda: self.change_picture(True))
        mirror.pack(anchor="w", pady=(8, 2))
        self.picture_inputs.append(mirror)
        self.divider(panel)
        self.picture_sliders = {}
        for key, title, low, high in (("brightness", "Яркость", -40, 40), ("contrast", "Контраст", 50, 150)):
            row = tk.Frame(panel, bg=self.color(PANEL))
            row.pack(fill="x", pady=(3, 0))
            self.label(row, title, color=WHITE).pack(side="left")
            readout = self.label(row, "")
            readout.pack(side="right")
            variable = tk.DoubleVar(value=getattr(self.picture, key))
            slider = Slider(self, panel, variable=variable, from_=low, to=high,
                            command=lambda _: self.change_picture())
            slider.pack(fill="x", pady=(2, 5))
            slider.bind("<ButtonRelease-1>", lambda _: self.change_picture(True))
            slider.bind("<KeyRelease>", lambda _: self.change_picture(True))
            self.picture_inputs.append(slider)
            self.picture_sliders[key] = (variable, readout)
        self.sync_picture()

    def sync_picture(self):
        self.rotation.set(f"{self.picture.rotation}°")
        self.mirrored.set(self.picture.mirrored)
        for key, (variable, _) in self.picture_sliders.items():
            variable.set(getattr(self.picture, key))
        self.describe_picture()

    def describe_picture(self):
        self.picture_sliders["brightness"][1].config(text=f"{self.picture.brightness:+d}" if self.picture.brightness else "0")
        self.picture_sliders["contrast"][1].config(text=f"{self.picture.contrast}%")

    def change_picture(self, save=False):
        if self.busy or not self.source:
            return
        new = Picture(int(self.rotation.get().removesuffix("°")), self.mirrored.get(),
                      round(self.picture_sliders["brightness"][0].get()),
                      round(self.picture_sliders["contrast"][0].get()))
        if new != self.picture:
            self.picture = new
            self.describe_picture()
            self.sync_export_values()
            if self.trim:
                self.trim.refresh_controls()
                self.trim.request_frame()
        if save:
            self.persist()

    def build_ad_panel(self, right):
        self.label(right, "Реклама", 16, WHITE, True).pack(fill="x")
        self.ad_scope = tk.StringVar(value=AD_SCOPES[0])
        self.ad_scope_picker = ttk.Combobox(right, textvariable=self.ad_scope, values=AD_SCOPES,
                                            state="readonly", width=20)
        self.ad_scope_picker.pack(fill="x", pady=(5, 0))
        self.ad_scope_picker.bind("<<ComboboxSelected>>", self.change_ad_scope)
        self.ad_scope_note = self.label(right, "", wraplength=260)
        self.ad_scope_note.pack(fill="x", pady=(4, 5))
        self.ad_label = self.label(right, "Выберите ролик или баннер", wraplength=265)
        self.ad_label.pack(fill="x", pady=(3, 8))
        row = tk.Frame(right, bg=self.color(PANEL))
        row.pack(fill="x")
        self.pick_video_ad = self.button(row, "Ролик…", lambda: self.choose_ad_at_cursor("ad"), False)
        self.pick_video_ad.pack(side="left")
        self.pick_banner = self.button(row, "Баннер…", lambda: self.choose_ad_at_cursor("banner"), False)
        self.pick_banner.pack(side="left", padx=(5, 0))
        self.remove_ad = self.button(row, "Убрать здесь", self.remove_ad_here, False)
        self.remove_ad.pack(side="left", padx=(6, 0))
        self.reset_ad_trim = self.button(right, "Сбросить обрезку рекламы", self.reset_ad_bounds, False)
        self.reset_ad_trim.pack(anchor="w", pady=(5, 0))
        self.check_ad = self.button(right, "▶ Проверить вставку", self.preview_ad, False, primary=True)
        self.check_ad.pack(anchor="w", pady=(6, 0))
        self.ad_video_form = tk.Frame(right, bg=self.color(PANEL))
        self.ad_video_form.columnconfigure(1, weight=1)
        self.ad_resolution = tk.StringVar(value="Авто")
        self.ad_rate = tk.StringVar(value="Как в видео")
        self.ad_pause = tk.BooleanVar(value=True)
        pause = ttk.Checkbutton(self.ad_video_form, text="Приостанавливать исходное видео",
                                variable=self.ad_pause, command=self.update_ad_options)
        pause.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.controls.append(pause)
        for index, (title, variable, choices) in enumerate((
            ("Разрешение рекламы", self.ad_resolution, tuple(EXPORT_SIZES)),
            ("Частота кадров", self.ad_rate, tuple(EXPORT_RATES)),
        )):
            self.label(self.ad_video_form, title, color=WHITE).grid(row=index, column=0, sticky="w", padx=(0, 7))
            picker = ttk.Combobox(self.ad_video_form, textvariable=variable, values=choices,
                                  state="readonly", width=12)
            picker.grid(row=index, column=1, sticky="ew", pady=3)
            picker.bind("<<ComboboxSelected>>", lambda _: self.update_ad_options())
            self.controls.append(picker)
        self.build_banner_form(right)
        self.lower_ad_pick = self.button(right, "Второе видео…", self.choose_lower, False)
        self.lower_ad_pick.pack(anchor="w", pady=(8, 0))

    def build_lower_panel(self):
        card = self.card(self.lower_page)
        card.pack(fill="both", expand=True)
        body, _, bind_scroll = scroll_panel(card)
        self.label(body, "Второе видео", 16, WHITE, True).pack(fill="x")
        self.lower_label = self.label(body, "Выберите MP4 для нижней половины.", wraplength=450)
        self.lower_label.pack(fill="x", pady=(3, 6))
        row = tk.Frame(body, bg=self.color(PANEL))
        row.pack(fill="x")
        self.lower_pick = self.button(row, "Выбрать видео…", self.choose_lower, False)
        self.lower_pick.pack(side="left")
        self.lower_remove = self.button(row, "Убрать", self.remove_lower, False)
        self.lower_remove.pack(side="left", padx=6)
        self.lower_screen = tk.Canvas(body, height=110, bg=self.color("#161e2e"), highlightthickness=0)
        self.lower_screen.pack(fill="x", pady=7)
        self.lower_screen.bind("<Configure>", lambda _: self.draw_settings_preview())
        self.lower_fields = tk.Frame(body, bg=self.color(PANEL))
        self.lower_fields.pack(fill="x")
        self.lower_fields.columnconfigure(1, weight=1)
        fields = self.lower_fields
        self.lower_values = {}
        for index, (key, title, choices) in enumerate((
            ("rotation", "Поворот", ("0°", "90°", "180°", "270°")),
            ("framing", "Кадрирование", ("Заполнить половину", "Вписать целиком")),
            ("rate", "Частота кадров", tuple(EXPORT_RATES)),
        )):
            variable = self.lower_values[key] = tk.StringVar()
            self.label(fields, title).grid(row=index, column=0, sticky="w", padx=(0, 8))
            ttk.Combobox(fields, textvariable=variable, values=choices, state="readonly", width=19).grid(
                row=index, column=1, sticky="w", pady=2)
        self.lower_mirror = tk.BooleanVar()
        ttk.Checkbutton(fields, text="Отразить по горизонтали", variable=self.lower_mirror).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=4)
        for index, (key, title, low, high) in enumerate((
            ("gain", "Громкость второго видео, %", 0, 100),
            ("brightness", "Яркость", -40, 40),
            ("contrast", "Контраст, %", 50, 150),
        ), 4):
            variable = self.lower_values[key] = tk.IntVar()
            self.label(fields, title).grid(row=index, column=0, sticky="w", padx=(0, 8))
            row = tk.Frame(fields, bg=self.color(PANEL))
            row.grid(row=index, column=1, sticky="ew")
            ttk.Scale(row, variable=variable, from_=low, to=high).pack(side="left", fill="x", expand=True)
            tk.Label(row, textvariable=variable, width=5, bg=self.color(PANEL),
                     fg=self.color(WHITE)).pack(side="right")
        self.label(fields, "Длина видео").grid(row=7, column=0, sticky="w")
        times = tk.Frame(fields, bg=self.color(PANEL))
        times.grid(row=7, column=1, sticky="w")
        for key, title in (("start", "Начало"), ("end", "Конец")):
            variable = self.lower_values[key] = tk.StringVar()
            self.label(times, title).pack(side="left", padx=(0, 4))
            ttk.Entry(times, textvariable=variable, width=10).pack(side="left", padx=(0, 8))
        self.lower_apply = self.button(fields, "Применить", self.apply_lower, False, primary=True)
        self.lower_apply.grid(row=8, column=0, sticky="w", pady=7)
        self.lower_note = self.label(body, "", wraplength=495)
        self.lower_note.pack(fill="x")
        bind_scroll()
        self.sync_lower()

    def lower_for_clip(self, index, elapsed=0, start=None):
        if not self.lower:
            return None
        if start is None:
            start, _ = self.bounds(index)
        paused_ads, duration = (), 0
        if self.ad and self.ad_kind != "banner" and self.ad_pause.get():
            indexes = range(index) if self.ad_all_offset is not None else self.ad_offsets
            paused_ads = sorted(item for item in indexes if item < index and item not in self.excluded)
            duration = self.ad_duration()
        return self.lower.at(lower_clip_start(start, index, paused_ads, duration) + elapsed)

    def choose_lower(self):
        if self.source and not self.busy:
            self.choose("lower")

    def show_lower_panel(self):
        self.show_editor_section(self.lower_page, self.lower_tab)
        self.request_settings_preview()

    def sync_lower(self):
        lower = self.lower
        self.lower_label.config(text=f"{lower.media.path.name} · {timestamp(lower.media.seconds)}" if lower else
                                     "Выберите MP4 для нижней половины.")
        if lower:
            self.lower_fields.pack(fill="x", before=self.lower_note)
            self.lower_mirror.set(lower.picture.mirrored)
            for key, value in dict(rotation=f"{lower.picture.rotation}°", brightness=lower.picture.brightness,
                                   contrast=lower.picture.contrast, gain=lower.gain, rate=lower.rate,
                                   framing="Заполнить половину" if lower.fill else "Вписать целиком",
                                   start=timestamp(lower.start), end=timestamp(lower.end)).items():
                self.lower_values[key].set(value)
        else:
            self.lower_fields.pack_forget()
        self.lower_note.config(text="Второе видео идёт по общей шкале проекта. "
                                    "Если оно закончится раньше, останется последний кадр без звука." if lower else "")

    def remove_lower(self):
        if not self.busy and self.lower:
            self.lower = None
            self.sync_lower()
            self.refresh()
            self.persist()
            self.request_settings_preview()

    def apply_lower(self):
        if self.busy or not self.lower:
            return
        values = {key: var.get() for key, var in self.lower_values.items()}
        try:
            start, end = parse_time(values["start"]), parse_time(values["end"])
            if abs(end - self.lower.media.seconds) < 0.001:
                end = self.lower.media.seconds
            if not 0 <= start < end <= self.lower.media.seconds or end - start < 1 / self.lower.media.fps - 0.001:
                raise ValueError("Укажите начало и конец в пределах видео. Нужен хотя бы один кадр.")
        except ValueError as exc:
            self.lower_note.config(text=str(exc))
            return
        picture = Picture(int(values["rotation"].removesuffix("°")), self.lower_mirror.get(),
                          values["brightness"], values["contrast"])
        self.lower = LowerVideo(self.lower.media, start, end, values["gain"], picture,
                                values["framing"] == "Заполнить половину", values["rate"])
        self.sync_lower()
        self.persist()
        self.request_settings_preview()

    def ad_options(self):
        return dict(resolution=self.ad_resolution.get(), rate=self.ad_rate.get(), pause_source=self.ad_pause.get())

    def set_ad_options(self, options=None):
        options = options if isinstance(options, dict) else {}
        resolution, rate = options.get("resolution"), options.get("rate")
        self.ad_resolution.set(resolution if isinstance(resolution, str) and resolution in EXPORT_SIZES else "Авто")
        self.ad_rate.set(rate if isinstance(rate, str) and rate in EXPORT_RATES else "Как в видео")
        self.ad_pause.set(options.get("pause_source") is not False)

    def update_ad_options(self):
        self.refresh()
        if self.trim:
            self.trim.request_frame()
        self.persist()

    def preview_ad(self):
        if self.trim and not self.busy:
            self.trim.preview_insertion()

    def build_banner_form(self, parent):
        self.banner_form = tk.Frame(parent, bg=self.color(PANEL))
        self.banner_box = None
        self.banner_top = False
        self.banner_vars = {"height": tk.StringVar(value="20")}
        row_specs = (
            ("duration", "Показ, сек.", "5", None),
            ("opacity", "Непрозрачность, %", "100", (10, 100)),
        )
        grid = tk.Frame(self.banner_form, bg=self.color(PANEL))
        grid.pack(fill="x", pady=(4, 2))
        grid.columnconfigure(1, weight=1)
        for index, (key, text, default, values) in enumerate(row_specs):
            variable = self.banner_vars[key] = tk.StringVar(value=default)
            self.label(grid, text, color=WHITE).grid(row=index, column=0, sticky="w", padx=(0, 6))
            if key == "opacity":
                control = ttk.Spinbox(grid, from_=values[0], to=values[1], textvariable=variable, width=9)
            elif values:
                control = ttk.Combobox(grid, textvariable=variable, values=values, state="readonly", width=13)
            else:
                control = ttk.Entry(grid, textvariable=variable, width=9)
            control.grid(row=index, column=1, sticky="ew", pady=2)
            self.controls.append(control)
            variable.trace_add("write", lambda *_: self.banner_changed())
        self.banner_vars["repeat"] = repeat = tk.BooleanVar(value=False)
        toggle = ttk.Checkbutton(self.banner_form, text="Повторять анимацию", variable=repeat,
                                 command=self.banner_changed)
        toggle.pack(anchor="w", pady=(3, 0))
        self.controls.append(toggle)
        self.banner_help = self.label(self.banner_form, "Перетащите рамку по сетке. Края и углы меняют размер.",
                                      wraplength=265)
        self.banner_help.pack(fill="x", pady=(5, 0))

    def read_banner_settings(self):
        values = {name: var.get() for name, var in self.banner_vars.items()}
        try:
            duration = parse_time(values["duration"])
            height, opacity = int(values["height"]), int(values["opacity"])
        except ValueError as exc:
            raise ValueError("Укажите время показа, высоту и непрозрачность числом.") from exc
        if duration <= 0 or not 5 <= height <= 50 or not 10 <= opacity <= 100:
            raise ValueError("Укажите положительное время, высоту 5–50% и непрозрачность 10–100%.")
        return duration, height, opacity

    def banner_plan(self, insertion):
        if not self.ad or self.ad_kind != "banner" or insertion is None:
            return None
        duration, height, opacity = self.read_banner_settings()
        box = self.banner_box
        if box is None:
            width, frame_height = output_size(self.source, self.export_layout, self.export_resolution, self.picture)
            wide = max(5, min(100, round(height * frame_height * self.ad.width / (self.ad.height * width))))
            height = max(5, min(height, round(wide * width * self.ad.height / (self.ad.width * frame_height))))
            box = ((100-wide)//2, 0 if self.banner_top else 100-height, wide, height)
        return Banner(self.ad, insertion[1], duration, box[3], box[1] == 0, False, opacity,
                      bounds=self.ad_bounds, box=box, repeat=self.banner_vars["repeat"].get())

    def set_banner_values(self, saved):
        defaults = dict(duration="5", height="20", opacity="100")
        saved = saved if isinstance(saved, dict) else {}
        self.banner_top = saved.get("position") == "Сверху"
        self.banner_vars["repeat"].set(saved.get("repeat") is True)
        self.banner_box = None
        box = saved.get("box")
        if isinstance(box, (tuple, list)) and len(box) == 4 and all(type(value) is int for value in box):
            x, y, width, height = box
            if x >= 0 and y >= 0 and min(width, height) >= 5 and x+width <= 100 and y+height <= 100:
                self.banner_box = tuple(box)
        for key, default in defaults.items():
            self.banner_vars[key].set(saved.get(key, default) if isinstance(saved, dict) else default)
        try:
            self.read_banner_settings()
        except ValueError:
            for key, default in defaults.items():
                self.banner_vars[key].set(default)

    def banner_changed(self):
        if not self.busy and self.ad and self.ad_kind == "banner":
            self.refresh()
            try:
                self.read_banner_settings()
            except ValueError:
                return
            self.persist()
            if self.trim:
                self.trim.show_banner_sample()

    def adjust_banner_box(self, box):
        if self.banner_box == box:
            return
        self.banner_box = box
        if self.trim:
            self.trim.draw_frame()
            self.trim.request_frame()

    def choose_ad_at_cursor(self, kind):
        if self.busy or not self.source or not self.length:
            return
        if self.trim:
            offset = self.trim.initial_ad_offset()
        else:
            start, end = self.bounds(self.insertion_index)
            offset = (end - start) / 2
        self.choose(kind, (self.insertion_index, offset))

    def has_ad(self, index):
        return self.ad is not None and (self.ad_all_offset is not None or index in self.ad_offsets)

    def raw_ad_offset(self, index):
        return self.ad_all_offset if self.ad_all_offset is not None else self.ad_offsets.get(index)

    def assign_ad_offset(self, index, offset):
        if self.ad_all_offset is not None:
            self.ad_all_offset = offset
        else:
            self.ad_offsets[index] = offset

    def change_ad_scope(self, _event=None):
        index = self.insertion_index
        if self.ad_scope.get() == AD_SCOPES[1]:
            if self.ad_all_offset is None:
                self.ad_all_offset = self.ad_offsets.get(index, next(iter(self.ad_offsets.values()), 0))
        elif self.ad_all_offset is not None:
            if self.ad and not self.ad_offsets:
                self.ad_offsets[index] = self.ad_all_offset
            self.ad_all_offset = None
        self.refresh()
        if self.trim:
            self.trim.request_frame()
        self.persist()

    def restore_ad_placements(self, state):
        def valid_offset(value):
            return float(value) if type(value) in (int, float) and 0 <= value < math.inf else None

        self.ad_offsets = {}
        self.ad_all_offset = None
        if not self.ad:
            return
        saved = state.get("ad_placements")
        if isinstance(saved, dict):
            self.ad_offsets = {int(key): offset for key, value in saved.items()
                               if len(key) <= 8 and key.isdecimal() and (offset := valid_offset(value)) is not None}
            self.ad_all_offset = valid_offset(state.get("ad_all_offset"))
        else:
            previous = state.get("ad_clip")
            index = max(0, previous) if type(previous) is int else self.insertion_index
            try:
                self.ad_offsets[index] = parse_time(state.get("point") or "00:00")
            except (AttributeError, ValueError):
                self.ad_offsets[index] = 0

    def banner_offset(self, index, offset):
        start, end = self.bounds(index)
        span = end - start
        return min(offset, max(0, span - 1 / float(self.source.fps)))


    def divider(self, parent):
        tk.Frame(parent, height=1, bg=self.color(BORDER)).pack(fill="x", pady=8)

    def build_settings(self, page):
        self.heading(page, "Настройки", "Оформление и параметры новых проектов.")
        appearance = self.card(page)
        appearance.pack(fill="x", pady=(0, 10))
        row = tk.Frame(appearance, bg=self.color(PANEL))
        row.pack(fill="x")
        self.label(row, "Тема оформления", 15, WHITE, True).pack(side="left", padx=(0, 22))
        self.theme_value = tk.StringVar(value=self.palette.name)
        self.theme_buttons = {}
        for text, name, icon in (("Светлая", "light", "sun"), ("AMOLED", "dark", "moon")):
            button = self.button(row, text, lambda value=name: self.select_theme(value), nav=True, icon=icon)
            button.pack(side="left", padx=(0, 9))
            self.theme_buttons[name] = button
        self.refresh_theme_buttons()
        tabs = tk.Frame(page, bg=page.cget("bg"))
        tabs.pack(fill="x", pady=(0, 7))
        content = tk.Frame(page, bg=page.cget("bg"))
        content.pack(fill="x")
        panes = {}
        buttons = {}

        def select(name):
            for key, pane in panes.items():
                pane.pack_forget()
                buttons[key].selected = key == name
                buttons[key].redraw()
            panes[name].pack(fill="x")

        for name in ("Нарезка и экспорт", *PUBLISH_MODES):
            panes[name] = tk.Frame(content, bg=content.cget("bg"))
            button = self.button(tabs, name, lambda key=name: select(key), False, nav=True)
            button.pack(side="left", padx=(0, 6))
            buttons[name] = button
        self.build_cut_defaults(panes["Нарезка и экспорт"])
        for mode in PUBLISH_MODES:
            self.publisher.build_preset(panes[mode], mode)
        select("Нарезка и экспорт")
        self.publisher.build_api_settings(page)

    def build_cut_defaults(self, page):
        card = self.card(page)
        card.pack(fill="x")
        self.label(card, "Нарезка и экспорт", 16, WHITE, True).pack(fill="x", pady=(0, 12))
        grid = tk.Frame(card, bg=self.color(PANEL))
        grid.pack(fill="x")
        defaults = self.read_export_defaults()
        self.default_units = tuple(tk.StringVar() for _ in range(3))
        self.write_duration_units(self.default_units, parse_time(self.read_default()))
        self.default_layout = tk.StringVar(value=defaults["layout"])
        self.default_quality = tk.StringVar(value=defaults["quality"])
        self.default_folder = defaults["folder"]
        self.label(grid, "Длина фрагмента", color=WHITE).grid(row=0, column=0, sticky="sw", padx=(0, 20), pady=(0, 8))
        row = tk.Frame(grid, bg=self.color(PANEL))
        row.grid(row=0, column=1, sticky="w", pady=(0, 5))
        self.build_duration_inputs(row, self.default_units, self.save_default)
        for index, (text, variable, options) in enumerate((
            ("Формат кадра", self.default_layout, EXPORT_FORMATS),
            ("Качество MP4", self.default_quality, tuple(EXPORT_QUALITIES)),
        ), start=1):
            self.label(grid, text, color=WHITE).grid(row=index, column=0, sticky="w", padx=(0, 20))
            control = ttk.Combobox(grid, textvariable=variable, values=options, state="readonly", width=25)
            control.grid(row=index, column=1, sticky="w", pady=4)
            self.controls.append(control)
        self.divider(card)
        self.label(card, "Папка экспорта", 11, WHITE, True).pack(fill="x")
        self.default_folder_label = self.label(card, "", wraplength=545)
        self.default_folder_label.pack(fill="x", pady=(3, 7))
        row = tk.Frame(card, bg=self.color(PANEL))
        row.pack(fill="x")
        self.button(row, "Выбрать папку…", self.choose_default_folder).pack(side="left")
        self.button(row, "Рядом с исходным видео", self.reset_default_folder).pack(side="left", padx=7)
        self.divider(card)
        row = tk.Frame(card, bg=self.color(PANEL))
        row.pack(fill="x")
        self.settings_status = self.label(row, "", 10, wraplength=390)
        self.settings_status.pack(side="left", expand=True, fill="x")
        self.button(row, "Сохранить", self.save_default, primary=True).pack(side="right")
        self.refresh_default_folder()

    def read_export_defaults(self):
        record = self.default_record()
        layout, quality, folder = record.get("layout"), record.get("quality"), record.get("folder")
        return dict(layout=layout if layout in EXPORT_FORMATS else EXPORT_FORMATS[0],
                    quality=quality if isinstance(quality, str) and quality in EXPORT_QUALITIES else "Стандартное",
                    folder=Path(folder) if isinstance(folder, str) and folder else None)

    def default_record(self):
        try:
            record = json.loads(self.preferences.with_name("export-defaults.json").read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                record = {}
        except (OSError, ValueError):
            record = {}
        return record

    def choose_default_folder(self):
        base = self.default_folder
        name = filedialog.askdirectory(parent=self.root, title="Папка экспорта по умолчанию",
                                        initialdir=str(base) if base and base.is_dir() else None)
        if name:
            self.default_folder = Path(name)
            self.refresh_default_folder()

    def reset_default_folder(self):
        self.default_folder = None
        self.refresh_default_folder()

    def refresh_default_folder(self):
        self.default_folder_label.config(text=str(self.default_folder) if self.default_folder else
                                         "Рядом с исходным видео")

    def read_default(self):
        try:
            value = self.default_record().get("length")
            if not isinstance(value, str):
                value = self.preferences.read_text(encoding="utf-8").strip()
            if parse_time(value) >= 1:
                return value
        except (OSError, ValueError):
            pass
        return "05:00"

    def save_default(self):
        try:
            value = self.read_duration_units(self.default_units)
            if value < 1:
                raise ValueError("Укажите хотя бы одну секунду.")
            if self.default_folder and not self.default_folder.is_dir():
                raise ValueError("Выберите доступную папку экспорта.")
            save_project(self.preferences.with_name("export-defaults.json"),
                         dict(length=timestamp(value), layout=self.default_layout.get(),
                              quality=self.default_quality.get(),
                              folder=str(self.default_folder) if self.default_folder else None))
        except (ValueError, OSError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else "Не удалось сохранить настройки."
            self.settings_status.config(text=message, fg=self.color(ERROR))
            return
        self.write_duration_units(self.default_units, value)
        self.settings_status.config(text="Сохранено для новых проектов.", fg=self.color(ACCENT))


    def show_page(self, name):
        if self.confirmation is not None:
            return
        if name == "publisher":
            name = "queue"
        if name != "editor" and self.trim:
            self.trim.close()
            self.trim = None
        if name != "editor" and self.settings_preview_cancel:
            self.settings_preview_cancel.set()
        if name != "editor" and self.nav["editor"].selected and not self.busy:
            self.persist()
        if name == "projects":
            self.list_projects()
        self.page_motion.show(self.pages[name])
        for key, button in self.nav.items():
            button.selected = key == name
            button.redraw()
        if name == "editor":
            self.refresh_trim(bool(self.source and self.length))
            if self.export_tab.selected:
                self.request_settings_preview()
        if name == "links" and not self.busy:
            self.link_entry.focus_set()
        self.publisher.page(name)

    def build_links(self, page):
        self.heading(page, "Загрузка по ссылке", "Публичные записи YouTube, Twitch, TikTok и Vimeo.")
        card = self.card(page)
        card.pack(fill="x")
        self.label(card, "Ссылка на видео", 13, WHITE, True).pack(fill="x", pady=(0, 8))
        self.url = tk.StringVar()
        address = tk.Frame(card, bg=self.color(PANEL))
        address.pack(fill="x", pady=(0, 14))
        entry = ttk.Entry(address, textvariable=self.url)
        self.link_entry = entry
        entry.pack(side="left", fill="x", expand=True)
        self.button(address, "Вставить", self.paste_link).pack(side="right", padx=(8, 0))
        entry.bind("<<Paste>>", self.paste_link)
        entry.bind("<Control-KeyPress>", self.link_shortcut)
        entry.bind("<Shift-Insert>", self.paste_link)
        entry.bind("<Return>", lambda _event: self.check_link())
        self.controls.append(entry)
        self.url.trace_add("write", lambda *_: self.invalidate_link())
        row = tk.Frame(card, bg=self.color(PANEL))
        row.pack(fill="x")
        self.button(row, "Проверить качество", self.check_link).pack(side="left")
        self.quality = ttk.Combobox(row, width=10, state="disabled")
        self.quality.pack(side="left", padx=9)
        self.quality.bind("<<ComboboxSelected>>", lambda _: self.refresh_link())
        self.download_button = self.button(row, "Скачать и открыть в редакторе", self.fetch_link, False, primary=True)
        self.download_button.pack(side="left")
        try:
            saved_folder = json.loads(self.preferences.with_name("link-download.json").read_text(encoding="utf-8"))
            self.link_folder = Path(saved_folder) if saved_folder else None
        except (OSError, ValueError, TypeError):
            self.link_folder = None
        folder_row = tk.Frame(card, bg=self.color(PANEL))
        folder_row.pack(fill="x", pady=(10, 0))
        self.button(folder_row, "Выбрать папку…", self.choose_link_folder).pack(side="left")
        self.link_folder_label = self.label(card, str(self.link_folder or self.preferences.parent / "imports"),
                                            wraplength=590)
        self.link_folder_label.pack(fill="x", pady=(5, 0))
        self.sample_link = tk.BooleanVar()
        sample = ttk.Checkbutton(card, text="Тест · скачать первые 30 секунд", variable=self.sample_link)
        sample.pack(anchor="w", pady=(11, 0))
        self.controls.append(sample)
        self.link_status = self.label(card, "", wraplength=590)
        self.link_status.pack(fill="x", pady=(12, 0))
        self.invalidate_link()

    def link_shortcut(self, event):
        # Windows reports the same virtual key for Latin V and Cyrillic М.
        if event.keycode == 86 or str(event.keysym).lower() == "v":
            return self.paste_link()
        return None

    def paste_link(self, _event=None):
        if self.busy:
            return "break"
        try:
            value = self.root.clipboard_get().strip()
        except tk.TclError:
            value = ""
        if not value:
            self.link_status.config(text="Буфер обмена пуст. Скопируйте ссылку из браузера.")
        elif len(value.split()) != 1:
            self.link_status.config(text="Скопируйте только ссылку из адресной строки браузера.")
        else:
            self.url.set(value)
            self.link_entry.icursor("end")
            self.link_entry.focus_set()
        return "break"

    def invalidate_link(self):
        self.checked_url = None
        self.quality.configure(values=())
        self.quality.set("")
        self.link_status.config(text="")
        self.refresh_link()

    def refresh_link(self):
        allowed = bool(self.checked_url and not self.busy)
        self.quality.configure(state="readonly" if allowed else "disabled")
        self.download_button.state(["!disabled" if allowed and self.quality.get() else "disabled"])

    def check_link(self):
        if self.busy:
            return
        try:
            url = check_url(self.url.get())
        except ValueError as exc:
            self.link_status.config(text=str(exc))
            return
        self.invalidate_link()
        self.link_status.config(text="Проверяем доступное качество…")
        self.set_busy(True, "Проверяем ссылку…")
        self.run(lambda: ("qualities", (url, qualities(url))))

    def choose_link_folder(self):
        if self.busy:
            return
        folder = filedialog.askdirectory(parent=self.root, initialdir=str(self.link_folder or Path.home()))
        if folder:
            self.link_folder = Path(folder)
            self.link_folder_label.config(text=str(self.link_folder))
            try:
                save_project(self.preferences.with_name("link-download.json"), folder)
            except OSError as exc:
                self.link_status.config(text=f"Папка выбрана, но сохранить настройку не удалось. {exc}")

    def fetch_link(self):
        url = self.checked_url
        quality, sample = self.quality.get(), self.sample_link.get()
        if self.busy or not url or not quality:
            return
        folder = self.link_folder or self.preferences.parent / "imports" / uuid4().hex
        self.link_status.config(text=f"Загружаем видео · {quality}…")
        self.set_busy(True, "Загружаем видео…")
        self.run(lambda: ("downloaded_source", download(url, quality, folder, sample)))

    def build_projects(self, page):
        self.projects = ProjectGallery(self, page)
        self.project_status = self.projects.status

    def project_path(self, identifier):
        return self.preferences.parent / "projects" / (identifier + ".json")

    def next_project_name(self):
        numbers = []
        for path in self.project_path("").parent.glob("*.json"):
            try:
                name = read_project(path).get("name", "")
                match = re.fullmatch(r"Проект #(\d{1,7})", name)
                if match:
                    numbers.append(int(match[1]))
            except (OSError, ValueError, TypeError):
                continue
        return f"Проект #{max(numbers, default=0) + 1}"

    def selected_project(self):
        return self.projects.current if not self.busy else None

    def refresh_project_actions(self):
        self.projects.refresh_actions()

    def list_projects(self):
        self.projects.reload()

    def rename_project(self, name):
        identifier = self.selected_project()
        if not identifier:
            return
        name = name.strip()
        if not 1 <= len(name) <= 100:
            raise ValueError("Введите название длиной от 1 до 100 символов.")
        path = self.project_path(identifier)
        try:
            state = read_project(path)
            if name == (state.get("name") or Path(state["source"]).stem):
                return
            state["name"] = name
            save_project(path, state)
        except OSError as exc:
            raise ValueError("Не удалось сохранить название проекта.") from exc
        if identifier == self.project_id:
            self.project_name = name
            self.source_title.config(text=name)
        self.list_projects()

    def delete_project(self):
        identifier = self.selected_project()
        if not identifier:
            return
        name = self.projects.record().name
        if not self.confirm("Удалить проект", f"Удалить «{name}»?\n\n"
                            "Исходное видео, реклама и готовые ролики останутся на диске.",
                            "Удалить", danger=True):
            return
        try:
            self.project_path(identifier).unlink()
        except OSError:
            messagebox.showerror("Кадр", "Не удалось удалить проект.", parent=self.root)
            return
        if identifier == self.project_id:
            self.project_id = None
            self.project_name = ""
            self.saved_clips.clear()
            self.recent_clips.clear()
            self.source = self.ad = self.lower = None
            self.sync_lower()
            self.overrides.clear()
            self.excluded.clear()
            self.source_title.config(text="Исходное видео")
            self.source_label.config(text="Выберите MP4")
            self.ad_label.config(text="Выберите ролик или баннер")
            self.output = self.result = None
            self.folder_label.config(text="Рядом с исходным видео")
            self.open_output.pack_forget()
            self.status.config(text="Выберите видео для начала")
            self.update_plan()
        self.list_projects()


    def persist(self, explicit=False):
        if not self.source or not self.project_id or not self.length:
            return
        path = self.project_path(self.project_id)
        ad_index = self.insertion_index if self.has_ad(self.insertion_index) else next(iter(self.ad_offsets), None)
        state = dict(version=1, name=self.project_name, source=str(self.source.path),
                     source_cut=self.source.excluded_range,
                     lower_path=str(self.lower.media.path) if self.lower else None,
                     lower_settings=dict(start=self.lower.start, end=self.lower.end, gain=self.lower.gain,
                                         picture=asdict(self.lower.picture), fill=self.lower.fill,
                                         rate=self.lower.rate) if self.lower else None,
                     length=self.length_input.get(), excluded=sorted(self.excluded), ad_clip=ad_index,
                     ad_placements=self.ad_offsets, ad_all_offset=self.ad_all_offset,
                     ad=str(self.ad.path) if self.ad else None, ad_bounds=self.ad_bounds, ad_kind=self.ad_kind,
                     ad_options=self.ad_options(),
                     banner={**{key: variable.get() for key, variable in self.banner_vars.items()},
                             "box": self.banner_box, "position": "Сверху" if self.banner_top else "Снизу"},
                     point=timestamp(self.raw_ad_offset(ad_index) or 0),
                     clip=self.insertion_index, bounds=self.overrides, gains=self.gains,
                     export_layout=self.export_layout, export_quality=self.export_quality,
                     export_resolution=self.export_resolution, export_rate=self.export_rate,
                     export_container=self.export_container, picture=asdict(self.picture),
                     output=str(self.output) if self.output else None,
                     exports=[clip.state() for clip in self.saved_clips],
                     publication=self.project_publication_state())
        try:
            save_project(path, state)
        except OSError:
            logging.exception("Could not save project")
            self.status.config(text="Не удалось сохранить проект.")
            return False
        else:
            if explicit:
                self.status.config(text="Проект сохранён.")
            return True

    def open_project(self):
        identifier = self.selected_project()
        if not identifier:
            return
        try:
            state = read_project(self.project_path(identifier))
            relinked = False
            for key, label in (("source", "исходное видео"), ("ad", "реклама"), ("lower_path", "второе видео")):
                if not state.get(key):
                    continue
                old = Path(state[key])
                if old.is_file():
                    continue
                if not self.confirm("Файл перемещён", f"Не найдено: {label}.\n{old.name}\n\n"
                                    "Укажите файл в новом месте.", "Выбрать файл…"):
                    return
                find_types = self.banner_filetypes() if key == "ad" and state.get("ad_kind") == "banner" else (("Видео MP4", "*.mp4"),)
                replacement = filedialog.askopenfilename(parent=self.root, title=f"Найдите файл · {label}",
                                                         filetypes=find_types)
                if not replacement:
                    return
                state[key] = replacement
                relinked = True
        except (OSError, ValueError, TypeError):
            messagebox.showerror("Кадр", "Не удалось прочитать проект.", parent=self.root)
            return
        self.set_busy(True, "Открываем проект…")
        self.project_status.config(text="Открываем проект…")

        def read():
            try:
                source = inspect(Path(state["source"]))
                inspect_ad = self.inspect_local_banner if state.get("ad_kind") == "banner" else inspect
                ad = inspect_ad(Path(state["ad"])) if state.get("ad") else None
                lower = inspect(Path(state["lower_path"])) if state.get("lower_path") else None
                return "project", (identifier, state, source, ad, relinked, lower)
            except (OSError, subprocess.SubprocessError, KeyError, TypeError) as exc:
                raise ValueError("Не удалось открыть видео проекта. Проверьте, что файлы доступны.") from exc

        self.run(read)

    def set_video_label(self, label, data, ad=False):
        name = data.path.name
        limit = 43 if ad else 63
        if len(name) > limit:
            name = name[:limit - 9] + "…" + name[-8:]
        sep = "\n" if ad else "  ·  "
        length = "Баннер" if ad and self.ad_kind == "banner" else timestamp(data.seconds)
        fps = f"  ·  {float(data.fps):.5g} FPS" if ad and self.ad_kind == "video" else ""
        label.config(text=f"{name}{sep}{length}  ·  {data.width} × {data.height}{fps}")

    def restore_project(self, bundle):
        self.project_id, state, self.source, self.ad, relinked, *extra = bundle
        self.lower = None
        if extra and extra[0]:
            media = extra[0]
            saved = state.get("lower_settings") or {}
            start, end = saved.get("start", 0), saved.get("end", media.seconds)
            if not (isinstance(start, (int, float)) and isinstance(end, (int, float))
                    and 0 <= start < end <= media.seconds):
                start, end = 0, media.seconds
            gain, rate = saved.get("gain", 100), saved.get("rate")
            self.lower = LowerVideo(media, start, end, max(0, min(100, gain)) if isinstance(gain, int) else 100,
                                    Picture.from_settings(saved.get("picture")), saved.get("fill", True) is True,
                                    rate if isinstance(rate, str) and rate in EXPORT_RATES else "Как в видео")
        self.sync_lower()
        try:
            self.source = self.source.with_excluded_range(state.get("source_cut"))
        except (TypeError, ValueError):
            logging.warning("Could not restore the excluded source interval")
        self.saved_clips = SavedClip.read(state)
        self.restore_publication_defaults(state.get("publication"))
        self.recent_clips = []
        self.project_name = state.get("name") or self.source.path.stem
        self.source_title.config(text=self.project_name)
        self.insertion_index = max(0, int(state.get("clip", 0)))
        self.restore_ad_placements(state)
        self.ad_kind = "banner" if state.get("ad_kind") == "banner" and self.ad else "video"
        self.ad_bounds = None
        self.set_ad_options(state.get("ad_options"))
        self.set_banner_values(state.get("banner"))
        saved_ad = state.get("ad_bounds")
        if self.ad and isinstance(saved_ad, (list, tuple)) and len(saved_ad) == 2:
            start, end = saved_ad
            if all(isinstance(value, (int, float)) for value in (start, end)) and 0 <= start < end <= self.ad.seconds:
                self.ad_bounds = (start, end)
        self.excluded = {int(index) for index in state.get("excluded", [])}
        self.output = Path(state["output"]) if state.get("output") else None
        self.source_label.config(text="")
        self.set_video_label(self.source_label, self.source)
        if self.ad:
            self.set_video_label(self.ad_label, self.ad, True)
        else:
            self.ad_label.config(text="Выберите ролик или баннер")
        self.folder_label.config(text=str(self.output)[-50:] if self.output else "Рядом с исходным видео")
        self.plan_length = None
        self.gains = tuple(state.get("gains", (100, 100)))
        self.export_layout = state.get("export_layout", EXPORT_FORMATS[0])
        if self.export_layout not in EXPORT_FORMATS:
            self.export_layout = EXPORT_FORMATS[0]
        self.export_quality = state.get("export_quality", "Стандартное")
        if not isinstance(self.export_quality, str) or self.export_quality not in EXPORT_QUALITIES:
            self.export_quality = "Стандартное"
        size = state.get("export_resolution")
        rate = state.get("export_rate")
        self.export_resolution = size if isinstance(size, str) and size in EXPORT_SIZES else "Авто"
        self.export_rate = rate if isinstance(rate, str) and rate in EXPORT_RATES else "Как в видео"
        container = state.get("export_container")
        self.export_container = container if container in EXPORT_CONTAINERS else "MP4"
        self.picture = Picture.from_settings(state.get("picture"))
        self.sync_picture()
        self.overrides = {int(key): (start, end)
                          for key, (start, end) in state.get("bounds", {}).items()
                          if 0 <= start < end <= self.source.seconds}
        self.result = None
        self.open_output.pack_forget()
        self.length_input.set(state.get("length", self.read_default()))
        self.ad_scope.set(AD_SCOPES[self.ad_all_offset is not None])
        self.set_busy(False, "Проект открыт")
        self.show_edit_panel()
        self.show_page("editor")
        if self.ad_kind == "banner" and self.trim:
            self.trim.show_banner_sample()
        if relinked:
            self.persist()
            self.status.config(text="Пути к файлам обновлены.")

    def preview(self):
        if self.trim and not self.busy:
            self.trim.toggle_play()

    def inspect_local_banner(self, path):
        return inspect_banner(path, self.preferences.parent / "banner-cache")

    @staticmethod
    def banner_filetypes():
        return (("Баннеры", " ".join("*" + suffix for suffix in BANNER_EXTENSIONS)),)

    def choose(self, kind, placement=None):
        banner = kind == "banner"
        name = filedialog.askopenfilename(parent=self.root,
                                          title="Выберите баннер" if banner else "Выберите видео MP4",
                                          filetypes=self.banner_filetypes() if banner else (("Видео MP4", "*.mp4"),))
        if not name:
            return
        self.import_status.config(text="Проверяем видео…")
        if self.nav["projects"].selected:
            self.project_status.config(text="Проверяем видео…")
        self.set_busy(True, "Проверяем видео…")
        def read():
            video = (self.inspect_local_banner if banner else inspect)(Path(name))
            return (kind, (video, placement)) if kind in {"ad", "banner"} else (kind, video)

        self.run(read)

    def choose_folder(self):
        name = filedialog.askdirectory(parent=self.root, title="Папка для экспорта")
        if name:
            self.output = Path(name)
            display = str(self.output)
            if len(display) > 50:
                display = display[:16] + "…" + display[-30:]
            self.folder_label.config(text=display)
            self.persist()

    def clear_ad(self, *, update=True):
        self.ad = None
        self.ad_offsets.clear()
        self.ad_all_offset = None
        self.ad_kind = "video"
        self.ad_bounds = None
        self.set_ad_options()
        self.ad_scope.set(AD_SCOPES[0])
        self.ad_label.config(text="Выберите ролик или баннер")
        if not update:
            return
        self.refresh()
        if self.trim:
            self.trim.request_frame()
        if not self.busy:
            self.persist()

    def remove_ad_here(self):
        if self.busy or not self.has_ad(self.insertion_index):
            return
        if self.ad_all_offset is not None or len(self.ad_offsets) == 1:
            self.clear_ad()
            return
        self.ad_offsets.pop(self.insertion_index)
        self.refresh()
        if self.trim:
            self.trim.request_frame()
        self.persist()

    def reset_edits(self):
        if self.busy or not self.source:
            return
        if not self.confirm(
            "Сбросить правки", "Вернуть исходный кадр и звук, убрать обрезку, рекламу и второе видео?\n"
            "Сохранённые ролики останутся в проекте.", "Сбросить", danger=True
        ):
            return
        if self.trim:
            self.trim.close()
            self.trim = None
        self.lower = None
        self.sync_lower()
        self.source = self.source.with_excluded_range(None)
        self.set_video_label(self.source_label, self.source)
        self.overrides.clear()
        self.excluded.clear()
        self.gains = (100, 100)
        self.insertion_index = 0
        self.picture = Picture()
        self.sync_picture()
        self.export_container, self.export_layout = "MP4", EXPORT_FORMATS[0]
        self.export_quality, self.export_resolution, self.export_rate = "Стандартное", "Авто", "Как в видео"
        self.export_variables["scope"].set("")
        self.sync_project_units()
        self.length_status.config(text="")
        self.clear_ad(update=False)
        self.set_banner_values(None)
        self.update_plan()
        self.show_edit_panel()
        self.status.config(text="Восстановлены исходные настройки")

    def set_source_cut(self, interval):
        if self.busy or not self.source:
            return False
        source = self.source.with_excluded_range(interval)
        if source == self.source:
            return False
        if self.length and clip_count(source, self.length) > 5000:
            raise ValueError("Увеличьте длину фрагмента. Максимум 5 000 роликов.")
        if (self.overrides or self.excluded) and not self.confirm(
                "Пересчитать нарезку", "Ручные границы и пропуски отдельных фрагментов будут сброшены.",
                "Пересчитать"):
            return False
        self.source = source
        self.overrides.clear()
        self.excluded.clear()
        self.set_video_label(self.source_label, source)
        self.update_plan()
        if self.export_tab.selected:
            self.request_settings_preview()
        self.status.config(text=(f"Длина после вырезания · {timestamp(source.seconds)}" if source.excluded_range
                                 else f"Полный исходник восстановлен · {timestamp(source.seconds)}"))
        return True

    def update_plan(self):
        self.length = 0
        self.clip_picker.set("")
        self.clip_picker.configure(values=())
        if self.source:
            try:
                length = parse_time(self.length_input.get())
                if length < 1:
                    raise ValueError("Минимальная длина фрагмента — 1 секунда.")
                count = clip_count(self.source, length)
                if not 1 <= count <= 5000:
                    raise ValueError("Увеличьте длину фрагмента. Максимум 5 000 роликов.")
            except ValueError as error:
                self.refresh(str(error))
                return
            if self.plan_length is not None and self.plan_length != length:
                self.overrides.clear()
                self.excluded.clear()
            self.excluded.intersection_update(range(count))
            self.plan_length = self.length = length
            options = []
            for index in range(count):
                start, end = self.bounds(index)
                status = " · пропуск" if index in self.excluded else ""
                options.append(f"Фрагмент №{index + 1} · {timestamp(start)}–{timestamp(end)}{status}")
            self.insertion_index = min(self.insertion_index, count - 1)
            self.clip_picker.configure(values=options)
            self.clip_picker.current(self.insertion_index)
            self.sync_project_units()
        self.refresh()
        if not self.busy:
            self.persist()

    def select_clip(self, _event):
        selected = self.clip_picker.current()
        if selected >= 0 and not self.busy:
            self.insertion_index = selected
            self.refresh()
            self.persist()

    def bounds(self, index):
        return self.overrides.get(index, clip_bounds(self.source, self.length, index))

    parse_trim_time = staticmethod(parse_time)

    def refresh_trim(self, valid):
        if not self.nav["editor"].selected or not self.montage_tab.selected:
            return
        if self.trim and (not valid or self.trim.media != self.source or
                          self.trim.project_id != self.project_id or self.trim.plan_length != self.length or
                          self.trim.index != self.insertion_index):
            self.trim.close()
            self.trim = None
        if valid and not self.busy and self.trim is None:
            self.trim = TrimPanel(self, self.trim_host)
        if self.trim:
            self.trim.refresh_controls()

    def toggle_clip(self):
        if self.busy or not self.length:
            return
        index = self.insertion_index
        if index in self.excluded:
            self.excluded.remove(index)
        else:
            self.excluded.add(index)
        self.update_plan()

    def place_ad(self, index, offset):
        if self.busy or not self.length:
            return
        if not self.ad:
            self.choose("ad", (index, offset))
            return
        self.assign_ad_offset(index, offset)
        self.refresh()
        self.persist()
        if self.ad_kind == "banner" and self.trim:
            self.trim.show_banner_sample()

    def insertion(self, index=None):
        index = self.insertion_index if index is None else index
        if not self.has_ad(index):
            return None
        start, end = self.bounds(index)
        duration = end - start
        frame = min(duration, 1 / float(self.source.fps))
        requested = self.raw_ad_offset(index)
        last = max(0, duration - frame) if self.ad_kind == "banner" or not self.ad_pause.get() else duration
        if self.ad_all_offset is not None and requested > last + .0005:
            return index, 0
        offset = min(requested, last)
        if offset < frame - .0005:
            offset = 0
        elif last == duration and duration - offset < frame - .0005:
            offset = duration
        return index, offset

    def refresh(self, error=None):
        valid = bool(self.source and self.length)
        count = self.export_count() if valid else 0
        excluded = valid and self.insertion_index in self.excluded
        self.count_label.config(text=str(count))
        hint = "Список появится после выбора видео."
        ad_error = None
        if self.source:
            hint = "Укажите длительность нарезки."
            if valid:
                hint = "Потяните края верхней ленты, чтобы обрезать выбранный фрагмент."
                if excluded:
                    hint = "Выбранный фрагмент исключён из экспорта."
                insertion = self.insertion()
                if insertion and not excluded:
                    try:
                        index, offset = insertion
                        start, end = self.bounds(index)
                        banner = self.banner_plan(insertion)
                        if banner:
                            take = min(end - start - offset, banner.duration)
                            hint = f"Баннер в №{index + 1} · фактический показ {timestamp(take)}"
                        else:
                            total = end - start
                            take = self.ad_duration() if self.ad_pause.get() else min(self.ad_duration(), total-offset)
                            if self.ad_pause.get():
                                total += take
                            hint = (f"Реклама в №{index + 1} · показ {timestamp(take)}"
                                    f" · итог {timestamp(total)}")
                    except ValueError as exc:
                        ad_error = f"Реклама в №{self.insertion_index + 1}. {exc}"
        error = error or ad_error
        self.hint.config(text=error or hint, fg=self.color(ERROR if error else MUTED))
        self.refresh_trim(valid)
        self.refresh_export_panel(valid and count and not error and not self.busy)
        if self.ready_tab.selected:
            self.ready.reload()
        for widget in self.picture_inputs:
            widget.state(["!disabled" if valid and not self.busy else "disabled"])
        self.clip_toggle.text = "Вернуть" if excluded else "Исключить"
        self.clip_toggle.state(["!disabled" if valid and not self.busy else "disabled"])
        multiple = valid and clip_count(self.source, self.length) > 1
        if multiple:
            self.clip_picker.pack(fill="x", pady=(5, 0), before=self.hint)
            self.clip_picker.state(["disabled" if self.busy else "!disabled"])
        else:
            self.clip_picker.pack_forget()
        if multiple or excluded:
            self.clip_toggle.pack(side="right", padx=8)
        else:
            self.clip_toggle.pack_forget()
        for widget in (self.pick_video_ad, self.pick_banner):
            widget.state(["!disabled" if valid and not self.busy else "disabled"])
        self.ad_scope_picker.state(["!disabled" if valid and not self.busy else "disabled"])
        all_clips = self.ad_all_offset is not None
        if all_clips:
            note = "Одна позиция для всех нарезок. Если время не помещается, вставка начнётся с начала."
        elif self.ad and not self.has_ad(self.insertion_index):
            note = "Нажмите «Добавить рекламу сюда» под текущим фрагментом. Другие вставки сохранятся."
        else:
            note = "Файл и настройки общие. Позицию можно менять отдельно для каждого фрагмента."
        self.ad_scope_note.config(text=note)
        self.ad_tab.state(["disabled" if self.busy else "!disabled"])
        is_banner = bool(self.ad and self.ad_kind == "banner")
        if self.ad_bounds:
            self.reset_ad_trim.pack(anchor="w", pady=(5, 0))
        else:
            self.reset_ad_trim.pack_forget()
        if is_banner:
            self.banner_form.pack(fill="x")
        else:
            self.banner_form.pack_forget()
        self.reset_ad_trim.state(["disabled" if self.busy else "!disabled"])
        self.remove_ad.text = "Убрать всё" if all_clips else "Убрать здесь"
        self.remove_ad.state(["!disabled" if self.has_ad(self.insertion_index) and not self.busy else "disabled"])
        self.remove_ad.redraw()
        if self.ad:
            before = self.banner_form if is_banner else self.ad_video_form if self.ad_video_form.winfo_manager() else None
            self.check_ad.pack(anchor="w", pady=(6, 0), before=before)
            self.check_ad.state(["!disabled" if not self.busy and not error and
                                 self.has_ad(self.insertion_index) else "disabled"])
        else:
            self.check_ad.pack_forget()
        if self.ad and not is_banner:
            self.ad_video_form.pack(fill="x", pady=(7, 0))
        else:
            self.ad_video_form.pack_forget()

    def export_count(self):
        return clip_count(self.source, self.length) - len(self.excluded)

    def set_busy(self, busy, status):
        self.busy = busy
        self.status.config(text=status)
        for control in self.controls:
            control.state(["disabled" if busy else "!disabled"])
        self.refresh()
        self.refresh_project_actions()
        self.refresh_link()

    def run(self, work):
        def worker():
            try:
                self.events.put(work())
            except ExportCancelled:
                self.events.put(("cancelled", None))
            except Exception as error:
                logging.exception("Task failed")
                self.events.put(("error", str(error) if isinstance(error, ValueError) else
                                 "Не удалось выполнить операцию. Проверьте файл, папку "
                                 "и свободное место на диске."))
        threading.Thread(target=worker, daemon=True).start()

    def reset_ad_bounds(self):
        if self.ad and not self.busy:
            self.ad_bounds = None
            self.persist()
            self.refresh()
            if self.trim and self.ad_kind == "banner":
                self.trim.show_banner_sample()

    def ad_duration(self):
        if not self.ad:
            return 0
        start, end = self.ad_bounds or (0, self.ad.seconds)
        return end - start

    def build_project_settings(self, page):
        self.export_panel = self.card(page)
        self.export_panel.pack(side="left", fill="both", expand=True, padx=(0, 10))
        self.build_export_panel()
        settings = self.card(page)
        settings.pack(side="left", fill="both", expand=True)
        info, self.project_settings_canvas, finish_scroll = scroll_panel(settings)
        self.label(info, "Нарезка проекта", 16, WHITE, True).pack(fill="x")
        self.plan_summary = self.label(info, "", wraplength=240)
        self.plan_summary.pack(fill="x", pady=(4, 7))
        self.label(info, "Длина фрагмента", color=WHITE).pack(fill="x")
        row = tk.Frame(info, bg=self.color(PANEL))
        row.pack(fill="x", pady=(3, 0))
        self.project_units = tuple(tk.StringVar() for _ in range(3))
        self.sync_project_units()
        self.build_duration_inputs(row, self.project_units, self.apply_project_length)
        self.apply_length = self.button(row, "Применить", self.apply_project_length, False)
        self.apply_length.pack(side="left", anchor="s")
        self.length_status = self.label(info, "", wraplength=240, color=ERROR)
        self.length_status.pack(fill="x")
        self.divider(info)
        self.label(info, "Публикация", 16, WHITE, True).pack(fill="x", pady=(0, 5))
        self.project_mode = tk.StringVar(value=AUTO_OFF)
        self.project_active_mode = AUTO_OFF
        self.project_profiles = {}
        self.project_delivery = tk.StringVar(value=AUTO)
        self.label(info, "Площадка для публикации при сохранении").pack(fill="x")
        selector = ttk.Combobox(info, state="readonly", textvariable=self.project_mode,
                                values=(AUTO_OFF, *PUBLISH_MODES), width=17)
        selector.pack(fill="x", pady=(3, 5))
        selector.bind("<<ComboboxSelected>>", lambda _: self.change_project_mode())
        self.controls.append(selector)
        self.project_description = tk.StringVar()
        self.project_audience = tk.StringVar()
        self.label(info, "Описание / хэштеги").pack(fill="x", pady=(2, 0))
        description = ttk.Entry(info, textvariable=self.project_description, width=20)
        description.pack(fill="x", pady=(3, 5))
        description.bind("<FocusOut>", lambda _: self.persist())
        self.audience_row = tk.Frame(info, bg=self.color(PANEL))
        self.label(self.audience_row, "Аудитория YouTube · для детей?").pack(fill="x")
        audience = ttk.Combobox(self.audience_row, state="readonly", textvariable=self.project_audience,
                                 values=("Да", "Нет"), width=17)
        audience.pack(fill="x", pady=(3, 5))
        audience.bind("<<ComboboxSelected>>", lambda _: self.persist())
        self.project_visibility = tk.StringVar(value="Приватный")
        self.project_synthetic = tk.BooleanVar()
        self.controls.extend((description, audience))
        self.auto_options = tk.Frame(info, bg=self.color(PANEL))
        delivery = ttk.Combobox(self.auto_options, textvariable=self.project_delivery, state="readonly",
                                values=(AUTO, DELAYED))
        delivery.pack(fill="x", pady=(0, 6))
        delivery.bind("<<ComboboxSelected>>", self.change_publication_delivery)
        self.controls.append(delivery)
        row = tk.Frame(self.auto_options, bg=self.color(PANEL))
        row.pack(fill="x")
        self.label(row, "Доступ").pack(side="left")
        access = self.project_access = ttk.Combobox(row, textvariable=self.project_visibility,
                                                    width=12, state="readonly")
        access.pack(side="left", padx=6)
        access.bind("<<ComboboxSelected>>", lambda _: self.persist())
        synthetic = ttk.Checkbutton(self.auto_options, text="Изменённый или ИИ-контент",
                                    variable=self.project_synthetic, command=self.persist)
        synthetic.pack(anchor="w")
        self.project_auto_note = self.label(self.auto_options, "", wraplength=290)
        self.project_auto_note.pack(fill="x", pady=(5, 0))
        self.controls.extend((access, synthetic))
        self.restore_publication_defaults(None)
        finish_scroll()

    def change_project_mode(self):
        mode = self.project_mode.get()
        if mode != self.project_active_mode:
            self.project_publication_state()
            self.load_project_mode(mode)
            self.auto_ready_offer = (self.project_id, mode) if mode != AUTO_OFF else None
        self.persist()

    def publication_defaults(self):
        return {"description": self.project_description.get(), "audience": self.project_audience.get()}

    def ready_publish_defaults(self):
        options = self.publication_defaults()
        if self.project_active_mode != AUTO_OFF:
            options.update(mode=self.project_active_mode, visibility=self.project_visibility.get(),
                           synthetic=self.project_synthetic.get())
        return options

    def publication_values(self):
        return {**self.publisher.preset(self.project_active_mode), **self.ready_publish_defaults()}

    def project_publication_state(self):
        self.project_profiles[self.project_active_mode] = dict(self.publication_defaults(),
            visibility=self.project_visibility.get(), synthetic=self.project_synthetic.get())
        return dict(mode=self.project_active_mode, profiles=self.project_profiles, delivery=self.project_delivery.get())

    def restore_publication_defaults(self, state):
        values = state if isinstance(state, dict) else {}
        mode = values.get("mode", "YouTube" if values.get("auto") is True else AUTO_OFF)
        if mode not in (AUTO_OFF, *PUBLISH_MODES):
            mode = AUTO_OFF
        profiles = values.get("profiles")
        self.project_profiles = (profiles.copy() if isinstance(profiles, dict) else
                                 {mode: values} if values else {})
        self.project_delivery.set(DELAYED if values.get("delivery") == DELAYED else AUTO)
        self.load_project_mode(mode)

    def load_project_mode(self, mode):
        self.project_active_mode = mode
        self.project_mode.set(mode)
        defaults = self.publisher.preset(mode)
        overrides = self.project_profiles.get(mode)
        values = {**defaults, **overrides} if isinstance(overrides, dict) else defaults
        self.project_description.set(str(values.get("description", "")))
        self.project_audience.set(values.get("audience") if values.get("audience") in ("Да", "Нет")
                                  else "")
        options = privacy_options(mode)
        self.project_access.configure(values=tuple(options))
        visibility = values.get("visibility")
        self.project_visibility.set(visibility if isinstance(visibility, str) and visibility in options else next(iter(options)))
        self.project_synthetic.set(values.get("synthetic") is True)
        self.audience_row.pack_forget()
        self.auto_options.pack_forget()
        if mode != "TikTok":
            self.audience_row.pack(fill="x")
        if mode != AUTO_OFF:
            self.auto_options.pack(fill="x", pady=(3, 0))
            self.update_publication_timing(defaults)

    def update_publication_timing(self, defaults):
        note = ("Дата и время каждого ролика по Москве выбираются перед сохранением."
                if self.project_delivery.get() == DELAYED else
                f"Первый ролик через {defaults['first']} мин · интервал {defaults['interval']} мин.")
        if self.project_active_mode in ("YouTube", SHORTS):
            note += "\nПубликация через YouTube Data API."
        if self.project_active_mode == SHORTS:
            note += "\nКадр 9:16 или 1:1, до 3 минут с рекламой."
        self.project_auto_note.config(text=note)

    def change_publication_delivery(self, _event=None):
        self.update_publication_timing(self.publisher.preset(self.project_active_mode))
        if self.project_delivery.get() == AUTO and self.project_active_mode != AUTO_OFF:
            self.auto_ready_offer = self.project_id, self.project_active_mode
        self.persist()

    def build_duration_inputs(self, parent, variables, apply):
        for text, variable in zip(("Часы", "Минуты", "Секунды"), variables):
            cell = tk.Frame(parent, bg=self.color(PANEL))
            cell.pack(side="left", padx=(0, 5))
            self.label(cell, text, 9).pack(anchor="w")
            entry = ttk.Entry(cell, textvariable=variable, width=6)
            entry.pack()
            entry.bind("<Return>", lambda _: apply())
            self.controls.append(entry)

    def sync_project_units(self):
        try:
            seconds = parse_time(self.length_input.get())
        except ValueError:
            seconds = 0
        self.write_duration_units(self.project_units, seconds)

    @staticmethod
    def write_duration_units(variables, seconds):
        hours, remaining = divmod(int(seconds), 3600)
        minutes, whole = divmod(remaining, 60)
        fraction = f"{seconds % 1:.3f}"[1:].rstrip("0").rstrip(".")
        for variable, value in zip(variables, (str(hours), f"{minutes:02}", f"{whole:02}{fraction}")):
            variable.set(value)

    @staticmethod
    def read_duration_units(variables):
        hours, minutes, seconds = (item.get().strip().replace(",", ".") or "0" for item in variables)
        if (not re.fullmatch(r"\d{1,4}", hours) or not re.fullmatch(r"[0-5]?\d", minutes)
                or not re.fullmatch(r"[0-5]?\d(\.\d{1,3})?", seconds)):
            raise ValueError("Введите часы и значения минут и секунд от 0 до 59.")
        return round(int(hours) * 3600 + int(minutes) * 60 + float(seconds), 3)

    def apply_project_length(self):
        if self.busy or not self.source:
            return False
        try:
            length = self.read_duration_units(self.project_units)
            if length < 1 or clip_count(self.source, length) > 5000:
                raise ValueError("Минимум 1 секунда и максимум 5 000 фрагментов.")
        except ValueError as error:
            self.length_status.config(text=str(error))
            return False
        self.length_status.config(text="")
        if length == self.length:
            return True
        ad_offsets = {}
        if self.ad and self.length:
            total = clip_count(self.source, self.length)
            for index in sorted(self.ad_offsets):
                if index >= total:
                    continue
                start, end = self.bounds(index)
                position = start + min(self.ad_offsets[index], end - start)
                target = min(clip_count(self.source, length) - 1, int(position // length))
                next_start, _ = clip_bounds(self.source, length, target)
                ad_offsets.setdefault(target, max(0, position - next_start))
        note = []
        if self.overrides or self.excluded:
            note.append("Изменение длины сбросит ручные границы и исключения фрагментов.")
        if len(ad_offsets) < len(self.ad_offsets):
            note.append("Некоторые выбранные вставки объединятся или выйдут за пределы новой нарезки.")
        if note and not self.confirm("Пересчитать фрагменты", "\n".join(note), "Пересчитать"):
            return False
        self.ad_offsets = ad_offsets
        self.length_input.set(timestamp(length))
        if self.export_tab.selected:
            self.request_settings_preview()
        return True

    def build_export_panel(self):
        panel = self.export_panel
        self.export_save = self.button(panel, "Нарезать и сохранить", self.export_selected, False,
                                       primary=True, icon="save")
        self.export_save.pack(side="bottom", fill="x", pady=(6, 0))
        self.label(panel, "Сохранение", 16, WHITE, True).pack(fill="x", pady=(0, 5))
        self.settings_screen = tk.Canvas(panel, height=102, bg=self.color("#161e2e"), highlightthickness=0)
        self.settings_screen.pack(fill="x", pady=(0, 6))
        self.settings_screen.bind("<Configure>", lambda _: self.draw_settings_preview())
        grid = tk.Frame(panel, bg=self.color(PANEL))
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        self.export_variables, self.export_pickers = {}, {}
        self.export_recommendations = {}
        for index, (name, title, options) in enumerate((
            ("scope", "Ролики", ()),
            ("container", "Файл", EXPORT_CONTAINERS),
            ("layout", "Пропорции", EXPORT_FORMATS),
            ("resolution", "Разрешение", tuple(EXPORT_SIZES)),
            ("rate", "Частота", tuple(EXPORT_RATES)),
            ("quality", "Качество", tuple(EXPORT_QUALITIES)),
        )):
            variable = self.export_variables[name] = tk.StringVar()
            self.label(grid, title, color=WHITE).grid(row=index, column=0, sticky="w", padx=(0, 6))
            picker = ttk.Combobox(grid, textvariable=variable, values=options, state="readonly", width=12,
                                  style="Export.TCombobox")
            self.export_pickers[name] = picker
            picker.grid(row=index, column=1, sticky="ew", pady=2)
            picker.bind("<<ComboboxSelected>>", lambda _: self.apply_export_options())
            self.controls.append(picker)
            if name == "scope":
                self.export_scope = picker
        self.export_info = self.label(panel, "", wraplength=275)
        self.export_info.pack(fill="x", pady=(3, 5))
        self.button(panel, "Папка экспорта…", self.choose_folder).pack(anchor="w")
        self.folder_label = self.label(panel, "Рядом с исходным видео", wraplength=280)
        self.folder_label.pack(fill="x", pady=(3, 0))

    def inspector_page(self, panel, selected):
        self.inspector_motion.show(panel)
        for tab in (self.edit_tab, self.ad_tab):
            tab.selected = tab is selected
            tab.redraw()

    def show_edit_panel(self):
        self.show_editor_section(self.montage_page, self.montage_tab)
        self.show_picture_panel()

    def show_picture_panel(self):
        self.inspector_page(self.edit_panel, self.edit_tab)

    def show_ad_panel(self):
        if not self.busy:
            self.show_editor_section(self.montage_page, self.montage_tab)
            self.inspector_page(self.ad_panel, self.ad_tab)

    def show_export_panel(self):
        self.show_editor_section(self.export_page, self.export_tab)
        self.update_publication_timing(self.publisher.preset(self.project_active_mode))
        self.request_settings_preview()

    def show_ready_panel(self):
        self.show_editor_section(self.ready_page, self.ready_tab)
        self.publisher.ensure()
        self.ready.reload()
        offer = self.project_id, self.project_active_mode
        if (self.auto_ready_offer == offer and self.project_delivery.get() == AUTO and self.auto_ready_clips()
                and not self.busy):
            self.auto_ready_offer = None
            self.root.after_idle(lambda: self.queue_existing_clips() if (
                self.nav["editor"].selected and self.ready_tab.selected and
                offer == (self.project_id, self.project_active_mode)) else None)

    def auto_ready_clips(self):
        mode = self.project_active_mode
        if mode == AUTO_OFF:
            return ()
        platform = "tiktok" if mode == "TikTok" else "youtube"
        store = self.publisher.store
        queued = {job.get("path", "").casefold() for job in store.jobs
                  if job.get("platform", "youtube") == platform} if store else set()
        return tuple(clip for clip in self.saved_clips if str(clip.path).casefold() not in queued
                     and self.publisher.supports(clip.path) and clip.path.is_file())

    def queue_existing_clips(self):
        if self.busy or not (clips := self.auto_ready_clips()):
            return
        mode, name, project = self.project_active_mode, self.project_name, self.project_id
        values = self.publication_values()
        self.auto_ready_offer = None

        def schedule(times=None):
            if project != self.project_id or self.busy:
                raise ValueError("Откройте расписание для текущего проекта заново.")
            template = self.publisher.prepare_auto(mode, values, len(clips))
            if template is None:
                return False
            self.set_busy(True, "Готовим ролики к публикации…")

            def gather():
                formats = None
                error = ""
                try:
                    if mode != "TikTok":
                        formats = check_youtube_format((clip.path for clip in clips), shorts=mode == SHORTS)
                except ValueError as exc:
                    error = str(exc)
                return "auto_ready", (clips, name, template, times, formats, error)

            self.run(gather)
            self.show_page("editor")
            return True

        if self.project_delivery.get() == DELAYED:
            self.publisher.schedule_form([clip.title for clip in clips],
                self.publisher.planned_times(len(clips), values["first"], values["interval"]),
                lambda times: schedule(dict(zip((clip.number for clip in clips), times))),
                lambda: self.show_page("editor"))
        else:
            try:
                schedule()
            except (OSError, ValueError) as error:
                self.status.config(text=str(error))

    def queue_saved_clips(self, clips, name, template, timings, formats, error):
        try:
            if error:
                raise ValueError(error)
            store = self.publisher.store
            has_work = bool(store.armed or store.active)
            added = self.publisher.queue_auto(clips, name, template, timings, formats)
        except (OSError, ValueError) as exc:
            return f"Ролики сохранены. Автопубликация не запущена: {exc}"
        if not added:
            return "Готовые ролики уже внесены в очередь."
        count = len(added)
        if store.state["paused"]:
            return f"Добавлено роликов: {count}. Очередь на паузе."
        if timings:
            return f"Запланировано по Москве: {count}."
        return (f"Добавлено в действующую очередь: {count}." if has_work else
                f"Роликов в очереди: {count}. Первая отправка через {template['first']} мин.")

    def show_editor_section(self, panel, selected):
        if selected is not self.montage_tab and self.trim:
            self.trim.close()
            self.trim = None
        if selected is not self.ready_tab:
            self.publisher.stop_preview()
        if selected not in (self.export_tab, self.lower_tab) and self.settings_preview_cancel:
            self.settings_preview_cancel.set()
        self.editor_motion.show(panel)
        for tab in (self.montage_tab, self.export_tab, self.lower_tab, self.ready_tab):
            tab.selected = tab is selected
            tab.redraw()
        if selected is self.montage_tab:
            self.refresh_trim(bool(self.source and self.length))

    def refresh_export_panel(self, enabled):
        self.edit_tab.state(["disabled" if self.busy else "!disabled"])
        self.export_save.state(["!disabled" if enabled else "disabled"])
        self.apply_length.state(["!disabled" if self.source and not self.busy else "disabled"])
        self.reset_button.state(["!disabled" if self.source and not self.busy else "disabled"])
        for button in (self.lower_pick, self.lower_ad_pick, self.lower_remove, self.lower_apply):
            allowed = self.source and not self.busy and (button in (self.lower_pick, self.lower_ad_pick) or self.lower)
            button.state(["!disabled" if allowed else "disabled"])
        count = self.export_count() if self.source and self.length else 0
        self.plan_summary.config(text=f"{timestamp(self.source.seconds)} · к нарезке: {count}"
                                 if self.source else "Загрузите исходное видео.")
        scopes = [f"Все включённые · {count}"]
        if count and self.insertion_index not in self.excluded:
            scopes.append(f"Только №{self.insertion_index + 1}")
        var = self.export_variables["scope"]
        selected = var.get().startswith("Только") and len(scopes) == 2
        self.export_scope.configure(values=scopes)
        var.set(scopes[-1] if selected else scopes[0])
        self.sync_export_values()
        self.describe_export()

    def sync_export_values(self):
        names = {"resolution": "Авто", "rate": "Как в видео"}
        self.export_recommendations = names.copy()
        if self.source:
            width, height = output_size(self.source, self.export_layout, picture=self.picture)
            self.export_recommendations["resolution"] = f"{width} × {height} (рекомендуется)"
            self.export_recommendations["rate"] = f"{float(self.source.fps):.5g} FPS (рекомендуется)"
        for key, options in (("resolution", EXPORT_SIZES), ("rate", EXPORT_RATES)):
            recommendation = self.export_recommendations[key]
            self.export_pickers[key].configure(values=(recommendation, *tuple(options)[1:]))
        values = dict(container=self.export_container, layout=self.export_layout, quality=self.export_quality,
                      resolution=self.export_resolution, rate=self.export_rate)
        for key, value in values.items():
            if key in names and value == names[key]:
                value = self.export_recommendations[key]
            self.export_variables[key].set(value)

    def describe_export(self):
        if not self.source:
            self.export_info.config(text="Загрузите видео для экспорта.")
            return
        self.export_info.config(text="VP9 / Opus" if self.export_container == "WebM" else "H.264 / AAC")

    def apply_export_options(self):
        self.export_container = self.export_variables["container"].get()
        self.export_layout = self.export_variables["layout"].get()
        self.export_resolution = self.export_variables["resolution"].get()
        if self.export_resolution == self.export_recommendations["resolution"]:
            self.export_resolution = "Авто"
        self.export_rate = self.export_variables["rate"].get()
        if self.export_rate == self.export_recommendations["rate"]:
            self.export_rate = "Как в видео"
        self.export_quality = self.export_variables["quality"].get()
        self.sync_export_values()
        if self.trim:
            self.trim.refresh_controls()
            self.trim.request_frame()
        if self.export_tab.selected:
            self.request_settings_preview()
        self.describe_export()
        self.persist()

    def draw_settings_preview(self):
        if not hasattr(self, "settings_screen"):
            return
        screen = self.lower_screen if self.lower_tab.selected else self.settings_screen
        screen.delete("all")
        x, y = screen.winfo_width()/2, screen.winfo_height()/2
        if self.settings_photo:
            screen.create_image(x, y, image=self.settings_photo)
        else:
            screen.create_text(x, y, text="Кадр экспорта", fill=self.color("#c9d5e7"))

    def request_settings_preview(self):
        if self.settings_preview_cancel:
            self.settings_preview_cancel.set()
        self.settings_photo = None
        self.draw_settings_preview()
        if not self.source or not self.length:
            return
        cancelled = self.settings_preview_cancel = threading.Event()
        video, layout, picture = self.source, self.export_layout, self.picture
        lower = self.lower_for_clip(self.insertion_index)
        start, _ = self.bounds(self.insertion_index)
        width, height = preview_size(video, layout, 252, 98, self.export_resolution, picture)

        def decode():
            try:
                png = preview_still(video, start, width, height, video, layout, None, picture, cancelled, lower=lower)
            except (ValueError, OSError, subprocess.SubprocessError):
                return
            if png and not cancelled.is_set():
                self.events.put(("settings_preview", (cancelled, png)))

        threading.Thread(target=decode, daemon=True).start()

    def export_selected(self):
        if not self.apply_project_length():
            return
        selected = self.insertion_index if self.export_variables["scope"].get().startswith("Только") else None
        if self.project_active_mode == AUTO_OFF or self.project_delivery.get() != DELAYED:
            self.start(selected)
            return
        indexes = [index + 1 for index in (range(clip_count(self.source, self.length)) if selected is None else (selected,))
                   if index not in self.excluded]
        if not indexes:
            return
        preset = self.publisher.preset(self.project_active_mode)
        project = self.project_id

        def start_scheduled(times):
            if self.project_id != project:
                raise ValueError("Откройте расписание для текущего проекта заново.")
            if not self.start(selected, dict(zip(indexes, times))):
                return False
            self.show_page("editor")
            return True

        self.publisher.schedule_form([f"Ролик {index:03}" for index in indexes],
                                     self.publisher.planned_times(len(indexes), max(5, preset["first"]), preset["interval"]),
                                     start_scheduled, lambda: self.show_page("editor"))

    def start(self, selected=None, timings=None):
        if self.busy or not self.length or not self.export_count() or selected in self.excluded:
            return
        try:
            candidates = (range(clip_count(self.source, self.length))
                          if selected is None or (self.lower and self.ad_kind != "banner") else (selected,))
            placements = dict(insertion for index in candidates
                              if index not in self.excluded and (insertion := self.insertion(index)))
            first_placement = (next(iter(placements.items()), None) if selected is None else
                               (selected, placements[selected]) if selected in placements else None)
            banner = self.banner_plan(first_placement)
        except ValueError as exc:
            self.refresh(str(exc))
            return
        self.auto_export_job = None
        self.auto_ready_offer = None
        mode = self.project_active_mode
        if mode != AUTO_OFF:
            try:
                if self.export_container == "MKV":
                    raise ValueError("Для автопубликации выберите MP4, MOV или WebM.")
                if mode == SHORTS:
                    width, height = output_size(self.source, self.export_layout, self.export_resolution, self.picture)
                    if width > height:
                        raise ValueError("Для Shorts выберите вертикальный или квадратный кадр, например 9:16 или 1:1.")
                values = self.publication_values()
                self.auto_export_job = self.publisher.prepare_auto(mode, values, self.export_count() if selected is None else 1)
            except (ValueError, OSError) as error:
                messagebox.showerror("Автопубликация", str(error), parent=self.root)
                return
            if self.auto_export_job is None:
                return
            self.auto_export_job = self.auto_export_job, timings
        source, ad, length = self.source, self.ad, self.length
        overrides, gains = self.overrides.copy(), self.gains
        excluded = frozenset(self.excluded)
        layout, quality = self.export_layout, self.export_quality
        container, picture, lower = self.export_container, self.picture, self.lower
        ad_bounds, resolution, rate = self.ad_bounds, self.export_resolution, self.export_rate
        ad_options = self.ad_options()
        parent = self.output or source.path.parent
        destination = parent / ("Кадр_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
        self.result = destination
        self.recent_clips = []
        self.cancelled = threading.Event()
        self.open_output.pack_forget()
        self.stop.state(["!disabled"])
        self.stop.pack(side="right", padx=(0, 7))
        self.progress["value"] = 0
        self.progress.pack(fill="x", pady=(0, 7), before=self.footer_row)
        self.set_busy(True, "Подготовка к экспорту…")

        def saved(index, path):
            clip = SavedClip(path.resolve(), index + 1, index in placements)
            self.events.put(("saved_clip", clip))

        def work():
            files = export(source, length, ad, None, destination, self.cancelled,
                           lambda done, total: self.events.put(("progress", (done, total))), overrides, gains,
                           selected, layout, quality, excluded, ad_bounds, resolution, rate, banner=banner,
                           container=container, picture=picture, on_saved=saved, ad_options=ad_options,
                           ad_placements=placements, lower=lower)
            formats, error = None, ""
            if mode in ("YouTube", SHORTS):
                try:
                    formats = check_youtube_format((path.resolve() for _, path in files), shorts=mode == SHORTS)
                except ValueError as exc:
                    error = str(exc)
            return "done", (len(files), formats, error)

        self.run(work)
        return True

    def cancel(self):
        if self.cancelled:
            self.cancelled.set()
            self.stop.state(["disabled"])
            self.status.config(text="Отменяем экспорт…")

    def show_output(self):
        try:
            os.startfile(self.result)
        except OSError:
            messagebox.showerror("Кадр", "Не удалось открыть папку.", parent=self.root)

    def close(self):
        if self.confirmation is not None:
            self.confirmation.destroy()
            return
        if self.busy:
            if self.cancelled:
                if self.confirm("Остановить экспорт", "Уже сохранённые ролики останутся в проекте.",
                                "Остановить", danger=True) and self.cancelled:
                    self.cancel()
            return
        if not self.publisher.close():
            return
        if self.settings_preview_cancel:
            self.settings_preview_cancel.set()
        self.persist()
        if self.trim:
            self.trim.close()
        self.root.after_cancel(self.poll_id)
        self.root.destroy()

    def drain(self):
        while not self.events.empty():
            kind, data = self.events.get_nowait()
            if kind == "progress":
                done, total = data
                self.progress["value"] = 100 * done / total
                if not self.cancelled.is_set():
                    self.status.config(text=f"Экспорт · ролик {min(math.floor(done) + 1, total)} из {total} · {int(100 * done / total)}%")
            elif kind == "qualities":
                self.checked_url, options = data
                self.quality.configure(values=options)
                self.quality.set(options[0])
                self.link_status.config(text="Выберите качество и нажмите «Загрузить».")
                self.set_busy(False, "Ссылка проверена")
            elif kind == "project":
                self.restore_project(data)
            elif kind == "queue_preview":
                video, page = data
                self.set_busy(False, "Просмотр ролика")
                if self.nav[page].selected and (page != "editor" or self.ready_tab.selected):
                    self.publisher.open_queue_video(video, page)
            elif kind == "settings_preview":
                cancelled, png = data
                if cancelled is self.settings_preview_cancel and not cancelled.is_set():
                    try:
                        self.settings_photo = tk.PhotoImage(data=base64.b64encode(png), format="png")
                    except tk.TclError:
                        self.settings_photo = None
                    self.draw_settings_preview()
            elif kind == "copy_ready":
                self.set_busy(False, f"Копия сохранена · {data}")
            elif kind == "auto_ready":
                self.set_busy(False, self.queue_saved_clips(*data))
            elif kind == "saved_clip":
                self.recent_clips.append(data)
                self.saved_clips.append(data)
                self.persist()
                if self.ready_tab.selected:
                    self.ready.reload()
            elif kind == "lower":
                self.lower = LowerVideo(data, 0, data.seconds)
                self.sync_lower()
                self.import_status.config(text="")
                self.set_busy(False, "Второе видео добавлено")
                self.persist()
                self.show_lower_panel()
            elif kind in ("source", "downloaded_source", "ad", "banner"):
                if kind in ("source", "downloaded_source"):
                    was_download = kind == "downloaded_source"
                    self.lower = None
                    self.sync_lower()
                    self.project_id = uuid4().hex
                    self.project_name = self.next_project_name()
                    self.saved_clips = []
                    self.recent_clips = []
                    self.restore_publication_defaults(None)
                    self.source_title.config(text=self.project_name)
                    self.overrides.clear()
                    self.excluded.clear()
                    self.gains = (100, 100)
                    defaults = self.read_export_defaults()
                    self.export_layout = defaults["layout"]
                    self.export_quality = defaults["quality"]
                    self.export_resolution, self.export_rate = "Авто", "Как в видео"
                    self.export_container = "MP4"
                    self.picture = Picture()
                    self.sync_picture()
                    self.plan_length = None
                    self.source = data
                    self.insertion_index = 0
                    self.output = defaults["folder"]
                    self.folder_label.config(text=str(self.output)[-50:] if self.output else
                                             "Рядом с исходным видео")
                    self.result = None
                    self.open_output.pack_forget()
                    self.clear_ad()
                    self.set_banner_values(None)
                    self.show_edit_panel()
                    self.length_input.set(self.read_default())
                    self.set_video_label(self.source_label, data)
                    if was_download:
                        self.link_status.config(text="Видео загружено. Сохраните ролики из редактора.")
                    self.show_page("editor")
                else:
                    video, placement = data
                    mode = "banner" if kind == "banner" else "video"
                    if video != self.ad or mode != self.ad_kind:
                        self.ad_bounds = None
                        self.set_ad_options()
                        self.set_banner_values(None)
                    self.ad = video
                    self.ad_kind = mode
                    if placement is not None:
                        self.assign_ad_offset(*placement)
                    elif not self.has_ad(self.insertion_index):
                        self.assign_ad_offset(self.insertion_index, 0)
                    self.set_video_label(self.ad_label, video, True)
                self.import_status.config(text="")
                self.set_busy(False, "Видео готово к работе")
                self.persist()
                if kind in {"ad", "banner"}:
                    self.show_ad_panel()
                if kind == "banner" and self.trim:
                    self.trim.show_banner_sample()
            else:
                was_export = self.cancelled is not None
                auto_job, self.auto_export_job = self.auto_export_job, None
                self.cancelled = None
                self.stop.pack_forget()
                self.progress.pack_forget()
                if kind == "done":
                    count, formats, auto_error = data
                    self.projects.drafts_only = False
                    saved = self.persist()
                    self.set_busy(False, f"Готово · сохранено файлов: {count}" if saved else
                                  "Файлы сохранены. Не удалось обновить список проекта.")
                    if self.nav["projects"].selected:
                        self.projects.reload(prefer=self.project_id)
                    elif self.nav["editor"].selected and self.export_tab.selected:
                        self.show_ready_panel()
                    if auto_job:
                        template, timings = auto_job
                        self.status.config(text=self.queue_saved_clips(
                            self.recent_clips, self.project_name, template, timings, formats, auto_error))
                elif kind == "cancelled":
                    self.set_busy(False, f"Нарезка остановлена · сохранено файлов: {len(self.recent_clips)}")
                    if self.recent_clips and self.nav["editor"].selected and self.export_tab.selected:
                        self.show_ready_panel()
                else:
                    self.import_status.config(text="")
                    self.link_status.config(text="")
                    if self.nav["projects"].selected:
                        self.list_projects()
                    self.set_busy(False, "Не удалось выполнить операцию")
                    messagebox.showerror("Кадр", data, parent=self.root)
                if was_export and self.result and self.result.exists():
                    self.open_output.pack(side="right", padx=(0, 7))
        self.poll_id = self.root.after(70, self.drain)


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    log_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "KadrNext"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=log_dir / "kadr.log", level=logging.INFO, encoding="utf-8")
    # Tk finalizers must run on the UI thread, including those of destroyed confirmation panels.
    gc.disable()
    root = tk.Tk()
    App(root)

    def collect_ui_garbage():
        gc.collect()
        root.after(10000, collect_ui_garbage)

    root.after_idle(collect_ui_garbage)
    root.mainloop()


if __name__ == "__main__":
    main()
