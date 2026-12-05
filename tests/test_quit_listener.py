"""Tests for listen_for_quit(): the Q key on POSIX pipes, a pseudo-terminal and the Windows console (faked)."""

import io
import os
import sys
import threading
import time

import pytest

import img_tagger


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX pipes as fake stdin")
class TestListenForQuit:
    @pytest.fixture
    def listener(self, monkeypatch):
        """Start listen_for_quit() on a pipe posing as stdin; yields (event, thread, writer)."""
        read_fd, write_fd = os.pipe()
        reader = os.fdopen(read_fd, "r")
        writer = os.fdopen(write_fd, "w")
        monkeypatch.setattr(sys, "stdin", reader)
        event = threading.Event()
        thread = threading.Thread(target=img_tagger.listen_for_quit, args=(event,), daemon=True)
        thread.start()
        yield event, thread, writer
        # Stop the thread before monkeypatch restores the real stdin.
        event.set()
        thread.join(timeout=3)
        if not writer.closed:
            writer.close()
        reader.close()

    @staticmethod
    def press(writer, keys):
        for key in keys:
            writer.write(key)
            writer.flush()
            time.sleep(0.15)  # longer than the listener's select() timeout: one key per read

    @pytest.mark.parametrize("key", ["q", "Q"])
    def test_q_sets_stop_event(self, listener, key):
        event, thread, writer = listener
        self.press(writer, ["x", key])
        assert event.wait(timeout=3)
        thread.join(timeout=3)
        assert not thread.is_alive()

    def test_other_keys_are_ignored(self, listener):
        event, thread, writer = listener
        self.press(writer, ["a", "b", "c"])
        assert not event.wait(timeout=0.3)
        assert thread.is_alive()

    def test_eof_exits_without_stopping(self, listener):
        event, thread, writer = listener
        writer.close()
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert not event.is_set()

    def test_exits_when_event_set_externally(self, listener):
        event, thread, _ = listener
        time.sleep(0.2)
        event.set()
        thread.join(timeout=3)
        assert not thread.is_alive()

    def test_q_in_same_burst_as_other_key(self, listener):
        event, _, writer = listener
        writer.write("xq")
        writer.flush()
        assert event.wait(timeout=1)

    @pytest.mark.parametrize("stdin", ["none", "string", "closed"])
    def test_no_usable_stdin_returns_quietly(self, monkeypatch, stdin):
        # e.g. pythonw, a daemon or an embedding app: no file descriptor to read 'q' from
        closed = io.StringIO()
        closed.close()
        fake = {"none": None, "string": io.StringIO(""), "closed": closed}[stdin]
        monkeypatch.setattr(img_tagger.platform, "system", lambda: "Linux")
        monkeypatch.setattr(sys, "stdin", fake)
        event = threading.Event()
        img_tagger.listen_for_quit(event)  # must return instead of raising in the listener thread
        assert not event.is_set()


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX pseudo-terminal")
class TestListenForQuitCbreak:
    """The cbreak path only runs on a real terminal, so drive it through a pty."""

    @pytest.fixture
    def tty_listener(self, monkeypatch):
        """Start listen_for_quit() with a pty as stdin.

        Yields (event, thread, master_fd, attrs, in_cbreak, original_attrs), where
        attrs() returns the pty's current termios settings.
        """
        import termios  # POSIX only

        master_fd, slave_fd = os.openpty()

        def attrs():
            return termios.tcgetattr(slave_fd)

        def in_cbreak():
            return not attrs()[3] & termios.ICANON

        original = attrs()
        reader = os.fdopen(slave_fd, "r")
        monkeypatch.setattr(sys, "stdin", reader)
        event = threading.Event()
        thread = threading.Thread(target=img_tagger.listen_for_quit, args=(event,), daemon=True)
        thread.start()
        yield event, thread, master_fd, attrs, in_cbreak, original
        event.set()
        thread.join(timeout=3)
        reader.close()
        os.close(master_fd)

    @staticmethod
    def wait_until(predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def test_background_job_leaves_the_terminal_alone(self, monkeypatch):
        # A background job that changes terminal settings (SIGTTOU) or reads them (SIGTTIN) is stopped
        import termios

        master_fd, slave_fd = os.openpty()
        original = termios.tcgetattr(slave_fd)
        background = [True]
        own_group = os.getpgrp()
        monkeypatch.setattr(img_tagger.os, "tcgetpgrp", lambda fd: own_group + 1 if background[0] else own_group)
        reader = os.fdopen(slave_fd, "r")
        monkeypatch.setattr(sys, "stdin", reader)
        event = threading.Event()
        thread = threading.Thread(target=img_tagger.listen_for_quit, args=(event,), daemon=True)
        thread.start()
        try:
            os.write(master_fd, b"q\n")
            time.sleep(0.3)
            assert not event.is_set()
            assert termios.tcgetattr(slave_fd) == original
            background[0] = False  # `fg`: now the line is read
            assert event.wait(timeout=3)
        finally:
            event.set()
            thread.join(timeout=3)
            reader.close()
            os.close(master_fd)

    def test_switches_terminal_to_cbreak(self, tty_listener):
        *_, in_cbreak, _ = tty_listener
        assert self.wait_until(in_cbreak)

    @pytest.mark.parametrize("key", ["q", "Q"])
    def test_q_sets_stop_event_and_restores_terminal(self, tty_listener, key):
        event, thread, master_fd, attrs, in_cbreak, original = tty_listener
        assert self.wait_until(in_cbreak)
        # No newline: in cbreak mode a single key must be enough.
        os.write(master_fd, b"x")
        time.sleep(0.15)
        os.write(master_fd, key.encode())
        assert event.wait(timeout=3)
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert attrs() == original

    def test_q_in_same_burst_as_other_key(self, tty_listener):
        event, thread, master_fd, attrs, in_cbreak, original = tty_listener
        assert self.wait_until(in_cbreak)
        os.write(master_fd, b"xq")  # e.g. paste or key repeat: both bytes in one read
        assert event.wait(timeout=3)
        thread.join(timeout=3)
        assert attrs() == original

    def test_restores_terminal_when_stopped_externally(self, tty_listener):
        event, thread, _, attrs, in_cbreak, original = tty_listener
        assert self.wait_until(in_cbreak)
        event.set()
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert attrs() == original


class TestListenForQuitWindows:
    """The msvcrt console polling, driven by a fake msvcrt (real console input can't be scripted)."""

    class FakeMsvcrt:
        def __init__(self, keys):
            self.keys = list(keys)

        def kbhit(self):
            return bool(self.keys)

        def getch(self):
            return self.keys.pop(0)

    def run(self, monkeypatch, keys, event=None):
        fake = self.FakeMsvcrt(keys)
        monkeypatch.setattr(img_tagger.platform, "system", lambda: "Windows")
        monkeypatch.setattr(img_tagger, "msvcrt", fake)
        event = event or threading.Event()
        thread = threading.Thread(target=img_tagger.listen_for_quit, args=(event,), daemon=True)
        thread.start()
        return event, thread, fake

    @pytest.mark.parametrize("key", [b"q", b"Q"])
    def test_q_sets_stop_event(self, monkeypatch, key):
        event, thread, fake = self.run(monkeypatch, [b"x", b"\xe0", b"H", key])  # x, Up arrow, q
        assert event.wait(timeout=3)
        thread.join(timeout=3)
        assert not thread.is_alive()
        assert fake.keys == []

    def test_other_keys_are_ignored_until_stopped_externally(self, monkeypatch):
        event, thread, fake = self.run(monkeypatch, [b"a", b"b"])
        assert not event.wait(timeout=0.3)
        assert thread.is_alive()
        assert fake.keys == []
        event.set()
        thread.join(timeout=3)
        assert not thread.is_alive()

    @pytest.mark.parametrize("keys", [[b"\xe0", b"Q"], [b"\x00", b"q"]], ids=["page-down", "f-key-prefix"])
    def test_extended_key_scan_codes_are_not_q(self, monkeypatch, keys):
        event, thread, fake = self.run(monkeypatch, keys)
        assert not event.wait(timeout=0.3)
        assert fake.keys == []
        event.set()
        thread.join(timeout=3)
        assert not thread.is_alive()

    def test_missing_msvcrt_returns_immediately(self, monkeypatch):
        monkeypatch.setattr(img_tagger, "msvcrt", None)
        img_tagger._wait_for_quit_windows(threading.Event())
