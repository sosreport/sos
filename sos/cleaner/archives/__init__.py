# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import hashlib
import json
import logging
import os
import shlex
import shutil
import stat
import tarfile
import tempfile
import re

# pylint: disable-next=no-name-in-module
from concurrent.futures import ProcessPoolExecutor
from sos.cleaner.mappings import LineTokens
from sos.cleaner.engine.scan import (CERTIFICATE, CLEANED, FAILED, KEEP,
                                     PACKED, REMOVE, SCAN, SKIP, SYMLINK,
                                     UNPARSED, FileAction)
from sos.cleaner.exceptions import CleanerFatalError, system_failure
from sos.utilities import (file_is_binary, sos_get_command_output,
                           file_is_certificate)

# maximum length, in bytes, of a single path component
NAME_MAX = 255
# longest file extension, in bytes, to keep when shortening a name
NAME_EXT_MAX = 16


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
        "[cleaner] skipping tar member %r: %s", member.name, reason)


def _make_safer_extract_filter(dest_path):
    """Build a per-archive extraction filter (closure).

    PEP-706 ``data_filter`` is the primary check.  It rejects special files
    (block devices, FIFOs) that are legitimate sosreport members, so those
    are rescued when their path stays inside the destination tree.
    Out-of-tree symlinks and absolute links are skipped rather than aborting
    the whole extraction.  ``fully_trusted`` is not used: a member-name-only
    ``abspath``/``commonprefix`` guard does not stop a symlink-to-absolute-
    path followed by a regular file of the same relative name.
    """
    abs_dest = os.path.abspath(dest_path)
    data_filter = _sound_data_filter()
    # where the fallback has let a link through, see _under_a_link()
    links = set()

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
                _warn_skip_member(member, err)
                return None

        # no extraction filters in this Python: the checks below stand in
        # for the data filter, and can only go by what the archive says
        if member.name.startswith(('/', os.sep)):
            # as the data filter does
            member.name = member.name.lstrip('/' + os.sep)
        if not _member_path_ok(abs_dest, member):
            _warn_skip_member(member, "path outside destination")
            return None
        member_path = os.path.abspath(os.path.join(abs_dest, member.name))
        if _under_a_link(member_path):
            _warn_skip_member(member, "path leads through a link")
            return None
        if member.issym() or member.islnk():
            links.add(member_path)
        elif member.isfile():
            # the mask the tar and data filters apply first: & 0o755 clears
            # the set-user-id, set-group-id and sticky bits (0o7000) and
            # write for group and others (0o022), and keeps the rest. The
            # data filter's further changes, owner read and write added
            # and execute cleared where the owner has none, are not made
            member.mode &= 0o755
        return member

    return _filter


# python older than 3.8 will hit a pickling error when we go to spawn a new
# process for extraction if this method is a part of the SoSObfuscationArchive
# class. So, the simplest solution is to remove it from the class.
def extract_archive(archive_path, tmpdir):
    with tarfile.open(archive_path) as archive:
        path = os.path.join(tmpdir, 'cleaner')
        filt = _make_safer_extract_filter(path)
        # Honored on 3.12+ (and 3.11.4+). Debian 12 ships 3.11.2, where
        # this attribute is ignored; members must still be pre-filtered.
        archive.extraction_filter = filt

        not_root = os.getuid() != 0
        members = []
        for member in archive.getmembers():
            member = filt(member, path)
            if member is None:
                continue
            # Directories collected from the host may lack u+w or u+x
            # permissions, preventing child members from being created during
            # extract. The data filter already leaves a directory's mode
            # unset (None), which creates it with default permissions.
            if not_root and member.isdir() and member.mode is not None:
                member.mode |= stat.S_IWUSR | stat.S_IXUSR
            # tarfile.makedev() -> os.mknod() needs CAP_MKNOD. Drop device
            # nodes for non-root rather than aborting the whole extract.
            if not_root and member.isdev():
                _warn_skip_member(member, "device node requires root")
                continue
            members.append(member)
        archive.extractall(path, members=members)
        return os.path.join(path, archive.name.split('/')[-1].split('.tar')[0])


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
    prep_files = {}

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
        # files that could not be obfuscated and were removed, by name
        # relative to the archive's root
        self.failed_files = []
        self.packed_dirs = []
        self.is_extracted = False
        self._load_self()
        self.archive_root = ''
        self.keep_binary_files = keep_binary_files
        self.treat_certificates = treat_certificates
        self.parsers = ()
        self._name_max = None
        # pass one's classification of each file, by relative path, which
        # the second pass acts on instead of classifying again
        self.file_actions = None
        # a dry run: a directory target is not changed in any way
        self.read_only = False
        self.log_info(
            f"Loaded {self.archive_path} as type {self.description}"
        )

    def obfuscate_string(self, string_data):
        for parser in self.parsers:
            try:
                string_data = parser.parse_string_for_keys(string_data)
            except CleanerFatalError:
                raise
            except Exception as err:
                self.log_info(f"Error obfuscating string data: {err}")
        return string_data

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

    # TODO: merge content to obfuscate_arc_file as that is the only place we
    # call obfuscate_filename ?
    def obfuscate_filename(self, short_name, filename):
        _ob_short_name = self.fit_name_max(
            self.obfuscate_string(short_name.split('/')[-1])
        )
        _ob_filename = short_name.replace(short_name.split('/')[-1],
                                          _ob_short_name)

        if _ob_filename != short_name:
            arc_path = filename.split(short_name)[0]
            _ob_path = os.path.join(arc_path, _ob_filename)
            # ensure that any plugin subdirs that contain obfuscated strings
            # get created with obfuscated counterparts
            os.rename(filename, _ob_path)

    def set_parsers(self, parsers):
        self.parsers = parsers  # TODO: include this in __init__?

    def _cleaning_parsers(self, action):
        """The parsers that clean a file ``classify_file()`` gave
        ``action``, in their order: pass one scans the file with exactly
        those that pass two cleans it with.
        """
        return [_p for _p in self.parsers
                if _p.map_file_key in action.parsers]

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
        tokens = LineTokens(line)
        for parser in parsers:
            # a parser that fails leaves the line with what it would have
            # replaced: the caller must not keep the file
            line, _count = parser.parse_line(line, tokens)
            count += _count
        return line, count

    # Trees of kernel and firmware state. A file there that cannot be
    # obfuscated, such as an ACPI table, is the kernel's own data and is
    # kept as it is rather than removed, with or without
    # --keep-binary-files
    kernel_state_dirs = ('sys/firmware/', 'sys/fs/', 'sys/kernel/debug/',
                         'sys/module/')

    def classify_file(self, filename):
        """Decide how ``filename`` is handled, without changing anything:
        left alone, removed, kept as it is, or cleaned, and by which parsers.

        :param filename:    Path of the file in the extracted archive
        :type filename:     ``str``

        :returns:   The action and, for a file to clean, the keys of the
                    parsers whose skip patterns do not exclude it
        :rtype:     ``FileAction``
        """
        rel_name = os.path.relpath(filename, start=self.extracted_path)
        if self.should_skip_file(rel_name):
            return FileAction(SKIP, ())
        if self.is_packed_dir_tarball(rel_name):
            return FileAction(PACKED, ())
        in_kernel_state = rel_name.startswith(self.kernel_state_dirs)
        if in_kernel_state and self.should_remove_file(rel_name):
            return FileAction(KEEP, ())
        # one under them that gets here was found not removable just above
        if not self.keep_binary_files and not in_kernel_state and \
                self.should_remove_file(rel_name):
            return FileAction(REMOVE, ())
        if self.keep_binary_files and (file_is_binary(filename) or
                                       self.should_remove_file(rel_name)):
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
        parsers = tuple(
            _p.map_file_key for _p in self.parsers
            if not any(_skip.match(rel_name) for _skip in _p.skip_patterns)
        )
        if not parsers:
            return FileAction(UNPARSED, ())
        return FileAction(action, parsers)

    def set_miss_context(self, rel_name):
        """Name the path being cleaned, for the misses a frozen map
        records.
        """
        for parser in self.parsers:
            parser.mapping.miss_context = rel_name

    def obfuscate_arc_file(self, filename):
        """Pass two over one file: clean its content and its name as its
        classification says. A file this fails for is removed, since it
        cannot be shipped as it was, and noted in ``failed_files``.

        :param filename:    Path of the file in the extracted archive
        :type filename:     ``str``

        :raises CleanerFatalError: if the file can be neither cleaned nor
                                   removed
        """
        self.log_debug(f"    pid={os.getpid()}: obfuscating {filename}")
        rel_name = os.path.relpath(filename, start=self.extracted_path)
        try:
            self.set_miss_context(rel_name)
            action = (self.file_actions or {}).get(rel_name) or \
                self.classify_file(filename)
            if action.action == PACKED:
                # tarballs produced by the report '--pack-dir' option hold
                # collected data the user explicitly asked to retain. We can't
                # obfuscate their contents in place, but unlike other binary
                # files we must not drop them, or that collected data would be
                # silently lost from the cleaned report.
                self.log_warn(
                    f"Keeping packed directory tarball '{rel_name}'; its "
                    "contents are not obfuscated"
                )
                self.obfuscate_filename(rel_name, filename)
                return
            if action.action == KEEP:
                self.obfuscate_filename(rel_name, filename)
                return
            if action.action == REMOVE:
                self.remove_file(rel_name)
                return
            if action.action == FAILED:
                self._drop_failed_file(filename, rel_name,
                                       'the first pass failed on it')
                return
            if action.action == UNPARSED:
                self.log_debug(
                    f"Skipping obfuscation of {rel_name or filename} "
                    f"due to matching file skip pattern"
                )
                return
            if action.action not in CLEANED:
                return
            if action.action == CERTIFICATE:
                # since the original filename is deleted, we must
                # update both "filename" and "rel_name"
                filename = self.certificate_to_text(filename)
                rel_name = os.path.relpath(filename,
                                           start=self.extracted_path)
            _parsers = self._cleaning_parsers(action)
            self.log_debug(f"Obfuscating {rel_name or filename}")
            subs = self._rewrite_file(filename, _parsers)
            if subs:
                self.update_sub_count(subs)

            self.obfuscate_filename(rel_name, filename)

        except CleanerFatalError:
            # the file is left as it was and must not be shipped
            raise
        except Exception as err:
            self._drop_failed_file(filename, rel_name, err)

    def _rewrite_file(self, filename, parsers):
        """Clean the content of ``filename`` with ``parsers``. The cleaned
        copy is written beside the file and takes its place in one step,
        and only if a line changed, so the file is never seen half written
        and another name for the same inode, a hard link, keeps the content
        it had. Bytes that are not UTF-8 and the line endings pass through
        as they are, whatever the locale.

        :returns:   The number of matches the parsers found
        :rtype:     ``int``
        """
        subs = 0
        changed = False
        # pylint: disable=consider-using-with
        cleaned = tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', errors='surrogateescape', newline='',
            dir=os.path.dirname(filename), prefix='.sos-clean-', delete=False)
        try:
            with cleaned, open(filename, 'r', encoding='utf-8',
                               errors='surrogateescape', newline='') as raw:
                for line in raw:
                    new_line, cnt = self.obfuscate_line(line, parsers)
                    subs += cnt
                    changed = changed or new_line != line
                    cleaned.write(new_line)
            if changed:
                was = os.stat(filename)
                shutil.copystat(filename, cleaned.name)
                try:
                    os.chown(cleaned.name, was.st_uid, was.st_gid)
                except OSError:
                    # without root the copy stays ours, as the file was
                    pass
                os.replace(cleaned.name, filename)
        finally:
            if os.path.exists(cleaned.name):
                os.remove(cleaned.name)
        return subs

    def _drop_failed_file(self, filename, rel_name, err):
        """Remove a file that could not be obfuscated, in whatever state
        the attempt left it, and note it for the cleaner to report.

        :raises CleanerFatalError: if it cannot be removed either, or the
                                   system failed rather than the file, as
                                   a full disk does: it is then kept
        """
        if system_failure(err):
            raise CleanerFatalError(
                f"'{rel_name}' could not be obfuscated: {err!r}") from err
        self.log_info(f"Removing '{rel_name}' from archive, as it could "
                      f"not be obfuscated: {err}")
        try:
            # a certificate may already have been replaced by its text
            for path in (filename, f"{filename}.text"):
                if os.path.lexists(path):
                    os.remove(path)
        except OSError as rm_err:
            raise CleanerFatalError(
                f"'{rel_name}' could not be obfuscated ({err}) and could "
                f"not be removed ({rm_err})"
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
        rel_name = os.path.relpath(filename, start=self.extracted_path)
        try:
            action = self.classify_file(filename)
            result.files[rel_name] = action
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
                self._scan_lines(lines, parsers, rel_name, result)
                return
            with open(filename, 'r', encoding='utf-8',
                      errors='replace') as content:
                self._scan_lines(content, parsers, rel_name, result)
        except CleanerFatalError:
            raise
        except Exception as err:
            if system_failure(err):
                raise CleanerFatalError(
                    f"'{rel_name}' could not be scanned: {err!r}") from err
            # pass two would clean it with what the maps lack from it
            self.log_info(f"'{rel_name}' could not be scanned and is to be "
                          f"removed: {err}")
            result.files[rel_name] = FileAction(FAILED, ())

    @staticmethod
    def _scan_lines(lines, parsers, rel_name, result):
        for lineno, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            for parser in parsers:
                for item, column in parser.scan_line(line):
                    result.add(parser.map_file_key, item,
                               (rel_name, lineno, column))

    def scan_name(self, name, rel_name, result, column=0):
        """Record the items in a name that renaming it would allocate. A
        name is cleaned by every parser's ``parse_string_for_keys()``, in
        which only the parsers with compiled regexes run their pattern.

        :param name:        The name, or path, as it would be renamed
        :param rel_name:    The path the name belongs to, for its position
        :param result:      Where the items go
        :param column:      Where ``name`` starts at that position
        """
        for parser in self.parsers:
            if not parser.compile_regexes:
                continue
            for item, col in parser.scan_name(name):
                result.add(parser.map_file_key, item,
                           (rel_name, 0, column + col))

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
        if self.is_tarfile:
            # pylint: disable=consider-using-with
            self.tarobj = tarfile.open(self.archive_path)

    def get_nested_archives(self):
        """Return a list of ObfuscationArchives that represent additional
        archives found within the target archive. For example, an archive from
        `sos collect` will return a list of ``SoSReportArchive`` objects.

        This should be overridden by individual types of ObfuscationArchive's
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
        try:
            return tarfile.is_tarfile(self.archive_path)
        except Exception:
            return False

    def certificate_to_text(self, fname):
        """Convert a certificate to text. This is used when cleaner encounters
        a certificate file and the option 'treat_certificates' is 'obfuscate'.
        """
        out_fn = f"{fname}.text"
        self.log_info(f"Converting certificate file '{fname}' to text")
        result = sos_get_command_output(
            f"openssl storeutl -r -noout -out {shlex.quote(out_fn)} "
            f"-text -certs {shlex.quote(str(fname))}"
        )
        if result['status'] != 0 or not os.path.exists(out_fn):
            # the caller removes a file that was not obfuscated
            raise OSError(f"openssl could not convert it to text: "
                          f"{result['output'].strip()}")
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

    def get_file_content(self, fname):
        """Return the content from the specified fname. Particularly useful for
        tarball-type archives so we can retrieve prep file contents prior to
        extracting the entire archive.

        The content is read as the cleaning passes read it: a byte that is
        not UTF-8 is replaced, not a reason to lose the rest of the file. A
        file that is missing or cannot be read gives an empty string.
        """
        try:
            if self.is_extracted is False and self.is_tarfile:
                member = self.tarobj.extractfile(self.format_file_name(fname))
                if member is None:
                    # a directory or a special file of that name
                    return ''
                return member.read().decode('utf-8', errors='replace')
            with open(self.format_file_name(fname), 'r', encoding='utf-8',
                      errors='replace') as to_read:
                return to_read.read()
        except KeyError:
            self.log_debug(
                f"Unable to retrieve {fname}: no such file in archive"
            )
        except Exception as err:
            # as from a tarball that is cut short
            self.log_debug(f"Failed to get contents of {fname}: {err}")
        return ''

    def extract(self, quiet=False):
        if self.is_tarfile:
            if not quiet:
                self.report_msg("Extracting...")
            self.extracted_path = self.extract_self()
            self.is_extracted = True
            self.tarobj = None    # we can't pickle this & not further needed
        else:
            self.extracted_path = self.archive_path
        # if we're running as non-root (e.g. collector), then we can have a
        # situation where a particular path has insufficient permissions for
        # us to rewrite the contents and/or add it to the ending tarfile.
        # Unfortunately our only choice here is to change the permissions
        # that were preserved during report collection. A dry run only reads,
        # so it leaves a directory target exactly as it is
        if os.getuid() != 0 and (self.is_extracted or not self.read_only):
            self.log_debug('Verifying permissions of archive contents')
            for dirname, dirs, files in os.walk(self.extracted_path):
                try:
                    for _dir in dirs:
                        _dirname = os.path.join(dirname, _dir)
                        _dir_perms = os.stat(_dirname).st_mode
                        os.chmod(_dirname, _dir_perms | stat.S_IRWXU)
                    for filename in files:
                        fname = os.path.join(dirname, filename)
                        # protect against symlink race conditions
                        if not os.path.exists(fname) or os.path.islink(fname):
                            continue
                        if (not os.access(fname, os.R_OK) or not
                                os.access(fname, os.W_OK)):
                            self.log_debug(
                                "Adding owner rw permissions to "
                                f"{fname.split(self.archive_path)[-1]}"
                            )
                            os.chmod(fname, stat.S_IRUSR | stat.S_IWUSR)
                except Exception as err:
                    self.log_debug(f"Error while trying to set perms: {err}")
        self.packed_dirs = self._load_packed_dirs()
        self.log_debug(f"Extracted path is {self.extracted_path}")

    def rename_top_dir(self, new_name):
        """Rename the top-level directory to new_name, which should be an
        obfuscated string that scrubs the hostname from the top-level dir
        which would be named after the unobfuscated sos report
        """
        _path = self.extracted_path.replace(self.archive_name, new_name)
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

    def build_tar_file(self, method):
        """Pack the extracted archive as a tarfile to then be re-compressed
        """
        mode = 'w'
        tarpath = self.extracted_path + '-obfuscated.tar'
        compr_args = {}
        if method:
            mode += f":{method}"
            tarpath += f".{method}"
            if method == 'xz':
                compr_args = {'preset': 3}
            else:
                compr_args = {'compresslevel': 6}
        self.log_debug(f"Building tar file {tarpath}")
        with tarfile.open(tarpath, mode=mode, **compr_args) as tar:
            tar.add(self.extracted_path,
                    arcname=os.path.split(self.archive_name)[1],
                    filter=self._without_owner_names)
        return tarpath

    @staticmethod
    def _without_owner_names(member):
        """A filter for ``TarFile.add()``. tarfile looks a member's owner
        and group names up on the machine that cleans the archive: the
        login name of whoever runs sos clean without root, or whatever
        that machine calls the numeric owner a file came with. Neither
        belongs in every header of an obfuscated archive. The numeric ids
        are kept.
        """
        member.uname = member.gname = ''
        return member

    def compress(self, method):
        """Execute the compression command, and set the appropriate final
        archive path for later reference by SoSCleaner on a per-archive basis
        """
        try:
            self.final_archive_path = self.build_tar_file(method)
        except Exception as err:
            self.log_debug(f"Exception while re-compressing archive: {err}")
            raise
        self.log_debug(f"Compressed to {self.final_archive_path}")
        try:
            self.remove_extracted_path()
        except Exception as err:
            self.log_debug(f"Failed to remove extraction directory: {err}")
            self.report_msg('Failed to remove temporary extraction directory')

    def remove_extracted_path(self):
        """After the tarball has been re-compressed, remove the extracted path
        so that we don't take up that duplicate space any longer during
        execution
        """
        try:
            self.log_debug(f"Removing {self.extracted_path}")
            shutil.rmtree(self.extracted_path)
        except OSError:
            os.chmod(self.extracted_path, stat.S_IWUSR)
            if os.path.isfile(self.extracted_path):
                os.remove(self.extracted_path)
            else:
                shutil.rmtree(self.extracted_path)

    def extract_self(self):
        """Extract an archive into our tmpdir so that we may inspect it or
        iterate through its contents for obfuscation
        """

        with ProcessPoolExecutor(1) as _pool:
            _path_future = _pool.submit(extract_archive,
                                        self.archive_path, self.tmpdir)
            path = _path_future.result()
            return path

    def get_symlinks(self):
        """Iterator for a list of symlinks in the archive"""
        for dirname, dirs, files in os.walk(self.extracted_path):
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
        for dirname, _, files in os.walk(self.extracted_path):
            for filename in files:
                _fname = os.path.join(dirname, filename.lstrip('/'))
                if not os.path.islink(_fname):
                    yield _fname

    def get_directory_list(self):
        """Return a list of all directories within the archive"""
        dir_list = []
        for dirname, _, _ in os.walk(self.extracted_path):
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

        if (not os.path.isfile(self.get_file_path(filename)) and not
                os.path.islink(self.get_file_path(filename))):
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
        obvious_removes = [
            r'.*\.gz$',  # TODO: support flat gz/xz extraction
            r'.*\.xz$',
            r'.*\.bzip2$',
            r'.*\.tar\..*',  # TODO: support archive unpacking
            r'.*\.txz$',
            r'.*\.tgz$',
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
        if os.path.isfile(_full_path):
            return file_is_binary(_full_path)
        # don't fail on dir-level symlinks
        return False

    def _load_packed_dirs(self):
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
        manifest = self.get_file_content('sos_reports/manifest.json')
        if not manifest:
            return []
        try:
            report_md = json.loads(manifest)['components']['report']
            return [
                f"{path.rstrip(os.sep).lstrip(os.sep)}.tar"
                for path in report_md.get('packed_dirs', [])
            ]
        except Exception as err:
            self.log_debug(f"Could not load packed_dirs from manifest: {err}")
            return []

    def is_packed_dir_tarball(self, rel_name):
        """Determine if the file is a tarball produced by the report
        '--pack-dir' option, which collapses a collected directory tree into a
        single archive member (e.g. ``/proc/fs`` becomes ``proc/fs.tar``),
        recording it in the manifest's ``packed_dirs`` list.

        Such tarballs are binary and so would otherwise be removed by the
        cleaner, but they hold collected data the user asked to retain, so the
        caller keeps them in the archive instead. Tarballs not listed in the
        manifest are ordinary collected files and are left to the normal
        removal logic.

        :param rel_name:    Path of the file relative to the archive root
        :type rel_name:     ``str``

        :returns:   ``True`` if the file is a packed directory tarball
        :rtype:     ``bool``
        """
        return rel_name in self.packed_dirs

# vim: set et ts=4 sw=4 :
