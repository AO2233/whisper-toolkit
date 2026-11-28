import threading
import time
import unittest
from unittest.mock import patch

import realtime


class FakeSpeaker:
    def __init__(self, id):
        self.id = self.name = id


class Frames:
    """Minimal stand-in for soundcard's (frames, channels) array: supports [:, 0]."""
    def __init__(self, value, n):
        self.value, self.n = value, n

    def __getitem__(self, key):
        return [self.value] * self.n


class FakeRecorder:
    def __init__(self, sc, name):
        self.sc, self.name = sc, name

    def __enter__(self):
        if self.name in self.sc.broken:
            raise RuntimeError(f"cannot open {self.name}")
        return self

    def __exit__(self, *exc):
        return False

    def record(self, numframes):
        time.sleep(0.002)
        if self.name in self.sc.broken:
            raise RuntimeError("device invalidated")
        return Frames(self.sc.tags[self.name], numframes)


class FakeMic:
    def __init__(self, sc, name):
        self.sc, self.name = sc, name

    def recorder(self, **kw):
        return FakeRecorder(self.sc, self.name)


class FakeSoundcard:
    def __init__(self):
        self.default = FakeSpeaker("A")
        self.tags = {"A": 1.0, "B": 2.0}
        self.broken = set()

    def default_speaker(self):
        return self.default

    def get_microphone(self, id, include_loopback):
        return FakeMic(self, id)


def wait_for(read, value, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        samples = read()
        if samples is not None and samples[0] == value:
            return True
    return False


@patch("realtime.os.name", "nt")
@patch("realtime.ctypes.windll", create=True)
class LoopbackTests(unittest.TestCase):
    def test_follows_default_output_change(self, _windll):
        sc = FakeSoundcard()
        logs = []
        capture, _, read = realtime.open_loopback(sc, poll=0.01, log=logs.append)
        with capture:
            self.assertTrue(wait_for(read, 1.0))
            sc.default = FakeSpeaker("B")
            self.assertTrue(wait_for(read, 2.0))
        self.assertIn("[audio] now capturing: B", logs)

    def test_explicit_device_ignores_default_change(self, _windll):
        sc = FakeSoundcard()
        capture, _, read = realtime.open_loopback(sc, FakeSpeaker("A"), poll=0.01, log=lambda m: None)
        with capture:
            self.assertTrue(wait_for(read, 1.0))
            sc.default = FakeSpeaker("B")
            self.assertFalse(wait_for(read, 2.0, timeout=0.2))

    def test_recovers_after_device_lost(self, _windll):
        sc = FakeSoundcard()
        logs = []
        capture, _, read = realtime.open_loopback(sc, poll=0.01, retry=0.01, log=logs.append)
        with capture:
            self.assertTrue(wait_for(read, 1.0))
            sc.broken.add("A")
            time.sleep(0.05)
            sc.broken.clear()
            sc.tags["A"] = 3.0
            self.assertTrue(wait_for(read, 3.0))
        self.assertTrue(any("lost" in m for m in logs))

    def test_first_open_failure_is_raised(self, _windll):
        sc = FakeSoundcard()
        sc.broken.add("A")
        capture, _, _ = realtime.open_loopback(sc, log=lambda m: None)
        with self.assertRaises(RuntimeError):
            with capture:
                pass

    def test_stops_thread_on_exit(self, _windll):
        sc = FakeSoundcard()
        before = set(threading.enumerate())
        capture, _, read = realtime.open_loopback(sc, log=lambda m: None)
        with capture:
            self.assertTrue(wait_for(read, 1.0))
            started = set(threading.enumerate()) - before
        self.assertEqual(len(started), 1)
        (thread,) = started
        thread.join(timeout=1.0)
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
