"""Real-time ASR, following sherpa-onnx's simulate-streaming-sense-voice-microphone.py:
audio -> Silero VAD -> SenseVoiceSmall (GPU). While speech is active the buffer is
re-decoded every 0.2 s (live text); when VAD closes a segment it is decoded once more
and finalized. Finalized lines are also appended to transcripts/realtime-*.txt.

Usage:
  realtime.cmd [--system] [--lang auto|zh|en|ja|ko|yue] [--device N|name] [--list-devices] [--cpu]
               [--overlay]   (floating caption window, see overlay_display.py)
               [--translate [zh|en|ja]]   (show each sentence with its translation, see translate.py)
"""
import argparse
import contextlib
import ctypes
import os
import queue
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from asr import (NANO_DIR, AutoGain, ROOT, SR, VAD_MODEL, add_cuda_dll_dirs, clean_text, load_nano,
                 load_sensevoice, refine)
from terminal_display import TerminalDisplay


def is_noise(text):
    """Punctuation-only results ('.', '。') come from noise between sentences."""
    return not re.search(r"\w", text)


def open_mic(sd, device):
    """Callback-based input stream (works on every Windows host API). Returns (stream, rate, read)."""
    try:
        sd.check_input_settings(device=device, channels=1, dtype="float32", samplerate=SR)
        rate = SR
    except Exception:
        rate = int(sd.query_devices(device)["default_samplerate"])
    q = queue.Queue()
    stream = sd.InputStream(device=device, channels=1, dtype="float32", samplerate=rate,
                            blocksize=int(0.1 * rate), callback=lambda d, *_: q.put(d[:, 0].copy()))

    def read():
        try:
            return q.get(timeout=0.5)   # timeout keeps Ctrl+C responsive on Windows
        except queue.Empty:
            return None
    return stream, rate, read


def open_loopback(sc, speaker=None, poll=1.0, retry=1.0, log=None):
    """WASAPI loopback of a speaker: what the PC plays, independent of volume/mute.
    Recorded on its own thread (as the official example does for the mic): if decoding/display
    ever stalls the main loop, the WASAPI buffer would overflow and audio would be lost.

    speaker=None follows the system default output: it is re-checked every `poll` seconds and
    the recorder reopens on the new device (e.g. Windows switched to a monitor's HDMI audio).
    If the device disappears mid-run, recording retries every `retry` seconds."""
    rate, block = 48000, 4800
    q = queue.Queue()
    stop = threading.Event()
    opened = threading.Event()
    first_error = []
    log = log or (lambda msg: print(msg, file=sys.stderr, flush=True))

    def source_of(spk):
        if os.name == "nt":
            return str(spk.name)
        return f"{spk.id}.monitor"   # PulseAudio/PipeWire monitor source of the sink

    def record(spk):
        """Record from spk until stop, or until the default output changes (follow mode)."""
        with sc.get_microphone(id=source_of(spk), include_loopback=True).recorder(
                samplerate=rate, channels=1, blocksize=block) as rec:
            opened.set()
            checked = time.monotonic()
            while not stop.is_set():
                q.put(rec.record(numframes=block)[:, 0])
                if speaker is None and time.monotonic() - checked >= poll:
                    checked = time.monotonic()
                    if sc.default_speaker().id != spk.id:
                        return

    def run():
        if os.name == "nt":
            ctypes.windll.ole32.CoInitializeEx(None, 0)   # COM is per-thread; WASAPI needs it
        current = None
        while not stop.is_set():
            try:
                spk = speaker or sc.default_speaker()
                if current is not None and spk.id != current.id:
                    log(f"[audio] now capturing: {spk.name}")
                current = spk
                record(spk)
            except Exception as e:
                if not opened.is_set():
                    first_error.append(e)
                    opened.set()
                    return
                log(f"[audio] {current.name if current else 'output device'} lost ({e}); retrying...")
                stop.wait(retry)

    @contextlib.contextmanager
    def capture():
        t = threading.Thread(target=run, daemon=True)
        t.start()
        opened.wait()
        if first_error:
            raise first_error[0]
        try:
            yield
        finally:
            stop.set()

    def read():
        try:
            return q.get(timeout=0.5)
        except queue.Empty:
            return None
    return capture(), rate, read


def main():
    ap = argparse.ArgumentParser(description="SenseVoice real-time transcription")
    ap.add_argument("--system", action="store_true", help="transcribe PC audio output instead of a microphone")
    ap.add_argument("--device", default=None, help="mic index/name, or speaker name with --system")
    ap.add_argument("--list-devices", action="store_true")
    ap.add_argument("--lang", default="auto", choices=["auto", "zh", "en", "ja", "ko", "yue"])
    ap.add_argument("--cpu", action="store_true", help="run on CPU (INT8 model, no Fun-ASR-Nano)")
    ap.add_argument("--nano", action="store_true",
                    help="re-decode finished sentences with Fun-ASR-Nano (slower, ~6 GB more VRAM)")
    ap.add_argument("--fast", action="store_true", help=argparse.SUPPRESS)   # the default now; still accepted
    ap.add_argument("--silence", type=float, default=0.5, help="pause (s) that ends a sentence")
    ap.add_argument("--outdir", default=str(ROOT / "transcripts"))
    ap.add_argument("--overlay", action="store_true", help="also show captions in a floating window")
    ap.add_argument("--font-size", type=int, default=None,
                    help="overlay font size in points (default: last used, else 14)")
    ap.add_argument("--translate", nargs="?", const="zh", choices=["zh", "en", "ja"],
                    help="translate every sentence (default target: zh)")
    args = ap.parse_args()

    if args.list_devices:
        list_devices()
        return

    if args.nano and not args.cpu and not NANO_DIR.exists():
        sys.exit("缺少 Nano 模型，运行 python scripts/download_models.py --only nano")

    stop = threading.Event()
    if args.overlay:
        from overlay_display import OverlayDisplay, run_overlay
        display = OverlayDisplay(echo=TerminalDisplay())
        run_overlay(display, stop, lambda: run(args, display, stop), lang=args.lang,
                    settings_path=ROOT / ("overlay-translate.json" if args.translate else "overlay.json"), font_size=args.font_size,
                    translate=args.translate)
    else:
        run(args, TerminalDisplay(), stop)


def list_devices():
    import sounddevice as sd
    import soundcard as sc

    print("Microphones (probed; 'unavailable' = nothing connected behind that port):")
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0:
            try:
                with sd.InputStream(device=i, channels=1, dtype="float32",
                                    samplerate=d["default_samplerate"], callback=lambda *a: None):
                    pass
                state = "ok"
            except Exception:
                state = "unavailable"
            name = " ".join(d["name"].split())
            print(f"  {i:3}  {state:11}  {name}  [{sd.query_hostapis(d['hostapi'])['name']}]")
    print("Speakers (--system --device <name>):")
    for s in sc.all_speakers():
        print(f"       {s.name}")


def run(args, display, stop):
    """Recognition loop; returns when `stop` is set or on Ctrl+C."""
    import sounddevice as sd
    import soundcard as sc

    if args.system:
        speaker = None   # follow the system default output
        if args.device:
            speaker = next((s for s in sc.all_speakers() if args.device.lower() in s.name.lower()), None)
            if speaker is None:
                sys.exit(f"No speaker matching '{args.device}' (see --list-devices)")
        capture, rate, read = open_loopback(sc, speaker)
        source = (f"system audio: {speaker.name}" if speaker
                  else f"system audio (default, follows changes): {sc.default_speaker().name}")
    else:
        device = args.device
        if device is None:
            device = sd.default.device[0]
            if device is None or device < 0:
                sys.exit("No default microphone. Pick one with --device (see --list-devices).")
        elif device.isdigit():
            device = int(device)
        capture, rate, read = open_mic(sd, device)
        source = f"mic: {sd.query_devices(device)['name']}"

    provider = "cpu" if args.cpu else "cuda"
    if provider == "cuda":
        add_cuda_dll_dirs()

    import numpy as np
    import sherpa_onnx

    translator = None
    if args.translate:
        from translate import TranslatingDisplay, Translator
        translator = Translator(args.translate, cpu=args.cpu)   # loads while the recognizer does

    recognizer, _ = load_sensevoice(sherpa_onnx, provider, args.lang, int8=args.cpu)
    # SenseVoice (~25 ms) for live and finished text; --nano re-decodes finished sentences (~0.5-2 s)
    nano = load_nano(sherpa_onnx, provider) if args.nano and not args.cpu else None

    if translator:
        translator.wait_ready()

    config = sherpa_onnx.VadModelConfig()
    config.silero_vad.model = str(VAD_MODEL)
    config.silero_vad.threshold = 0.5
    config.silero_vad.min_silence_duration = args.silence   # official example: 0.1 (splits sentences mid-way)
    config.silero_vad.min_speech_duration = 0.25
    config.silero_vad.max_speech_duration = 20
    config.sample_rate = SR
    window_size = config.silero_vad.window_size
    vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=100)

    resampler = None
    if rate != SR:
        import soxr
        resampler = soxr.ResampleStream(rate, SR, 1, dtype="float32")

    out_dir = Path(args.outdir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"realtime-{datetime.now():%Y%m%d-%H%M%S}.txt"

    agc = AutoGain()
    preroll = int(0.5 * SR)   # audio kept before speech onset; VAD fires after the first syllable
    buffer = np.zeros(0, dtype=np.float32)
    # history: everything fed to the VAD, hist[0] is absolute sample hist_base. VAD segments carry
    # their absolute start (front.start), so the pre-roll is cut from history at the true onset,
    # independent of how late is_speech_detected() fires.
    hist = np.zeros(0, dtype=np.float32)
    hist_base = 0
    live_from = 0   # absolute sample where the live (in-progress) text starts
    started = False
    started_time = None
    last_speech_end = None

    def cut(start, end=None):
        a = max(start - hist_base, 0)
        return hist[a:] if end is None else hist[a:max(end - hist_base, a)]

    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(capture)
        except Exception as e:
            sys.exit(f"Cannot open {source}: {e}\n"
                     "Nothing is connected behind this device. Run with --list-devices and pick one marked 'ok'.")
        fout = stack.enter_context(open(out_file, "a", encoding="utf-8"))

        def record(text, when, translation=None):
            fout.write(f"[{when:%H:%M:%S}] {text}\n" + (f"{' ' * 11}{translation}\n" if translation else ""))
            fout.flush()

        if translator:
            display = TranslatingDisplay(display, translator)
        display.ready()
        try:
            while not stop.is_set():
                samples = read()
                if samples is None:
                    continue
                if resampler is not None:
                    samples = resampler.resample_chunk(samples)
                samples = agc(samples)

                buffer = np.concatenate([buffer, samples])
                while len(buffer) >= window_size:
                    win, buffer = buffer[:window_size], buffer[window_size:]
                    vad.accept_waveform(win)
                    hist = np.concatenate([hist, win])
                    if not started and vad.is_speech_detected():
                        started = True
                        started_time = time.time()
                        # detection lags the onset by ~min_speech_duration
                        live_from = hist_base + len(hist) - int(config.silero_vad.min_speech_duration * SR) - preroll

                if not started and len(hist) > 2 * preroll:
                    hist_base += len(hist) - 2 * preroll
                    hist = hist[-2 * preroll:]

                if started and time.time() - started_time > 0.2:
                    stream = recognizer.create_stream()
                    stream.accept_waveform(SR, cut(live_from))
                    recognizer.decode_stream(stream)
                    text = clean_text(stream.result.text)
                    if text and translator:
                        display.update(text, lang=stream.result.lang.strip("<|>"))
                    elif text:
                        display.update(text)
                    started_time = time.time()

                while not vad.empty():
                    # the VAD segment starts a little after the real onset (first syllable gets
                    # dropped), so decode it with pre-roll taken from history
                    seg_start = vad.front.start
                    seg_end = seg_start + len(vad.front.samples)
                    vad.pop()
                    stream = recognizer.create_stream()
                    seg = cut(seg_start - preroll, seg_end)
                    stream.accept_waveform(SR, seg)
                    recognizer.decode_stream(stream)
                    text = refine(nano, stream.result, seg)
                    if is_noise(text):
                        text = ""
                    if text:
                        when = datetime.now()
                        gap = 0.0 if last_speech_end is None else (seg_start - last_speech_end) / SR
                        if translator:
                            display.finalize(text, when=when, gap=gap, record=record,
                                             lang=stream.result.lang.strip("<|>"))
                        else:
                            record(text, when)
                            display.finalize(text, when=when, gap=gap)
                        last_speech_end = seg_end
                    else:
                        display.finalize("")
                    started = False
                    started_time = None
        except KeyboardInterrupt:
            pass
        finally:
            display.close()
    print(f"Saved: {out_file}")


if __name__ == "__main__":
    main()
