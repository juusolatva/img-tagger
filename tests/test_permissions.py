"""Regression tests for keeping an image's permissions when it is replaced: ACLs and xattrs, group, folder, EFS."""

import errno
import os
import stat
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import SAMPLE_TAGS, make_gif, make_image, make_job

import img_tagger


class FakeXattrs:
    """
    In-memory extended attributes keyed by inode, standing in for an SELinux system where this user
    may not write security.* attributes: the source image's attributes, the temporary's defaults.
    """

    def __init__(self, monkeypatch, image: Path, source: dict[str, bytes], temporary: dict[str, bytes]):
        self.source_inode = image.stat().st_ino
        self.source, self.temporary = dict(source), dict(temporary)
        self.unreadable: dict[str, int] = {}
        self.written: list[str] = []
        for name in ("listxattr", "getxattr", "setxattr", "removexattr"):
            monkeypatch.setattr(img_tagger.os, name, getattr(self, name), raising=False)

    def _of(self, fd) -> dict[str, bytes]:
        return self.source if os.fstat(fd).st_ino == self.source_inode else self.temporary

    def listxattr(self, fd):
        return list(self._of(fd))

    def getxattr(self, fd, name):
        if name in self.unreadable:
            raise OSError(self.unreadable[name], os.strerror(self.unreadable[name]))
        return self._of(fd)[name]

    def setxattr(self, fd, name, value):
        if not name.startswith(("user.", "system.posix_acl")):
            raise PermissionError(errno.EACCES, "Permission denied")
        self.written.append(name)
        self._of(fd)[name] = value

    def removexattr(self, fd, name):
        if not name.startswith(("user.", "system.posix_acl")):
            raise PermissionError(errno.EACCES, "Permission denied")
        self.written.append(f"-{name}")
        del self._of(fd)[name]


@pytest.mark.skipif(os.name == "nt", reason="POSIX extended attributes")
class TestExtendedAttributes:
    """Only the access ACL, user.* and (best effort) the SELinux label are carried over (review finding 3)."""

    @pytest.mark.parametrize("clear", [False, True])
    def test_differing_selinux_label_does_not_fail_the_edit(self, tmp_path, monkeypatch, clear):
        image = make_image(tmp_path / "a.png")
        source = {"security.selinux": b"user_tmp_t\0", "user.origin": b"camera", "security.capability": b"cap"}
        fake = FakeXattrs(monkeypatch, image, source, {"security.selinux": b"user_home_t\0"})
        if clear:
            img_tagger.clear_tags(image)
        else:
            img_tagger.tag_image(str(image), SAMPLE_TAGS)
        assert img_tagger.is_already_processed(image) is not clear
        assert fake.written == ["user.origin"]  # never security.capability, never removing the label
        assert fake.temporary == {"security.selinux": b"user_home_t\0", "user.origin": b"camera"}

    def test_inherited_default_acl_is_replaced_by_the_source_state(self, tmp_path, monkeypatch):
        image = make_image(tmp_path / "a.png")
        fake = FakeXattrs(monkeypatch, image, {}, {img_tagger.ACL_XATTR: b"inherited"})
        img_tagger.tag_image(str(image), SAMPLE_TAGS)
        assert fake.written == [f"-{img_tagger.ACL_XATTR}"]

    def test_unreadable_acl_fails_closed(self, tmp_path, monkeypatch):
        image = make_image(tmp_path / "a.png")
        fake = FakeXattrs(monkeypatch, image, {img_tagger.ACL_XATTR: b"acl"}, {})
        fake.unreadable[img_tagger.ACL_XATTR] = errno.EACCES
        with pytest.raises(RuntimeError, match="Permission denied"):
            img_tagger.tag_image(str(image), SAMPLE_TAGS)
        assert not img_tagger.is_already_processed(image)
        assert [p.name for p in tmp_path.iterdir()] == ["a.png"]

    @pytest.mark.parametrize("error", [errno.ENODATA, errno.EACCES])
    def test_vanished_or_unreadable_user_attribute_is_skipped(self, tmp_path, monkeypatch, error):
        image = make_image(tmp_path / "a.png")
        fake = FakeXattrs(monkeypatch, image, {"user.gone": b"x", "user.kept": b"y"}, {})
        fake.unreadable["user.gone"] = error
        img_tagger.tag_image(str(image), SAMPLE_TAGS)
        assert fake.temporary == {"user.kept": b"y"}


def test_reads_do_not_capture_permissions(tmp_path, monkeypatch):
    image = make_image(tmp_path / "a.png")

    def no_attributes(fd):
        raise AssertionError("only edits need the permissions")

    monkeypatch.setattr(img_tagger, "_file_attributes", no_attributes)
    assert img_tagger.get_image_format(image) == "PNG"
    assert not img_tagger.is_already_processed(image)


def other_group_or_skip(directory: Path) -> int:
    """
    A group of this user other than the one new files get, so the temporary's group differs. Only
    groups a file in directory can really be given count: in containers and user namespaces an
    unmapped supplementary group shows up as the overflow gid and chown() fails with EINVAL.
    """
    probe = directory / "group-probe"
    probe.touch()
    try:
        for group in os.getgroups():
            if group == os.getegid():
                continue
            try:
                os.chown(probe, -1, group)
            except OSError:
                continue
            return group
    finally:
        probe.unlink()
    pytest.skip("needs a user with a secondary group that files can be given")


def image_in_other_group(tmp_path: Path, mode: int) -> Path:
    """An image owned by another group of this user (skips without one), with the given mode."""
    image = make_image(tmp_path / "a.png")
    os.chown(image, -1, other_group_or_skip(tmp_path))
    image.chmod(mode)
    return image


def refuse_fchown(monkeypatch, error: int = errno.EPERM) -> None:
    """Make the edit's fchown() fail, by default as for a group the user isn't a member of."""

    def refuse(fd, uid, gid):
        raise OSError(error, os.strerror(error))

    monkeypatch.setattr(img_tagger.os, "fchown", refuse)


@pytest.mark.skipif(os.name == "nt", reason="POSIX owning group")
@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize("extension", ["png", "gif"])
def test_keeps_the_source_group_instead_of_the_temporary_one(tmp_path, clear, extension):
    image = tmp_path / f"a.{extension}"
    (make_gif if extension == "gif" else make_image)(image)
    group = other_group_or_skip(tmp_path)
    os.chown(image, -1, group)
    image.chmod(0o640)
    if clear:
        img_tagger.clear_tags(image)
    else:
        img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert image.stat().st_gid == group
    assert stat.S_IMODE(image.stat().st_mode) == 0o640


@pytest.mark.skipif(os.name == "nt", reason="POSIX owning group")
def test_unkeepable_group_drops_group_access(tmp_path, monkeypatch, capsys):
    image = image_in_other_group(tmp_path, 0o640)

    refuse_fchown(monkeypatch)
    img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert stat.S_IMODE(image.stat().st_mode) == 0o600
    assert "removed its group permissions" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="POSIX owning group")
@pytest.mark.parametrize(
    ("source_mode", "expected"),
    # Source-group members become "others" once the group is gone: they must not gain the other bits
    [(0o604, 0o600), (0o644, 0o604), (0o664, 0o604), (0o2754, 0o2704), (0o640, 0o600)],
)
def test_unkeepable_group_never_widens_access_for_former_group(monkeypatch, capsys, source_mode, expected):
    source = os.stat_result((source_mode | stat.S_IFREG, 0, 0, 1, 0, 1000, 0, 0, 0, 0))
    monkeypatch.setattr(img_tagger.os, "fstat", lambda fd: os.stat_result((0o100600, 0, 0, 1, 0, 2000, 0, 0, 0, 0)))

    refuse_fchown(monkeypatch)
    assert img_tagger._restore_group(3, source, "a.png") == expected
    assert "removed its group permissions" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="POSIX owning group")
@pytest.mark.parametrize(
    ("group_obj", "expected"),
    # mode 0664 with an ACL: its group bits are the mask (rw-), the owning group itself has group_obj
    [(0, 0o600), (4, 0o604), (6, 0o604), (None, 0o600)],
    ids=["group-denied", "group-read", "group-rw", "no-group-entry"],
)
def test_unkeepable_group_limits_others_by_the_acl_group_entry(monkeypatch, capsys, group_obj, expected):
    entries = [(1, 6, 0xFFFFFFFF), (16, 6, 0xFFFFFFFF), (32, 4, 0xFFFFFFFF)]  # user::rw- mask::rw- other::r--
    if group_obj is not None:
        entries.insert(1, (4, group_obj, 0xFFFFFFFF))
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    source = os.stat_result((0o100664, 0, 0, 1, 0, 1000, 0, 0, 0, 0))
    monkeypatch.setattr(img_tagger.os, "fstat", lambda fd: os.stat_result((0o100600, 0, 0, 1, 0, 2000, 0, 0, 0, 0)))

    refuse_fchown(monkeypatch)
    assert img_tagger._restore_group(3, source, "a.png", acl) == expected
    assert "removed its group permissions" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "linux", reason="Linux POSIX ACL extended attributes")
def test_unkeepable_group_with_group_denying_acl_keeps_former_group_out(tmp_path, monkeypatch, capsys):
    image = make_image(tmp_path / "a.png")
    os.chown(image, -1, other_group_or_skip(tmp_path))
    entries = [(1, 6, 0xFFFFFFFF), (4, 0, 0xFFFFFFFF), (16, 6, 0xFFFFFFFF), (32, 4, 0xFFFFFFFF)]
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    try:
        os.setxattr(image, img_tagger.ACL_XATTR, acl)  # group::--- mask::rw- other::r--, shown as 0664
    except OSError as error:
        pytest.skip(f"ACLs unavailable on test filesystem: {error}")
    assert stat.S_IMODE(image.stat().st_mode) == 0o664

    refuse_fchown(monkeypatch)
    img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert stat.S_IMODE(image.stat().st_mode) & 0o077 == 0  # no group or other access left
    assert "removed its group permissions" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="POSIX owning group")
def test_unkeepable_group_on_world_readable_but_group_denied_image(tmp_path, monkeypatch, capsys):
    image = image_in_other_group(tmp_path, 0o604)  # the owning group may not read it, everybody else may

    refuse_fchown(monkeypatch)
    img_tagger.clear_tags(image)
    assert stat.S_IMODE(image.stat().st_mode) == 0o600
    assert "removed its group permissions" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="POSIX owning group")
@pytest.mark.parametrize("error", [errno.EINVAL, errno.EOPNOTSUPP, errno.ENOSYS])
def test_group_refused_by_filesystem_drops_group_access(tmp_path, monkeypatch, capsys, error):
    image = image_in_other_group(tmp_path, 0o640)

    refuse_fchown(monkeypatch, error)
    img_tagger.tag_image(str(image), SAMPLE_TAGS)
    assert img_tagger.is_already_processed(image)
    assert stat.S_IMODE(image.stat().st_mode) == 0o600
    assert "removed its group permissions" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="POSIX folder permissions")
class TestGroupWritableFolder:
    """A folder its group may write (mkdir under umask 0002) is refused with the real reason, per image."""

    def test_tagging_fails_that_image_with_the_reason(self, tmp_path):
        folder = tmp_path / "shared"
        folder.mkdir(mode=0o775)
        folder.chmod(0o775)
        job = make_job()
        status, _, message, _ = img_tagger.process_single_image(make_image(folder / "a.png"), job)
        assert status == "FAILED"
        assert "must not be writable by its group or other users" in message
        assert str(folder) in message
        assert job.client.calls == []

    def test_clearing_reports_the_reason(self, tmp_path, capsys):
        folder = tmp_path / "shared"
        folder.mkdir()
        image = make_image(folder / "a.png")
        folder.chmod(0o775)
        img_tagger.clear_tags(image)
        assert "must not be writable by its group" in capsys.readouterr().out


class TestEfsEncryptedImages:
    """An EFS-encrypted image is never replaced by an unencrypted temporary (audit finding 6)."""

    @staticmethod
    def encrypted_source_only(monkeypatch, temporary_encrypted: bool):
        calls = []

        def encrypted(info):  # first call: the source, second: the new temporary
            calls.append(info)
            return len(calls) == 1 or temporary_encrypted

        monkeypatch.setattr(img_tagger, "_efs_encrypted", encrypted)

    @pytest.mark.parametrize("clear", [False, True])
    def test_refused_when_the_temporary_is_not_encrypted(self, tmp_path, monkeypatch, capsys, clear):
        image = make_image(tmp_path / "secret.png")
        before = image.read_bytes()
        self.encrypted_source_only(monkeypatch, temporary_encrypted=False)
        if clear:
            img_tagger.clear_tags(image)
            assert "Encrypted (EFS) image would be replaced by an unencrypted file" in capsys.readouterr().out
        else:
            with pytest.raises(RuntimeError, match="Encrypted \\(EFS\\) image"):
                img_tagger.tag_image(str(image), SAMPLE_TAGS)
        assert image.read_bytes() == before
        assert [p.name for p in tmp_path.iterdir()] == ["secret.png"]

    def test_allowed_in_an_encrypted_folder(self, tmp_path, monkeypatch):
        image = make_image(tmp_path / "secret.png")
        self.encrypted_source_only(monkeypatch, temporary_encrypted=True)
        img_tagger.tag_image(str(image), SAMPLE_TAGS)
        assert img_tagger.is_already_processed(image)

    def test_attribute_check(self):
        assert img_tagger._efs_encrypted(SimpleNamespace(st_file_attributes=0x4020))
        assert not img_tagger._efs_encrypted(SimpleNamespace(st_file_attributes=0x20))
        assert not img_tagger._efs_encrypted(SimpleNamespace())  # POSIX stat has no attributes
