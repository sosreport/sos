# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import json
import os
import shutil
import tempfile

from datetime import datetime

FORMAT = 2

# the sections the maps own, in the order they are written
SECTION_ORDER = ('hostname_map', 'ip_map', 'ipv6_map', 'mac_map',
                 'keyword_map', 'username_map')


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
    file that is not JSON at all is backed up and treated as fresh the same
    way. A file with a higher format number comes from a newer release: it
    is not loaded and never written.

    A path that is a symbolic link is followed, so the file it names is the
    one replaced.

    :param path:        The mapping file to read and write
    :type path:         ``str``

    :param log:         Called as ``log(level, msg)`` with a ``logging``
                        level name for every notice the file raises
    :type log:          callable

    :param explicit:    True when the user named this file on the command
                        line, which raises the notice of a discarded
                        section from info to warning
    :type explicit:     ``bool``

    :param read_only:   True for a run that never writes this file, one
                        with ``--no-update``: a file that cannot be loaded
                        is left as it is rather than backed up
    :type read_only:    ``bool``
    """

    def __init__(self, path, log=None, explicit=False, read_only=False):
        self.path = os.path.realpath(path)
        self._log = log or (lambda level, msg: None)
        self.explicit = explicit
        self.read_only = read_only
        self.sections = {}
        self.fresh = True
        self.backup_path = None
        # the format number of a file from a newer release, once read
        self.newer_format = None
        # why a backup this file needed could not be made, see backup()
        self.unbacked = None

    def log(self, level, msg):
        self._log(level, msg)

    @property
    def notice_level(self):
        """The level for notices about data this file loses: a warning when
        the user named the file, info for the default file.
        """
        return 'warning' if self.explicit else 'info'

    def read(self):
        """Load the file. Afterward ``sections`` holds every section found,
        ``fresh`` says whether the file contributed anything, and
        ``backup_path`` names the backup taken for a reset, if any.

        A missing or empty file is fresh with no notice. A file that is not
        JSON, or has no usable format number, is backed up, a notice names
        both paths, and the file is fresh. A file of a newer format is
        fresh too, and ``newer_format`` holds its number.
        """
        self.sections = {}
        self.fresh = True
        self.newer_format = None
        if os.path.isdir(self.path):
            raise OSError(f"Requested map file {self.path} is a directory")
        if not os.path.exists(self.path) or os.path.getsize(self.path) == 0:
            return
        try:
            with open(self.path, 'r', encoding='utf-8') as mf:
                content = json.load(mf)
        except ValueError:
            # not JSON, or not text
            self._reset('malformed', 'error', 'cannot be parsed')
            return
        except OSError as err:
            self.log('error', f"Could not load '{self.path}': {err}")
            return
        number = content.get('format') if isinstance(content, dict) else None
        # a JSON true is an int to Python
        if not isinstance(number, int) or isinstance(number, bool) or \
                number < FORMAT:
            # a warning for the default file too: the first run after an
            # upgrade starts fresh values, and that must not pass unseen
            self._reset('format1', 'warning',
                        f"predates mapping format {FORMAT} and cannot be "
                        f"loaded")
            return
        if number > FORMAT:
            self.newer_format = number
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
        self.fresh = False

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

    def backup(self, reason, move_cache=True):
        """Copy the file to ``<path>.<timestamp>.<reason>.bak`` once. Later
        calls return the path of the backup already made, so a run takes one
        backup however many sections it discards. With ``move_cache`` the
        whole ``cleaner_cache`` directory beside the file is moved to a
        matching name. A read-only file is not backed up. The backup
        holds real values, so only its owner can read it, and it is never
        written through a link someone left at its name.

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
        if self.backup_path:
            return self.backup_path
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        backup_path = f"{self.path}.{stamp}.{reason}.bak"
        # the open flags, OR'd together: write only and create, failing
        # if anything is at the path already (O_EXCL), a link included,
        # and never following a link (O_NOFOLLOW)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        made = False
        try:
            with open(self.path, 'rb') as src:
                try:
                    fd = os.open(backup_path, flags, 0o600)
                except FileExistsError:
                    # another run backed it up in the same second
                    stamp = f"{stamp}.{os.getpid()}"
                    backup_path = f"{self.path}.{stamp}.{reason}.bak"
                    fd = os.open(backup_path, flags, 0o600)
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

    def section(self, key):
        """The section stored under ``key``, or None if the file has none."""
        return self.sections.get(key)

    def write(self, sections, path=None):
        """Write a format 2 file holding ``sections`` and every section read
        from disk that ``sections`` does not replace, so maps that did not
        run this time and sections no map claims are carried forward
        verbatim. Known sections are written in ``SECTION_ORDER``, then the
        rest in the order they were seen. The content is written to a
        temporary file in the destination directory and renamed over the
        target, so a reader never sees a partial file.

        :param sections:    ``{key: section}`` to write
        :type sections:     ``dict``

        :param path:        Destination, defaulting to this file's path
        :type path:         ``str``

        :returns: The path written
        :rtype: ``str``
        """
        path = path or self.path
        merged = dict(sections)
        for key, section in self.sections.items():
            merged.setdefault(key, section)
        maps = {}
        for key in SECTION_ORDER:
            if key in merged:
                maps[key] = merged.pop(key)
        maps.update(merged)
        content = {'format': FORMAT, 'maps': maps}
        dest_dir = os.path.dirname(path) or '.'
        tmp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                          dir=dest_dir, prefix='.mapfile-',
                                          delete=False)
        try:
            with tmp:
                tmp.write(json.dumps(content, indent=4))
                # on disk before it takes the old file's place, or a crash
                # could leave an empty file there
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        except BaseException:
            try:
                os.unlink(tmp.name)
            except OSError:
                # the error that ended the write is raised
                pass
            raise
        return path
