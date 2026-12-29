"""Regression tests for image disclosure and redirected temporary-file writes."""

import io
import os
import stat
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import (
    SAMPLE_TAGS,
    FakeOpenAIClient,
    leftover_temp_files,
    make_animated,
    make_gif,
    make_image,
    make_job,
    sent_image,
)

import img_tagger

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows handles, junctions and DACLs")


def link_or_skip(link: Path, target: Path) -> None:
    """Create a test link where the platform permits it (a junction for Windows folders)."""
    try:
        if os.name == "nt" and target.is_dir():
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as error:
        pytest.skip(f"Symlink creation unavailable: {error}")


@pytest.mark.parametrize("extension", ["jpg", "png", "webp", "gif"])
@pytest.mark.parametrize("parent_link", [False, True])
def test_link_sources_never_reach_backend_or_writers(tmp_path, extension, parent_link, capsys):
    private = tmp_path / "private"
    private.mkdir()
    target = private / f"secret.{extension}"
    (make_gif if extension == "gif" else make_image)(target)
    original = target.read_bytes()
    if parent_link:
        link_or_skip(tmp_path / "linked", private)
        candidate = tmp_path / "linked" / target.name
    else:
        candidate = tmp_path / f"linked.{extension}"
        link_or_skip(candidate, target)

    job = make_job()
    result = img_tagger.process_single_image(candidate, job)
    assert result[0] == "FAILED"
    with pytest.raises(OSError):
        img_tagger.get_tags(job, candidate)
    assert job.client.calls == []

    for writer in [img_tagger.tag_image, img_tagger.write_metadata, img_tagger.write_gif_tags]:
        with pytest.raises((OSError, RuntimeError)):
            writer(str(candidate), SAMPLE_TAGS)
    img_tagger.clear_tags(candidate)
    assert "Failed to clear" in capsys.readouterr().out
    assert target.read_bytes() == original
    assert list(tmp_path.rglob("*.tmp")) == []


def test_discovery_ignores_leaf_links_and_rejects_linked_root(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    image = make_image(real / "a.png")
    link_or_skip(real / "linked.png", image)
    assert list(img_tagger._find_images(str(real), False)) == [image]
    link_or_skip(tmp_path / "linked-root", real)
    with pytest.raises(OSError):
        img_tagger._find_images(str(tmp_path / "linked-root"), True)


def substitute_temporary_with_link(tmp_path: Path, monkeypatch, extension: str) -> tuple[Path, bytes, Path]:
    """
    An image whose edit finds its temporary replaced by a link to an unrelated sentinel file;
    returns (image, its original bytes, sentinel).
    """
    image = tmp_path / f"a.{extension}"
    (make_gif if extension == "gif" else make_image)(image)
    sentinel = tmp_path / "unrelated.txt"
    sentinel.write_bytes(b"must remain untouched")
    sentinel.chmod(0o640)
    real_create = img_tagger._create_image_temp

    def substituted(*args, **kwargs):
        fd, name = real_create(*args, **kwargs)
        Path(name).unlink()
        Path(name).symlink_to(sentinel)
        return fd, name

    monkeypatch.setattr(img_tagger, "_create_image_temp", substituted)
    return image, image.read_bytes(), sentinel


def assert_nothing_written(image: Path, original: bytes, sentinel: Path) -> None:
    assert sentinel.read_bytes() == b"must remain untouched"
    assert stat.S_IMODE(sentinel.stat().st_mode) == 0o640
    assert image.read_bytes() == original
    assert list(image.parent.glob("*.tmp")) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX allows unlinking an open file")
@pytest.mark.parametrize("extension", ["jpg", "png", "webp", "gif"])
def test_substituted_temporary_never_receives_tags(tmp_path, monkeypatch, extension):
    image, original, sentinel = substitute_temporary_with_link(tmp_path, monkeypatch, extension)
    with pytest.raises(RuntimeError, match="File changed"):
        img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert_nothing_written(image, original, sentinel)


@pytest.mark.skipif(os.name == "nt", reason="POSIX allows unlinking an open file")
@pytest.mark.parametrize("extension", ["jpg", "png", "webp", "gif"])
def test_substituted_temporary_never_receives_cleared_image(tmp_path, monkeypatch, extension, capsys):
    image, original, sentinel = substitute_temporary_with_link(tmp_path, monkeypatch, extension)
    img_tagger.clear_tags(image)
    assert "Failed to clear" in capsys.readouterr().out
    assert_nothing_written(image, original, sentinel)


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions and FIFOs")
def test_rejects_shared_directory_and_nonregular_input(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    image = make_image(shared / "a.png")
    shared.chmod(0o777)
    try:
        with pytest.raises(img_tagger._UnsafeImagePath, match="writable"):
            img_tagger._read_image_bytes(image)
    finally:
        shared.chmod(0o700)
    fifo = tmp_path / "pipe.png"
    os.mkfifo(fifo)
    with pytest.raises(img_tagger._UnsafeImagePath, match="regular"):
        img_tagger._read_image_bytes(fifo)


def test_server_receives_snapshot_even_if_path_changes_during_request(tmp_path):
    image = make_image(tmp_path / "a.png")
    expected = image.read_bytes()
    private = make_image(tmp_path / "private.png", color=(1, 2, 3))

    class ReplacingClient(FakeOpenAIClient):
        def _create(self, model, messages):
            image.unlink()
            link_or_skip(image, private)
            return super()._create(model, messages)

    client = ReplacingClient()
    img_tagger.get_tags(make_job(client, max_megapixels=0), image)
    assert sent_image(client) == ("image/png", expected)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux POSIX ACL extended attributes")
@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize("extension", ["png", "gif"])
def test_preserves_acl_instead_of_granting_acl_mask_to_owning_group(tmp_path, clear, extension):
    image = tmp_path / f"acl.{extension}"
    (make_gif if extension == "gif" else make_image)(image)
    entries = [(1, 6, 0xFFFFFFFF), (2, 6, os.geteuid()), (4, 0, 0xFFFFFFFF), (16, 6, 0xFFFFFFFF), (32, 4, 0xFFFFFFFF)]
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    try:
        os.setxattr(image, "system.posix_acl_access", acl)
    except OSError as error:
        pytest.skip(f"ACLs unavailable on test filesystem: {error}")
    before = os.getxattr(image, "system.posix_acl_access")
    if clear:
        img_tagger.clear_tags(image)
    else:
        img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert os.getxattr(image, "system.posix_acl_access") == before
    assert stat.S_IMODE(image.stat().st_mode) == 0o664


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor-relative operations")
def test_parent_rename_does_not_redirect_temporary_creation_or_commit(tmp_path, monkeypatch):
    folder = tmp_path / "images"
    folder.mkdir()
    image = make_image(folder / "a.png")
    moved = tmp_path / "moved"
    real_create = img_tagger._create_image_temp

    def rename_parent(directory, *args):
        folder.rename(moved)
        folder.mkdir()
        (folder / image.name).write_bytes(b"unrelated replacement directory")
        return real_create(directory, *args)

    monkeypatch.setattr(img_tagger, "_create_image_temp", rename_parent)
    img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert image.read_bytes() == b"unrelated replacement directory"
    assert img_tagger.is_already_processed(moved / image.name)
    assert list(tmp_path.rglob("*.tmp")) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX no-follow leaf open")
def test_leaf_substitution_between_parent_open_and_read_is_rejected(tmp_path, monkeypatch):
    image = make_image(tmp_path / "a.png")
    private = make_image(tmp_path / "private.png")
    real_open = os.open

    def substitute(path, flags, *args, **kwargs):
        if path == image.name:
            image.unlink()
            image.symlink_to(private)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", substitute)
    job = make_job()
    with pytest.raises(OSError):
        img_tagger.get_tags(job, image)
    assert job.client.calls == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX UID ownership checks")
def test_unmapped_owner_is_not_trusted_as_namespace_root_owner():
    unknown_uid = max(os.geteuid(), 65534) + 1
    info = SimpleNamespace(st_uid=unknown_uid, st_mode=stat.S_IFDIR | 0o755)
    with pytest.raises(img_tagger._UnsafeImagePath, match="belong"):
        img_tagger._check_directory(info)


@windows_only
def test_windows_leaf_reparse_point_is_rejected(tmp_path, monkeypatch):
    image = make_image(tmp_path / "a.png")
    real_fstat = os.fstat

    class Reparse:
        def __init__(self, info):
            self.info = info

        st_file_attributes = 0x400

        def __getattr__(self, name):
            return getattr(self.info, name)

    def reparse(fd):
        info = real_fstat(fd)
        return Reparse(info) if stat.S_ISREG(info.st_mode) else info  # folders are checked separately

    monkeypatch.setattr(img_tagger.os, "fstat", reparse)
    with pytest.raises(img_tagger._UnsafeImagePath, match="regular"):
        img_tagger._read_image_bytes(image)


@windows_only
def test_windows_ancestors_and_temporary_are_locked_during_edit(tmp_path, monkeypatch):
    outer = tmp_path / "outer"
    folder = outer / "images"
    folder.mkdir(parents=True)
    image = make_image(folder / "a.png")
    real_create = img_tagger._create_image_temp
    attempts = []

    def swap_attempts(directory, *args):
        fd, temporary = real_create(directory, *args)
        for ancestor in (folder, outer):
            with pytest.raises(PermissionError):
                ancestor.rename(tmp_path / "moved")
            attempts.append(ancestor)
        with pytest.raises(PermissionError):
            temporary.read_bytes()
        return fd, temporary

    monkeypatch.setattr(img_tagger, "_create_image_temp", swap_attempts)
    img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert attempts == [folder, outer]
    assert img_tagger.is_already_processed(image)
    outer.rename(tmp_path / "moved")  # the pins are released afterwards


def windows_dacl(path: Path):
    fd = os.open(path, os.O_RDONLY)
    try:
        return img_tagger._windows_dacl(img_tagger._windows_security(fd))
    finally:
        os.close(fd)


def icacls(path: Path, *args: str) -> None:
    subprocess.run(["icacls", str(path), *args], check=True, capture_output=True)


@windows_only
@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize("extension", ["png", "gif"])
@pytest.mark.parametrize("protected", [False, True])
def test_windows_preserves_restrictive_dacl(tmp_path, clear, extension, protected):
    image = tmp_path / f"acl.{extension}"
    (make_gif if extension == "gif" else make_image)(image)
    if protected:
        icacls(image, "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:F", "*S-1-5-18:F")
    else:
        icacls(image, "/deny", "*S-1-5-32-546:R")  # explicit Guests deny on top of the inherited entries
    before = windows_dacl(image)
    if clear:
        img_tagger.clear_tags(image)
    else:
        img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert windows_dacl(image) == before
    assert list(tmp_path.glob("*.tmp")) == []


@windows_only
def test_windows_dacl_mismatch_fails_closed(tmp_path, monkeypatch):
    image = make_image(tmp_path / "a.png")
    original = image.read_bytes()
    real_dacl = img_tagger._windows_dacl
    calls = []

    def differing(security):
        calls.append(1)
        entries, protected = real_dacl(security)
        return (entries, not protected) if len(calls) == 1 else (entries, protected)

    monkeypatch.setattr(img_tagger, "_windows_dacl", differing)
    with pytest.raises(RuntimeError, match="permissions"):
        img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert image.read_bytes() == original
    assert list(tmp_path.glob("*.tmp")) == []


@windows_only
@pytest.mark.parametrize("clear", [False, True])
def test_windows_read_only_image_is_replaced_and_stays_read_only(tmp_path, clear):
    image = make_image(tmp_path / "a.jpg")
    image.chmod(stat.S_IREAD)
    try:
        if clear:
            img_tagger.tag_image(str(image), SAMPLE_TAGS)
            img_tagger.clear_tags(image)
            assert not img_tagger.is_already_processed(image)
        else:
            img_tagger.tag_image(str(image), SAMPLE_TAGS)
            assert img_tagger.is_already_processed(image)
        assert not os.access(image, os.W_OK)
        assert list(tmp_path.glob("*.tmp")) == []
    finally:
        image.chmod(stat.S_IREAD | stat.S_IWRITE)


@windows_only
def test_windows_failed_commit_discards_read_only_temporary(tmp_path, monkeypatch):
    image = make_image(tmp_path / "a.jpg")
    image.chmod(stat.S_IREAD)
    original = image.read_bytes()

    def changed(path, parent_fd, expected):
        raise img_tagger._UnsafeImagePath("File changed during processing")

    monkeypatch.setattr(img_tagger, "_check_replacement", changed)
    try:
        with pytest.raises(RuntimeError, match="File changed"):
            img_tagger.tag_image(str(image), SAMPLE_TAGS)
        assert image.read_bytes() == original
        assert list(tmp_path.glob("*.tmp")) == []
    finally:
        image.chmod(stat.S_IREAD | stat.S_IWRITE)


@windows_only
def test_windows_rename_falls_back_without_rename_info_ex(tmp_path, monkeypatch):
    import ctypes

    image = make_image(tmp_path / "a.png")
    real = img_tagger._kernel32
    classes = []

    class NoRenameEx:
        def __getattr__(self, name):
            return getattr(real, name)

        def SetFileInformationByHandle(self, handle, info_class, info, size):
            classes.append(info_class)
            if info_class == img_tagger._Win.FILE_RENAME_INFO_EX:
                ctypes.set_last_error(87)  # ERROR_INVALID_PARAMETER, as on filesystems without it
                return 0
            return real.SetFileInformationByHandle(handle, info_class, info, size)

    monkeypatch.setattr(img_tagger, "_kernel32", NoRenameEx())
    img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert classes == [img_tagger._Win.FILE_RENAME_INFO_EX, img_tagger._Win.FILE_RENAME_INFO]
    assert img_tagger.is_already_processed(image)


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="Linux execute-only directory handles")
def test_direct_reads_allow_execute_only_ancestors(tmp_path):
    ancestor = tmp_path / "execute-only"
    ancestor.mkdir()
    folder = ancestor / "images"
    folder.mkdir()
    image = make_image(folder / "a.png")
    ancestor.chmod(0o111)
    try:
        assert img_tagger.get_image_format(image) == "PNG"
    finally:
        ancestor.chmod(0o700)


@windows_only
def test_windows_interrupt_after_rename_keeps_committed_image(tmp_path, monkeypatch):
    image = make_image(tmp_path / "a.png")
    real_rename = img_tagger._rename_windows_handle

    def rename_then_interrupt(fd, target):
        real_rename(fd, target)
        raise KeyboardInterrupt  # Ctrl+C landing right after the rename completed

    monkeypatch.setattr(img_tagger, "_rename_windows_handle", rename_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        img_tagger.write_metadata(str(image), SAMPLE_TAGS)
    assert img_tagger.is_already_processed(image)
    assert list(tmp_path.glob("*.tmp")) == []


@windows_only
def test_windows_non_bmp_path_is_renamed_exactly(tmp_path):
    folder = tmp_path / "Trip \U0001f600\U0001f30d"
    folder.mkdir()
    image = make_image(folder / "a\U0001f600.jpg")
    img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert img_tagger.is_already_processed(image)
    assert sorted(p.name for p in folder.iterdir()) == [image.name]


def deny_folder_rights(monkeypatch, folder: Path, denied: set[int]) -> list[int]:
    """Make _win_open() refuse the given access rights on folder; returns the rights it granted there."""
    real_open = img_tagger._win_open
    granted = []

    def restricted(path, access, *args, **kwargs):
        if path == folder and any(access & right for right in denied):
            raise PermissionError(13, "Access is denied", str(path))
        if path == folder:
            granted.append(access)
        return real_open(path, access, *args, **kwargs)

    monkeypatch.setattr(img_tagger, "_win_open", restricted)
    return granted


@windows_only
def test_windows_folder_without_traverse_right_still_works(tmp_path, monkeypatch):
    folder = tmp_path / "list-only"
    folder.mkdir()
    image = make_image(folder / "a.png")
    granted = deny_folder_rights(monkeypatch, folder, {0x20})
    img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert img_tagger.is_already_processed(image)
    assert set(granted) == {img_tagger._Win.FILE_READ_ATTRIBUTES | img_tagger._Win.FILE_LIST_DIRECTORY}


@windows_only
@pytest.mark.parametrize("clear", [False, True])
def test_windows_folder_that_cannot_be_pinned_is_refused(tmp_path, monkeypatch, capsys, clear):
    # Neither traverse nor list: an attribute-only handle wouldn't stop a rename + junction swap
    folder = tmp_path / "attributes-only"
    folder.mkdir()
    image = make_image(folder / "a.png")
    before = image.read_bytes()
    deny_folder_rights(monkeypatch, folder, {0x20, 0x01})
    if clear:
        img_tagger.clear_tags(image)
        assert "grants neither traverse nor list access" in capsys.readouterr().out
    else:
        status, _, message, _ = img_tagger.process_single_image(image, make_job())
        assert status == "FAILED"
        assert "grants neither traverse nor list access" in message
    monkeypatch.undo()
    assert image.read_bytes() == before
    assert [p.name for p in folder.iterdir()] == ["a.png"]


@windows_only
def test_windows_volume_without_acls_skips_dacl_handling(tmp_path, monkeypatch):
    image = make_image(tmp_path / "a.png")

    def no_security(fd):
        raise AssertionError("DACL must not be read on a volume without ACLs")

    monkeypatch.setattr(img_tagger, "_windows_persistent_acls", lambda fd: False)
    monkeypatch.setattr(img_tagger, "_windows_security", no_security)
    img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert img_tagger.is_already_processed(image)


@pytest.mark.parametrize("change", ["mtime", "size"])
def test_edit_by_another_program_during_the_write_is_not_overwritten(tmp_path, change):
    """Each _same_version() check on its own: same size with a new mtime, or a new size with the old mtime."""
    image = make_image(tmp_path / "a.png")
    before = image.stat()
    original = image.read_bytes()
    newer = bytes(reversed(original)) if change == "mtime" else original + b"appended"
    # set explicitly, so a coarse filesystem timestamp can't hide the change or leak one into the size case
    mtime_ns = before.st_mtime_ns + 1_000_000_000 if change == "mtime" else before.st_mtime_ns

    def edit_while_another_program_writes():
        with img_tagger._image_edit(image) as (source, output):
            output.write(source)
            image.write_bytes(newer)  # same file, before the commit
            os.utime(image, ns=(before.st_atime_ns, mtime_ns))

    with pytest.raises(img_tagger._UnsafeImagePath, match="changed during processing"):
        edit_while_another_program_writes()
    assert image.read_bytes() == newer
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


class TestDiscoveredIdentity:
    """A file swapped in at a discovered path (e.g. by renaming folders above it) is refused (audit finding 4)."""

    @staticmethod
    def swap_in_other_collection(tmp_path: Path) -> tuple[dict, Path]:
        collection = tmp_path / "mine"
        collection.mkdir()
        image = make_image(collection / "a.png")
        found = img_tagger._find_images(str(collection), False)
        other = tmp_path / "other"
        other.mkdir()
        make_image(other / "a.png", color=(0, 0, 255))
        collection.rename(tmp_path / "moved")
        other.rename(collection)
        return found, image

    def test_tagging_never_sends_or_edits_the_substitute(self, tmp_path):
        found, image = self.swap_in_other_collection(tmp_path)
        client = FakeOpenAIClient()
        status, _, message, _ = img_tagger.process_single_image(image, make_job(client), found=found[image])
        assert (status, message) == ("FAILED", "Could not read image: File changed since it was found: a.png")
        assert client.calls == []
        assert not img_tagger.is_already_processed(image)

    def test_clearing_never_edits_the_substitute(self, tmp_path, capsys):
        found, image = self.swap_in_other_collection(tmp_path)
        img_tagger.tag_image(str(image), SAMPLE_TAGS)  # the substitute carries tags
        before = image.read_bytes()
        img_tagger.clear_tags(image, found[image])
        assert "File changed since it was found: a.png" in capsys.readouterr().out
        assert image.read_bytes() == before

    def test_discovery_records_each_files_own_identity(self, tmp_path):
        image = make_image(tmp_path / "a.png")
        assert os.path.samestat(img_tagger._find_images(str(tmp_path), False)[image], image.lstat())


class TestSizeLimits:
    def test_oversized_file_is_refused_before_reading(self, tmp_path, monkeypatch):
        image = make_image(tmp_path / "a.png")
        monkeypatch.setattr(img_tagger, "MAX_IMAGE_BYTES", image.stat().st_size - 1)
        with pytest.raises(OSError, match="Image is larger than"):
            img_tagger._read_image_snapshot(image)
        status, _, message, _ = img_tagger.process_single_image(image, make_job())
        assert status == "FAILED"
        assert "Image is larger than" in message

    def test_file_at_the_limit_is_read(self, tmp_path, monkeypatch):
        image = make_image(tmp_path / "a.png")
        monkeypatch.setattr(img_tagger, "MAX_IMAGE_BYTES", image.stat().st_size)
        assert img_tagger._read_image_bytes(image) == image.read_bytes()

    def test_file_growing_during_the_read_is_bounded(self, tmp_path, monkeypatch):
        image = make_image(tmp_path / "a.png")
        size = image.stat().st_size
        monkeypatch.setattr(img_tagger, "MAX_IMAGE_BYTES", size + 10)
        real_fstat = os.fstat

        def stale_size(fd):  # the size check saw the file before it grew
            info = real_fstat(fd)
            fields = list(info)
            fields[6] = min(info.st_size, size)  # st_size
            # the dict keeps the fields beyond the tuple, e.g. Windows' st_file_attributes
            visible = {"st_mode", "st_ino", "st_dev", "st_nlink", "st_uid", "st_gid", "st_size"}
            extra = {name: getattr(info, name) for name in dir(info) if name.startswith("st_") and name not in visible}
            return os.stat_result(fields, extra)

        with image.open("ab") as grow:
            grow.write(b"\0" * 100)
        monkeypatch.setattr(img_tagger.os, "fstat", stale_size)
        with pytest.raises(OSError, match="Image is larger than"):
            img_tagger._read_image_snapshot(image)

    def test_huge_animation_is_not_decoded_for_repair(self, tmp_path, monkeypatch):
        path = make_animated(tmp_path / "anim.webp")
        monkeypatch.setattr(img_tagger, "MAX_DECODE_PIXELS", 10)
        source, output = path.read_bytes(), io.BytesIO()
        with pytest.raises(ValueError, match="too large to repair"):
            img_tagger._sanitize_with_pillow(source, output)
        assert output.getvalue() == b""  # refused before anything was decoded or written


def test_temporary_is_synced_before_it_replaces_the_image(tmp_path, monkeypatch):
    # A crash right after the rename must not leave an empty file in place of the image
    events = []
    real_fsync, real_replace = os.fsync, img_tagger.robust_replace

    def fsync(fd):
        info = os.fstat(fd)
        events.append(("fsync", info.st_ino, stat.S_IMODE(info.st_mode)))
        real_fsync(fd)

    def replace(*args, **kwargs):
        events.append("replace")
        real_replace(*args, **kwargs)

    monkeypatch.setattr(img_tagger.os, "fsync", fsync)
    monkeypatch.setattr(img_tagger, "robust_replace", replace)
    image = make_image(tmp_path / "a.png")
    image.chmod(0o640)
    img_tagger.clear_tags(image)
    # The synced file is the one that became the image, with the source's permissions already restored
    info = image.stat()
    expected_mode = stat.S_IMODE(info.st_mode)
    assert events == [("fsync", info.st_ino, expected_mode), "replace"]


def test_same_size_change_with_the_old_mtime_during_the_edit_is_kept(tmp_path):
    image = make_image(tmp_path / "a.png")
    original = image.read_bytes()
    changed = original[:-1] + bytes([original[-1] ^ 1])
    before = image.stat()

    def edit_while_the_image_changes():
        with img_tagger._image_edit(image) as (source, output):
            output.write(source)
            image.write_bytes(changed)
            os.utime(image, ns=(before.st_atime_ns, before.st_mtime_ns))
            assert img_tagger._same_version(image.stat(), before)

    with pytest.raises(img_tagger._UnsafeImagePath, match="changed during processing"):
        edit_while_the_image_changes()
    assert image.read_bytes() == changed
    assert leftover_temp_files(tmp_path) == []
