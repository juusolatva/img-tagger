"""Tests for img_tagger.clear_tags() (--clear): tags written by img_tagger must be removable again."""

import stat
import sys
from pathlib import Path

import pytest
from conftest import (
    SAMPLE_TAGS,
    animation_info,
    gif_info,
    leftover_temp_files,
    make_animated,
    make_gif,
    make_image,
    read_metadata,
)
from PIL import Image

import img_tagger


def tag(path: Path) -> Path:
    img_tagger.tag_image(str(path), SAMPLE_TAGS)
    assert img_tagger.is_already_processed(path)
    return path


@pytest.mark.parametrize("ext", ["jpg", "jpeg", "png", "webp"])
def test_clears_static_image_tags(tmp_path, ext):
    path = tag(make_image(tmp_path / f"a.{ext}"))

    img_tagger.clear_tags(path)

    exif, xmp = read_metadata(path)
    assert "Exif.Photo.UserComment" not in exif
    assert "Xmp.dc.subject" not in xmp
    assert not img_tagger.is_already_processed(path)
    assert leftover_temp_files(tmp_path) == []


def test_clears_gif_comment_and_preserves_animation(tmp_path):
    path = tag(make_gif(tmp_path / "a.gif", durations=[40, 250, 90], loop=2))

    img_tagger.clear_tags(path)

    info = gif_info(path)
    assert not info["comment"]
    assert info["n_frames"] == 3
    assert info["durations"] == [40, 250, 90]
    assert info["loop"] == 2
    assert not img_tagger.is_already_processed(path)
    assert leftover_temp_files(tmp_path) == []


def test_play_once_gif_stays_play_once(tmp_path):
    path = tag(make_gif(tmp_path / "once.gif", loop=None))
    img_tagger.clear_tags(path)
    assert gif_info(path)["loop"] is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_gif_keeps_file_permissions(tmp_path):
    path = tag(make_gif(tmp_path / "a.gif"))
    path.chmod(0o644)
    img_tagger.clear_tags(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


@pytest.mark.parametrize("ext", ["jpg", "png", "webp"])
def test_non_ascii_directory(tmp_path, ext):
    folder = tmp_path / "kesä_日本"
    folder.mkdir()
    path = tag(make_image(folder / f"a.{ext}"))

    img_tagger.clear_tags(path)

    assert not img_tagger.is_already_processed(path)
    assert leftover_temp_files(folder) == []


@pytest.mark.parametrize("fmt", ["PNG", "JPEG"])
def test_uses_detected_format_over_extension(tmp_path, fmt):
    # Cleared the way it was tagged (pyexiv2), not re-saved as a real GIF
    path = tmp_path / "in_disguise.gif"
    Image.new("RGB", (4, 4)).save(path, format=fmt)
    tag(path)

    img_tagger.clear_tags(path)

    assert not img_tagger.is_already_processed(path)
    with Image.open(path) as img:
        assert img.format == fmt


def test_clear_preserves_pixels(tmp_path):
    path = tag(make_image(tmp_path / "a.png"))
    with Image.open(path) as img:
        before = img.tobytes()
    img_tagger.clear_tags(path)
    with Image.open(path) as img:
        assert img.tobytes() == before


def test_tag_clear_tag_cycle(tmp_path):
    path = tag(make_image(tmp_path / "a.jpg"))
    img_tagger.clear_tags(path)
    tag(path)


def test_ignores_unsupported_extension(tmp_path):
    path = tmp_path / "a.bmp"
    Image.new("RGB", (4, 4)).save(path, format="BMP")
    original = path.read_bytes()
    img_tagger.clear_tags(path)
    assert path.read_bytes() == original


def test_failure_is_reported_and_cleans_up(tmp_path, capsys):
    bogus = tmp_path / "bogus.gif"
    bogus.write_bytes(b"not a gif")

    img_tagger.clear_tags(bogus)  # must not raise

    assert "Failed to clear bogus.gif" in capsys.readouterr().out
    assert bogus.read_bytes() == b"not a gif"
    assert leftover_temp_files(tmp_path) == []


@pytest.mark.parametrize("error", ["Invalid IFD structure", "Image data is corrupt"])
def test_auto_heals_corrupt_metadata_via_pillow(tmp_path, monkeypatch, capsys, error):
    path = make_image(tmp_path / "a.jpg")

    def corrupt(*args, **kwargs):
        raise RuntimeError(error)

    monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", corrupt)
    img_tagger.clear_tags(path)

    out = capsys.readouterr().out
    assert "Repaired and cleared (Pillow)" in out
    assert "Warning: Corrupted metadata in a.jpg" in out  # the re-encode is lossy, so it is shown
    with Image.open(path) as img:
        assert img.format == "JPEG"
    assert leftover_temp_files(tmp_path) == []


@pytest.mark.parametrize("ext", ["webp", "png"])
def test_clearing_keeps_animation(tmp_path, ext):
    path = tag(make_animated(tmp_path / f"anim.{ext}", durations=[40, 250, 90], loop=3))
    img_tagger.clear_tags(path)
    assert animation_info(path) == {
        "n_frames": 3,
        "durations": [40, 250, 90],
        "loop": 3,
    }
    assert not img_tagger.is_already_processed(path)


@pytest.mark.parametrize("ext", ["webp", "png"])
def test_auto_heal_keeps_animation(tmp_path, monkeypatch, capsys, ext):
    path = make_animated(tmp_path / f"anim.{ext}", durations=[40, 250, 90], loop=3)

    def corrupt(*args, **kwargs):
        raise RuntimeError("Image data is corrupt")

    monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", corrupt)
    img_tagger.clear_tags(path)

    assert "Repaired and cleared (Pillow)" in capsys.readouterr().out
    assert animation_info(path) == {
        "n_frames": 3,
        "durations": [40, 250, 90],
        "loop": 3,
    }
    assert leftover_temp_files(tmp_path) == []


def test_unrelated_pyexiv2_error_leaves_file_untouched(tmp_path, monkeypatch, capsys):
    path = tag(make_image(tmp_path / "a.png"))
    original = path.read_bytes()

    def broken(*args, **kwargs):
        raise RuntimeError("something else")

    monkeypatch.setattr(img_tagger.pyexiv2, "ImageData", broken)
    img_tagger.clear_tags(path)

    assert "Failed to clear a.png" in capsys.readouterr().out
    assert path.read_bytes() == original
    assert leftover_temp_files(tmp_path) == []


def test_unsupported_format_is_refused_unchanged(tmp_path, capsys):
    path = tmp_path / "really_a_bmp.jpg"
    Image.new("RGB", (4, 4)).save(path, format="BMP")
    original = path.read_bytes()
    img_tagger.clear_tags(path)
    assert "Unsupported file format: BMP" in capsys.readouterr().out
    assert path.read_bytes() == original
    assert leftover_temp_files(tmp_path) == []


def test_unreadable_image_is_refused_unchanged(tmp_path, capsys):
    path = tmp_path / "bogus.png"
    path.write_bytes(b"not an image")
    img_tagger.clear_tags(path)
    assert "Failed to clear bogus.png: Unreadable image" in capsys.readouterr().out
    assert path.read_bytes() == b"not an image"


def test_parallel_results_are_written_whole_lines(tmp_path, capsys):
    # print() writes text and newline separately, so parallel workers could share a line;
    # tqdm.write() keeps them together. Runs the real writer with 4 workers.
    names = [f"img{i:02}.png" for i in range(40)]
    for name in names:
        make_image(tmp_path / name)
    img_tagger.clear_directory(str(tmp_path), max_workers=4)
    lines = capsys.readouterr().out.splitlines()
    results = [line for line in lines if line.startswith("  ")]
    assert sorted(results) == sorted(f"  Cleared metadata (pyexiv2) for: {name}" for name in names)
    assert lines[-1] == "Done: 40 cleared, 0 failed."
