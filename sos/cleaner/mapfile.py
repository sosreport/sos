# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import contextlib
import errno
import fcntl
import filecmp
import hashlib
import json
import os
import shutil
import stat
import tempfile
import time

from datetime import datetime

from sos.cleaner.exceptions import MappingLockError

FORMAT = 2

# a held flock belongs to a live process, since the kernel drops it when
# its holder dies; a run holds it while a round gives out values, for
# minutes in a round of millions of new items, so only a far longer wait
# means a hung run
LOCK_TIMEOUT = 600
LOCK_RETRY = 0.2
# a wait this long is said, with the holder's PID
LOCK_NOTICE = 10
# names a backup of one reason may take in one second, see _new_backup()
BACKUP_TRIES = 10
# bytes read at a time to compare a file with a backup
BLOCK = 1 << 16


def log_text(text, path):
    """``text`` as the sos log may hold it, with the directory of ``path``,
    a mapping file, cut from every path in it: the file, its lock, its
    backups and its cache are named by their base names, as the log ships
    in a report or collect. The console of a run of sos clean keeps them.
    """
    head = os.path.join(os.path.dirname(path), '')
    # of a file in '/', every path keeps its whole name
    return text if head == os.sep else text.replace(head, '')


def _open_no_link(path, mode='rb', encoding=None):
    """The file at ``path``, opened for reading as ``open()`` opens one,
    with no link followed at ``path``: a link put there once the path was
    checked is not followed. The descriptor is closed if ``open()`` fails
    on it, as for a directory put there.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return open(fd, mode, encoding=encoding)
    except BaseException:
        os.close(fd)
        raise


class MapFile:
    """One mapping file on disk.

    A format 2 file is a JSON object whose top-level ``format`` key holds the
    integer format number and whose ``maps`` object holds the sections. Each
    section is owned by one map and shaped as ``{"version": N, "entries":
    {...}}``, plus any container-level keys the map defines. Sections no map
    claims are kept and written back untouched, so a file from a newer
    release that adds a map survives a run of this one. The sections sit one
    level down so that a release older than the format, which reads each
    map's key at the top level, finds none of them and starts fresh instead
    of failing on entries it cannot read.

    A file without a usable ``format`` key was written by a release that
    predates the format; such a file is copied to a dated backup beside it
    and treated as fresh, since its sections cannot be interpreted per map.
    The ``cleaner_cache`` directory beside it is moved aside with it. A
    file whose ``format`` is not an integer, which no release writes, and
    one that is not JSON at all are backed up and treated as fresh the same
    way. A file with a higher format number comes from a newer release: it
    is not loaded and never written, see ``round()``. A section of a
    higher version than its map's comes from a newer release too: its map
    starts fresh, and the section is carried forward as it is, as one no
    map claims is, see ``newer_version()``.

    A path that is a symbolic link is followed, so the file it names is the
    one locked and replaced: with default_mapping linked to
    /srv/gibson/mapping, the lock is /srv/gibson/mapping.lock. A file with
    more than one hard link is read but never written, see ``write()``:
    runs naming it by two of its names would lock it apart.

    :param path:        The mapping file to read and write
    :type path:         ``str``

    :param log:         Called as ``log(level, msg)`` with a ``logging``
                        level name for every notice the file raises
    :type log:          callable

    :param explicit:    True when the user named this file on the command
                        line, which raises the notice of a discarded
                        section from info to warning
    :type explicit:     ``bool``

    :param read_only:   True for a run that never writes this file, a dry
                        run or one with ``--no-update``: a file that cannot
                        be loaded is left as it is rather than backed up
    :type read_only:    ``bool``

    Top-level keys other than ``format`` and ``maps``, such as the
    ``dry_run`` summary a dry run writes beside its proposed sections, are
    dropped on reading, so they are never carried into a file this one
    writes.
    """

    def __init__(self, path, log=None, explicit=False, read_only=False,
                 resolve=True):
        self.path = os.path.realpath(path) if resolve else path
        self._log = log or (lambda level, msg: None)
        self.explicit = explicit
        self.read_only = read_only
        self.sections = {}
        self.backup_path = None
        # the format number of a file from a newer release, once read
        self.newer_format = None
        # why a backup this file needed could not be made, see backup()
        self.unbacked = None
        # why the file could not be read, see read()
        self.unread = None
        # sections a map could not load, by key, as read: once the file is
        # backed up, the run's own take their place rather than being merged
        # into them, so long as they are still as read
        self.replaced = {}
        # the SHA-256 of the content this run last read whole or wrote,
        # and whether a round found the file still holds it, see round()
        self.digest = None
        self.unchanged = False

    def log(self, level, msg):
        self._log(level, msg)

    def for_log(self, text):
        """``text`` as the sos log may hold it, see ``log_text()``"""
        return log_text(text, self.path)

    @property
    def notice_level(self):
        """The level for notices about data this file loses: a warning when
        the user named the file, info for the default file.
        """
        return 'warning' if self.explicit else 'info'

    def read(self, locked=False):
        """Load the file. Afterward ``sections`` holds every section found,
        none for a file that contributed nothing, and ``backup_path`` names
        the backup taken for a reset, if any. With
        ``locked``, as a run that may write the file reads it at its start,
        the read of a file that is there, and any reset, hold the lock, so
        that no other run resets the file at the same time.

        A missing or empty file contributes nothing, with no notice. A file
        that is not JSON, or has no usable format number, is backed up, a
        notice names both paths, and it contributes nothing. Nor does a
        file of a newer format, and ``newer_format`` holds its number, or
        one that cannot be read, as one this user may not read: ``unread``
        says why.
        Neither is ever written, since writing it would lose what it holds,
        and both are ``read_only`` from then on.
        """
        check_kind(self.path)
        if locked and not self.read_only and os.path.exists(self.path):
            with self.lock(optional=True):
                self._read()
        else:
            self._read()

    def _read(self):
        self.sections = {}
        self.digest = None
        self.newer_format = None
        if not os.path.exists(self.path) or os.path.getsize(self.path) == 0:
            return
        try:
            # a link put at the path once it was resolved is not followed
            with _open_no_link(self.path) as mf:
                ramon = mf.read()
            content = json.loads(ramon.decode('utf-8'))
        except ValueError:
            # not JSON, or not text
            self._reset('malformed', 'error', 'cannot be parsed')
            return
        except OSError as err:
            self.unread = err.strerror or str(err)
            self.read_only = True
            self.log(
                'error',
                f"Mapping file {self.path} could not be read: {self.unread}. "
                f"It is left as it is and this run does not update it."
            )
            return
        number = content.get('format') if isinstance(content, dict) else None
        # a JSON true is an int to Python
        if number is not None and (not isinstance(number, int) or
                                   isinstance(number, bool)):
            self._reset('format1', 'warning',
                        'has a "format" marker that is not an integer, '
                        'which no release of sos writes, and cannot be '
                        'loaded')
            return
        if number is None or number < FORMAT:
            # a warning for the default file too: the first run after an
            # upgrade starts fresh values, and that must not pass unseen
            self._reset('format1', 'warning',
                        f"predates mapping format {FORMAT} and cannot be "
                        f"loaded")
            return
        if number > FORMAT:
            self.newer_format = number
            self.read_only = True
            self.log(
                'warning',
                f"Mapping file {self.path} has mapping format {number}, "
                f"written by a newer release of sos than this one, which "
                f"reads format {FORMAT}. It is left as it is and none of "
                f"its values are used."
            )
            return
        maps = content.get('maps', {})
        if not isinstance(maps, dict):
            self._reset('malformed', 'error', 'cannot be parsed')
            return
        self.sections = dict(maps)
        self.digest = hashlib.sha256(ramon).digest()

    def _reset(self, reason, level, problem):
        """Back up a file that cannot be loaded, unless it is read-only,
        and say at ``level`` what became of it.
        """
        if self.read_only:
            self.log(
                level,
                f"Mapping file {self.path} {problem}. It was left as it is "
                f"and none of its values are used."
            )
            return
        if self.backup(reason) is None:
            # backup() said why, and that the file is left alone
            return
        self.log(
            level,
            f"Mapping file {self.path} {problem}. It was backed up to "
            f"{self.backup_path} and a fresh mapping file will be written "
            f"in its place; obfuscation of this run will not correlate "
            f"with earlier runs."
        )

    def backup(self, reason, move_cache=True, again=False):
        """Copy the file to ``<path>.<timestamp>.<reason>.bak`` once. Later
        calls return the path of the backup already made, so a run takes one
        backup however many sections it discards; with ``again``, for a file
        another run changed since, they make another. With ``move_cache`` the
        whole ``cleaner_cache`` directory beside the file is moved to a
        matching name. A read-only file is not backed up. The backup
        holds real values, so only its owner can read it, and it is never
        written through a link someone left at its name. A backup of the
        same content and reason that this user made already, as an earlier
        run made of a file it could not rewrite, is taken for this one.

        A backup that cannot be made, as in a directory this run may not
        write, leaves the file as it is for the rest of the run: it is
        never written, since writing it would lose what it holds, and the
        run goes on without updating it.

        :returns: The backup path, or None for a read-only file or one
                  that could not be backed up
        :rtype: ``str``
        """
        if self.read_only:
            return None
        if self.backup_path and not again:
            return self.backup_path
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        backup_path = f"{self.path}.{stamp}.{reason}.bak"
        # the open flags, OR'd together: write only and create, failing
        # if anything is at the path already (O_EXCL), a link included,
        # and never following a link (O_NOFOLLOW)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        made = False
        try:
            # a link put at the path once it was resolved is not followed
            with _open_no_link(self.path) as src:
                if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                    raise OSError(errno.EINVAL, "not a regular file")
                made_before = self._backed_up(reason, src)
                if made_before is not None:
                    self.backup_path = made_before
                    return self.backup_path
                fd, backup_path, stamp = self._new_backup(
                    reason, stamp, flags)
                made = True
                with os.fdopen(fd, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
        except OSError as err:
            if made:
                try:
                    os.remove(backup_path)
                except OSError:
                    # what failed the backup is reported below
                    pass
            self.unbacked = err.strerror or str(err)
            self.read_only = True
            self.log(
                'warning',
                f"Mapping file {self.path} could not be backed up to "
                f"{backup_path}: {self.unbacked}. It is left as it is and "
                f"this run does not update it."
            )
            return None
        self.backup_path = backup_path
        cache_dir = os.path.join(os.path.dirname(self.path), 'cleaner_cache')
        if move_cache and os.path.isdir(cache_dir):
            try:
                os.rename(cache_dir, f"{cache_dir}.{stamp}.{reason}.bak")
            except OSError as err:
                # nothing reads it any more, so it may stay where it is
                self.log('info', f"Could not move {cache_dir} aside: {err}")
        return self.backup_path

    def _new_backup(self, reason, stamp, flags):
        """Create the backup for ``reason`` under a name no other file
        has: ``stamp``'s, then with this process's PID added, as when
        another run backed the file up in the same second, then with a
        count as well, as when this run did, for a few tries.

        :returns: ``(fd, path, stamp)`` of the file made
        :raises OSError: if every name is taken, or the file cannot be made
        """
        stamps = [stamp, f"{stamp}.{os.getpid()}"] + [
            f"{stamp}.{os.getpid()}.{count}"
            for count in range(1, BACKUP_TRIES)]
        for tried in stamps:
            path = f"{self.path}.{tried}.{reason}.bak"
            try:
                return os.open(path, flags, 0o600), path, tried
            except FileExistsError:
                continue
        raise FileExistsError(errno.EEXIST, "every backup name is taken",
                              path)

    def _backed_up(self, reason, src):
        """The first backup ``backup()`` would name for ``reason`` that
        holds what the file, open as ``src``, holds now and is this user's
        own regular file, or None where there is none.
        """
        directory = os.path.dirname(self.path) or '.'
        prefix = f"{os.path.basename(self.path)}."
        suffix = f".{reason}.bak"
        try:
            names = sorted(os.listdir(directory))
            size = os.fstat(src.fileno()).st_size
        except OSError:
            return None
        for name in names:
            if not (name.startswith(prefix) and name.endswith(suffix)):
                continue
            path = os.path.join(directory, name)
            try:
                made = os.lstat(path)
                if stat.S_ISREG(made.st_mode) and \
                        made.st_uid == os.geteuid() and \
                        made.st_size == size and \
                        _same_content(src, path):
                    return path
            except OSError:
                continue
            finally:
                src.seek(0)
        return None

    def matches_disk(self):
        """Whether the file on disk holds what this one last read or
        wrote, so that no other run has written it since"""
        if self.digest is None:
            return False
        try:
            with _open_no_link(self.path) as mf:
                return hashlib.sha256(mf.read()).digest() == self.digest
        except OSError:
            return False

    def section(self, key):
        """The section stored under ``key``, or None if the file has none."""
        return self.sections.get(key)

    def write(self, sections, path=None, extra=None):
        """Write a format 2 file holding ``sections`` and every section read
        from disk that ``sections`` does not replace, so maps that did not
        run this time and sections no map claims are carried forward
        verbatim. ``sections`` are written in their order, the cleaner's
        parsers', then the rest in the order they were read. The content
        is written to a temporary file in the destination directory and
        renamed over the target, so a reader never sees a partial file.

        The mapping file keeps the mode, owner and group of the file it
        replaces, unless that file is another user's in a directory anyone
        may write to, see ``foreign()``. A mapping file with more than one
        hard link is not written at all: a replace would part it from its
        other names, and a write in place could leave it half written. Any
        other path, as a private map's, is this user's alone, mode 0600,
        whatever was there before.

        :raises OSError: when the mapping file has become a symbolic link
                         or has more than one hard link

        :param sections:    ``{key: section}`` to write
        :type sections:     ``dict``

        :param path:        Destination other than this file, written as
                            this user's alone
        :type path:         ``str``

        :param extra:       Top-level keys to write beside ``maps``, which
                            no reader of this format loads
        :type extra:        ``dict``

        :returns: The path written
        :rtype: ``str``
        """
        path = path or self.path
        maps = dict(sections)
        for key, section in self.sections.items():
            maps.setdefault(key, section)
        content = {'format': FORMAT, 'maps': maps}
        content.update(extra or {})
        text = json.dumps(content, indent=4)
        old = None
        if path == self.path:
            try:
                old = os.lstat(path)
            except FileNotFoundError:
                # no file to keep the mode and owner of
                pass
            if old is not None and stat.S_ISLNK(old.st_mode):
                raise OSError(f"{path} has become a link, so it is not "
                              f"rewritten")
            if old is not None and old.st_nlink > 1:
                raise OSError(hard_linked(path))
            if old is not None and foreign(path, old):
                old = None
        if path == self.path:
            # unknown while the write may be half done
            self.digest = None
        dest_dir = os.path.dirname(path) or '.'
        tmp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                          dir=dest_dir, prefix='.mapfile-',
                                          delete=False)
        try:
            with tmp:
                tmp.write(text)
                # on disk before it takes the old file's place, or a crash
                # could leave an empty file there
                tmp.flush()
                os.fsync(tmp.fileno())
                if old is not None:
                    # with the old file's permissions, and its owner and
                    # group where this user may give them, so that a map
                    # a group shares stays shared
                    os.fchmod(tmp.fileno(), stat.S_IMODE(old.st_mode))
                    _give(tmp.fileno(), old)
                    _copy_acl(path, tmp.fileno())
            os.replace(tmp.name, path)
        except BaseException:
            try:
                os.unlink(tmp.name)
            except OSError:
                # the error that ended the write is raised
                pass
            raise
        self._wrote(path, text)
        return path

    def _wrote(self, path, text):
        """Note the digest of ``text``, written to ``path``, if that is
        this file."""
        if path == self.path:
            self.digest = hashlib.sha256(text.encode('utf-8')).digest()

    @property
    def lock_path(self):
        """The sidecar file every commit locks. The lock is never taken on
        the map itself: a commit replaces the map, and a process already
        waiting on the old one would then hold a lock on a file nobody
        reads.
        """
        return f"{self.path}.lock"

    @contextlib.contextmanager
    def lock(self, optional=False):
        """Hold the sidecar lock, with this process's PID written in it,
        for the duration of the ``with`` block.

        :param optional:    Run the block without the lock if the lock
                            file cannot be opened, as where this user may
                            not write; a round then fails on it instead
        :type optional:     ``bool``

        A wait of ``LOCK_NOTICE`` seconds is said once, as a warning, so
        that the run is not silent while another one's round goes on.

        :raises MappingLockError: when the lock stays held for
                                  ``LOCK_TIMEOUT`` seconds
        :raises OSError: when the lock file is a link, not a regular file
                         or a file with another name, which this would
                         otherwise truncate
        """
        # read and write, created if missing; O_NOFOLLOW makes the open
        # fail on a link rather than follow it
        try:
            fd = os.open(self.lock_path,
                         os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError:
            if not optional:
                raise
            fd = None
        if fd is None:
            yield
            return
        try:
            held = os.fstat(fd)
            if not stat.S_ISREG(held.st_mode):
                raise OSError(f"{self.lock_path} is not a regular file")
            if held.st_nlink != 1:
                raise OSError(f"{self.lock_path} is a hard link to another "
                              f"file")
            if held.st_uid == os.geteuid():
                self._share_lock(fd, held)
            began = time.monotonic()
            said = False
            while True:
                try:
                    # an exclusive lock, without blocking (LOCK_NB): while
                    # another process holds it this raises at once, so the
                    # wait can time out
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    waited = time.monotonic() - began
                    holder = os.pread(fd, 32, 0).decode(
                        errors='replace').strip() or 'unknown'
                    if waited >= LOCK_NOTICE and not said:
                        said = True
                        self.log('warning',
                                 f"Waiting for {self.lock_path}, held by PID "
                                 f"{holder}, which is reading or updating "
                                 f"{self.path}; this run gives up after "
                                 f"{LOCK_TIMEOUT} seconds of waiting")
                    if waited >= LOCK_TIMEOUT:
                        raise MappingLockError(
                            f"timed out after {LOCK_TIMEOUT} seconds "
                            f"waiting for {self.lock_path}, held by PID "
                            f"{holder}"
                        ) from None
                    time.sleep(LOCK_RETRY)
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{os.getpid()}\n".encode(), 0)
            yield
        finally:
            # closing the descriptor releases the lock
            os.close(fd)

    def _share_lock(self, fd, held):
        """Let whoever may write the map open its lock as well: the read
        and write bits of the map's group and others, and its group."""
        try:
            ellingson = os.stat(self.path)
        except FileNotFoundError:
            return
        if foreign(self.path, ellingson):
            return
        mode = 0o600 | (stat.S_IMODE(ellingson.st_mode) & 0o066)
        if stat.S_IMODE(held.st_mode) != mode:
            os.fchmod(fd, mode)
        _give(fd, ellingson, owner=False)

    @contextlib.contextmanager
    def round(self, export, merge_entry=None):
        """An allocation round: hold the sidecar lock, read the file as
        other runs have left it and yield its sections, then merge what
        ``export()`` returns into them and write the result before the lock
        is released, so runs sharing the file never lose each other's
        entries. What is on disk wins for a key both hold. Nothing is
        written if the block raises.

        :param export:  Called at the end for ``{key: section}`` this run
                        holds
        :type export:   callable

        :param merge_entry: By section key, how its map merges an entry
                            both hold, see ``merge_section()``
        :type merge_entry:  ``dict``

        :raises OSError: when the file's directory or lock cannot be made,
                         or the file is of a newer format or could not be
                         read or backed up, which this release must not
                         rewrite
        """
        if self.unread:
            raise OSError(f"{self.path} could not be read ({self.unread}), "
                          f"so it is not rewritten")
        if self.unbacked:
            raise OSError(f"{self.path} could not be backed up "
                          f"({self.unbacked}), so it is not rewritten")
        try:
            mapped = os.lstat(self.path)
        except FileNotFoundError:
            mapped = None
        if mapped is not None and stat.S_ISLNK(mapped.st_mode):
            # the path was resolved as the run started
            raise OSError(f"{self.path} has become a link, so it is not "
                          f"rewritten")
        if mapped is not None and mapped.st_nlink > 1:
            raise OSError(hard_linked(self.path))
        if mapped is not None and (
                not os.access(self.path, os.W_OK) or
                not stat.S_IMODE(mapped.st_mode) & 0o222):
            raise OSError(f"{self.path} is read-only, so it is not "
                          f"rewritten")
        if mapped is not None and foreign(self.path, mapped):
            self.log('warning',
                     f"Mapping file {self.path} belongs to another user and "
                     f"is in a directory anyone may write to, so it is "
                     f"written as this user's alone, mode 0600, rather than "
                     f"with its mode and owner")
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        with self.lock():
            # a file this run already backed up and reported is neither
            # backed up nor reported again, while it holds what was backed
            # up: one another run has written since is a new file
            known = self.backup_path is not None and \
                _same_file(self.path, self.backup_path)
            disk = MapFile(self.path, log=None if known else self._log,
                           explicit=self.explicit, read_only=known,
                           resolve=False)
            disk.read()
            if disk.unread is not None:
                raise OSError(f"{self.path} could not be read "
                              f"({disk.unread}), so it is not rewritten")
            if disk.unbacked is not None:
                raise OSError(f"{self.path} could not be backed up "
                              f"({disk.unbacked}), so it is not rewritten")
            if disk.newer_format is not None:
                raise OSError(
                    f"{self.path} has mapping format {disk.newer_format}, "
                    f"newer than this release writes")
            # where the file holds what this run last read or wrote, no
            # other run committed anything since
            self.unchanged = disk.digest is not None and \
                disk.digest == self.digest
            yield disk.sections
            merged = {}
            for key, section in export().items():
                theirs = disk.section(key)
                if newer_version(theirs, section['version']):
                    # a newer release's, which write() carries as it is
                    continue
                if key in self.replaced and theirs == self.replaced[key]:
                    theirs = None
                merged[key] = merge_section(
                    theirs, section, (merge_entry or {}).get(key))
            disk.write(merged)
            self.digest = disk.digest


def _same_content(src, path):
    """Whether the open file ``src`` holds what the file at ``path``
    does, read from where ``src`` stands, with no link followed at
    ``path``"""
    with _open_no_link(path) as plague:
        while True:
            ours = src.read(BLOCK)
            if ours != plague.read(BLOCK):
                return False
            if not ours:
                return True


def _same_file(path, other):
    """Whether the files at ``path`` and ``other`` hold the same bytes;
    False if either cannot be read"""
    try:
        return filecmp.cmp(path, other, shallow=False)
    except OSError:
        return False


def hard_linked(path):
    """Why the mapping file at ``path``, which has more than one hard
    link, is not rewritten"""
    return (f"{path} has more than one hard link, so it is not rewritten; "
            f"keep one name for it, and point any other at it with a "
            f"symbolic link")


def check_kind(path):
    """Raise an ``OSError`` if ``path``, a mapping file, is there and is no
    regular file: a directory, or a device, FIFO or socket, which a write
    would replace with a file holding the map, and a read could wait on.
    Or if it is a link that another user than root and this one made, or
    one in a directory anyone may write to: the map would be written to
    a file of that user's choosing, which the kernel's protection of links
    in such directories does not stop, as the path is resolved first.

    :param path:    The path as given, links followed
    :type path:     ``str``
    """
    try:
        paul_cook = os.lstat(path)
    except OSError:
        paul_cook = None
    if paul_cook is not None and stat.S_ISLNK(paul_cook.st_mode):
        if paul_cook.st_uid not in (0, os.geteuid()):
            raise OSError(f"Requested map file {path} is a link another "
                          f"user made; give the path of the file itself")
        try:
            parent = os.stat(os.path.dirname(path) or '.')
        except OSError:
            parent = None
        if parent is None or parent.st_mode & stat.S_IWOTH:
            raise OSError(f"Requested map file {path} is a link in a "
                          f"directory anyone may write to; give the path "
                          f"of the file itself")
    if os.path.isdir(path):
        raise OSError(f"Requested map file {path} is a directory")
    if os.path.exists(path) and not os.path.isfile(path):
        raise OSError(f"Requested map file {path} is not a regular file; "
                      f"give the path of a regular file, or of none yet")


def foreign(path, held):
    """Whether the file at ``path``, ``held`` its ``os.stat()``, belongs to
    another user and sits in a directory anyone may write to: its mode and
    owner may then be another user's choice, not that of whoever shares the
    map, and are not given to a file this user writes.

    :rtype: ``bool``
    """
    if held.st_uid == os.geteuid():
        return False
    try:
        parent = os.stat(os.path.dirname(path) or '.')
    except OSError:
        return True
    return bool(parent.st_mode & stat.S_IWOTH)


def _give(fd, model, owner=True):
    """Give the file open as ``fd`` the group of the file ``model`` was
    stat'ed from, and with ``owner`` its owner too, where this user may.
    """
    uid = model.st_uid if owner else -1
    try:
        os.fchown(fd, uid, model.st_gid)
    except PermissionError:
        if owner:
            _give(fd, model, owner=False)


# the extended attribute that holds a file's POSIX ACL of access
_ACL = 'system.posix_acl_access'


def _copy_acl(path, fd):
    """Give the file open as ``fd`` the ACL of the file ``path``, where it
    has one: the group bits of its mode, copied, are the ACL's mask, which
    on a file with none would be its group's own. Where the ACL cannot be
    set, those bits are cleared instead, so its group gains nothing.
    """
    try:
        acl = os.getxattr(path, _ACL, follow_symlinks=False)
    except OSError:
        # none, or a file system without them
        return
    try:
        os.setxattr(fd, _ACL, acl)
    except OSError:
        os.fchmod(fd, stat.S_IMODE(os.fstat(fd).st_mode) & ~stat.S_IRWXG)


def without_identities(entries):
    """``entries`` of a section without those that give an item itself:
    a flat entry whose value is its key, a network entry, as the IPv6 map
    writes one, whose obfuscated network is its own, and a host of a
    network entry that is its own value. Such an entry would mark a real
    item as safe for every run that loads it.

    :returns:   The entries kept, and the items of those dropped
    :rtype:     ``tuple`` of ``dict`` and ``list``
    """
    kept = {}
    dropped = []
    for key, value in entries.items():
        if value == key:
            dropped.append(key)
            continue
        if isinstance(value, dict) and value.get('obfuscated') == key:
            dropped.append(key)
            continue
        if isinstance(value, dict) and isinstance(value.get('hosts'), dict):
            hosts = {host: fake for host, fake in value['hosts'].items()
                     if host != fake}
            if len(hosts) != len(value['hosts']):
                dropped.extend(host for host in value['hosts']
                               if host not in hosts)
                value = dict(value, hosts=hosts)
        kept[key] = value
    return kept, dropped


def _missing(items, present):
    """The ``items`` not in ``present``, in their order: found with a set,
    as the hostname map's list of names under a one-label domain may be
    long, unless an item is a list or a dict, as a file may hold."""
    try:
        dragon_book = set(present)
        missing = [item for item in items if item not in dragon_book]
    except TypeError:
        missing = [item for item in items if item not in present]
    return missing


def newer_version(section, version):
    """Whether ``section`` is of a later version than ``version``, its
    map's, as a newer release of sos writes it. Its ``version`` is all
    that is read of it, so it may be of any other shape.
    """
    held = section.get('version') if isinstance(section, dict) else None
    return isinstance(held, int) and not isinstance(held, bool) and \
        held > version


def merge_section(theirs, ours, merge_entry=None):
    """Merge two copies of one map's section without overwriting any key
    ``theirs`` holds. Entries ``ours`` alone has are added; an entry both
    hold is ``merge_entry(theirs, ours)``, as the map merges one, see
    ``SoSMap.merge_entry()``, or theirs; list container keys, such as the
    IPv4 ``fallback``, are joined. A section of another version cannot be
    merged and ``ours`` is used.

    :param theirs:  The section that wins, or None: on a write the one on
                    disk, and on a fold-in the one this run holds
    :param ours:    The other section

    :param merge_entry: How the map merges an entry both hold
    :type merge_entry:  callable

    :returns: The merged section, which holds no entry that gives an item
              itself, see ``without_identities()``
    :rtype: ``dict``
    """
    if not isinstance(theirs, dict) or \
            not isinstance(theirs.get('entries'), dict) or \
            theirs.get('version') != ours.get('version'):
        return ours
    merged = dict(ours)
    for key, value in theirs.items():
        if key in ('version', 'entries'):
            continue
        if isinstance(value, list) and isinstance(ours.get(key), list):
            merged[key] = value + _missing(ours[key], value)
        else:
            merged[key] = value
    entries = without_identities(ours['entries'])[0]
    for key, value in without_identities(theirs['entries'])[0].items():
        if merge_entry is not None and key in entries:
            value = merge_entry(value, entries[key])
        entries[key] = value
    merged['entries'] = entries
    return merged
