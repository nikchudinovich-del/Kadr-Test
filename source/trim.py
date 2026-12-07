"""Trim one clip using a filmstrip and exact time fields."""
import base64
import itertools
import queue
import subprocess
import threading
import tkinter as tk
from dataclasses import replace
from tkinter import ttk

from appearance import BORDER, PLAYHEAD, TIMELINE_BG, TRIM_EDGE, VIDEO_BG
from controls import Slider
from media import EXPORT_RATES, RunningAd, ad_render_plan, clip_parts, output_size, preview_still, still, timestamp, upper_half_height
from playback import Playback, preview_size
from seekbar import SeekBar


class FrameDecoder:
    """Give the playhead priority over background thumbnail requests."""

    def __init__(self):
        self.requests = queue.PriorityQueue()
        self.results = queue.Queue()
        self.generations = {}
        self.order = itertools.count()
        self.cancelled = threading.Event()
        self.thread = threading.Thread(target=self.decode, daemon=True)
        self.thread.start()

    def reset(self, lane):
        self.generations[lane] = self.generations.get(lane, 0) + 1

    def submit(self, lane, index, media, position, width, height, composite=None):
        data = (lane, self.generations[lane], index, media, position, width, height, composite)
        self.requests.put((0 if lane == "cursor" else 1, next(self.order), data))

    def decode(self):
        while True:
            _, _, job = self.requests.get()
            if job is None or self.cancelled.is_set():
                return
            lane, generation, index, media, position, width, height, composite = job
            if generation != self.generations.get(lane):
                continue
            try:
                if composite:
                    video, layout, banner, picture, overlay, lower = composite
                    data = preview_still(media, position, width, height, video, layout,
                                         banner, picture, self.cancelled, ad_overlay=overlay, lower=lower)
                else:
                    data = still(media, position, width, height, self.cancelled, tile=lane != "cursor")
            except (OSError, ValueError, subprocess.SubprocessError):
                data = b""
            self.results.put((lane, generation, index, data))

    def stop(self):
        self.cancelled.set()
        self.requests.put((-1, next(self.order), None))


class TrimPanel:
    def __init__(self, app, parent):
        self.app = app
        self.media = app.source
        self.project_id = app.project_id
        self.plan_length = app.length
        self.index = app.insertion_index
        self.start, self.end = app.bounds(self.index)
        self.cursor = self.start
        self.cursor_selected = False
        self.frame = min(1 / float(self.media.fps), self.end - self.start)
        self.active = None
        self.drag_ad = None
        self.banner_drag = None
        self.decoder = FrameDecoder()
        self.photo = None
        self.images, self.ad_images = [], []
        self.ad_cursor = None
        self.ad_drag = None
        self.ad_strip_key = None
        self.source_strip_key = None
        self.player = None
        self.seek_time = 0
        self.play_offset = 0
        self.resume_after_seek = False
        self.play_message = ""
        self.closed = False
        self.resize_id = None
        self.window = tk.Frame(parent, bg=parent.cget("bg"))
        self.window.pack(fill="both", expand=True)
        self.build()
        self.window.update_idletasks()
        self.set_range(False)
        self.poll_id = self.window.after(45, self.poll)

    def build(self):
        app = self.app
        root = self.window
        body = root
        top = tk.Frame(body, bg=body.cget("bg"))
        top.pack(fill="x")
        app.label(top, f"Фрагмент №{self.index + 1}", 11, "#171e2a", True).pack(side="left")
        self.play_button = app.button(top, "▶ Воспроизвести", self.toggle_play, False, primary=True)
        self.play_button.pack(side="left", padx=(10, 0))
        self.zoom = tk.BooleanVar()
        check = ttk.Checkbutton(top, text="Вся шкала проекта" if self.media.excluded_range else "Весь исходник",
                                variable=self.zoom, style="Trim.TCheckbutton",
                                command=lambda: self.set_range(self.zoom.get()))
        check.pack(side="right")
        self.bottom = bottom = tk.Frame(body, bg=body.cget("bg"))
        self.source_length = app.button(bottom, "Длина видео…", self.toggle_source_cut, False)
        self.source_length.pack(side="left", padx=(0, 6))
        self.info = app.label(bottom, "")
        self.info.pack(side="left", fill="x", expand=True)
        self.ad_button = app.button(bottom, "Добавить рекламу сюда", self.insert_at_cursor, False)
        self.audio = audio = tk.Frame(body, bg=body.cget("bg"))
        audio.pack(side="bottom", fill="x", pady=(8, 0))
        self.gains, self.scales, self.volume_groups = [], [], []
        for label, value in zip(("Громкость исходника", "Громкость вставки"), app.gains):
            group = tk.Frame(audio, bg=audio.cget("bg"))
            group.pack(side="left", expand=True, fill="x", padx=(0, 12))
            self.volume_groups.append(group)
            app.label(group, label, 10, "#171e2a", True).pack(side="left")
            gain = tk.DoubleVar(value=value)
            self.gains.append(gain)
            readout = app.label(group, f"{value}%")
            readout.pack(side="right")
            control = Slider(app, group, from_=0, to=200, variable=gain,
                             command=lambda percent, out=readout: self.volume_changed(percent, out))
            control.pack(side="left", expand=True, fill="x", padx=5)
            self.scales.append(control)
            control.bind("<ButtonRelease-1>", lambda _: self.commit_sound())
            control.bind("<KeyRelease>", lambda _: self.commit_sound())
        fields = tk.Frame(body, bg=body.cget("bg"))
        fields.pack(side="bottom", fill="x", pady=(5, 0))
        self.fields = [tk.StringVar(), tk.StringVar()]
        for title, value in zip(("Начало", "Конец"), self.fields):
            app.label(fields, title).pack(side="left", padx=(0, 5))
            entry = ttk.Entry(fields, width=8, textvariable=value)
            entry.pack(side="left", padx=(0, 7))
            entry.bind("<Return>", lambda _: self.commit_fields())
            entry.bind("<FocusOut>", lambda _: self.commit_fields() if not self.app.busy else None)
        self.time = app.label(fields, "")
        self.time.pack(side="right")
        self.ad_film = tk.Canvas(body, height=48, bg=app.color("#352c1f"), highlightthickness=0,
                                 cursor="hand2", takefocus=True)
        self.ad_film.bind("<Configure>", self.strip_resized)
        self.ad_film.bind("<Button-1>", self.ad_press)
        self.ad_film.bind("<B1-Motion>", self.ad_move)
        self.ad_film.bind("<ButtonRelease-1>", self.ad_release)
        self.ad_film.bind("<Left>", lambda _event: self.step_frame(-1, True))
        self.ad_film.bind("<Right>", lambda _event: self.step_frame(1, True))
        self.ad_film.bind("<space>", self.play_shortcut)
        self.placement = tk.Canvas(body, height=32, bg=app.color("#352c1f"), highlightthickness=0,
                                   cursor="sb_h_double_arrow", takefocus=True)
        self.placement.bind("<Button-1>", self.placement_press)
        self.placement.bind("<B1-Motion>", self.placement_move)
        self.placement.bind("<ButtonRelease-1>", self.placement_release)
        self.placement.bind("<Left>", lambda _: self.step_placement(-1))
        self.placement.bind("<Right>", lambda _: self.step_placement(1))
        self.film = tk.Canvas(body, height=53, bg=app.color(TIMELINE_BG), highlightthickness=0,
                              cursor="hand2", takefocus=True)
        self.film.pack(side="bottom", fill="x", pady=(7, 0))
        self.film.bind("<Configure>", self.strip_resized)
        self.film.bind("<Left>", lambda _event: self.step_frame(-1))
        self.film.bind("<Right>", lambda _event: self.step_frame(1))
        self.film.bind("<space>", self.play_shortcut)
        self.film.bind("<Button-1>", self.press)
        self.film.bind("<B1-Motion>", self.move)
        self.film.bind("<ButtonRelease-1>", self.release)
        self.seekbar = SeekBar(app, body, self.seek_preview, self.begin_seek)
        self.seekbar.pack(side="bottom", fill="x", pady=(5, 0))
        self.seekbar.scale.bind("<space>", self.play_shortcut)
        self.screen = tk.Canvas(body, bg=app.color(VIDEO_BG), height=95, highlightthickness=1,
                                highlightbackground=app.color(BORDER), highlightcolor=app.color(TRIM_EDGE),
                                takefocus=True)
        self.screen.pack(fill="both", expand=True, pady=(10, 0))
        self.screen.bind("<Configure>", self.resized)
        self.screen.bind("<Button-1>", self.banner_press)
        self.screen.bind("<B1-Motion>", self.banner_move)
        self.screen.bind("<ButtonRelease-1>", self.banner_release)

    def toggle_source_cut(self):
        if self.app.busy:
            return
        if hasattr(self, "source_cut_form"):
            self.source_cut_form.destroy()
            del self.source_cut_form
            return
        self.stop_play()
        app, video = self.app, self.media
        panel = self.source_cut_form = app.card(self.window)
        panel.pack(side="bottom", fill="x", pady=(4, 0), before=self.bottom)
        app.label(panel, f"Длина в проекте {timestamp(video.seconds)} · полный исходник {timestamp(video.original_seconds)}",
                  wraplength=380).pack(fill="x")
        row = tk.Frame(panel, bg=panel.cget("bg"))
        row.pack(fill="x", pady=(5, 0))
        values = video.excluded_range or (0, min(video.original_seconds / 2, max(1, self.cursor)))
        fields = []
        entry = None
        for title, value in zip(("Вырезать с", "по"), values):
            app.label(row, title).pack(side="left", padx=(0, 4))
            field = tk.StringVar(value=timestamp(value))
            control = ttk.Entry(row, textvariable=field, width=9)
            control.pack(side="left", padx=(0, 6))
            fields.append(field)
            entry = entry or control
        note = app.label(panel, "", color="#ad2340", wraplength=370)

        def update(restore=False):
            try:
                interval = None if restore else tuple(app.parse_trim_time(field.get()) for field in fields)
                app.set_source_cut(interval)
            except ValueError as error:
                note.config(text=str(error))
                note.pack(fill="x", pady=(4, 0))

        actions = tk.Frame(panel, bg=panel.cget("bg"))
        actions.pack(fill="x", pady=(6, 0))
        app.button(actions, "Применить", update, False, primary=True).pack(side="right")
        restore = app.button(actions, "Вернуть полный исходник", lambda: update(True), False)
        if video.excluded_range:
            restore.pack(side="right", padx=(0, 6))
        entry.focus_set()

    def set_range(self, whole):
        span = max(3, (self.end - self.start) * .22)
        self.left = 0 if whole else max(0, self.start - span)
        self.right = self.media.seconds if whole else min(self.media.seconds, self.end + span)
        self.source_strip_key = None
        self.refresh_strips()
        self.request_frame()
        self.sync()

    def ad_media(self):
        return self.app.ad if self.app.has_ad(self.index) else None

    def has_banner(self):
        return bool(self.ad_media() and self.app.ad_kind == "banner")

    def current_banner(self):
        if not self.has_banner():
            return None
        try:
            return self.app.banner_plan(self.app.insertion(self.index))
        except ValueError:
            return None

    def show_banner_sample(self):
        banner = self.current_banner()
        if not banner or self.player:
            return
        start = self.start + banner.start
        if not start <= self.cursor < min(self.end, start + banner.duration):
            self.cursor = start
        self.ad_cursor = None
        self.update_labels()
        self.request_frame()

    def strip_resized(self, _event=None):
        self.refresh_strips()
        self.draw()

    def refresh_strips(self):
        if not hasattr(self, "left") or self.closed:
            return
        width = self.film.winfo_width()
        count = max(2, min(80, max(140, width) // 74))
        # Keep adjacent tiles touching, even at large window sizes.
        tile = max(30, (max(140, width) - 12 + count - 1) // count)
        key = (self.left, self.right, count, tile)
        if key != self.source_strip_key:
            self.source_strip_key = key
            self.images = self.request_strip("source", self.media, self.left, self.right, count, tile, 53)
        advert = self.ad_media()
        if advert:
            if not self.ad_film.winfo_manager():
                self.ad_film.pack(side="bottom", fill="x", pady=(4, 0), before=self.film)
                self.placement.pack(side="bottom", fill="x", pady=(4, 0), before=self.film)
            ad_width = max(width, self.ad_film.winfo_width())
            ad_tile = max(tile, (ad_width+count-1)//count)
            key = (advert, count, ad_tile)
            if key != self.ad_strip_key:
                self.ad_strip_key = key
                self.ad_images = self.request_strip("ad", advert, 0, advert.seconds, count, ad_tile, 48)
        elif self.ad_strip_key is not None:
            self.ad_strip_key = None
            self.ad_cursor = None
            self.ad_drag = None
            self.ad_film.pack_forget()
            self.placement.pack_forget()
            self.decoder.reset("ad")
            self.ad_images = []

    def request_strip(self, lane, media, start, end, count, width, height):
        self.decoder.reset(lane)
        for index in range(count):
            position = start + (index + .5) / count * (end - start)
            self.decoder.submit(lane, index, media, position, width, height)
        return [None] * count

    def resized(self, _event):
        self.draw_frame()
        if self.resize_id is not None:
            self.window.after_cancel(self.resize_id)
        self.resize_id = self.window.after(140, self.refresh_frame)

    def refresh_frame(self):
        self.resize_id = None
        self.request_frame()

    def request_frame(self):
        if self.player:
            return
        self.decoder.reset("cursor")
        advert = self.ad_media()
        media, position = (advert, self.ad_cursor) if advert and self.ad_cursor is not None else (self.media, self.cursor)
        width, height = max(2, self.screen.winfo_width() - 10), max(2, self.screen.winfo_height() - 8)
        banner = self.current_banner() if media is self.media else None
        composite = None
        if media is self.media or not self.has_banner():
            if banner and banner.start <= position - self.start < min(self.end-self.start,
                                                                     banner.start + banner.duration):
                phase = position - self.start - banner.start
                banner = replace(banner, start=0, phase=phase)
            else:
                banner = None
            app = self.app
            width, height = preview_size(self.media, app.export_layout, width, height,
                                         app.export_resolution, app.picture)
            overlay = self.ad_overlay(self.ad_position()) if media is not self.media else None
            if isinstance(overlay, RunningAd):
                ad_time = min(media.seconds - 1 / float(media.fps), max(0, position))
                source_time = self.start + overlay.start + max(0, ad_time - overlay.source_start)
                position, media = min(self.end - self.frame, source_time), self.media
                overlay = replace(overlay, start=0, source_start=ad_time, duration=2 * self.frame)
            elapsed = max(0, self.cursor - self.start)
            point = self.ad_position()
            if advert and point is not None and not self.has_banner() and app.ad_pause.get():
                if self.ad_cursor is not None:
                    ad_start, ad_end = app.ad_bounds or (0, advert.seconds)
                    elapsed = point - self.start + max(0, min(ad_end, self.ad_cursor) - ad_start)
                elif self.cursor > point:
                    elapsed += app.ad_duration()
            lower = app.lower_for_clip(self.index, elapsed, start=self.start)
            composite = (self.media, app.export_layout, banner, app.picture, overlay, lower)
        self.decoder.submit("cursor", -1, media, position, width, height, composite)

    def poll(self):
        if self.closed:
            return
        redraw = False
        while not self.decoder.results.empty():
            lane, generation, index, data = self.decoder.results.get_nowait()
            if generation != self.decoder.generations.get(lane):
                continue
            if lane == "cursor":
                if not self.player:
                    self.set_photo(data)
            else:
                images = self.ad_images if lane == "ad" else self.images
                images[index] = self.photo_image(data)
                redraw = True
        if redraw:
            self.draw()
        if self.player:
            self.poll_player()
        self.poll_id = self.window.after(15 if self.player else 45, self.poll)

    @staticmethod
    def photo_image(data):
        try:
            return tk.PhotoImage(data=base64.b64encode(data), format="png") if data else None
        except tk.TclError:
            return None

    def set_photo(self, data):
        self.photo = self.photo_image(data)
        self.draw_frame()

    def draw_frame(self):
        canvas = self.screen
        canvas.delete("all")
        neutral = self.app.color("#c9d5e7")
        center = (canvas.winfo_width()/2, canvas.winfo_height()/2)
        if getattr(self, "photo", None):
            canvas.create_image(*center, image=self.photo)
            if self.ad_cursor is not None:
                canvas.create_rectangle(7, 7, 94, 28, fill=self.app.color("#352c1f"), outline="")
                canvas.create_text(50, 17, text="Баннер" if self.has_banner() else "Реклама", fill="#ffc453")
            if self.ad_cursor is None or self.player or not self.has_banner():
                app = self.app
                w, h = output_size(self.media, app.export_layout, app.export_resolution, app.picture)
                fps = EXPORT_RATES[app.export_rate] or float(self.media.fps)
                canvas.create_text(canvas.winfo_width()-10, 17, text=f"{w} × {h}  ·  {fps:.5g} FPS",
                                   anchor="e", fill=neutral)
            self.draw_banner_grid()
        else:
            canvas.create_text(*center, text="Предпросмотр кадра", fill=neutral)

    def banner_handle(self):
        banner = self.current_banner()
        if self.player or self.ad_cursor is not None or not banner or not getattr(self, "photo", None):
            return None
        if not banner.start <= self.cursor - self.start < min(self.end - self.start, banner.start + banner.duration):
            return None
        width, height = self.photo.width(), self.photo.height()
        if height < 48:
            return None
        left = (self.screen.winfo_width() - width) / 2
        top = (self.screen.winfo_height() - height) / 2
        if self.app.lower:
            height = upper_half_height(height)
        return banner.box, left, top, width, height

    @staticmethod
    def banner_edges(box, left, top, width, height):
        x, y, wide, tall = box
        return left+x*width/100, top+y*height/100, left+(x+wide)*width/100, top+(y+tall)*height/100

    def draw_banner_grid(self):
        frame = self.banner_handle()
        if not frame:
            return
        box, left, top, width, height = frame
        c = self.screen
        for fraction in range(1, 10):
            x, y = left+fraction*width/10, top+fraction*height/10
            c.create_line(x, top, x, top+height, fill="#8b7956", dash=(2, 5))
            c.create_line(left, y, left+width, y, fill="#8b7956", dash=(2, 5))
        x1, y1, x2, y2 = self.banner_edges(*frame)
        c.create_rectangle(x1, y1, x2, y2, outline="#ffc453", width=2)
        for x in (x1, (x1+x2)/2, x2):
            for y in (y1, (y1+y2)/2, y2):
                if x in (x1, x2) or y in (y1, y2):
                    c.create_rectangle(x-3, y-3, x+3, y+3, fill="#ffc453", outline="#211b11")

    def banner_press(self, event):
        frame = self.banner_handle()
        if not frame or self.app.busy:
            return
        x1, y1, x2, y2 = self.banner_edges(*frame)
        if not (x1-6 <= event.x <= x2+6 and y1-6 <= event.y <= y2+6):
            return
        def edge(value, low, high):
            nearest = min((low, high), key=lambda bound: abs(value-bound))
            return (-1 if nearest == low else 1) if abs(value-nearest) <= 6 else 0
        horizontal = edge(event.x, x1, x2)
        vertical = edge(event.y, y1, y2)
        self.banner_drag = (frame[0], frame[3], frame[4], event.x, event.y, horizontal, vertical)
        self.screen.configure(cursor="sizing" if horizontal or vertical else "fleur")

    def banner_move(self, event):
        if not self.banner_drag or self.app.busy:
            return
        (x, y, wide, tall), width, height, sx, sy, horizontal, vertical = self.banner_drag
        dx, dy = (event.x-sx)*100/width, (event.y-sy)*100/height
        step = 5 if getattr(event, "state", 0) & 1 else 1
        def axis(start, length, delta, edge):
            end = start + length
            if edge < 0:
                start = max(0, min(end-5, step*round((start+delta)/step)))
                return start, end-start
            if edge > 0:
                end = max(start+5, min(100, step*round((end+delta)/step)))
                return start, end-start
            return max(0, min(100-length, step*round((start+delta)/step))), length
        if not (horizontal or vertical):
            x, wide = axis(x, wide, dx, 0)
            y, tall = axis(y, tall, dy, 0)
        else:
            if horizontal:
                x, wide = axis(x, wide, dx, horizontal)
            if vertical:
                y, tall = axis(y, tall, dy, vertical)
        self.app.adjust_banner_box((x, y, wide, tall))

    def banner_release(self, event):
        if self.banner_drag:
            self.banner_move(event)
            self.banner_drag = None
            self.screen.configure(cursor="")
            self.app.persist()

    def x(self, value):
        return 6 + (self.film.winfo_width() - 12) * (value - self.left) / (self.right - self.left)

    def position(self, x):
        part = max(0, min(1, (x - 6) / max(1, self.film.winfo_width() - 12)))
        return self.left + part * (self.right - self.left)

    def draw(self):
        if not hasattr(self, "left"):
            return
        c = self.film
        c.delete("all")
        width = c.winfo_width()
        if width < 20:
            return
        for index, image in enumerate(self.images):
            if image:
                c.create_image(6 + (width - 12) * (index + .5) / len(self.images), 26, image=image)
        a, b = self.x(self.start), self.x(self.end)
        still_bg, edge = self.app.color(VIDEO_BG), self.app.color(TRIM_EDGE)
        c.create_rectangle(0, 0, a, 53, fill=still_bg, outline="", stipple="gray50")
        c.create_rectangle(b, 0, width, 53, fill=still_bg, outline="", stipple="gray50")
        c.create_rectangle(a, 2, b, 51, outline=edge, width=3)
        for handle in (a, b):
            c.create_line(handle, 8, handle, 45, fill=edge, width=7)
        x = self.x(self.cursor)
        c.create_line(x, 0, x, 53, fill=self.app.color(PLAYHEAD), width=2)
        c.create_rectangle(4, 34, 69, 51, fill=still_bg, outline="")
        c.create_text(8, 42, text="Исходник", anchor="w", fill=self.app.color("#c9d5e7"))
        self.draw_placement()
        self.draw_ad_strip()

    def draw_placement(self):
        c = self.placement
        c.delete("all")
        point = self.ad_position()
        if point is None:
            return
        title = "Начало показа баннера" if self.has_banner() else "Место вставки рекламы"
        c.create_text(7, 9, text=f"{title}   +{timestamp(point - self.start)}",
                      anchor="w", fill="#ffe2a2")
        a, b, marker = map(self.x, (self.start, self.end, point))
        c.create_line(a, 25, b, 25, fill="#8a7044", width=2)
        banner = self.current_banner()
        if banner:
            c.create_line(marker, 25, self.x(min(self.end, point + banner.duration)), 25,
                          fill="#ffc453", width=3)
        c.create_polygon(marker-5, 19, marker+5, 19, marker+5, 25, marker, 30,
                         marker-5, 25, fill="#ffc453")

    def draw_ad_strip(self):
        c = self.ad_film
        advert = self.ad_media()
        width = c.winfo_width()
        if not advert or width < 20:
            return
        c.delete("all")
        background = self.app.color("#352c1f")
        for index, image in enumerate(self.ad_images):
            if image:
                position = advert.seconds * (index + .5) / len(self.ad_images)
                c.create_image(self.ad_x(position, advert), 24, image=image)
        if not self.ad_is_trimmable():
            c.create_line(0, 2, width, 2, fill="#ffc453", width=3)
            c.create_rectangle(0, 31, width, 48, fill=background, outline="")
            c.create_text(6, 39, text="Изображение баннера", anchor="w", fill="#ffc453")
        else:
            start, end = self.ad_drag[1:] if self.ad_drag else self.app.ad_bounds or (0, advert.seconds)
            a, b = (self.ad_x(value, advert) for value in (start, end))
            c.create_rectangle(0, 0, a, 48, fill="#1b1510", outline="", stipple="gray50")
            c.create_rectangle(b, 0, width, 48, fill="#1b1510", outline="", stipple="gray50")
            c.create_rectangle(a, 1, b, 47, outline="#ffc453", width=2)
            for edge in (a, b):
                c.create_line(edge, 4, edge, 30, fill="#ffc453", width=7)
            c.create_rectangle(0, 31, width, 48, fill=background, outline="")
            title = "Обрезка анимации баннера" if self.has_banner() else "Обрезка рекламного ролика"
            c.create_text(6, 39, text=f"{title}  ·  {timestamp(start)} → {timestamp(end)}",
                          anchor="w", fill="#ffc453")
            c.create_text(width-6, 39, text=f"{timestamp(end-start)} из {timestamp(advert.seconds)}",
                          anchor="e", fill="#ffc453")
        if self.ad_cursor is not None:
            x = self.ad_x(self.ad_cursor, advert)
            c.create_line(x, 0, x, 48, fill="#fff2ad", width=2)

    def sync(self):
        for field, value in zip(self.fields, (self.start, self.end)):
            field.set(timestamp(value))
        self.update_labels()

    def update_labels(self):
        if self.ad_cursor is not None:
            title = "Баннер" if self.has_banner() else "Реклама"
            position = f"{title} {timestamp(self.ad_cursor)}"
        else:
            position = f"Кадр {timestamp(self.cursor)}"
        self.time.config(text=position)
        elapsed = self.play_offset + self.player.clock if self.player else self.seek_time
        duration = self.timeline_duration()
        self.seekbar.show(min(elapsed, duration), duration)
        self.show_info(self.play_message)
        self.draw()

    def show_info(self, message):
        self.info.config(text=message)
        if not self.bottom.winfo_manager():
            self.bottom.pack(side="bottom", fill="x", pady=(4, 0), before=self.audio)

    def press(self, event):
        if self.app.busy:
            return
        self.stop_play()
        self.seek_time = 0
        self.ad_cursor = None
        self.film.focus_set()
        options = [(abs(event.x-self.x(pos)), item) for pos, item in
                   ((self.start, "start"), (self.end, "end"))]
        distance, selected = min(options)
        self.active = selected if distance <= 11 else None
        if self.active is None:
            self.cursor_selected = True
        self.move(event)

    def move(self, event):
        if self.app.busy:
            return
        value = self.position(event.x)
        if self.active == "start":
            self.start = max(self.left, min(value, self.end - self.frame))
            value = self.start
        elif self.active == "end":
            self.end = min(self.right, max(value, self.start + self.frame))
            value = self.end
        self.cursor = value
        self.sync()
        self.request_frame()

    def read_fields(self):
        try:
            start, end = (self.app.parse_trim_time(field.get()) for field in self.fields)
            if abs(end - self.media.seconds) < 0.00051:
                end = self.media.seconds
            if not 0 <= start < end <= self.media.seconds or end - start + .001 < self.frame:
                raise ValueError
        except ValueError:
            self.show_info("Проверьте начало и конец.")
            return False
        self.start, self.end = start, end
        if not self.left <= start <= end <= self.right:
            self.cursor = start
            self.set_range(self.zoom.get())
        else:
            self.sync()
        return True

    def relative_point(self, position):
        duration = self.end - self.start
        offset = max(0, min(duration, position - self.start))
        frame = 1 / float(self.media.fps)
        if offset < frame:
            return 0
        if duration - offset < frame:
            return duration
        return offset

    def ad_position(self):
        if self.drag_ad is not None:
            return self.drag_ad
        insertion = self.app.insertion(self.index)
        if insertion is not None:
            return self.start + self.relative_point(self.app.bounds(self.index)[0] + insertion[1])
        return None

    def ad_overlay(self, point):
        advert = self.ad_media()
        if point is not None and advert and not self.has_banner():
            return ad_render_plan(self.media, advert, point - self.start, (self.start, self.end),
                                  self.app.ad_bounds, self.app.gains[1], self.app.ad_options())

    def release(self, _event=None):
        if self.app.busy:
            self.active = None
            return
        active, self.active = self.active, None
        if active in ("start", "end"):
            self.commit_bounds()
        self.sync()
        self.request_frame()

    def placement_press(self, event):
        if not self.ad_media() or self.app.busy:
            return
        self.stop_play()
        self.placement.focus_set()
        self.drag_ad = self.start
        self.placement_move(event)

    def placement_move(self, event):
        if self.drag_ad is not None and not self.app.busy:
            offset = self.relative_point(self.position(event.x))
            if self.has_banner():
                offset = self.app.banner_offset(self.index, offset)
            self.drag_ad = self.start + offset
            self.cursor, self.ad_cursor = self.drag_ad, None
            self.update_labels()

    def placement_release(self, event):
        if self.drag_ad is not None:
            self.placement_move(event)
            offset = self.drag_ad - self.start
            self.drag_ad = None
            self.app.place_ad(self.index, offset)
            self.request_frame()

    def step_placement(self, step):
        point = self.ad_position()
        if point is not None and not self.app.busy:
            self.stop_play()
            self.app.place_ad(self.index, self.relative_point(point + step / float(self.media.fps)))
            self.cursor, self.ad_cursor = self.ad_position(), None
            self.update_labels()
            self.request_frame()
        return "break"

    def commit_fields(self):
        if self.app.busy or self.closed:
            return
        before = self.start, self.end
        if all(field.get() == timestamp(value) for field, value in zip(self.fields, before)):
            return
        if self.read_fields():
            self.stop_play()
            self.commit_bounds()

    def commit_bounds(self):
        old = self.app.bounds(self.index)
        if (self.start, self.end) == old:
            return
        self.seek_time = 0
        ad = self.ad_position()
        self.app.overrides[self.index] = (self.start, self.end)
        if ad is not None and self.app.ad_all_offset is None:
            point = self.relative_point(ad)
            if self.has_banner():
                point = self.app.banner_offset(self.index, point)
            self.app.assign_ad_offset(self.index, point)
        self.app.update_plan()

    def commit_sound(self):
        if not self.app.busy:
            self.update_gains()
            self.app.persist()
            if self.player and self.player.live_gains is None:
                self.toggle_play()
                self.toggle_play()

    def volume_changed(self, percent, readout):
        readout.config(text=f"{round(float(percent))}%")
        if not self.app.busy:
            self.update_gains()

    def update_gains(self):
        self.app.gains = tuple(round(value.get()) for value in self.gains)
        if self.player and self.player.live_gains is not None:
            self.player.live_gains = self.app.gains

    def insert_at_cursor(self):
        if not self.app.busy:
            self.stop_play()
            self.app.place_ad(self.index, self.initial_ad_offset())

    def initial_ad_offset(self):
        point = self.ad_position()
        if point is not None:
            return point - self.start
        if self.cursor_selected and self.ad_cursor is None:
            return self.relative_point(self.cursor)
        return self.relative_point((self.start + self.end) / 2)

    def refresh_controls(self):
        if self.app.busy:
            self.stop_play()
        if self.player and self.play_key() != self.player_key:
            self.stop_play()
            self.request_frame()
        if self.ad_media() is None:
            self.ad_cursor = None
        self.refresh_strips()
        self.play_button.state(["disabled" if self.app.busy else "!disabled"])
        advert = self.ad_media()
        has_ad_sound = advert and not self.has_banner() and advert.audio_index is not None
        if has_ad_sound:
            self.volume_groups[1].pack(side="left", expand=True, fill="x", padx=(0, 12))
        else:
            self.volume_groups[1].pack_forget()
        for control, available in zip(self.scales, (self.media.audio_index is not None, has_ad_sound)):
            control.state(["!disabled" if available and not self.app.busy else "disabled"])
        if self.app.ad and not self.ad_media() and not self.app.busy:
            self.ad_button.pack(side="right")
        else:
            self.ad_button.pack_forget()
        self.update_labels()

    def ad_is_trimmable(self):
        media = self.ad_media()
        return media and (not self.has_banner() or media.seconds > 1 / float(media.fps) and
                          media.codec not in {"png", "mjpeg", "webp"})

    def ad_x(self, seconds, advert):
        return 6 + max(1, self.ad_film.winfo_width() - 12) * seconds / advert.seconds

    def ad_press(self, event):
        advert = self.ad_media()
        if not advert or self.app.busy:
            return
        self.stop_play()
        self.seek_time = 0
        self.ad_film.focus_set()
        start, end = self.app.ad_bounds or (0, advert.seconds)
        distance, edge = min((abs(event.x-self.ad_x(start, advert)), 0),
                             (abs(event.x-self.ad_x(end, advert)), 1))
        self.ad_drag = (edge, start, end) if self.ad_is_trimmable() and distance <= 10 and event.y < 32 else None
        self.ad_move(event)

    def ad_move(self, event):
        advert = self.ad_media()
        if not advert or self.app.busy:
            return
        ratio = (event.x-6) / max(1, self.ad_film.winfo_width()-12)
        position = advert.seconds * min(1, max(0, ratio))
        if self.ad_drag:
            edge, start, end = self.ad_drag
            frame = min(advert.seconds, 1 / float(advert.fps))
            if edge == 0:
                start = min(position, max(0, end-frame))
                position = start
            else:
                end = max(position, min(advert.seconds, start+frame))
                position = end
            self.ad_drag = (edge, start, end)
        self.ad_cursor = position
        self.cursor = self.ad_position() or self.start
        self.update_labels()
        self.request_frame()

    def ad_release(self, _event=None):
        if self.ad_drag and self.ad_media() and not self.app.busy:
            _, start, end = self.ad_drag
            self.ad_drag = None
            self.app.ad_bounds = (start, end)
            self.app.persist()
            self.app.refresh()
        self.update_labels()

    def step_frame(self, step, ad=False):
        if self.app.busy:
            return "break"
        self.stop_play()
        if ad and self.ad_media():
            media = self.ad_media()
            position = self.ad_cursor or 0
            self.ad_cursor = max(0, min(media.seconds, position + step / float(media.fps)))
        else:
            self.ad_cursor = None
            self.cursor_selected = True
            self.cursor = max(self.left, min(self.right, self.cursor + step / float(self.media.fps)))
        self.update_labels()
        self.request_frame()
        return "break"

    def play_key(self):
        return (self.app.bounds(self.index), self.ad_media(), self.app.insertion(self.index),
                self.app.export_layout, self.app.export_resolution, self.app.export_rate,
                self.app.picture, self.app.ad_bounds, self.current_banner(), self.app.ad_options(),
                self.app.lower_for_clip(self.index))

    def timeline_duration(self):
        ad_size = (self.app.ad_duration() if self.ad_media() and not self.has_banner()
                   and self.app.ad_pause.get() else 0)
        return self.end - self.start + ad_size

    def begin_seek(self):
        self.resume_after_seek = self.player is not None
        self.stop_play()

    def seek_preview(self, seconds, finished):
        if self.app.busy:
            return
        self.seek_time = seconds
        self.show_position(seconds)
        if finished and self.resume_after_seek:
            self.resume_after_seek = False
            if seconds < self.timeline_duration() - self.frame:
                self.toggle_play()
                return
        self.update_labels()
        self.request_frame()

    def preview_insertion(self):
        point = self.ad_position()
        if point is not None:
            self.stop_play()
            self.seek_time = max(0, point - self.start - 2)
            self.toggle_play()

    def play_shortcut(self, _event):
        self.toggle_play()
        return "break"

    def toggle_play(self):
        if self.player:
            index = self.player.frame_index
            self.seek_time = self.play_offset + (index / self.player.fps if index is not None else 0)
            self.stop_play()
            self.show_position(self.seek_time)
            self.update_labels()
            self.request_frame()
            return
        if self.app.busy:
            return
        self.commit_fields()
        if not self.read_fields():
            return
        try:
            advert = self.ad_media()
            insertion = self.app.insertion(self.index) if advert else None
            banner = self.app.banner_plan(insertion) if self.has_banner() else None
        except ValueError as exc:
            self.play_message = str(exc)
            self.update_labels()
            return
        bounds = self.app.bounds(self.index)
        overlay = self.ad_overlay(bounds[0] + insertion[1]) if insertion and insertion[0] == self.index else None
        separate_ad = advert if not banner and not isinstance(overlay, RunningAd) else None
        parts = clip_parts(self.media, self.app.length, self.index, separate_ad, insertion, bounds,
                           self.app.gains, self.app.ad_bounds)
        duration = sum(part[2] for part in parts)
        self.play_offset = self.seek_time if self.seek_time < duration - self.frame else 0
        self.player_key = self.play_key()
        self.show_position(self.play_offset)
        try:
            self.player = Playback(parts, self.media, self.app.export_layout,
                                   (max(160, self.screen.winfo_width() - 10),
                                    max(90, self.screen.winfo_height() - 8)), banner=banner,
                                   resolution=self.app.export_resolution, picture=self.app.picture,
                                   fps=EXPORT_RATES[self.app.export_rate] or min(self.media.fps, 60),
                                   offset=self.play_offset, live_gains=self.app.gains, ad_overlay=overlay,
                                   lower=self.player_key[-1])
        except (OSError, ValueError) as exc:
            self.play_message = str(exc)
            self.update_labels()
            return
        self.play_message = "Загрузка кадров…"
        self.play_button.text = "Ⅱ Пауза"
        self.play_button.redraw()
        self.update_labels()

    def show_position(self, elapsed):
        self.ad_cursor = None
        advert = self.ad_media()
        point = self.ad_position()
        ad_at = point - self.start if point is not None else 0
        adjusted = elapsed
        if advert and not self.has_banner() and point is not None:
            size = self.app.ad_duration()
            pause = self.app.ad_pause.get()
            if ad_at <= elapsed < ad_at + size:
                self.ad_cursor = (self.app.ad_bounds or (0, advert.seconds))[0] + elapsed - ad_at
                if pause:
                    adjusted = ad_at
            elif pause and elapsed >= ad_at + size:
                adjusted -= size
        self.cursor = min(self.end, self.start + adjusted)
    def poll_player(self):
        player = self.player
        elapsed = self.play_offset + player.clock
        latest = player.latest_frame()
        if latest:
            self.show_position(self.play_offset + player.frame_index / player.fps)
            if player.banner:
                self.ad_cursor = player.banner.asset_position(player.frame_index, player.fps)
            self.set_photo(latest)
        if player.done.is_set():
            finished = not player.error
            message = player.error or player.warning
            self.stop_play()
            self.seek_time = self.timeline_duration() if finished else elapsed
            self.show_position(self.seek_time)
            self.play_message = message
            self.request_frame()
        elif latest or player.clock:
            self.play_message = player.warning
        self.update_labels()

    def stop_play(self):
        if not self.player:
            self.play_message = ""
            return
        self.player.stop()
        self.player = None
        self.play_message = ""
        self.play_button.text = "▶ Воспроизвести"
        self.play_button.redraw()
        self.update_labels()

    def close(self):
        self.closed = True
        player = self.player
        self.stop_play()
        if player and player.thread.is_alive():
            player.thread.join(timeout=.3)
        self.decoder.stop()
        self.decoder.thread.join(timeout=.5)
        self.window.after_cancel(self.poll_id)
        if self.resize_id is not None:
            self.window.after_cancel(self.resize_id)
        self.ad_button.command = None
        self.play_button.command = None
        self.window.destroy()
        self.images.clear()
        self.ad_images.clear()
        self.photo = None
