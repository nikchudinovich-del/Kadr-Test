"""Finished video actions in the editor."""
import shutil
import tkinter as tk
from pathlib import Path
from tempfile import NamedTemporaryFile
from tkinter import filedialog, ttk

from appearance import ACCENT, PANEL, PRIMARY_TEXT, WHITE
from controls import scrollbar
from publication import PENDING


class ReadyClips:
    def __init__(self, app, page):
        self.app = app
        self.items = ()
        self.card = app.card(page)
        self.card.pack(fill="both", expand=True)
        app.label(self.card, "Готовые ролики", 17, WHITE, True).pack(fill="x")
        header = tk.Frame(self.card, bg=app.color(PANEL))
        header.pack(fill="x", pady=(4, 8))
        self.note = app.label(header, "", wraplength=460)
        self.note.pack(side="left", fill="x", expand=True)
        self.all = app.button(header, "Выделить все", self.select_all, False)
        self.all.pack(side="right")
        self.auto = app.button(header, "Запланировать готовые…", app.queue_existing_clips, False)
        self.actions = row = tk.Frame(self.card, bg=app.color(PANEL))
        row.pack(side="bottom", fill="x", pady=(8, 0))
        self.preview = app.button(row, "Смотреть", self.open_clip, False)
        self.preview.pack(side="left")
        self.download = app.button(row, "Скачать…", self.copy_clip, False)
        self.download.pack(side="left", padx=6)
        self.publish = app.button(row, "Выложить…", lambda: self.send(True), False, primary=True)
        self.publish.pack(side="right")
        self.enqueue = app.button(row, "В очередь…", lambda: self.send(False), False)
        self.enqueue.pack(side="right", padx=6)
        self.cancel = app.button(row, "Снять с очереди…", self.cancel_clip, False, danger=True)
        self.cancel.pack(side="right")
        self.edit = app.button(row, "Изменить…", lambda: self.send(False, edit=True), False)
        self.edit.pack(side="right", padx=(0, 6))

        self.table = tk.Frame(self.card, bg=app.color(PANEL))
        self.table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(self.table, columns=("file", "status"), show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="Ролик", anchor="w")
        self.tree.column("#0", width=125, minwidth=94, stretch=False)
        for key, label, width in (("file", "Файл", 160), ("status", "Публикация", 190)):
            self.tree.heading(key, text=label, anchor="w")
            self.tree.column(key, width=width, anchor="w")
        scrollbar(self.table, self.tree)
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda _: self.refresh_actions())
        self.tree.bind("<Double-1>", lambda event: self.open_clip() if self.tree.identify_row(event.y) else None)
        self.tree.bind("<Return>", lambda _: self.open_clip())
        self.tree.bind("<Control-KeyPress-a>", self.select_all)
        self.icon = tk.PhotoImage(master=page, width=19, height=16)
        self.tree.theme_redraw = self.paint_icon
        self.paint_icon()

    def paint_icon(self):
        self.icon.put(self.app.color(ACCENT), to=(1, 1, 18, 15))
        for x in range(7, 13):
            margin = (x - 7) // 2
            self.icon.put(self.app.color(PRIMARY_TEXT), to=(x, 4+margin, x+1, 12-margin))

    def reload(self):
        items = tuple(self.app.saved_clips)
        if items != self.items:
            last = self.tree.selection()
            selected = self.items[int(last[0])].path if last and int(last[0]) < len(self.items) else None
            self.items = items
            self.tree.delete(*self.tree.get_children())
            for index, clip in enumerate(items):
                self.tree.insert("", "end", iid=str(index), text=clip.title, image=self.icon)
            if items:
                target = next((str(i) for i, clip in enumerate(items) if clip.path == selected), str(len(items)-1))
                self.tree.selection_set(target)
                self.tree.see(target)
        self.refresh_status()

    def refresh_status(self):
        statuses = self.app.publisher.clip_statuses()
        for index, clip in enumerate(self.items):
            state = statuses.get(str(clip.path).casefold(), "Не в очереди") if clip.path.is_file() else "Файл перемещён"
            row = (clip.path.name, state)
            if self.tree.item(str(index), "values") != row:
                self.tree.item(str(index), values=row)
        self.refresh_actions()

    def selected(self):
        return [self.items[index] for index in sorted(map(int, self.tree.selection()))]

    def select_all(self, _event=None):
        self.tree.selection_set(self.tree.get_children())
        self.refresh_actions()
        return "break"

    def refresh_actions(self):
        clips = self.selected()
        available = bool(clips) and all(clip.path.is_file() for clip in clips) and not self.app.busy
        single = available and len(clips) == 1
        uploads = available and all(self.app.publisher.supports(clip.path) for clip in clips)
        pending = not self.app.busy and any(job["status"] == PENDING for clip in clips
                                            for job in self.app.publisher.clip_jobs(clip.path))
        for button, active in ((self.preview, single), (self.download, single), (self.publish, uploads),
                               (self.enqueue, uploads), (self.cancel, pending), (self.edit, single and uploads),
                               (self.all, bool(self.items))):
            button.state(["!disabled" if active else "disabled"])
        if self.app.auto_ready_clips():
            self.auto.pack(side="right", padx=(0, 6))
            self.auto.state(["disabled" if self.app.busy else "!disabled"])
        else:
            self.auto.pack_forget()
        if self.items:
            self.actions.pack(side="bottom", fill="x", pady=(8, 0), before=self.table)
            notice = f"Роликов: {len(self.items)}"
            if available and not uploads:
                notice += " · для публикации нужен MP4, MOV или WebM"
        else:
            self.actions.pack_forget()
            notice = "Запустите нарезку на вкладке «Настройки»."
        self.note.config(text=notice)

    def send(self, immediate, edit=False):
        clips = self.selected()
        if self.app.busy or not clips or (edit and len(clips) != 1):
            return
        if edit:
            jobs = [job for job in self.app.publisher.clip_jobs(clips[0].path) if job["status"] == PENDING]
            if len(jobs) == 1:
                self.app.publisher.add_dialog([clips[0].path], edit=True, existing=jobs[0])
                return
        if immediate:
            publisher = self.app.publisher
            if len(clips) == 1 and publisher.publish_pending(clips[0].path):
                return
            pending = [[job for job in publisher.clip_jobs(clip.path) if job["status"] == PENDING]
                       for clip in clips]
            if len(clips) > 1 and all(len(jobs) == 1 for jobs in pending):
                publisher.send_selected_jobs([jobs[0] for jobs in pending])
                return
        title = f"{self.app.project_name} · {clips[0].title}" if len(clips) == 1 else self.app.project_name
        self.app.publisher.add_dialog([clip.path for clip in clips], title, any(clip.paid for clip in clips),
                                      immediate=immediate, defaults=self.app.ready_publish_defaults(), edit=edit)

    def open_clip(self):
        clips = self.selected()
        if not self.app.busy and len(clips) == 1 and clips[0].path.is_file():
            self.app.publisher.read_preview(clips[0].path, "editor")

    def cancel_clip(self):
        clips = self.selected()
        if not self.app.busy:
            self.app.publisher.cancel_pending([clip.path for clip in clips])

    def copy_clip(self):
        clips = self.selected()
        if self.app.busy or len(clips) != 1 or not clips[0].path.is_file():
            return
        source = clips[0].path
        target = filedialog.asksaveasfilename(parent=self.app.root, title="Скачать готовый ролик",
                                               initialfile=source.name, defaultextension=source.suffix,
                                               filetypes=(("Видео " + source.suffix[1:].upper(), "*" + source.suffix),))
        if not target or Path(target).resolve() == source.resolve():
            return
        self.app.set_busy(True, "Сохраняем копию ролика…")

        def copy():
            destination = Path(target)
            with NamedTemporaryFile(dir=destination.parent, prefix=".Кадр-", delete=False) as file:
                temporary = Path(file.name)
            try:
                shutil.copy2(source, temporary)
                temporary.replace(destination)
            finally:
                temporary.unlink(missing_ok=True)
            return "copy_ready", destination.name

        self.app.run(copy)
