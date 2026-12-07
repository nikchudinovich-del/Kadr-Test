"""A library of projects and the files saved from the editor."""
import logging
import base64
import queue
import subprocess
import threading
import tkinter as tk
from tkinter import ttk
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from appearance import ACCENT, BG, BORDER, ERROR, PANEL, VIDEO_BG, WHITE
from controls import scrollbar
from expanded import read_project
from media import inspect, still


@dataclass(frozen=True)
class SavedClip:
    path: Path
    number: int
    paid: bool = False

    @classmethod
    def read(cls, state):
        entries = state.get("exports")
        if not isinstance(entries, list):
            return []
        clips = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            number, path = entry.get("number"), entry.get("path")
            if type(number) is int and number > 0 and isinstance(path, str) and path:
                file = Path(path)
                if file.is_absolute() and file.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"}:
                    clips.append(cls(file, number, entry.get("paid") is True))
        return clips

    @property
    def title(self):
        return f"Ролик {self.number:03}"

    def state(self):
        return dict(path=str(self.path), number=self.number, paid=self.paid)


@dataclass
class ProjectRecord:
    identifier: str
    name: str
    source: Path
    modified: float
    clips: list
    source_cut: tuple[float, float] | None = None


def project_records(directory):
    records = []
    for path in directory.glob("*.json"):
        try:
            state = read_project(path)
            source = Path(state["source"])
            cut = state.get("source_cut")
            if not (isinstance(cut, list) and len(cut) == 2 and
                    all(isinstance(value, (int, float)) for value in cut)):
                cut = None
            records.append(ProjectRecord(path.stem, state.get("name") or source.stem, source,
                                         path.stat().st_mtime, SavedClip.read(state), tuple(cut) if cut else None))
        except (ValueError, OSError, KeyError, TypeError):
            logging.warning("Could not read project %s", path.name)
    return sorted(records, key=lambda record: record.modified, reverse=True)


class ProjectGallery:
    def __init__(self, app, page):
        self.app = app
        self.records = []
        self.current = None
        self.rows = {}
        self.thumbnails = {}
        self.thumbnail_images = {}
        self.thumbnail_cache = {}
        self.thumbnail_results = queue.Queue()
        self.thumbnail_cancel = threading.Event()
        self.thumbnail_poll = None
        page.bind("<Destroy>", self.stop_thumbnails, add="+")
        self.drafts_only = False
        app.heading(page, "Мои проекты", "Загруженные исходники и сохранённые ролики.")
        toolbar = tk.Frame(page, bg=app.color(BG))
        toolbar.pack(fill="x", pady=(0, 10))
        app.button(toolbar, "Новый из файла…", lambda: app.choose("source"), primary=True).pack(side="left")
        app.button(toolbar, "Новый по ссылке", lambda: app.show_page("links")).pack(side="left", padx=7)
        self.filter = app.button(toolbar, "Черновики", self.toggle_drafts, False)
        self.filter.pack(side="right")
        self.status = app.label(page, "")
        self.status.pack(side="bottom", fill="x", pady=(6, 0))

        body = tk.Frame(page, bg=app.color(BG))
        body.pack(fill="both", expand=True)
        rail = tk.Frame(body, width=250, bg=app.color(BG))
        rail.pack(side="left", fill="y", padx=(0, 12))
        rail.pack_propagate(False)
        self.canvas = tk.Canvas(rail, highlightthickness=0, bg=app.color(BG), takefocus=False)
        scrollbar(rail, self.canvas)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.host = tk.Frame(self.canvas, bg=app.color(BG))
        window = self.canvas.create_window((0, 0), window=self.host, anchor="nw")
        self.host.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(window, width=event.width))
        self.canvas.bind("<MouseWheel>", self.scroll)

        self.card = app.card(body)
        self.card.pack(side="left", fill="both", expand=True)
        self.title = app.label(self.card, "Проект", 17, WHITE, True)
        self.title.pack(fill="x")
        self.source = app.label(self.card, "", wraplength=405)
        self.source.pack(fill="x", pady=(4, 5))
        self.project_actions = []
        self.project_row = project_row = tk.Frame(self.card, bg=app.color(PANEL))
        project_row.pack(fill="x", pady=(0, 10))
        for title, command in (("Открыть редактор", app.open_project), ("Переименовать…", self.begin_rename),
                               ("Удалить…", app.delete_project)):
            button = app.button(project_row, title, command, False, danger=title == "Удалить…")
            button.pack(side="left", padx=(0, 6))
            self.project_actions.append(button)
        self.rename_form = tk.Frame(self.card, bg=app.color(PANEL))
        app.label(self.rename_form, "Название проекта", color=WHITE).pack(fill="x")
        self.rename_name = tk.StringVar(master=page)
        self.rename_entry = ttk.Entry(self.rename_form, textvariable=self.rename_name)
        self.rename_entry.pack(fill="x", pady=(4, 6))
        self.rename_error = app.label(self.rename_form, "", color=ERROR, wraplength=335)
        self.rename_error.pack(fill="x")
        actions = tk.Frame(self.rename_form, bg=app.color(PANEL))
        actions.pack(fill="x")
        app.button(actions, "Сохранить", self.save_rename, False, primary=True).pack(side="left")
        app.button(actions, "Отмена", self.cancel_rename, False).pack(side="left", padx=6)
        self.rename_entry.bind("<Return>", lambda _: self.save_rename())
        self.rename_entry.bind("<Escape>", lambda _: self.cancel_rename())
        self.empty = app.label(self.card, "", wraplength=335)
        self.empty.pack(fill="x", pady=(4, 7))

    def scroll(self, event):
        self.canvas.yview_scroll(-int(event.delta / 120), "units")
        return "break"

    def toggle_drafts(self):
        self.drafts_only = not self.drafts_only
        self.current = None
        self.reload()

    def reload(self, prefer=None):
        self.app.publisher.stop_preview()
        records = project_records(self.app.project_path("").parent)
        self.filter.text = "Все проекты" if self.drafts_only else "Черновики"
        self.filter.configure(width=self.filter.font.measure(self.filter.text) + 28)
        self.filter.redraw()
        self.records = [record for record in records if not self.drafts_only or not record.clips]
        self.stop_thumbnails()
        self.thumbnail_cancel = threading.Event()
        self.thumbnails.clear()
        self.thumbnail_images.clear()
        for row in self.host.winfo_children():
            row.destroy()
        self.rows.clear()
        for item in self.records:
            frame = tk.Frame(self.host, bg=self.app.color(PANEL), highlightthickness=1,
                             highlightbackground=self.app.color(BORDER), padx=11, pady=7,
                             takefocus=True, cursor="hand2")
            frame.pack(fill="x", pady=(0, 7), padx=(1, 4))
            thumb = tk.Canvas(frame, width=74, height=48, bg=self.app.color(VIDEO_BG), highlightthickness=0)
            thumb.pack(side="left", padx=(0, 8))
            thumb.create_polygon(33, 16, 33, 32, 45, 24, fill=self.app.color(ACCENT), outline="")
            self.thumbnails[item.identifier] = thumb
            details = tk.Frame(frame, bg=frame.cget("bg"))
            details.pack(side="left", fill="both", expand=True)
            name = self.app.label(details, item.name, 11, WHITE, True, wraplength=117)
            initials = f"Роликов: {len(item.clips)}" if item.clips else "Черновик"
            date = datetime.fromtimestamp(item.modified).strftime("%d.%m.%Y")
            meta = self.app.label(details, f"{initials}\n{date}", 9)
            name.pack(fill="x")
            meta.pack(fill="x", pady=(2, 0))
            for widget in (frame, thumb, details, name, meta):
                widget.bind("<Button-1>", lambda _, key=item.identifier: self.select(key))
                widget.bind("<Double-Button-1>", lambda _, key=item.identifier: self.open_card(key))
                widget.bind("<MouseWheel>", self.scroll)
            frame.bind("<FocusIn>", lambda _, key=item.identifier: self.select(key))
            frame.bind("<Return>", lambda _, key=item.identifier: self.open_card(key))
            self.rows[item.identifier] = frame
        target = next((key for key in (prefer, self.current, self.app.project_id) if key in self.rows), None)
        self.select(target or next(iter(self.rows), None))
        self.status.config(text=f"Проектов: {len(self.records)}" if self.records else "")
        if self.records:
            self.start_thumbnails()

    def stop_thumbnails(self, _event=None):
        self.thumbnail_cancel.set()
        if self.thumbnail_poll is not None:
            self.app.root.after_cancel(self.thumbnail_poll)
            self.thumbnail_poll = None

    def start_thumbnails(self):
        jobs = []
        for record in self.records:
            try:
                stat = record.source.stat()
            except OSError:
                continue
            key = (record.source, stat.st_mtime_ns, stat.st_size, record.source_cut)
            if key in self.thumbnail_cache:
                self.paint_thumbnail(record.identifier, self.thumbnail_cache[key])
            else:
                jobs.append((record.identifier, key))
        if jobs:
            threading.Thread(target=self.decode_thumbnails, args=(jobs, self.thumbnail_cancel), daemon=True).start()
            self.poll_thumbnails()

    def decode_thumbnails(self, jobs, cancelled):
        decoded = {}
        for identifier, key in jobs:
            if cancelled.is_set():
                break
            if key not in decoded:
                try:
                    video = inspect(key[0])
                    if key[3]:
                        try:
                            video = video.with_excluded_range(key[3])
                        except ValueError:
                            pass
                    decoded[key] = still(video, min(5, video.seconds * .2), 74, 48, cancelled)
                except (ValueError, OSError, subprocess.SubprocessError):
                    decoded[key] = b""
            self.thumbnail_results.put((cancelled, identifier, key, decoded[key]))
        self.thumbnail_results.put((cancelled, None, None, None))

    def poll_thumbnails(self):
        self.thumbnail_poll = None
        while not self.thumbnail_results.empty():
            cancelled, identifier, key, data = self.thumbnail_results.get_nowait()
            if cancelled is not self.thumbnail_cancel:
                continue
            if identifier is None:
                return
            if data:
                if len(self.thumbnail_cache) >= 128:
                    self.thumbnail_cache.pop(next(iter(self.thumbnail_cache)))
                self.thumbnail_cache[key] = data
                self.paint_thumbnail(identifier, data)
        self.thumbnail_poll = self.app.root.after(65, self.poll_thumbnails)

    def paint_thumbnail(self, identifier, data):
        try:
            photo = tk.PhotoImage(master=self.app.root, data=base64.b64encode(data), format="png")
        except tk.TclError:
            return
        self.thumbnail_images[identifier] = photo
        thumb = self.thumbnails[identifier]
        thumb.delete("all")
        thumb.create_image(37, 24, image=photo)

    def open_card(self, key):
        if not self.app.busy:
            self.select(key)
            self.app.open_project()

    def record(self):
        return next((item for item in self.records if item.identifier == self.current), None)

    def select(self, key):
        if key != self.current:
            self.cancel_rename()
        if not self.app.busy:
            self.app.publisher.stop_preview()
        self.current = key
        for identifier, row in self.rows.items():
            row.config(highlightbackground=self.app.color(ACCENT if identifier == key else BORDER))
        item = self.record()
        if item:
            self.title.config(text=item.name)
            source = item.source.name + ("" if item.source.is_file() else " · исходник перемещён")
            self.source.config(text=source)
            self.empty.config(text=f"Готовых роликов: {len(item.clips)}" if item.clips else "Исходник загружен.")
        else:
            self.title.config(text="Нет черновиков" if self.drafts_only else "Проектов пока нет")
            self.source.config(text="")
            self.empty.config(text="Загрузите видео из файла или по ссылке.")
        self.refresh_actions()

    def refresh_actions(self):
        active = bool(self.current and not self.app.busy)
        self.filter.state(["disabled" if self.app.busy else "!disabled"])
        for button in self.project_actions:
            button.state(["!disabled" if active else "disabled"])

    def begin_rename(self):
        record = self.record()
        if record and not self.app.busy:
            self.rename_name.set(record.name)
            self.rename_error.config(text="")
            self.project_row.pack_forget()
            self.rename_form.pack(fill="x", pady=(5, 10), before=self.empty)
            self.rename_entry.focus_set()
            self.rename_entry.selection_range(0, "end")

    def cancel_rename(self):
        if self.rename_form.winfo_manager():
            self.rename_form.pack_forget()
            self.project_row.pack(fill="x", pady=(0, 10), before=self.empty)

    def save_rename(self):
        try:
            self.app.rename_project(self.rename_name.get())
        except ValueError as error:
            self.rename_error.config(text=str(error))
        else:
            self.cancel_rename()
