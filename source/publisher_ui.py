"""Publication workspace and background dispatch."""
import base64
import datetime
import http.client
import json
import logging
import queue
import subprocess
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

import studio_browser
import youtube
from appearance import BORDER, FIELD, PANEL, VIDEO_BG, WHITE
from controls import scrollbar
from expanded import save_project
from media import EXPORT_FORMATS, inspect_media
from playback import Playback
from project_gallery import project_records
from publication import DONE, MOSCOW, PENDING, REVIEW, SENDING, QueueStore, editable_job, job_key, publication_time
from seekbar import SeekBar

PRIVACY = {"Приватный": "private", "По ссылке": "unlisted", "Публичный": "public"}
LABELS = {PENDING: "В очереди", SENDING: "Отправляется", DONE: "Подтверждено", REVIEW: "Не подтверждено"}
TIKTOK_PRIVACY = {"Только я": "private", "Друзья": "friends", "Подписчики": "followers", "Все": "public"}
PLATFORMS = {"YouTube": "youtube", "TikTok": "tiktok"}
PLATFORM_LABELS = {value: key for key, value in PLATFORMS.items()}
SHORTS = "YouTube Shorts"
PUBLISH_MODES = ("YouTube", SHORTS, "TikTok")
AUTO_OFF = "Выключена"
AUTO = "Автопубликация"
DELAYED = "Отложенная автопубликация"
BRAND_LABELS = {"Нет": "", "Мой бренд": "own", "Сторонний бренд": "partner"}


def platform_of(job):
    return job.get("platform", "youtube")


def platform_label(job):
    platform = platform_of(job)
    if platform == "youtube" and job.get("shorts_requested", job.get("shorts")):
        return SHORTS
    return PLATFORM_LABELS.get(platform, "—")


def job_status(job):
    status = job["status"]
    if status in (REVIEW, SENDING) and job.get("studio_result") in ("reviewing", "reviewing_unverified"):
        return "Контент на верификации"
    if status == SENDING and job.get("check_only"):
        return "Сверка в Studio"
    if status == REVIEW and job.get("studio_result") == "uploading":
        return "Загрузка не завершена"
    if status == REVIEW and job.get("check_at"):
        return "Ждём подтверждения"
    if status == REVIEW and job.get("studio_result") == "retry":
        return "Не отправлен"
    if status == REVIEW and job.get("studio_result") == "rejected":
        return "Обработка прервана"
    if status == PENDING and job.get("connection_attempts") and job.get("note"):
        return "Повтор подключения"
    return LABELS[status]


def check_youtube_format(paths, shorts=True):
    formats = {}
    for path in paths:
        try:
            video = inspect_media(path)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise ValueError(f"Не удалось проверить файл «{path.name}» для YouTube.") from error
        qualifies = video.width <= video.height and video.seconds <= 180
        if shorts and not qualifies:
            raise ValueError(f"«{path.name}» не подходит для Shorts. В настройках редактора выберите "
                             "кадр 9:16 или 1:1, обрежьте ролик до 3 минут и сохраните заново.")
        formats[path] = qualifies
    return formats


def visibility_of(job):
    options = privacy_options(platform_label(job))
    return next((label for label, value in options.items() if value == job["privacy"]), "—")


def privacy_options(mode):
    return TIKTOK_PRIVACY if mode == "TikTok" else PRIVACY


def verify_video(account, identifier, visibility, pause=time.sleep, attempts=16):
    for index in range(attempts):
        if index:
            pause(8)
        status = youtube.video_status(account, identifier)
        stage = status.get("uploadStatus")
        if stage in {"failed", "rejected", "deleted"}:
            raise ValueError(f"YouTube отклонил видео · {stage}.")
        if stage == "processed":
            if status.get("privacyStatus") != visibility:
                raise ValueError("YouTube обработал ролик с другим уровнем доступа. Проверьте Studio.")
            return
    raise ValueError("YouTube ещё обрабатывает видео. Проверьте его статус в Studio.")


def send_video(events, account, job):
    identifier = job["id"]
    video_id = job.get("remote_id")
    try:
        if not video_id:
            video_id = youtube.upload(account, job,
                                      lambda fraction: events.put(("progress", identifier, fraction)))
            events.put(("receipt", identifier, video_id))
        verify_video(account, video_id, job["privacy"])
        events.put(("finish", identifier, (video_id, "")))
    except youtube.AuthorizationExpired as error:
        events.put(("finish", identifier, (video_id, str(error))) if video_id else
                   ("api_login_required", identifier, str(error)))
    except Exception as error:
        logging.warning("Publication attempt failed: %s", type(error).__name__)
        detail = str(error) if isinstance(error, ValueError) else "Нет подтверждения от YouTube. Проверьте Studio."
        events.put(("finish", identifier, (video_id, detail)))


def clock_time(value):
    return datetime.datetime.fromtimestamp(value).strftime("%d.%m %H:%M:%S")


def moscow_time(value):
    return datetime.datetime.fromtimestamp(value, MOSCOW).strftime("%d.%m.%Y %H:%M:%S")


class Publisher:
    def __init__(self, app):
        self.app = app
        self.root = app.root
        self.store = None
        self.account = None
        self.browser_confirmed = set()
        self.browser_checks = set()
        self.browser_windows = {}
        self.diagnostic_windows = set()
        self.browser_messages = {}
        self.auto_checked = set()
        self.events = queue.Queue()
        self.working = False
        self.read_error = ""
        self.ticker = self.root.after(400, self.tick)
        self.sending_message = ""
        self.latest_review_id = None
        self.queue_player = None
        self.queue_preview_id = None
        self.queue_photo = None
        self.add_form = None
        self.first = tk.StringVar(value="1")
        self.interval = tk.StringVar(value="30")
        self.schedule_status = tk.StringVar()

    def get_store(self):
        if self.store is None:
            self.store = QueueStore(self.app.preferences.parent)
        return self.store

    def ensure(self):
        try:
            self.get_store()
        except (OSError, ValueError, TypeError) as error:
            self.read_error = str(error)
            return False
        self.read_error = ""
        try:
            if self.account is None and self.account_path().is_file():
                self.account = youtube.load_account(self.account_path())
        except (OSError, ValueError, TypeError) as error:
            self.read_error = str(error)
        return True

    def account_path(self):
        return self.app.preferences.parent / "youtube-account.bin"

    def browser_profile(self, platform):
        return self.app.preferences.parent / (platform + "-browser")

    def login_browser(self, platform):
        if platform != "tiktok":
            return
        if self.browser_busy(platform) or (self.store and self.store.active):
            return
        url = studio_browser.TIKTOK_UPLOAD if platform == "tiktok" else studio_browser.YOUTUBE_STUDIO
        try:
            self.auto_checked.discard(platform)
            self.browser_windows[platform] = studio_browser.login(self.browser_profile(platform), url)
        except (OSError, ValueError) as error:
            self.show_error(error)
        else:
            self.browser_confirmed.discard(platform)
            self.browser_messages[platform] = "Войдите в аккаунт и закройте окно браузера."
            self.refresh()

    def browser_busy(self, platform):
        return platform in self.browser_windows or platform in self.browser_checks or platform in self.diagnostic_windows

    def check_browser(self, platform):
        if platform != "tiktok":
            return
        if (platform in self.browser_checks or platform in self.diagnostic_windows
                or (self.store and self.store.active)):
            return
        window = self.browser_windows.get(platform)
        if window is not None and window.is_open():
            self.browser_messages[platform] = "Закройте окно входа из «Кадра». Проверка продолжится автоматически."
            self.refresh()
            return
        self.browser_windows.pop(platform, None)
        self.auto_checked.add(platform)
        profile = self.browser_profile(platform)
        if not profile.is_dir():
            return
        self.browser_confirmed.discard(platform)
        self.browser_checks.add(platform)
        self.browser_messages[platform] = "Проверяем доступ к Studio…"
        self.refresh()

        def verify():
            message = ""
            try:
                studio_browser.check_session(profile, platform)
            except ValueError as error:
                message = str(error)
            except (OSError, studio_browser.BrowserError) as error:
                logging.warning("%s Studio session check: %s", platform, type(error).__name__)
                message = "Не удалось открыть Studio. Проверьте, открывается ли она из окна входа, и повторите проверку."
            except Exception:
                logging.exception("Studio session verification failed")
                message = "Не удалось проверить вход. Попробуйте ещё раз."
            self.events.put(("browser_session", platform, message))

        threading.Thread(target=verify, daemon=True).start()

    @staticmethod
    def supports(path):
        return path.suffix.lower() in youtube.UPLOAD_TYPES

    def build_profile(self, page):
        app = self.app
        card = app.card(page)
        card.pack(fill="x", pady=(0, 9))
        card.columnconfigure((0, 1), weight=1, uniform="account")
        left = tk.Frame(card, bg=card.cget("bg"))
        right = tk.Frame(card, bg=card.cget("bg"))
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 9))
        right.grid(row=0, column=1, sticky="nsew", padx=(9, 0))
        app.label(left, "YouTube", 13, WHITE, True).pack(fill="x")
        self.channel = app.label(left, "Войдите в аккаунт для загрузки роликов.", wraplength=295)
        self.channel.pack(fill="x", pady=(4, 5))
        self.browser_buttons = {}
        self.api_connect = app.button(left, "Подключить API…", self.connect, False)
        self.api_connect.pack(anchor="w")
        app.label(right, "TikTok", 13, WHITE, True).pack(fill="x")
        self.tiktok_status = app.label(right, "Войдите в аккаунт для загрузки роликов.", wraplength=295)
        self.tiktok_status.pack(fill="x", pady=(4, 5))
        self.build_login_buttons(right, "tiktok")

    def build_login_buttons(self, parent, platform):
        row = tk.Frame(parent, bg=parent.cget("bg"))
        row.pack(fill="x")
        login = self.app.button(row, f"Войти в {PLATFORM_LABELS[platform]}",
                                lambda: self.login_browser(platform), False)
        login.pack(side="left")
        check = self.app.button(row, "Проверить вход", lambda: self.check_browser(platform), False)
        check.pack(side="left", padx=(6, 0))
        self.browser_buttons[platform] = login, check
        return row

    def build_api_settings(self, page):
        card = self.app.card(page)
        card.pack(fill="x", pady=(10, 0))
        row = tk.Frame(card, bg=card.cget("bg"))
        row.pack(fill="x")
        self.api_status = self.app.label(row, "YouTube Data API", wraplength=280)
        self.api_status.pack(side="left", fill="x", expand=True)
        self.logout = self.app.button(row, "Отключить API", self.disconnect, False)
        self.logout.pack(side="right")
        self.login = self.app.button(row, "Подключить API…", self.connect, False)
        self.login.pack(side="right", padx=(0, 6))

    def preset_path(self):
        return self.app.preferences.with_name("publication-defaults.json")

    def presets(self):
        try:
            data = json.loads(self.preset_path().read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {}
        return data if isinstance(data, dict) else {}

    def preset(self, mode):
        saved = self.presets().get(mode)
        options = privacy_options(mode)
        values = dict(description="", audience="", visibility=next(iter(options)), synthetic=False,
                      first=1, interval=30, method="browser" if mode == "TikTok" else "api")
        if isinstance(saved, dict):
            values.update(saved)
        if not isinstance(values["visibility"], str) or values["visibility"] not in options:
            values["visibility"] = next(iter(options))
        values["method"] = "browser" if mode == "TikTok" else "api"
        return values

    def build_preset(self, parent, mode):
        app = self.app
        card = app.card(parent)
        card.pack(fill="x")
        app.label(card, f"Автопубликация · {mode}", 16, WHITE, True).pack(fill="x")
        app.label(card, "Параметры подставляются в проект при выборе площадки.").pack(fill="x", pady=(4, 9))
        values = self.preset(mode)
        fields = {key: tk.StringVar(value=values[key]) for key in
                  ("description", "visibility", "audience", "first", "interval")}
        synthetic = tk.BooleanVar(value=values["synthetic"] is True)
        app.label(card, "Описание / хэштеги").pack(fill="x")
        ttk.Entry(card, textvariable=fields["description"]).pack(fill="x", pady=(3, 8))
        row = tk.Frame(card, bg=card.cget("bg"))
        row.pack(fill="x")
        specs = [("Доступ", "visibility", tuple(privacy_options(mode))),
                 ("Первый ролик, мин", "first", ()), ("Интервал, мин", "interval", ())]
        if mode != "TikTok":
            specs.insert(1, ("Для детей?", "audience", ("Да", "Нет")))
        for title, key, choices in specs:
            cell = tk.Frame(row, bg=row.cget("bg"))
            cell.pack(side="left", padx=(0, 14))
            app.label(cell, title).pack(anchor="w")
            control = (ttk.Combobox(cell, textvariable=fields[key], values=choices, state="readonly", width=12)
                       if choices else ttk.Entry(cell, textvariable=fields[key], width=8))
            control.pack(anchor="w", pady=(3, 0))
        ttk.Checkbutton(card, text="Изменённый или ИИ-контент", variable=synthetic).pack(anchor="w", pady=8)
        line = tk.Frame(card, bg=card.cget("bg"))
        line.pack(fill="x")
        status = app.label(line, "", wraplength=365)
        status.pack(side="left", fill="x", expand=True)

        def save():
            data = {key: field.get() for key, field in fields.items()}
            try:
                for key in ("first", "interval"):
                    data[key] = int(data[key])
                    if not 1 <= data[key] <= 1440:
                        raise ValueError
                presets = self.presets()
                presets[mode] = dict(data, synthetic=synthetic.get())
                save_project(self.preset_path(), presets)
            except ValueError:
                status.config(text="Введите от 1 до 1440 минут.")
            except OSError:
                status.config(text="Не удалось сохранить настройки.")
            else:
                status.config(text=f"Настройки {mode} сохранены.")

        app.button(line, "Сохранить", save, False, primary=True).pack(side="right")

    def build_queue(self, page):
        app = self.app
        app.heading(page, "Публикации", "Аккаунты, расписание и очередь.")
        self.queue_page = page
        self.build_profile(page)
        self.build_settings(page)
        card = self.queue_card = app.card(page)
        card.pack(fill="both", expand=True)
        top = tk.Frame(card, bg=card.cget("bg"))
        top.pack(fill="x", pady=(0, 8))
        app.button(top, "Выбрать из проектов…", self.pick_project, False).pack(side="left")
        self.select_all_button = app.button(top, "Выделить все", self.select_all, False)
        self.select_all_button.pack(side="left", padx=(6, 0))
        self.pause_button = app.button(top, "Запустить очередь", self.toggle, False, primary=True)
        self.pause_button.pack(side="right")
        self.status = app.label(card, "", wraplength=590)
        self.status.pack(fill="x", pady=(0, 9))
        controls = tk.Frame(card, bg=card.cget("bg"))
        controls.pack(side="bottom", fill="x", pady=(10, 0))
        self.actions = {}
        for key, title, callback in (("preview", "Посмотреть", self.preview), ("now", "Отправить сейчас…", self.send_now),
                                     ("edit", "Изменить…", self.edit_selected),
                                     ("delay", "Отложить…", self.delay), ("remove", "Удалить…", self.remove),
                                     ("studio", "Studio", self.studio)):
            button = app.button(controls, title, callback, False, danger=key == "remove")
            button.pack(side="left", padx=(0, 5))
            self.actions[key] = button
        self.detail = app.label(card, "", wraplength=605)
        self.detail.pack(side="bottom", fill="x", pady=(6, 0))
        self.tree = ttk.Treeview(card, columns=("title", "platform", "privacy", "status", "due"),
                                 show="headings", selectmode="extended")
        for key, title, width in (("title", "Ролик", 190), ("platform", "Площадка", 122), ("privacy", "Доступ", 85),
                                  ("status", "Статус", 157), ("due", "Отправка", 146)):
            self.tree.heading(key, text=title, anchor="w")
            self.tree.column(key, width=width, minwidth=65, stretch=key == "title")
        scrollbar(card, self.tree)
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda _: self.refresh_actions())
        self.tree.bind("<Control-KeyPress-a>", self.select_all)

    def pause_preview(self):
        if self.queue_player:
            self.queue_player.stop()
            self.queue_player = None
        if self.queue_preview_id is not None:
            self.root.after_cancel(self.queue_preview_id)
            self.queue_preview_id = None
    def stop_preview(self):
        self.pause_preview()
        if hasattr(self, "preview_card"):
            self.preview_card.destroy()
            del self.preview_card
        self.queue_photo = None

    def open_queue_video(self, video, page="queue"):
        self.stop_preview()
        parent = self.app.ready.card if page == "editor" else self.queue_card
        table = self.app.ready.table if page == "editor" else self.tree
        panel = self.preview_card = self.app.card(parent)
        head = tk.Frame(panel, bg=panel.cget("bg"))
        head.pack(fill="x", pady=(0, 5))
        self.preview_label = self.app.label(head, "Готовим просмотр…")
        self.preview_label.pack(side="left")
        self.app.button(head, "Закрыть просмотр", self.stop_preview, False).pack(side="right")
        self.queue_screen = tk.Canvas(panel, height=160, highlightthickness=0, bg=self.app.color(VIDEO_BG))
        self.queue_screen.pack(fill="x")
        self.preview_video = video
        self.preview_seek = SeekBar(self.app, panel, self.seek_preview, self.pause_preview)
        self.preview_seek.pack(fill="x", pady=(5, 0))
        self.preview_seek.show(0, video.seconds)
        panel.pack(side="top", fill="x", pady=(0, 7), before=table)
        self.seek_preview(0, True)

    def seek_preview(self, seconds, finished):
        if not finished:
            return
        video = self.preview_video
        seconds = min(seconds, max(0, video.seconds - 1 / float(video.fps)))
        self.queue_offset = seconds
        try:
            self.queue_player = Playback([(video, 0, video.seconds, 100)], video, EXPORT_FORMATS[0],
                                         (480, 154), offset=seconds)
        except (ValueError, OSError) as exc:
            self.preview_label.config(text=str(exc))
            return
        self.poll_preview()

    def poll_preview(self):
        self.queue_preview_id = None
        player = self.queue_player
        if not player:
            return
        frame = player.latest_frame()
        if frame:
            try:
                self.queue_photo = tk.PhotoImage(data=base64.b64encode(frame), format="png")
                screen = self.queue_screen
                screen.delete("all")
                screen.create_image(screen.winfo_width()/2, screen.winfo_height()/2, image=self.queue_photo)
            except tk.TclError:
                pass
        self.preview_seek.show(self.queue_offset + player.clock)
        self.preview_label.config(text=player.error or player.warning or "Готовый ролик")
        if not player.done.is_set():
            self.queue_preview_id = self.root.after(20, self.poll_preview)

    def build_settings(self, parent, compact=False):
        app = self.app
        card = parent if compact else app.card(parent)
        if not compact:
            card.pack(fill="x", pady=(0, 9))
        else:
            app.label(card, "Расписание очереди", 11, WHITE, True).pack(fill="x", pady=(4, 0))
        row = tk.Frame(card, bg=card.cget("bg"))
        row.pack(fill="x", pady=(3, 0))
        if not compact:
            app.label(row, "Расписание", 12, WHITE, True).pack(side="left", padx=(0, 14))
        for text, value in (("Старт, мин", self.first), ("Интервал, мин", self.interval)):
            cell = tk.Frame(row, bg=row.cget("bg"))
            cell.pack(side="left", padx=(0, 12))
            app.label(cell, text).pack(side="top" if compact else "left", padx=(0, 4), anchor="w")
            ttk.Entry(cell, textvariable=value, width=5).pack(side="top" if compact else "left", anchor="w")
        app.button(card if compact else row, "Сохранить расписание", self.save_settings, False).pack(
            side="top" if compact else "left", anchor="w", pady=(5, 0) if compact else 0)
        app.label(card, "", textvariable=self.schedule_status, wraplength=240 if compact else 580).pack(
            fill="x", pady=(3, 0))

    def page(self, name):
        self.stop_preview()
        if name == "queue":
            self.load_schedule()
            self.refresh()
        elif name == "settings":
            self.ensure()
            self.refresh()

    def load_schedule(self):
        if self.ensure() and self.store is not None:
            self.first.set(str(self.store.state["first"]))
            self.interval.set(str(self.store.state["interval"]))

    def show_error(self, error):
        if isinstance(error, (OSError, http.client.HTTPException)):
            error = "Не удалось завершить операцию. Проверьте сеть, файл и доступ к папке."
        messagebox.showerror("Публикация", str(error), parent=self.root)

    def save_settings(self):
        try:
            self.get_store().configure(int(self.first.get()), int(self.interval.get()))
        except (ValueError, OSError) as exc:
            self.show_error(exc)
            return
        self.schedule_status.set("Расписание сохранено.")
        self.refresh()

    def connect(self):
        if self.working or (self.store and self.store.active):
            return
        try:
            if self.account:
                client = self.account["client"].copy()
            else:
                path = filedialog.askopenfilename(parent=self.root, title="OAuth JSON для YouTube из Google Cloud",
                                                  filetypes=(("Google OAuth JSON", "*.json"),))
                if not path:
                    return
                client = youtube.desktop_config(path)
            self.get_store()
        except (ValueError, OSError) as error:
            self.show_error(error)
            return
        self.working = True
        self.api_status.config(text="Завершите вход через Google в браузере.")
        self.refresh()
        threading.Thread(target=account_task, args=(self.events, client), daemon=True).start()

    def disconnect(self):
        if not self.account or self.working or (self.store and self.store.active):
            return
        if not self.app.confirm("Отключить YouTube", "Поставить очередь на паузу и отозвать доступ?",
                                "Отключить", danger=True):
            return
        try:
            self.get_store().pause()
        except OSError as error:
            self.show_error(error)
            return
        self.working = True
        self.refresh()
        threading.Thread(target=revoke_task, args=(self.events, self.account), daemon=True).start()

    def form(self):
        self.app.show_page("queue")
        self.finish_add_form()
        self.queue_card.pack_forget()
        box = self.add_form = self.app.card(self.queue_page)
        box.pack(fill="both", expand=True)
        return box

    def schedule_form(self, titles, initial, on_save, on_cancel=None):
        box = self.form()
        app = self.app
        app.label(box, DELAYED, 17, WHITE, True).pack(fill="x")
        app.label(box, "Дата и время отправки каждого ролика по Москве. Для отправки «Кадр» должен работать.",
                  wraplength=560).pack(fill="x", pady=(4, 8))
        table = tk.Frame(box, bg=box.cget("bg"))
        table.pack(fill="both", expand=True)
        tree = ttk.Treeview(table, columns=("title", "time"), show="headings", height=min(7, len(titles)),
                            selectmode="browse")
        tree.heading("title", text="Ролик", anchor="w")
        tree.heading("time", text="Дата и время · МСК", anchor="w")
        tree.column("time", width=170, stretch=False)
        scrollbar(table, tree)
        tree.pack(side="left", fill="both", expand=True)
        values = []
        for i, (title, when) in enumerate(zip(titles, initial)):
            date, clock = moscow_time(when).split()
            values.append([date, *clock.split(":")])
            tree.insert("", "end", iid=str(i), values=(title, f"{date} {clock}"))
        fields = [tk.StringVar() for _ in range(4)]
        active = None
        row = tk.Frame(box, bg=box.cget("bg"))
        row.pack(fill="x", pady=(8, 3))
        for index, (label, field) in enumerate(zip(("Дата", "Часы", "Минуты", "Секунды"), fields)):
            cell = tk.Frame(row, bg=row.cget("bg"))
            cell.pack(side="left", padx=(0, 9))
            app.label(cell, label).pack(anchor="w")
            control = (ttk.Entry(cell, textvariable=field, width=13) if index == 0 else
                       ttk.Spinbox(cell, textvariable=field, from_=0, to=23 if index == 1 else 59,
                                   format="%02.0f", width=6, wrap=True))
            control.pack(anchor="w", pady=(2, 0))
        note = app.label(box, "", color="#ad2340", wraplength=520)
        note.pack(fill="x")

        def store_fields():
            if active is not None:
                date, hour, minute, second = values[active] = [field.get() for field in fields]
                tree.set(str(active), "time", f"{date} {hour}:{minute}:{second}")

        def select(_event=None, save=True):
            nonlocal active
            if selected := tree.selection():
                if save:
                    store_fields()
                active = int(selected[0])
                for field, value in zip(fields, values[active]):
                    field.set(value)

        def submit():
            store_fields()
            times = []
            for i, value in enumerate(values):
                try:
                    when = publication_time(*value)
                    if when <= time.time():
                        raise ValueError("Выберите будущие дату и время.")
                except ValueError as error:
                    tree.selection_set(str(i))
                    tree.see(str(i))
                    select(save=False)
                    note.config(text=f"{titles[i]} · {error}")
                    return
                times.append(when)
            try:
                if on_save(times) is not False:
                    self.finish_add_form()
            except (OSError, ValueError) as error:
                note.config(text=str(error))

        def cancel():
            self.finish_add_form()
            if on_cancel:
                on_cancel()

        tree.bind("<<TreeviewSelect>>", select)
        tree.selection_set("0")
        select()
        buttons = tk.Frame(box, bg=box.cget("bg"))
        buttons.pack(fill="x")
        app.button(buttons, "Сохранить расписание", submit, False, primary=True).pack(side="right")
        app.button(buttons, "Отмена", cancel, False).pack(side="right", padx=(0, 7))

    def planned_times(self, count, first=1, interval=30):
        base = int(time.time() + first * 60)
        return [base + i * interval * 60 for i in range(count)]

    def pick_project(self):
        if self.app.busy:
            return
        records = [record for record in project_records(self.app.project_path("").parent) if record.clips]
        box = self.form()
        app = self.app
        app.label(box, "Готовые ролики из проектов", 16, WHITE, True).pack(fill="x")
        if not records:
            app.label(box, "Сначала сохраните ролик в редакторе.").pack(fill="x", pady=8)
            app.button(box, "Назад", self.finish_add_form, False).pack(anchor="e")
            return
        picker = ttk.Combobox(box, values=[f"{record.name}  ·  {record.source.name}" for record in records],
                              state="readonly")
        picker.pack(fill="x", pady=8)
        picker.current(0)
        table = ttk.Treeview(box, columns=("number", "file"), show="headings", selectmode="extended", height=5)
        table.heading("number", text="Ролик", anchor="w")
        table.heading("file", text="Файл", anchor="w")
        table.column("number", width=108, stretch=False)
        table.column("file", width=240)
        table.pack(fill="both", expand=True)
        actions = tk.Frame(box, bg=box.cget("bg"))
        actions.pack(fill="x", pady=(8, 0))
        app.button(actions, "Назад", self.finish_add_form, False).pack(side="left")

        def send(immediate):
            project = records[picker.current()]
            clips = [project.clips[int(i)] for i in table.selection()]
            if clips and all(self.supports(clip.path) and clip.path.is_file() for clip in clips):
                title = f"{project.name} · {clips[0].title}" if len(clips) == 1 else project.name
                self.add_dialog([clip.path for clip in clips], title, any(clip.paid for clip in clips), immediate)

        publish = app.button(actions, "Опубликовать…", lambda: send(True), False, primary=True)
        enqueue = app.button(actions, "В очередь…", lambda: send(False), False)
        publish.pack(side="right")
        enqueue.pack(side="right", padx=7)

        note = app.label(box, "", wraplength=540)
        note.pack(fill="x", pady=(5, 0))

        def states(_event=None):
            selected = table.selection()
            clips = records[picker.current()].clips
            ready = bool(selected) and all(self.supports(clips[int(i)].path) and clips[int(i)].path.is_file()
                                           for i in selected)
            publish.state(["!disabled" if ready else "disabled"])
            enqueue.state(["!disabled" if ready else "disabled"])
            note.config(text="Выбранный файл недоступен. Для публикации подходит MP4, MOV или WebM."
                        if selected and not ready else "")

        def load(_event=None):
            table.delete(*table.get_children())
            for index, clip in enumerate(records[picker.current()].clips):
                table.insert("", "end", iid=str(index), values=(clip.title, clip.path.name))
            table.selection_set("0")
            states()

        table.bind("<<TreeviewSelect>>", states)
        def select_all(_event=None):
            table.selection_set(table.get_children())
            return "break"
        table.bind("<Control-KeyPress-a>", select_all)
        app.button(actions, "Выделить все", select_all, False).pack(side="left", padx=(6, 0))
        picker.bind("<<ComboboxSelected>>", load)
        load()

    def add_dialog(self, paths, initial="", paid=False, immediate=False, defaults=None, edit=False, existing=None):
        paths = [Path(path).resolve() for path in paths]
        if self.app.busy or not paths:
            return
        try:
            self.get_store()
        except (OSError, ValueError) as error:
            self.show_error(error)
            return
        box = self.form()
        group = len(paths) > 1
        defaults = defaults or {}
        saved = existing or (self.store.draft(paths[0]) if not group else {})
        heading = ("Изменить параметры публикации" if edit else
                   f"Опубликовать ролики · {len(paths)}" if immediate and group else
                   "Опубликовать ролик" if immediate else f"Добавить в очередь · {len(paths)}")
        self.app.label(box, heading, 17, WHITE, True).pack(fill="x")
        line = tk.Frame(box, bg=box.cget("bg"))
        line.pack(fill="x", pady=(5, 0))
        platform = tk.StringVar(value=platform_label(saved) if saved else defaults.get("mode", "YouTube"))
        self.app.label(line, "Площадка").pack(side="left", padx=(0, 6))
        target = ttk.Combobox(line, textvariable=platform, values=(*PLATFORMS, SHORTS), state="readonly", width=16)
        if existing and existing["status"] == REVIEW:
            target.configure(state="disabled")
        target.pack(side="left")
        shorts_note = self.app.label(line, "", wraplength=290)
        self.app.label(box, "Название" if len(paths) == 1 else "Общее название · номер добавится автоматически").pack(fill="x", pady=(6, 1))
        title = tk.StringVar(value=saved.get("title", (initial or paths[0].stem)[:85]))
        ttk.Entry(box, width=56, textvariable=title).pack(fill="x")
        self.app.label(box, "Описание").pack(fill="x", pady=(6, 1))
        description = tk.Text(box, height=3, width=47, bg=self.app.color(FIELD),
                              fg=self.app.color(WHITE), insertbackground=self.app.color(WHITE),
                              highlightbackground=self.app.color(BORDER), relief="flat",
                              selectbackground=self.app.color("#e8efff"),
                              selectforeground=self.app.color("#1745ad"))
        description.pack(fill="x")
        description.insert("1.0", saved.get("description", defaults.get("description", "")))
        line = tk.Frame(box, bg=box.cget("bg"))
        line.pack(fill="x", pady=7)
        visibility = tk.StringVar(value="Приватный")
        audience = tk.StringVar(value=("Да" if saved.get("kids") else "Нет") if saved else defaults.get("audience", ""))
        self.app.label(line, "Доступ").pack(side="left", padx=(0, 6))
        visibility_picker = ttk.Combobox(line, textvariable=visibility, state="readonly", width=10)
        visibility_picker.pack(side="left")
        youtube_details = tk.Frame(line, bg=box.cget("bg"))
        self.app.label(youtube_details, "Для детей").pack(side="left", padx=(0, 6))
        ttk.Combobox(youtube_details, textvariable=audience, values=("Да", "Нет"),
                     state="readonly", width=7).pack(side="left")
        tiktok_details = tk.Frame(line, bg=box.cget("bg"))
        self.app.label(tiktok_details, "Продвижение").pack(side="left", padx=(0, 6))
        brand = tk.StringVar(value=next((label for label, value in BRAND_LABELS.items()
                                         if value == saved.get("brand")), "Сторонний бренд" if paid else "Нет"))
        ttk.Combobox(tiktok_details, textvariable=brand, values=tuple(BRAND_LABELS),
                     state="readonly", width=16).pack(side="left")
        sponsored = tk.BooleanVar(value=saved.get("paid", paid))
        synthetic = tk.BooleanVar(value=saved.get("synthetic", defaults.get("synthetic", False)))
        paid_check = ttk.Checkbutton(box, text="Содержит платное продвижение", variable=sponsored)
        synthetic_check = ttk.Checkbutton(box, text="Содержит реалистичный изменённый или ИИ-контент",
                                          variable=synthetic)
        synthetic_check.pack(anchor="w")
        delayed = tk.BooleanVar(value=False)
        if not immediate and not edit:
            ttk.Checkbutton(box, text=DELAYED, variable=delayed).pack(anchor="w", pady=(5, 0))
        batch_note = self.app.label(box, "", wraplength=510)
        if immediate and group:
            batch_note.pack(fill="x", pady=(5, 0))
        error_line = self.app.label(box, "", color="#ad2340", wraplength=440)
        error_line.pack(fill="x", pady=(5, 0))

        def platform_changed(event=None):
            is_tiktok = platform.get() == "TikTok"
            if not is_tiktok:
                shorts_note.config(text=("Вертикальный или квадратный ролик до 3 минут."
                                         if platform.get() == SHORTS else
                                         "YouTube может определить короткое вертикальное или квадратное видео как Shorts."))
                shorts_note.pack(side="left", padx=(8, 0))
            else:
                shorts_note.pack_forget()
            options = TIKTOK_PRIVACY if is_tiktok else PRIVACY
            visibility_picker.configure(values=tuple(options))
            initial_visibility = (visibility_of(saved) if saved else defaults.get("visibility")) if event is None else None
            visibility.set(initial_visibility if initial_visibility in options else next(iter(options)))
            youtube_details.pack_forget()
            tiktok_details.pack_forget()
            (tiktok_details if is_tiktok else youtube_details).pack(side="left", padx=(10, 0))
            if is_tiktok:
                paid_check.pack_forget()
            else:
                paid_check.pack(anchor="w", before=synthetic_check)
            if immediate and group:
                batch_note.config(text=f"Первый ролик через {self.store.state['first']} мин. "
                                       f"Затем по одному каждые {self.store.state['interval']} мин.")
            error_line.config(text="")

        target.bind("<<ComboboxSelected>>", platform_changed)
        platform_changed()

        def add():
            try:
                name = title.get().strip()
                about = description.get("1.0", "end-1c").strip()
                destination = platform.get()
                is_tiktok = destination == "TikTok"
                shorts = destination == SHORTS
                if not name:
                    raise ValueError("Введите название ролика.")
                if is_tiktok and len(name) + len(about) + 6 > 2200:
                    raise ValueError("Сократите название и описание TikTok до 2200 символов.")
                if not is_tiktok and (any(sign in name + about for sign in "<>") or len(about.encode("utf-8")) > 5000):
                    raise ValueError("Описание YouTube до 5000 байт. Уберите знаки < и >.")
                if not is_tiktok and audience.get() not in {"Да", "Нет"}:
                    raise ValueError("Укажите, предназначены ли ролики для детей.")
                options = TIKTOK_PRIVACY if is_tiktok else PRIVACY
                entries = []
                for number, path in enumerate(paths, 1):
                    final_title = f"{name} · {number}" if len(paths) > 1 else name
                    if len(final_title) > 100:
                        raise ValueError("Сократите название до 100 символов с учётом номера.")
                    if not self.supports(path) or not path.is_file():
                        raise ValueError(f"Нужен существующий файл MP4, MOV или WebM. Проверьте {path.name}.")
                    stat = path.stat()
                    if not stat.st_size:
                        raise ValueError(f"Видеофайл пуст: {path.name}")
                    entry = dict(path=str(path), title=final_title, description=about,
                                        platform="youtube" if shorts else PLATFORMS[destination], shorts=shorts,
                                        shorts_requested=shorts,
                                        privacy=options[visibility.get()],
                                        brand=BRAND_LABELS[brand.get()] if is_tiktok else "",
                                        kids=audience.get() == "Да",
                                        paid=sponsored.get(), synthetic=synthetic.get(),
                                        size=stat.st_size, mtime=stat.st_mtime_ns, channel_id="")
                    draft = self.store.draft(path) if group and not edit else {}
                    if draft.get("platform") == entry["platform"]:
                        entry.update(draft)
                        entry["shorts_requested"] = shorts
                    entry["method"] = "browser" if is_tiktok else "api"
                    if existing and self.method(existing) == entry["method"] == "api":
                        entry["channel_id"] = existing.get("channel_id", "")
                    entries.append(entry)
            except (ValueError, OSError) as error:
                error_line.config(text=str(error))
                return
            if not is_tiktok:
                target.configure(state="disabled")
                submit.state(["disabled"])
                error_line.config(text="Проверяем формат роликов для YouTube…")
                threading.Thread(target=validate, args=(entries, shorts), daemon=True).start()
            else:
                commit(entries)

        def validate(entries, shorts):
            try:
                formats = check_youtube_format(paths, shorts)
                for entry, path in zip(entries, paths):
                    entry["shorts"] = formats[path]
            except ValueError as error:
                self.events.put(("shorts_checked", checked, (entries, str(error))))
            else:
                self.events.put(("shorts_checked", checked, (entries, "")))

        def checked(entries, error):
            if self.add_form is not box:
                return
            target.configure(state="readonly")
            submit.state(["!disabled"])
            error_line.config(text=error)
            if not error:
                commit(entries)

        def commit(entries):
            try:
                if edit:
                    if existing:
                        entry, = entries
                        entry["method"] = self.method(entry)
                        if existing["status"] == PENDING and not existing.get("requires_start"):
                            if not self.consent(entries):
                                return
                            self.bind_channels(entries)
                        self.store.edit(existing, entry)
                    else:
                        self.store.save_drafts(entries)
                    self.finish_add_form()
                    self.refresh()
                    return
                if delayed.get():
                    if not self.consent(entries):
                        return
                    self.bind_channels(entries)
                    preset = self.preset(platform.get())
                    def schedule(times):
                        self.store.add([dict(entry, scheduled_at=when) for entry, when in zip(entries, times)],
                                       auto_start=True)
                        self.refresh()
                    self.schedule_form([entry["title"] for entry in entries],
                                       self.planned_times(len(entries), preset["first"], preset["interval"]),
                                       schedule)
                    return
                if immediate:
                    if self.store.active and not group:
                        raise ValueError("Дождитесь завершения текущей отправки.")
                    if group:
                        entries = self.new_entries(entries)
                        if not entries:
                            raise ValueError("Выбранные ролики уже были добавлены на эту площадку.")
                    if not self.consent(entries, allow_saved_profile=True):
                        return
                    self.bind_channels(entries)
                    if group:
                        for entry in entries:
                            entry.update(first=self.store.state["first"], interval=self.store.state["interval"])
                elif not self.store.state["paused"]:
                    if not self.consent(entries):
                        return
                    self.bind_channels(entries)
                wait_for_account = (immediate and not group and self.method(entries[0]) == "browser"
                                    and platform_of(entries[0]) not in self.browser_confirmed)
                if wait_for_account:
                    entries[0]["scheduled_at"] = time.time()
                added = self.store.add(entries, auto_start=immediate and (group or wait_for_account))
                if immediate and not group and not wait_for_account:
                    self.dispatch(added[0])
            except (ValueError, OSError) as error:
                error_line.config(text=str(error))
                return
            self.finish_add_form()
            self.app.show_page("queue")

        actions = tk.Frame(box, bg=box.cget("bg"))
        actions.pack(fill="x", pady=(7, 0))
        submit = self.app.button(actions, "Сохранить" if edit else "Опубликовать" if immediate else "Добавить",
                                 add, False, primary=True)
        submit.pack(side="right")
        self.app.button(actions, "Отмена", self.finish_add_form, False).pack(side="right", padx=(0, 8))

    def finish_add_form(self):
        if self.add_form:
            self.add_form.destroy()
            self.add_form = None
        self.queue_card.pack(fill="both", expand=True)

    def select_all(self, _event=None):
        self.tree.selection_set(self.tree.get_children())
        self.refresh_actions()
        return "break"

    def selected_jobs(self):
        selected = set(self.tree.selection())
        return [job for job in self.store.jobs if job["id"] in selected] if self.store and selected else []

    def selected(self):
        jobs = self.selected_jobs()
        return jobs[0] if len(jobs) == 1 else None

    def edit_selected(self):
        job = self.selected()
        if job and editable_job(job) and job.get("path"):
            self.add_dialog([job["path"]], edit=True, existing=job)

    def new_entries(self, entries):
        existing = {job_key(job) for job in self.store.jobs if job.get("path")}
        return [entry for entry in entries if job_key(entry) not in existing]

    def preview(self):
        job = self.selected()
        if job:
            self.read_preview(Path(job["path"]), "queue")

    def read_preview(self, path, page):
        if not self.app.busy:
            self.app.set_busy(True, "Читаем готовый ролик…")
            self.app.run(lambda: ("queue_preview", (inspect_media(path), page)))

    def studio(self):
        job = self.selected()
        if job and self.method(job) == "browser" and not self.store.active:
            platform = platform_of(job)
            if self.browser_busy(platform):
                return
            url = studio_browser.TIKTOK_CONTENT if platform == "tiktok" else studio_browser.YOUTUBE_STUDIO
            if platform == "youtube" and youtube.VIDEO_ID.fullmatch(job.get("remote_id") or ""):
                url += f"video/{job['remote_id']}/edit"
            try:
                self.browser_windows[platform] = studio_browser.login(self.browser_profile(platform), url)
                self.refresh()
            except (OSError, ValueError) as error:
                self.show_error(error)
        elif job and youtube.VIDEO_ID.fullmatch(job.get("remote_id") or ""):
            webbrowser.open(f"https://studio.youtube.com/video/{job['remote_id']}/edit")

    def delay(self):
        job = self.selected()
        if not job or job["status"] != PENDING:
            return
        if job.get("scheduled_at"):
            def reschedule(times):
                self.store.reschedule(job, times[0])
                self.refresh()
            self.schedule_form([job["title"]], [self.store.scheduled_time(job)], reschedule)
            return
        minutes = simpledialog.askinteger("Отложить ролик", "Через сколько минут можно отправить видео?",
                                          minvalue=1, maxvalue=10080, initialvalue=30, parent=self.root)
        if minutes is not None and job["status"] == PENDING:
            try:
                self.store.postpone(job, minutes)
            except (OSError, ValueError) as error:
                self.show_error(error)
            self.refresh()

    def remove(self):
        jobs = self.selected_jobs()
        removable = [job for job in jobs if job["status"] != SENDING]
        if not removable:
            return
        message = (f"Убрать «{removable[0]['title']}» из списка заданий?" if len(jobs) == 1
                   else f"Убрать выбранные задания из списка? Будет удалено: {len(removable)}.")
        if len(removable) < len(jobs):
            message += "\nТекущее задание останется в списке до завершения."
        if self.app.confirm("Удалить из очереди", message, "Убрать из очереди", danger=True):
            try:
                self.store.remove_many({job["id"] for job in removable})
            except OSError as error:
                self.show_error(error)
            self.refresh()

    def consent(self, jobs, review_result="", allow_saved_profile=False, batch=False):
        api_jobs = [job for job in jobs if self.method(job) == "api"]
        browser_jobs = [job for job in jobs if self.method(job) == "browser"]
        if api_jobs and (not self.account or self.working):
            self.show_error("В разделе «Публикации» нажмите «Подключить API…», выберите OAuth JSON из Google Cloud "
                            "и подключите канал YouTube.")
            return False
        if any(job.get("channel_id", "") not in ("", self.account["channel_id"]) for job in api_jobs):
            self.show_error("В очереди есть задания другого канала. Переключите аккаунт или удалите эти задания.")
            return False
        lines = []
        if api_jobs:
            destinations = ", ".join(sorted({platform_label(job) for job in api_jobs}))
            lines.append(f"{destinations} · API · {self.account['channel_name']} · роликов: {len(api_jobs)}")
        for platform in sorted({platform_of(job) for job in browser_jobs}):
            name = PLATFORM_LABELS[platform]
            if platform in self.diagnostic_windows:
                self.show_error(f"Закройте окно {name} Studio после проверки, чтобы отправлять следующие ролики.")
                return False
            if platform not in self.browser_confirmed and not (
                    allow_saved_profile and self.browser_profile(platform).is_dir()):
                self.show_error(f"Подтвердите вход в {name} в разделе «Публикации». "
                                "Закройте окно входа и дождитесь проверки Studio.")
                return False
            group = [job for job in browser_jobs if platform_of(job) == platform]
            destinations = ", ".join(sorted({platform_label(job) for job in group}))
            lines.append(f"{destinations} · аккаунт из окна входа · роликов: {len(group)}")
        text = ", ".join(sorted({visibility_of(job) for job in jobs}))
        prompt, action = "Разрешить отправку выбранных роликов?", "Подтвердить"
        if batch:
            prompt = "Запустить выбранные ролики по расписанию очереди?"
            action = "Запустить выбранные"
        if review_result == "draft":
            prompt, action = f"Сохранить существующий черновик «{jobs[0]['title']}»?", "Сохранить черновик"
        elif review_result == "missing":
            prompt = (f"Повторно отправить «{jobs[0]['title']}»? Если предыдущая отправка ещё обрабатывается, "
                      "может появиться копия. Перед повтором проверьте Studio.")
            action = "Повторить отправку"
        return self.app.confirm(
            "Подтвердите публикацию",
            "\n".join(lines) + f"\nДоступ: {text}\n\n{prompt}", action)

    def method(self, job):
        return "browser" if platform_of(job) == "tiktok" else "api"

    def bind_channels(self, jobs):
        for job in jobs:
            job["method"] = self.method(job)
            if job["method"] == "api":
                job["channel_id"] = self.account["channel_id"]

    def prepare_auto(self, mode, values, count):
        if not self.ensure():
            raise ValueError(self.read_error)
        audience = values["audience"]
        is_tiktok = mode == "TikTok"
        if not is_tiktok and audience not in ("Да", "Нет"):
            raise ValueError("Выберите «Да» или «Нет» в «Аудитория YouTube».")
        description = values["description"].strip()
        if is_tiktok and len(description) > 2100:
            raise ValueError("Оставьте до 2100 символов в описании TikTok, чтобы поместилось название ролика.")
        if not is_tiktok and (any(sign in description for sign in "<>") or len(description.encode("utf-8")) > 5000):
            raise ValueError("Описание YouTube до 5000 байт. Уберите знаки < и >.")
        job = dict(platform="tiktok" if is_tiktok else "youtube", shorts=mode == SHORTS, shorts_requested=mode == SHORTS,
                   method="browser" if is_tiktok else "api",
                   privacy=privacy_options(mode)[values["visibility"]], description=description,
                   kids=audience == "Да", channel_id="", synthetic=values["synthetic"],
                   first=values["first"], interval=values["interval"])
        if not self.consent([job] * count, allow_saved_profile=True):
            return None
        self.bind_channels([job])
        return job

    def queue_auto(self, clips, name, template, timings=None, formats=None):
        entries = []
        for clip in clips:
            file = clip.path.stat()
            entries.append(dict(template, path=str(clip.path), title=f"{name[:85]} · {clip.title}",
                                paid=clip.paid, brand="partner" if clip.paid and template["platform"] == "tiktok" else "",
                                size=file.st_size, mtime=file.st_mtime_ns))
            if formats is not None:
                entries[-1]["shorts"] = formats[clip.path]
        if timings:
            for entry, clip in zip(entries, clips):
                entry["scheduled_at"] = timings[clip.number]
        added = self.store.add(self.new_entries(entries), auto_start=True)
        self.refresh()
        return added

    def toggle(self):
        if not self.ensure():
            self.show_error(self.read_error)
            return
        try:
            if self.store.state["paused"] or (self.store.pending and not self.store.armed):
                pending = self.store.pending
                if not pending or not self.consent(pending):
                    return
                if any(job["status"] != PENDING for job in pending):
                    return
                self.bind_channels(pending)
                self.store.resume()
                self.sending_message = ""
            else:
                self.store.pause()
        except (OSError, ValueError) as error:
            self.show_error(error)
        self.refresh()

    def send_now(self):
        jobs = self.selected_jobs()
        if len(jobs) > 1:
            self.send_selected_jobs([job for job in jobs if job["status"] == PENDING])
            return
        job = self.selected()
        if job and job["status"] == REVIEW:
            result = self.recovery_action(job)
            if (result in {"draft", "missing", "retry"} and not self.store.active
                    and self.consent([job], review_result=result)):
                self.dispatch(job, recovery=result)
            return
        self.send_job_now(job)

    def send_selected_jobs(self, jobs):
        if not jobs or self.store.active or not self.consent(jobs, allow_saved_profile=True, batch=True):
            return
        entries = [job.copy() for job in jobs]
        self.bind_channels(entries)
        try:
            self.store.start_selected(entries)
        except (OSError, ValueError) as error:
            self.show_error(error)
        self.refresh()

    def clip_jobs(self, path):
        return [job for job in self.store.jobs if job.get("path", "").casefold() == str(path).casefold()] if self.store else []

    def clip_statuses(self):
        by_path = {}
        for job in self.store.jobs if self.store else ():
            by_path.setdefault(job.get("path", "").casefold(), {})[platform_label(job)] = job_status(job)
        return {path: " · ".join(f"{label}: {status}" for label, status in states.items())
                for path, states in by_path.items()}

    def cancel_pending(self, paths):
        jobs = [job for path in paths for job in self.clip_jobs(path) if job["status"] == PENDING]
        if jobs and self.app.confirm("Отменить публикацию", f"Снять с очереди заданий: {len(jobs)}?",
                                    "Снять с очереди", danger=True):
            try:
                if not self.store.cancel_pending({job["id"] for job in jobs}):
                    self.show_error("Выбранные задания уже отправляются либо сняты с очереди.")
            except OSError as error:
                self.show_error(error)
            self.refresh()

    def publish_pending(self, path):
        jobs = [job for job in self.clip_jobs(path) if job["status"] == PENDING]
        if len(jobs) == 1:
            self.send_job_now(jobs[0])
        elif jobs:
            self.finish_add_form()
            self.app.show_page("queue")
            self.tree.selection_set(jobs[0]["id"])
            self.tree.see(jobs[0]["id"])
        return bool(jobs)

    def send_job_now(self, job):
        if not job or job["status"] != PENDING or self.store.active or not self.consent([job]):
            return
        if job["status"] == PENDING and not self.store.active:
            self.bind_channels([job])
            self.dispatch(job)

    def recovery_action(self, job):
        if self.method(job) == "api" and (job.get("method") != "api" or not job.get("channel_id")):
            return ""
        result = job.get("studio_result")
        if self.method(job) == "api" and result == "draft":
            return ""
        return result

    def dispatch(self, job, recheck=False, recovery="", automatic=False):
        if recovery and self.recovery_action(job) != recovery:
            return
        browser = self.method(job) == "browser"
        platform = platform_of(job)
        if browser and platform in self.diagnostic_windows:
            return
        connection_error = ""
        if browser and (platform in self.browser_windows or platform not in self.browser_confirmed):
            if (platform not in self.auto_checked and platform not in self.browser_windows
                    and self.browser_profile(platform).is_dir()):
                self.check_browser(platform)
            if platform in self.browser_checks:
                return
            connection_error = f"Проверьте вход в {PLATFORM_LABELS[platform]} перед повторной отправкой."
        if not browser and (not self.account or self.working
                            or job.get("channel_id", "") not in ("", self.account["channel_id"])):
            connection_error = "Подключите нужный канал через кнопку «API…» в разделе «Публикации»."
        if connection_error and (recheck or recovery):
            self.show_error(connection_error)
            return
        try:
            saved = self.store.claim(job, recheck or bool(recovery), clear_reference=recovery == "missing",
                                     check_only=recheck, recover_draft=recovery == "draft" and automatic)
            if connection_error:
                self.store.wait_for_login(saved["id"], connection_error)
                self.latest_review_id = saved["id"]
                self.refresh()
                return
        except (OSError, ValueError) as error:
            self.store.state["paused"] = True
            self.sending_message = str(error)
            return
        if browser:
            saved["platform"] = platform
            saved["resume_draft"] = recovery == "draft"
            self.sending_message = ("Сверяем ролик со списком Studio…" if recheck else
                                    f"Открываем {PLATFORM_LABELS[platform]} Studio…")
            worker = studio_browser.check_publication if recheck else studio_browser.send
            credentials = self.browser_profile(platform)
        else:
            self.sending_message = "Проверяем обработку в YouTube API…" if recheck else "Отправляем видео через YouTube API…"
            worker, credentials = send_video, self.account.copy()
        threading.Thread(target=worker, args=(self.events, credentials, saved), daemon=True).start()
        self.refresh()

    def refresh_actions(self):
        jobs = self.selected_jobs()
        job = jobs[0] if len(jobs) == 1 else None
        multiple = len(jobs) > 1
        pending = sum(job["status"] == PENDING for job in jobs)
        active = self.store and self.store.active
        status = job["status"] if job else ""
        browser = bool(job and self.method(job) == "browser")
        platform = platform_of(job) if job else ""
        available = not self.browser_busy(platform)
        connected = platform in self.browser_confirmed and available if browser else self.account and not self.working
        recovery = self.recovery_action(job) if status == REVIEW else ""
        now_button = self.actions["now"]
        title = ("Запустить выбранные…" if multiple else
                 {"draft": "Завершить черновик…", "missing": "Повторить…",
                  "retry": "Повторить…"}.get(recovery, "Отправить сейчас…"))
        if now_button.text != title:
            now_button.text = title
            now_button.configure(width=now_button.font.measure(title) + 28)
        self.select_all_button.state(["!disabled" if self.store and self.store.jobs else "disabled"])
        allowed = {"preview": bool(job), "remove": any(item["status"] != SENDING for item in jobs),
                   "delay": status == PENDING, "edit": bool(job and job.get("path") and editable_job(job)),
                   "studio": bool(job and (not active and available and status in {DONE, REVIEW} if browser else
                                           job.get("remote_id"))),
                   "now": not active and (pending > 0 if multiple else
                                          (status == PENDING or recovery in {"draft", "missing", "retry"}) and connected)}
        for key, button in self.actions.items():
            button.state(["!disabled" if allowed[key] else "disabled"])
        self.actions["now"].redraw()
        note = f"Выбрано: {len(jobs)} · ожидают отправки: {pending}" if multiple else job.get("note", "") if job else ""
        if browser and platform in self.diagnostic_windows:
            note += ("\n" if note else "") + "Окно Studio оставлено открытым для проверки."
        if job and platform == "youtube":
            note += ("\n" if note else "") + "Публикация через YouTube Data API."
        if job and job.get("shorts") and job.get("shorts_requested") is False:
            note += ("\n" if note else "") + "Выбран YouTube. По формату этого ролика YouTube может отнести его к Shorts."
        self.detail.config(text=note)

    def refresh(self):
        if hasattr(self.app, "ready") and self.app.ready_tab.selected:
            self.app.ready.refresh_status()
        if not self.working:
            text = f"YouTube Data API · {self.account['channel_name']}" if self.account else "YouTube Data API"
            self.api_status.config(text=self.read_error or text)
        active = self.store and self.store.active
        if self.working:
            api_message = self.api_status.cget("text")
        else:
            api_message = (f"YouTube Data API · {self.account['channel_name']}" if self.account else
                           "Подключите канал через YouTube Data API.")
        self.channel.config(text=api_message)
        platform = "tiktok"
        profile_exists = self.browser_profile(platform).is_dir()
        default = ("Профиль сохранён. Нажмите «Проверить вход»." if profile_exists else
                   "Войдите в аккаунт для загрузки роликов.")
        message = self.browser_messages.get(platform, default)
        if platform in self.diagnostic_windows:
            message = "Окно отправки оставлено открытым. Закройте его после проверки."
        self.tiktok_status.config(text=message)
        login, check = self.browser_buttons[platform]
        login.state(["disabled" if active or self.browser_busy(platform) else "!disabled"])
        check.state(["disabled" if active or platform in self.browser_checks or platform in self.diagnostic_windows
                     or not profile_exists else "!disabled"])
        login_text = "Переподключить API…" if self.account else "Подключить API…"
        if self.login.text != login_text:
            self.login.text = login_text
            self.login.configure(width=self.login.font.measure(login_text) + 28)
        self.login.state(["disabled" if self.working or active else "!disabled"])
        self.login.redraw()
        self.api_connect.state(["disabled" if self.working or active else "!disabled"])
        self.logout.state(["!disabled" if self.account and not self.working and not active else "disabled"])
        if not self.store:
            self.status.config(text=self.read_error or "Добавьте готовые ролики.")
            self.pause_button.state(["disabled"])
            self.refresh_actions()
            return
        paused = self.store.state["paused"]
        awaiting_start = paused or (self.store.pending and not self.store.armed)
        self.pause_button.text = ("Возобновить" if self.store.state["user_paused"] else
                                  "Запустить очередь") if awaiting_start else "Пауза"
        enabled = not awaiting_start or bool(self.store.pending and not active)
        self.pause_button.state(["!disabled" if enabled else "disabled"])
        self.pause_button.redraw()
        scheduled = self.store.scheduled()
        job_id, due = (scheduled[0]["id"], scheduled[1]) if scheduled else ("", None)
        waiting = len(self.store.pending)
        finished = sum(job["status"] == DONE for job in self.store.jobs)
        state = f"Ожидают: {waiting}   ·   Подтверждено: {finished}"
        if active:
            state += f"   ·   {self.sending_message}" + (" Пауза после этого ролика." if paused else "")
        elif due:
            state += f"   ·   Следующая отправка {self.job_clock(scheduled[0], due)}"
        elif paused:
            state += "   ·   На паузе"
            if self.sending_message and self.store.pending:
                state += f"   ·   {self.sending_message}"
        unresolved = sum(job["status"] == REVIEW for job in self.store.jobs)
        if unresolved:
            state += f"   ·   Без подтверждения: {unresolved}"
        self.status.config(text=state)
        known = set(self.tree.get_children())
        for job in self.store.jobs:
            identifier = job["id"]
            when = "—"
            if identifier == job_id:
                when = self.job_clock(job, due)
            elif job["status"] == DONE and job.get("at"):
                when = clock_time(job["at"])
            elif job["status"] == PENDING:
                if job.get("requires_start"):
                    when = "Ожидает запуска"
                elif paused:
                    when = "На паузе"
                elif job.get("scheduled_at"):
                    when = self.job_clock(job, self.store.scheduled_time(job))
                elif job.get("not_before", 0) > time.time():
                    when = f"Не ранее {clock_time(job['not_before'])}"
                else:
                    when = "После предыдущего"
            row = (job["title"], platform_label(job), visibility_of(job), job_status(job), when)
            if identifier in known:
                self.tree.item(identifier, values=row)
                known.remove(identifier)
            else:
                self.tree.insert("", "end", iid=identifier, values=row)
        if known:
            self.tree.delete(*known)
        if self.latest_review_id and self.tree.exists(self.latest_review_id):
            identifier, self.latest_review_id = self.latest_review_id, None
            if len(self.tree.selection()) <= 1:
                self.tree.selection_set(identifier)
                self.tree.see(identifier)
        self.refresh_actions()

    def job_clock(self, job, value):
        return f"{moscow_time(value)} МСК" if job.get("scheduled_at") else clock_time(value)

    def tick(self):
        try:
            changed = self.consume()
            for platform, window in list(self.browser_windows.items()):
                if not window.is_open() and not (self.store and self.store.active):
                    self.check_browser(platform)
            if self.store and self.app.confirmation is None:
                job = self.store.next_job()
                if job and (self.method(job) != "browser" or platform_of(job) not in (
                        self.browser_checks | self.diagnostic_windows)):
                    self.dispatch(job)
                    changed = True
                elif not self.store.active:
                    changed = self.check_unconfirmed() or changed
            if changed:
                self.refresh()
        finally:
            self.ticker = self.root.after(500, self.tick)

    def check_unconfirmed(self):
        now = time.time()
        for job in self.store.jobs:
            if job["status"] != REVIEW or not 0 < job.get("check_at", 0) <= now:
                continue
            platform = platform_of(job)
            if self.method(job) == "browser":
                if self.browser_busy(platform):
                    continue
                if platform not in self.browser_confirmed:
                    if platform not in self.auto_checked and self.browser_profile(platform).is_dir():
                        self.check_browser(platform)
                        return True
                    continue
            elif not (self.account and job.get("remote_id") and job.get("channel_id") == self.account["channel_id"]):
                continue
            self.dispatch(job, recheck=True)
            return True
        return False

    def consume(self):
        changed = False
        while not self.events.empty():
            changed = True
            kind, identifier, data = self.events.get_nowait()
            try:
                if kind == "studio_window_open":
                    self.diagnostic_windows.add(identifier)
                elif kind == "studio_window_closed":
                    self.diagnostic_windows.discard(identifier)
                elif kind == "progress":
                    self.sending_message = f"Загрузка · {int(data*100)}%"
                elif kind == "message":
                    self.sending_message = data
                elif kind == "receipt":
                    self.store.receipt(identifier, data)
                    self.sending_message = "Ожидаем подтверждения обработки…"
                elif kind == "finish":
                    self.store.finish(identifier, *data)
                    self.sending_message = ""
                    if data[1]:
                        self.latest_review_id = identifier
                elif kind == "studio_review":
                    self.store.studio_review(identifier, *data)
                    self.sending_message = ""
                elif kind == "login_required":
                    platform, message = data
                    self.browser_confirmed.discard(platform)
                    self.browser_messages[platform] = message
                    self.sending_message = ""
                    self.store.wait_for_login(identifier, message)
                    self.latest_review_id = identifier
                elif kind == "api_login_required":
                    self.store.wait_for_login(identifier, data)
                    self.latest_review_id = identifier
                    self.sending_message = ""
                elif kind == "preflight_retry":
                    self.store.retry_connection(identifier, data)
                    self.sending_message = ""
                    self.latest_review_id = identifier
                elif kind in ("not_sent", "upload_rejected"):
                    self.store.not_sent(identifier, data, result="rejected" if kind == "upload_rejected" else "retry")
                    self.sending_message = ""
                    self.latest_review_id = identifier
                elif kind == "account":
                    self.working = False
                    youtube.save_account(self.account_path(), data)
                    self.account = data
                    self.store.login_restored("youtube", method="api", channel_id=data["channel_id"])
                elif kind == "revoke":
                    self.working = False
                    self.account_path().unlink(missing_ok=True)
                    self.account = None
                elif kind == "auth_error":
                    self.working = False
                    self.show_error(data)
                elif kind == "shorts_checked":
                    identifier(*data)
                elif kind == "browser_session":
                    self.browser_checks.discard(identifier)
                    if not data:
                        self.browser_confirmed.add(identifier)
                        if self.store:
                            self.store.login_restored(identifier)
                    self.browser_messages[identifier] = data or "Вход подтверждён · форма загрузки доступна."
            except (OSError, ValueError) as error:
                if self.store:
                    self.store.state["paused"] = True
                self.show_error(error)
        return changed

    def close(self):
        if self.working:
            self.show_error("Сначала завершите вход или отключение канала.")
            return False
        if self.store and self.store.active:
            self.show_error("Дождитесь подтверждения текущей отправки. Можно поставить следующие ролики на паузу.")
            return False
        if self.diagnostic_windows:
            self.show_error("Сначала закройте окно Studio, оставленное для проверки после сбоя.")
            return False
        self.stop_preview()
        self.root.after_cancel(self.ticker)
        if self.store:
            self.store.close()
        return True


def account_task(events, client):
    try:
        events.put(("account", "", youtube.authorize(client)))
    except Exception as error:
        logging.warning("OAuth connection failed: %s", type(error).__name__)
        events.put(("auth_error", "", error if isinstance(error, ValueError)
                    else "Проверьте настройки OAuth, YouTube Data API и подключение к интернету."))


def revoke_task(events, account):
    try:
        youtube.revoke(account)
        events.put(("revoke", "", None))
    except Exception as error:
        events.put(("auth_error", "", error if isinstance(error, ValueError)
                    else "Не удалось отозвать доступ через Google. Повторите после проверки сети."))
