"""Floating caption window (--overlay), like Chrome / Windows Live Captions.

A borderless, always-on-top, semi-transparent bar at the bottom of the screen. Finalized
sentences stay as scrollable history (mouse wheel), the in-progress sentence is shown in gray
on the last line. Drag to move, drag the corner to resize, Ctrl+wheel for font size,
right-click for options. Size, position, font size and opacity are saved to overlay.json.

Tk must own the main thread, so recognition runs on a worker thread and talks to the window
through a queue (OverlayDisplay has the same update/finalize/close interface as TerminalDisplay).
"""
import json
import os
import queue
import re
import signal
import sys
import threading

MAX_LINES = 500
FONT_SIZE = 14
MIN_FONT, MAX_FONT = 8, 72
MIN_W, MIN_H = 200, 50
BG = "#1c1c1c"
FINAL_FG = "#ffffff"
LIVE_FG = "#a8a8a8"
FONTS = {
    "nt": {"ja": "Yu Gothic UI", "ko": "Malgun Gothic", None: "Microsoft YaHei UI"},
    "darwin": {"ja": "Hiragino Sans", "ko": "Apple SD Gothic Neo", None: "PingFang SC"},
    "linux": {"ja": "Noto Sans CJK JP", "ko": "Noto Sans CJK KR", None: "Noto Sans CJK SC"},
}


def font_family(lang, available, platform=None):
    """Pick a CJK font suited to the language; Tk's default font if it is not installed."""
    platform = platform or ("nt" if os.name == "nt" else sys.platform if sys.platform == "darwin" else "linux")
    table = FONTS[platform]
    name = table.get(lang, table[None])
    return name if name in available else "TkDefaultFont"


def initial_geometry(screen_w, screen_h, line_height, lines=3):
    """Bottom-centred bar, half the screen wide, tall enough for `lines` lines."""
    width = int(screen_w * 0.5)
    height = line_height * lines + 24
    x = (screen_w - width) // 2
    y = screen_h - height - int(screen_h * 0.08)   # stay clear of the taskbar / dock
    return width, height, x, y


def saved_geometry(value, screen_w, screen_h):
    """'WxH+X+Y' from the settings file, or None if malformed or off-screen
    (e.g. it was saved on a monitor that is no longer connected)."""
    m = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", str(value or ""))
    if not m:
        return None
    w, h, x, y = map(int, m.groups())
    if w < MIN_W or h < MIN_H or x + w < 50 or y < 0 or x > screen_w - 50 or y > screen_h - 30:
        return None
    return f"{w}x{h}+{x}+{y}"


def load_settings(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def save_settings(path, settings):
    if path is None:
        return
    try:
        path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    except OSError:
        pass


class OverlayDisplay:
    """Thread-safe display: forwards everything to the caption window (and to `echo`)."""

    def __init__(self, echo=None):
        self.echo = echo
        self.queue = queue.Queue()

    def ready(self):
        if self.echo:
            self.echo.ready()
        self.queue.put(("ready", ""))

    def update(self, text):
        if self.echo:
            self.echo.update(text)
        self.queue.put(("live", text))

    def finalize(self, text, when=None, gap=0.0):
        if self.echo:
            self.echo.finalize(text, when=when, gap=gap)
        self.queue.put(("final", text))

    def close(self):
        if self.echo:
            self.echo.close()
        self.queue.put(("close", ""))


class CaptionWindow:
    def __init__(self, root, display, stop, lang="auto", settings_path=None, font_size=None):
        import tkinter as tk
        import tkinter.font as tkfont

        self.tk = tk
        self.root, self.display, self.stop = root, display, stop
        self.settings_path = settings_path
        settings = load_settings(settings_path) if settings_path else {}
        self.has_final = False
        self.alpha = _clamp(settings.get("alpha"), 0.2, 1.0, 0.85)
        self.topmost = tk.BooleanVar(value=bool(settings.get("topmost", True)))

        root.overrideredirect(True)
        root.configure(bg=BG)
        root.attributes("-topmost", self.topmost.get())
        root.attributes("-alpha", self.alpha)

        family = font_family(lang, set(tkfont.families(root)))
        size = font_size if font_size else settings.get("font_size")
        self.font = tkfont.Font(root, family=family, size=int(_clamp(size, MIN_FONT, MAX_FONT, FONT_SIZE)))
        cjk = lang in ("zh", "ja", "ko", "yue")
        self.text = tk.Text(root, bg=BG, fg=FINAL_FG, font=self.font, bd=0, highlightthickness=0,
                            padx=16, pady=10, wrap="char" if cjk else "word", cursor="fleur",
                            spacing1=2, spacing3=2)
        self.text.tag_configure("final", foreground=FINAL_FG)
        self.text.tag_configure("live", foreground=LIVE_FG)
        self.text.mark_set("live", "end-1c")
        self.text.mark_gravity("live", "left")
        self.text.pack(fill="both", expand=True)
        self._set_live("正在加载模型…")

        grip = tk.Label(root, text="◢", bg=BG, fg="#666666", cursor="bottom_right_corner", bd=0)
        grip.place(relx=1.0, rely=1.0, anchor="se")
        grip.bind("<ButtonPress-1>", self._start)
        grip.bind("<B1-Motion>", self._resize)

        # The Text widget is read-only: swallow edits/selection, keep the built-in wheel scrolling.
        self.text.bind("<Key>", lambda e: "break")
        self.text.bind("<ButtonPress-1>", self._start)
        self.text.bind("<B1-Motion>", self._move)
        self.text.bind("<Double-Button-1>", lambda e: "break")
        self.text.bind("<Triple-Button-1>", lambda e: "break")
        for seq, step in (("<Control-MouseWheel>", None), ("<Control-Button-4>", 1), ("<Control-Button-5>", -1)):
            self.text.bind(seq, lambda e, s=step: self._zoom(s if s else (1 if e.delta > 0 else -1)))

        self.menu = tk.Menu(root, tearoff=False)
        self.menu.add_command(label="字号 +   (Ctrl+滚轮)", command=lambda: self._zoom(1))
        self.menu.add_command(label="字号 -", command=lambda: self._zoom(-1))
        self.menu.add_command(label="更透明", command=lambda: self._fade(-0.1))
        self.menu.add_command(label="更不透明", command=lambda: self._fade(0.1))
        self.menu.add_checkbutton(label="窗口置顶", variable=self.topmost,
                                  command=lambda: root.attributes("-topmost", self.topmost.get()))
        self.menu.add_command(label="回到最新", command=lambda: self.text.see("end"))
        self.menu.add_command(label="重置位置、大小和字号", command=self.reset)
        self.menu.add_separator()
        self.menu.add_command(label="退出", command=stop.set)
        for widget in (self.text, grip):
            widget.bind("<Button-3>", self._popup)
            widget.bind("<Button-2>" if sys.platform == "darwin" else "<Control-Button-1>", self._popup)

        root.update_idletasks()
        geometry = saved_geometry(settings.get("geometry"), root.winfo_screenwidth(), root.winfo_screenheight())
        root.geometry(geometry or self._default_geometry())
        root.minsize(MIN_W, MIN_H)
        self._poll()

    def _default_geometry(self):
        w, h, x, y = initial_geometry(self.root.winfo_screenwidth(), self.root.winfo_screenheight(),
                                      self.font.metrics("linespace") + 4)
        return f"{w}x{h}+{x}+{y}"

    def reset(self):
        self.font.configure(size=FONT_SIZE)
        self.root.geometry(self._default_geometry())
        self.text.see("end")

    def settings(self):
        return {"geometry": self.root.geometry(), "font_size": self.font.cget("size"),
                "alpha": round(self.alpha, 2), "topmost": self.topmost.get()}

    # --- text -------------------------------------------------------------------------------
    def _following(self):
        return self.text.yview()[1] >= 0.999

    def _set_live(self, text):
        follow = self._following()
        self.text.delete("live", "end-1c")
        if text:
            self.text.insert("live", ("\n" if self.has_final else "") + text, "live")
        if follow:
            self.text.see("end")

    def _add_final(self, text):
        follow = self._following()
        self.text.delete("live", "end-1c")
        if text:
            self.text.insert("live", ("\n" if self.has_final else "") + text, "final")
            self.has_final = True
            self.text.mark_set("live", "end-1c")
            excess = int(self.text.index("end-1c").split(".")[0]) - MAX_LINES
            if excess > 0:
                self.text.delete("1.0", f"{excess + 1}.0")
        if follow:
            self.text.see("end")

    def content(self):
        return self.text.get("1.0", "end-1c")

    def handle(self, kind, text):
        if kind == "live":
            self._set_live(" ".join(text.split()))
        elif kind == "final":
            self._add_final(text)
        elif kind == "ready":
            self._set_live("" if self.has_final else "正在聆听…")
        elif kind == "close":
            self.stop.set()

    def _poll(self):
        try:
            while True:
                self.handle(*self.display.queue.get_nowait())
        except queue.Empty:
            pass
        if self.stop.is_set():
            save_settings(self.settings_path, self.settings())
            self.root.destroy()
            return
        self.root.after(50, self._poll)

    # --- window -----------------------------------------------------------------------------
    def _start(self, event):
        self._origin = (event.x_root, event.y_root, self.root.winfo_x(), self.root.winfo_y(),
                        self.root.winfo_width(), self.root.winfo_height())
        return "break"

    def _move(self, event):
        x0, y0, wx, wy, _, _ = self._origin
        self.root.geometry(f"+{wx + event.x_root - x0}+{wy + event.y_root - y0}")
        return "break"

    def _resize(self, event):
        x0, y0, _, _, w, h = self._origin
        self.root.geometry(f"{max(MIN_W, w + event.x_root - x0)}x{max(MIN_H, h + event.y_root - y0)}")
        return "break"

    def _zoom(self, step):
        self.font.configure(size=min(MAX_FONT, max(MIN_FONT, self.font.cget("size") + step)))
        self.text.see("end")
        return "break"

    def _fade(self, step):
        self.alpha = min(1.0, max(0.2, self.alpha + step))
        self.root.attributes("-alpha", self.alpha)

    def _popup(self, event):
        self.menu.tk_popup(event.x_root, event.y_root)
        return "break"


def _clamp(value, low, high, default):
    try:
        return min(high, max(low, float(value)))
    except (TypeError, ValueError):
        return default


def run_overlay(display, stop, target, lang="auto", settings_path=None, font_size=None):
    """Run `target` (the recognition loop) on a worker thread while Tk owns the main thread.
    Closing the window sets `stop`; an exception from the worker is re-raised here."""
    import tkinter as tk

    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(2)   # crisp text on high-DPI screens
        except (AttributeError, OSError):
            pass
    try:
        root = tk.Tk(className="caption")
    except tk.TclError as e:
        sys.exit(f"Cannot open the overlay window ({e}). Run without --overlay.")
    CaptionWindow(root, display, stop, lang=lang, settings_path=settings_path, font_size=font_size)

    errors = []

    def work():
        try:
            target()
        except BaseException as e:   # SystemExit from sys.exit() in the worker included
            errors.append(e)
        finally:
            display.close()

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    # Ctrl+C in the console: Tk's C loop never raises KeyboardInterrupt, so just ask to stop.
    previous = signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        root.mainloop()
    finally:
        signal.signal(signal.SIGINT, previous)
        stop.set()
        worker.join(timeout=5)
    if errors:
        raise errors[0]
