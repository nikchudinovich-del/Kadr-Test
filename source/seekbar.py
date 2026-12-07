"""Playback position control shared by preview panels."""
import tkinter as tk
from controls import Slider
from media import timestamp


class SeekBar(tk.Frame):
    def __init__(self, app, parent, seek, grab):
        super().__init__(parent, bg=parent.cget("bg"))
        self.seek, self.grab = seek, grab
        self.duration = 0
        self.dragging = False
        self.value = tk.DoubleVar()
        self.label = app.label(self, "")
        self.label.pack(side="right", padx=(7, 0))
        self.scale = Slider(app, self, from_=0, to=1, variable=self.value)
        self.scale.pack(side="left", fill="x", expand=True)
        self.scale.bind("<ButtonPress-1>", self.press)
        self.scale.bind("<B1-Motion>", self.move)
        self.scale.bind("<ButtonRelease-1>", self.release)
        for key, step in (("Left", -5), ("Right", 5), ("Home", float("-inf")), ("End", float("inf"))):
            self.scale.bind(f"<{key}>", lambda _, delta=step: self.step(delta))
        self.show(0, 0)

    def show(self, seconds, duration=None):
        if self.dragging:
            return
        if duration is not None and (duration != self.duration or not duration):
            self.duration = duration
            self.scale.limit(max(.001, duration))
            self.scale.state(["!disabled" if duration else "disabled"])
        self.value.set(seconds)
        self.show_time(seconds)

    def show_time(self, seconds):
        self.label.config(text=f"{timestamp(seconds)} / {timestamp(self.duration)}")

    def press(self, event):
        if self.duration and not self.scale.instate(["disabled"]):
            self.scale.focus_set()
            self.dragging = True
            self.grab()
            self.move(event)
        return "break"

    def position(self, x):
        low = self.scale.coords(0)[0]
        high = self.scale.coords(self.duration)[0]
        return self.duration * max(0, min(1, (x - low) / max(1, high - low)))

    def move(self, event):
        if self.dragging:
            seconds = self.position(event.x)
            self.value.set(seconds)
            self.show_time(seconds)
            self.seek(seconds, False)
        return "break"

    def release(self, event):
        if self.dragging:
            self.dragging = False
            self.seek(self.position(event.x), True)
        return "break"

    def step(self, offset):
        if self.duration and not self.scale.instate(["disabled"]):
            self.grab()
            self.seek(max(0, min(self.duration, self.value.get() + offset)), True)
        return "break"
