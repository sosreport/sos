# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import contextlib
import filecmp
import glob
import gzip
import hashlib
import json
import logging
import lzma
import os
import shutil
import stat
import tarfile
import tempfile
import re
import zlib

from pathlib import PurePosixPath
from sos.cleaner.engine import MANIFEST, STALE_COPY, FileEngine, is_binary
from sos.cleaner.exceptions import (CleanerFatalError, error_text,
                                    system_failure)
from sos.cleaner.archives.members import MemberLedger, member_parts
from sos.cleaner.engine.workers import Children
from sos.utilities import BlockXZFile
from sos import __version__

# maximum length, in bytes, of a single path component
NAME_MAX = 255
# longest file extension, in bytes, to keep when shortening a name
NAME_EXT_MAX = 16
# what a file compressed by gzip, xz, bzip2, zstd, lz4 or compress starts
# with; a tarball has 'ustar' at byte 257
_COMPRESSED_MAGIC = (b'\x1f\x8b', b'\xfd7zXZ\x00', b'BZh', b'\x28\xb5\x2f\xfd',
                     b'\x04\x22\x4d\x18', b'\x1f\x9d')


def _path_is_within(directory, target):
    """Return True if *target* is inside (or equal to) *directory*.

    Both arguments must already be absolute paths.
    """
    try:
        return os.path.commonpath([directory, target]) == directory
    except ValueError:
        return False


def _member_path_ok(abs_dest, member):
    """Return True when the member resolves inside *abs_dest*."""
    member_path = os.path.abspath(os.path.join(abs_dest, member.name))
    if not _path_is_within(abs_dest, member_path):
        return False
    if member.issym() or member.islnk():
        if os.path.isabs(member.linkname):
            # Absolute linkname is the same for both types: check it directly.
            link_target = member.linkname
        elif member.issym():
            # Symlink: target is relative to the directory that will contain
            # the symlink on disk, i.e. dirname(member_path).
            link_target = os.path.abspath(
                os.path.join(os.path.dirname(member_path), member.linkname)
            )
        else:
            # Hardlink: tarfile resolves linkname relative to abs_dest (the
            # archive root), not relative to the member's directory.
            link_target = os.path.abspath(
                os.path.join(abs_dest, member.linkname)
            )
        if not _path_is_within(abs_dest, link_target):
            return False
    return True


def _sound_data_filter():
    """tarfile's data filter, or None where it has none or checks a
    symbolic link's target from the destination rather than from the
    link's own directory, as the first releases with the filters do, as
    3.10.12 on Ubuntu 22.04: it refuses every link that a '..' leads from,
    as ``etc/os-release -> ../usr/lib/os-release``.
    """
    data_filter = getattr(tarfile, 'data_filter', None)
    if data_filter is None:
        return None
    link = tarfile.TarInfo('top/etc/os-release')
    link.type = tarfile.SYMTYPE
    link.linkname = '../usr/lib/os-release'
    try:
        data_filter(link, os.path.join(os.sep, 'sos-clean-dest'))
    except tarfile.FilterError:
        return None
    return data_filter


def _warn_skip_member(member, reason):
    logging.getLogger('sos').warning(
        f"[cleaner] skipping tar member {member.name!r}: {reason}")


def make_safer_extract_filter(dest_path, warn=True):
    """Build a per-archive extraction filter (closure).

    PEP-706 ``data_filter`` is the primary check.  It rejects special files
    (block devices, FIFOs) that are legitimate sosreport members, so those
    are rescued when their path stays inside the destination tree.
    Out-of-tree symlinks and absolute links are skipped rather than aborting
    the whole extraction.  ``fully_trusted`` is not used: a member-name-only
    ``abspath``/``commonprefix`` guard does not stop a symlink-to-absolute-
    path followed by a regular file of the same relative name.

    A member skipped is warned of unless ``warn`` is false, as for a
    stream whose extraction will warn of it.
    """
    abs_dest = os.path.abspath(dest_path)
    data_filter = _sound_data_filter()
    # where the fallback has let a link through, see _under_a_link()
    links = set()
    symlinks = set()
    # paths whose latest member is a file or FIFO let through: a tarfile
    # without filters that cannot make a hard link extracts the member it
    # names as found in the archive, and so unfiltered
    files = set()

    def _under_a_link(member_path):
        """Whether a directory above ``member_path`` is a link the
        archive holds. The member would be created through it, wherever it
        points by then: its target was checked as written, and a chain of
        links can lead somewhere else than the text of each says.
        """
        parent = os.path.dirname(member_path)
        while len(parent) > len(abs_dest):
            if parent in links:
                return True
            parent = os.path.dirname(parent)
        return False

    def _filter(member, dest_path):
        if data_filter is not None:
            try:
                return data_filter(member, dest_path)
            except tarfile.FilterError as err:
                if (member.isdev() or member.isfifo()) \
                        and _member_path_ok(abs_dest, member):
                    return member
                if warn:
                    _warn_skip_member(member, err)
                return None

        # no extraction filters in this Python: the checks below stand in
        # for the data filter, and can only go by what the archive says
        if member.name.startswith(('/', os.sep)):
            # as the data filter does
            member.name = member.name.lstrip('/' + os.sep)
        member_path = os.path.abspath(os.path.join(abs_dest, member.name))
        files.discard(member_path)
        if not _member_path_ok(abs_dest, member):
            if warn:
                _warn_skip_member(member, "path outside destination")
            return None
        # a '..' is checked above as text, but on disk it climbs from where
        # a link in the path leads; tarfile writes none
        if '..' in member.name.split('/') or \
                (member.islnk() and '..' in member.linkname.split('/')):
            if warn:
                _warn_skip_member(member, "path has a '..' part")
            return None
        if _under_a_link(member_path):
            if warn:
                _warn_skip_member(member, "path leads through a link")
            return None
        # tarfile opens a file over a symbolic link without removing it
        # first, and would write wherever the link leads; it removes one
        # before it writes a symbolic link
        if member_path in symlinks and not member.issym():
            if warn:
                _warn_skip_member(member, "path is a link the archive made")
            return None
        if member.islnk():
            # os.link() follows a symbolic link it is given
            linked = os.path.abspath(os.path.join(abs_dest, member.linkname))
            if linked in links or _under_a_link(linked):
                if warn:
                    _warn_skip_member(member, "hard link to a link")
                return None
            if linked not in files:
                if warn:
                    _warn_skip_member(member,
                                      "hard link to a member not extracted")
                return None
        if member.issym() or member.islnk():
            links.add(member_path)
            if member.issym():
                symlinks.add(member_path)
                # its target was checked as text: written so, its '..'
                # parts lead first, climbing from its own directory, and
                # do not climb from wherever a link before them leads
                if member.linkname:
                    member.linkname = os.path.normpath(member.linkname)
        elif member.isfile():
            # the mask the tar and data filters apply first: & 0o755 clears
            # the set-user-id, set-group-id and sticky bits (0o7000) and
            # write for group and others (0o022), and keeps the rest. The
            # data filter's further changes, owner read and write added
            # and execute cleared where the owner has none, are not made
            member.mode &= 0o755
        if member.isfile() or member.isfifo():
            files.add(member_path)
        return member

    return _filter


# python older than 3.8 will hit a pickling error when we go to spawn a new
# process for extraction if this method is a part of the SoSObfuscationArchive
# class. So, the simplest solution is to remove it from the class.
def _is_fifo(path):
    """Whether ``path`` is a FIFO, not followed if a link."""
    try:
        return stat.S_ISFIFO(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_compressed(path):
    """Whether the file at ``path`` starts as a compressed file or a
    tarball does, or is no regular file whose start can be read to tell.
    """
    try:
        if not os.path.isfile(path):
            return True
        with open(path, 'rb') as raw:
            head = raw.read(262)
    except OSError:
        return True
    return head.startswith(_COMPRESSED_MAGIC) or head[257:] == b'ustar'


def is_tarball(path):
    """Whether the file at ``path`` is a tarball, as
    ``tarfile.is_tarfile()`` says, and not where it cannot be read.

    :raises CleanerFatalError: where the system fails the read, as when no
                               more files may be opened: the file may be a
                               tarball all the same
    """
    try:
        return tarfile.is_tarfile(path)
    except Exception as err:
        if system_failure(err):
            raise CleanerFatalError(
                f"{path} could not be read: {error_text(err)}") from err
        return False


def top_directory(names, fallback):
    """The one directory every member of a tarball, by its ``names``, is
    in, which is not always the name of the tarball: sos clean names the
    tarball of an archive it cleaned for that directory with '-obfuscated'
    added, as 'sosreport-gibson-obfuscated.tar.xz' holds
    'sosreport-gibson/', and a tarball may have been renamed since.
    ``fallback`` if there is none.
    """
    tops = {parts[0] for parts in map(member_parts, names) if parts}
    if len(tops) == 1:
        top = tops.pop()
        if top != '..':
            return top
    return fallback


def _packed_members_ok(members, top):
    """Raise ValueError unless every one of ``members``, those of a
    tarball sos report packed a directory into, is in the directory
    ``top`` and none is under a link: unpacked where the directory was,
    nothing of it may land outside it.
    """
    links = set()
    jam_session = set()
    for member in members:
        name = _packed_name(member.name, top, links)
        if member.islnk():
            _packed_name(member.linkname, top, links)
        # a second member of a name, as a link, would be written through
        # what the first made of it
        if name in jam_session:
            raise ValueError(f"'{member.name}' is in it twice")
        jam_session.add(name)
        if member.issym() or member.islnk():
            links.add(name)


def _packed_name(name, top, links):
    """``name``, of a member of a tarball sos report packed a directory
    into, or the target of a hard link in it: written as tarfile writes
    one, in the directory ``top`` and under none of ``links``.

    :raises ValueError: for a name that is not
    """
    path = PurePosixPath(name)
    if name.rstrip('/') != str(path):
        # './x', 'x//y' or 'x/./y', which tarfile never writes
        raise ValueError(f"'{name}' is not a name tarfile writes")
    if path.is_absolute() or '..' in path.parts or \
            not path.parts or path.parts[0] != top:
        raise ValueError(f"'{name}' is outside '{top}'")
    if any(str(parent) in links for parent in path.parents):
        raise ValueError(f"'{name}' is under a link")
    return str(path)


def _same_bytes(first, second):
    """Whether ``first`` and ``second`` are two regular files, not one,
    with the same bytes.
    """
    one, two = os.lstat(first), os.lstat(second)
    if not (stat.S_ISREG(one.st_mode) and stat.S_ISREG(two.st_mode)) or \
            os.path.samestat(one, two):
        return False
    return filecmp.cmp(first, second, shallow=False)


def _no_link_fallback(archive, kept):
    """On a tarfile without extraction filters, let it make a link it
    could not make only from a regular file or FIFO among ``kept``, the
    members it is given to extract.

    When ``os.link()`` or ``os.symlink()`` fails, such a tarfile extracts
    the member the link names at the link's path, as the archive has it,
    whether the filter refused it or not. Python 3.12 and later filter that
    member again; this does as much for the fallback filter. A link it
    stops is warned of and skipped.
    """
    if getattr(tarfile, 'data_filter', None) is not None:
        return
    find = archive._find_link_target  # pylint: disable=protected-access
    kept_ids = {id(member) for member in kept}

    def _find_kept(tarinfo):
        try:
            member = find(tarinfo)
        except KeyError:
            member = None
        if member is None or id(member) not in kept_ids or \
                not (member.isfile() or member.isfifo()):
            _warn_skip_member(tarinfo, "link tarfile could not make")
            raise tarfile.ExtractError(
                "unable to resolve link inside archive")
        return member

    archive._find_link_target = _find_kept


def unpack_dir(path, root, rel_dir):
    """Unpack the tarball at ``path``, into which sos report packed the
    directory ``rel_dir`` of an archive, as that directory of the archive
    whose root is ``root``, safely. A part unpacked is removed again if
    the rest fails.

    :returns:   What its members came with
    :rtype:     ``MemberLedger``

    :raises ValueError: if the directory is in the archive already, or a
                        member would be unpacked outside it
    """
    top = os.path.basename(rel_dir)
    parent = os.path.dirname(rel_dir)
    target = os.path.join(root, rel_dir)
    if os.path.lexists(target):
        raise ValueError(f"'{rel_dir}' is in the archive already")
    not_root = os.getuid() != 0
    filt = make_safer_extract_filter(root)
    with tarfile.open(path) as tar:
        members = tar.getmembers()
        _packed_members_ok(members, top)
        # before the filter, which may change a member in place
        ledger = MemberLedger.from_tar(members, top)
        kept = []
        for member in members:
            # unpacked from the archive's root, so that a link in it is
            # checked against the archive and not just this directory
            if parent:
                member.name = f"{parent}/{member.name}"
                if member.islnk():
                    member.linkname = f"{parent}/{member.linkname}"
            member = filt(member, root)
            if member is None:
                continue
            if not_root and (member.ischr() or member.isblk()):
                _warn_skip_member(member, "device node requires root")
                continue
            if not_root and member.mode is not None:
                # given back once the archive is written, as the
                # archive's own are
                if member.isdir():
                    member.mode |= stat.S_IRWXU
                elif member.isfile():
                    member.mode |= stat.S_IRUSR | stat.S_IWUSR
            kept.append(member)
        tar.extraction_filter = filt
        _no_link_fallback(tar, kept)
        try:
            tar.extractall(root, members=kept)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
    return ledger


def extract_archive(archive_path, tmpdir):
    """Extract the tarball at ``archive_path`` under ``tmpdir``, safely,
    see ``make_safer_extract_filter()``, into a directory of its own, so
    that two tarballs with one top directory, as nodes of a collect may
    be, are never extracted into each other.

    :returns:   The path of its top directory, and the ledger of what its
                members came with, read before extraction changes it
    :rtype:     ``tuple``, ``(str, MemberLedger)``

    :raises ValueError: if it is no report, or nothing of its report can
                        be extracted safely
    """
    with tarfile.open(archive_path) as archive:
        base = os.path.join(tmpdir, 'cleaner')
        os.makedirs(base, exist_ok=True)
        path = tempfile.mkdtemp(prefix='extracted-', dir=base)
        try:
            return _extract_into(archive, path)
        except BaseException:
            # nothing of a tarball that could not be extracted is kept
            shutil.rmtree(path, ignore_errors=True)
            raise


def report_top(archive):
    """The top directory of the open tarball ``archive``, which sos
    writes a report under, every member in it.

    :raises ValueError: where the members are not all under one top
                        directory, as in a tarball of the files of a
                        report without it, or of two reports
    """
    members = archive.getmembers()
    tops = {parts[0] for parts in
            (member_parts(member.name) for member in members) if parts}
    top = tops.pop() if len(tops) == 1 else None
    # the top is a directory where anything is under it, or it is one
    if top in (None, '..') or not any(
            len(member_parts(member.name)) > 1 or member.isdir()
            for member in members):
        raise ValueError(f"{os.path.basename(archive.name)} is not a "
                         f"report: its members are not under one top "
                         f"directory")
    return top


def _extract_into(archive, path):
    """Extract the open tarball ``archive`` into the directory ``path``,
    see ``extract_archive()``.
    """
    filt = make_safer_extract_filter(path)
    # Honored on 3.12+ (and 3.11.4+). Debian 12 ships 3.11.2, where
    # this attribute is ignored; members must still be pre-filtered.
    archive.extraction_filter = filt

    top = report_top(archive)
    # before the filter, which may change a member in place
    ledger = MemberLedger.from_tar(archive.getmembers(), top)
    not_root = os.getuid() != 0
    members = []
    outside = 0
    for member in archive.getmembers():
        member = filt(member, path)
        if member is None:
            continue
        # nothing is cleaned or written but the top directory
        if member_parts(member.name)[:1] != (top,):
            outside += 1
            continue
        # Directories collected from the host may lack u+w or u+x
        # permissions, preventing child members from being created during
        # extract. The data filter already leaves a directory's mode
        # unset (None), which creates it with default permissions.
        if not_root and member.isdir() and member.mode is not None:
            member.mode |= stat.S_IWUSR | stat.S_IXUSR
        # tarfile.makedev() -> os.mknod() needs CAP_MKNOD. Drop device
        # nodes for non-root rather than aborting the whole extract; a
        # FIFO, which isdev() counts too, needs no privilege.
        if not_root and (member.ischr() or member.isblk()):
            _warn_skip_member(member, "device node requires root")
            continue
        members.append(member)
    if outside:
        logging.getLogger('sos').warning(
            f"[cleaner] {outside} members of "
            f"{os.path.basename(archive.name)} are outside its top "
            f"directory, and are left out")
    _no_link_fallback(archive, members)
    archive.extractall(path, members=members)
    damage = tarball_damage(archive)
    if damage:
        raise tarfile.ReadError(f"the tarball is damaged: {damage}")
    root = os.path.join(path, top)
    if os.path.islink(root) or not os.path.isdir(root):
        # every member of the report was left out as unsafe
        raise ValueError(f"nothing of {os.path.basename(archive.name)} "
                         f"could be extracted safely")
    return root, ledger


def tarball_damage(archive, block=None):
    """Why the tarball ``archive``, its members read, is damaged, or None.
    tarfile takes a header it cannot read, other than the first, for the
    end of the archive and says nothing, so what follows where it stopped
    must be the end-of-archive marker, and nothing but zeros after that.
    Read after the members, it only goes on through the stream.

    :param block:   What tarfile read where it stopped, for a tarball it
                    reads as a stream, which cannot go back to it
    :type block:    ``bytes``
    """
    stream = archive.fileobj
    try:
        if block is None:
            stream.seek(archive.offset)
            block = stream.read(tarfile.BLOCKSIZE)
        if len(block) < tarfile.BLOCKSIZE:
            return "it is cut short"
        if block.count(0) != tarfile.BLOCKSIZE:
            return f"a header at byte {archive.offset} cannot be read"
        while True:
            # a block at a time, as a tarball is whole blocks: from Python
            # 3.15 a read of a stream that its compression ends in raises,
            # and what it read is lost
            try:
                jam = stream.read(tarfile.BLOCKSIZE)
            except EOFError:
                if not getattr(getattr(stream, 'cmp', None), 'eof', False):
                    raise
                jam = b''
            if not jam:
                return _stream_end(stream, archive.offset)
            if jam.count(0) != len(jam):
                return f"it holds data past its end at byte {archive.offset}"
    except (EOFError, gzip.BadGzipFile, lzma.LZMAError, zlib.error,
            tarfile.ReadError) as err:
        return f"it is cut short ({err})"


def _stream_end(stream, offset):
    """Why the compression of ``stream``, a tarball tarfile reads as a
    stream, all of which is read, did not end where the tarball does, or
    None. tarfile reads no further than the first compressed stream.

    :param offset:  Where tarfile stopped, for the message
    :type offset:   ``int``
    """
    cmp = getattr(stream, 'cmp', None)
    if cmp is None:
        # not compressed, or not read as a stream, which raises where it
        # is cut short
        return None
    if not cmp.eof:
        return "it is cut short"
    # a gzip stream ends with 8 bytes that tarfile does not read
    trailer = 8 if stream.comptype == 'gz' else 0
    if len(cmp.unused_data + stream.fileobj.read(trailer + 1)) > trailer:
        return f"it holds data past its end at byte {offset}"
    return None


class SoSObfuscationArchive():
    """A representation of an extracted archive or an sos archive build
    directory which is used by SoSCleaner.

    Each archive that needs to be obfuscated is loaded into an instance of this
    class. All report-level operations should be contained within this class.
    """

    files_obfuscated_count = 0
    total_sub_count = 0
    removed_file_count = 0
    type_name = 'undetermined'
    description = 'undetermined'
    is_nested = False
    # the text of the manifest where the archive does not hold it yet: sos
    # report --clean and sos collect --clean write it after cleaning
    given_manifest = None
    # the directories, by their paths, whose names the run leaves as they
    # are: the root of sos collect's own archive, which it renames itself
    kept_dirs = ()

    def __init__(self, archive_path, tmpdir, keep_binary_files,
                 treat_certificates):
        self.archive_path = archive_path
        self.final_archive_path = self.archive_path
        self.tmpdir = tmpdir
        self.archive_name = self.archive_path.split('/')[-1].split('.tar')[0]
        self.ui_name = self.archive_name
        self.soslog = logging.getLogger('sos')
        self.ui_log = logging.getLogger('sos_ui')
        self.skip_list = self._load_skip_list()
        # tarballs inside this archive that were cleaned on their own, by
        # name relative to its root: left exactly as they are
        self.cleaned_archives = set()
        self.packed_dirs = []
        # the directories of packed_dirs unpack_dirs() unpacked, by the
        # path they had before cleaning
        self.unpacked_dirs = []
        self.is_extracted = False
        self.extraction_dir = None
        # the directories of it a walk could not list, see drop_unlisted()
        self.unlisted = set()
        self._tarobj = None
        self._load_self()
        self.archive_root = ''
        # both passes over its files, see sos.cleaner.engine
        self.engine = FileEngine(self, keep_binary_files, treat_certificates)
        self._name_max = None
        # a dry run: a directory target is not changed in any way
        self.read_only = False
        # what the members came with, see set_extracted(), and the renames
        # this process made, as note_rename() takes them
        self.ledger = None
        self.renames = []
        # what the cleaner read of a packed node ahead of prepping it, see
        # sos.cleaner.engine.harvest: the files the preppers read, by path, and
        # the paths of every file and link it has, until the maps are
        # prepared; and the directory its members are in, and the bytes
        # of its files
        self.prep_files = None
        self.members_read = None
        self.top_read = None
        self.size_read = None
        # see cleaned_before
        self._cleaned_before = None
        # by base names: the log ships in a collect's cleaned archive, and
        # a path may name the customer or this machine's user
        self.log_info(
            f"Loaded {os.path.basename(self.archive_path)} as type "
            f"{self.description}"
        )

    @property
    def name_max(self):
        """The longest name, in bytes, that may be used within the extracted
        archive. This is never more than NAME_MAX, so that the archive can
        still be extracted elsewhere
        """
        if self._name_max is None:
            try:
                limit = os.pathconf(self.extracted_path, 'PC_NAME_MAX')
            except (AttributeError, OSError, ValueError):
                limit = None
            self._name_max = min(limit, NAME_MAX) if limit and limit > 0 \
                else NAME_MAX
        return self._name_max

    def fit_name_max(self, name):
        """Obfuscated values may be longer than the original values they
        replace, so a name that fits on disk may exceed the name limit once it
        is obfuscated. When that happens, truncate the obfuscated name and
        append a short digest of the full obfuscated name, so that distinct
        names remain distinct without retaining any unobfuscated name. A short
        file extension is kept at the end of the shortened name.

        :param name:    A single, already obfuscated, path component
        :type name:     ``str``

        :returns:       The name, shortened if necessary to fit the limit
        :rtype:         ``str``
        """
        # names that are not valid UTF-8 are surrogate escaped by os.listdir()
        # and friends, so encode them back to their original bytes
        _bname = name.encode('utf-8', 'surrogateescape')
        if len(_bname) <= self.name_max:
            return name
        digest = hashlib.sha256(_bname).hexdigest()[:12]
        # a longer 'extension' is more likely part of the obfuscated value
        _bext = os.path.splitext(_bname)[1]
        if len(_bext) > NAME_EXT_MAX:
            _bext = b''
        cut = self.name_max - len(digest) - len(_bext) - 1
        # do not split a multibyte character
        for _ in range(3):
            if _bname[cut] & 0xc0 != 0x80:
                break
            cut -= 1
        trunc = _bname[:cut].decode('utf-8', 'surrogateescape')
        ext = _bext.decode('utf-8', 'surrogateescape')
        short = f"{trunc}-{digest}{ext}"
        self.log_warn(f"Obfuscated name exceeds {self.name_max} bytes, "
                      f"shortened to '{short}'")
        return short

    def fit_path_name_max(self, path, orig_path):
        """Apply fit_name_max() to the components of an obfuscated path that
        were changed by obfuscation, leaving any other components as-is

        :param path:        The obfuscated path
        :type path:         ``str``

        :param orig_path:   The path before obfuscation
        :type orig_path:    ``str``
        """
        orig_parts = set(orig_path.split('/'))
        return '/'.join(
            part if part in orig_parts else self.fit_name_max(part)
            for part in path.split('/')
        )

    def note_rename(self, parent, new_name, old_name, current=False):
        """Note that ``old_name`` in the directory ``parent``, relative to
        the archive's root, is now ``new_name``, for the ledger to trace
        what is written back to the member it was made from. ``parent`` is
        the path the directory had before cleaning, or, if ``current``, the
        one it has now. A worker's renames are sent to the parent, see
        ``ArchiveRun.end_pass_two()``.
        """
        if new_name == old_name:
            return
        self.renames.append((parent, new_name, old_name, current))
        if self.ledger is not None:
            self.ledger.note_rename(parent, new_name, old_name,
                                    current=current)

    @classmethod
    def check_is_type(cls, arc_path):
        """Check if the archive is a well-known type we directly support"""
        raise NotImplementedError

    @property
    def is_sos(self):
        return 'sos' in self.__class__.__name__.lower()

    @property
    def is_insights(self):
        return 'insights' in self.type_name

    def _load_self(self):
        self._is_tarfile = is_tarball(self.archive_path)

    @property
    def tarobj(self):
        """The tarball, not extracted, opened when it is first read: the
        nodes of a collect are read otherwise, and one left open for each
        would use up the files the process may open.
        """
        if self._tarobj is None and self.is_tarfile and not self.is_extracted:
            # pylint: disable=consider-using-with
            self._tarobj = tarfile.open(self.archive_path)
        return self._tarobj

    @tarobj.setter
    def tarobj(self, tar):
        self._tarobj = tar

    def get_nested_archives(self):
        """Return a list of ObfuscationArchives that represent additional
        archives found within the target archive. For example, an archive from
        `sos collect` will return a list of ``SoSReportArchive`` objects.

        This should be overridden by individual types of ObfuscationArchive's
        """
        return []

    def get_unreadable_nodes(self):
        """The paths of the files that ``get_nested_archives()`` would
        have made archives of if they could be read.
        """
        return []

    def node_names(self, left_out=None):  # pylint: disable=unused-argument
        """The names a nested archive gives the archives in it, see
        ``SoSCollectorArchive.node_names()``. Others give none.
        """
        return []

    def get_archive_root(self):
        """Set the root path for the archive that should be prepended to any
        filenames given to methods in this class.
        """
        if self.is_tarfile:
            toplevel = self.tarobj.firstmember
            if toplevel.isdir():
                return toplevel.name
            return os.path.dirname(toplevel.name) or os.sep
        return os.path.abspath(self.archive_path)

    def report_msg(self, msg):
        """Helper to easily format ui messages on a per-report basis"""
        self.ui_log.info(f"{self.ui_name + ' :':<50} {msg}")

    def _fmt_log_msg(self, msg, caller=None):
        return f"[cleaner{f':{caller}' if caller else ''}" \
               f"[{self.archive_name}]] {msg}"

    def log_debug(self, msg, caller=None):
        self.soslog.debug(self._fmt_log_msg(msg, caller))

    def log_info(self, msg, caller=None):
        self.soslog.info(self._fmt_log_msg(msg, caller))

    def log_warn(self, msg, caller=None):
        self.soslog.warning(self._fmt_log_msg(msg, caller))

    def log_error(self, msg, caller=None):
        self.soslog.error(self._fmt_log_msg(msg, caller))

    def _load_skip_list(self):
        """Provide a list of files and file regexes to skip obfuscation on:
        the bulk of what the kernel generates, which holds nothing to
        obfuscate. Anything else under /sys is obfuscated, as a new file a
        plugin collects there will be without being listed anywhere: the
        kernel log of a crash in sys/fs/pstore, the addresses in a module's
        parameters or in the debugfs of sunrpc or drbd.

        Returns: list of files and file regexes
        """
        return [
            'proc/kallsyms',
            'sys/fs/cgroup',
            # the function and event lists of ftrace, but not what was
            # traced
            r'sys/kernel/debug/tracing/(?!(?:instances/[^/]+/)?trace$)',
        ]

    @property
    def is_tarfile(self):
        return self._is_tarfile

    def remove_file(self, fname):
        """Remove a file from the archive. This is used when cleaner encounters
        a binary file, which we cannot reliably obfuscate.
        """
        full_fname = self.get_file_path(fname)
        # don't call a blank remove() here
        if full_fname:
            self.log_info(f"Removing binary file '{fname}' from archive")
            os.remove(full_fname)
            self.removed_file_count += 1

    def format_file_name(self, fname):
        """Based on the type of archive we're dealing with, do whatever that
        archive requires to a provided **relative** filepath to be able to
        access it within the archive
        """
        if not self.is_extracted:
            if not self.archive_root:
                self.archive_root = self.get_archive_root()
            return os.path.join(self.archive_root, fname)
        return os.path.join(self.extracted_path, fname)

    def glob_files(self, pattern):
        """The files whose paths relative to the archive's root the glob
        ``pattern`` matches, sorted, as ``glob.glob()`` finds them in the
        extracted archive. A tarball that is not extracted, as each node of
        a sos collect archive is when it is prepped, is read from its list
        of members. A wildcard never matches a '/'.

        :param pattern: A glob relative to the archive's root
        :type pattern:  ``str``

        :rtype: ``list`` of ``str``
        """
        if self.is_extracted:
            root = self.extracted_path
        elif os.path.isdir(self.archive_path):
            root = self.archive_path
        elif self.members_read is not None or self.is_tarfile:
            members = self.members_read
            if members is None:
                members = self._list_members()
            wanted = PurePosixPath(pattern)
            # by the count of its parts first, which is quick
            depth = len(wanted.parts) - 1
            return sorted(
                name for name in members
                if name.count('/') == depth
                and len(PurePosixPath(name).parts) == len(wanted.parts)
                and PurePosixPath(name).match(pattern))
        else:
            return []
        return sorted(
            os.path.relpath(path, start=root)
            for path in glob.glob(os.path.join(root, pattern))
            if os.path.isfile(path))

    def _list_members(self):
        """The paths below the archive's root of the files and links of a
        tarball that is not extracted, read from its list of members.
        """
        try:
            prefix = self.format_file_name('')
            listed = self.tarobj.getmembers()
        except Exception as err:
            if system_failure(err):
                raise CleanerFatalError(
                    f"{self.archive_name} could not be read: {error_text(err)}"
                ) from err
            # a truncated tarball: prepping finds nothing in it, and
            # cleaning it fails and leaves it out
            self.log_debug(f"could not list members: {error_text(err)}")
            return []
        return [member.name[len(prefix):]
                for member in listed
                if (member.isfile() or member.islnk() or member.issym())
                and member.name.startswith(prefix)]

    def get_file_content(self, fname):
        """Return the content from the specified fname. Particularly useful for
        tarball-type archives so we can retrieve prep file contents prior to
        extracting the entire archive.

        The content is read as the cleaning passes read it: a byte that is
        not UTF-8 is replaced, not a reason to lose the rest of the file. A
        file that is missing or cannot be read gives an empty string.
        """
        try:
            if self.prep_files is not None and not self.is_extracted:
                if fname in self.prep_files:
                    return self.prep_files[fname]
                if fname not in self.members_read:
                    raise KeyError(fname)
            if self.is_extracted is False and self.is_tarfile:
                member = self.tarobj.extractfile(self.format_file_name(fname))
                if member is None:
                    # a directory or a special file of that name
                    return ''
                return member.read().decode('utf-8', errors='replace')
            ya_kid_k = self.format_file_name(fname)
            if not os.path.isfile(ya_kid_k):
                # as a FIFO, which a read would wait on for a writer
                return ''
            with open(ya_kid_k, 'r', encoding='utf-8',
                      errors='replace') as to_read:
                return to_read.read()
        except KeyError:
            self.log_debug(
                f"Unable to retrieve {fname}: no such file in archive"
            )
        except Exception as err:
            # as from a tarball that is cut short
            self.log_debug(f"Failed to get contents of {fname}: "
                           f"{error_text(err)}")
        return ''

    def extract(self, quiet=False):
        """Extract the tarball, or take a directory target where it is.
        This is the tarball given to clean, or the collect archive whose
        nodes are: nothing of the run goes on without it.

        :raises CleanerFatalError: when the tarball cannot be extracted,
                                   as one that is damaged cannot, or the
                                   system fails the extraction, as a full
                                   disk does
        """
        if self.is_tarfile:
            if not quiet:
                self.report_msg("Extracting...")
            try:
                extracted = self.extract_self()
            except Exception as err:
                raise CleanerFatalError(
                    f"could not extract {self.archive_name}: {error_text(err)}"
                ) from err
            self.set_extracted(*extracted)
        elif self.ledger is None:
            # once: again, the ledger would be read from the modes the
            # first call gave the tree
            self.set_extracted(None)

    def set_extracted(self, path, ledger=None):
        """Take ``path`` as where this tarball's content now is, extracted
        by ``extract_self()`` or by whoever else ran ``extract_archive()``
        on it, and make it ready to be read and rewritten. A directory
        target is used where it is: ``path`` is then None.

        :param path:    The top directory of the extracted tarball
        :type path:     ``str`` or ``None``

        :param ledger:  What the tarball's members came with, as
                        ``extract_archive()`` read it; for a directory
                        target, it is read from the tree here
        :type ledger:   ``MemberLedger`` or ``None``
        """
        if path is not None:
            self.extracted_path = path
            # made for it alone by extract_archive()
            self.extraction_dir = os.path.dirname(path)
            self.is_extracted = True
            if self._tarobj is not None:
                # it cannot be pickled, and is not needed again
                with contextlib.suppress(Exception):
                    self._tarobj.close()
                self._tarobj = None
        else:
            self.extracted_path = self.archive_path
            if not self.read_only:
                self.remove_stale_copies()
        # before the permissions are changed for the cleaner's own use
        self.ledger = ledger or MemberLedger.from_tree(self.extracted_path)
        self.packed_dirs = self.load_packed_dirs()
        if self.cleaned_before:
            self.log_info("Cleaned by sos clean before: a value found in it "
                          "is taken for one")
        # if we're running as non-root (e.g. collector), then we can have a
        # situation where a particular path has insufficient permissions for
        # us to rewrite the contents and/or add it to the ending tarfile.
        # Unfortunately our only choice here is to change the permissions
        # that were preserved during report collection. A dry run only reads,
        # so it leaves a directory target exactly as it is
        if os.getuid() != 0 and (self.is_extracted or not self.read_only):
            self.log_debug('Verifying permissions of archive contents')
            # bits are added, and taken away again once the archive is
            # written, see SoSCleaner.restore_tree(); a link is not
            # followed, as what it points to may be outside the archive
            for dirname, dirs, files in self.walk():
                for name in dirs:
                    self._add_owner_bits(os.path.join(dirname, name),
                                         stat.S_IRWXU)
                for name in files:
                    self._add_owner_bits(os.path.join(dirname, name),
                                         stat.S_IRUSR | stat.S_IWUSR)
        if self.is_extracted or not self.read_only:
            self.unpack_dirs()
        self.log_debug(
            f"Extracted path is {os.path.basename(self.extracted_path)}")

    def remove_stale_copies(self):
        """Remove from a directory target the cleaned copies that a run
        killed before it could remove them left in it, as one stopped by
        SIGKILL or the OOM killer does: this run would clean them as files
        of the report and ship them. See ``FileEngine.remove_temps()``.
        """
        trashed = 0
        for dirname, _, names in os.walk(self.extracted_path):
            for name in names:
                if not STALE_COPY.fullmatch(name):
                    continue
                try:
                    os.remove(os.path.join(dirname, name))
                    trashed += 1
                except OSError as err:
                    self.log_debug(f"Could not remove {name}: "
                                   f"{error_text(err)}")
        if trashed:
            self.log_info(f"Removed {trashed} cleaned "
                          f"{'copy' if trashed == 1 else 'copies'} that an "
                          f"earlier run was stopped before it removed")

    def _add_owner_bits(self, path, bits):
        """Add the owner permission ``bits`` to ``path``, unless it is a
        link, so that the cleaner may read and rewrite it. A path this
        cannot be done to is warned of: a directory it leaves unlisted is
        then dropped, see ``drop_unlisted()``, and a file that cannot be
        read is removed as one that could not be obfuscated.
        """
        try:
            now = os.lstat(path)
            mode = stat.S_IMODE(now.st_mode)
            if stat.S_ISLNK(now.st_mode) or mode & bits == bits:
                return
            os.chmod(path, mode | bits)
        except OSError as err:
            rel = os.path.relpath(path, self.extracted_path)
            self.log_warn(f"Could not give the cleaner access to '{rel}': "
                          f"{error_text(err)}")

    def walk(self, top=None):
        """``os.walk()`` over the archive, or ``top`` in it, that notes in
        ``unlisted`` each directory it cannot list rather than pass it by.
        It never enters the cleaner's own scratch directory, which lies in
        the archive where sos collect --clean cleans the directory it
        collected into in place: the scanners remove what is there while
        the walk lists it, and none of it is the archive's.
        """
        hack_the_planet = os.path.normpath(
            os.path.join(self.tmpdir, 'cleaner')) if self.tmpdir else None
        for dirpath, dirs, files in os.walk(top or self.extracted_path,
                                            onerror=self.note_unlisted):
            if hack_the_planet is not None and 'cleaner' in dirs and \
                    os.path.normpath(dirpath) == \
                    os.path.dirname(hack_the_planet):
                dirs.remove('cleaner')
            yield dirpath, dirs, files

    def note_unlisted(self, err):
        """Note the directory a walk could not list for ``err``."""
        if err.filename:
            self.unlisted.add(err.filename)

    def drop_unlisted(self):
        """Remove each directory a walk could not list, as a file that
        could not be obfuscated, since nothing in it could be. A dry run
        of a directory target changes nothing, and warns of it.

        :raises CleanerFatalError: if one cannot be removed either, as one
                                   that is not empty cannot be: what it
                                   holds would stay as it is
        """
        unlisted, self.unlisted = sorted(self.unlisted), set()
        for path in unlisted:
            if not os.path.lexists(path):
                continue
            rel = os.path.relpath(path, self.extracted_path)
            if self.read_only and not self.is_extracted:
                self.log_warn(f"'{rel}' could not be listed, so nothing in "
                              "it is scanned")
                continue
            try:
                os.rmdir(path)
            except OSError as crash:
                raise CleanerFatalError(
                    f"'{rel}' could not be listed, so nothing in it could "
                    f"be obfuscated, and it could not be removed "
                    f"({error_text(crash)})"
                ) from crash
            self.log_warn(f"Removed '{rel}', as it could not be listed")
            self.engine.failed_files.append(f"{rel}/")

    def unpack_dirs(self, into=None):
        """Unpack each tarball of ``packed_dirs`` where sos report packed
        its directory from, so that its files are cleaned as every other
        file is, and ``repack_dirs()`` packs it again. One that cannot be
        unpacked stays as it is, and pass two removes it as a file that
        cannot be obfuscated.

        With ``into``, a scratch directory, each is unpacked there instead,
        as that directory of an archive whose root ``into`` is, and the
        archive is left as it is, as a dry run of a directory target needs,
        see ``ArchiveRun.shadow_packed()``. One that is in a directory
        unpacked there is taken from there.

        :returns:   Whether any was unpacked
        :rtype:     ``bool``

        :raises CleanerFatalError: if the system fails the unpacking
        """
        unpacked = False
        for rel_tar in self.packed_dirs:
            top = self.extracted_path
            if into is not None and \
                    os.path.lexists(os.path.join(into, rel_tar)):
                top = into
            root = os.path.realpath(top)
            path = os.path.join(top, rel_tar)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            if not os.path.realpath(path).startswith(root + os.sep):
                # through a directory of the archive that links out of it:
                # neither opened nor removed
                self.log_warn(f"'{rel_tar}' is not inside the archive: "
                              "left alone")
                continue
            rel_dir = rel_tar[:-len('.tar')]
            try:
                if into is None:
                    self._unpack_dir(path, rel_dir)
                else:
                    unpack_dir(path, into, rel_dir)
                if into is None or top == into:
                    os.remove(path)
            except Exception as err:
                if system_failure(err):
                    raise CleanerFatalError(
                        f"'{rel_tar}' could not be unpacked: "
                        f"{error_text(err)}"
                    ) from err
                done = 'scanned' if into is not None else 'obfuscated'
                self.log_info(f"'{rel_tar}' could not be unpacked to be "
                              f"{done}: {error_text(err)}")
                continue
            unpacked = True
            if into is None:
                self.unpacked_dirs.append(rel_dir)
        return unpacked

    def _unpack_dir(self, path, rel_dir):
        """Unpack the tarball at ``path`` as the directory ``rel_dir`` of
        the archive, see ``unpack_dir()``, and take what its members came
        with into the ledger.
        """
        self.ledger.take_in(unpack_dir(path, self.extracted_path, rel_dir),
                            rel_dir)

    def repack_dirs(self):
        """Pack each directory ``unpack_dirs()`` unpacked into a tarball
        again, as sos report packed it: uncompressed, beside the directory
        and named after it as cleaning left it, each member with what it
        came with. One that cannot be packed is left as the directory it
        is, obfuscated.

        :raises CleanerFatalError: if the system fails the packing
        """
        unpacked, self.unpacked_dirs = self.unpacked_dirs, []
        for rel_dir in unpacked:
            now = self.ledger.current(rel_dir)
            path = os.path.join(self.extracted_path, now)
            if os.path.islink(path) or not os.path.isdir(path):
                continue
            try:
                self._pack_dir(path, now)
            except CleanerFatalError:
                raise
            except Exception as err:
                if system_failure(err):
                    raise CleanerFatalError(
                        f"'{now}' could not be packed again: "
                        f"{error_text(err)}"
                    ) from err
                self.log_warn(f"'{now}' could not be packed again, and is "
                              f"left a directory: {error_text(err)}")
                continue
            self.ledger.note_rename(os.path.dirname(rel_dir),
                                    f"{os.path.basename(now)}.tar",
                                    f"{os.path.basename(rel_dir)}.tar")

    def _pack_dir(self, path, now):
        """Pack the directory at ``path``, ``now`` in the archive, into
        ``path``.tar, and remove it. A tarball packed part way is removed;
        one that is whole is kept, whatever becomes of the directory, see
        ``_remove_packed()``.
        """
        tar_path = f"{path}.tar"
        if os.path.lexists(tar_path):
            raise FileExistsError(f"'{now}.tar' is in the archive already")
        parent = os.path.dirname(now)

        def dressed(tarinfo):
            return self.ledger.dress(tarinfo,
                                     os.path.join(parent, tarinfo.name))

        try:
            with tarfile.open(tar_path, 'w') as tar:
                tar.add(path, arcname=os.path.basename(path), filter=dressed)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tar_path)
            raise
        self._remove_packed(path, now)

    def _remove_packed(self, path, now):
        """Remove the directory at ``path``, ``now`` in the archive, once
        it is packed: given the owner's bits first where its modes keep it,
        as ``remove_extracted_path()`` does. What is left of it, cleaned as
        the tarball is, stays beside it, and is warned of.

        :raises CleanerFatalError: if the system fails the removal
        """
        try:
            try:
                shutil.rmtree(path)
            except OSError:
                self._open_to_owner(path)
                shutil.rmtree(path)
        except OSError as err:
            if system_failure(err):
                raise CleanerFatalError(
                    f"'{now}' was packed again, but could not be removed: "
                    f"{error_text(err)}") from err
            self.log_warn(f"'{now}' was packed again, but what is left of "
                          f"the directory could not be removed and is "
                          f"beside '{now}.tar': {error_text(err)}")

    def _open_to_owner(self, path):
        """Give the owner every bit of the directory at ``path`` and of
        each one in it, so that what is in them can be removed."""
        self._add_owner_bits(path, stat.S_IRWXU)
        for dirname, dirs, _ in os.walk(path):
            for name in dirs:
                self._add_owner_bits(os.path.join(dirname, name),
                                     stat.S_IRWXU)

    def rename_top_dir(self, new_name):
        """Rename the top-level directory to new_name, which should be an
        obfuscated string that scrubs the hostname from the top-level dir
        which would be named after the unobfuscated sos report
        """
        _path = os.path.join(os.path.dirname(self.extracted_path), new_name)
        self.archive_name = new_name
        os.rename(self.extracted_path, _path)
        self.extracted_path = _path

    def get_compression(self):
        """Return the compression type used by the archive, if any. This is
        then used by SoSCleaner to generate a policy-derived compression
        command to repack the archive
        """
        if self.is_tarfile:
            if self.archive_path.endswith('xz'):
                return 'xz'
            return 'gz'
        return None

    def build_tar_file(self, method, threads=1):
        """Pack the extracted archive as a tarfile to then be re-compressed

        :param threads:     How many threads compress an xz archive, see
                            ``BlockXZFile``
        :type threads:      ``int``
        """
        tarpath = self.extracted_path
        if not tarpath.endswith('-obfuscated'):
            tarpath += '-obfuscated'
        tarpath += '.tar'
        if method:
            tarpath += f".{method}"
        self.log_debug(f"Building tar file {os.path.basename(tarpath)}")
        if method == 'xz':
            with BlockXZFile(tarpath, threads, preset=3) as packed, \
                    tarfile.open(tarpath, mode='w', fileobj=packed) as tar:
                self._add_tree(tar)
        elif method:
            with tarfile.open(tarpath, mode=f"w:{method}",
                              compresslevel=6) as tar:
                self._add_tree(tar)
        else:
            with tarfile.open(tarpath, mode='w') as tar:
                self._add_tree(tar)
        return tarpath

    def _add_tree(self, tar):
        if self.ledger is None:
            self.ledger = MemberLedger()
        self._link_again()
        top = os.path.split(self.archive_name)[1]
        tar.add(self.extracted_path, arcname=top,
                filter=lambda member: self._dressed(member, top))

    def _link_again(self):
        """Make the names of a file that came as hard links one file again
        where each was cleaned to the same bytes, so that what is written
        has them as hard links, as it came: a name cleaning changed was
        given a file of its own. One cleaned to other bytes, as a name a
        parser skips may be, stays a file of its own.
        """
        links = self.ledger.hard_links()
        if not links:
            return
        spare = tempfile.mkdtemp(prefix='.sos-link-',
                                 dir=os.path.dirname(self.extracted_path))
        part = os.path.join(spare, 'link')
        try:
            for link, hal in links:
                here = os.path.join(self.extracted_path, link)
                there = os.path.join(self.extracted_path, hal)
                try:
                    if _same_bytes(here, there):
                        os.link(there, part)
                        os.replace(part, here)
                except OSError as err:
                    self.log_debug(f"'{link}' is written as a file of its "
                                   f"own, not a link to '{hal}': "
                                   f"{error_text(err)}")
        finally:
            shutil.rmtree(spare, ignore_errors=True)

    def _dressed(self, member, top):
        """A filter for ``TarFile.add()``: give the member what the member
        it was made from came with, see ``MemberLedger.dress()``. tarfile
        would give it what it has on disk, which extraction changed, and
        the owner names this machine gives the ids.
        """
        return self.ledger.dress(member, member.name[len(top) + 1:])

    def compress(self, method, threads=1):
        """Execute the compression command, and set the appropriate final
        archive path for later reference by SoSCleaner on a per-archive basis
        """
        try:
            self.final_archive_path = self.build_tar_file(method, threads)
        except Exception as err:
            self.log_debug(f"Exception while re-compressing archive: "
                           f"{error_text(err)}")
            raise
        self.log_debug(
            f"Compressed to {os.path.basename(self.final_archive_path)}")
        try:
            self.remove_extracted_path()
        except Exception as err:
            self.log_debug(f"Failed to remove extraction directory: "
                           f"{error_text(err)}")
            self.report_msg('Failed to remove temporary extraction directory')

    def remove_extracted_path(self):
        """After the tarball has been re-compressed, remove the extracted path
        so that we don't take up that duplicate space any longer during
        execution
        """
        try:
            self.log_debug(
                f"Removing {os.path.basename(self.extracted_path)}")
            shutil.rmtree(self.extracted_path)
        except OSError:
            if os.path.isfile(self.extracted_path):
                os.remove(self.extracted_path)
                return
            # a directory whose mode keeps what is in it from being removed
            self._open_to_owner(self.extracted_path)
            shutil.rmtree(self.extracted_path)

    def remove_extraction_dir(self):
        """Remove the directory ``extract_archive()`` made for the tarball,
        with whatever is left in it, as a tarball packed part way.
        """
        where = self.extraction_dir
        if where and os.path.dirname(where) == \
                os.path.join(self.tmpdir, 'cleaner'):
            shutil.rmtree(where, ignore_errors=True)
        self.extraction_dir = None

    def extract_self(self):
        """Extract an archive into our tmpdir so that we may inspect it or
        iterate through its contents for obfuscation, in a child process
        that a cancel or a SIGTERM stops at once, see ``Children.run()``.

        :returns:   What ``extract_archive()`` returns
        """
        return Children().run(extract_archive,
                              (self.archive_path, self.tmpdir))

    def get_symlinks(self):
        """Iterator for a list of symlinks in the archive"""
        for dirname, dirs, files in self.walk():
            for _dir in dirs:
                _dirpath = os.path.join(dirname, _dir)
                if os.path.islink(_dirpath):
                    yield _dirpath
            for filename in files:
                _fname = os.path.join(dirname, filename)
                if os.path.islink(_fname):
                    yield _fname

    def get_files(self):
        """Iterator for a list of files in the archive, to allow clean to
        iterate over.

        Will not include symlinks, as those are handled separately
        """
        for dirname, _, files in self.walk():
            for filename in files:
                _fname = os.path.join(dirname, filename.lstrip('/'))
                if not os.path.islink(_fname):
                    yield _fname

    def get_directory_list(self):
        """Return a list of all directories within the archive"""
        dir_list = []
        for dirname, _, _ in self.walk():
            dir_list.append(dirname)
        return dir_list

    def update_sub_count(self, count):
        """Called when a file has finished being parsed and used to track
        total substitutions made and number of files that had changes made
        """
        self.files_obfuscated_count += 1
        self.total_sub_count += count

    def get_file_path(self, fname):
        """Return the filepath of a specific file within the archive so that
        it may be selectively inspected if it exists
        """
        _path = os.path.join(self.extracted_path, fname.lstrip('/'))
        return _path if os.path.exists(_path) else ''

    def should_skip_file(self, filename):
        """Checks the provided filename against a list of filepaths to not
        perform obfuscation on, as defined in self.skip_list

        Positional arguments:

            :param filename str:        Filename relative to the extracted
                                        archive root
        """

        path = self.get_file_path(filename)
        if not (os.path.isfile(path) or os.path.islink(path) or
                _is_fifo(path)):
            self.log_debug(
                f"{filename} isn't a file or link, skipping obfuscation."
            )
            return True

        if filename in self.cleaned_archives:
            self.log_debug(f"{filename} was obfuscated on its own, skipping.")
            return True

        for _skip in self.skip_list:
            if filename.startswith(_skip) or re.match(_skip, filename):
                self.log_debug(
                    f"{filename} is in skip list, skipping obfuscation."
                )
                return True
        return False

    def should_remove_file(self, fname):
        """Determine if the file should be removed or not, due to an inability
        to reliably obfuscate that file based on the filename.

        :param fname:       Filename relative to the extracted archive root
        :type fname:        ``str``

        :returns:   ``True`` if the file cannot be reliably obfuscated
        :rtype:     ``bool``
        """
        # removed if they start as a compressed file or a tarball does: a
        # text file so named is read as any other
        compressed_names = [
            r'.*\.gz$',  # TODO: support flat gz/xz extraction
            r'.*\.xz$',
            r'.*\.bzip2$',
            r'.*\.tar\..*',  # TODO: support archive unpacking
            r'.*\.txz$',
            r'.*\.tgz$',
        ]
        obvious_removes = [
            r'.*\.bin$',
            r'.*\.journal$',
            r'.*\~$'
        ]

        # if the filename matches, it is obvious we can remove them without
        # doing the read test
        for _arc_reg in obvious_removes:
            if re.match(_arc_reg, fname):
                return True

        _full_path = self.get_file_path(fname)
        if any(re.match(_arc_reg, fname) for _arc_reg in compressed_names) \
                and _is_compressed(_full_path):
            return True
        if os.path.isfile(_full_path):
            return is_binary(_full_path)
        # don't fail on dir-level symlinks
        return False

    def _manifest(self):
        """The archive's manifest, or {} where it has none that reads."""
        content = self.get_file_content(MANIFEST)
        if not content:
            return {}
        try:
            manifest = json.loads(content)
        except ValueError as err:
            self.log_debug(f"Could not read the manifest: {err}")
            return {}
        return manifest if isinstance(manifest, dict) else {}

    def latest_manifest(self):
        """The archive's manifest, or that of the ``sos report --clean`` or
        ``sos collect --clean`` that makes it, see ``given_manifest``."""
        manifest = self._manifest()
        if not manifest and self.given_manifest:
            manifest = json.loads(self.given_manifest)
        return manifest

    @property
    def cleaned_before(self):
        """Whether sos clean has cleaned the archive before, as a section
        of the cleaner's in its manifest says: 'sos report --clean' and
        'sos collect --clean' write one, and sos clean adds one to the
        manifest of an archive it cleans, see ``note_cleaned()``. Only in
        such an archive is a text equal to a value taken for one, see
        ``SoSMap.taken_as_fake()``. Read once, before the archive is
        cleaned.
        """
        if self._cleaned_before is None:
            components = self._manifest().get('components')
            self._cleaned_before = (isinstance(components, dict) and
                                    'cleaner' in components)
        return self._cleaned_before

    def note_cleaned(self):
        """Add a section of the cleaner's to the manifest of the archive,
        where it has one without: once pass two has cleaned it, or, for a
        directory cleaned where it is, before pass two writes to it, as a
        run that stops part way leaves values in it. A later run then
        takes the values in the archive for values, see
        ``cleaned_before``.
        """
        path = os.path.join(self.extracted_path, MANIFEST)
        if os.path.islink(os.path.dirname(path)) or os.path.islink(path) \
                or not os.path.isfile(path):
            return
        manifest = self._manifest()
        components = manifest.get('components')
        if not isinstance(components, dict) or 'cleaner' in components:
            return
        components['cleaner'] = {'cleaned_by': 'sos clean',
                                 'version': __version__}
        tmp = None
        try:
            # beside it, then in its place, so that a full disk leaves the
            # manifest as it was
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path),
                                       prefix='.manifest-')
            with os.fdopen(fd, 'w', encoding='utf-8') as technotronic:
                json.dump(manifest, technotronic, indent=4)
            old = os.stat(path)
            os.chmod(tmp, stat.S_IMODE(old.st_mode))
            with contextlib.suppress(PermissionError):
                os.chown(tmp, old.st_uid, old.st_gid)
            os.replace(tmp, path)
        except OSError as err:
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
            if system_failure(err):
                raise CleanerFatalError(
                    f"could not write {MANIFEST}: {error_text(err)}") from err
            self.log_info(f"Could not note the cleaning in {MANIFEST}: "
                          f"{error_text(err)}")

    def load_packed_dirs(self):
        """Load the list of directories the report '--pack-dir' option packed
        into tarballs, as recorded in the archive's manifest, and translate
        each into the archive-relative path of its tarball (e.g. ``/proc/fs``
        becomes ``proc/fs.tar``).

        Archives without a manifest, or whose manifest predates the pack-dir
        feature, yield an empty list, meaning no tarball is treated as
        packed-dir output.

        :returns:   Archive-relative paths of packed directory tarballs
        :rtype:     ``list``
        """
        manifest = self._manifest()
        if not manifest:
            return []
        try:
            report_md = manifest['components']['report']
            listed = [str(path) for path in report_md.get('packed_dirs', [])]
        except Exception as err:
            self.log_debug(f"Could not load packed_dirs from manifest: "
                           f"{error_text(err)}")
            return []
        rel_tars = []
        for path in listed:
            rel = os.path.normpath(path.strip(os.sep))
            if rel in ('.', '..') or rel.startswith(('..' + os.sep, os.sep)):
                # sos report records the directories of the host it
                # packed, which are inside the archive
                self.log_warn(f"packed directory '{path}' in the manifest "
                              "is not inside the archive: left alone")
                continue
            rel_tars.append(f"{rel}.tar")
        return rel_tars

    def is_packed_dir_tarball(self, rel_name):
        """Determine if the file is a tarball produced by the report
        '--pack-dir' option, which collapses a collected directory tree into a
        single archive member (e.g. ``/proc/fs`` becomes ``proc/fs.tar``),
        recording it in the manifest's ``packed_dirs`` list.

        Such a tarball holds collected data the user asked to retain, so it
        is unpacked, cleaned and packed again, see ``unpack_dirs()``; one
        still packed when it is classified could not be unpacked. Tarballs
        not listed in the manifest are ordinary collected files and are
        left to the normal removal logic.

        :param rel_name:    Path of the file relative to the archive root
        :type rel_name:     ``str``

        :returns:   ``True`` if the file is a packed directory tarball
        :rtype:     ``bool``
        """
        return rel_name in self.packed_dirs

# vim: set et ts=4 sw=4 :
