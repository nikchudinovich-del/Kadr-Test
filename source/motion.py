"""Short, cancellable transitions for the Tk interface."""
import tkinter as tk
from functools import lru_cache
from time import monotonic


@lru_cache(maxsize=64)
def rgb(color):
    return tuple(bytes.fromhex(color.removeprefix("#")))


def blend(source, target, progress):
    return "#" + "".join(f"{round(a + (b-a)*progress):02x}" for a, b in zip(rgb(source), rgb(target)))


def ease_out(progress):
    return 1-(1-progress)**3


def ease_in_out(progress):
    return progress * progress * (3 - 2 * progress)


class Transition:
    def __init__(self, widget):
        self.widget = widget
        self.token = None
        widget.bind("<Destroy>", lambda _: self.stop(), add="+")

    def stop(self):
        if self.token is not None:
            self.widget.after_cancel(self.token)
            self.token = None

    def play(self, milliseconds, update, easing=ease_out, deferred=False):
        self.stop()
        started = None

        def tick():
            nonlocal started
            self.token = None
            now = monotonic()
            if started is None:
                started = now
            elapsed = min(1, (now-started)*1000/milliseconds)
            update(easing(elapsed))
            if elapsed < 1:
                self.token = self.widget.after(12 if deferred else 15, tick)

        if deferred:
            self.token = self.widget.after_idle(tick)
        else:
            tick()


class PageMotion:
    def __init__(self, parent):
        self.transition = Transition(parent)
        self.backdrop = tk.Frame(parent, bg=parent.cget("bg"), takefocus=False)
        self.backdrop.place(relwidth=1, relheight=1)
        self.active = None

    def show(self, page):
        if self.active is page:
            page.lift()
            return
        previous = self.active
        self.transition.stop()
        self.active = page
        self.backdrop.lift()
        if previous is not None:
            previous.place_configure(y=0)
        distance = 22
        animate = previous is not None and page.winfo_ismapped()
        page.place_configure(y=distance if animate else 0)
        page.lift()
        if animate:
            self.transition.play(245, lambda progress: page.place_configure(y=round(distance*(1-progress))),
                                 easing=ease_in_out, deferred=True)
