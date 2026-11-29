# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>
# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""How a run of sos clean is carried out. What it finds and replaces is
left to the maps, the parsers, the finders and the preppers, none of
which imports this package.

Both passes over the files of one extracted archive, one file at a
time, as ``FileEngine``: how a file is handled, the items its name and
content hold, and its content and name cleaned."""

import codecs
import contextlib
import io
import os
import re
import shlex
import shutil
import stat
import tempfile

from collections import namedtuple

from sos.cleaner.engine.audit import (hex_fields, is_audit_log,
                                      is_audit_record, rewrite_hex_fields)
from sos.cleaner.mappings import LineTokens, shared_pass
from sos.cleaner.parsers.claims import LineClaims
from sos.cleaner.engine.scan import (CERTIFICATE, CLEANED, FAILED, KEEP,
                                     PACKED, REMOVE, SCAN, SKIP, SYMLINK,
                                     UNPARSED, FileAction, ScanResult,
                                     plugins_of)
from sos.cleaner.exceptions import (CleanerFatalError, error_text,
                                    file_failure, system_failure)
from sos.utilities import (file_is_binary, sos_get_command_output,
                           file_is_certificate)

# a report's own account of what it holds, which names the plugins that ran
MANIFEST = 'sos_reports/manifest.json'

# the byte order marks of the encodings a file to clean may be in besides
# UTF-8, longest first: a UTF-32 mark starts with the UTF-16 one
_BOMS = (
    (codecs.BOM_UTF32_LE, 'utf-32-le'), (codecs.BOM_UTF32_BE, 'utf-32-be'),
    (codecs.BOM_UTF16_LE, 'utf-16-le'), (codecs.BOM_UTF16_BE, 'utf-16-be'),
)


# the least a part of a file cut in parts holds, see part_count()
PART_SIZE = 8 * 1024 * 1024
# a text file larger than this is cleaned in parts, see
# FileEngine.plan_work(), however large the rest of its pass: a log that
# names hosts and addresses on each line takes a worker far longer than
# as many bytes of most files, and sos report keeps up to 25 MiB of each
# log by default. It is no less than twice PART_SIZE, so that no part is
# smaller than that. sos collect's pass one cuts such a file too, see
# CollectScan
SPLIT_SIZE = 2 * PART_SIZE
# the cleaned copies written beside the files being cleaned, named for the
# process that started the run, so that what a stopped run left in a
# directory target is known for its own, see FileEngine.remove_temps()
TEMP_PREFIX = f'.sos-clean-{os.getpid()}-'
# such a copy, of any run: what a run that was killed left, see
# SoSObfuscationArchive.remove_stale_copies()
STALE_COPY = re.compile(r'\.sos-clean-[0-9]+-[a-z0-9_]{8}')
# how much is read at a time for the end of the line a cut falls in
_CUT_READ = 64 * 1024
# pass two remembers what it made of this many lines at most, and of this
# much of their text, see FileEngine._clean_lines(): at either limit it
# forgets them all. A line longer than CLEANED_LINE_MAX is cleaned each
# time it is read, as few such lines are read twice
CLEANED_LINES = 1 << 14
CLEANED_TEXT = 16 * 1024 * 1024
CLEANED_LINE_MAX = 4096
# a worker counts what it has read of a file into the progress line every
# so many characters, see FileEngine.progress, so that it moves while one
# large file is worked
PROGRESS_STEP = 1024 * 1024

FilePart = namedtuple('FilePart', ('path', 'key', 'index', 'count', 'start',
                                   'end', 'action', 'read'),
                      defaults=(None,))
FilePart.__doc__ = """One of the ``count`` parts of the file at ``path``
that ``FileEngine.cut()`` made, whose workers' results are put together
by ``key``: its lines from byte ``start`` up to ``end``, as pass one
classified the file, ``action``. A part is read from ``read`` if given, as
a link to the file in a scanner's scratch directory, else from ``path``.
"""

PartWritten = namedtuple('PartWritten', ('part', 'temp', 'subs', 'changed',
                                         'error'))
PartWritten.__doc__ = """What pass two made of a ``FilePart``: the file it
was written to, ``temp``, the matches it found, whether a line of it
changed, and if it could not be cleaned, why, with no file written."""


def free_path(dirpath, name):
    """``name`` in ``dirpath``, or where something has that name already,
    the first of ``name``-1, ``name``-2 and so on that nothing has.
    """
    path = os.path.join(dirpath, name)
    taken = 0
    while os.path.lexists(path):
        taken += 1
        path = os.path.join(dirpath, f"{name}-{taken}")
    return path


def part_count(size, jobs, limit):
    """How many parts a file of ``size`` bytes, larger than ``limit``, is
    cut into for ``jobs`` workers: one for each, so that none waits on
    another's part, unless that makes parts smaller than ``PART_SIZE``;
    and no part larger than ``limit``, as far as there are workers.
    """
    return min(jobs, max(-(-size // limit), size // PART_SIZE))


class _Slice(io.RawIOBase):
    """The bytes of a file from ``start`` up to ``end``, read as a file"""

    def __init__(self, path, start, end):
        super().__init__()
        # pylint: disable=consider-using-with
        self._file = open(path, 'rb')
        self._file.seek(start)
        self._left = end - start

    def readable(self):
        return True

    def readinto(self, buffer):
        if self._left <= 0:
            return 0
        got = self._file.readinto(memoryview(buffer)[:self._left])
        self._left -= got
        return got

    def close(self):
        self._file.close()
        super().close()


def open_part(part, encoding, errors, newline=None):
    """The lines of ``part``, a ``FilePart``, read as text as the whole
    file would be from where the part starts."""
    return io.TextIOWrapper(
        io.BufferedReader(_Slice(part.read or part.path, part.start,
                                 part.end)),
        encoding=encoding, errors=errors, newline=newline)


def text_encoding(filename):
    """The encoding ``filename`` is read and cleaned in: UTF-16 or UTF-32
    in the byte order its byte order mark gives, as some Windows tools and
    exporters write text, or else UTF-8. The mark is read and written back
    as the first character of the first line.
    """
    with open(filename, 'rb') as razor:
        start = razor.read(4)
    for mark, encoding in _BOMS:
        if start.startswith(mark):
            return encoding
    return 'utf-8'


def is_binary(filename):
    """``file_is_binary()``, but text with a byte order mark is text, with
    or without the magic module, which tells it from binary data only when
    it is present.
    """
    return file_is_binary(filename) and text_encoding(filename) == 'utf-8'


class FileEngine():
    """Pass one and pass two over the files of one extracted archive, one
    file at a time: how each is handled, the items its name and content
    hold, and its content and name cleaned. A worker process of either
    pass runs it on the files it is given.

    The engine holds the parsers, how files are to be handled, what pass
    one decided of each file, and the files it could not clean. The
    archive it works in is the container: it gives the engine its
    ``extracted_path``, which files its type skips or removes
    (``should_skip_file()``, ``should_remove_file()``), its packed
    directories (``is_packed_dir_tarball()``), and its log, and takes the
    removals, renames and counts the engine makes (``remove_file()``,
    ``note_rename()``, ``update_sub_count()``).

    :param archive:             The archive the files are in
    :type archive:              ``SoSObfuscationArchive``

    :param keep_binary_files:   Keep binary files as they are, rather than
                                remove them
    :type keep_binary_files:    ``bool``

    :param treat_certificates:  'obfuscate', 'keep' or 'remove'
    :type treat_certificates:   ``str``
    """

    def __init__(self, archive, keep_binary_files, treat_certificates):
        self.archive = archive
        self.keep_binary_files = keep_binary_files
        self.treat_certificates = treat_certificates
        # given once the archive is prepped, see parsers, with the pass
        # their maps share
        self._parsers = None
        self._run_pass = None
        # pass one's classification of each file, by relative path, which
        # the second pass acts on instead of classifying again
        self.file_actions = None
        # files that could not be obfuscated and were removed, by name
        # relative to the archive's root
        self.failed_files = []
        # where pass two puts the renames of the files it cleans, for
        # rename_files() once its workers are done; None to rename each
        # file at once, as the parent does
        self.renaming = None
        # pass two's photographic memory: what it made of each line it
        # cleaned, by line, under each setup of the parsers that cleaned
        # it, see _clean_lines(), and how many lines and characters that is
        self._photographic = {}
        self._held_lines = 0
        self._held_text = 0
        # in a worker, called with how many characters more of the file it
        # works it has read, every PROGRESS_STEP of them
        self.progress = None

    # Trees of kernel and firmware state. A file there that cannot be
    # obfuscated, such as an ACPI table, is the kernel's own data and is
    # kept as it is rather than removed, with or without
    # --keep-binary-files
    kernel_state_dirs = ('sys/firmware/', 'sys/fs/', 'sys/kernel/debug/',
                         'sys/module/')

    @property
    def parsers(self):
        """The parsers that clean the archive's files, given the engine
        once the archive is prepped.

        :raises CleanerFatalError: if it was given none: an engine without
                                   parsers keeps every file as written
        """
        if self._parsers is None:
            raise CleanerFatalError(
                "an archive was given no parsers to clean it with")
        return self._parsers

    @parsers.setter
    def parsers(self, parsers):
        self._parsers = parsers
        self._run_pass = shared_pass(p.mapping for p in parsers)

    @property
    def run_pass(self):
        """The ``Pass`` the maps of the parsers share, which the engine
        sets for them.

        :raises CleanerFatalError: as ``parsers`` does, before it is given
        """
        if self._run_pass is None:
            return shared_pass(p.mapping for p in self.parsers)
        return self._run_pass

    def pass_misses(self):
        """What the frozen maps left as written, for the misses of pass
        two: per map key, each item with the path it stands in, and every
        path one stands in.

        :rtype:     ``tuple``, ``({key: {item: path}}, set)``
        """
        misses = self.run_pass.misses
        return ({p.map_file_key: misses[p.mapping] for p in self.parsers
                 if misses.get(p.mapping)},
                set(self.run_pass.missed_in))

    def obfuscate_string(self, string_data):
        """The obfuscated form of a file's name or a symlink's target. A
        parser's error is raised, as the name would be kept as written:
        ``obfuscate_arc_file()`` then removes the file.
        """
        claims = LineClaims(string_data)
        for parser in self.parsers:
            parser.claim_name(claims)
        return claims.text()

    # TODO: merge content to obfuscate_arc_file as that is the only place we
    # call obfuscate_filename ?
    def obfuscate_filename(self, short_name, filename, was=None):
        """Give the file at ``short_name``, relative to the archive's
        root, its obfuscated name. ``was`` is the name of the member it
        was made from, where that is another: a certificate's for its text.
        """
        parent, name = os.path.split(short_name)
        _ob_short_name = self.archive.fit_name_max(
            self.obfuscate_string(name))
        # the name alone: a directory of the path may be named as it is,
        # as 'var/log/cereal/cereal', and is renamed after pass two
        _ob_filename = os.path.join(parent, _ob_short_name)
        if was is not None:
            self.archive.note_rename(parent, name, os.path.basename(was))

        if _ob_filename != short_name:
            _ob_path = os.path.join(os.path.dirname(filename), _ob_short_name)
            # ensure that any plugin subdirs that contain obfuscated strings
            # get created with obfuscated counterparts
            if not os.path.islink(filename):
                renamed = (short_name, _ob_short_name,
                           os.path.basename(was or short_name))
                if self.renaming is None:
                    self._give_name(*renamed)
                else:
                    self.renaming.append(renamed)
            else:
                # generate the obfuscated name of the link target
                _target = os.readlink(filename)
                _target_ob = self.archive.fit_path_name_max(
                    self.obfuscate_string(_target), _target
                )
                # remove the unobfuscated original symlink first, in case the
                # symlink name hasn't changed but the target has
                os.remove(filename)
                # create the newly obfuscated symlink, pointing to the
                # obfuscated target name, which may not exist just yet, but
                # when the actual file is obfuscated, will be created
                os.symlink(_target_ob, _ob_path)
                self.archive.note_rename(
                    parent, os.path.basename(_ob_filename),
                    os.path.basename(was or short_name))

    def _give_name(self, rel_name, new_name, was):
        """Rename the file at ``rel_name`` in the archive to ``new_name``
        in its directory, or where something there has that name already,
        to the first free one of that name with -1, -2 and so on appended,
        as a directory or a symlink is. ``was`` is the name of the member
        it was made from, for the ledger.
        """
        parent = os.path.dirname(rel_name)
        filename = os.path.join(self.archive.extracted_path, rel_name)
        new_path = free_path(os.path.dirname(filename), new_name)
        os.rename(filename, new_path)
        self.archive.note_rename(parent, os.path.basename(new_path), was)

    def rename_files(self, renaming):
        """Give the files pass two cleaned the names its workers made
        them, ``renaming`` as ``obfuscate_filename()`` gives each, once
        the workers are done: in the order of their paths, so that of two
        files whose names obfuscate to one, or one whose new name is
        another's that keeps its own, the same one is given the free name
        on every run, however many workers there were. A file that cannot
        be renamed is removed, as one that could not be obfuscated.

        :raises CleanerFatalError: if one can be neither renamed nor
                                   removed
        """
        for rel_name, new_name, was in sorted(renaming):
            try:
                self._give_name(rel_name, new_name, was)
            except Exception as err:
                self._drop_failed_file(
                    os.path.join(self.archive.extracted_path, rel_name),
                    rel_name, err)

    def _cleaning_parsers(self, action, lookups=False):
        """The parsers that clean a file ``classify_file()`` gave
        ``action``, in their order: pass one scans the file with exactly
        those that pass two cleans it with. With ``lookups``, pass two's
        parsers: those and the ones that only look up known items in it.
        """
        keys = action.parsers + action.lookups if lookups else action.parsers
        return [_p for _p in self.parsers if _p.map_file_key in keys]

    def obfuscate_line(self, line, parsers=None):
        """Run a line through each of the obfuscation parsers, keeping a
        cumulative total of substitutions done on that particular line.

        Positional arguments:

            :param line str:        The raw line as read from the file being
                                    processed
            :param parsers:         A list of parser objects to obfuscate
                                    with. If None, use all.

        Returns the fully obfuscated line and the number of substitutions made
        """
        # don't iterate over blank lines, but still write them to the tempfile
        # to maintain the same structure when we write a scrubbed file back
        count = 0
        if not line.strip():
            return line, count
        if parsers is None:
            parsers = self.parsers
        claims = LineClaims(line, LineTokens(line))
        for parser in parsers:
            # a parser that fails leaves the line with what it would have
            # replaced: the caller must not keep the file
            count += parser.claim_line(claims)
        return claims.text(), count

    def classify_file(self, filename):
        """Decide how ``filename`` is handled, without changing anything:
        left alone, removed, kept as it is, or cleaned, and by which parsers.

        :param filename:    Path of the file in the extracted archive
        :type filename:     ``str``

        :returns:   The action and, for a file to clean, the keys of the
                    parsers whose skip patterns do not exclude it
        :rtype:     ``FileAction``
        """
        rel_name = os.path.relpath(filename, start=self.archive.extracted_path)
        if self.archive.should_skip_file(rel_name):
            return FileAction(SKIP, ())
        if stat.S_ISFIFO(os.lstat(filename).st_mode):
            # its name is cleaned, and nothing ever opens it, which would
            # wait for a writer
            return FileAction(KEEP, ())
        if self.archive.is_packed_dir_tarball(rel_name):
            return FileAction(PACKED, ())
        in_kernel_state = rel_name.startswith(self.kernel_state_dirs)
        if in_kernel_state and self.archive.should_remove_file(rel_name):
            return FileAction(KEEP, ())
        # one under them that gets here was found not removable just above
        if not self.keep_binary_files and not in_kernel_state and \
                self.archive.should_remove_file(rel_name):
            return FileAction(REMOVE, ())
        if self.keep_binary_files and (
                is_binary(filename) or
                self.archive.should_remove_file(rel_name)):
            return FileAction(KEEP, ())
        if os.path.islink(filename):
            # the link's target is cleaned as a file of its own
            return FileAction(SYMLINK, ())
        action = SCAN
        is_certificate = file_is_certificate(filename)
        if is_certificate:
            if is_certificate == "certificatekey" or \
                    self.treat_certificates == "remove":
                return FileAction(REMOVE, ())
            if self.treat_certificates == "keep":
                return FileAction(KEEP, ())
            if is_certificate == "certificaterequest":
                # it names its subject as a certificate does, and
                # certificate_to_text() cannot read one
                return FileAction(REMOVE, ())
            if self.treat_certificates == "obfuscate":
                # cleaned under the name of its text form
                action = CERTIFICATE
                rel_name = f"{rel_name}.text"
        # a file the user named is left alone by every parser; one a
        # parser skips by its own list gets the items its map already holds
        # replaced, as a package list does the address of a repository
        parsers = []
        lookups = []
        for _p in self.parsers:
            if any(_skip.match(rel_name) for _skip in _p.user_skip_patterns):
                continue
            if any(_skip.match(rel_name) for _skip in _p.skip_patterns):
                lookups.append(_p.map_file_key)
            else:
                parsers.append(_p.map_file_key)
        if not parsers and not lookups:
            return FileAction(UNPARSED, ())
        return FileAction(action, tuple(parsers), tuple(lookups))

    def set_miss_context(self, rel_name):
        """Name the path being cleaned, for the misses the frozen maps
        record.
        """
        self.run_pass.miss_context = rel_name

    def obfuscate_arc_file(self, filename):
        """Pass two over one file: clean its content and its name as its
        classification says. A file this fails for is removed, since it
        cannot be shipped as it was, and noted in ``failed_files``.

        :param filename:    Path of the file in the extracted archive
        :type filename:     ``str``

        :raises CleanerFatalError: if the file can be neither cleaned nor
                                   removed
        """
        rel_name = os.path.relpath(filename, start=self.archive.extracted_path)
        self.archive.log_debug(
            f"    pid={os.getpid()}: obfuscating {rel_name}")
        try:
            self.set_miss_context(rel_name)
            action = (self.file_actions or {}).get(rel_name) or \
                self.classify_file(filename)
            if action.action == PACKED:
                # a '--pack-dir' tarball unpack_dirs() could not unpack, so
                # its files cannot be obfuscated
                self._drop_failed_file(filename, rel_name,
                                       'it could not be unpacked')
                return
            if action.action == KEEP:
                self.obfuscate_filename(rel_name, filename)
                return
            if action.action == REMOVE:
                self.archive.remove_file(rel_name)
                return
            if action.action == FAILED:
                self._drop_failed_file(filename, rel_name,
                                       'the first pass failed on it')
                return
            if action.action == UNPARSED:
                self.archive.log_debug(
                    f"Skipping obfuscation of {rel_name or filename} "
                    f"due to matching file skip pattern"
                )
                return
            if action.action not in CLEANED:
                return
            was = None
            if action.action == CERTIFICATE:
                # since the original filename is deleted, we must
                # update both "filename" and "rel_name"
                was = rel_name
                filename = self.certificate_to_text(filename)
                rel_name = os.path.relpath(filename,
                                           start=self.archive.extracted_path)
            _parsers = self._cleaning_parsers(action, lookups=True)
            self.archive.log_debug(f"Obfuscating {rel_name or filename}")
            with contextlib.ExitStack() as looking:
                for _p in _parsers:
                    looking.enter_context(_p.in_file(rel_name))
                    if _p.map_file_key in action.lookups:
                        looking.enter_context(_p.looking_up_only())
                subs = self._rewrite_file(filename, _parsers,
                                          is_audit_log(rel_name))
            if subs:
                self.archive.update_sub_count(subs)

            self.obfuscate_filename(rel_name, filename, was=was)

        except CleanerFatalError:
            # the file is left as it was and must not be shipped
            raise
        except Exception as err:
            self._drop_failed_file(filename, rel_name, err)

    def _rewrite_file(self, filename, parsers, audit=False):
        """Clean the content of ``filename`` with ``parsers``, and the
        text in the hex fields of its records if it is an ``audit`` log.
        The cleaned copy is written beside the file and takes its place in
        one step, and only if a line changed, so the file is never seen
        half written and another name for the same inode, a hard link,
        keeps the content it had. Bytes that are not UTF-8 and the line
        endings pass through as they are, whatever the locale. A file with
        a UTF-16 or UTF-32 byte order mark is cleaned in that encoding, and
        one that is not valid in it raises, as it cannot be cleaned.

        :returns:   The number of matches the parsers found
        :rtype:     ``int``
        """
        encoding = text_encoding(filename)
        errors = 'surrogateescape' if encoding == 'utf-8' else 'strict'
        cleaned = self._cleaned_copy(filename, encoding, errors)
        try:
            with cleaned, open(filename, 'r', encoding=encoding,
                               errors=errors, newline='') as raw:
                subs, changed = self._clean_lines(raw, cleaned, parsers,
                                                  audit)
            if changed:
                self._put_in_place(cleaned.name, filename)
        finally:
            if os.path.exists(cleaned.name):
                os.remove(cleaned.name)
        return subs

    @staticmethod
    def _cleaned_copy(filename, encoding, errors):
        """A new file beside ``filename`` to write its cleaned lines to"""
        # pylint: disable=consider-using-with
        return tempfile.NamedTemporaryFile(
            mode='w', encoding=encoding, errors=errors, newline='',
            dir=os.path.dirname(filename), prefix=TEMP_PREFIX, delete=False)

    def _clean_lines(self, raw, cleaned, parsers, audit):
        """Write each line of ``raw`` to ``cleaned`` as ``parsers`` clean
        it, see ``_rewrite_file()``. With the maps frozen, as in pass two,
        what a line becomes depends on the line and on the setup of the
        parsers alone, see ``SoSCleanerParser.cleaning_setup()``: a line
        cleaned before under the same setup, in this file or another, is
        given what it was made then, with its count, and not cleaned again.
        One in which an item was left as written is not kept, so that each
        file it stands in is noted, see ``Pass.missed_in``.

        :returns:   The number of matches, and whether a line changed
        :rtype:     ``tuple``
        """
        subs = 0
        changed = False
        known = None
        run_pass = self.run_pass
        if run_pass.frozen:
            setup = tuple((parser, parser.cleaning_setup())
                          for parser in parsers)
            known = self._photographic.setdefault(setup, {})
        progress = self.progress
        read = 0
        for line in raw:
            if progress is not None:
                read += len(line)
                if read >= PROGRESS_STEP:
                    progress(read)
                    read = 0
            remember = known is not None and len(line) <= CLEANED_LINE_MAX
            got = known.get(line) if remember else None
            if got is None:
                noted = run_pass.misses_noted
                got = self.obfuscate_line(line, parsers)
                if remember and noted == run_pass.misses_noted:
                    self._remember_cleaned(known, line, got)
            new_line, cnt = got
            if audit or is_audit_record(line):
                new_line, more = rewrite_hex_fields(
                    new_line,
                    lambda part: self.obfuscate_line(part, parsers))
                cnt += more
            subs += cnt
            changed = changed or new_line != line
            cleaned.write(new_line)
        return subs, changed

    def _remember_cleaned(self, known, line, cleaned):
        """Keep in ``known`` that ``line`` was cleaned to ``cleaned``, the
        line and count ``obfuscate_line()`` gave, see ``_clean_lines()``.
        Past CLEANED_LINES lines or CLEANED_TEXT characters, every line
        kept under every setup is forgotten first.
        """
        text = len(line)
        if cleaned[0] is not line:
            text += len(cleaned[0])
        if self._held_lines >= CLEANED_LINES or \
                self._held_text + text > CLEANED_TEXT:
            for lines in self._photographic.values():
                lines.clear()
            self._held_lines = self._held_text = 0
        known[line] = cleaned
        self._held_lines += 1
        self._held_text += text

    @staticmethod
    def _put_in_place(cleaned, filename):
        """Have the cleaned copy at ``cleaned`` take the place of
        ``filename`` in one step, with its modes, times and owners."""
        was = os.stat(filename)
        shutil.copystat(filename, cleaned)
        try:
            os.chown(cleaned, was.st_uid, was.st_gid)
        except OSError:
            # without root the copy stays ours, as the file was
            pass
        os.replace(cleaned, filename)

    def _drop_failed_file(self, filename, rel_name, err):
        """Remove a file that could not be obfuscated, in whatever state
        the attempt left it, and note it for the cleaner to report.

        :raises CleanerFatalError: if it cannot be removed either, or the
                                   system failed rather than the file, as
                                   a full disk does: it is then kept
        """
        if system_failure(err):
            raise CleanerFatalError(
                f"'{rel_name}' could not be obfuscated: "
                f"{error_text(err)}") from err
        self.archive.log_info(f"Removing '{rel_name}' from archive, as it "
                              f"could not be obfuscated: "
                              f"{file_failure(err)}")
        try:
            # a certificate may already have been replaced by its text
            for path in (filename, f"{filename}.text"):
                if os.path.lexists(path):
                    os.remove(path)
        except OSError as rm_err:
            raise CleanerFatalError(
                f"'{rel_name}' could not be obfuscated "
                f"({file_failure(err)}) and could not be removed "
                f"({error_text(rm_err)})"
            ) from rm_err
        self.failed_files.append(rel_name)

    def scan_arc_file(self, filename, result):
        """Pass one over one file: classify it and record in ``result``
        every item its name and, if it is to be cleaned, its content hold
        that a map would allocate. Nothing is changed or allocated.

        :param filename:    Path of the file in the extracted archive
        :type filename:     ``str``

        :param result:      Where the classification and items go
        :type result:       ``ScanResult``
        """
        rel_name = os.path.relpath(filename, start=self.archive.extracted_path)
        try:
            action = self.classify_file(filename)
            result.files[rel_name] = action
            if rel_name == MANIFEST and os.path.isfile(filename):
                with open(filename, 'r', encoding='utf-8',
                          errors='replace') as manifest:
                    result.plugins.update(plugins_of(manifest.read()))
            if action.action in (SKIP, REMOVE, UNPARSED, SYMLINK):
                return
            name = os.path.basename(rel_name)
            if action.action == CERTIFICATE:
                name = f"{name}.text"
            self.scan_name(name, rel_name, result)
            if action.action not in CLEANED:
                return
            parsers = self._cleaning_parsers(action)
            if action.action == CERTIFICATE:
                lines = self.certificate_text(filename).splitlines()
                self._scan_lines(lines, parsers, rel_name, result,
                                 f"{rel_name}.text")
                return
            with open(filename, 'r', encoding=text_encoding(filename),
                      errors='replace') as content:
                self._scan_lines(content, parsers, rel_name, result)
        except CleanerFatalError:
            raise
        except Exception as err:
            if system_failure(err):
                raise CleanerFatalError(
                    f"'{rel_name}' could not be scanned: "
                    f"{error_text(err)}") from err
            # pass two would clean it with maps that lack its items
            self.archive.log_info(f"'{rel_name}' could not be scanned and "
                                  f"is to be removed: "
                                  f"{file_failure(err)}")
            result.files[rel_name] = FileAction(FAILED, ())

    def _scan_lines(self, lines, parsers, rel_name, result,
                    cleaned_as=None):
        """Record the items each of ``lines`` holds for ``parsers``, as
        each runs in the file ``cleaned_as``, the path pass two cleans
        them at, where that is not ``rel_name``: a certificate's text.

        :returns:   How many lines there are
        :rtype:     ``int``
        """
        audit = is_audit_log(rel_name)
        lineno = 0
        progress = self.progress
        read = 0
        # only what this file holds
        self.run_pass.take_shaped()
        with contextlib.ExitStack() as files:
            for parser in parsers:
                files.enter_context(
                    parser.in_file(cleaned_as or rel_name))
            for lineno, line in enumerate(lines, start=1):
                if progress is not None:
                    read += len(line)
                    if read >= PROGRESS_STEP:
                        progress(read)
                        read = 0
                if not line.strip():
                    continue
                texts = [(line, 0)]
                record = audit or is_audit_record(line)
                if record:
                    texts += [(part, start) for start, _, parts in
                              hex_fields(line) for part in parts]
                for text, at in texts:
                    for parser in parsers:
                        scan = (parser.scan_record if record
                                else parser.scan_items)
                        for item, column in scan(text):
                            result.add(parser.map_file_key, item,
                                       (rel_name, lineno, at + column),
                                       parser.match_kind(text, column))
                        for item, column, before in parser.scan_noted(text):
                            result.note(parser.map_file_key, item,
                                        (rel_name, lineno, at + column),
                                        before)
        shaped = self.run_pass.take_shaped()
        for parser in parsers:
            result.hold(parser.map_file_key, shaped.get(parser.mapping))
        return lineno

    def scan_name(self, name, rel_name, result, column=0):
        """Record the items in a name that renaming it would allocate. A
        name is cleaned by every parser's ``parse_string_for_keys()``,
        which runs the parser's pattern on it.

        :param name:        The name, or path, as it would be renamed
        :param rel_name:    The path the name belongs to, for its position
        :param result:      Where the items go
        :param column:      Where ``name`` starts at that position
        """
        self.run_pass.take_shaped()
        for parser in self.parsers:
            for item, col in parser.scan_name(name):
                result.add(parser.map_file_key, item,
                           (rel_name, 0, column + col),
                           parser.match_kind(name, col))
            for item, col, before in parser.scan_noted(name):
                result.note(parser.map_file_key, item,
                            (rel_name, 0, column + col), before)
        shaped = self.run_pass.take_shaped()
        for parser in self.parsers:
            result.hold(parser.map_file_key, shaped.get(parser.mapping))

    def _rel(self, filename):
        return os.path.relpath(filename, start=self.archive.extracted_path)

    def cut(self, filename, count, action=None, key=None):
        """``filename`` cut at the ends of lines into ``count`` parts of
        about one size, which the workers of either pass clean side by
        side, see ``scan_part()`` and ``obfuscate_part()``: no parser
        carries anything from one line to the next. Only a file in UTF-8
        that every parser cleaning it cleans in full is cut.

        :param action:  Pass one's classification of the file; it is
                        classified if not given
        :type action:   ``FileAction``

        :param key:     What its parts' results are put together by; its
                        path if not given

        :returns:   The parts, or None for a file not to cut, as one that
                    holds too few ends of lines
        :rtype:     ``list`` of ``FilePart``
        """
        if action is None:
            action = self.classify_file(filename)
        if action.action != SCAN or action.lookups or \
                text_encoding(filename) != 'utf-8':
            return None
        size = os.path.getsize(filename)
        starts = [0]
        with open(filename, 'rb') as raw:
            for number in range(1, count):
                at = max(size * number // count, starts[-1])
                raw.seek(at)
                cut = None
                while cut is None:
                    block = raw.read(_CUT_READ)
                    if not block:
                        break
                    end = block.find(b'\n')
                    if end >= 0:
                        cut = at + end + 1
                    at += len(block)
                if cut is None or cut >= size:
                    break
                starts.append(cut)
        if len(starts) < 2:
            return None
        ends = starts[1:] + [size]
        return [FilePart(filename, filename if key is None else key, index,
                         len(starts), start, end, action)
                for index, (start, end) in enumerate(zip(starts, ends))]

    def plan_work(self, files, jobs, actions=None):
        """The work of either pass over ``files``: each file as it is, but
        a text file larger than ``SPLIT_SIZE`` in parts, see ``cut()``,
        as many as that size takes up to ``jobs``, other than the report's
        manifest, from which pass one reads the plugins that ran whole. The
        work is given as files are, ``(path or FilePart, size)``, largest
        first.

        :param files:   ``(path, size)`` of each file
        :type files:    ``list``

        :param actions: Pass one's classification of each file, by its
                        path in the archive, for pass two
        :type actions:  ``dict``

        :raises CleanerFatalError: if the system fails a file's read
        """
        work = []
        for path, size in files:
            parts = None
            action = None
            if actions is not None:
                action = actions.get(self._rel(path))
            if jobs > 1 and size > SPLIT_SIZE and \
                    self._rel(path) != MANIFEST and \
                    (actions is None or action):
                try:
                    parts = self.cut(path,
                                     part_count(size, jobs, SPLIT_SIZE),
                                     action)
                except Exception as err:
                    if system_failure(err):
                        raise CleanerFatalError(
                            f"'{self._rel(path)}' could not be read: "
                            f"{error_text(err)}") from err
                    # the file is taken whole, by a worker that says why
                    # it cannot be
            if parts:
                work.extend((part, part.end - part.start) for part in parts)
            else:
                work.append((path, size))
        work.sort(key=lambda item: item[1], reverse=True)
        return work

    def scan_part(self, part, result):
        """Pass one over one part of a file, a ``FilePart``, as
        ``scan_arc_file()`` goes over a whole one: its lines are recorded
        apart, see ``ScanResult.add_part()``. The first part records the
        file's classification and the items of its name.
        """
        rel_name = self._rel(part.path)
        try:
            if part.index == 0:
                result.files[rel_name] = part.action
                self.scan_name(os.path.basename(rel_name), rel_name, result)
            found = ScanResult()
            with open_part(part, 'utf-8', 'replace') as content:
                lines = self._scan_lines(
                    content, self._cleaning_parsers(part.action), rel_name,
                    found)
            result.add_part(part, rel_name, lines, found)
        except CleanerFatalError:
            raise
        except Exception as err:
            if system_failure(err):
                raise CleanerFatalError(
                    f"'{rel_name}' could not be scanned: "
                    f"{error_text(err)}") from err
            self.archive.log_info(f"'{rel_name}' could not be scanned and "
                                  f"is to be removed: "
                                  f"{file_failure(err)}")
            result.add_part(part, rel_name, None, None)

    def obfuscate_part(self, part):
        """Pass two over one part of a file, a ``FilePart``, written to a
        file of its own beside it, for ``join_parts()``: a part this fails
        for is left out, and its file removed then.

        :rtype:     ``PartWritten``

        :raises CleanerFatalError: if the system fails the part
        """
        rel_name = self._rel(part.path)
        self.archive.log_debug(
            f"    pid={os.getpid()}: obfuscating part {part.index + 1} of "
            f"{part.count} of {rel_name}")
        self.set_miss_context(rel_name)
        cleaned = None
        try:
            cleaned = self._cleaned_copy(part.path, 'utf-8',
                                         'surrogateescape')
            parsers = self._cleaning_parsers(part.action)
            with cleaned, open_part(part, 'utf-8', 'surrogateescape',
                                    newline='') as raw, \
                    contextlib.ExitStack() as files:
                for _p in parsers:
                    files.enter_context(_p.in_file(rel_name))
                subs, changed = self._clean_lines(
                    raw, cleaned, parsers, is_audit_log(rel_name))
        except Exception as err:
            if cleaned is not None:
                os.remove(cleaned.name)
            if isinstance(err, CleanerFatalError):
                raise
            if system_failure(err):
                raise CleanerFatalError(
                    f"'{rel_name}' could not be obfuscated: "
                    f"{error_text(err)}") from err
            return PartWritten(part, None, 0, False,
                               file_failure(err))
        except BaseException:
            # a Ctrl-C
            if cleaned is not None and os.path.exists(cleaned.name):
                os.remove(cleaned.name)
            raise
        return PartWritten(part, cleaned.name, subs, changed, None)

    @staticmethod
    def drop_parts(written):
        """Remove the files ``obfuscate_part()`` wrote ``written`` to, for a
        worker that stops before it hands them on."""
        for done in written:
            if done.temp is not None and os.path.exists(done.temp):
                os.remove(done.temp)

    def remove_temps(self):
        """Remove the cleaned copies, see ``TEMP_PREFIX``, that a run
        stopped part way left in the archive: those of the files being
        rewritten, and the parts no one put together.

        :returns:   How many were removed
        :rtype:     ``int``
        """
        removed = 0
        for dirname, _, names in os.walk(self.archive.extracted_path):
            for name in names:
                if name.startswith(TEMP_PREFIX):
                    os.remove(os.path.join(dirname, name))
                    removed += 1
        return removed

    def join_parts(self, written):
        """Put each file whose parts pass two cleaned, see
        ``obfuscate_part()``, together in its place as ``_rewrite_file()``
        writes a whole one, and give it its name as
        ``obfuscate_arc_file()`` does. A file a part failed on is removed.
        The parent runs this after the workers, with the maps frozen.

        :param written: What each worker's parts gave
        :type written:  ``list`` of ``PartWritten``

        :returns:   How many files had matches, and how many matches
        :rtype:     ``tuple``

        :raises CleanerFatalError: if a file can be neither put together
                                   nor removed
        """
        by_file = {}
        for done in written:
            by_file.setdefault(done.part.key, []).append(done)
        changed_files = total = 0
        for done in sorted(by_file.values(), key=lambda d: d[0].part.path):
            done.sort(key=lambda d: d.part.index)
            filename = done[0].part.path
            rel_name = self._rel(filename)
            temps = [d.temp for d in done if d.temp is not None]
            error = next((d.error for d in done if d.error is not None),
                         None)
            if error is None and len(done) < done[0].part.count:
                error = 'a part of it was not cleaned'
            try:
                if error is None and any(d.changed for d in done):
                    with open(temps[0], 'ab') as whole:
                        for temp in temps[1:]:
                            with open(temp, 'rb') as rest:
                                shutil.copyfileobj(rest, whole)
                            os.remove(temp)
                    self._put_in_place(temps[0], filename)
            except Exception as err:
                error = err
            finally:
                for temp in temps:
                    if os.path.exists(temp):
                        os.remove(temp)
            if error is not None:
                self._drop_failed_file(filename, rel_name, error)
                continue
            subs = sum(d.subs for d in done)
            if subs:
                changed_files += 1
                total += subs
            try:
                self.set_miss_context(rel_name)
                self.obfuscate_filename(rel_name, filename)
            except CleanerFatalError:
                raise
            except Exception as err:
                self._drop_failed_file(filename, rel_name, err)
        return changed_files, total

    def certificate_to_text(self, fname):
        """Convert a certificate to text. This is used when cleaner encounters
        a certificate file and the option 'treat_certificates' is 'obfuscate'.
        """
        out_fn = f"{fname}.text"
        self.archive.log_info(f"Converting certificate file "
                              f"'{self._rel(fname)}' to text")
        result = sos_get_command_output(
            f"openssl storeutl -r -noout -out {shlex.quote(out_fn)} "
            f"-text -certs {shlex.quote(str(fname))}"
        )
        if result['status'] != 0 or not os.path.exists(out_fn):
            # the caller removes a file that was not obfuscated
            # openssl names the files by their full paths
            the_garbage = result['output'].strip().replace(
                os.path.join(self.archive.extracted_path, ''), '')
            raise OSError(f"openssl could not convert it to text: "
                          f"{the_garbage}")
        os.remove(fname)
        return out_fn

    def certificate_text(self, fname):
        """The text ``certificate_to_text()`` would write for ``fname``,
        read without writing anything.
        """
        return sos_get_command_output(
            f"openssl storeutl -r -noout -text -certs "
            f"{shlex.quote(str(fname))}"
        )['output']

# vim: set et ts=4 sw=4 :
