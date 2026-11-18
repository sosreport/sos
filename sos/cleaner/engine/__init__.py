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
left to the maps, the parsers and the preppers, none of which imports
this package.

Both passes over the files of one extracted archive, one file at a
time, as ``FileEngine``: how a file is handled, the items its name and
content hold, and its content and name cleaned."""

import codecs
import contextlib
import os
import shlex
import shutil
import tempfile

from sos.cleaner.engine.audit import (hex_fields, is_audit_log,
                                      rewrite_hex_fields)
from sos.cleaner.mappings import LineTokens
from sos.cleaner.engine.scan import (CERTIFICATE, CLEANED, FAILED, KEEP,
                                     PACKED, REMOVE, SCAN, SKIP, SYMLINK,
                                     UNPARSED, FileAction)
from sos.cleaner.exceptions import CleanerFatalError, system_failure
from sos.utilities import (file_is_binary, sos_get_command_output,
                           file_is_certificate)

# the byte order marks of the encodings a file to clean may be in besides
# UTF-8, longest first: a UTF-32 mark starts with the UTF-16 one
_BOMS = (
    (codecs.BOM_UTF32_LE, 'utf-32-le'), (codecs.BOM_UTF32_BE, 'utf-32-be'),
    (codecs.BOM_UTF16_LE, 'utf-16-le'), (codecs.BOM_UTF16_BE, 'utf-16-be'),
)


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
        self.parsers = ()
        # pass one's classification of each file, by relative path, which
        # the second pass acts on instead of classifying again
        self.file_actions = None
        # files that could not be obfuscated and were removed, by name
        # relative to the archive's root
        self.failed_files = []

    # Trees of kernel and firmware state. A file there that cannot be
    # obfuscated, such as an ACPI table, is the kernel's own data and is
    # kept as it is rather than removed, with or without
    # --keep-binary-files
    kernel_state_dirs = ('sys/firmware/', 'sys/fs/', 'sys/kernel/debug/',
                         'sys/module/')

    def obfuscate_string(self, string_data):
        """The obfuscated form of a file's name or a symlink's target. A
        parser's error is raised, as the name would be kept as written:
        ``obfuscate_arc_file()`` then removes the file.
        """
        for parser in self.parsers:
            string_data = parser.parse_string_for_keys(string_data)
        return string_data

    # TODO: merge content to obfuscate_arc_file as that is the only place we
    # call obfuscate_filename ?
    def obfuscate_filename(self, short_name, filename, was=None):
        """Give the file at ``short_name``, relative to the archive's
        root, its obfuscated name. ``was`` is the name of the member it
        was made from, where that is another: a certificate's for its text.
        """
        _ob_short_name = self.archive.fit_name_max(
            self.obfuscate_string(short_name.split('/')[-1])
        )
        _ob_filename = short_name.replace(short_name.split('/')[-1],
                                          _ob_short_name)
        parent, name = os.path.split(short_name)
        if was is not None:
            self.archive.note_rename(parent, name, os.path.basename(was))

        if _ob_filename != short_name:
            arc_path = filename.split(short_name)[0]
            _ob_path = os.path.join(arc_path, _ob_filename)
            # ensure that any plugin subdirs that contain obfuscated strings
            # get created with obfuscated counterparts
            if not os.path.islink(filename):
                os.rename(filename, _ob_path)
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
            self.archive.note_rename(parent, os.path.basename(_ob_filename),
                                     os.path.basename(was or short_name))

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
        tokens = LineTokens(line)
        for parser in parsers:
            # a parser that fails leaves the line with what it would have
            # replaced: the caller must not keep the file
            line, _count = parser.parse_line(line, tokens)
            count += _count
        return line, count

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
        self.archive.log_debug(
            f"    pid={os.getpid()}: obfuscating {filename}")
        rel_name = os.path.relpath(filename, start=self.archive.extracted_path)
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
        subs = 0
        changed = False
        encoding = text_encoding(filename)
        errors = 'surrogateescape' if encoding == 'utf-8' else 'strict'
        # pylint: disable=consider-using-with
        cleaned = tempfile.NamedTemporaryFile(
            mode='w', encoding=encoding, errors=errors, newline='',
            dir=os.path.dirname(filename), prefix='.sos-clean-', delete=False)
        try:
            with cleaned, open(filename, 'r', encoding=encoding,
                               errors=errors, newline='') as raw:
                for line in raw:
                    new_line, cnt = self.obfuscate_line(line, parsers)
                    if audit:
                        new_line, more = rewrite_hex_fields(
                            new_line,
                            lambda part: self.obfuscate_line(part, parsers))
                        cnt += more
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
        self.archive.log_info(f"Removing '{rel_name}' from archive, as it "
                              f"could not be obfuscated: {err}")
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
        rel_name = os.path.relpath(filename, start=self.archive.extracted_path)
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
            with open(filename, 'r', encoding=text_encoding(filename),
                      errors='replace') as content:
                self._scan_lines(content, parsers, rel_name, result)
        except CleanerFatalError:
            raise
        except Exception as err:
            if system_failure(err):
                raise CleanerFatalError(
                    f"'{rel_name}' could not be scanned: {err!r}") from err
            # pass two would clean it with what the maps lack from it
            self.archive.log_info(f"'{rel_name}' could not be scanned and "
                                  f"is to be removed: {err}")
            result.files[rel_name] = FileAction(FAILED, ())

    @staticmethod
    def _scan_lines(lines, parsers, rel_name, result):
        audit = is_audit_log(rel_name)
        for lineno, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            texts = [(line, 0)]
            if audit:
                texts += [(part, start) for start, _, parts in
                          hex_fields(line) for part in parts]
            for text, at in texts:
                for parser in parsers:
                    for item, column in parser.scan_line(text):
                        result.add(parser.map_file_key, item,
                                   (rel_name, lineno, at + column),
                                   parser.match_kind(text, column))

    def scan_name(self, name, rel_name, result, column=0):
        """Record the items in a name that renaming it would allocate. A
        name is cleaned by every parser's ``parse_string_for_keys()``,
        which runs the parser's pattern on it.

        :param name:        The name, or path, as it would be renamed
        :param rel_name:    The path the name belongs to, for its position
        :param result:      Where the items go
        :param column:      Where ``name`` starts at that position
        """
        for parser in self.parsers:
            for item, col in parser.scan_name(name):
                result.add(parser.map_file_key, item,
                           (rel_name, 0, column + col),
                           parser.match_kind(name, col))

    def certificate_to_text(self, fname):
        """Convert a certificate to text. This is used when cleaner encounters
        a certificate file and the option 'treat_certificates' is 'obfuscate'.
        """
        out_fn = f"{fname}.text"
        self.archive.log_info(f"Converting certificate file '{fname}' to text")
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

# vim: set et ts=4 sw=4 :
