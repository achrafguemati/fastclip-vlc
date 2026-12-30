"""Tests for the FastClip helper and VLC panel.

Run from the fastclip-vlc folder:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import select
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fastclip_worker as fw  # noqa: E402

try:
    from lupa import LuaRuntime
except ImportError:  # Lua panel tests are skipped if lupa is missing
    LuaRuntime = None


# ---------------------------------------------------------------------------
# Helper test doubles
# ---------------------------------------------------------------------------

class FakeRc:
    def __init__(self, now=0):
        self.now = now
        self.seeks = []
        self.seek_percent_calls = []
        self.on_new_input = None
        self.last_uri = None
        self.paused = False
        self.length = 100
        self.frames = 0
        self.rate = 1.0
        self.speed_calls = []
        self.start_cli_calls = 0
        self.start_cli_ok = False

    def start_lua_cli(self):
        self.start_cli_calls += 1
        return self.start_cli_ok

    def get_time(self):
        return self.now

    def seek(self, seconds):
        self.seeks.append(seconds)

    def get_length(self):
        return self.length

    def is_paused(self):
        return self.paused

    def pause_if_playing(self):
        if self.paused:
            return False
        self.paused = True
        return True

    def pause_now(self):
        self.paused = True

    def seek_percent(self, percent):
        self.seek_percent_calls.append(percent)
        self.now = int(self.length * percent / 100.0)
        self.frames += 1

    def stats_frames(self):
        return self.frames

    def resume_if_paused(self):
        if not self.paused:
            return False
        self.paused = False
        return True

    def faster(self):
        self.speed_calls.append("faster")
        if self.paused:
            return False
        self.rate = min(4.0, self.rate * 2.0)
        return True

    def slower(self):
        self.speed_calls.append("slower")
        if self.paused:
            return False
        self.rate = max(0.25, self.rate / 2.0)
        return True

    def normal_speed(self):
        self.speed_calls.append("normal")
        if self.paused:
            return False
        self.rate = 1.0
        return True

    def status(self):
        self.status_calls = getattr(self, "status_calls", 0) + 1
        path = getattr(self, "status_new_input", None)
        if path:
            self.status_new_input = None
            if self.on_new_input:
                self.on_new_input(path)
        return ""


class FakeHud:
    def __init__(self):
        self.shows = []
        self.hidden = 0
        self.ticks = 0
        self.last_bar = None
        self.transport = None

    def show(self, text, color="#4ade80", sticky=False, duration=2.8):
        self.shows.append({"text": text, "color": color, "sticky": sticky, "duration": duration})

    def set_bar(self, text, color="#4ade80"):
        self.last_bar = {"text": text, "color": color}

    def set_transport(self, paused=None, rate=None, loop_seconds=None):
        self.transport = {"paused": paused, "rate": rate,
                          "loop_seconds": loop_seconds}

    def tick(self):
        self.ticks += 1

    def cancel_toast(self):
        self.toasts_cancelled = getattr(self, "toasts_cancelled", 0) + 1

    def hide(self):
        self.hidden += 1

    def close(self):
        pass


class FakePopen:
    def __init__(self, cmd, **kwargs):
        self.cmd = list(cmd)
        self.kwargs = kwargs
        self.returncode = None
        Path(cmd[-1]).write_bytes(b"fake clip bytes")

    def poll(self):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self):
        self.returncode = -1


def make_worker(tmp: Path, now: int = 10):
    data = tmp / "data"
    data.mkdir(parents=True, exist_ok=True)
    rc = FakeRc(now)
    hud = FakeHud()
    settings = {"port": 42121, "ffmpeg": "ffmpeg", "output_folder": "Clips", "hud": "1"}
    worker = fw.FastClipWorker(data, settings, rc, hud)
    return worker, rc, hud, data


def activate_worker(worker, data: Path, video=None, updated=None, nonce="test"):
    """Simulate clicking View > FastClip for a video (writes activate.ini)."""
    video = video if video is not None else worker.video_path
    uri = Path(str(video)).as_uri()
    ts = int(time.time()) if updated is None else updated
    (data / "activate.ini").write_text(
        f"uri={uri}\nupdated={ts}\nnonce={nonce}\n", encoding="utf-8")
    worker.apply_activation_hint()


# ---------------------------------------------------------------------------
# Pure Python helpers
# ---------------------------------------------------------------------------

class PureHelperTests(unittest.TestCase):
    def test_uri_to_path_decodes_windows_file_uris(self):
        self.assertEqual(
            fw.uri_to_path("file:///C:/Users/Me/My%20Video.mp4"),
            r"C:\Users\Me\My Video.mp4",
        )
        self.assertEqual(
            fw.uri_to_path("file://localhost/D:/Movies/Clip%231.mkv"),
            r"D:\Movies\Clip#1.mkv",
        )
        self.assertEqual(
            fw.uri_to_path("file:///C:/%D9%85%D9%82%D8%B7%D8%B9.mp4"),
            "C:\\" + "مقطع.mp4",
        )
        self.assertIsNone(fw.uri_to_path("http://example.com/a.mp4"))
        self.assertIsNone(fw.uri_to_path(""))
        self.assertIsNone(fw.uri_to_path("file:///relative/path.mp4"))

    def test_fmt_time(self):
        self.assertEqual(fw.fmt_time(0), "00:00")
        self.assertEqual(fw.fmt_time(5), "00:05")
        self.assertEqual(fw.fmt_time(65), "01:05")
        self.assertEqual(fw.fmt_time(3661), "01:01:01")
        self.assertEqual(fw.fmt_time(-3), "00:00")

    def test_next_clip_number_uses_highest_existing(self):
        clips = Path(tempfile.mkdtemp())
        self.assertEqual(fw.next_clip_number(clips, "Movie"), 1)
        for name in [
            "Movie - clip 1.mp4",
            "Movie - clip 7.mkv",
            "Movie - clip 10.mp4",
            "Movie - clip 15.mp4.bak",
            "Movie - clip x.mp4",
            "Movie - clip 3.tmp",
            "Other - clip 99.mp4",
            "Movie.mp4",
        ]:
            (clips / name).write_bytes(b"x")
        self.assertEqual(fw.next_clip_number(clips, "Movie"), 11)
        (clips / "Movie - clip 12.mp4").mkdir()
        self.assertEqual(fw.next_clip_number(clips, "Movie"), 11)  # folders ignored

    def test_clip_paths_and_numbered_name(self):
        clips_dir, stem, ext, display = fw.clip_paths(
            r"C:\Videos\Holiday Day 1.mkv", "Clips"
        )
        self.assertEqual(clips_dir, Path(r"C:\Videos\Clips"))
        self.assertEqual(stem, "Holiday Day 1")
        self.assertEqual(ext, ".mkv")
        self.assertEqual(display, r"C:\Videos\Clips")
        self.assertEqual(
            fw.numbered_clip_path(clips_dir, stem, ext, 4),
            Path(r"C:\Videos\Clips\Holiday Day 1 - clip 4.mkv"),
        )

    def test_load_settings_reads_ini_and_falls_back(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "settings.ini").write_text(
            "[fastclip]\nport=43000\nffmpeg=C:\\Tools\\ffmpeg.exe\noutput_folder=My Clips\nhud=0\n",
            encoding="utf-8",
        )
        values = fw.load_settings(tmp)
        self.assertEqual(values["port"], 43000)
        self.assertEqual(values["ffmpeg"], r"C:\Tools\ffmpeg.exe")
        self.assertEqual(values["output_folder"], "My Clips")
        self.assertEqual(values["hud"], "0")
        self.assertNotIn("beeps", values)
        (tmp / "settings.ini").write_text("[fastclip]\nport=not-a-number\n", encoding="utf-8")
        self.assertEqual(fw.load_settings(tmp)["port"], fw.DEFAULT_PORT)
        empty = Path(tempfile.mkdtemp())
        self.assertEqual(fw.load_settings(empty)["port"], fw.DEFAULT_PORT)

    def test_no_beep_sounds_remain(self):
        self.assertFalse(hasattr(fw.FastClipWorker, "beep"))
        self.assertNotIn("beeps", fw.load_settings(Path(tempfile.mkdtemp())))
        source = (ROOT / "fastclip_worker.py").read_text(encoding="utf-8")
        self.assertNotIn("winsound", source)
        self.assertNotIn("Beep(", source)

    def test_video_hint_is_fresh_and_uses_uri_to_path(self):
        tmp = Path(tempfile.mkdtemp())
        hint = tmp / "video_hint.ini"
        hint.write_text(
            "uri=file:///C:/Videos/My%20Movie.mp4\nupdated=" + str(int(time.time())) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(fw.read_video_hint(tmp), r"C:\Videos\My Movie.mp4")
        hint.write_text("uri=file:///C:/Videos/Old.mp4\nupdated=1\n", encoding="utf-8")
        self.assertIsNone(fw.read_video_hint(tmp))
        hint.write_text("uri=http://example.com/a.mp4\nupdated=" + str(int(time.time())) + "\n", encoding="utf-8")
        self.assertIsNone(fw.read_video_hint(tmp))
        (tmp / "video_hint.ini").unlink()
        self.assertIsNone(fw.read_video_hint(tmp))

    def test_worker_falls_back_to_panel_video_hint(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = make_worker(tmp)
        (data / "video_hint.ini").write_text(
            "uri=file:///C:/Videos/My%20Movie.mp4\nupdated=" + str(int(time.time())) + "\n",
            encoding="utf-8",
        )
        self.assertIsNone(worker.video_path)
        worker.tick()
        self.assertEqual(worker.video_path, r"C:\Videos\My Movie.mp4")
        self.assertEqual(worker.snapshot()["video"], r"C:\Videos\My Movie.mp4")
        # A fresh RC event wins over a stale hint.
        (data / "video_hint.ini").write_text(
            "uri=file:///C:/Videos/Old.mp4\nupdated=" + str(int(time.time())) + "\n",
            encoding="utf-8",
        )
        worker.on_new_input(r"D:\New\Clip.mkv")
        worker.apply_video_hint()
        self.assertEqual(worker.video_path, r"D:\New\Clip.mkv")

    def test_loop_edge_helpers_and_bar_markers(self):
        self.assertEqual(fw.tidy_seconds(10.0), 10)
        self.assertIsInstance(fw.tidy_seconds(10.0), int)
        self.assertEqual(fw.tidy_seconds(10.374), 10.37)
        self.assertEqual(fw.tidy_seconds(9.999), 10)
        self.assertEqual(fw.fmt_seconds(10), "10")
        self.assertEqual(fw.fmt_seconds(10.37), "10.37")
        self.assertEqual(fw.fmt_time_cs(600), "10:00.00")
        self.assertEqual(fw.fmt_time_cs(3665.25), "01:01:05.25")
        self.assertEqual(fw.fmt_time_cs(-3), "00:00.00")
        self.assertEqual(fw.STEP_MARKERS, {"[±S]": fw.STEP_START, "[±E]": fw.STEP_END})
        self.assertEqual(fw.STEPPER_ACTIONS[fw.STEP_START],
                         (fw.HOTKEY_START_PLUS, fw.HOTKEY_START_MINUS))
        self.assertEqual(fw.STEPPER_ACTIONS[fw.STEP_END],
                         (fw.HOTKEY_END_PLUS, fw.HOTKEY_END_MINUS))
        # Stepper marks are bar-only: no keyboard key is grabbed for them.
        for ident in (fw.STEP_START, fw.STEP_END, fw.HOTKEY_START_PLUS,
                      fw.HOTKEY_START_MINUS, fw.HOTKEY_END_PLUS, fw.HOTKEY_END_MINUS):
            self.assertNotIn(ident, fw.HOTKEYS)
            self.assertNotIn(ident, fw.PICKER_HOTKEYS)

    def test_frame_rate_parsing_and_frame_time_format(self):
        self.assertEqual(fw.parse_frame_rate("30/1"), 30.0)
        self.assertAlmostEqual(fw.parse_frame_rate("24000/1001"), 23.976, places=3)
        self.assertEqual(fw.parse_frame_rate("25"), 25.0)
        self.assertIsNone(fw.parse_frame_rate("0/0"))
        self.assertIsNone(fw.parse_frame_rate(""))
        self.assertEqual(fw.fmt_frame_time(1234), "00:01.23")
        self.assertEqual(fw.fmt_frame_time(-5), "00:00.00")

    def test_hotkeys_are_single_unmodified_keys(self):
        self.assertEqual(fw.HOTKEYS, {
            fw.HOTKEY_A: (0, ord("B")),
            fw.HOTKEY_SAVE: (0, ord("N")),
            fw.HOTKEY_CANCEL: (0, ord("V")),
            fw.HOTKEY_PREVIEW: (0, ord("M")),
            fw.HOTKEY_PICKER: (0, ord("C")),
            fw.HOTKEY_FRAME_PREV: (0, ord("A")),
        })
        # E stays VLC's own next-frame key: FastClip never grabs it.
        self.assertNotIn(ord("E"), [vk for _mods, vk in fw.HOTKEYS.values()])
        self.assertEqual(fw.PICKER_HOTKEYS, {
            fw.HOTKEY_LEFT: (0, 0x25),
            fw.HOTKEY_RIGHT: (0, 0x27),
            fw.HOTKEY_ENTER: (0, 0x0D),
            fw.HOTKEY_FULL: (0, ord("F")),
            fw.HOTKEY_ALL: (0, ord("A")),
            fw.HOTKEY_CLOSE: (0, 0x1B),
        })
        for mods, _vk in list(fw.HOTKEYS.values()) + list(fw.PICKER_HOTKEYS.values()):
            self.assertEqual(mods, 0)
        self.assertEqual(fw.HOTKEY_NAMES[fw.HOTKEY_PICKER], "C")
        self.assertEqual(fw.HOTKEY_NAMES[fw.HOTKEY_LEFT], "Left")
        # Picker-only keys must not be grabbed while the picker is closed, so
        # arrows, Enter, F (fullscreen) and Esc keep working in VLC.
        for ident in fw.PICKER_HOTKEYS:
            self.assertNotIn(ident, fw.HOTKEYS)

    def test_hotkey_listener_adds_picker_keys_only_while_picker_open(self):
        import queue as queue_module
        flag = [False]
        listener = fw.HotkeyListener(queue_module.Queue(), picker_state=lambda: flag[0])
        self.assertEqual(set(listener._desired_hotkeys()), set(fw.HOTKEYS))
        flag[0] = True
        # In the picker A means play all, so the previous-frame hotkey steps aside.
        picker_expected = (set(fw.HOTKEYS) - {fw.HOTKEY_FRAME_PREV}) | set(fw.PICKER_HOTKEYS)
        desired = listener._desired_hotkeys()
        self.assertEqual(set(desired), picker_expected)
        self.assertNotIn(fw.HOTKEY_FRAME_PREV, desired)
        self.assertEqual(desired[fw.HOTKEY_ALL], (0, ord("A")))
        flag[0] = False
        desired = listener._desired_hotkeys()
        self.assertEqual(set(desired), set(fw.HOTKEYS))
        self.assertEqual(desired[fw.HOTKEY_FRAME_PREV], (0, ord("A")))

    def test_hotkey_listener_off_until_video_is_activated(self):
        import queue as queue_module
        active = [False]
        picker = [False]
        listener = fw.HotkeyListener(queue_module.Queue(),
                                     picker_state=lambda: picker[0],
                                     active_state=lambda: active[0])
        self.assertEqual(listener._desired_hotkeys(), {})
        active[0] = True
        self.assertEqual(set(listener._desired_hotkeys()), set(fw.HOTKEYS))
        picker[0] = True
        self.assertEqual(set(listener._desired_hotkeys()),
                         (set(fw.HOTKEYS) - {fw.HOTKEY_FRAME_PREV}) | set(fw.PICKER_HOTKEYS))
        active[0] = False
        self.assertEqual(listener._desired_hotkeys(), {})

    def test_hotkey_listener_registers_l_only_while_a_clip_is_detected(self):
        import queue as queue_module
        detect = [False]
        listener = fw.HotkeyListener(queue_module.Queue(),
                                     detect_state=lambda: detect[0])
        self.assertNotIn(fw.HOTKEY_LOOP_DETECTED, listener._desired_hotkeys())
        detect[0] = True
        desired = listener._desired_hotkeys()
        self.assertIn(fw.HOTKEY_LOOP_DETECTED, desired)
        self.assertEqual(desired[fw.HOTKEY_LOOP_DETECTED], (0, fw.VK_L))
        detect[0] = False
        self.assertNotIn(fw.HOTKEY_LOOP_DETECTED, listener._desired_hotkeys())


# ---------------------------------------------------------------------------
# RC client against a fake VLC oldrc TCP server
# ---------------------------------------------------------------------------

class FakeRcServer(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.received = []
        self.trigger_new_input = False
        self.close_client = False
        self.paused = False
        self.ready = threading.Event()

    def run(self):
        self.listener.settimeout(5)
        try:
            conn, _ = self.listener.accept()
        except OSError:
            return
        self.ready.set()
        conn.setblocking(False)
        conn.sendall(b"status change: ( new input: file:///C:/Videos/My%20Movie.mp4 )\n")
        buf = b""
        while not self.close_client:
            if self.trigger_new_input:
                self.trigger_new_input = False
                conn.sendall(b"status change: ( new input: file:///D:/Other/Clip%20Two.mkv )\n")
            readable, _, _ = select.select([conn], [], [], 0.03)
            if readable:
                try:
                    data = conn.recv(4096)
                except OSError:
                    break
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    cmd = raw.decode("utf-8", "replace").strip()
                    self.received.append(cmd)
                    if cmd == "get_time":
                        conn.sendall(b"status change: ( time: 7s )\n7\n")
                    elif cmd == "get_length":
                        conn.sendall(b"123\n")
                    elif cmd == "seek 5.2":
                        conn.sendall(b"seek: returned 0 (no error)\n")
                    elif cmd == "get_title":
                        conn.sendall(b"status change: ( audio volume: 0 )\nMy Movie.mp4\n")
                    elif cmd == "status":
                        if self.paused:
                            conn.sendall(b"status change: ( pause state: 4 )\nType 'pause' to continue.\nstatus: returned 0 (no error)\n")
                        else:
                            conn.sendall(b"status change: ( play state: 3 )\nstatus: returned 0 (no error)\n")
                    elif cmd == "pause":
                        self.paused = not self.paused
                        conn.sendall(b"pause: returned 0 (no error)\n")
        try:
            conn.close()
        except OSError:
            pass
        self.listener.close()


class RcClientTests(unittest.TestCase):
    def test_rc_commands_and_new_input_notifications(self):
        server = FakeRcServer()
        server.start()
        events = []
        client = fw.RcClient("127.0.0.1", server.port, timeout=0.5)
        client.on_new_input = events.append
        try:
            self.assertTrue(client.connect(attempts=2))
            self.assertTrue(server.ready.wait(2))
            self.assertEqual(client.get_time(), 7)
            self.assertIn(r"C:\Videos\My Movie.mp4", events)
            client.seek(5.2)
            self.assertEqual(client.get_length(), 123)
            self.assertEqual(client.get_title(), "My Movie.mp4")
            self.assertEqual(client.status(), "status: returned 0 (no error)")
            self.assertIn("seek 5.2", server.received)

            server.trigger_new_input = True
            deadline = time.monotonic() + 2
            while len(events) < 2 and time.monotonic() < deadline:
                client.pump(0.1)
            self.assertIn(r"D:\Other\Clip Two.mkv", events)

            server.close_client = True
            deadline = time.monotonic() + 2
            closed = False
            while time.monotonic() < deadline:
                try:
                    client.pump(0.1)
                except fw.RcError:
                    closed = True
                    break
            self.assertTrue(closed, "client should notice VLC closed the connection")
        finally:
            client.close()
            server.close_client = True
            server.join(timeout=2)

    def test_rc_pump_zero_reads_queued_new_input_without_blocking(self):
        server = FakeRcServer()
        server.start()
        events = []
        client = fw.RcClient("127.0.0.1", server.port, timeout=0.5)
        client.on_new_input = events.append
        try:
            self.assertTrue(client.connect(attempts=2))
            self.assertTrue(server.ready.wait(2))
            server.trigger_new_input = True
            deadline = time.monotonic() + 2
            while len(events) < 2 and time.monotonic() < deadline:
                client.pump(0.0)
                time.sleep(0.02)
            self.assertIn(r"D:\Other\Clip Two.mkv", events)
            # pump(0.0) must be a quick non-blocking probe.
            started = time.monotonic()
            client.pump(0.0)
            self.assertLess(time.monotonic() - started, 0.25)
        finally:
            client.close()
            server.close_client = True
            server.join(timeout=2)

    def test_pause_state_detection_and_resume(self):
        client = fw.RcClient("127.0.0.1", 1)
        client._observe("status change: ( pause state: 4 )")
        self.assertTrue(client.paused)
        client._observe("status change: ( play state: 3 )")
        self.assertFalse(client.paused)

        server = FakeRcServer()
        server.start()
        client = fw.RcClient("127.0.0.1", server.port, timeout=0.5)
        try:
            self.assertTrue(client.connect(attempts=2))
            self.assertTrue(server.ready.wait(2))
            server.paused = True
            self.assertTrue(client.resume_if_paused())
            self.assertFalse(server.paused)
            self.assertFalse(client.paused)
            self.assertIn("pause", server.received)
            self.assertFalse(client.resume_if_paused())
        finally:
            client.close()
            server.close_client = True
            server.join(timeout=2)

    def test_rate_status_lines_update_client_rate(self):
        client = fw.RcClient()
        client._observe("status change: ( new rate: 2.000 )")
        self.assertEqual(client.rate, 2.0)
        client._observe("status change: ( new input: file:///C:/a.mp4 )")
        self.assertEqual(client.rate, 1.0)

    def test_connect_failure_returns_false(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        client = fw.RcClient("127.0.0.1", port, timeout=0.2)
        self.assertFalse(client.connect(attempts=1))
        self.assertFalse(client.connect(attempts=2, delay=0.01))


# ---------------------------------------------------------------------------
# Worker behaviour
# ---------------------------------------------------------------------------

class WorkerTests(unittest.TestCase):
    def _mark(self, worker, rc, start, end):
        rc.now = start
        worker.handle_mark()
        rc.now = end
        worker.handle_mark()

    def _save(self, worker, Popen=FakePopen):
        with mock.patch.object(fw.shutil, "which", return_value=r"C:\ffmpeg.exe"), \
             mock.patch.object(fw.subprocess, "Popen", Popen):
            worker.handle_save_clip()

    def test_b_b_marks_and_loops_then_n_saves_numbered_clip(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "Holiday.mkv"
        worker, rc, hud, data = make_worker(tmp)
        worker.on_new_input(str(video))
        self.assertEqual(worker.snapshot()["video"], str(video))
        self.assertTrue((data / "state.ini").is_file())

        # First B marks only the start; nothing loops yet.
        rc.now = 10
        worker.handle_mark()
        self.assertEqual(worker.a, 10)
        self.assertFalse(worker.preview_active)
        self.assertIn("A = 00:10", hud.shows[-1]["text"])
        self.assertIn("press B at the clip end", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["phase"], "start")
        self.assertEqual(worker.snapshot()["a_text"], "00:10")

        # Second B completes the mark and starts looping right away.
        rc.now = 25
        worker.handle_mark()
        self.assertIsNone(worker.a)
        self.assertEqual(worker.last_range, (10, 25))
        self.assertTrue(worker.preview_active)
        self.assertFalse(worker.last_saved)
        self.assertEqual(rc.seeks, [10])
        self.assertTrue(hud.shows[-1]["sticky"])
        self.assertIn("Loop  [±S] 00:10 - 00:25 [±E]", hud.shows[-1]["text"])
        self.assertIn("N save", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["phase"], "looping")
        self.assertEqual(worker.snapshot()["last_saved"], "0")
        self.assertEqual(worker.snapshot()["last_clip"], "")
        self.assertEqual(worker.snapshot()["preview"], "1")

        # Wrapping the loop seeks back to the start once the end is reached.
        worker.preview_guard_until = 0
        worker._last_preview_poll = 0
        rc.now = 25
        worker.tick()
        self.assertEqual(rc.seeks, [10, 10])
        rc.now = 17
        worker.preview_guard_until = 0
        worker._last_preview_poll = 0
        worker.tick()
        self.assertEqual(rc.seeks, [10, 10])

        # N saves the marked range; it is not saved until ffmpeg finishes.
        self._save(worker)
        clip1 = video.parent / "Clips" / "Holiday - clip 1.mkv"
        self.assertEqual(len(worker.jobs), 1)
        job = worker.jobs[0]
        self.assertEqual((job.start, job.end, job.output), (10, 25, clip1))
        self.assertEqual(job.cmd[:3], [r"C:\ffmpeg.exe", "-hide_banner", "-loglevel"])
        self.assertEqual(job.cmd[job.cmd.index("-ss") + 1], "10")
        self.assertEqual(job.cmd[job.cmd.index("-to") + 1], "25")
        self.assertIn("-c", job.cmd)
        self.assertEqual(job.cmd[-1], str(clip1))
        self.assertIsNone(worker.a, "N does not start a new mark")
        self.assertTrue(worker.preview_active, "loop keeps playing while saving")
        self.assertIn("Saving clip 1", hud.shows[-1]["text"])
        self.assertTrue(hud.shows[-1]["sticky"])
        self.assertEqual(worker.snapshot()["saving"], "1")
        self.assertEqual(worker.snapshot()["last_clip"], "")

        worker.tick()
        self.assertEqual(worker.jobs, [])
        self.assertTrue(worker.last_saved)
        self.assertEqual(worker.snapshot()["last_clip"], 1)
        self.assertEqual(worker.snapshot()["last_saved"], "1")
        self.assertEqual(worker.snapshot()["saving"], "")
        self.assertEqual(worker.snapshot()["last_file"], str(clip1))
        self.assertIn("Loop clip 1 SAVED", hud.shows[-1]["text"])
        self.assertTrue(hud.shows[-1]["sticky"])
        self.assertEqual(len(worker.clips), 1)
        self.assertEqual((worker.clips[0].number, worker.clips[0].start, worker.clips[0].end), (1, 10, 25))
        tsv = Path(worker.snapshot()["clips_file"]).read_text(encoding="utf-8")
        self.assertIn("1\t10\t25\t" + str(clip1), tsv)

        # N again while this clip is already saved does not save a duplicate.
        self._save(worker)
        self.assertEqual(worker.jobs, [])
        self.assertIn("already saved", hud.shows[-1]["text"])
        self.assertNotEqual(hud.shows[-1]["color"], "#60a5fa")

    def test_b_same_second_keeps_start_and_reports_frozen_playback(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, _data = make_worker(tmp)
        worker.on_new_input(str(tmp / "video.mp4"))
        rc.now = 10
        worker.handle_mark()
        clock = [0.0]
        with mock.patch.object(fw.time, "monotonic", side_effect=lambda: clock[0]), \
             mock.patch.object(fw.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
            worker.handle_mark()  # still at 10 the whole wait window
        self.assertEqual(worker.a, 10)
        self.assertFalse(worker.preview_active)
        self.assertIn("Playback is still at 00:10", worker.message)
        self.assertIn("press Space to play", worker.message)
        self.assertEqual(hud.shows[-1]["color"], "#f87171")
        rc.now = 11
        worker.handle_mark()
        self.assertEqual(worker.last_range, (10, 11))
        self.assertTrue(worker.preview_active)

    def test_quick_second_b_waits_for_time_to_advance(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, _data = make_worker(tmp)
        worker.on_new_input(str(tmp / "video.mp4"))
        rc.now = 10
        worker.handle_mark()
        with mock.patch.object(fw.time, "sleep", side_effect=lambda _s: setattr(rc, "now", 11)):
            worker.handle_mark()
        self.assertIsNone(worker.a)
        self.assertEqual(worker.last_range, (10, 11))
        self.assertTrue(worker.preview_active)

    def test_b_auto_resumes_paused_video(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, _data = make_worker(tmp)
        worker.on_new_input(str(tmp / "video.mp4"))
        rc.now = 9
        rc.paused = True
        worker.handle_mark()
        self.assertFalse(rc.paused, "first B must resume a paused video")
        self.assertEqual(worker.a, 9)
        self.assertIn("video was paused - playing now", hud.shows[-1]["text"])
        self.assertIn("resumed playback", worker.last_action)
        rc.now = 13
        worker.handle_mark()
        self.assertEqual(worker.last_range, (9, 13))
        self.assertTrue(worker.preview_active)
        self.assertFalse(rc.paused)

    def test_m_and_panel_jump_also_resume_paused_video(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, _data = make_worker(tmp)
        video = tmp / "video.mp4"
        worker.on_new_input(str(video))
        self._mark(worker, rc, 10, 25)
        self._save(worker)
        worker.tick()
        worker.stop_preview(quiet=True)
        rc.paused = True
        worker.handle_toggle_preview()
        self.assertFalse(rc.paused)
        self.assertTrue(worker.preview_active)
        worker.stop_preview(quiet=True)
        rc.paused = True
        worker.handle_panel_request("jump", 1)
        self.assertFalse(rc.paused)
        self.assertEqual(rc.seeks[-1], 10)

    def test_n_requires_finished_mark_and_video(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, _data = make_worker(tmp)
        worker.handle_mark()
        self.assertIn("No local video", worker.message)
        self.assertEqual(hud.shows[-1]["color"], "#f87171")
        worker.on_new_input(str(tmp / "video.mp4"))
        self._save(worker)
        self.assertIn("Press B twice to mark a clip first", worker.message)
        self.assertEqual(worker.jobs, [])
        rc.now = 10
        worker.handle_mark()
        self._save(worker)
        self.assertIn("Press B at the clip end first", worker.message)
        self.assertEqual(worker.jobs, [])
        self.assertFalse(worker.preview_active)
        self.assertEqual(worker.a, 10)

    def test_m_replays_marked_loop_and_refuses_pending_start(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, _data = make_worker(tmp)
        worker.on_new_input(str(tmp / "video.mp4"))
        worker.handle_toggle_preview()
        self.assertIn("Press B twice to mark a clip first", worker.message)
        self.assertFalse(worker.preview_active)

        self._mark(worker, rc, 10, 20)
        self.assertTrue(worker.preview_active)  # B-B already loops
        self.assertEqual(rc.seeks, [10])

        # M toggles the active loop off; the unsaved mark stays saveable.
        worker.handle_toggle_preview()
        self.assertFalse(worker.preview_active)
        self.assertEqual(worker.last_range, (10, 20))
        self.assertFalse(worker.last_saved)
        self.assertIn("Loop stopped", hud.shows[-1]["text"])
        self.assertIn("N save", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["phase"], "marked")

        # M again replays that marked range.
        worker.handle_toggle_preview()
        self.assertTrue(worker.preview_active)
        self.assertEqual(rc.seeks, [10, 10])
        self.assertIn("Loop  [±S] 00:10 - 00:20 [±E]", hud.shows[-1]["text"])
        self.assertTrue(hud.shows[-1]["sticky"])

        # While a new start is pending, M explains what to do instead.
        worker.handle_cancel()  # stop loop + discard unsaved mark
        rc.now = 30
        worker.handle_mark()
        worker.handle_toggle_preview()
        self.assertFalse(worker.preview_active)
        self.assertIn("Press B at the clip end", worker.message)
        self.assertEqual(worker.a, 30)

    def test_v_stops_loop_and_discards_or_keeps_saved_clips(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, _data = make_worker(tmp)
        worker.on_new_input(str(tmp / "video.mp4"))
        worker.handle_cancel()
        self.assertIn("Nothing to cancel", hud.shows[-1]["text"])

        # Pending start: V clears it.
        rc.now = 7
        worker.handle_mark()
        worker.handle_cancel()
        self.assertIsNone(worker.a)
        self.assertIn("Start cleared", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["phase"], "idle")

        # Active loop over an unsaved mark: V stops and discards it.
        self._mark(worker, rc, 10, 20)
        self.assertTrue(worker.preview_active)
        worker.handle_cancel()
        self.assertFalse(worker.preview_active)
        self.assertIsNone(worker.last_range)
        self.assertFalse(worker.last_saved)
        self.assertIn("discarded", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["phase"], "idle")

        # Save a clip, then loop and stop it with V: the saved clip remains.
        self._mark(worker, rc, 10, 20)
        self._save(worker)
        worker.tick()
        self.assertTrue(worker.last_saved)
        self.assertTrue(worker.preview_active)
        worker.handle_cancel()
        self.assertFalse(worker.preview_active)
        self.assertEqual(worker.last_range, (10, 20))
        self.assertTrue(worker.last_saved)
        self.assertIn("clip 1 is saved", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["phase"], "saved")

        # Saving but not looping: V has nothing to cancel and keeps the clip.
        worker.handle_cancel()
        self.assertEqual(worker.last_range, (10, 20))
        self.assertTrue(worker.last_saved)
        self.assertIn("Nothing to cancel", hud.shows[-1]["text"])

        # M still replays the saved clip after V removed the loop.
        worker.handle_toggle_preview()
        self.assertTrue(worker.preview_active)
        self.assertEqual(rc.seeks[-1], 10)
        self.assertIn("Loop clip 1 SAVED", hud.shows[-1]["text"])

    def test_b_starts_new_mark_and_replaces_unsaved_clip(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, _hud, _data = make_worker(tmp)
        worker.on_new_input(str(tmp / "video.mp4"))
        self._mark(worker, rc, 10, 20)
        self.assertTrue(worker.preview_active)

        # B during an unsaved loop stops it, discards the mark, starts new A.
        rc.now = 30
        worker.handle_mark()
        self.assertFalse(worker.preview_active)
        self.assertEqual(worker.a, 30)
        self.assertIsNone(worker.last_range)
        self.assertEqual(worker.snapshot()["phase"], "start")
        self.assertIn("A = 00:30", worker.snapshot()["a_text"] and "A = " + worker.snapshot()["a_text"])

        # Finish the new mark, save it, then start another with B while looping.
        rc.now = 35
        worker.handle_mark()
        self.assertEqual(worker.last_range, (30, 35))
        self._save(worker)
        worker.tick()
        self.assertTrue(worker.preview_active)
        self.assertEqual(worker.last_range, (30, 35))  # deltas bug check: saved loop kept

        rc.now = 40
        worker.handle_mark()
        self.assertFalse(worker.preview_active)
        self.assertEqual(worker.a, 40)
        self.assertEqual(worker.last_range, (30, 35), "saved range stays until the new one is finished")
        self.assertTrue(worker.last_saved)
        self.assertEqual(worker.snapshot()["phase"], "start")
        rc.now = 42
        worker.handle_mark()
        self.assertEqual(worker.last_range, (40, 42))
        self.assertFalse(worker.last_saved)
        self.assertTrue(worker.preview_active)

    def test_panel_requests_loop_jump_and_clip_history_persists(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        worker, rc, hud, data = make_worker(tmp)
        worker.on_new_input(str(video))
        self._mark(worker, rc, 10, 25)
        self._save(worker)
        worker.tick()
        self._mark(worker, rc, 25, 40)
        self._save(worker)
        worker.tick()
        self.assertEqual([(c.number, c.start, c.end) for c in worker.clips], [(1, 10, 25), (2, 25, 40)])

        # History is reloaded for the same video in a fresh helper instance.
        worker2, rc2, hud2, _ = make_worker(tmp)
        worker2.on_new_input(str(video))
        self.assertEqual([(c.number, c.start, c.end) for c in worker2.clips], [(1, 10, 25), (2, 25, 40)])

        # A loop request starts looping that clip immediately.
        rc.seeks.clear()
        (data / "request.ini").write_text("action=loop\nnumber=1\nnonce=t-1\n", encoding="utf-8")
        worker._last_request_check = 0
        worker.tick()
        self.assertTrue(worker.preview_active)
        self.assertEqual(worker.last_range, (10, 25))
        self.assertTrue(worker.last_saved)
        self.assertEqual(worker.last_clip_number, 1)
        self.assertEqual(rc.seeks[-1], 10)
        self.assertIn("Loop clip 1 SAVED", hud.shows[-1]["text"])

        # The same nonce is ignored, so a stale file cannot retrigger.
        seeks_before = list(rc.seeks)
        worker._last_request_check = 0
        worker.tick()
        self.assertEqual(rc.seeks, seeks_before)

        # A jump request seeks to the clip start and stops the loop.
        (data / "request.ini").write_text("action=jump\nnumber=2\nnonce=t-2\n", encoding="utf-8")
        worker._last_request_check = 0
        worker.tick()
        self.assertFalse(worker.preview_active)
        self.assertEqual(rc.seeks[-1], 25)
        self.assertIn("Jumped to clip 2 start (00:25)", hud.shows[-1]["text"])

        # An unknown clip number is reported instead of guessed.
        (data / "request.ini").write_text("action=loop\nnumber=99\nnonce=t-3\n", encoding="utf-8")
        worker._last_request_check = 0
        worker.tick()
        self.assertIn("not in this video's saved list", worker.message)
        self.assertFalse(worker.preview_active)

    def test_failed_save_keeps_loop_unsaved_and_n_can_retry(self):
        class FailingPopen(FakePopen):
            def __init__(self, cmd, **kwargs):
                self.cmd = list(cmd)
                self.kwargs = kwargs
                self.returncode = None
                handle = kwargs.get("stderr")
                if hasattr(handle, "write"):
                    handle.write(b"Invalid data found when processing input\n")
                    handle.flush()

            def poll(self):
                if self.returncode is None:
                    self.returncode = 1
                return self.returncode

        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        worker, rc, hud, _data = make_worker(tmp)
        worker.on_new_input(str(video))
        self._mark(worker, rc, 10, 20)
        self._save(worker, Popen=FailingPopen)
        worker.tick()
        self.assertFalse(worker.last_saved)
        self.assertEqual(worker.last_range, (10, 20))
        self.assertTrue(worker.preview_active)
        self.assertEqual(worker.clips, [])
        self.assertEqual(worker.message, "Invalid data found when processing input")
        self.assertIn("failed", hud.shows[-1]["text"])
        self.assertEqual(hud.shows[-1]["color"], "#f87171")

        # Retrying N succeeds and advances to the next number.
        self._save(worker)
        worker.tick()
        self.assertTrue(worker.last_saved)
        self.assertEqual(worker.last_clip_number, 1)
        self.assertEqual(len(worker.clips), 1)

    def test_concurrent_saves_reserve_next_clip_number(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        worker, rc, _hud, _data = make_worker(tmp)
        worker.on_new_input(str(video))

        self._mark(worker, rc, 10, 20)
        self._save(worker)
        self.assertEqual(worker.jobs[0].number, 1)
        # Start a new mark while clip 1 is still saving.
        rc.now = 20
        worker.handle_mark()
        rc.now = 30
        worker.handle_mark()
        self._save(worker)
        self.assertEqual([job.number for job in worker.jobs], [1, 2])
        worker.tick()
        self.assertEqual(len(worker.clips), 2)
        self.assertEqual([c.number for c in worker.clips], [1, 2])

    def test_new_video_resets_points_history_and_preview(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, _hud, _data = make_worker(tmp)
        worker.on_new_input(str(tmp / "one.mp4"))
        self._mark(worker, rc, 10, 20)
        self._save(worker)
        worker.tick()
        self.assertTrue(worker.preview_active)
        self.assertEqual(len(worker.clips), 1)
        worker.on_new_input(str(tmp / "one.mp4"))  # repeated event ignored
        self.assertEqual(worker.last_range, (10, 20))
        worker.on_new_input(str(tmp / "two.mp4"))
        self.assertIsNone(worker.a)
        self.assertIsNone(worker.last_range)
        self.assertFalse(worker.last_saved)
        self.assertFalse(worker.preview_active)
        self.assertEqual(worker.clips, [])
        self.assertEqual(worker.snapshot()["video"], str(tmp / "two.mp4"))
        self.assertEqual(worker.snapshot()["phase"], "idle")

    def test_custom_output_folder_and_missing_ffmpeg(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, _data = make_worker(tmp)
        worker.settings["output_folder"] = "My Clips"
        worker.settings["ffmpeg"] = "missing-ffmpeg-xyz"
        worker.on_new_input(str(tmp / "video.mp4"))
        self._mark(worker, rc, 1, 3)
        with mock.patch.object(fw.shutil, "which", return_value=None):
            worker.handle_save_clip()
        self.assertIn("ffmpeg was not found", worker.message)
        self.assertEqual(worker.jobs, [])
        self.assertEqual(worker.last_range, (1, 3))
        self.assertFalse(worker.last_saved)

        # With ffmpeg present the custom folder is used and created on save.
        worker.settings["ffmpeg"] = "ffmpeg"
        self._save(worker)
        self.assertEqual(worker.jobs[0].output.parent, tmp / "My Clips")
        self.assertTrue((tmp / "My Clips").is_dir())

    def _loaded_worker(self, tmp, video, clips):
        worker, rc, hud, data = make_worker(tmp)
        worker.on_new_input(str(video))
        activate_worker(worker, data, video)
        worker.clips = list(clips)
        return worker, rc, hud, data

    def test_c_opens_picker_arrows_choose_and_second_c_loops(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 25, 40, r"C:\Clips\video - clip 2.mp4"),
            fw.ClipEntry(3, 45, 60, r"C:\Clips\video - clip 3.mp4"),
        ]
        worker, rc, hud, data = self._loaded_worker(tmp, video, clips)

        # C opens the picker on the newest saved clip and shows the key help.
        worker.handle_picker_next()
        self.assertTrue(worker.picker_open)
        self.assertEqual(worker.picker_index, 2)
        self.assertEqual(worker.snapshot()["phase"], "picking")
        self.assertEqual(worker.snapshot()["picker"], "1")
        self.assertEqual(worker.snapshot()["picker_clip"], 3)
        text = hud.shows[-1]["text"]
        self.assertIn("Pick clip 3/3", text)
        self.assertIn("#3  00:45 - 01:00", text)
        for part in ["Left/Right", "C loop", "F full", "A all", "V close"]:
            self.assertIn(part, text)
        self.assertNotIn("Enter", text)
        self.assertTrue(hud.shows[-1]["sticky"])
        self.assertEqual(rc.seeks, [])

        # Opening the picker does not move or play anything by itself.
        self.assertEqual(worker.last_range, None)

        # A second C loops the highlighted (newest) clip at once - no Enter.
        worker.handle_picker_next()
        self.assertFalse(worker.picker_open)
        self.assertTrue(worker.preview_active)
        self.assertEqual(worker.last_range, (45, 60))
        self.assertTrue(worker.last_saved)
        self.assertEqual(worker.last_clip_number, 3)
        self.assertEqual(rc.seeks, [45])
        self.assertIn("Loop clip 3 SAVED", hud.shows[-1]["text"])
        self.assertTrue(hud.shows[-1]["sticky"])
        self.assertIn("Looping clip 3", worker.snapshot()["last_action"])
        self.assertEqual(worker.snapshot()["phase"], "looping")

        # Reopen: starts on the last used clip (#3). Right wraps to clip 1,
        # Left wraps back to clip 3, arrows move both ways and never seek.
        worker.stop_preview(quiet=True)
        worker.handle_picker_next()
        self.assertTrue(worker.picker_open)
        self.assertEqual(worker.picker_index, 2)
        worker.handle_picker_move(1)
        self.assertEqual(worker.picker_index, 0)
        self.assertIn("Pick clip 1/3", hud.shows[-1]["text"])
        worker.handle_picker_move(-1)
        self.assertEqual(worker.picker_index, 2)
        worker.handle_picker_move(-1)
        self.assertEqual(worker.picker_index, 1)
        self.assertEqual(rc.seeks, [45])

        # Choosing with Right/Left then C loops that saved clip immediately.
        worker.handle_picker_move(-1)  # clip 1 (index 0) from index 1
        self.assertEqual(worker.picker_index, 0)
        worker.handle_picker_next()    # C = play the pick
        self.assertEqual(worker.last_range, (10, 25))
        self.assertEqual(worker.last_clip_number, 1)
        self.assertTrue(worker.preview_active)
        self.assertEqual(rc.seeks, [45, 10])
        self.assertIn("Loop clip 1 SAVED", hud.shows[-1]["text"])

        # V closes the picker without starting playback.
        worker.stop_preview(quiet=True)
        worker.handle_picker_next()
        self.assertTrue(worker.picker_open)
        worker.handle_cancel()
        self.assertFalse(worker.picker_open)
        self.assertFalse(worker.preview_active)
        self.assertIn("Clip picker closed", hud.shows[-1]["text"])

        # C with no saved clips explains how to make one.
        empty_tmp = Path(tempfile.mkdtemp())
        empty, _rc, empty_hud, _data = make_worker(empty_tmp)
        empty.on_new_input(str(empty_tmp / "empty.mp4"))
        empty.handle_picker_next()
        self.assertFalse(empty.picker_open)
        self.assertIn("No saved clips yet", empty_hud.shows[-1]["text"])

    def test_picker_f_plays_one_clip_full_then_continues(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 40, r"C:\Clips\video - clip 2.mp4"),
        ]
        worker, rc, hud, _data = self._loaded_worker(tmp, video, clips)
        worker.handle_picker_next()  # opens on newest #2
        worker.handle_picker_play("full")
        self.assertFalse(worker.picker_open)
        self.assertFalse(worker.preview_active)
        self.assertEqual(worker.clip_play_mode, "full")
        self.assertEqual(rc.seeks, [30])
        self.assertEqual(worker.last_range, (30, 40))
        self.assertTrue(worker.last_saved)
        self.assertEqual(worker.last_clip_number, 2)
        self.assertEqual(worker.snapshot()["phase"], "playing_full")
        self.assertEqual(worker.snapshot()["play_mode"], "full")
        self.assertEqual(worker.snapshot()["play_clip"], 2)
        self.assertIn("Playing clip #2 FULL", hud.shows[-1]["text"])
        self.assertTrue(hud.shows[-1]["sticky"])

        worker.clip_play_guard_until = 0
        worker._last_play_poll = 0
        rc.now = 35
        worker.tick()
        self.assertEqual(worker.clip_play_mode, "full")
        self.assertEqual(rc.seeks, [30])

        # At the clip end playback simply continues - no seek, no loop.
        worker.clip_play_guard_until = 0
        worker._last_play_poll = 0
        rc.now = 40
        worker.tick()
        self.assertEqual(worker.clip_play_mode, "")
        self.assertEqual(rc.seeks, [30])
        self.assertIn("Played clip #2 full", hud.shows[-1]["text"])
        self.assertIn("playback continues", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["phase"], "saved")
        self.assertEqual(worker.last_range, (30, 40))

    def test_picker_a_plays_all_clips_full_in_order_and_v_stops(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 40, r"C:\Clips\video - clip 2.mp4"),
            fw.ClipEntry(3, 50, 60, r"C:\Clips\video - clip 3.mp4"),
        ]
        worker, rc, hud, _data = self._loaded_worker(tmp, video, clips)
        worker.handle_picker_next()  # opens on newest; A always starts from clip 1
        worker.handle_picker_play("all")
        self.assertEqual(worker.clip_play_mode, "all")
        self.assertEqual([c.number for c in worker.clip_play_entries], [1, 2, 3])
        self.assertEqual(rc.seeks, [10])
        self.assertEqual(worker.last_range, (10, 25))
        self.assertIn("Playing all clips 1/3", hud.shows[-1]["text"])
        self.assertIn("clip #1", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["play_pos"], 1)
        self.assertEqual(worker.snapshot()["play_total"], 3)

        def tick_at(now):
            worker.clip_play_guard_until = 0
            worker._last_play_poll = 0
            rc.now = now
            worker.tick()

        tick_at(20)
        self.assertEqual(rc.seeks, [10])
        tick_at(25)  # clip 1 reached end -> jump to clip 2
        self.assertEqual(rc.seeks, [10, 30])
        self.assertEqual(worker.clip_play_index, 1)
        self.assertEqual(worker.last_range, (30, 40))
        self.assertEqual(worker.last_clip_number, 2)
        self.assertIn("Playing all clips 2/3", hud.shows[-1]["text"])
        self.assertIn("clip #2", hud.shows[-1]["text"])
        tick_at(40)  # clip 2 reached end -> jump to clip 3
        self.assertEqual(rc.seeks, [10, 30, 50])
        self.assertEqual(worker.clip_play_index, 2)
        self.assertIn("Playing all clips 3/3", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["play_mode"], "all")
        self.assertEqual(worker.snapshot()["phase"], "playing_all")

        tick_at(60)  # last clip finished -> normal playback continues
        self.assertEqual(worker.clip_play_mode, "")
        self.assertEqual(rc.seeks, [10, 30, 50])
        self.assertEqual(worker.last_action, "Played all 3 clips fully")
        self.assertIn("Played all 3 clips fully", hud.shows[-1]["text"])
        self.assertIn("playback continues", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["phase"], "saved")
        self.assertEqual(worker.snapshot()["play_mode"], "")

        # V stops an active all-clips run without seeking or clearing saves.
        worker.handle_picker_next()
        worker.handle_picker_play("all")
        self.assertEqual(worker.clip_play_mode, "all")
        seeks_before = list(rc.seeks)
        worker.handle_cancel()
        self.assertEqual(worker.clip_play_mode, "")
        self.assertEqual(rc.seeks, seeks_before)
        self.assertIn("Clip playback stopped", hud.shows[-1]["text"])
        self.assertEqual(worker.snapshot()["phase"], "saved")

    def test_b_and_panel_requests_leave_picker_and_full_playback(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4")]
        worker, rc, hud, data = self._loaded_worker(tmp, video, clips)

        # B while the picker is open closes it and starts a new mark.
        worker.handle_picker_next()
        self.assertTrue(worker.picker_open)
        rc.now = 70
        worker.handle_mark()
        self.assertFalse(worker.picker_open)
        self.assertEqual(worker.a, 70)
        self.assertEqual(worker.snapshot()["phase"], "start")
        worker.handle_cancel()  # clear pending start
        self.assertIsNone(worker.a)

        # A panel jump stops full playback and seeks as requested.
        worker.handle_picker_next()
        worker.handle_picker_play("full")
        self.assertEqual(worker.clip_play_mode, "full")
        (data / "request.ini").write_text("action=jump\nnumber=1\nnonce=panel-1\n", encoding="utf-8")
        worker._last_request_check = 0
        worker.tick()
        self.assertEqual(worker.clip_play_mode, "")
        self.assertEqual(rc.seeks[-1], 10)
        self.assertFalse(worker.preview_active)

        # M while all-clips playback is active switches to looping last clip.
        worker.handle_picker_next()
        worker.handle_picker_play("all")
        self.assertEqual(worker.clip_play_mode, "all")
        worker.handle_toggle_preview()
        self.assertEqual(worker.clip_play_mode, "")
        self.assertTrue(worker.preview_active)
        self.assertEqual(worker.last_range, (10, 25))

    def test_persistent_bar_text_tracks_every_state(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        worker, rc, hud, data = make_worker(tmp)
        # No video yet -> the bar asks to be hidden.
        worker._refresh_bar()
        self.assertEqual(hud.last_bar["text"], "")

        worker.on_new_input(str(video))
        worker._refresh_bar()
        self.assertEqual(hud.last_bar["text"], "")
        self.assertEqual(worker.snapshot()["activated"], "0")
        activate_worker(worker, data, video)
        worker._refresh_bar()
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips")
        self.assertEqual(hud.last_bar["color"], "#4ade80")

        worker.clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 40, r"C:\Clips\video - clip 2.mp4"),
        ]
        worker._refresh_bar()
        self.assertIn("C clips (2)", hud.last_bar["text"])

        # Start marked -> only B again / V cancel are useful.
        rc.now = 50
        worker.handle_mark()
        worker._refresh_bar()
        self.assertEqual(hud.last_bar["text"],
                         "Start A 00:50  |  B again = end + loop  |  V cancel")
        self.assertEqual(hud.last_bar["color"], "#fbbf24")

        # Ended with B -> unsaved loop hints, updated via worker.tick too.
        rc.now = 60
        worker.handle_mark()
        self.assertTrue(worker.preview_active)
        worker.tick()
        self.assertIn("N save", hud.last_bar["text"])
        self.assertIn("V cancel", hud.last_bar["text"])
        self.assertEqual(hud.last_bar["color"], "#c084fc")
        self.assertEqual(hud.last_bar["text"], worker._loop_hud()[0])

        # Saved loop -> saved-loop bar; then idle with the last clip kept.
        worker.preview_active = False
        worker.last_saved = True
        worker.last_clip_number = 1
        worker.last_range = (10, 25)
        worker._refresh_bar()
        self.assertEqual(hud.last_bar["text"],
                         "Loop clip 1 SAVED  |  00:10 - 00:25  |  V stop  |  B new"
                         if worker.preview_active else
                         "Clip 1 saved  00:10 - 00:25  |  M replay  |  C clips (2)  |  B new")
        self.assertEqual(hud.last_bar["text"],
                         "Clip 1 saved  00:10 - 00:25  |  M replay  |  C clips (2)  |  B new")

        # Picker open -> the picker's own key hints become the bar.
        worker.handle_picker_next()
        self.assertTrue(worker.picker_open)
        worker.tick()
        self.assertEqual(hud.last_bar["text"], worker._picker_hud()[0])
        self.assertIn("Pick clip", hud.last_bar["text"])
        self.assertEqual(hud.last_bar["color"], "#60a5fa")
        worker.handle_picker_close()

        # Full playback -> playback hints in the bar.
        worker.clip_play_mode = "full"
        worker.clip_play_entries = [worker.clips[0]]
        worker.clip_play_index = 0
        worker._refresh_bar()
        self.assertEqual(hud.last_bar["color"], "#38bdf8")
        self.assertIn("Playing clip #1 FULL", hud.last_bar["text"])

        # New video without video_path (stopped) -> bar hidden again.
        worker.video_path = ""
        worker._refresh_bar()
        self.assertEqual(hud.last_bar["text"], "")

    def test_n_next_while_looping_saved_clip_advances_and_wraps(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 40, r"C:\Clips\video - clip 2.mp4"),
            fw.ClipEntry(3, 50, 60, r"C:\Clips\video - clip 3.mp4"),
        ]
        worker, rc, hud, _data = self._loaded_worker(tmp, video, clips)
        # C opens on newest (#3); Left -> #2; C again loops #2.
        worker.handle_picker_next()
        worker.handle_picker_move(-1)
        worker.handle_picker_next()
        self.assertTrue(worker.preview_active)
        self.assertEqual(worker.last_clip_number, 2)
        self.assertEqual(rc.seeks, [30])
        self.assertIn("Loop clip 2 SAVED", hud.shows[-1]["text"])
        self.assertIn("N next", hud.shows[-1]["text"])

        # N jumps to the next saved clip at once and keeps looping.
        worker.handle_n_key()
        self.assertTrue(worker.preview_active)
        self.assertEqual(worker.last_clip_number, 3)
        self.assertEqual(worker.last_range, (50, 60))
        self.assertEqual(rc.seeks, [30, 50])
        self.assertIn("Loop clip 3 SAVED", hud.shows[-1]["text"])
        self.assertIn("Next clip", worker.snapshot()["last_action"])
        self.assertEqual(worker.snapshot()["last_clip"], 3)

        # N again wraps from the last clip back to clip 1.
        worker.handle_n_key()
        self.assertEqual(worker.last_clip_number, 1)
        self.assertEqual(worker.last_range, (10, 25))
        self.assertEqual(rc.seeks, [30, 50, 10])
        self.assertIn("Loop clip 1 SAVED", hud.shows[-1]["text"])
        # Loop wrap still works at the new clip's timer end.
        worker.preview_guard_until = 0
        worker._last_preview_poll = 0
        rc.now = 25
        worker.tick()
        self.assertEqual(rc.seeks[-1], 10)

        # M toggles the loop off; the last clip stays selected/saved.
        worker.handle_toggle_preview()
        self.assertFalse(worker.preview_active)
        self.assertEqual(worker.last_clip_number, 1)

    def test_n_still_saves_when_the_loop_is_unsaved(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "Holiday.mkv"
        worker, rc, hud, _data = make_worker(tmp)
        worker.on_new_input(str(video))
        rc.now = 10
        worker.handle_mark()
        rc.now = 25
        worker.handle_mark()
        self.assertTrue(worker.preview_active)
        self.assertFalse(worker.last_saved)
        with mock.patch.object(fw.shutil, "which", return_value=r"C:\ffmpeg.exe"), \
             mock.patch.object(fw.subprocess, "Popen", FakePopen):
            worker.handle_n_key()
        self.assertEqual(len(worker.jobs), 1)
        self.assertIn("Saving clip 1", hud.shows[-1]["text"])
        worker.tick()
        self.assertTrue(worker.last_saved)
        self.assertIn("Loop clip 1 SAVED", hud.shows[-1]["text"])

    def test_n_in_picker_moves_to_next_clip_without_closing(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 40, r"C:\Clips\video - clip 2.mp4"),
            fw.ClipEntry(3, 50, 60, r"C:\Clips\video - clip 3.mp4"),
        ]
        worker, rc, hud, _data = self._loaded_worker(tmp, video, clips)
        worker.handle_picker_next()  # opens on newest (#3 -> index 2)
        worker.handle_n_key()        # N = next -> wraps to clip 1 (index 0)
        self.assertTrue(worker.picker_open)
        self.assertEqual(worker.picker_index, 0)
        worker.handle_n_key()
        self.assertEqual(worker.picker_index, 1)
        self.assertEqual(rc.seeks, [])
        self.assertIn("Pick clip 2/3", hud.shows[-1]["text"])

    def test_n_next_during_full_play_and_countdown_timer(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 40, r"C:\Clips\video - clip 2.mp4"),
            fw.ClipEntry(3, 50, 60, r"C:\Clips\video - clip 3.mp4"),
        ]
        worker, rc, hud, _data = self._loaded_worker(tmp, video, clips)
        worker.handle_picker_next()           # open on #3 (index 2)
        worker.handle_picker_move(-1)         # -> #2
        worker.handle_picker_move(-1)         # -> #1
        worker.handle_picker_play("full")
        self.assertEqual(worker.clip_play_mode, "full")
        self.assertEqual(rc.seeks, [10])
        self.assertEqual(worker.clip_play_time, 10)
        text = hud.shows[-1]["text"]
        self.assertIn("Playing clip #1 FULL", text)
        self.assertIn("ends in 15s", text)
        self.assertIn("N next", text)

        # N skips the timer and continues full playback with the next clip.
        worker.handle_n_key()
        self.assertEqual(worker.clip_play_mode, "all")
        self.assertEqual(worker.clip_play_index, 1)
        self.assertEqual(worker.last_clip_number, 2)
        self.assertEqual(rc.seeks, [10, 30])
        self.assertEqual(worker.clip_play_time, 30)
        text = hud.shows[-1]["text"]
        self.assertIn("Playing all clips 2/3", text)
        self.assertIn("next in 10s", text)
        self.assertIn("N next", text)

        # N skips to clip 3, then wraps back to clip 1.
        worker.handle_n_key()
        self.assertEqual(worker.last_clip_number, 3)
        self.assertEqual(rc.seeks[-1], 50)
        self.assertIn("next in 10s", hud.shows[-1]["text"])
        worker.handle_n_key()
        self.assertEqual(worker.clip_play_index, 0)
        self.assertEqual(rc.seeks[-1], 10)
        self.assertIn("Playing all clips 1/3", hud.shows[-1]["text"])

        # The countdown follows VLC's clock and auto-advance still fires on time.
        def tick_at(now):
            worker.clip_play_guard_until = 0
            worker._last_play_poll = 0
            rc.now = now
            worker.tick()

        tick_at(18)
        self.assertEqual(worker.clip_play_mode, "all")
        self.assertEqual(worker.clip_play_index, 0)
        self.assertIn("next in 7s", hud.last_bar["text"])
        tick_at(25)  # timer end -> next clip automatically
        self.assertEqual(worker.clip_play_index, 1)
        self.assertEqual(worker.last_clip_number, 2)
        self.assertEqual(rc.seeks[-1], 30)
        self.assertIn("Playing all clips 2/3", hud.last_bar["text"])
        self.assertIn("next in 10s", hud.last_bar["text"])
        tick_at(33)
        self.assertIn("next in 7s", hud.last_bar["text"])

        # V still stops the playback.
        worker.handle_cancel()
        self.assertEqual(worker.clip_play_mode, "")
        self.assertIsNone(worker.clip_play_time)

    def test_new_input_loads_each_videos_own_clips_and_resets_old_state(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = make_worker(tmp)
        v1 = tmp / "one.mp4"
        v2 = tmp / "two.mp4"
        v3 = tmp / "three.mp4"
        fw.save_clips(fw.clips_file_path(data, str(v1)), [
            fw.ClipEntry(1, 5, 15, str(tmp / "Clips" / "one - clip 1.mp4")),
            fw.ClipEntry(2, 20, 30, str(tmp / "Clips" / "one - clip 2.mp4")),
        ])
        fw.save_clips(fw.clips_file_path(data, str(v2)), [
            fw.ClipEntry(1, 100, 110, str(tmp / "Clips" / "two - clip 1.mp4")),
        ])

        worker.on_new_input(str(v1))
        self.assertEqual([c.number for c in worker.clips], [1, 2])
        rc.now = 1  # before the first saved clip
        worker.tick()
        # A video that already has saved clips starts automatically.
        self.assertTrue(worker.video_activated)
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips (2)")

        # Loop clip 2 on video 1, then VLC reports a new video (new input).
        worker.handle_picker_next()   # opens on newest (#2)
        worker.handle_picker_next()   # loops it
        self.assertTrue(worker.preview_active)
        self.assertEqual(worker.last_clip_number, 2)
        hidden_before = hud.hidden

        worker.on_new_input(str(v2))
        self.assertFalse(worker.preview_active)
        self.assertTrue(worker.video_activated)
        self.assertEqual([c.number for c in worker.clips], [1])
        self.assertEqual((worker.clips[0].start, worker.clips[0].end), (100, 110))
        self.assertIsNone(worker.last_range)
        self.assertIsNone(worker.last_clip_number)
        self.assertFalse(worker.last_saved)
        self.assertIsNone(worker.a)
        self.assertEqual(worker.snapshot()["video"], str(v2))
        self.assertEqual(worker.snapshot()["clips_file"],
                         str(fw.clips_file_path(data, str(v2))))
        self.assertGreaterEqual(hud.hidden, hidden_before + 1)
        rc.now = 0  # not inside video 2's saved clip (100-110)
        worker.tick()
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips (1)")
        self.assertNotIn("Clip 2", hud.last_bar["text"])

        # A brand new video with no history shows no clips at all.
        worker.on_new_input(str(v3))
        self.assertEqual(worker.clips, [])
        worker.tick()
        self.assertEqual(hud.last_bar["text"], "")
        activate_worker(worker, data, v3)
        worker.tick()
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips")
        self.assertEqual(worker.snapshot()["clips_file"],
                         str(fw.clips_file_path(data, str(v3))))

    def test_panel_hint_switches_video_only_when_newer_than_last_change(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = make_worker(tmp)
        old_path = r"C:\Videos\Old.mp4"
        new_path = r"C:\Videos\New.mp4"
        fw.save_clips(fw.clips_file_path(data, old_path), [
            fw.ClipEntry(1, 10, 20, r"C:\Clips\Old - clip 1.mp4"),
        ])
        worker.on_new_input(old_path)
        self.assertEqual(len(worker.clips), 1)

        # A hint written at (or before) the same second as the last video
        # change must not override what VLC's remote control reported.
        now = int(time.time())
        (data / "video_hint.ini").write_text(
            "uri=file:///C:/Videos/New.mp4\nupdated=" + str(now) + "\n", encoding="utf-8")
        worker.apply_video_hint()
        self.assertEqual(worker.video_path, old_path)

        # A hint written later (panel opened on the new video) switches over
        # and loads that video's own (empty) clip list.
        later = now + 10
        with mock.patch.object(fw.time, "time", return_value=float(later)):
            (data / "video_hint.ini").write_text(
                "uri=file:///C:/Videos/New.mp4\nupdated=" + str(later) + "\n", encoding="utf-8")
            worker.apply_video_hint()
        self.assertEqual(worker.video_path, new_path)
        self.assertEqual(worker.clips, [])
        self.assertIsNone(worker.last_range)

    def test_tick_polls_panel_hint_even_when_video_is_known(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = make_worker(tmp)
        worker.on_new_input(r"C:\Videos\Old.mp4")
        worker._last_hint_check = 0.0
        now = int(time.time()) + 20
        with mock.patch.object(fw.time, "time", return_value=float(now)):
            (data / "video_hint.ini").write_text(
                "uri=file:///C:/Videos/New.mp4\nupdated=" + str(now) + "\n", encoding="utf-8")
            worker.tick()
        self.assertEqual(worker.video_path, r"C:\Videos\New.mp4")

    def test_tick_polls_vlc_status_and_switches_video_when_input_changes(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = make_worker(tmp)
        v1 = tmp / "one.mp4"
        v2 = tmp / "two.mp4"
        fw.save_clips(fw.clips_file_path(data, str(v1)), [
            fw.ClipEntry(1, 5, 15, str(tmp / "Clips" / "one - clip 1.mp4")),
        ])
        fw.save_clips(fw.clips_file_path(data, str(v2)), [
            fw.ClipEntry(1, 50, 60, str(tmp / "Clips" / "two - clip 1.mp4")),
            fw.ClipEntry(2, 70, 80, str(tmp / "Clips" / "two - clip 2.mp4")),
        ])
        worker.on_new_input(str(v1))
        activate_worker(worker, data, v1)
        rc.now = 0  # not inside video 1's saved clip (5-15)
        worker.tick()
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips (1)")

        # VLC switches to video 2 while the helper is idle; the periodic
        # `status` poll must pick it up, load video 2's own clips, and show
        # its bar automatically because it already has saved clips.
        rc.status_new_input = str(v2)
        worker._last_input_poll = 0.0
        worker.tick()
        self.assertGreaterEqual(rc.status_calls, 1)
        self.assertEqual(worker.video_path, str(v2))
        self.assertTrue(worker.video_activated)
        self.assertEqual([(c.number, c.start, c.end) for c in worker.clips],
                         [(1, 50, 60), (2, 70, 80)])
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips (2)")
        self.assertEqual(worker.snapshot()["video"], str(v2))

    def test_save_job_finishing_after_video_switch_keeps_own_history_and_no_toast(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = make_worker(tmp)
        v1 = tmp / "Holiday.mkv"
        v2 = tmp / "Other.mkv"
        worker.on_new_input(str(v1))
        rc.now = 10
        worker.handle_mark()
        rc.now = 25
        worker.handle_mark()
        self._save(worker)
        self.assertEqual(len(worker.jobs), 1)

        # Switch to a different video before ffmpeg finishes.
        worker.on_new_input(str(v2))
        self.assertEqual(worker.clips, [])
        shows_before = len(hud.shows)
        worker.tick()  # FakePopen completes now

        # No old-video toast over the new video, and the new video stays empty.
        self.assertEqual(len(hud.shows), shows_before)
        self.assertEqual(worker.clips, [])
        self.assertFalse(worker.last_saved)
        # The clip is still recorded in video 1's own history file.
        saved = fw.load_clips(fw.clips_file_path(data, str(v1)))
        self.assertEqual(len(saved), 1)
        self.assertEqual((saved[0].start, saved[0].end), (10, 25))
        self.assertEqual(fw.load_clips(fw.clips_file_path(data, str(v2))), [])

    def test_new_video_bar_hidden_and_hotkeys_off_until_panel_activation(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = make_worker(tmp)
        video = tmp / "Fresh.mp4"
        other = tmp / "Other.mp4"
        worker.on_new_input(str(video))
        self.assertFalse(worker.video_activated)
        self.assertEqual(worker.snapshot()["activated"], "0")
        worker.tick()
        self.assertEqual(hud.last_bar["text"], "")
        self.assertGreaterEqual(hud.hidden, 1)
        # Hotkeys do nothing before the extension panel was clicked.
        rc.now = 10
        self.assertFalse(worker.dispatch_hotkey(fw.HOTKEY_A))
        self.assertIsNone(worker.a)
        self.assertFalse(worker.dispatch_hotkey(fw.HOTKEY_PICKER))
        self.assertFalse(worker.picker_open)

        # Clicking View > FastClip writes activate.ini for the current video.
        activate_worker(worker, data, video)
        self.assertTrue(worker.video_activated)
        self.assertEqual(worker.snapshot()["activated"], "1")
        worker.tick()
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips")
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_A))
        self.assertEqual(worker.a, 10)

        # Opening another video hides everything again until it is activated.
        worker.on_new_input(str(other))
        self.assertFalse(worker.video_activated)
        worker.tick()
        self.assertEqual(hud.last_bar["text"], "")
        self.assertFalse(worker.dispatch_hotkey(fw.HOTKEY_A))

    def test_panel_activation_switches_to_old_video_and_loads_its_saved_clips(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = make_worker(tmp)
        old = tmp / "[Old] Clip 🤓 - 4K.mp4"
        other = tmp / "Other.mp4"
        saved = [
            fw.ClipEntry(1, 419, 426, str(tmp / "Clips" / "old - clip 1.mp4")),
            fw.ClipEntry(2, 467, 497, str(tmp / "Clips" / "old - clip 2.mp4")),
            fw.ClipEntry(3, 501, 505, str(tmp / "Clips" / "old - clip 3.mp4")),
            fw.ClipEntry(4, 553, 589, str(tmp / "Clips" / "old - clip 4.mp4")),
            fw.ClipEntry(5, 1047, 1054, str(tmp / "Clips" / "old - clip 5.mp4")),
        ]
        fw.save_clips(fw.clips_file_path(data, str(old)), saved)
        worker.on_new_input(str(other))
        self.assertEqual(worker.clips, [])

        # Panel clicked while the old video is playing: activate.ini carries
        # its percent-encoded URI (brackets, spaces, emoji).
        activate_worker(worker, data, old, nonce="old-1")
        self.assertEqual(worker.video_path, str(old))
        self.assertTrue(worker.video_activated)
        self.assertEqual([(c.number, c.start, c.end) for c in worker.clips],
                         [(1, 419, 426), (2, 467, 497), (3, 501, 505), (4, 553, 589), (5, 1047, 1054)])
        self.assertEqual(worker.snapshot()["clips_file"],
                         str(fw.clips_file_path(data, str(old))))
        worker.tick()
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips (5)")
        self.assertIn("FastClip active: [Old] Clip", worker.snapshot()["last_action"])

    def test_stale_activation_from_previous_helper_session_is_ignored(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = make_worker(tmp)
        video = tmp / "video.mp4"
        worker.on_new_input(str(video))
        stale = int(time.time()) - 3600
        activate_worker(worker, data, video, updated=stale, nonce="old")
        self.assertFalse(worker.video_activated)
        worker.tick()
        self.assertEqual(hud.last_bar["text"], "")
        # A fresh click activates normally.
        activate_worker(worker, data, video, nonce="new")
        self.assertTrue(worker.video_activated)
        worker.tick()
        self.assertIn("Ready", hud.last_bar["text"])

    def test_tick_polls_activate_file_while_helper_is_running(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = make_worker(tmp)
        video = tmp / "video.mp4"
        worker.on_new_input(str(video))
        self.assertFalse(worker.video_activated)
        uri = video.as_uri()
        now = int(time.time())
        (data / "activate.ini").write_text(
            f"uri={uri}\nupdated={now}\nnonce=live-1\n", encoding="utf-8")
        worker._last_activate_check = 0.0
        worker.tick()
        self.assertTrue(worker.video_activated)
        self.assertIn("Ready  |  B start / end = loop  |  C clips", hud.last_bar["text"])

    def test_multi_vlc_switching_and_activation_route_to_the_right_window(self):
        tmp = Path(tempfile.mkdtemp())
        v1 = tmp / "one.mp4"
        v2 = tmp / "two.mp4"
        v3 = tmp / "three.mp4"
        worker, rc1, hud, data = make_worker(tmp)
        rc2 = FakeRc(now=50)
        worker._register_client(2, rc2)
        fw.save_clips(fw.clips_file_path(data, str(v1)), [
            fw.ClipEntry(1, 10, 20, str(tmp / "Clips" / "one - clip 1.mp4")),
        ])
        fw.save_clips(fw.clips_file_path(data, str(v2)), [
            fw.ClipEntry(1, 100, 110, str(tmp / "Clips" / "two - clip 1.mp4")),
        ])
        worker._client_paths[0] = str(v1)
        worker._client_paths[2] = str(v2)
        worker.on_new_input(str(v1))
        activate_worker(worker, data, v1, nonce="n1")
        self.assertTrue(worker.video_activated)
        self.assertEqual(worker.active_pid, 0)

        # Focus moves to the second VLC window: its own video and clips load,
        # and because it already has saved clips its bar starts automatically.
        worker.switch_vlc(2)
        self.assertEqual(worker.active_pid, 2)
        self.assertIs(worker.rc, rc2)
        self.assertEqual(worker.video_path, str(v2))
        self.assertEqual([c.number for c in worker.clips], [1])
        self.assertEqual(worker.clips[0].start, 100)
        self.assertTrue(worker.video_activated)
        worker._refresh_bar()
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips (1)")
        # Loop commands go only to rc2.
        worker.handle_picker_next()
        worker.handle_picker_next()
        self.assertTrue(worker.preview_active)
        self.assertEqual(rc2.seeks, [100])
        self.assertEqual(rc1.seeks, [])

        # Back to the first window: it was already activated, so bar and keys
        # come back, and commands go only to rc1.
        worker.switch_vlc(0)
        self.assertEqual(worker.active_pid, 0)
        self.assertIs(worker.rc, rc1)
        self.assertEqual(worker.video_path, str(v1))
        self.assertTrue(worker.video_activated)
        self.assertFalse(worker.preview_active)
        worker.handle_picker_next()
        worker.handle_picker_next()
        self.assertEqual(rc1.seeks, [10])
        self.assertEqual(rc2.seeks, [100])

        # Clicking View > FastClip in window 1 while window 2 is active must
        # target window 1, not the previously active VLC.
        worker.switch_vlc(2)
        activate_worker(worker, data, v1, nonce="n3")
        self.assertEqual(worker.active_pid, 0)
        self.assertIs(worker.rc, rc1)
        self.assertEqual(worker.video_path, str(v1))
        self.assertTrue(worker.video_activated)

        # A new input on the active VLC clears its activation and hides it.
        worker._on_client_input(0, str(v3))
        self.assertEqual(worker.video_path, str(v3))
        self.assertFalse(worker.video_activated)
        # A new input on an inactive VLC only records its path.
        worker.switch_vlc(2)
        worker._on_client_input(0, str(v1))
        self.assertEqual(worker.video_path, str(v2))
        self.assertEqual(worker.active_pid, 2)

    def test_discover_vlc_ports_maps_only_vlc_listeners(self):
        listeners = {10: [42121, 999], 20: [52746], 30: [80], 4: [123]}
        names = {10: "vlc.exe", 20: "VLC.EXE", 30: "chrome.exe", 4: "System"}
        kinds = {42121: "rc", 999: "cli", 52746: "rc", 80: "cli", 123: "rc"}
        probe = mock.Mock(side_effect=lambda port: kinds.get(port))
        with mock.patch.object(fw, "tcp_listening_ports", return_value=listeners), \
             mock.patch.object(fw, "process_image_name", side_effect=lambda pid: names.get(pid, "")), \
             mock.patch.object(fw, "probe_vlc_port", probe), \
             mock.patch.dict(fw._VLC_INTERFACE_CACHE, {}, clear=True):
            self.assertEqual(fw.discover_vlc_ports(), {10: 42121, 20: 52746})
            # The second call reuses the cached port classification.
            self.assertEqual(fw.discover_vlc_cli_ports(), {10: 999})
            self.assertEqual(probe.call_count, 3)
            self.assertEqual(fw._VLC_INTERFACE_CACHE[10][1], {"rc": 42121, "cli": 999})
            # The HTTP-looking port on Chrome's pid is never probed.
            probed = sorted(call.args[0] for call in probe.call_args_list)
            self.assertEqual(probed, [999, 42121, 52746])

    def test_activation_prefers_matching_video_over_other_foreground_vlc(self):
        tmp = Path(tempfile.mkdtemp())
        v1 = tmp / "one.mp4"
        v2 = tmp / "two.mp4"
        worker, rc1, hud, data = make_worker(tmp)
        rc2 = FakeRc(now=50)
        worker._register_client(2, rc2)
        worker._client_paths[0] = str(v1)
        worker._client_paths[2] = str(v2)
        worker.active_pid = 2
        worker.rc = rc2
        worker.video_path = str(v2)
        # Foreground says VLC pid 2, but the panel activation is for video 1
        # which is playing in pid 0: route to pid 0.
        with mock.patch.object(fw, "foreground_window_info", return_value=(1, 2, "vlc.exe")):
            activate_worker(worker, data, v1, nonce="fg-test")
        self.assertEqual(worker.active_pid, 0)
        self.assertIs(worker.rc, rc1)
        self.assertEqual(worker.video_path, str(v1))
        self.assertTrue(worker.video_activated)

    def test_a_steps_one_frame_back_and_never_changes_the_bar(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        worker, rc, hud, data = make_worker(tmp, now=10)
        worker.on_new_input(str(video))
        activate_worker(worker, data, video)
        rc.now = 2
        worker.tick()
        bar_before = hud.last_bar["text"]
        shows_before = len(hud.shows)

        # While playing: A pauses and steps back one frame (25 fps fallback = 40 ms).
        rc.paused = False
        rc.now = 10
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_FRAME_PREV))
        self.assertTrue(rc.paused)
        self.assertEqual(len(rc.seek_percent_calls), 1)
        self.assertAlmostEqual(rc.seek_percent_calls[0], 9.98, places=2)
        self.assertIn("Previous frame at 00:09.98", worker.snapshot()["last_action"])
        self.assertEqual(worker.snapshot()["last_result"], "paused")
        # Frame stepping must not show on the bar or toast anything.
        self.assertEqual(hud.last_bar["text"], bar_before)
        self.assertEqual(len(hud.shows), shows_before)

        # Already paused: each A goes back exactly one more frame.
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_FRAME_PREV))
        self.assertEqual(len(rc.seek_percent_calls), 2)
        self.assertAlmostEqual(rc.seek_percent_calls[1], 9.94, places=2)
        self.assertIn("Previous frame at 00:09.94", worker.snapshot()["last_action"])
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_FRAME_PREV))
        self.assertAlmostEqual(rc.seek_percent_calls[2], 9.90, places=2)
        self.assertEqual(hud.last_bar["text"], bar_before)
        self.assertEqual(len(hud.shows), shows_before)

        # A while looping stops the loop so the frame can be stepped freely.
        rc.paused = False
        rc.now = 5
        worker.handle_mark()
        rc.now = 8
        worker.handle_mark()
        self.assertTrue(worker.preview_active)
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_FRAME_PREV))
        self.assertFalse(worker.preview_active)
        self.assertTrue(rc.paused)

    def test_a_in_picker_still_plays_all_and_never_steps_frames(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 40, r"C:\Clips\video - clip 2.mp4"),
        ]
        worker, rc, hud, data = self._loaded_worker(tmp, video, clips)
        worker.handle_picker_next()
        self.assertTrue(worker.picker_open)
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_ALL))
        self.assertEqual(worker.clip_play_mode, "all")
        self.assertEqual(rc.seek_percent_calls, [])
        self.assertFalse(rc.paused)

    def _loop_worker(self, tmp, duration=100.0):
        video = tmp / "video.mp4"
        worker, rc, hud, data = make_worker(tmp)
        worker.on_new_input(str(video))
        activate_worker(worker, data, video)
        worker._duration_path = str(video)
        worker._duration_s = duration
        return worker, rc, hud, data, video

    def test_loop_edge_steppers_move_one_second_and_jump_paused(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data, video = self._loop_worker(tmp)
        self._mark(worker, rc, 10, 25)
        self.assertTrue(worker.preview_active)
        rc.now = 12
        worker.preview_guard_until = 0
        worker._last_preview_poll = 0
        worker.tick()
        self.assertIn("Loop  [±S] 00:10 - 00:25 [±E]", hud.last_bar["text"])
        self.assertEqual((hud.last_bar["text"].count("[±S]"), hud.last_bar["text"].count("[±E]")), (1, 1))

        # Click + on the start: jumps to 11s paused, loop stays armed.
        rc.paused = False
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_START_PLUS))
        self.assertEqual(rc.seek_percent_calls, [11.0])
        self.assertEqual(worker.last_range, (11, 25))
        self.assertTrue(rc.paused)
        self.assertTrue(worker.preview_active)
        self.assertFalse(worker.last_saved)
        self.assertEqual(worker.message, "paused")
        self.assertEqual(worker.snapshot()["last_action"], "Loop 00:11 - 00:25")
        worker.tick()
        self.assertIn("Loop  [±S] 00:11 - 00:25 [±E]", hud.last_bar["text"])

        # Click - on the start: back to 10s.
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_START_MINUS))
        self.assertEqual(rc.seek_percent_calls, [11.0, 10.0])
        self.assertEqual(worker.last_range, (10, 25))
        self.assertTrue(rc.paused)
        self.assertTrue(worker.preview_active)

        # Click + on the end: 26s, jumps to the end edge paused.
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_END_PLUS))
        self.assertEqual(rc.seek_percent_calls, [11.0, 10.0, 26.0])
        self.assertEqual(worker.last_range, (10, 26))
        self.assertTrue(rc.paused)
        self.assertTrue(worker.preview_active)
        self.assertEqual(worker.snapshot()["last_action"], "Loop 00:10 - 00:26")

        # Click - on the end: back to 25s.
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_END_MINUS))
        self.assertEqual(rc.seek_percent_calls, [11.0, 10.0, 26.0, 25.0])
        self.assertEqual(worker.last_range, (10, 25))
        worker.tick()
        self.assertIn("Loop  [±S] 00:10 - 00:25 [±E]", hud.last_bar["text"])

        # Outside an unsaved loop the stepper actions do nothing.
        worker.preview_active = False
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_START_PLUS))
        self.assertEqual(len(rc.seek_percent_calls), 4)
        self.assertEqual(worker.last_range, (10, 25))

    def test_loop_edge_steppers_reject_out_of_bounds_with_red_flash(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data, video = self._loop_worker(tmp, duration=30.0)
        self._mark(worker, rc, 0, 25)
        rc.paused = False
        calls = len(rc.seek_percent_calls)
        shows = len(hud.shows)
        # Start cannot go below 00:00.
        worker.dispatch_hotkey(fw.HOTKEY_START_MINUS)
        self.assertEqual(len(rc.seek_percent_calls), calls)
        self.assertEqual(worker.last_range, (0, 25))
        self.assertFalse(rc.paused, "an invalid click must not pause or move VLC")
        self.assertEqual(hud.shows[-1]["color"], "#f87171")
        self.assertEqual(hud.shows[-1]["duration"], 0.35)
        self.assertIn("00:00 - 00:25", hud.shows[-1]["text"])
        self.assertEqual(len(hud.shows), shows + 1)

        # Start cannot reach or pass the end.
        worker.last_range = (24, 25)
        worker.dispatch_hotkey(fw.HOTKEY_START_PLUS)
        self.assertEqual(len(rc.seek_percent_calls), calls)
        self.assertEqual(worker.last_range, (24, 25))
        self.assertEqual(hud.shows[-1]["color"], "#f87171")

        # End cannot reach or pass the start.
        worker.last_range = (10, 11)
        worker.dispatch_hotkey(fw.HOTKEY_END_MINUS)
        self.assertEqual(len(rc.seek_percent_calls), calls)
        self.assertEqual(worker.last_range, (10, 11))
        self.assertEqual(hud.shows[-1]["color"], "#f87171")

        # End cannot go past the video duration.
        worker.last_range = (10, 30)
        worker.dispatch_hotkey(fw.HOTKEY_END_PLUS)
        self.assertEqual(len(rc.seek_percent_calls), calls)
        self.assertEqual(worker.last_range, (10, 30))
        self.assertEqual(hud.shows[-1]["color"], "#f87171")

        # A saved clip's loop bar has no steppers.
        worker.last_range = (10, 25)
        self._save(worker)
        worker.tick()
        self.assertTrue(worker.last_saved)
        self.assertTrue(worker.preview_active)
        worker.dispatch_hotkey(fw.HOTKEY_END_PLUS)
        self.assertEqual(len(rc.seek_percent_calls), calls)
        self.assertEqual(worker.last_range, (10, 25))

    def test_looping_does_not_wrap_while_paused_on_an_edge(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data, video = self._loop_worker(tmp)
        self._mark(worker, rc, 10, 25)
        self.assertEqual(rc.seeks, [10])
        # Paused at the end edge (e.g. after a + / - click or frame step): no wrap.
        rc.now = 25
        rc.paused = True
        worker.preview_guard_until = 0
        worker._last_preview_poll = 0
        worker.tick()
        self.assertEqual(rc.seeks, [10])
        self.assertTrue(worker.preview_active)
        # Resuming playback (Space) makes the loop wrap again away from the edge.
        rc.paused = False
        rc.now = 24
        worker.preview_guard_until = 0
        worker._last_preview_poll = 0
        worker.tick()
        rc.now = 25
        worker.preview_guard_until = 0
        worker._last_preview_poll = 0
        worker.tick()
        self.assertEqual(rc.seeks, [10, 10])

        # Fractional edges: wrap at the nearest whole second VLC reports and
        # seek back to the exact fractional start with a percent seek.
        rc.paused = False
        worker.last_range = (10.01, 25.66)
        rc.now = 25
        worker.preview_guard_until = 0
        worker._last_preview_poll = 0
        worker.tick()
        self.assertEqual(rc.seek_percent_calls, [])
        rc.now = 26
        worker.preview_guard_until = 0
        worker._last_preview_poll = 0
        worker.tick()
        self.assertEqual(rc.seek_percent_calls, [10.01])

    def test_nudged_range_saves_the_exact_seconds(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data, video = self._loop_worker(tmp)
        self._mark(worker, rc, 10, 25)
        rc.paused = False
        worker.dispatch_hotkey(fw.HOTKEY_START_PLUS)
        worker.dispatch_hotkey(fw.HOTKEY_END_PLUS)
        self.assertEqual(worker.last_range, (11, 26))
        self._save(worker)
        self.assertEqual(len(worker.jobs), 1)
        job = worker.jobs[0]
        self.assertEqual((job.start, job.end), (11, 26))
        self.assertEqual(job.cmd[job.cmd.index("-ss") + 1], "11")
        self.assertEqual(job.cmd[job.cmd.index("-to") + 1], "26")
        self.assertEqual(job.cmd[-1], str(video.parent / "Clips" / "video - clip 1.mp4"))
        rc.now = 12
        worker.preview_guard_until = 0
        worker._last_preview_poll = 0
        worker.tick()
        self.assertTrue(worker.last_saved)
        self.assertEqual(len(worker.clips), 1)
        self.assertEqual((worker.clips[0].start, worker.clips[0].end), (11, 26))
        tsv_path = fw.clips_file_path(data, str(video))
        tsv = tsv_path.read_text(encoding="utf-8")
        self.assertIn("1\t11\t26\t", tsv)
        loaded = fw.load_clips(tsv_path)
        self.assertEqual((loaded[0].start, loaded[0].end), (11, 26))
        # The picker list shows the saved whole-second times.
        worker.handle_picker_next()
        self.assertIn("00:11 - 00:26", hud.shows[-1]["text"])

    def test_clip_detection_bar_appears_inside_saved_clip_and_resets_after(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 40, r"C:\Clips\video - clip 2.mp4"),
        ]
        worker, rc, hud, data = self._loaded_worker(tmp, video, clips)
        # Normal playback before any saved clip -> plain Ready bar, no detection.
        rc.now = 5
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertIsNone(worker.detected_clip)
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips (2)")
        self.assertEqual(worker.snapshot()["detected_clip"], "")

        # Playback enters saved clip 2 -> the bar shows its number and L loop.
        rc.now = 35
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertEqual(worker.detected_clip.number, 2)
        self.assertEqual(hud.last_bar["text"],
                         "Clip #2 here  00:30 - 00:40  |  B start / end  |  L loop  |  C clips (2)")
        self.assertEqual(hud.last_bar["color"], "#fbbf24")
        self.assertEqual(worker.snapshot()["detected_clip"], 2)
        self.assertEqual(worker.snapshot()["detected_start"], 30)
        self.assertEqual(worker.snapshot()["detected_end"], 40)

        # Playback leaves the clip -> the bar resets to normal at once.
        rc.now = 45
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertIsNone(worker.detected_clip)
        self.assertEqual(hud.last_bar["text"], "Ready  |  B start / end = loop  |  C clips (2)")

        # The clip end is exclusive: exactly at the end it is already out.
        rc.now = 40
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertIsNone(worker.detected_clip)
        rc.now = 30
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertEqual(worker.detected_clip.number, 2)

        # Seeking straight into another saved clip detects it just as fast.
        rc.now = 12
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertEqual(worker.detected_clip.number, 1)
        self.assertIn("Clip #1 here  00:10 - 00:25  |  B start / end  |  L loop", hud.last_bar["text"])

    def test_l_hotkey_loops_the_detected_clip_immediately(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 40, r"C:\Clips\video - clip 2.mp4"),
            fw.ClipEntry(3, 50, 60, r"C:\Clips\video - clip 3.mp4"),
        ]
        worker, rc, hud, data = self._loaded_worker(tmp, video, clips)
        rc.now = 33
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertEqual(worker.detected_clip.number, 2)

        # Pressing L (or clicking the L loop chip, same hotkey id) loops clip 2.
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_LOOP_DETECTED))
        self.assertTrue(worker.preview_active)
        self.assertIsNone(worker.detected_clip)
        self.assertEqual(worker.last_range, (30, 40))
        self.assertEqual(worker.last_clip_number, 2)
        self.assertTrue(worker.last_saved)
        self.assertEqual(rc.seeks[-1], 30)
        self.assertIn("Loop clip 2 SAVED", hud.shows[-1]["text"])
        self.assertTrue(hud.shows[-1]["sticky"])
        worker.tick()
        self.assertIn("Loop clip 2 SAVED", hud.last_bar["text"])

        # While looping, detection stays off even if the time is in a clip.
        rc.now = 55
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertIsNone(worker.detected_clip)
        self.assertIn("Loop clip 2 SAVED", hud.last_bar["text"])

    def test_b_inside_detected_clip_creates_a_new_clip(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 60, r"C:\Clips\video - clip 2.mp4"),
        ]
        worker, rc, hud, data = self._loaded_worker(tmp, video, clips)
        rc.now = 35
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertEqual(worker.detected_clip.number, 2)
        self.assertEqual(hud.last_bar["text"],
                         "Clip #2 here  00:30 - 01:00  |  B start / end  |  L loop  |  C clips (2)")

        # B (or clicking B start / end) starts a new mark inside clip 2.
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_A))
        self.assertEqual(worker.a, 35)
        self.assertIsNone(worker.detected_clip)
        worker.tick()
        self.assertIn("Start A 00:35", hud.last_bar["text"])
        rc.now = 42
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_A))
        self.assertEqual(worker.last_range, (35, 42))
        self.assertTrue(worker.preview_active)
        self.assertEqual(rc.seeks[-1], 35)
        # Existing clips are untouched; the new clip saves as clip 3.
        self.assertEqual([(c.number, c.start, c.end) for c in worker.clips],
                         [(1, 10, 25), (2, 30, 60)])
        # The existing clip files live in Clips/, so the next number is 3.
        (tmp / "Clips").mkdir(exist_ok=True)
        (tmp / "Clips" / "video - clip 1.mp4").write_bytes(b"1")
        (tmp / "Clips" / "video - clip 2.mp4").write_bytes(b"2")
        self._save(worker)
        self.assertEqual(worker.jobs[0].number, 3)
        worker.tick()
        self.assertEqual([(c.number, c.start, c.end) for c in worker.clips],
                         [(1, 10, 25), (2, 30, 60), (3, 35, 42)])
        self.assertTrue(worker.last_saved)
        self.assertEqual(worker.last_clip_number, 3)

    def test_clip_detection_is_off_while_marking_or_picking(self):
        tmp = Path(tempfile.mkdtemp())
        video = tmp / "video.mp4"
        clips = [
            fw.ClipEntry(1, 10, 25, r"C:\Clips\video - clip 1.mp4"),
            fw.ClipEntry(2, 30, 40, r"C:\Clips\video - clip 2.mp4"),
        ]
        worker, rc, hud, data = self._loaded_worker(tmp, video, clips)
        rc.now = 33
        worker.handle_mark()  # pending start A
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertIsNone(worker.detected_clip)
        self.assertIn("Start A 00:33", hud.last_bar["text"])
        self.assertFalse(worker.dispatch_hotkey(fw.HOTKEY_LOOP_DETECTED))
        self.assertIsNone(worker.last_range)

        # Cancelling the start brings detection back on the next fast poll.
        worker.handle_cancel()
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertEqual(worker.detected_clip.number, 2)
        self.assertIn("L loop", hud.last_bar["text"])

        # Picker open -> picker bar wins, detection is off.
        worker.handle_picker_next()
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertIsNone(worker.detected_clip)
        self.assertIn("Pick clip", hud.last_bar["text"])
        worker.handle_picker_close()
        worker._last_detect_poll = 0.0
        worker.tick()
        self.assertEqual(worker.detected_clip.number, 2)

        # New video resets any detected clip immediately.
        other = tmp / "other.mp4"
        worker.on_new_input(str(other))
        self.assertIsNone(worker.detected_clip)

    def test_stop_flag_and_quit_state_files(self):
        tmp = Path(tempfile.mkdtemp())
        fw.write_quit_state(tmp, "stopped", "Stopped from the VLC panel")
        text = (tmp / "state.ini").read_text(encoding="utf-8")
        self.assertIn("status=stopped", text)
        self.assertIn("message=Stopped from the VLC panel", text)
        self.assertIn("last_saved=0", text)
        self.assertIn("clips_file=", text)
        # Values with newlines are sanitised to one line.
        (tmp / "state.ini").unlink()
        fw.write_quit_state(tmp, "error", "line one\nline two")
        text = (tmp / "state.ini").read_text(encoding="utf-8")
        self.assertIn("message=line one line two", text)


# ---------------------------------------------------------------------------
# Lua panel (lupa + minimal fake VLC)
# ---------------------------------------------------------------------------

    def _transport_worker(self, tmp, now=20):
        video = tmp / "video.mp4"
        worker, rc, hud, data = make_worker(tmp, now=now)
        worker.on_new_input(str(video))
        activate_worker(worker, data, video)
        return worker, rc, hud, data

    def test_transport_seek_buttons_skip_and_clamp_and_respect_pause(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = self._transport_worker(tmp, now=10)
        rc.paused = False
        rc.now = 10
        for ident, seconds in (
            (fw.HOTKEY_SEEK_P10, 20.0),
            (fw.HOTKEY_SEEK_M5, 15.0),
            (fw.HOTKEY_SEEK_M3, 12.0),
            (fw.HOTKEY_SEEK_P3, 15.0),
            (fw.HOTKEY_SEEK_M1, 14.0),
            (fw.HOTKEY_SEEK_P1, 15.0),
            (fw.HOTKEY_SEEK_P5, 20.0),
            (fw.HOTKEY_SEEK_M10, 10.0),
        ):
            self.assertTrue(worker.dispatch_hotkey(ident))
            self.assertEqual(rc.now, int(seconds))
            self.assertAlmostEqual(rc.seek_percent_calls[-1], seconds, places=3)
            self.assertFalse(rc.paused)
        # Clamp at zero and just before the end; never seek outside the file.
        rc.now = 2
        worker.dispatch_hotkey(fw.HOTKEY_SEEK_M10)
        self.assertAlmostEqual(rc.seek_percent_calls[-1], 0.0)
        rc.now = 95
        worker.dispatch_hotkey(fw.HOTKEY_SEEK_P10)
        self.assertAlmostEqual(rc.seek_percent_calls[-1], 99.75)
        # While paused the jump stays paused (resume, seek, pause).
        rc.paused = True
        rc.now = 30
        worker.dispatch_hotkey(fw.HOTKEY_SEEK_P5)
        self.assertTrue(rc.paused)
        self.assertEqual(rc.now, 35)
        self.assertAlmostEqual(rc.seek_percent_calls[-1], 35.0, places=3)

    def test_transport_play_pause_and_speed_buttons(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = self._transport_worker(tmp, now=20)
        rc.paused = False
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_PLAY_PAUSE))
        self.assertTrue(rc.paused)
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_PLAY_PAUSE))
        self.assertFalse(rc.paused)

        worker._cli_ports[worker.active_pid] = 43210
        sent = []

        def fake_cli(rate):
            sent.append(round(rate, 2))
            return True

        with mock.patch.object(worker, "_set_cli_rate", side_effect=fake_cli):
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_FASTER)
            self.assertEqual(rc.rate, 1.5)
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_FASTER)
            self.assertEqual(rc.rate, 2.0)
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_SLOWER)
            self.assertEqual(rc.rate, 1.5)
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_NORMAL)
            self.assertEqual(rc.rate, 1.0)
            # Speed buttons work while paused, leave VLC paused, and do not
            # use oldrc's faster/slower/normal 1.1x/0.9x commands.
            rc.paused = True
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_SLOWER)
            self.assertEqual(rc.rate, 0.5)
            self.assertTrue(rc.paused)
        self.assertEqual(sent, [1.5, 2.0, 1.5, 1.0, 0.5])
        self.assertEqual(rc.speed_calls, [])

        worker._refresh_bar()
        self.assertIsNotNone(hud.transport)
        self.assertTrue(hud.transport["paused"])
        self.assertAlmostEqual(hud.transport["rate"], 0.5)
        self.assertIsNone(hud.transport["loop_seconds"])

    def test_speed_steps_round_clamp_and_require_cli(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = self._transport_worker(tmp, now=20)
        # Without a Lua CLI port VLC is asked to load one at runtime; if it
        # refuses, the rate stays untouched and the bar says why.
        worker.dispatch_hotkey(fw.HOTKEY_SPEED_FASTER)
        self.assertEqual(rc.rate, 1.0)
        self.assertEqual(rc.start_cli_calls, 1)
        self.assertIn("unavailable", worker.message.lower())
        # If VLC refuses the CLI command, the rate also stays untouched.
        worker._cli_ports[worker.active_pid] = 43210
        with mock.patch.object(worker, "_set_cli_rate", return_value=False):
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_FASTER)
        self.assertEqual(rc.rate, 1.0)
        self.assertEqual(worker.message, "speed unchanged")
        # Effective rate from an older non-0.5 step rounds to the nearest step.
        sent = []

        def fake_cli(rate):
            sent.append(round(rate, 2))
            return True

        with mock.patch.object(worker, "_set_cli_rate", side_effect=fake_cli):
            rc.rate = 1.1
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_FASTER)
            self.assertEqual(rc.rate, 1.5)
            rc.rate = 0.5
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_SLOWER)
            self.assertEqual(rc.rate, 0.5)
            rc.rate = 4.0
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_FASTER)
            self.assertEqual(rc.rate, 4.0)
        self.assertEqual(sent, [1.5, 0.5, 4.0])
        self.assertEqual(worker.snapshot()["version"], "2.9.0")

    def test_speed_auto_loads_lua_cli_at_runtime(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = self._transport_worker(tmp, now=20)
        worker.active_pid = 777
        worker.discover_cli_fn = lambda: {777: 54321}
        rc.start_cli_ok = True
        sent = []
        with mock.patch.object(worker, "_set_cli_rate",
                               side_effect=lambda rate: sent.append(round(rate, 2)) or True):
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_FASTER)
        self.assertEqual(rc.start_cli_calls, 1)
        self.assertEqual(worker._cli_ports[777], 54321)
        self.assertEqual(sent, [1.5])
        self.assertEqual(rc.rate, 1.5)
        self.assertEqual(worker.message, "ok")
        # Once loaded the port is cached: another click does not reload it.
        with mock.patch.object(worker, "_set_cli_rate", return_value=True):
            worker.dispatch_hotkey(fw.HOTKEY_SPEED_FASTER)
        self.assertEqual(rc.start_cli_calls, 1)
        self.assertEqual(rc.rate, 2.0)

    def test_cli_client_sets_exact_rate_and_probe_classifies_ports(self):
        class FakeSocket:
            def __init__(self, replies):
                self.replies = list(replies)
                self.sent = []

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def settimeout(self, _timeout):
                pass

            def sendall(self, data):
                self.sent.append(data)

            def recv(self, _size):
                return self.replies.pop(0) if self.replies else b""

            def close(self):
                pass

        banner = (b"VLC media player 3.0.24 Vetinari\r\n"
                  b"Command Line Interface initialized. Type `help' for help.\r\n> ")
        cli_sock = FakeSocket([banner, b"> "])
        with mock.patch.object(fw.socket, "create_connection", return_value=cli_sock):
            self.assertTrue(fw.CliClient("127.0.0.1", 5555).set_rate(1.5))
        self.assertEqual(cli_sock.sent, [b"rate 1.500\n"])
        bad_sock = FakeSocket([banner, b"Error in rate\n> "])
        with mock.patch.object(fw.socket, "create_connection", return_value=bad_sock):
            self.assertFalse(fw.CliClient("127.0.0.1", 5555).set_rate(1.5))
        probe_sock = FakeSocket([banner])
        with mock.patch.object(fw.socket, "create_connection", return_value=probe_sock):
            self.assertEqual(fw.probe_vlc_port(5555), "cli")
        class QuietSocket(FakeSocket):
            def recv(self, _size):
                raise fw.socket.timeout()
        with mock.patch.object(fw.socket, "create_connection", return_value=QuietSocket([])):
            self.assertEqual(fw.probe_vlc_port(5555), "rc")

    def test_loop_buttons_toggle_last_n_seconds_until_clicked_again(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = self._transport_worker(tmp, now=20)
        rc.paused = False
        worker._refresh_bar()
        bar_before = dict(hud.last_bar)
        shows_before = len(hud.shows)

        # Under -3s, loop starts a repeating last-3-seconds loop [17, 20].
        rc.now = 20
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_LOOP_M3))
        self.assertEqual(worker.quick_loop_range, (17.0, 20.0))
        self.assertEqual(worker.quick_loop_seconds, 3.0)
        self.assertEqual(rc.seek_percent_calls, [17.0])
        self.assertFalse(rc.paused)
        self.assertEqual(worker.snapshot()["loop"], "1")
        self.assertEqual(worker.snapshot()["loop_seconds"], "3")
        self.assertEqual(len(hud.shows), shows_before)
        worker._refresh_bar()
        self.assertEqual(hud.transport["loop_seconds"], 3.0)
        self.assertEqual(hud.last_bar, bar_before)

        # Tick wraps playback to the loop start when it reaches the end.
        rc.now = 20
        worker.quick_loop_guard_until = 0.0
        worker._last_quick_poll = 0.0
        worker.tick()
        self.assertEqual(rc.seek_percent_calls[-1], 17.0)
        self.assertEqual(rc.now, 17)
        self.assertEqual(worker.quick_loop_range, (17.0, 20.0))

        # Paused on the end: no wrap; play/pause keeps the loop armed.
        rc.now = 20
        rc.paused = True
        worker.quick_loop_guard_until = 0.0
        worker._last_quick_poll = 0.0
        before = len(rc.seek_percent_calls)
        worker.tick()
        self.assertEqual(len(rc.seek_percent_calls), before)
        worker.dispatch_hotkey(fw.HOTKEY_PLAY_PAUSE)
        self.assertFalse(rc.paused)
        self.assertEqual(worker.quick_loop_seconds, 3.0)

        # Clicking another loop button switches the span at once.
        rc.now = 20
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_LOOP_M5))
        self.assertEqual(worker.quick_loop_range, (15.0, 20.0))
        self.assertEqual(worker.quick_loop_seconds, 5.0)
        self.assertAlmostEqual(rc.seek_percent_calls[-1], 15.0)
        worker._refresh_bar()
        self.assertEqual(hud.transport["loop_seconds"], 5.0)

        # Clicking the active loop button again stops it without seeking.
        rc.now = 18
        before = len(rc.seek_percent_calls)
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_LOOP_M5))
        self.assertIsNone(worker.quick_loop_range)
        self.assertIsNone(worker.quick_loop_seconds)
        self.assertEqual(worker.snapshot()["loop"], "0")
        self.assertEqual(worker.snapshot()["loop_seconds"], "")
        self.assertEqual(rc.now, 18)
        self.assertEqual(len(rc.seek_percent_calls), before)
        worker._refresh_bar()
        self.assertIsNone(hud.transport["loop_seconds"])
        rc.now = 20
        worker.quick_loop_guard_until = 0.0
        worker._last_quick_poll = 0.0
        worker.tick()
        self.assertEqual(len(rc.seek_percent_calls), before)

        # Every minus button has its own loop span: 1s and 10s too.
        rc.now = 10
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_LOOP_M1))
        self.assertEqual(worker.quick_loop_range, (9.0, 10.0))
        self.assertEqual(worker.quick_loop_seconds, 1.0)
        rc.now = 25
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_LOOP_M10))
        self.assertEqual(worker.quick_loop_range, (15.0, 25.0))
        self.assertEqual(worker.quick_loop_seconds, 10.0)
        self.assertAlmostEqual(rc.seek_percent_calls[-1], 15.0)
        self.assertEqual(worker.snapshot()["loop_seconds"], "10")
        self.assertEqual(len(hud.shows), shows_before)
        self.assertEqual(hud.last_bar, bar_before)

        # The plain -3s seek button jumps back 3s and cancels any loop.
        rc.now = 18
        self.assertTrue(worker.dispatch_hotkey(fw.HOTKEY_SEEK_M3))
        self.assertIsNone(worker.quick_loop_range)
        self.assertIsNone(worker.quick_loop_seconds)
        self.assertEqual(rc.now, 15)
        self.assertAlmostEqual(rc.seek_percent_calls[-1], 15.0)

    def test_loop_buttons_edges_and_other_actions(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = self._transport_worker(tmp, now=20)
        rc.paused = False
        # At 0s there are no last seconds to loop: ignore quietly.
        rc.now = 0
        for ident in (fw.HOTKEY_LOOP_M10, fw.HOTKEY_LOOP_M5,
                      fw.HOTKEY_LOOP_M3, fw.HOTKEY_LOOP_M1):
            worker.dispatch_hotkey(ident)
        self.assertIsNone(worker.quick_loop_range)
        self.assertEqual(rc.seek_percent_calls, [])
        # Near the start the loop is clamped to 0.
        rc.now = 2
        worker.dispatch_hotkey(fw.HOTKEY_LOOP_M3)
        self.assertEqual(worker.quick_loop_range, (0.0, 2.0))
        self.assertEqual(worker.quick_loop_seconds, 3.0)
        self.assertEqual(rc.seek_percent_calls, [0.0])
        rc.now = 6
        worker.dispatch_hotkey(fw.HOTKEY_LOOP_M10)
        self.assertEqual(worker.quick_loop_range, (0.0, 6.0))
        self.assertEqual(worker.quick_loop_seconds, 10.0)
        # Another seek stops the transport loop before jumping.
        rc.now = 5
        worker.dispatch_hotkey(fw.HOTKEY_SEEK_P5)
        self.assertIsNone(worker.quick_loop_range)
        self.assertIsNone(worker.quick_loop_seconds)
        self.assertAlmostEqual(rc.seek_percent_calls[-1], 10.0)

        # Starting a loop button stops an active clip loop.
        rc.now = 5
        worker.handle_mark()
        rc.now = 8
        worker.handle_mark()
        self.assertTrue(worker.preview_active)
        rc.now = 9
        worker.dispatch_hotkey(fw.HOTKEY_LOOP_M3)
        self.assertFalse(worker.preview_active)
        self.assertEqual(worker.quick_loop_range, (6.0, 9.0))
        self.assertEqual(worker.quick_loop_seconds, 3.0)
        # V stops the active transport loop and says which span ended.
        worker.dispatch_hotkey(fw.HOTKEY_CANCEL)
        self.assertIsNone(worker.quick_loop_range)
        self.assertIsNone(worker.quick_loop_seconds)
        self.assertIn("3s loop stopped", hud.shows[-1]["text"])
        # Marking a new clip (B) stops any transport loop.
        rc.paused = False
        rc.now = 15
        worker.handle_mark()
        self.assertIsNone(worker.quick_loop_range)

    def test_loop_buttons_clear_on_new_video_and_snapshot_defaults(self):
        tmp = Path(tempfile.mkdtemp())
        worker, rc, hud, data = self._transport_worker(tmp, now=20)
        rc.paused = False
        rc.now = 20
        worker.dispatch_hotkey(fw.HOTKEY_LOOP_M5)
        self.assertEqual(worker.quick_loop_range, (15.0, 20.0))
        self.assertEqual(worker.quick_loop_seconds, 5.0)
        other = tmp / "other.mp4"
        worker.on_new_input(str(other))
        self.assertIsNone(worker.quick_loop_range)
        self.assertIsNone(worker.quick_loop_seconds)
        self.assertEqual(worker.snapshot()["loop"], "0")
        self.assertEqual(worker.snapshot()["loop_seconds"], "")
        # Quit-state snapshot keeps the same clean defaults.
        fw.write_quit_state(tmp, "stopped", "bye")
        text = (tmp / "state.ini").read_text(encoding="utf-8")
        self.assertIn("loop=0", text)
        self.assertIn("loop_seconds=", text)


FAKE_VLC_LUA = r'''
vlc = {}
test_dialogs = {}
test_commands = {}
test_deactivated = 0

function vlc.dialog(title)
    local d = { title = title, labels = {}, buttons = {}, shown = false, updates = 0, deleted = false }
    function d:add_label(text, ...)
        local label = { text = tostring(text) }
        function label:set_text(value) self.text = tostring(value) end
        function label:get_text() return self.text end
        self.labels[#self.labels + 1] = label
        return label
    end
    function d:add_button(name, fn, ...)
        -- Six rows reuse the names "Loop" and "Jump"; keep each button in its
        -- own slot so tests can click a specific row.
        local key = name
        local n = 2
        while self.buttons[key] ~= nil do
            key = name .. "#" .. n
            n = n + 1
        end
        self.buttons[key] = fn
    end
    function d:show() self.shown = true end
    function d:update() self.updates = self.updates + 1 end
    function d:delete() self.deleted = true end
    test_dialogs[#test_dialogs + 1] = d
    return d
end

function vlc.deactivate()
    test_deactivated = test_deactivated + 1
end

vlc.io = { open = io.open }

test_uri = nil
vlc.input = {}
function vlc.input.item()
    if test_uri and test_uri ~= "" then
        return { uri = function() return test_uri end }
    end
    return nil
end

function fake_register_command(cmd)
    test_commands[#test_commands + 1] = cmd
end

local real_getenv = os.getenv
os.getenv = function(name)
    local value = py_getenv(name)
    if value ~= nil then return value end
    return real_getenv(name)
end
os.execute = function(cmd)
    fake_register_command(curl_arg_placeholder)
    return 0
end
'''


@unittest.skipIf(LuaRuntime is None, "lupa is not installed")
class LuaPanelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.worker = self.data / "fastclip_worker.py"
        self.worker.write_text("# fake worker\n", encoding="utf-8")
        self.pythonw = self.tmp / "pythonw.exe"
        self.pythonw.write_bytes(b"fake")
        (self.data / "config.ini").write_text(f"pythonw={self.pythonw}\n", encoding="utf-8")
        self.env = {
            "FASTCLIP_VLC_DATA_DIR": str(self.data),
            "FASTCLIP_PYTHONW": str(self.pythonw),
        }
        self.lua = self._load_lua(self.env)

    def _load_lua(self, env):
        lua = LuaRuntime(unpack_returned_tuples=True)
        lua.globals().py_getenv = lambda key: env.get(key)
        fake = FAKE_VLC_LUA.replace("curl_arg_placeholder", "cmd")
        lua.execute(fake)
        source = (ROOT / "lua" / "fastclip.lua").read_text(encoding="utf-8")
        lua.execute(source)
        return lua

    def _write_state(self, **values):
        lines = []
        for key, value in values.items():
            lines.append(f"{key}={value}")
        (self.data / "state.ini").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _write_clips(self, entries):
        clips_file = self.data / "clips-test.tsv"
        lines = [f"{n}\t{s}\t{e}\t{f}" for n, s, e, f in entries]
        clips_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return clips_file

    def _labels(self, dlg):
        labels = dlg.labels
        return [labels[i].text for i in range(1, len(labels) + 1)]

    def _click(self, dlg, name):
        dlg.buttons[name]()

    def _slot_key(self, action, slot):
        return action if slot == 1 else f"{action}#{slot}"

    def _click_slot(self, dlg, action, slot):
        self._click(dlg, self._slot_key(action, slot))

    def test_descriptor_and_helper_texts(self):
        g = self.lua.globals()
        desc = g.descriptor()
        self.assertEqual(desc.title, "FastClip")
        self.assertEqual(desc.version, "2.9.0")
        self.assertEqual(list(desc.capabilities.values()), ["menu"])
        help_text = g.FastClip.HOTKEY_HELP
        for part in ["B = start", "B again = end + loop", "N = save clip", "C = clips",
                     "Left/Right choose, C again loop", "F full", "A all", "M = replay loop", "V = stop / close",
                     "A = previous frame", "E = VLC next frame"]:
            self.assertIn(part, help_text)
        for forbidden in ["Shift", "Ctrl", "Alt", "F11", "F12"]:
            self.assertNotIn(forbidden, help_text)
        self.assertNotIn("Shift", g.FastClip.INSTRUCTIONS)
        self.assertIn("Press C to open your saved clips", g.FastClip.INSTRUCTIONS)
        self.assertIn("press C again to loop the chosen clip", g.FastClip.INSTRUCTIONS)
        self.assertIn("A plays all saved clips full", g.FastClip.INSTRUCTIONS)
        self.assertIn("press N to jump to the next saved clip", g.FastClip.INSTRUCTIONS)
        self.assertIn("Videos that already have saved clips show the bar automatically", g.FastClip.INSTRUCTIONS)
        self.assertIn("Every key on the bar is also clickable", g.FastClip.INSTRUCTIONS)
        self.assertIn("the bar shows that clip number with L loop", g.FastClip.INSTRUCTIONS)
        self.assertIn("L = loop clip under playback", help_text)
        self.assertIn("B start / end", g.FastClip.INSTRUCTIONS)
        self.assertIn("Press E (VLC's own next frame) or A (previous frame)", g.FastClip.INSTRUCTIONS)
        self.assertIn("frame stepping is never shown on the bar", g.FastClip.INSTRUCTIONS)
        self.assertIn("move that edge by 1 second", g.FastClip.INSTRUCTIONS)
        self.assertIn("VLC jumps to the new edge paused and the loop stays armed", g.FastClip.INSTRUCTIONS)
        self.assertIn("separate mouse-only bar pops up while you move the mouse", g.FastClip.INSTRUCTIONS)
        self.assertIn("hides about 2 seconds after the mouse stops", g.FastClip.INSTRUCTIONS)
        self.assertIn("Clicking any minus button reveals a small loop button directly underneath it",
                      g.FastClip.INSTRUCTIONS)
        self.assertIn("Click that loop button to repeat the last 10, 5, 3 or 1 seconds again and again until you click it again",
                      g.FastClip.INSTRUCTIONS)
        self.assertIn("Slower and Faster change the speed by exactly 0.5x per click",
                      g.FastClip.INSTRUCTIONS)
        self.assertEqual(g.FastClip.fmt_time(65), "01:05")
        self.assertEqual(g.FastClip.fmt_time(3661), "01:01:01")
        self.assertEqual(g.FastClip.basename(r"C:\A B\video.mp4"), "video.mp4")
        self.assertEqual(g.FastClip.utf8_truncate("abcdefghij", 4), "abcd...")
        parsed = g.FastClip.parse_kv("a=1\nb=x=y\n\n")
        self.assertEqual(parsed.a, "1")
        self.assertEqual(parsed.b, "x=y")

    def test_parse_clips_and_write_request(self):
        g = self.lua.globals()
        text = "3\t30\t45\tC:\\Videos\\Clips\\a.mp4\n1\t10\t25\tC:\\Videos\\Clips\\b.mp4\nbad line\n2\t50\t40\tC:\\bad.mp4\n"
        clips = g.FastClip.parse_clips(text, 6)
        self.assertEqual(clips[1].number, 3)
        self.assertEqual(clips[1].start, 30)
        self.assertEqual(clips[1].end, 45)
        self.assertEqual(clips[2].number, 1)
        self.assertIsNone(clips[3])
        limited = g.FastClip.parse_clips(text, 1)
        self.assertEqual(limited[1].number, 3)
        self.assertIsNone(limited[2])
        decimals = g.FastClip.parse_clips(
            "4\t10.25\t25.75\tC:\\Videos\\Clips\\d.mp4\n5\t1.2\t1.1\tC:\\bad.mp4\n", 6)
        self.assertEqual(len(decimals), 1)
        self.assertEqual(decimals[1].number, 4)
        self.assertEqual(decimals[1].start, 10.25)
        self.assertEqual(decimals[1]["end"], 25.75)
        self.assertEqual(g.FastClip.fmt_time(10.25), "00:10")

        clips_file = self._write_clips([(1, 10, 25, r"C:\Clips\b.mp4"), (2, 25, 40, r"C:\Clips\c.mp4")])
        read_back = g.FastClip.read_clips(str(clips_file), 6)
        self.assertEqual(read_back[1].number, 2)
        self.assertEqual(read_back[2].number, 1)
        self.assertIsNone(g.FastClip.read_clips(str(self.data / "missing.tsv"), 6)[1])

        self.assertTrue(g.FastClip.write_request(str(self.data), "loop", 2))
        request = (self.data / "request.ini").read_text(encoding="utf-8")
        self.assertIn("action=loop", request)
        self.assertIn("number=2", request)
        first_nonce = [l for l in request.splitlines() if l.startswith("nonce=")][0]
        self.assertTrue(g.FastClip.write_request(str(self.data), "jump", 1))
        request = (self.data / "request.ini").read_text(encoding="utf-8")
        self.assertIn("action=jump", request)
        self.assertIn("number=1", request)
        second_nonce = [l for l in request.splitlines() if l.startswith("nonce=")][0]
        self.assertNotEqual(first_nonce, second_nonce)
        self.assertFalse(g.FastClip.write_request(str(self.data), "delete", 1))
        self.assertFalse(g.FastClip.write_request(str(self.data), "loop", 0))

        # URI decoding for activate.ini (spaces, brackets, emoji UTF-8 bytes).
        self.assertEqual(g.FastClip.uri_to_path("file:///C:/Videos/My%20Movie.mp4"),
                         r"C:\Videos\My Movie.mp4")
        self.assertEqual(g.FastClip.uri_to_path("file:///C:/Users/Me/Clip%20%F0%9F%A4%93%20%5B1%5D.mp4"),
                         "C:\\Users\\Me\\Clip 🤓 [1].mp4")
        self.assertEqual(g.FastClip.uri_to_path("http://example.com/a.mp4"), "")
        self.assertFalse(g.FastClip.write_activate_hint(str(self.data), ""))
        self.assertTrue(g.FastClip.write_activate_hint(str(self.data), "file:///C:/Videos/My%20Movie.mp4"))
        activate = (self.data / "activate.ini").read_text(encoding="utf-8")
        self.assertIn("uri=file:///C:/Videos/My%20Movie.mp4", activate)
        self.assertIn("updated=", activate)
        self.assertIn("nonce=", activate)

    def test_active_start_panel_and_controls(self):
        now = int(time.time())
        clips_file = self._write_clips([
            (1, 10, 25, r"C:\Videos\Clips\My Movie - clip 1.mp4"),
            (2, 25, 40, r"C:\Videos\Clips\My Movie - clip 2.mp4"),
        ])
        self._write_state(
            status="running", updated=now, video=r"C:\Videos\My Movie.mp4",
            phase="start", a="10", a_text="00:10", last_start="", last_end="",
            last_saved="0", preview="0", last_action="Mark start A = 00:10",
            message="Ready for end", output_dir=r"C:\Videos\Clips", clips_file=str(clips_file),
        )
        g = self.lua.globals()
        g.activate()
        dlg = g.test_dialogs[1]
        labels = self._labels(dlg)
        joined = "\n".join(labels)
        self.assertTrue(dlg.shown)
        self.assertIn("Helper: ACTIVE - keyboard clipping is ready", joined)
        self.assertIn("Video: My Movie.mp4", joined)
        self.assertIn("Start marked: 00:10  (press B again at the clip end to loop it)", joined)
        self.assertIn("Start is set - play to the clip end and press B again", joined)
        self.assertIn(r"Clips folder: C:\Videos\Clips", joined)
        self.assertIn(g.FastClip.HOTKEY_HELP, labels)
        self.assertIn(g.FastClip.INSTRUCTIONS, joined)
        self.assertIn("#2   00:25 - 00:40", joined)
        self.assertIn("#1   00:10 - 00:25", joined)
        self.assertIn("Saved clips for this video (newest first)", joined)
        # Helper was already active, so activate must not launch a second copy.
        self.assertEqual(len(g.test_commands), 0)
        for name in ["Start Keyboard Clipping", "Refresh Status", "Open Clips Folder", "Stop Helper", "Close"]:
            self.assertIn(name, dlg.buttons)
        for slot in range(1, 7):
            self.assertIn(self._slot_key("Loop", slot), dlg.buttons)
            self.assertIn(self._slot_key("Jump", slot), dlg.buttons)

        # Clicking Start while active only refreshes.
        self._click(dlg, "Start Keyboard Clipping")
        self.assertEqual(len(g.test_commands), 0)
        self.assertIn("Helper is already active.", self._labels(dlg))

        # Open the clips folder in Explorer.
        self._click(dlg, "Open Clips Folder")
        self.assertEqual(len(g.test_commands), 1)
        self.assertEqual(g.test_commands[1], 'start "" "C:\\Videos\\Clips"')

        # Stop Helper writes stop.flag.
        self._click(dlg, "Stop Helper")
        self.assertTrue((self.data / "stop.flag").is_file())
        self.assertIn("Stopping helper", "\n".join(self._labels(dlg)))

        # Refresh finds a stopped helper and shows its message.
        self._write_state(status="stopped", updated=int(time.time()), message="Stopped from the VLC panel")
        self._click(dlg, "Refresh Status")
        joined = "\n".join(self._labels(dlg))
        self.assertIn("Helper: stopped", joined)
        self.assertIn("Stopped from the VLC panel", joined)
        self.assertIn("Status refreshed.", joined)
        self.assertIn("No saved clips for this video yet", joined)

        # Close deletes the dialog and deactivates the extension.
        self._click(dlg, "Close")
        self.assertTrue(dlg.deleted)
        self.assertEqual(g.test_deactivated, 1)

    def test_saved_clip_buttons_write_requests(self):
        now = int(time.time())
        clips_file = self._write_clips([
            (1, 10, 25, r"C:\Videos\Clips\a.mp4"),
            (2, 25, 40, r"C:\Videos\Clips\b.mp4"),
        ])
        self._write_state(
            status="running", updated=now, video=r"C:\Videos\My Movie.mp4",
            phase="looping", last_start="25", last_end="40", last_saved="1", last_clip="2",
            preview="1", message="preview loop", last_action="Marked clip 00:25 - 00:40 (not saved)",
            output_dir=r"C:\Videos\Clips", clips_file=str(clips_file),
        )
        g = self.lua.globals()
        g.activate()
        dlg = g.test_dialogs[1]
        joined = "\n".join(self._labels(dlg))
        self.assertIn("Looping clip #2  00:25 - 00:40  (saved)", joined)
        self.assertIn("Loop is ON for saved clip #2", joined)

        # Newest clip is in slot 1; clicking its Loop button writes a request.
        self._click_slot(dlg, "Loop", 1)
        request = (self.data / "request.ini").read_text(encoding="utf-8")
        self.assertIn("action=loop", request)
        self.assertIn("number=2", request)
        self.assertIn("Replaying clip #2", "\n".join(self._labels(dlg)))

        # Slot 2 is clip 1; clicking Jump asks the helper to seek to it.
        self._click_slot(dlg, "Jump", 2)
        request = (self.data / "request.ini").read_text(encoding="utf-8")
        self.assertIn("action=jump", request)
        self.assertIn("number=1", request)
        self.assertIn("Jumping to clip #1 start (00:10)", "\n".join(self._labels(dlg)))

        # Empty rows give a plain explanation and send nothing.
        before = (self.data / "request.ini").read_text(encoding="utf-8")
        self._click_slot(dlg, "Loop", 6)
        self.assertIn("No clip in this row", "\n".join(self._labels(dlg)))
        self.assertEqual((self.data / "request.ini").read_text(encoding="utf-8"), before)

        # With the helper stopped, slot buttons refuse to write requests.
        self._write_state(status="stopped", updated=int(time.time()), message="Stopped")
        self._click_slot(dlg, "Jump", 1)
        self.assertIn("Helper is not active", "\n".join(self._labels(dlg)))
        self.assertEqual((self.data / "request.ini").read_text(encoding="utf-8"), before)

    def test_describe_state_new_phases(self):
        now = int(time.time())
        g = self.lua.globals()
        base = "status=running\nupdated=%d\nvideo=C:\\V\\film.mp4\nlast_action=x\n" % now

        def describe(extra):
            state = g.FastClip.parse_kv(base + extra)
            info = g.FastClip.describe_state(state, now)
            return info

        info = describe("phase=start\na_text=00:10\nmessage=Ready for end\npreview=0\n")
        self.assertEqual(info.point, "Start marked: 00:10  (press B again at the clip end to loop it)")
        self.assertIn("press B again; the clip will loop automatically", info.activity)

        info = describe("phase=looping\npreview=1\nlast_start=10\nlast_end=25\nlast_saved=0\nmessage=preview loop\n")
        self.assertEqual(info.clip, "Looping  00:10 - 00:25  (not saved yet)")
        self.assertIn("press N to save this clip, V to discard, or B to start a new clip", info.activity)

        info = describe("phase=marked\npreview=0\nlast_start=10\nlast_end=25\nlast_saved=0\nmessage=Ready\n")
        self.assertEqual(info.clip, "Marked loop  00:10 - 00:25  (not saved yet)")
        self.assertIn("Clip is marked but not saved", info.activity)

        info = describe("phase=looping\npreview=1\nlast_start=10\nlast_end=25\nlast_saved=0\nsaving=2\nlast_clip=\nmessage=saving\n")
        self.assertEqual(info.clip, "Saving clip #2  00:10 - 00:25 ...")
        self.assertIn("Saving clip #2 in the background", info.activity)

        info = describe("phase=saved\npreview=0\nlast_start=10\nlast_end=25\nlast_saved=1\nlast_clip=1\nmessage=ok\n")
        self.assertEqual(info.clip, "Last saved clip: #1  00:10 - 00:25")
        self.assertIn("Clip #1 is saved", info.activity)

        info = describe("phase=start\na_text=00:10\nmessage=Wait until the time advances, then press B again\npreview=0\n")
        self.assertTrue(info.activity.startswith("! Wait until the time advances"))

        info = describe("phase=picking\npicker=1\npicker_clip=2\nmessage=picking\npreview=0\n")
        self.assertIn("Picker: clip #2", info.clip)
        self.assertIn("Clip picker is open in VLC", info.activity)
        self.assertIn("press C again to loop the clip, F plays it full once, A plays all clips full", info.activity)

        info = describe("phase=playing_full\nplay_mode=full\nplay_clip=2\nlast_start=10\nlast_end=25\nlast_saved=1\nlast_clip=2\nmessage=playing full\npreview=0\n")
        self.assertEqual(info.clip, "Playing clip #2 FULL  00:10 - 00:25")
        self.assertIn("Playing clip #2 full once in VLC", info.activity)

        info = describe("phase=playing_all\nplay_mode=all\nplay_clip=2\nplay_pos=2\nplay_total=3\nlast_start=10\nlast_end=25\nlast_saved=1\nlast_clip=2\nmessage=playing all\npreview=0\n")
        self.assertEqual(info.clip, "Playing all clips 2/3  |  clip #2  00:10 - 00:25")
        self.assertIn("Playing all saved clips full (clip 2 of 3)", info.activity)

    def test_auto_launch_and_restart_after_stop(self):
        now = int(time.time())
        self._write_state(status="stopped", updated=now, message="Stopped from the VLC panel")
        g = self.lua.globals()
        g.activate()
        dlg = g.test_dialogs[1]
        labels = self._labels(dlg)
        self.assertIn("Helper: stopped", "\n".join(labels))
        # Inactive helper auto-starts when the panel opens.
        self.assertEqual(len(g.test_commands), 1)
        cmd = g.test_commands[1]
        self.assertTrue(cmd.startswith('start "" /B "'))
        self.assertIn(str(self.pythonw), cmd)
        self.assertIn(str(self.worker), cmd)
        self.assertIn(f'--data-dir "{self.data}"', cmd)
        self.assertIn("Keyboard helper is starting...", labels)

        # Clicking Start when the state is not active launches again.
        self._click(dlg, "Start Keyboard Clipping")
        self.assertEqual(len(g.test_commands), 2)
        self.assertIn("Keyboard helper is starting...", self._labels(dlg))

        # Once running, Start skips launching.
        self._write_state(status="running", updated=int(time.time()), message="Ready")
        self._click(dlg, "Start Keyboard Clipping")
        self.assertEqual(len(g.test_commands), 2)
        self.assertIn("Helper is already active.", self._labels(dlg))

        # Opening the panel again replaces the old dialog cleanly.
        g.activate()
        self.assertTrue(dlg.deleted)
        self.assertEqual(len(g.test_dialogs), 2)
        self.assertFalse(g.test_dialogs[2].deleted)

    def test_error_and_stale_states_are_explained(self):
        now = int(time.time())
        self._write_state(status="error", updated=now,
                          message="VLC remote control is not reachable on 127.0.0.1:42121. Restart VLC.")
        g = self.lua.globals()
        g.activate()
        labels = "\n".join(self._labels(g.test_dialogs[1]))
        self.assertIn("Helper: NOT CONNECTED", labels)
        self.assertIn("VLC remote control is not reachable", labels)
        self.assertIn("Helper: NOT CONNECTED", labels)

        # Stale heartbeat means the helper is not responding.
        self._write_state(status="running", updated=now - 60, message="Ready")
        self.assertFalse(g.FastClip.is_helper_active(g.FastClip.read_state(str(self.data)), now))
        info = g.FastClip.describe_state(g.FastClip.read_state(str(self.data)), now)
        self.assertFalse(info.active)
        self.assertTrue(info.error)
        self.assertEqual(info.helper, "Helper: not responding")

    def test_panel_writes_video_hint_from_current_input(self):
        g = self.lua.globals()
        g.test_uri = "file:///C:/Videos/My%20Movie.mp4"
        self._write_state(status="stopped", updated=int(time.time()), message="Stopped")
        g.activate()
        hint = (self.data / "video_hint.ini").read_text(encoding="utf-8")
        self.assertIn("uri=file:///C:/Videos/My%20Movie.mp4", hint)
        self.assertIn("updated=", hint)
        activate = (self.data / "activate.ini").read_text(encoding="utf-8")
        self.assertIn("uri=file:///C:/Videos/My%20Movie.mp4", activate)
        first_nonce = [l for l in activate.splitlines() if l.startswith("nonce=")][0]
        # Refresh updates the hint when another video is playing and activates
        # that video with a new nonce.
        g.test_uri = "file:///D:/Other/Film.mkv"
        self._click(g.test_dialogs[1], "Refresh Status")
        hint = (self.data / "video_hint.ini").read_text(encoding="utf-8")
        self.assertIn("uri=file:///D:/Other/Film.mkv", hint)
        activate = (self.data / "activate.ini").read_text(encoding="utf-8")
        self.assertIn("uri=file:///D:/Other/Film.mkv", activate)
        second_nonce = [l for l in activate.splitlines() if l.startswith("nonce=")][0]
        self.assertNotEqual(first_nonce, second_nonce)
        # No input still opens the panel and writes an empty hint.
        g.test_uri = None
        g.activate()
        hint = (self.data / "video_hint.ini").read_text(encoding="utf-8")
        self.assertTrue(hint.startswith("uri=\n"))
        self.assertIn("updated=", hint)

    def test_missing_install_is_plain_message(self):
        self.worker.unlink()
        g = self.lua.globals()
        g.activate()
        dlg = g.test_dialogs[1]
        joined = "\n".join(self._labels(dlg))
        self.assertIn("missing", joined.lower())
        self.assertEqual(len(g.test_commands), 0)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# Persistent HUD bar state machine (no Tk needed)
# ---------------------------------------------------------------------------

class HudStateTests(unittest.TestCase):
    def _stub(self, rect=(0, 0, 1000, 600)):
        hud = fw.Hud.__new__(fw.Hud)
        hud.enabled = True
        hud._pinned_text = ""
        hud._pinned_color = "#4ade80"
        hud._toast_until = None
        hud._showing = False
        hud._rendered_text = ""
        hud._rendered_color = ""
        hud._rendered_rect = None
        hud._cached_rect = None
        hud._last_rect_check = 0.0
        hud._rect = rect
        hud.paints = []
        hud.withdrawn = 0

        def paint(text, color, r):
            hud.paints.append((text, color, r))
            hud._showing = True
            hud._rendered_text = text
            hud._rendered_color = color
            hud._rendered_rect = r

        def withdraw():
            hud.withdrawn += 1
            hud._showing = False
            hud._rendered_text = ""
            hud._rendered_color = ""
            hud._rendered_rect = None

        hud._paint = paint
        hud._withdraw = withdraw
        hud._target_rect = lambda: hud._rect
        hud._root = mock.Mock()
        return hud

    def test_split_hud_text_marks_status_and_hints(self):
        self.assertEqual(
            fw.split_hud_text("Loop clip 1 SAVED  |  00:10 - 00:25  |  V stop  |  B new"),
            ("Loop clip 1 SAVED", "  |  00:10 - 00:25  |  V stop  |  B new"),
        )
        self.assertEqual(fw.split_hud_text("! No saved clips"), ("! No saved clips", ""))

    def test_hud_segments_turn_keys_into_clickable_chips(self):
        status, items = fw.hud_segments("Ready  |  B start / end = loop  |  C clips (2)")
        self.assertEqual(status, "Ready")
        self.assertEqual(items, [
            ("  |  ", None), ("B", fw.HOTKEY_A), (" start / end = loop", None),
            ("  |  ", None), ("C", fw.HOTKEY_PICKER), (" clips (2)", None),
        ])
        _status, items = fw.hud_segments(
            "Pick clip 1/2  |  #2  00:10 - 00:20  |  Left/Right  |  C loop  |  F full  |  A all  |  V close")
        chips = [(text, ident) for text, ident in items if ident is not None]
        self.assertEqual(chips, [
            ("Left", fw.HOTKEY_LEFT), ("Right", fw.HOTKEY_RIGHT),
            ("C", fw.HOTKEY_PICKER), ("F", fw.HOTKEY_FULL),
            ("A", fw.HOTKEY_ALL), ("V", fw.HOTKEY_CANCEL),
        ])
        # Segments that do not start with a key (times, counts, timers) stay plain.
        _status, items = fw.hud_segments(
            "Playing clip #2 FULL  |  00:10 - 00:20  |  ends in 7s  |  N next  |  V stop")
        self.assertEqual([(t, i) for t, i in items if i is not None],
                         [("N", fw.HOTKEY_SAVE), ("V", fw.HOTKEY_CANCEL)])
        self.assertIn(("00:10 - 00:20", None), items)
        self.assertIn(("ends in 7s", None), items)
        self.assertEqual(fw.hud_segments("! No saved clips"), ("! No saved clips", []))
        # Detected-clip bar: L loop is a clickable chip too.
        status, items = fw.hud_segments(
            "Clip #2 here  00:30 - 00:40  |  B start / end  |  L loop  |  C clips (2)")
        self.assertEqual(status, "Clip #2 here  00:30 - 00:40")
        self.assertEqual([(t, i) for t, i in items if i is not None],
                         [("B", fw.HOTKEY_A), ("L", fw.HOTKEY_LOOP_DETECTED),
                          ("C", fw.HOTKEY_PICKER)])

    def test_clicking_bar_chips_triggers_actions_with_the_mouse(self):
        hud = fw.Hud(enabled=True)
        if not hud.enabled:
            self.skipTest("tkinter display not available")
        try:
            got = []
            hud.on_action = got.append
            hud._paint("Ready  |  B start / end = loop  |  C clips (5)", "#4ade80",
                       (100, 100, 900, 600))
            hud._root.update()
            chips = [w for w in hud._row.winfo_children()
                     if str(w.cget("cursor")) == "hand2"]
            self.assertEqual([w.cget("text") for w in chips], ["B", "C"])
            chips[0].event_generate("<Button-1>", x=2, y=2)
            chips[1].event_generate("<Button-1>", x=2, y=2)
            hud._root.update()
            self.assertEqual(got, [fw.HOTKEY_A, fw.HOTKEY_PICKER])
            hud._paint("Pick clip 1/2  |  #2  00:10 - 00:20  |  Left/Right  |  C loop  |  F full  |  A all  |  V close",
                       "#60a5fa", (100, 100, 900, 600))
            hud._root.update()
            chips = [w for w in hud._row.winfo_children()
                     if str(w.cget("cursor")) == "hand2"]
            self.assertEqual([w.cget("text") for w in chips],
                             ["Left", "Right", "C", "F", "A", "V"])
            chips[0].event_generate("<Button-1>", x=2, y=2)
            chips[2].event_generate("<Button-1>", x=2, y=2)
            chips[3].event_generate("<Button-1>", x=2, y=2)
            hud._root.update()
            self.assertEqual(got[2:], [fw.HOTKEY_LEFT, fw.HOTKEY_PICKER, fw.HOTKEY_FULL])
        finally:
            hud.close()

    def test_loop_stepper_buttons_render_beside_times_and_click(self):
        hud = fw.Hud(enabled=True)
        if not hud.enabled:
            self.skipTest("tkinter display not available")
        try:
            got = []
            hud.on_action = got.append
            hud._paint("Loop  [±S] 16:45 - 17:12 [±E]  |  N save  |  V cancel  |  B new start",
                       "#c084fc", (100, 100, 900, 600))
            hud._root.update()

            def walk(widget):
                for child in widget.winfo_children():
                    yield child
                    yield from walk(child)

            children = list(walk(hud._row))
            stepper_labels = [w for w in children if str(w.cget("cursor")) == "hand2"
                              and w.cget("text") in ("+", "-")]
            self.assertEqual([w.cget("text") for w in stepper_labels],
                             ["-", "+", "-", "+"])
            frames = [w for w in hud._row.winfo_children()
                      if w.winfo_class() == "Frame"]
            self.assertEqual(len(frames), 2)
            self.assertEqual([c.cget("text") for c in frames[0].winfo_children()],
                             ["-", "+"])
            self.assertEqual([c.cget("text") for c in frames[1].winfo_children()],
                             ["-", "+"])
            # Horizontal pairs: both buttons sit side by side on one row.
            for frame in frames:
                for button in frame.winfo_children():
                    self.assertEqual(str(button.pack_info().get("side")), "left")
            row_height = hud._row.winfo_reqheight()
            self.assertLess(row_height, 64, "stepper bar should stay one row tall")
            # Row order: Loop label, start +/- pair, times, end +/- pair, hint chips.
            order = []
            for child in hud._row.winfo_children():
                if child.winfo_class() == "Frame":
                    order.append("STEP")
                else:
                    order.append(child.cget("text"))
            self.assertEqual(order[0], "Loop  ")
            self.assertEqual(order[1], "STEP")
            self.assertIn("16:45 - 17:12", order[2])
            self.assertEqual(order[3], "STEP")
            chips = [w for w in children if str(w.cget("cursor")) == "hand2"
                     and w.cget("text") not in ("+", "-")]
            self.assertEqual([w.cget("text") for w in chips], ["N", "V", "B"])
            for label in stepper_labels:
                label.event_generate("<Button-1>", x=2, y=2)
            hud._root.update()
            self.assertEqual(got, [fw.HOTKEY_START_MINUS, fw.HOTKEY_START_PLUS,
                                   fw.HOTKEY_END_MINUS, fw.HOTKEY_END_PLUS])
        finally:
            hud.close()

    def test_transport_bar_is_separate_and_shows_on_mouse_movement(self):
        hud = fw.Hud(enabled=True)
        if not hud.enabled:
            self.skipTest("tkinter display not available")
        try:
            got = []
            hud.on_action = got.append
            text = "Ready  |  B start / end = loop  |  C clips (5)"
            hud.set_bar(text, "#4ade80")
            hud._paint(text, "#4ade80", (100, 100, 1200, 700))
            hud._root.update()
            transport = hud._transport
            self.assertIsNot(hud._transport_overlay, hud._overlay)
            self.assertIs(hud._transport_overlay.master, hud._root)
            self.assertNotIn(transport, hud._body.winfo_children())
            self.assertFalse(hud._transport_showing)
            self.assertEqual(str(hud._transport_overlay.state()), "withdrawn")

            main = hud._window_bounds(hud._overlay)
            p1 = (main[0] + 5, main[1] + 5)
            p2 = (p1[0] + 10, p1[1])
            # First sample is only a baseline: the bar does not pop up yet.
            hud._update_transport_activity(p1, 10.0)
            self.assertFalse(hud._transport_showing)
            # Mouse movement pops the separate bar up below the clip bar.
            hud._update_transport_activity(p2, 10.1)
            hud._root.update()
            self.assertTrue(hud._transport_showing)
            self.assertEqual(str(hud._transport_overlay.state()), "normal")
            tb = hud._window_bounds(hud._transport_overlay)
            self.assertGreaterEqual(tb[1], main[3] + 1,
                                    "transport bar should sit apart below the clip bar")
            # Stationary pointer keeps it a little while, then hides it.
            hud._update_transport_activity(p2, 11.5)
            self.assertTrue(hud._transport_showing)
            hud._update_transport_activity(p2, 12.2)
            self.assertFalse(hud._transport_showing)
            self.assertEqual(str(hud._transport_overlay.state()), "withdrawn")
            # Moving again pops it back up; each movement resets the 2s timer.
            p3 = (p2[0] + 3, p2[1] + 3)
            hud._update_transport_activity(p3, 20.0)
            self.assertTrue(hud._transport_showing)
            hud._update_transport_activity(p3, 21.5)
            self.assertTrue(hud._transport_showing)
            p4 = (p3[0] + 3, p3[1])
            hud._update_transport_activity(p4, 22.0)
            self.assertTrue(hud._transport_showing)
            hud._update_transport_activity(p4, 23.9)
            self.assertTrue(hud._transport_showing)
            hud._update_transport_activity(p4, 24.1)
            self.assertFalse(hud._transport_showing)

            # Pop it up again; hovering on the transport bar keeps it visible
            # even while the pointer is completely still.
            p5 = (p4[0] + 4, p4[1])
            hud._update_transport_activity(p5, 30.0)
            hud._root.update()
            self.assertTrue(hud._transport_showing)
            tb = hud._window_bounds(hud._transport_overlay)
            hover = (tb[0] + 10, tb[1] + 10)
            hud._update_transport_activity(hover, 30.1)
            hud._root.update()
            self.assertTrue(hud._transport_showing)
            hud._update_transport_activity(hover, 35.0)
            self.assertTrue(hud._transport_showing)
            hud._update_transport_activity(hover, 500.0)
            self.assertTrue(hud._transport_showing)
            # Moving out does not hide it at once; it hides only after the
            # pointer stays outside and stops moving for the idle delay.
            hud._update_transport_activity((1, 1), 501.0)
            self.assertTrue(hud._transport_showing)
            hud._update_transport_activity((1, 1), 502.9)
            self.assertTrue(hud._transport_showing)
            hud._update_transport_activity((1, 1), 503.1)
            self.assertFalse(hud._transport_showing)
            # Moving inside the VLC window again pops it back up.
            p5 = (p5[0] + 2, p5[1])
            hud._update_transport_activity(p5, 504.0)
            hud._root.update()
            self.assertTrue(hud._transport_showing)

            def visible_buttons():
                result = []

                def walk(widget):
                    for child in widget.winfo_children():
                        if not child.winfo_ismapped():
                            continue
                        try:
                            if str(child.cget("cursor")) == "hand2":
                                result.append(child)
                        except Exception:
                            pass
                        walk(child)

                walk(transport)
                return result

            def click(button):
                button.event_generate("<Button-1>", x=2, y=2)
                hud._root.update()

            expected_texts = ["-10s", "-5s", "-3s", "-1s", "Pause",
                              "+1s", "+3s", "+5s", "+10s",
                              "Slower", "Faster", "1x"]
            self.assertEqual([w.cget("text") for w in visible_buttons()],
                             expected_texts)
            self.assertEqual(hud._rate_label.cget("text"), "1.00x")

            # Clicking -3s reveals only its own loop button directly beneath it.
            by_text = {w.cget("text"): w for w in visible_buttons()}
            seek3 = by_text["-3s"]
            click(seek3)
            self.assertEqual(got[-1], fw.HOTKEY_SEEK_M3)
            shown = visible_buttons()
            loop_texts = [w.cget("text") for w in shown
                          if str(w.cget("text")).startswith("loop ")]
            self.assertEqual(loop_texts, ["loop 3s"])
            loop3 = next(w for w in shown if w.cget("text") == "loop 3s")
            self.assertIs(loop3.master, seek3.master)
            self.assertGreater(loop3.winfo_y(), seek3.winfo_y())
            click(loop3)
            self.assertEqual(got[-1], fw.HOTKEY_LOOP_M3)
            self.assertEqual(loop3.cget("bg"), "#1e293b")

            # Every minus seek reveals its matching 10/5/1 second loop button.
            for seek_text, seek_id, loop_id, span in (
                ("-10s", fw.HOTKEY_SEEK_M10, fw.HOTKEY_LOOP_M10, 10.0),
                ("-5s", fw.HOTKEY_SEEK_M5, fw.HOTKEY_LOOP_M5, 5.0),
                ("-1s", fw.HOTKEY_SEEK_M1, fw.HOTKEY_LOOP_M1, 1.0),
            ):
                by_text = {w.cget("text"): w for w in visible_buttons()}
                click(by_text[seek_text])
                shown = visible_buttons()
                loop_label = f"loop {span:g}s"
                loop_texts = [w.cget("text") for w in shown
                              if str(w.cget("text")).startswith("loop ")]
                self.assertEqual(loop_texts, [loop_label])
                click(next(w for w in shown if w.cget("text") == loop_label))
                self.assertEqual(got[-2:], [seek_id, loop_id])

            # The remaining mouse controls emit the same IDs as their keys.
            for text, ident in (
                ("Pause", fw.HOTKEY_PLAY_PAUSE),
                ("+1s", fw.HOTKEY_SEEK_P1), ("+3s", fw.HOTKEY_SEEK_P3),
                ("+5s", fw.HOTKEY_SEEK_P5), ("+10s", fw.HOTKEY_SEEK_P10),
                ("Slower", fw.HOTKEY_SPEED_SLOWER),
                ("Faster", fw.HOTKEY_SPEED_FASTER),
                ("1x", fw.HOTKEY_SPEED_NORMAL),
            ):
                button = next(w for w in visible_buttons()
                              if w.cget("text") == text)
                click(button)
                self.assertEqual(got[-1], ident)

            play = hud._transport_buttons[fw.HOTKEY_PLAY_PAUSE]
            loop1 = hud._transport_buttons[fw.HOTKEY_LOOP_M1]
            loop10 = hud._transport_buttons[fw.HOTKEY_LOOP_M10]
            self.assertEqual(play.cget("text"), "Pause")
            self.assertEqual(loop1.cget("bg"), "#1e293b")
            hud.set_transport(paused=True, rate=1.5, loop_seconds=1.0)
            hud._root.update()
            self.assertEqual(play.cget("text"), "Play")
            self.assertEqual(hud._rate_label.cget("text"), "1.50x")
            self.assertEqual(loop1.cget("bg"), "#a855f7")
            self.assertTrue(loop1.winfo_ismapped())
            self.assertFalse(loop10.winfo_ismapped())

            # Selecting another minus seek moves the lone loop button there.
            by_text = {w.cget("text"): w for w in visible_buttons()}
            click(by_text["-10s"])
            hud.set_transport(rate=1.0, loop_seconds=10.0)
            hud._root.update()
            self.assertEqual(loop10.cget("bg"), "#a855f7")
            self.assertTrue(loop10.winfo_ismapped())
            self.assertFalse(loop1.winfo_ismapped())

            # Turning the loop off keeps its button visible, just not lit.
            hud.set_transport(paused=False, loop_seconds=None)
            hud._root.update()
            self.assertEqual(play.cget("text"), "Pause")
            self.assertEqual(loop10.cget("bg"), "#1e293b")
            self.assertTrue(loop10.winfo_ismapped())
            self.assertEqual(
                [w.cget("text") for w in visible_buttons()
                 if str(w.cget("text")).startswith("loop ")],
                ["loop 10s"])
            # A toast hides the transport bar.
            p6 = (p5[0] + 4, p5[1])
            hud._update_transport_activity(p6, 505.0)
            self.assertTrue(hud._transport_showing)
            hud.show("Saved clip 1", "#4ade80", sticky=False)
            self.assertFalse(hud._transport_showing)
        finally:
            hud.close()

    def test_bar_stays_visible_and_returns_after_toast(self):
        hud = self._stub()
        hud.set_bar("Ready  |  B start / end = loop  |  C clips (1)", "#4ade80")
        self.assertEqual(hud.paints, [])  # set_bar only stores; tick paints
        with mock.patch.object(fw.time, "monotonic", return_value=1000.0):
            hud.tick()
        self.assertEqual(len(hud.paints), 1)
        self.assertTrue(hud._showing)
        self.assertIn("Ready", hud.paints[-1][0])
        # Same bar and same window rect -> no repaint, stays on screen.
        with mock.patch.object(fw.time, "monotonic", return_value=1000.5):
            hud.tick()
        self.assertEqual(len(hud.paints), 1)

        # A short toast takes over, then the pinned bar returns by itself.
        with mock.patch.object(fw.time, "monotonic", return_value=1001.0):
            hud.show("Saved clip 1", color="#4ade80", duration=2.0)
        self.assertEqual(hud.paints[-1][0], "Saved clip 1")
        with mock.patch.object(fw.time, "monotonic", return_value=1002.0):
            hud.tick()
        self.assertEqual(hud.paints[-1][0], "Saved clip 1")
        with mock.patch.object(fw.time, "monotonic", return_value=1003.5):
            hud.tick()
        self.assertEqual(len(hud.paints), 3)
        self.assertEqual(hud.paints[-1][0], "Ready  |  B start / end = loop  |  C clips (1)")
        self.assertEqual(hud.withdrawn, 0)

    def test_bar_hides_when_vlc_loses_focus_and_returns_automatically(self):
        hud = self._stub()
        hud.set_bar("Ready  |  B start / end = loop  |  C clips", "#4ade80")
        with mock.patch.object(fw.time, "monotonic", return_value=2000.0):
            hud.tick()
        self.assertTrue(hud._showing)
        hud._rect = None  # another application is in front
        with mock.patch.object(fw.time, "monotonic", return_value=2001.0):
            hud.tick()
        self.assertFalse(hud._showing)
        self.assertEqual(hud.withdrawn, 1)
        with mock.patch.object(fw.time, "monotonic", return_value=2002.0):
            hud.tick()
        self.assertEqual(hud.withdrawn, 1)
        self.assertEqual(len(hud.paints), 1)
        # Coming back to VLC brings the bar back without pressing anything.
        hud._rect = (0, 0, 1000, 600)
        with mock.patch.object(fw.time, "monotonic", return_value=2003.0):
            hud.tick()
        self.assertTrue(hud._showing)
        self.assertEqual(len(hud.paints), 2)
        self.assertEqual(hud.paints[-1][0], hud._pinned_text)

    def test_sticky_show_pins_and_empty_bar_hides(self):
        hud = self._stub()
        hud.show("Loop 00:10 - 00:25  |  N save  |  V cancel  |  B new start",
                 "#c084fc", sticky=True)
        self.assertTrue(hud._showing)
        self.assertEqual(hud._pinned_text,
                         "Loop 00:10 - 00:25  |  N save  |  V cancel  |  B new start")
        self.assertIsNone(hud._toast_until)
        self.assertTrue(hud.is_sticky())
        # Empty pinned text hides the bar on the next tick.
        hud.set_bar("", "#4ade80")
        with mock.patch.object(fw.time, "monotonic", return_value=3000.0):
            hud.tick()
        self.assertFalse(hud._showing)
        self.assertEqual(hud.withdrawn, 1)

    def test_cancel_toast_returns_to_pinned_bar(self):
        hud = self._stub()
        hud.set_bar("Ready  |  B start / end = loop  |  C clips", "#4ade80")
        with mock.patch.object(fw.time, "monotonic", return_value=5000.0):
            hud.tick()
        with mock.patch.object(fw.time, "monotonic", return_value=5001.0):
            hud.show("Clip 5 saved  |  old video", color="#4ade80", duration=2.8)
        self.assertEqual(hud.paints[-1][0], "Clip 5 saved  |  old video")
        hud.cancel_toast()
        with mock.patch.object(fw.time, "monotonic", return_value=5001.1):
            hud.tick()
        self.assertEqual(hud.paints[-1][0], "Ready  |  B start / end = loop  |  C clips")

    def test_sticky_show_without_vlc_in_front_waits_for_focus(self):
        hud = self._stub(rect=None)
        hud.show("Loop 00:10 - 00:25  |  N save  |  V cancel  |  B new start",
                 "#c084fc", sticky=True)
        self.assertFalse(hud._showing)
        self.assertEqual(hud.paints, [])
        hud._rect = (0, 0, 1000, 600)
        with mock.patch.object(fw.time, "monotonic", return_value=time.monotonic() + 5.0):
            hud.tick()
        self.assertTrue(hud._showing)
        self.assertEqual(hud.paints[-1][0], hud._pinned_text)
