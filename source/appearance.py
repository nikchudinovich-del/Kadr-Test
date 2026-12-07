"""Palette roles and in-place theme changes for the desktop UI."""

BG = "#f6f7fa"
PANEL = "#ffffff"
FIELD = "#f7f8fb"
BORDER = "#e2e6ee"
WHITE = "#171e2a"
MUTED = "#536074"
ACCENT = "#205ad7"
SIDEBAR = "#eff2f7"
ERROR = "#ad2340"
PRIMARY_TEXT = "#fffefe"
VIDEO_BG = "#161e2e"
TIMELINE_BG = "#202a3b"
TRIM_EDGE = "#74aaff"
PLAYHEAD = "#fff2ad"

DARK = {
    BG: "#000000",
    PANEL: "#101010",
    FIELD: "#1a1a1a",
    BORDER: "#303030",
    WHITE: "#f2f2f2",
    MUTED: "#ababab",
    ACCENT: "#c6bfff",
    SIDEBAR: "#080808",
    ERROR: "#ff9ea9",
    PRIMARY_TEXT: "#141222",
    VIDEO_BG: "#050505",
    TIMELINE_BG: "#202020",
    TRIM_EDGE: "#d4cbff",
    PLAYHEAD: "#fcfcfc",
    "#352c1f": "#211b11",
    "#eef0f4": "#161616",
    "#777f8f": "#747474",
    "#124ac4": "#e0dcff",
    "#194ab0": "#aba1f2",
    "#d9e5ff": "#242424",
    "#e5e9f1": "#1e1e1e",
    "#1546af": "#ddd7ff",
    "#e1e5ee": "#292929",
    "#eef1f6": "#191919",
    "#668be2": "#b8aaf9",
    "#e8efff": "#272727",
    "#1745ad": "#eee9ff",
    "#dfe3eb": "#454545",
    "#edf0f5": "#212121",
    "#697587": "#999999",
    "#f0f2f6": "#171717",
    "#dbe5f4": "#333333",
    "#ebf2ff": "#6f6f6f",
    "#c6d7ef": "#404040",
    "#edf4ff": "#8f8f8f",
    "#253348": "#d0d0d0",
    "#c9d5e7": "#bfbfbf",
}

ICONS = {
    "import": ((3, 1, 9, 1, 13, 5, 13, 14, 3, 14, 3, 1), (9, 1, 9, 5, 13, 5),
               (6, 10, 10, 10), (8, 8, 8, 12)),
    "links": ((8, 3, 10, 1, 13, 1, 15, 3, 15, 5, 11, 9, 9, 9),
              (7, 13, 5, 15, 3, 15, 1, 13, 1, 11, 5, 7, 7, 7), (5, 11, 11, 5)),
    "editor": ((1, 4, 15, 4), (1, 12, 15, 12), (5, 1, 5, 7), (11, 9, 11, 15)),
    "projects": ((1, 4, 6, 4, 8, 6, 15, 6, 15, 14, 1, 14, 1, 4),),
    "queue": ((1, 7, 15, 1, 11, 15, 7, 10, 1, 7), (7, 10, 15, 1)),
    "settings": ((8, 2, 12, 4, 14, 8, 12, 12, 8, 14, 4, 12, 2, 8, 4, 4, 8, 2),
                 (8, 6, 10, 8, 8, 10, 6, 8, 8, 6)),
    "guide": ((3, 1, 13, 1, 13, 15, 3, 15, 3, 1), (6, 5, 10, 5), (6, 8, 10, 8), (6, 11, 9, 11)),
    "save": ((8, 1, 8, 10), (4, 6, 8, 10, 12, 6), (2, 10, 2, 14, 14, 14, 14, 10)),
    "sun": ((8, 4, 11, 5, 12, 8, 11, 11, 8, 12, 5, 11, 4, 8, 5, 5, 8, 4),
            (8, 0, 8, 2), (8, 14, 8, 16), (0, 8, 2, 8), (14, 8, 16, 8)),
    "moon": ((10, 2, 6, 2, 3, 4, 2, 8, 3, 12, 6, 14, 10, 14, 13, 12,
              14, 9, 11, 10, 8, 9, 7, 6, 8, 3, 10, 2),),
}


def draw_icon(canvas, icon, x, y, color):
    for path in ICONS[icon]:
        points = [point + (y if index % 2 else x) for index, point in enumerate(path)]
        canvas.create_line(points, fill=color, width=1.45, capstyle="round", joinstyle="round")


class Palette:
    def __init__(self, name="light"):
        self.name = name

    def color(self, value):
        return DARK.get(value, value) if self.name == "dark" else value

    def change(self, root, name):
        old = self.name
        self.name = name
        if old == name:
            return
        convert = DARK if name == "dark" else {color: light for light, color in DARK.items()}

        def repaint(widget):
            keys = widget.keys()
            for option in ("background", "foreground", "insertbackground",
                           "selectbackground", "selectforeground", "highlightbackground", "highlightcolor"):
                if option in keys:
                    value = str(widget.cget(option))
                    if value in convert:
                        widget.configure(**{option: convert[value]})
            redraw = getattr(widget, "theme_redraw", None)
            if redraw is not None:
                redraw()
            for child in widget.winfo_children():
                repaint(child)

        repaint(root)
