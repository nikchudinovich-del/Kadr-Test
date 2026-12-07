"""Theme-aware slider and scrollbar controls."""
import tkinter as tk
from tkinter import ttk

from appearance import ACCENT, BORDER, MUTED, WHITE


class Slider(tk.Canvas):
    def __init__(self, app, parent, from_, to, variable, command=None, step=1):
        super().__init__(parent, height=20, width=58, bg=parent.cget("bg"), highlightthickness=0,
                         takefocus=True, cursor="hand2")
        self.app, self.variable, self.command = app, variable, command
        self.low, self.high, self.step = from_, to, step
        self.disabled = False
        self.change_id = variable.trace_add("write", lambda *_: self.redraw())
        self.bind("<Destroy>", lambda _: variable.trace_remove("write", self.change_id))
        for event in ("<Configure>", "<FocusIn>", "<FocusOut>"):
            self.bind(event, lambda _: self.redraw())
        self.bind("<Button-1>", self.pointer)
        self.bind("<B1-Motion>", self.pointer)
        self.bind("<Left>", lambda _: self.adjust(-self.step))
        self.bind("<Right>", lambda _: self.adjust(self.step))
        self.bind("<Home>", lambda _: self.adjust(self.low - self.variable.get()))
        self.bind("<End>", lambda _: self.adjust(self.high - self.variable.get()))

    def pointer(self, event):
        if not self.disabled:
            self.focus_set()
            self.set(self.low + (event.x - 9) * (self.high - self.low) / max(1, self.winfo_width() - 18))

    def adjust(self, offset):
        if not self.disabled:
            self.set(self.variable.get() + offset)
        return "break"

    def set(self, value):
        self.variable.set(max(self.low, min(self.high, value)))
        if self.command:
            self.command(self.variable.get())

    def limit(self, high):
        self.high = high
        self.redraw()

    def coords(self, value):
        ratio = (value - self.low) / (self.high - self.low)
        return (9 + ratio * max(1, self.winfo_width() - 18), self.winfo_height() / 2)

    def state(self, flags):
        self.disabled = "disabled" in flags
        self.configure(takefocus=not self.disabled, cursor="" if self.disabled else "hand2")
        self.redraw()

    def instate(self, flags):
        return flags == ["disabled"] and self.disabled

    def theme_redraw(self):
        self.redraw()

    def redraw(self):
        self.delete("all")
        if self.winfo_width() < 20:
            return
        x, y = self.coords(max(self.low, min(self.high, self.variable.get())))
        color = self.app.color
        self.create_line(9, y, self.winfo_width()-9, y, width=4, capstyle="round", fill=color(BORDER))
        if not self.disabled:
            self.create_line(9, y, x, y, width=4, capstyle="round", fill=color(ACCENT))
        ring = color(ACCENT) if self.focus_get() is self else color(BORDER)
        self.create_oval(x-6, y-6, x+6, y+6, fill=color(MUTED if self.disabled else WHITE), outline=ring)


def scrollbar(parent, view):
    scroll = ttk.Scrollbar(parent, orient="vertical", command=view.yview)

    def update(first, last):
        scroll.set(first, last)
        if float(first) == 0 and float(last) == 1:
            scroll.pack_forget()
        elif not scroll.winfo_manager():
            scroll.pack(side="right", fill="y", before=view if view.winfo_manager() == "pack" else None)

    view.configure(yscrollcommand=update)
    return scroll


def scroll_panel(parent):
    canvas = tk.Canvas(parent, bg=parent.cget("bg"), width=280, height=1, yscrollincrement=24,
                       highlightthickness=0, borderwidth=0)
    scrollbar(parent, canvas)
    canvas.pack(side="left", fill="both", expand=True)
    content = tk.Frame(canvas, bg=parent.cget("bg"))
    window = canvas.create_window((0, 0), window=content, anchor="nw")
    content.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox(window)))
    canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))

    def wheel(event):
        if event.delta:
            canvas.yview_scroll(-int(event.delta / 120) or (-1 if event.delta > 0 else 1), "units")
        return "break"

    def reveal(event):
        if not canvas.winfo_ismapped():
            return
        top = event.widget.winfo_rooty() - content.winfo_rooty()
        bottom = top + event.widget.winfo_height()
        height = canvas.winfo_height()
        start = canvas.canvasy(0)
        total = max(1, content.winfo_height())
        if top < start:
            canvas.yview_moveto(top / total)
        elif bottom > start + height:
            canvas.yview_moveto((bottom - height + 24) / total)

    def bind_items(widget):
        widget.bind("<MouseWheel>", wheel, add="+")
        widget.bind("<FocusIn>", reveal, add="+")
        for child in widget.winfo_children():
            bind_items(child)

    canvas.bind("<MouseWheel>", wheel)
    return content, canvas, lambda: bind_items(content)
