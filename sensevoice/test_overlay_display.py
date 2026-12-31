import gc
import json
import os
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import Mock

import overlay_display
from overlay_display import (CaptionWindow, OverlayDisplay, font_family, initial_geometry, saved_geometry,
                             watch_hotkey)


class HelperTests(unittest.TestCase):
    def test_font_follows_language_and_falls_back(self):
        self.assertEqual(font_family("ja", {"Yu Gothic UI"}, "nt"), "Yu Gothic UI")
        self.assertEqual(font_family("zh", {"Microsoft YaHei UI"}, "nt"), "Microsoft YaHei UI")
        self.assertEqual(font_family("ja", set(), "linux"), "TkDefaultFont")

    def test_bar_is_bottom_centred(self):
        w, h, x, y = initial_geometry(1920, 1080, 30)
        self.assertEqual((w, h), (960, 114))
        self.assertEqual(x, (1920 - w) // 2)
        self.assertLess(y + h, 1080)

    def test_saved_geometry_rejects_bad_or_offscreen_values(self):
        self.assertEqual(saved_geometry("800x100+560+900", 1920, 1080), "800x100+560+900")
        self.assertIsNone(saved_geometry(None, 1920, 1080))
        self.assertIsNone(saved_geometry("garbage", 1920, 1080))
        self.assertIsNone(saved_geometry("800x100+3000+900", 1920, 1080))   # monitor unplugged
        self.assertIsNone(saved_geometry("10x10+0+0", 1920, 1080))

    def test_display_forwards_to_queue_and_echo(self):
        echo = Mock()
        display = OverlayDisplay(echo=echo)
        display.update("途中")
        display.finalize("完成。", gap=1.0)
        display.close()
        echo.update.assert_called_once_with("途中")
        echo.finalize.assert_called_once_with("完成。", when=None, gap=1.0, translation=None)
        messages = [display.queue.get_nowait() for _ in range(3)]
        self.assertEqual(messages, [("live", "途中"), ("final", "完成。"), ("close", "")])


def _walk(widget):
    for child in widget.winfo_children():
        yield child
        yield from _walk(child)


@unittest.skipUnless(os.name == "nt", "global hotkey is Windows-only")
class HotkeyTests(unittest.TestCase):
    def test_hotkey_is_registered_and_released(self):
        first = watch_hotkey(lambda: None)
        if first is None:
            self.skipTest("Ctrl+Shift+H is taken by another program")
        try:
            self.assertIsNone(watch_hotkey(lambda: None))   # already held by `first`
        finally:
            first()
        time.sleep(0.2)
        again = watch_hotkey(lambda: None)
        self.assertIsNotNone(again)
        again()


class WindowTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as e:
            self.skipTest(f"no display: {e}")
        self.stop = threading.Event()
        self.window = CaptionWindow(self.root, OverlayDisplay(), self.stop, lang="ja")

    def tearDown(self):
        try:
            self.root.destroy()
        except tk.TclError:   # already destroyed by the window itself
            pass
        # Free Tk objects here on the main thread: Tk 8.6 aborts if a later test's worker thread collects them
        self.window = self.root = None
        gc.collect()

    def test_live_text_is_replaced_and_finals_kept(self):
        w = self.window
        w.handle("ready", "")
        self.assertEqual(w.content(), "正在聆听…")
        w.handle("live", "こんに")
        w.handle("live", "こんにちは")
        w.handle("final", "こんにちは。")
        w.handle("live", "次の")
        self.assertEqual(w.content(), "こんにちは。\n次の")
        w.handle("final", "")   # noise: live text dropped, history untouched
        self.assertEqual(w.content(), "こんにちは。")
        w.handle("final", "二番目。")
        self.assertEqual(w.content(), "こんにちは。\n二番目。")

    def test_history_is_trimmed(self):
        old = overlay_display.MAX_LINES
        overlay_display.MAX_LINES = 3
        try:
            for i in range(5):
                self.window.handle("final", f"line {i}")
        finally:
            overlay_display.MAX_LINES = old
        self.assertEqual(self.window.content(), "line 2\nline 3\nline 4")

    def test_settings_are_restored_and_cli_font_size_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlay.json"
            path.write_text(json.dumps({"geometry": "600x90+100+200", "font_size": 11,
                                        "alpha": 0.6, "topmost": False}), encoding="utf-8")
            self.root.destroy()
            self.root = tk.Tk()
            w = CaptionWindow(self.root, OverlayDisplay(), self.stop, settings_path=path)
            self.root.update_idletasks()
            self.assertEqual(w.settings(), {"geometry": "600x90+100+200", "font_size": 11,
                                            "alpha": 0.6, "topmost": False})
            w._zoom(1)
            self.stop.set()
            w._poll()   # saves on the way out
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["font_size"], 12)

            self.root = tk.Tk()
            self.stop.clear()
            w = CaptionWindow(self.root, OverlayDisplay(), self.stop, settings_path=path, font_size=9)
            self.assertEqual(w.font.cget("size"), 9)

    def test_corrupt_settings_fall_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "overlay.json"
            path.write_text("{not json", encoding="utf-8")
            self.root.destroy()
            self.root = tk.Tk()
            w = CaptionWindow(self.root, OverlayDisplay(), self.stop, settings_path=path)
            self.assertEqual(w.font.cget("size"), overlay_display.FONT_SIZE)

    def test_toggle_hides_and_shows(self):
        self.root.update()
        self.window.handle("toggle", "")
        self.assertEqual(self.root.state(), "withdrawn")
        self.window.handle("final", "隠れていても記録される。")
        self.window.handle("toggle", "")
        self.assertNotEqual(self.root.state(), "withdrawn")
        self.assertEqual(self.window.content(), "隠れていても記録される。")

    def test_popup_menu_opens_steps_and_closes(self):
        w = self.window
        self.root.update()
        size = w.font.cget("size")
        w.menu.show(100, 100)
        self.root.update()
        labels = [c for c in _walk(w.menu.top) if c.winfo_class() == "Label"]
        texts = [c.cget("text") for c in labels]
        for expected in ("字号", "透明度", "置顶", "回到最新", "重置布局", "隐藏", "退出"):
            self.assertIn(expected, texts)
        plus = next(c for c in labels if c.cget("text") == "+")
        plus.event_generate("<ButtonRelease-1>")
        self.assertEqual(w.font.cget("size"), size + 1)
        self.assertIn(str(size + 1), [c.cget("text") for c in labels])   # value refreshed in place
        w.handle("toggle", "")   # hiding the bar closes the menu
        self.assertIsNone(w.menu.top)

    def test_close_message_stops(self):
        self.window.handle("close", "")
        self.assertTrue(self.stop.is_set())


if __name__ == "__main__":
    unittest.main()
