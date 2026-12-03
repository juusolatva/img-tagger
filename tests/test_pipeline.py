"""Tests for process_single_image(), process_directory() and listen_for_quit() with fake backends."""

import io
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import (
    MARKER,
    SAMPLE_TAGS,
    FakeOllamaClient,
    FakeOpenAIClient,
    gif_info,
    leftover_temp_files,
    make_gif,
    make_image,
    read_metadata,
)
from PIL import Image

import img_tagger


def run_single(path, client=None, backend="ollama", stop=False):
    client = client or FakeOllamaClient()
    event = threading.Event()
    if stop:
        event.set()
    return img_tagger.process_single_image(path, client, backend, "test-model", "prompt", event)


# --- process_single_image -------------------------------------------------


class TestProcessSingleImage:
    def test_success_tags_static_image(self, static_image):
        status, name, message, duration = run_single(static_image)

        assert status == "SUCCESS"
        assert name == static_image.name
        assert str(SAMPLE_TAGS) in message
        assert duration >= 0
        _, xmp = read_metadata(static_image)
        assert xmp["Xmp.dc.subject"] == SAMPLE_TAGS

    def test_success_tags_gif(self, gif_image):
        status, *_ = run_single(gif_image)
        assert status == "SUCCESS"
        assert MARKER in gif_info(gif_image)["comment"]

    def test_lm_studio_backend(self, static_image):
        client = FakeOpenAIClient()
        status, *_ = run_single(static_image, client=client, backend="lm-studio")
        assert status == "SUCCESS"
        assert len(client.calls) == 1

    def test_already_processed_is_skipped_without_calling_model(self, static_image):
        img_tagger.write_metadata(str(static_image), SAMPLE_TAGS)
        client = FakeOllamaClient()

        status, _, message, duration = run_single(static_image, client=client)

        assert (status, message, duration) == ("SKIPPED", "Skipped: Already Tagged", 0)
        assert client.calls == []

    def test_invalid_file_fails_without_calling_model(self, tmp_path):
        bogus = tmp_path / "bogus.jpg"
        bogus.write_bytes(b"not an image")
        client = FakeOllamaClient()

        status, _, message, _ = run_single(bogus, client=client)

        assert status == "FAILED"
        assert message == "Unreadable image (unsupported or corrupted file)"
        assert client.calls == []

    def test_unsupported_format_fails_without_calling_model(self, tmp_path):
        bmp = tmp_path / "really_a_bmp.jpg"
        Image.new("RGB", (4, 4)).save(bmp, format="BMP")
        client = FakeOllamaClient()

        status, _, message, _ = run_single(bmp, client=client)

        assert (status, message) == ("FAILED", "Unsupported file format: BMP")
        assert client.calls == []

    def test_stop_event_cancels_before_model_call(self, static_image):
        client = FakeOllamaClient()
        status, *_ = run_single(static_image, client=client, stop=True)
        assert status == "CANCELLED"
        assert client.calls == []

    def test_stop_event_cancels_before_the_file_is_read(self, static_image, monkeypatch):
        def no_read(*args, **kwargs):
            raise AssertionError("a cancelled image must not be read")

        monkeypatch.setattr(img_tagger, "_read_image_snapshot", no_read)
        status, *_ = run_single(static_image, stop=True)
        assert status == "CANCELLED"

    def test_unparseable_model_output_fails_and_leaves_image_untagged(self, static_image):
        client = FakeOllamaClient()
        client.reply = "I cannot help with that."

        status, _, message, _ = run_single(static_image, client=client)

        assert status == "FAILED"
        assert "insufficient tags" in message
        assert not img_tagger.is_already_processed(static_image)

    def test_backend_exception_is_reported_as_failure(self, static_image):
        class DownClient:
            def chat(self, model, messages):
                raise ConnectionError("connection refused")

        status, _, message, _ = run_single(static_image, client=DownClient())
        assert status == "FAILED"
        assert "connection refused" in message

    def test_tagging_exception_is_reported_as_failure(self, static_image, monkeypatch):
        def broken_tag_image(*args, **kwargs):
            raise RuntimeError("write failed")

        monkeypatch.setattr(img_tagger, "tag_image", broken_tag_image)
        status, _, message, _ = run_single(static_image)
        assert status == "FAILED"
        assert "write failed" in message


# --- process_directory ----------------------------------------------------


@pytest.mark.usefixtures("no_quit_listener")
class TestProcessDirectory:
    def _populate(self, root):
        make_image(root / "a.jpg")
        make_image(root / "b.png")
        make_image(root / "c.webp")
        make_gif(root / "d.gif")
        (root / "notes.txt").write_text("not an image")
        sub = root / "sub"
        sub.mkdir()
        make_image(sub / "nested.jpg")

    def _run(self, root, recursive=False, backend="ollama", workers=1, **kwargs):
        img_tagger.process_directory(str(root), recursive, backend, "http://fake:1", "test-model", workers, **kwargs)

    def test_tags_top_level_images_only_when_not_recursive(self, tmp_path, fake_ollama, capsys):
        self._populate(tmp_path)
        self._run(tmp_path)

        out = capsys.readouterr().out
        assert "Found 4 images" in out
        assert "Processed images: 4" in out
        assert "Failed images: 0" in out
        assert not img_tagger.is_already_processed(tmp_path / "sub" / "nested.jpg")
        for name in ["a.jpg", "b.png", "c.webp", "d.gif"]:
            assert img_tagger.is_already_processed(tmp_path / name), name

    def test_recursive_includes_subdirectories(self, tmp_path, fake_ollama, capsys):
        self._populate(tmp_path)
        self._run(tmp_path, recursive=True)

        out = capsys.readouterr().out
        assert "Processed images: 5" in out
        assert f"[✓] {Path('sub', 'nested.jpg')} ->" in out  # names repeat across folders, so show the folder
        assert "[✓] a.jpg ->" in out
        assert img_tagger.is_already_processed(tmp_path / "sub" / "nested.jpg")

    def test_relative_names_in_the_failure_list(self, tmp_path, fake_ollama, capsys):
        for folder in ("2024", "2025"):
            (tmp_path / folder).mkdir()
            (tmp_path / folder / "IMG_0001.jpg").write_bytes(b"not an image")
        self._run(tmp_path, recursive=True)
        out = capsys.readouterr().out.split("--- Failed files details ---")[1]
        assert f"* {Path('2024', 'IMG_0001.jpg')} -> Unreadable image" in out
        assert f"* {Path('2025', 'IMG_0001.jpg')} -> Unreadable image" in out

    @pytest.mark.parametrize("workers", [1, 4])
    def test_worker_counts(self, tmp_path, fake_ollama, capsys, workers):
        for i in range(8):
            make_image(tmp_path / f"img{i}.jpg")
        self._run(tmp_path, workers=workers)
        assert "Processed images: 8" in capsys.readouterr().out
        assert list(tmp_path.glob("*.tmp")) == []

    def test_second_run_skips_everything(self, tmp_path, fake_ollama, capsys):
        self._populate(tmp_path)
        self._run(tmp_path)
        capsys.readouterr()
        fake_ollama.instances.clear()

        self._run(tmp_path)

        out = capsys.readouterr().out
        assert "Processed images: 0" in out
        assert "Skipped images: 4" in out
        assert fake_ollama.instances[-1].calls == []

    def test_failures_are_listed_in_report(self, tmp_path, fake_ollama, capsys):
        make_image(tmp_path / "good.jpg")
        (tmp_path / "broken.png").write_bytes(b"corrupt")
        self._run(tmp_path)

        out = capsys.readouterr().out
        assert "Processed images: 1" in out
        assert "Failed images: 1" in out
        assert "Failed files details" in out
        assert "broken.png" in out

    def test_ollama_client_configuration(self, tmp_path, fake_ollama, capsys):
        make_image(tmp_path / "a.jpg")
        self._run(tmp_path)

        client = fake_ollama.instances[-1]
        assert client.host == "http://fake:1"
        assert client.timeout == img_tagger.DEFAULT_TIMEOUT
        assert client.calls[0]["model"] == "test-model"

    def test_lm_studio_client_configuration(self, tmp_path, fake_openai, capsys):
        make_image(tmp_path / "a.jpg")
        self._run(tmp_path, backend="lm-studio")

        client = fake_openai.instances[-1]
        assert client.base_url == "http://fake:1/v1"
        assert client.api_key == "lm-studio"
        assert client.timeout == img_tagger.DEFAULT_TIMEOUT
        assert client.max_retries == 0
        assert "Processed images: 1" in capsys.readouterr().out

    @pytest.mark.parametrize("backend", ["ollama", "lm-studio"])
    def test_custom_timeout_reaches_client(self, tmp_path, fake_ollama, fake_openai, backend):
        make_image(tmp_path / "a.jpg")
        self._run(tmp_path, backend=backend, timeout=42)

        fake = fake_ollama if backend == "ollama" else fake_openai
        assert fake.instances[-1].timeout == 42

    def test_uses_prompt_txt(self, tmp_path, fake_ollama, capsys):
        make_image(tmp_path / "a.jpg")
        self._run(tmp_path)

        expected = (img_tagger.Path(img_tagger.__file__).parent / "prompt.txt").read_text(encoding="utf-8").strip()
        assert fake_ollama.instances[-1].calls[0]["messages"][0]["content"] == expected

    def test_falls_back_to_default_prompt(self, tmp_path, fake_ollama, monkeypatch, capsys):
        script_dir = tmp_path / "script"
        script_dir.mkdir()
        monkeypatch.setattr(img_tagger, "__file__", str(script_dir / "img_tagger.py"))
        images = tmp_path / "images"
        images.mkdir()
        make_image(images / "a.jpg")

        self._run(images)

        assert "Warning: prompt.txt not found" in capsys.readouterr().out
        assert fake_ollama.instances[-1].calls[0]["messages"][0]["content"] == img_tagger.DEFAULT_PROMPT

    def test_custom_prompt_file_is_stripped(self, tmp_path, fake_ollama, monkeypatch, capsys):
        script_dir = tmp_path / "script"
        script_dir.mkdir()
        (script_dir / "prompt.txt").write_text("\n  my custom prompt  \n", encoding="utf-8")
        monkeypatch.setattr(img_tagger, "__file__", str(script_dir / "img_tagger.py"))
        images = tmp_path / "images"
        images.mkdir()
        make_image(images / "a.jpg")

        self._run(images)

        assert fake_ollama.instances[-1].calls[0]["messages"][0]["content"] == "my custom prompt"

    @pytest.mark.parametrize("content", ["", " \n\t\n"])
    def test_empty_prompt_file_exits(self, tmp_path, fake_ollama, monkeypatch, capsys, content):
        script_dir = tmp_path / "script"
        script_dir.mkdir()
        (script_dir / "prompt.txt").write_text(content, encoding="utf-8")
        monkeypatch.setattr(img_tagger, "__file__", str(script_dir / "img_tagger.py"))
        images = tmp_path / "images"
        images.mkdir()
        make_image(images / "a.jpg")

        assert img_tagger.main([str(images)]) == 1  # an error message, no SystemExit or traceback

        assert "Error: prompt.txt at" in capsys.readouterr().out
        assert fake_ollama.instances == []

    def test_default_prompt_sentences_are_separated(self):
        assert "tags. 1. Always" in img_tagger.DEFAULT_PROMPT

    def test_unreadable_prompt_file_exits(self, tmp_path, fake_ollama, monkeypatch, capsys):
        script_dir = tmp_path / "script"
        (script_dir / "prompt.txt").mkdir(parents=True)  # exists() but read_text() fails
        monkeypatch.setattr(img_tagger, "__file__", str(script_dir / "img_tagger.py"))
        images = tmp_path / "images"
        images.mkdir()
        make_image(images / "a.jpg")

        assert img_tagger.main([str(images)]) == 1

        assert "Error: Could not read prompt.txt" in capsys.readouterr().out
        assert fake_ollama.instances == []
        assert not img_tagger.is_already_processed(images / "a.jpg")

    def test_empty_directory(self, tmp_path, fake_ollama, capsys):
        (tmp_path / "readme.txt").write_text("hi")
        self._run(tmp_path)
        assert "No valid images found" in capsys.readouterr().out
        assert fake_ollama.instances == []

    def test_quit_cancels_queued_images(self, tmp_path, fake_ollama, monkeypatch, capsys):
        # Simulate 'Q' being pressed before any work starts: nothing should reach the model.
        monkeypatch.setattr(img_tagger, "listen_for_quit", lambda stop_event: stop_event.set())
        real_run_tasks = img_tagger._run_tasks

        def run_tasks_after_q(image_files, client, backend, model, prompt, workers, stop_event, *args):
            # The listener runs in its own thread: wait for it, so no worker can start first
            assert stop_event.wait(timeout=5)
            return real_run_tasks(image_files, client, backend, model, prompt, workers, stop_event, *args)

        monkeypatch.setattr(img_tagger, "_run_tasks", run_tasks_after_q)
        for i in range(5):
            make_image(tmp_path / f"img{i}.jpg")

        self._run(tmp_path, workers=2)

        captured = capsys.readouterr()
        assert "Processed images: 0" in captured.out
        assert "Failed images: 0" in captured.out
        assert fake_ollama.instances[-1].calls == []
        # The bar (on stderr) shows how far the run got; cancelled images don't fill it to 100%
        assert "0/5" in captured.err
        assert "5/5" not in captured.err

    def test_quit_listener_is_stopped_after_a_normal_run(self, tmp_path, fake_ollama, monkeypatch, capsys):
        # A listener still waiting for 'Q' must be told to stop rather than waited out
        stopped = threading.Event()

        def listener(stop_event):
            if stop_event.wait(timeout=10):
                stopped.set()

        monkeypatch.setattr(img_tagger, "listen_for_quit", listener)
        make_image(tmp_path / "a.jpg")

        start = time.monotonic()
        self._run(tmp_path)

        assert time.monotonic() - start < 1.5
        assert stopped.wait(timeout=1)
        assert "Processed images: 1" in capsys.readouterr().out


# --- listen_for_quit ------------------------------------------------------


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


class TestClearDirectory:
    def test_clear_directory_counts_failures(self, tmp_path, capsys):
        make_image(tmp_path / "a.jpg")
        (tmp_path / "broken.png").write_bytes(b"not an image")
        img_tagger.clear_directory(str(tmp_path))
        out = capsys.readouterr().out
        assert "Failed to clear broken.png" in out
        assert out.rstrip().endswith("Done: 1 cleared, 1 failed.")

    def test_clear_directory_removes_tags(self, tmp_path, capsys):
        top_jpg = make_image(tmp_path / "a.jpg")
        top_gif = make_gif(tmp_path / "b.gif")
        sub = tmp_path / "sub"
        sub.mkdir()
        nested = make_image(sub / "c.png")
        for p in (top_jpg, top_gif, nested):
            img_tagger.tag_image(str(p), SAMPLE_TAGS)
            assert img_tagger.is_already_processed(p)

        img_tagger.clear_directory(str(tmp_path), recursive=True, max_workers=2)

        out = capsys.readouterr().out
        assert "Resetting tags for 3 images" in out
        assert "Done: 3 cleared, 0 failed." in out
        assert f"for: {Path('sub', 'c.png')}" in out  # -r names the subfolder
        assert not img_tagger.is_already_processed(top_jpg)
        assert not img_tagger.is_already_processed(top_gif)
        assert not img_tagger.is_already_processed(nested)

    def test_process_directory_clear_does_not_call_backend(self, tmp_path, fake_ollama, capsys):
        img = make_image(tmp_path / "a.jpg")
        img_tagger.tag_image(str(img), SAMPLE_TAGS)
        assert img_tagger.is_already_processed(img)

        img_tagger.process_directory(str(tmp_path), recursive=False, clear=True)

        assert not img_tagger.is_already_processed(img)
        assert fake_ollama.instances == []

    def test_clear_directory_nonexistent_raises_like_tagging(self, tmp_path):
        missing = str(tmp_path / "does_not_exist")
        with pytest.raises(FileNotFoundError):
            img_tagger.process_directory(missing)
        with pytest.raises(FileNotFoundError):
            img_tagger.clear_directory(missing)


class TestSnapshotPipeline:
    def test_reads_the_image_once_before_the_edit(self, static_image, monkeypatch):
        reads = []
        real = img_tagger._source_bytes

        def counting(*args, **kwargs):
            reads.append(kwargs.get("permissions", False))
            return real(*args, **kwargs)

        monkeypatch.setattr(img_tagger, "_source_bytes", counting)
        status, *_ = run_single(static_image)
        assert status == "SUCCESS"
        assert reads == [False, True]  # the snapshot, then the edit

    @pytest.mark.parametrize("how", ["replaced", "modified"])
    def test_file_changed_during_the_model_call_is_not_tagged(self, tmp_path, how):
        image = make_image(tmp_path / "a.png")

        class ChangingClient(FakeOllamaClient):
            def chat(self, model, messages):
                other = make_image(tmp_path / "other.png", size=(20, 20))
                if how == "replaced":
                    os.replace(other, image)
                else:
                    image.write_bytes(other.read_bytes())  # same inode, new content
                    other.unlink()
                return super().chat(model, messages)

        status, _, message, _ = run_single(image, client=ChangingClient())
        assert status == "FAILED"
        assert "changed during processing" in message
        assert not img_tagger.is_already_processed(image)
        assert leftover_temp_files(tmp_path) == []

    def test_unreadable_image_reports_the_reason(self, tmp_path):
        client = FakeOllamaClient()
        status, _, message, _ = run_single(tmp_path / "missing.png", client=client)
        assert status == "FAILED"
        assert message.startswith("Could not read image:")
        assert client.calls == []


class TestCtrlC:
    """The first Ctrl+C stops like Q and still prints the report; a second one aborts."""

    @staticmethod
    def interrupt_wait(monkeypatch, times=1):
        """Make the first `times` waits for finished tasks raise KeyboardInterrupt, as Ctrl+C would."""
        real_wait = img_tagger.wait
        calls = []

        def interrupted(*args, **kwargs):
            calls.append(1)
            if len(calls) <= times:
                raise KeyboardInterrupt
            return real_wait(*args, **kwargs)

        monkeypatch.setattr(img_tagger, "wait", interrupted)

    def test_first_ctrl_c_cancels_queued_images_and_prints_the_report(
        self, tmp_path, fake_ollama, monkeypatch, capsys, no_quit_listener
    ):
        for i in range(5):
            make_image(tmp_path / f"img{i}.jpg")
        self.interrupt_wait(monkeypatch)

        assert img_tagger.main([str(tmp_path)]) == 130

        out = capsys.readouterr().out
        assert "Stop signal received (Ctrl+C)" in out
        assert "PROCESSING REPORT" in out
        assert out.rstrip().endswith("Interrupted.")
        # Only an image the worker had already started may reach the model
        assert len(fake_ollama.instances[-1].calls) <= 1

    def test_second_ctrl_c_aborts(self, tmp_path, monkeypatch):
        images = {make_image(tmp_path / f"img{i}.jpg"): None for i in range(3)}
        self.interrupt_wait(monkeypatch, times=2)
        event = threading.Event()

        with pytest.raises(KeyboardInterrupt):
            img_tagger._run_tasks(images, FakeOllamaClient(), "ollama", "m", "p", 1, event)
        assert event.is_set()

    def test_ctrl_c_while_recording_stops_like_q(self, tmp_path, monkeypatch):
        # Outside the wait too, the first Ctrl+C must not lose the report or let queued images run
        images = {make_image(tmp_path / f"img{i}.jpg"): None for i in range(5)}
        client = FakeOllamaClient()
        event = threading.Event()
        real_record = img_tagger._record_result
        calls = []

        def interrupted_once(*args):
            calls.append(1)
            if len(calls) == 1:
                raise KeyboardInterrupt
            real_record(*args)

        monkeypatch.setattr(img_tagger, "_record_result", interrupted_once)
        stats = img_tagger._run_tasks(images, client, "ollama", "m", "p", 1, event)
        assert stats.interrupted
        assert event.is_set()
        assert len(client.calls) < len(images)

    def test_ctrl_c_while_submitting_cancels_queued_images(self, tmp_path, monkeypatch):
        images = {make_image(tmp_path / f"img{i}.jpg"): None for i in range(5)}
        client = FakeOllamaClient()
        event = threading.Event()

        class InterruptedExecutor(img_tagger.ThreadPoolExecutor):
            submitted = 0

            def submit(self, *args, **kwargs):
                InterruptedExecutor.submitted += 1
                if InterruptedExecutor.submitted == 3:
                    raise KeyboardInterrupt
                return super().submit(*args, **kwargs)

        monkeypatch.setattr(img_tagger, "ThreadPoolExecutor", InterruptedExecutor)
        with pytest.raises(KeyboardInterrupt):
            img_tagger._run_tasks(images, client, "ollama", "m", "p", 1, event)
        assert event.is_set()
        # Two were submitted; at most the one the worker had already started reaches the model
        assert len(client.calls) <= 1


def test_unexpected_task_error_is_listed_in_the_report(tmp_path, monkeypatch, capsys):
    image = make_image(tmp_path / "a.png")

    def explode(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(img_tagger, "process_single_image", explode)
    stats = img_tagger._run_tasks({image: None}, None, "ollama", "m", "p", 1, threading.Event())
    assert stats.failed == 1
    assert stats.failed_log == [("a.png", "Unexpected Error: boom")]
