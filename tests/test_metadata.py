"""Tests for writing/reading tag metadata and the file-replacement helpers in img_tagger.py."""

import stat
import sys
from pathlib import Path

import pyexiv2
import pytest
from conftest import (
    GIF_DURATIONS,
    MARKER,
    SAMPLE_TAGS,
    animation_info,
    gif_info,
    leftover_temp_files,
    make_animated,
    make_gif,
    make_image,
    read_metadata,
)
from PIL import Image, ImageCms

import img_tagger


def pixels(path: Path) -> bytes:
    with Image.open(path) as img:
        return img.convert("RGB").tobytes()


def modify_xmp(path: Path, values: dict) -> None:
    """Edits XMP like the tagger does, through bytes: pyexiv2.Image(path) fails on non-ASCII Windows paths."""
    with pyexiv2.ImageData(path.read_bytes()) as img:
        img.modify_xmp(values)
        path.write_bytes(img.get_bytes())


# --- get_image_format -----------------------------------------------------


class TestGetImageFormat:
    @pytest.mark.parametrize(
        "ext, expected",
        [("jpg", "JPEG"), ("jpeg", "JPEG"), ("png", "PNG"), ("webp", "WEBP")],
    )
    def test_static_formats(self, tmp_path, ext, expected):
        assert img_tagger.get_image_format(make_image(tmp_path / f"a.{ext}")) == expected

    def test_gif(self, gif_image):
        assert img_tagger.get_image_format(gif_image) == "GIF"

    def test_detects_content_not_extension(self, tmp_path):
        mislabeled = tmp_path / "actually_png.jpg"
        Image.new("RGB", (4, 4)).save(mislabeled, format="PNG")
        assert img_tagger.get_image_format(mislabeled) == "PNG"

    def test_garbage_file_returns_none(self, tmp_path):
        bogus = tmp_path / "bogus.jpg"
        bogus.write_bytes(b"definitely not an image")
        assert img_tagger.get_image_format(bogus) is None

    def test_missing_file_returns_none(self, tmp_path):
        assert img_tagger.get_image_format(tmp_path / "missing.png") is None

    def test_unreadable_reason_is_logged(self, tmp_path, caplog):
        with caplog.at_level("DEBUG", logger="img_tagger"):
            assert img_tagger.get_image_format(tmp_path / "missing.png") is None
        assert "Could not identify missing.png as an image" in caplog.text


# --- write_metadata (JPEG / PNG / WebP) -----------------------------------


class TestWriteMetadata:
    def test_writes_exif_and_xmp_schema(self, static_image):
        img_tagger.write_metadata(str(static_image), SAMPLE_TAGS)

        exif, xmp = read_metadata(static_image)
        tags_str = ", ".join(SAMPLE_TAGS)
        assert exif["Exif.Photo.UserComment"] == f"{tags_str} {MARKER}"
        assert xmp["Xmp.dc.subject"] == SAMPLE_TAGS
        assert xmp["Xmp.dc.description"] == {'lang="x-default"': f"Tags: {tags_str} | {MARKER}"}

    def test_marks_image_as_processed(self, static_image):
        assert not img_tagger.is_already_processed(static_image)
        img_tagger.write_metadata(str(static_image), SAMPLE_TAGS)
        assert img_tagger.is_already_processed(static_image)

    # 日本 is outside the Windows ANSI code page, so encoding="mbcs" alone wouldn't open it
    @pytest.mark.parametrize("name", ["kesä_ö.jpg", "日本.jpg"])
    def test_non_ascii_tags_and_filename(self, tmp_path, name):
        path = make_image(tmp_path / name)
        tags = ["café", "kesä", "日本", "naïve", "über", "smörgåsbord"]

        img_tagger.write_metadata(str(path), tags)

        exif, xmp = read_metadata(path)
        assert xmp["Xmp.dc.subject"] == tags
        assert exif["Exif.Photo.UserComment"].startswith("café, kesä, 日本")
        assert img_tagger.is_already_processed(path)

    @pytest.mark.parametrize("ext", ["jpg", "png", "webp"])
    def test_non_ascii_directory(self, tmp_path, ext):
        # The temp file is created next to the image, so a non-ASCII folder reaches pyexiv2 too
        folder = tmp_path / "kesä_日本"
        folder.mkdir()
        path = make_image(folder / f"a.{ext}")

        img_tagger.write_metadata(str(path), SAMPLE_TAGS)

        _, xmp = read_metadata(path)
        assert xmp["Xmp.dc.subject"] == SAMPLE_TAGS
        assert img_tagger.is_already_processed(path)

    def test_overwrites_previous_tags(self, static_image):
        img_tagger.write_metadata(str(static_image), SAMPLE_TAGS)
        new_tags = ["cat", "meme", "funny", "reaction", "pet", "animal"]
        img_tagger.write_metadata(str(static_image), new_tags)

        _, xmp = read_metadata(static_image)
        assert xmp["Xmp.dc.subject"] == new_tags

    def test_image_pixels_unchanged(self, static_image):
        before = pixels(static_image)
        img_tagger.write_metadata(str(static_image), SAMPLE_TAGS)
        assert pixels(static_image) == before

    def test_no_temp_files_left_behind(self, static_image):
        img_tagger.write_metadata(str(static_image), SAMPLE_TAGS)
        assert leftover_temp_files(static_image.parent) == []

    def test_temp_file_created_next_to_image(self, static_image, monkeypatch):
        seen_dirs = []
        real_create = img_tagger._create_image_temp

        def spy_create(directory, *args):
            seen_dirs.append(directory)
            return real_create(directory, *args)

        monkeypatch.setattr(img_tagger, "_create_image_temp", spy_create)
        img_tagger.write_metadata(str(static_image), SAMPLE_TAGS)
        assert seen_dirs == [static_image.parent]

    def test_failure_leaves_original_untouched_and_cleans_up(self, static_image, monkeypatch):
        original = static_image.read_bytes()

        class BrokenImage:
            def __init__(self, *args, **kwargs):
                raise RuntimeError("some unrelated pyexiv2 failure")

        monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", BrokenImage)

        with pytest.raises(RuntimeError, match="unrelated"):
            img_tagger.write_metadata(str(static_image), SAMPLE_TAGS)

        assert static_image.read_bytes() == original
        assert leftover_temp_files(static_image.parent) == []

    @pytest.mark.parametrize("error", ["Invalid IFD structure", "Image data is corrupt"])
    def test_auto_heals_corrupt_metadata_via_pillow(self, static_image, monkeypatch, capsys, error):
        real_image = img_tagger.pyexiv2.ImageData
        attempts = []

        def flaky_image(*args, **kwargs):
            attempts.append(args[0])
            if len(attempts) == 1:
                raise RuntimeError(error)
            return real_image(*args, **kwargs)

        monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", flaky_image)
        img_tagger.write_metadata(str(static_image), SAMPLE_TAGS)
        monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", real_image)

        assert len(attempts) == 2, "pyexiv2 should be retried once on the sanitized file"
        assert f"Warning: Corrupted metadata in {static_image.name} ({error})" in capsys.readouterr().out
        assert img_tagger.is_already_processed(static_image)
        expected_format = {".jpg": "JPEG", ".png": "PNG", ".webp": "WEBP"}[static_image.suffix]
        assert img_tagger.get_image_format(static_image) == expected_format
        assert leftover_temp_files(static_image.parent) == []

    @pytest.mark.parametrize("fmt", ["JPEG", "WEBP", "PNG"])
    @pytest.mark.parametrize("edit", ["tag", "clear"])
    def test_repair_keeps_what_the_normal_edit_keeps(self, tmp_path, monkeypatch, fmt, edit):
        # Tagging keeps other EXIF (so the orientation) and the ICC profile; clearing strips EXIF but not ICC
        icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        exif = Image.Exif()
        exif[0x0112] = 6
        path = tmp_path / f"a.{fmt.lower()}"
        Image.new("RGB", (20, 10), "red").save(path, fmt, icc_profile=icc, exif=exif)
        real_image = img_tagger.pyexiv2.ImageData
        attempts = []

        def flaky_image(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("Image data is corrupt")
            return real_image(*args, **kwargs)

        monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", flaky_image)
        if edit == "tag":
            img_tagger.write_metadata(str(path), SAMPLE_TAGS)
        else:
            img_tagger.clear_tags(path)
        monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", real_image)

        with Image.open(path) as img:
            assert img.info.get("icc_profile") == icc
            assert img.getexif().get(0x0112) == (6 if edit == "tag" else None)
        assert img_tagger.is_already_processed(path) == (edit == "tag")

    def test_pillow_repair_runs_outside_the_metadata_lock(self, static_image, monkeypatch, capsys):
        real_image, real_sanitize = img_tagger.pyexiv2.ImageData, img_tagger._sanitize_with_pillow
        attempts, lock_held = [], []

        def flaky_image(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("corrupted IFD")
            return real_image(*args, **kwargs)

        def sanitize(*args, **kwargs):
            lock_held.append(img_tagger.metadata_lock.locked())
            real_sanitize(*args, **kwargs)

        monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", flaky_image)
        monkeypatch.setattr(img_tagger, "_sanitize_with_pillow", sanitize)
        img_tagger.write_metadata(str(static_image), SAMPLE_TAGS)
        monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", real_image)
        assert lock_held == [False]  # other workers' pyexiv2 calls may proceed during the re-encode
        assert img_tagger.is_already_processed(static_image)

    @pytest.mark.parametrize("ext", ["webp", "png"])
    def test_tagging_keeps_animation(self, tmp_path, ext):
        path = make_animated(tmp_path / f"anim.{ext}", durations=[40, 250, 90], loop=3)
        img_tagger.write_metadata(str(path), SAMPLE_TAGS)
        assert animation_info(path) == {
            "n_frames": 3,
            "durations": [40, 250, 90],
            "loop": 3,
        }
        assert img_tagger.is_already_processed(path)

    @pytest.mark.parametrize("ext", ["webp", "png"])
    def test_auto_heal_keeps_animation(self, tmp_path, monkeypatch, ext):
        path = make_animated(tmp_path / f"anim.{ext}", durations=[40, 250, 90], loop=3)
        real_image = img_tagger.pyexiv2.ImageData
        attempts = []

        def flaky_image(*args, **kwargs):
            attempts.append(args[0])
            if len(attempts) == 1:
                raise RuntimeError("Image data is corrupt")
            return real_image(*args, **kwargs)

        monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", flaky_image)
        img_tagger.write_metadata(str(path), SAMPLE_TAGS)
        monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", real_image)

        assert len(attempts) == 2
        assert animation_info(path) == {
            "n_frames": 3,
            "durations": [40, 250, 90],
            "loop": 3,
        }
        assert img_tagger.is_already_processed(path)
        assert leftover_temp_files(tmp_path) == []


# --- write_gif_tags -------------------------------------------------------


class TestWriteGifTags:
    def test_writes_comment_with_marker(self, gif_image):
        img_tagger.write_gif_tags(str(gif_image), SAMPLE_TAGS)
        assert gif_info(gif_image)["comment"] == f"{', '.join(SAMPLE_TAGS)} {MARKER}"
        assert img_tagger.is_already_processed(gif_image)

    def test_preserves_frames_durations_and_loop(self, tmp_path):
        path = make_gif(tmp_path / "anim.gif", durations=[40, 250, 90, 500], loop=3)
        img_tagger.write_gif_tags(str(path), SAMPLE_TAGS)

        info = gif_info(path)
        assert info["n_frames"] == 4
        assert info["durations"] == [40, 250, 90, 500]
        assert info["loop"] == 3

    def test_play_once_gif_stays_play_once(self, tmp_path):
        path = make_gif(tmp_path / "once.gif", loop=None)
        img_tagger.write_gif_tags(str(path), SAMPLE_TAGS)
        assert gif_info(path)["loop"] is None

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
    def test_keeps_file_permissions(self, gif_image):
        gif_image.chmod(0o644)
        img_tagger.write_gif_tags(str(gif_image), SAMPLE_TAGS)
        assert stat.S_IMODE(gif_image.stat().st_mode) == 0o644

    def test_preserves_frame_content(self, gif_image):
        def frame_pixels(path):
            with Image.open(path) as img:
                out = []
                for i in range(img.n_frames):
                    img.seek(i)
                    out.append(img.convert("RGB").tobytes())
                return out

        before = frame_pixels(gif_image)
        img_tagger.write_gif_tags(str(gif_image), SAMPLE_TAGS)
        assert frame_pixels(gif_image) == before

    def test_single_frame_gif(self, tmp_path):
        path = tmp_path / "still.gif"
        Image.new("RGB", (8, 8), (10, 20, 30)).convert("P").save(path)
        img_tagger.write_gif_tags(str(path), SAMPLE_TAGS)
        assert gif_info(path)["n_frames"] == 1
        assert img_tagger.is_already_processed(path)

    def test_non_ascii_tags(self, gif_image):
        tags = ["café", "kesä", "日本", "naïve", "über", "smörgåsbord"]
        img_tagger.write_gif_tags(str(gif_image), tags)
        assert gif_info(gif_image)["comment"].startswith("café, kesä, 日本")

    def test_no_temp_files_left_behind(self, gif_image):
        img_tagger.write_gif_tags(str(gif_image), SAMPLE_TAGS)
        assert leftover_temp_files(gif_image.parent) == []


def transparent_disposal_gif(path: Path) -> Path:
    """Two transparent frames with disposal 2 (restore to background), as in stickers and reaction GIFs."""
    first = Image.new("RGBA", (2, 2), (0, 0, 0, 0))
    first.putpixel((0, 0), (255, 0, 0, 255))
    second = Image.new("RGBA", (2, 2), (0, 0, 0, 0))
    second.putpixel((1, 1), (0, 0, 255, 255))
    first.save(path, save_all=True, append_images=[second], disposal=2, duration=100, loop=0)
    return path


def rendered_frames(path: Path) -> list[tuple[int, bytes]]:
    with Image.open(path) as img:
        frames = []
        for index in range(img.n_frames):
            img.seek(index)
            frames.append((img.disposal_method, img.convert("RGBA").tobytes()))
        return frames


def gif_comment_block(text: bytes) -> bytes:
    return b"\x21\xfe" + bytes([len(text)]) + text + b"\x00"


class TestGifBlockEditing:
    """GIF comments are edited at the block level; nothing else in the file changes (review finding 2)."""

    def test_disposal_and_transparency_survive_tagging_and_clearing(self, tmp_path):
        path = transparent_disposal_gif(tmp_path / "sticker.gif")
        original, frames = path.read_bytes(), rendered_frames(path)
        img_tagger.write_gif_tags(str(path), SAMPLE_TAGS)
        assert rendered_frames(path) == frames
        assert img_tagger.is_already_processed(path)
        img_tagger.clear_tags(path)
        assert path.read_bytes() == original  # byte for byte, frames and all

    def test_only_comment_blocks_change(self, tmp_path):
        source = make_gif(tmp_path / "a.gif").read_bytes()
        header_end = 13 + 3 * 2 ** ((source[10] & 7) + 1) * bool(source[10] & 0x80)
        # a custom application extension and a comment between the first frame's blocks and the rest
        custom = b"\x21\xff\x0bTESTAPPL1.0\x03abc\x00"
        edited = source[:header_end] + custom + gif_comment_block(b"old caption") + source[header_end:]
        path = tmp_path / "b.gif"
        path.write_bytes(edited)
        img_tagger.write_gif_tags(str(path), SAMPLE_TAGS)
        result = path.read_bytes()
        assert custom in result
        assert b"old caption" not in result
        comment = f"{', '.join(SAMPLE_TAGS)} {MARKER}".encode()
        assert result == source[:header_end] + gif_comment_block(comment) + custom + source[header_end:]

    def test_long_comment_is_split_into_sub_blocks(self, gif_image):
        tags = [f"tag number {i} " + "x" * 40 for i in range(12)]
        img_tagger.write_gif_tags(str(gif_image), tags)
        assert gif_info(gif_image)["comment"] == f"{', '.join(tags)} {MARKER}"
        assert gif_info(gif_image)["durations"] == GIF_DURATIONS

    def test_gif87a_becomes_gif89a_only_when_given_a_comment(self, tmp_path):
        path = tmp_path / "old.gif"
        Image.new("P", (4, 4)).save(path)
        path.write_bytes(b"GIF87a" + path.read_bytes()[6:])
        original = path.read_bytes()
        img_tagger.clear_tags(path)
        assert path.read_bytes() == original
        img_tagger.write_gif_tags(str(path), SAMPLE_TAGS)
        assert path.read_bytes()[:6] == b"GIF89a"
        assert img_tagger.is_already_processed(path)

    def test_missing_trailer_is_added(self, gif_image):
        gif_image.write_bytes(gif_image.read_bytes()[:-1])  # drop the 0x3B trailer
        img_tagger.write_gif_tags(str(gif_image), SAMPLE_TAGS)
        assert gif_image.read_bytes()[-1:] == b"\x3b"
        assert gif_info(gif_image)["n_frames"] == len(GIF_DURATIONS)

    @pytest.mark.parametrize("data", [b"GIF89a\x08\x00\x08\x00\xf7", b"GIF89a" + b"\x00" * 7 + b"\x21"])
    def test_cut_off_header_or_block_is_truncated(self, data):
        # a header announcing a 768-byte color table that isn't there, and a file ending after a block marker
        with pytest.raises(ValueError, match="Truncated GIF"):
            img_tagger._set_gif_comment(data, "")

    def test_truncated_gif_is_refused_unchanged(self, gif_image):
        truncated = gif_image.read_bytes()[:-10]
        gif_image.write_bytes(truncated)
        with pytest.raises(ValueError, match="Truncated GIF"):
            img_tagger._set_gif_comment(truncated, "x")
        img_tagger.clear_tags(gif_image)
        assert gif_image.read_bytes() == truncated
        assert leftover_temp_files(gif_image.parent) == []


# --- tag_image (format router) --------------------------------------------


class TestTagImage:
    def test_routes_static_images_to_write_metadata(self, static_image):
        img_tagger.tag_image(str(static_image), SAMPLE_TAGS)
        _, xmp = read_metadata(static_image)
        assert xmp["Xmp.dc.subject"] == SAMPLE_TAGS

    def test_routes_gif_to_write_gif_tags(self, gif_image):
        img_tagger.tag_image(str(gif_image), SAMPLE_TAGS)
        assert MARKER in gif_info(gif_image)["comment"]
        assert gif_info(gif_image)["durations"] == GIF_DURATIONS

    def test_uses_detected_format_over_extension(self, tmp_path):
        # A PNG named .gif must be written with pyexiv2, not the GIF writer.
        path = tmp_path / "png_in_disguise.gif"
        Image.new("RGB", (4, 4)).save(path, format="PNG")
        img_tagger.tag_image(str(path), SAMPLE_TAGS)
        _, xmp = read_metadata(path)
        assert xmp["Xmp.dc.subject"] == SAMPLE_TAGS
        # ...and found again by the skip check, which must not look for a GIF comment
        assert img_tagger.is_already_processed(path)

    def test_invalid_file_raises(self, tmp_path):
        bogus = tmp_path / "bogus.png"
        bogus.write_bytes(b"nope")
        with pytest.raises(RuntimeError, match="Could not determine format"):
            img_tagger.tag_image(str(bogus), SAMPLE_TAGS)

    def test_unsupported_format_raises(self, tmp_path):
        bmp = tmp_path / "image.bmp"
        Image.new("RGB", (4, 4)).save(bmp, format="BMP")
        with pytest.raises(RuntimeError, match="Unsupported file format: BMP"):
            img_tagger.tag_image(str(bmp), SAMPLE_TAGS)

    def test_writer_errors_are_wrapped(self, static_image, monkeypatch):
        def boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(img_tagger, "write_metadata", boom)
        with pytest.raises(RuntimeError, match=r"Tagging failed for .*disk full"):
            img_tagger.tag_image(str(static_image), SAMPLE_TAGS)


# --- is_already_processed -------------------------------------------------


class TestIsAlreadyProcessed:
    def test_fresh_images_are_not_processed(self, static_image, gif_image):
        assert not img_tagger.is_already_processed(static_image)
        assert not img_tagger.is_already_processed(gif_image)

    def test_gif_with_unrelated_comment(self, tmp_path):
        path = make_gif(tmp_path / "c.gif", comment="made with GIMP")
        assert not img_tagger.is_already_processed(path)

    def test_gif_with_marker_comment(self, tmp_path):
        path = make_gif(tmp_path / "c.gif", comment=f"a, b {MARKER}")
        assert img_tagger.is_already_processed(path)

    def test_marker_only_in_xmp_description(self, tmp_path):
        path = make_image(tmp_path / "x.jpg")
        modify_xmp(path, {"Xmp.dc.description": f"tagged elsewhere {MARKER}"})
        assert img_tagger.is_already_processed(path)

    def test_marker_only_in_png_text_chunk_uses_pillow_fallback(self, tmp_path):
        from PIL import PngImagePlugin

        path = tmp_path / "text.png"
        info = PngImagePlugin.PngInfo()
        info.add_text("Comment", f"tags {MARKER}")
        Image.new("RGB", (4, 4)).save(path, pnginfo=info)
        assert img_tagger.is_already_processed(path)

    def test_pillow_fallback_used_when_pyexiv2_cannot_open(self, tmp_path, monkeypatch, capsys):
        from PIL import PngImagePlugin

        path = tmp_path / "text.png"
        info = PngImagePlugin.PngInfo()
        info.add_text("Comment", f"tags {MARKER}")
        Image.new("RGB", (4, 4)).save(path, pnginfo=info)

        def broken(*args, **kwargs):
            raise RuntimeError("pyexiv2 exploded")

        monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", broken)
        assert img_tagger.is_already_processed(path)
        assert (
            "Warning: pyexiv2 could not read the metadata of text.png (pyexiv2 exploded); "
            "checking it with Pillow instead"
        ) in capsys.readouterr().out

    def test_xmp_still_checked_when_exif_read_fails(self, tmp_path, monkeypatch, capsys):
        path = make_image(tmp_path / "x.jpg")
        modify_xmp(path, {"Xmp.dc.description": f"tagged elsewhere {MARKER}"})

        def broken_read_exif(self, *args, **kwargs):
            raise RuntimeError("corrupt EXIF")

        monkeypatch.setattr(pyexiv2.Image, "read_exif", broken_read_exif)
        assert img_tagger.is_already_processed(path)
        assert "Warning: Could not read the EXIF metadata of x.jpg (corrupt EXIF)" in capsys.readouterr().out

    @pytest.mark.parametrize(("name", "what"), [("bogus.jpg", "metadata"), ("bogus.gif", "GIF comment")])
    def test_unreadable_file_is_not_processed(self, tmp_path, capsys, name, what):
        bogus = tmp_path / name
        bogus.write_bytes(b"garbage")
        assert not img_tagger.is_already_processed(bogus)
        out = capsys.readouterr().out
        assert f"Warning: Could not read the {what} of {name}" in out
        assert "treating it as not yet tagged" in out

    def test_unknown_extension_is_not_processed(self, tmp_path):
        path = tmp_path / "file.bmp"
        Image.new("RGB", (4, 4)).save(path, format="BMP")
        assert not img_tagger.is_already_processed(path)


# --- robust_replace -------------------------------------------------------


class TestRobustReplace:
    @pytest.fixture(autouse=True)
    def _no_sleep(self, monkeypatch):
        monkeypatch.setattr(img_tagger.time, "sleep", lambda s: None)

    def test_replaces_file(self, tmp_path):
        src, dst = tmp_path / "src", tmp_path / "dst"
        src.write_text("new")
        dst.write_text("old")
        img_tagger.robust_replace(src, dst)
        assert dst.read_text() == "new"
        assert not src.exists()

    def test_retries_transient_errors(self, tmp_path, monkeypatch):
        src, dst = tmp_path / "src", tmp_path / "dst"
        src.write_text("new")
        real_replace = Path.replace
        calls = []

        def flaky_replace(self, target):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("file is locked")
            return real_replace(self, target)

        monkeypatch.setattr(Path, "replace", flaky_replace)
        img_tagger.robust_replace(src, dst)
        assert len(calls) == 3
        assert dst.read_text() == "new"

    def test_gives_up_after_ten_attempts(self, tmp_path, monkeypatch):
        calls = []

        def always_locked(self, target):
            calls.append(1)
            raise PermissionError("file is locked")

        monkeypatch.setattr(Path, "replace", always_locked)
        sleeps = []
        monkeypatch.setattr(img_tagger.time, "sleep", sleeps.append)
        with pytest.raises(OSError, match="after retries: file is locked") as error:
            img_tagger.robust_replace(tmp_path / "a", tmp_path / "b")
        assert len(calls) == 10
        assert len(sleeps) == 9  # no pointless wait after the last attempt
        assert f"Failed to replace {tmp_path / 'b'} with {tmp_path / 'a'}" in str(error.value)
        assert isinstance(error.value.__cause__, PermissionError)


@pytest.mark.parametrize("edit", ["tag", "clear"])
def test_temporary_is_written_once_outside_the_metadata_lock(tmp_path, monkeypatch, edit):
    # Disk writes under metadata_lock would serialize every worker on slow drives
    writes = []
    real_temp_file_object = img_tagger._temp_file_object

    class Recording:
        def __init__(self, file):
            self._file = file

        def write(self, data):
            writes.append(img_tagger.metadata_lock.locked())
            return self._file.write(data)

        def __getattr__(self, name):
            return getattr(self._file, name)

        def __enter__(self):
            self._file.__enter__()
            return self

        def __exit__(self, *exc):
            return self._file.__exit__(*exc)

    monkeypatch.setattr(img_tagger, "_temp_file_object", lambda *args: Recording(real_temp_file_object(*args)))
    path = make_image(tmp_path / "a.jpg")
    if edit == "tag":
        img_tagger.tag_image(str(path), SAMPLE_TAGS)
    else:
        img_tagger.clear_tags(path)
    assert writes == [False]
