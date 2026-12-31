"""Sentence translation for --translate: Hy-MT3-7B in a local llama.cpp server (Vulkan, any GPU).

Recognition is never blocked: finished sentences are translated on a worker thread, in order,
and shown together with their translation in one step. While someone is speaking, the unfinished
sentence is translated again and again (~0.1-0.2 s each) if the display can show it.
"""
import atexit
import collections
import json
import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

from asr import MODELS

MODEL = MODELS / "Hy-MT3-7B" / "Hy-MT3-7B-Q4_K_M.gguf"
SERVER_DIR = MODELS / ("llama.cpp-win" if os.name == "nt" else "llama.cpp-linux")
SERVER = SERVER_DIR / ("llama-server.exe" if os.name == "nt" else "llama-server")
TARGETS = {"zh": "中文", "en": "英语", "ja": "日语"}
# Prompts from the model card, without and with context.
PROMPT = "将以下文本翻译为{target}，注意只需要输出翻译后的结果，不要额外解释：\n\n{text}"
CONTEXT_PROMPT = ("【背景信息】\n{context}\n\n请结合背景信息将以下文本翻译为{target}，"
                  "注意只需要输出翻译后的结果，不要额外解释。\n\n【待翻译文本】\n{text}")
# Previous sentences given as context (who is meant, tone, names). On Japanese dialogue (BSD test set,
# 482 sentences) chrF was 46.6 / 46.9 / 47.1 / 47.2 / 47.2 with 0 / 1 / 3 / 5 / 8, at about equal speed.
CONTEXT = 5
LIVE_INTERVAL = 0.4   # seconds between two translations of the sentence being spoken
_KANA_HANGUL = re.compile(r"[぀-ヿ가-힣]")


def needs_translation(text, lang, target):
    """False if the sentence is already in the target language. SenseVoice can tag a Japanese or
    Korean sentence as Chinese, so for Chinese the script is checked too."""
    if lang != target:
        return True
    return target == "zh" and bool(_KANA_HANGUL.search(text))


def pick_device(listing):
    """From `llama-server --list-devices`: the NVIDIA GPU, else the first one. Without an explicit
    device llama.cpp splits the model over all GPUs, including a slow integrated one."""
    devices = re.findall(r"^\s*(\w+\d+): (.+)$", listing, re.MULTILINE)
    return next((d for d, name in devices if "NVIDIA" in name), devices[0][0] if devices else None)


def _kill_with_parent(process):
    """Windows: end the server even if this process is killed (it would keep ~5 GB of VRAM)."""
    import ctypes
    from ctypes import wintypes

    class Limits(ctypes.Structure):   # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD),
                    ("sizes", ctypes.c_size_t * 2), ("active", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("classes", wintypes.DWORD * 2),
                    ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL("kernel32")
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    job = wintypes.HANDLE(kernel.CreateJobObjectW(None, None))
    limits = Limits(flags=0x2000)   # KILL_ON_JOB_CLOSE; the handle closes when this process ends
    kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    kernel.AssignProcessToJobObject(job, wintypes.HANDLE(int(process._handle)))


class Translator:
    def __init__(self, target, cpu=False):
        for path in (MODEL, SERVER):
            if not path.exists():
                sys.exit(f"缺少翻译模型：{path}\n运行 python scripts/download_models.py --only translate")
        self.target = target
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never via a system proxy
        device = None if cpu else pick_device(subprocess.run(
            [str(SERVER), "--list-devices"], capture_output=True, text=True, errors="replace").stdout)
        self.log = tempfile.TemporaryFile()
        # Own process group: Ctrl+C must not kill the server before the last sentence is translated.
        group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                 else {"start_new_session": True})
        self.process = subprocess.Popen(
            [str(SERVER), "-m", str(MODEL), "--host", "127.0.0.1", "--port", str(port), "--offline",
             "-c", "2048", "-np", "1", "--device", device or "none", "-ngl", "99" if device else "0"],
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log, **group)
        atexit.register(self.close)
        if os.name == "nt":
            _kill_with_parent(self.process)

    def wait_ready(self, timeout=120):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.process.poll() is None:
            try:
                with self.http.open(self.url + "/health", timeout=2):
                    # The first requests of each length are slow (GPU shaders); get them over with now.
                    for text in ("Hello.", "Nice to meet you, how are you today?", "It is a long story. " * 6):
                        self.translate(text)
                    return
            except OSError:
                time.sleep(0.2)
        self.close()
        self.log.seek(0)
        tail = self.log.read().decode("utf-8", "replace").splitlines()[-8:]
        sys.exit("翻译模型启动失败：\n" + "\n".join(tail))

    def translate(self, text, context=()):
        prompt = (CONTEXT_PROMPT if context else PROMPT).format(
            target=TARGETS[self.target], text=text, context="\n".join(context))
        body = {"messages": [{"role": "user", "content": prompt}],
                "temperature": 0, "repeat_penalty": 1.05, "max_tokens": 400}
        request = urllib.request.Request(self.url + "/v1/chat/completions", json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
        with self.http.open(request, timeout=15) as response:
            reply = json.load(response)
        return " ".join(reply["choices"][0]["message"]["content"].split())

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()


class TranslatingDisplay:
    """Display wrapper: finalize() returns at once; the sentence stays in the live line until its
    translation is ready, then both are committed together, so history changes once per sentence."""

    def __init__(self, display, translator):
        self.display, self.translator = display, translator
        self.lock = threading.Lock()   # the recognition loop and the worker both draw
        self.jobs = queue.Queue()
        self.context = collections.deque(maxlen=CONTEXT)
        self.show_live = getattr(display, "update_translation", None)   # the overlay has room for it
        self.live, self.live_lang = "", None   # sentence being spoken now; redrawn after a commit
        self.closed = False
        self.worker = threading.Thread(target=self._work, daemon=True)
        self.worker.start()

    def ready(self):
        self.display.ready()

    def update(self, text, lang=None):
        with self.lock:
            self.live, self.live_lang = text, lang
            self.display.update(text)

    def finalize(self, text, when=None, gap=0.0, lang=None, record=None):
        with self.lock:
            self.live = ""
            if text:
                self.display.update(text)
            else:
                self.display.finalize("")
        if text:
            self.jobs.put((text, when, gap, lang, record))

    def _translate(self, text, lang):
        """None if there is nothing to translate or it failed (the original is kept either way)."""
        if self.closed or not needs_translation(text, lang, self.translator.target):
            return None
        try:
            return self.translator.translate(text, self.context) or None
        except (OSError, ValueError, KeyError):
            return None

    def _translate_live(self, done):
        """Translate the unfinished sentence if it changed since `done`; returns what was translated."""
        with self.lock:
            text, lang = self.live, self.live_lang
        if text == done or not re.search(r"\w", text):
            return done
        translation = self._translate(text, lang)
        with self.lock:
            if self.live:   # still speaking; a finished sentence gets its final translation instead
                self.show_live((translation or "").rstrip("。.").rstrip())
        return text

    def _work(self):
        done = None
        while True:
            try:   # finished sentences first, the live one in between
                job = self.jobs.get(timeout=LIVE_INTERVAL if self.show_live else None)
            except queue.Empty:
                done = self._translate_live(done)
                continue
            if job is None:
                return
            text, when, gap, lang, record = job
            translation = self._translate(text, lang)
            self.context.append(text)
            with self.lock:
                if record:
                    record(text, when, translation)
                self.display.finalize(text, when=when, gap=gap, translation=translation)
                if self.live:
                    self.display.update(self.live)

    def close(self):
        """Finish the pending sentences (without translation if that takes too long)."""
        self.jobs.put(None)
        self.worker.join(timeout=3)
        self.closed = True
        self.translator.close()   # makes a request still in flight fail right away
        self.worker.join()
        self.display.close()
