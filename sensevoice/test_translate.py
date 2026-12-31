import gc
import threading
import time
import tkinter as tk
import unittest

from overlay_display import BilingualWindow, OverlayDisplay
from terminal_display import TerminalDisplay
from test_terminal_display import WHEN, TerminalStream
from translate import LIVE_INTERVAL, TranslatingDisplay, needs_translation, pick_device


class FakeTranslator:
    target = "zh"

    def __init__(self):
        self.go = threading.Event()
        self.requests = []
        self.closed = False

    def translate(self, text, context=()):
        self.go.wait(10)
        self.requests.append((text, list(context)))
        if self.closed or text == "fail":
            raise OSError("server gone")
        return f"译:{text}"

    def close(self):
        self.closed = True
        self.go.set()


class RecordingDisplay:
    def __init__(self):
        self.calls = []

    def update(self, text):
        self.calls.append(("live", text))

    def finalize(self, text, when=None, gap=0.0, translation=None):
        self.calls.append(("final", text, translation))

    def close(self):
        self.calls.append(("close",))


class TranslateTests(unittest.TestCase):
    def test_same_language_is_not_translated(self):
        self.assertFalse(needs_translation("今天很好。", "zh", "zh"))
        self.assertTrue(needs_translation("今日はいい。", "zh", "zh"))   # Japanese tagged as Chinese
        self.assertTrue(needs_translation("今日系好好。", "yue", "zh"))
        self.assertFalse(needs_translation("今日はいい。", "ja", "ja"))

    def test_discrete_gpu_is_preferred(self):
        listing = "Available devices:\n  Vulkan0: AMD Radeon(TM) Graphics (1 MiB)\n  Vulkan1: NVIDIA GeForce (2 MiB)\n"
        self.assertEqual(pick_device(listing), "Vulkan1")
        self.assertEqual(pick_device("  Vulkan0: AMD Radeon RX (1 MiB)\n"), "Vulkan0")
        self.assertIsNone(pick_device("Available devices:\n"))

    def test_pairs_are_committed_in_order_and_live_text_is_restored(self):
        inner, translator, saved = RecordingDisplay(), FakeTranslator(), []
        display = TranslatingDisplay(inner, translator)
        record = lambda text, when, translation: saved.append((text, translation))   # noqa: E731
        display.finalize("一", lang="ja", record=record)
        display.finalize("fail", lang="ja", record=record)
        display.finalize("中文", lang="zh", record=record)
        display.update("次の")
        self.assertNotIn("final", [c[0] for c in inner.calls])   # nothing committed while translating
        translator.go.set()
        display.close()
        self.assertEqual(saved, [("一", "译:一"), ("fail", None), ("中文", None)])
        self.assertEqual(inner.calls[-3:], [("final", "中文", None), ("live", "次の"), ("close",)])

    def test_previous_sentences_are_the_context(self):
        translator = FakeTranslator()
        translator.go.set()
        display = TranslatingDisplay(RecordingDisplay(), translator)
        for i in range(8):
            display.finalize(str(i), lang="ja")
        display.close()
        self.assertEqual(translator.requests[0], ("0", []))
        self.assertEqual(translator.requests[7], ("7", ["2", "3", "4", "5", "6"]))

    def test_unfinished_sentence_is_translated_while_speaking(self):
        class LiveDisplay(RecordingDisplay):
            def update_translation(self, text):
                self.calls.append(("live translation", text))
                shown.set()

        shown, inner, translator = threading.Event(), LiveDisplay(), FakeTranslator()
        translator.go.set()
        display = TranslatingDisplay(inner, translator)
        display.update("。", lang="ja")   # punctuation only: nothing to translate yet
        time.sleep(LIVE_INTERVAL * 1.5)
        self.assertEqual(translator.requests, [])
        display.update("こんにちは。", lang="ja")
        self.assertTrue(shown.wait(5))
        time.sleep(LIVE_INTERVAL * 1.5)
        self.assertEqual(len(translator.requests), 1)   # unchanged text is not translated again
        display.finalize("こんにちは！", lang="ja")
        display.close()
        self.assertIn(("live translation", "译:こんにちは"), inner.calls)
        self.assertEqual(inner.calls[-2], ("final", "こんにちは！", "译:こんにちは！"))

    def test_close_keeps_sentences_that_were_not_translated_in_time(self):
        inner = RecordingDisplay()
        display = TranslatingDisplay(inner, FakeTranslator())   # never answers
        display.finalize("一", lang="ja")
        display.finalize("二", lang="ja")
        display.close()
        self.assertEqual([c for c in inner.calls if c[0] == "final"], [("final", "一", None), ("final", "二", None)])

    def test_terminal_prints_translation_below_the_original(self):
        stream = TerminalStream()
        display = TerminalDisplay(stream)
        display.ansi = False
        display.finalize("こんにちは。", when=WHEN, translation="你好。")
        self.assertEqual(stream.getvalue(), "18:04:44  こんにちは。\n          你好。\n")


class BilingualWindowTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as e:
            self.skipTest(f"no display: {e}")
        self.window = BilingualWindow(self.root, OverlayDisplay(), threading.Event(), lang="zh")
        self.root.update()

    def tearDown(self):
        self.root.destroy()
        self.window = self.root = None
        gc.collect()   # as in test_overlay_display: free Tk objects on the main thread

    def state(self):
        w = self.window
        self.root.update()
        return w.content(), w.text.yview(), w.text.winfo_height(), self.root.geometry()

    def test_live_text_never_moves_the_history(self):
        w = self.window
        for i in range(12):
            w.handle("pair", (f"原文 {i}", f"译文 {i}"))
        before = self.state()
        for n in (1, 40, 400):
            w.handle("live", "あ" * n)
            w.handle("live_translation", "啊" * n)
            self.assertEqual(self.state(), before)
            self.assertEqual([label.cget("text") for label in w.live], ["あ" * n, "啊" * n])
        self.assertEqual([label.cget("anchor") for label in w.live], ["sw", "sw"])   # too long: the end is shown
        w.handle("final", "")
        self.assertEqual((w.content(), [label.cget("text") for label in w.live]), (before[0], ["", ""]))

    def test_rows_are_aligned_and_do_not_overlap(self):
        w = self.window
        w.handle("pair", ("長い原文" * 40, "短"))
        w.handle("pair", ("短", "很长的译文" * 40))
        w.handle("final", "再见。")
        self.assertEqual(w.content()[2], ("再见。", ""))
        for size in ("900x300", "500x300"):
            self.root.geometry(size)
            self.root.update()
            boxes = [[w.text.bbox(item) for item in row[:2]] for row in w.rows]
            for original, translation in boxes[:2]:
                self.assertEqual(original[1] - w.drops[0], translation[1] - w.drops[1])
                self.assertLess(original[2], translation[0])   # columns stay apart
            width, lefts = w._columns()   # the live area follows the same columns
            self.assertEqual([(label.winfo_x(), label.winfo_width()) for label in w.live],
                             [(left, width) for left in lefts])
            for row, following in zip(boxes, boxes[1:]):
                self.assertLessEqual(max(box[3] for box in row), following[0][1])

    def test_new_rows_do_not_pull_back_a_reader(self):
        w = self.window
        for i in range(30):
            w.handle("pair", (f"原文 {i}", f"译文 {i}"))
        self.root.update()
        self.assertTrue(w._following())
        for _ in range(8):
            w._scroll(-1)
        top = w.text.canvasy(0)
        w.handle("pair", ("新", "新"))
        self.assertEqual(w.text.canvasy(0), top)
        w.to_end()
        self.root.geometry("400x120")   # a smaller window still shows the newest row
        self.root.update()
        self.assertTrue(w._following())

    def test_cut_line_is_hidden_without_touching_the_next_row(self):
        w = self.window
        self.root.geometry("900x200")
        self.root.update()
        w.handle("pair", ("長い原文" * 30, "短"))
        for _ in range(3):
            w.handle("pair", ("なるほど。", "原来如此。"))
        self.root.update()
        first, following = w.rows[0], w.rows[1]
        for top in range(int(first[2]), int(first[3]), 5):
            w.text.yview_moveto(top / float(w.text.cget("scrollregion").split()[3]))
            w._cover()
            for cover, item in zip(w.covers, following):
                self.assertLessEqual(w.text.coords(cover)[3], max(w.text.canvasy(0), w.text.bbox(item)[1]))

    def test_zoom_and_reset_apply_to_both_columns(self):
        w = self.window
        w._zoom(5)
        for change in (lambda: None, w.reset):
            change()
            size = w.font.cget("size")
            self.assertEqual((w.original_font.cget("size"), w.translation_font.cget("size")), (size, round(size * 0.85)))


if __name__ == "__main__":
    unittest.main()
