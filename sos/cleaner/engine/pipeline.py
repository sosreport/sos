# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""The one way an archive is cleaned: an ``ArchiveRun`` per archive, the
steps the parent takes for it, driven by an ``ArchivePipeline`` that runs
its extraction, its two passes and its repack in child processes.
"""

import contextlib
import os
import re
import shutil
import sys
import tempfile

from datetime import datetime
from multiprocessing import connection

from sos.cleaner.archives import extract_archive
from sos.cleaner.engine.context import ArchiveCounts
from sos.cleaner.engine import FilePart, free_path
from sos.cleaner.exceptions import (CleanerFatalError, error_text,
                                    system_failure)
from sos.cleaner.engine.scan import (CERTIFICATE, REMOVE, ScanResult,
                                     manifest_plugins, skipped_by_all)
from sos.cleaner.engine.workers import (FileProgress, Step, WorkerFailed,
                                        WorkerPool)
from sos.utilities import ProgressBar, get_human_readable

# the names of compressed files, as logrotate's rotated logs, which are
# removed whole
COMPRESSED = re.compile(r'\.(?:gz|xz|bz2|bzip2|zst|lz4|tgz|txz|zip)$')

# how long the parent waits for a worker that has sent its result to exit
LEAVE = 0.2
# how many nodes of a sos collect archive may be extracted at one time when
# they overlap
NODE_LIMIT = 2


def _pack_node(archive, method, threads):
    """The work of a node's repack step: its tarball's path"""
    archive.compress(method, threads)
    return archive.final_archive_path


def link_name(archive, symlink):
    """The path of ``symlink`` in ``archive``, from the archive's root."""
    return os.path.relpath(symlink, archive.extracted_path)


def renamed_directories(archive):
    """The directories of ``archive`` the parent renames after pass two,
    as ``(dirpath, name)``, in the order it renames them: the deepest
    first, and those of one directory in name order, so that of two names
    that obfuscate to one the same one is given it on every run. Pass one
    scans the same names. A symlink to a directory is renamed as a
    symlink, see ``renamed_symlinks()``. The directories sos writes at the
    top of a report, as sos_reports/, keep their names, which a second run
    and support tools look for, whatever names a host or a login.
    """
    top = os.path.normpath(archive.extracted_path)
    for dirpath in sorted(archive.get_directory_list(), reverse=True):
        at_top = os.path.normpath(dirpath) == top
        for name in sorted(os.listdir(dirpath)):
            path = os.path.join(dirpath, name)
            if os.path.isdir(path) and not os.path.islink(path) and \
                    path not in archive.kept_dirs and \
                    not (at_top and name.startswith('sos_')):
                yield dirpath, name


def renamed_symlinks(archive, parsers):
    """The symlinks of ``archive`` the parent renames after pass two, as
    ``(symlink, name, skipped)``, ``name`` its path from the archive's
    root. Pass two leaves the name of one ``skipped`` alone, as renaming
    it would break it where its target was not cleaned, and pass one does
    not scan it either. A link is skipped by the path it had, as pass one
    saw it, which a directory renamed before the links may have changed.
    """
    ledger = archive.ledger
    for symlink in archive.get_symlinks():
        name = link_name(archive, symlink)
        was = name if ledger is None else ledger.original(name)
        yield symlink, name, skipped_by_all(parsers, was)


def scan_names(archive, parsers, result):
    """Pass one over the names the parent renames after pass two: the
    archive's own name, every directory name, and each symlink's own name
    and target, as ``ArchiveRun.rename()`` hands them to the maps.

    :param parsers:     The run's parsers
    :type parsers:      ``list``

    :param result:      Where the items go
    :type result:       ``ScanResult``
    """
    engine = archive.engine
    engine.scan_name(archive.archive_name, '', result)
    for dirpath, _name in renamed_directories(archive):
        engine.scan_name(
            _name,
            os.path.relpath(os.path.join(dirpath, _name),
                            archive.extracted_path),
            result
        )
    for symlink, _sym, skipped in renamed_symlinks(archive, parsers):
        if skipped:
            continue
        base = os.path.basename(_sym)
        engine.scan_name(base, _sym, result, column=len(_sym) - len(base))
        engine.scan_name(os.readlink(symlink), _sym, result,
                         column=len(_sym) + 1)


def unrenamed_text(count):
    """What is said of ``count`` directories and symlinks that kept names
    that were to be obfuscated, by the archive and for the run"""
    if count == 1:
        return ("1 directory or symlink could not be renamed and keeps a "
                "name that was to be obfuscated")
    return (f"{count} directories or symlinks could not be renamed and "
            f"keep names that were to be obfuscated")


def archive_worker(pool):
    """Body of one worker process of ``pool``, a ``WorkerPool``: take the
    pool's files, or parts of files, one after another until none is
    left, and do its task to each. 'scan' runs pass one over the file and
    sends back one ``ScanResult``. 'obfuscate' is pass two: it cleans the
    file with the maps frozen, as the allocation round left them, and
    sends back the archive's counts, the misses, ``{map key: {item:
    path}}``, the names of the files it removed because they could not be
    cleaned, the renames it made, see ``note_rename()``, what it made of
    each part, see ``FileEngine.join_parts()``, every path it left an
    item in, and the names it gave the files it cleaned, which the parent
    gives them, see ``FileEngine.rename_files()``.
    """
    arc = pool.archive
    engine = arc.engine
    if pool.root is not None:
        arc.extracted_path = pool.root
    result = ScanResult() if pool.task == 'scan' else None
    written = []
    try:
        if pool.task == 'obfuscate':
            arc.renames = []
            engine.renaming = []
            engine.run_pass.freeze()
        # no map changes in this process from here on
        engine.run_pass.values_real = not arc.cleaned_before
        for parser in engine.parsers:
            parser.remember()
        while True:
            item = pool.next_file()
            if item is None:
                if result is None:
                    found, left = engine.pass_misses()
                    result = (arc.files_obfuscated_count,
                              arc.total_sub_count, arc.removed_file_count,
                              found, engine.failed_files, arc.renames,
                              written, left, engine.renaming)
                try:
                    pool.send(result)
                except OSError:
                    # the parent finds this worker gone without a result,
                    # and fails the archive
                    pass
                break
            file, size = item
            engine.progress = FileProgress(pool, size)
            if pool.task == 'scan':
                if isinstance(file, FilePart):
                    engine.scan_part(file, result)
                else:
                    engine.scan_arc_file(file, result)
            elif isinstance(file, FilePart):
                written.append(engine.obfuscate_part(file))
            else:
                engine.obfuscate_arc_file(file)
            engine.progress.done()
    except KeyboardInterrupt:
        # catch user's interruption cleanly in the child process
        engine.drop_parts(written)
    except CleanerFatalError as err:
        # the parent sees the exit code and fails the archive, saying why
        engine.drop_parts(written)
        # the console is the parent's, whose progress line this would
        # break: the parent says it, see WorkerPool.why_broken()
        arc.log_debug(f"Worker {os.getpid()} stopping: {err}")
        pool.send_failure(err)
        sys.exit(1)
    except Exception as err:
        pool.send_failure(repr(err))
        raise


def add_summary(summary, more):
    """Fold ``more``, what an allocation round's step added, ``{map key:
    {item: position}}``, into ``summary``, what the steps before it added.
    """
    for key, added in more.items():
        found = summary.setdefault(key, {})
        for item, position in added.items():
            found.setdefault(item, position)


def add_misses(misses, found):
    """Fold ``found`` into ``misses``, both ``{map key: {item: path}}``,
    keeping the least path for an item, so the result does not depend on
    which worker saw it.
    """
    for key, items in found.items():
        known = misses.setdefault(key, {})
        for item, path in items.items():
            if item not in known or path < known[item]:
                known[item] = path


class ArchiveRun():
    """One archive's way through the pipeline: where it stands, and the
    steps the parent takes for it between those of its child processes.

    In order: ``begin()``; the extraction; pass one, then
    ``end_pass_one()``; ``allocate()``, the allocation round; pass two,
    then ``end_pass_two()``; the repack, or ``repack_failed()``; and
    ``complete()``. A dry run's archive is done after the round. A report
    of a sos collect archive, and its own files, come with pass one and
    the round done, see ``CollectScan``: ``ready_pass_two()`` follows the
    extraction. An archive whose step fails is given up, see
    ``give_up()``, and the others go on.

    :param context:     What the run it is part of works with
    :type context:      ``RunContext``

    :param index:       Its place in the pipeline
    :type index:        ``int``

    :param archive:     The archive or directory
    :type archive:      ``SoSObfuscationArchive``

    :param outer:       Whether it is a sos collect archive's own files,
                        cleaned after its reports and packed with them by
                        ``rebuild_nested_archive()``
    :type outer:        ``bool``

    :param node:        Whether it is one of a sos collect archive's reports
    :type node:         ``bool``
    """

    (WAITING, EXTRACTING, EXTRACTED, SCANNING, SCANNED, REWRITING, PACKING,
     DONE, FAILED) = range(9)

    def __init__(self, context, index, archive, outer=False, node=False):
        self.context = context
        self.index = index
        self.archive = archive
        self.dry = context.options.dry_run
        self.outer = outer
        self.node = node
        self.stage = self.WAITING
        # the extraction or repack running, or the pool scanning or
        # rewriting its files
        self.step = None
        self.pool = None
        # what pass one found, until the allocation round has used it
        self.result = None
        # where a dry run of a directory target unpacks its '--pack-dir'
        # tarballs, and what pass one found in the target itself while
        # their files are scanned, see shadow_packed()
        self.shadow = None
        self.held = []
        # the classification of its files the collect's scan gave, which
        # takes the place of pass one and the round
        self.found = None
        self.md = None
        # the compressed files pass two removes
        self.compressed = []
        # the certificates pass two writes as text, by their paths as found
        self.certificates = set()
        self.started = None
        # what end_pass_two() counted, for complete()
        self.counts = None
        # the paths pass two and the renames left an item in
        self.missed_in = set()
        self.size = 0
        # the threads its pack step compresses with, while it packs
        self.pack_threads = 0

    @property
    def on_disk(self):
        """Whether its extraction takes up room in the tmp dir"""
        return self.EXTRACTING <= self.stage <= self.PACKING

    @property
    def over(self):
        return self.stage >= self.DONE

    @property
    def cleaned(self):
        """Whether it is a report cleaned, to be written"""
        return self.stage == self.DONE and not (self.dry or self.outer)

    @property
    def failed_msg(self):
        return "Scan failed" if self.dry else "Obfuscation failed"

    def begin(self):
        """Say which archive is next, and open its section of the
        manifest. The collect archive's own files are not named: they
        are the archive the run was given.
        """
        if not self.outer:
            verb = 'Scanning' if self.dry else 'Obfuscating'
            shown = self.archive.archive_path
            if self.context.options.console_shipped:
                shown = self.archive.archive_name
            self.context.ui_log.info(f"{verb} {shown}")
        if not self.dry:
            self.md = self.context.manifest.add_section(
                self.archive.archive_name)
            self.started = datetime.now()
            self.md.add_field('start_time', self.started)

    def files(self):
        """``(path, size)`` of every file of the archive, largest first,
        the order the workers take them in. The paths are as the workers
        open them: absolute, or relative to the working directory, as the
        target was given.
        """
        files = sorted(
            ((f, os.path.getsize(f)) for f in self.archive.get_files()),
            key=lambda x: x[1], reverse=True
        )
        # before either pass, so that nothing is shipped from them
        self.archive.drop_unlisted()
        return files

    def work(self, task):
        """What the workers of ``task``, 'scan' or 'obfuscate', take: the
        files, the largest cut in parts, see ``FileEngine.plan_work()``.
        """
        engine = self.archive.engine
        return engine.plan_work(
            self.files(), self.context.options.jobs,
            engine.file_actions if task == 'obfuscate' else None)

    def end_pass_one(self, parts):
        """What follows the workers of pass one: add up what they found and
        scan the names the parent renames, for ``allocate()``.

        :param parts:   What each worker sent
        :type parts:    iterable of ``ScanResult``
        """
        result = ScanResult()
        held, self.held = self.held, []
        for part in held + list(parts):
            result.merge(part)
        result.join_parts()
        with self.context.rounds.values_as_found(self.archive):
            if self.shadow is not None:
                try:
                    with self.in_shadow():
                        self.scan_names(result)
                finally:
                    self.remove_shadow()
            self.scan_names(result)
        self.result = result

    def shadow_packed(self):
        """Unpack the '--pack-dir' tarballs of a directory target in a dry
        run, which leaves the target as it is, into a scratch directory of
        the tmp dir instead, each as its directory of the archive, see
        ``unpack_dirs()``, so that pass one goes on over their files there
        as a real run's scans them in the target, see ``in_shadow()``.

        :returns:   Whether any was unpacked
        :rtype:     ``bool``
        """
        archive = self.archive
        if archive.is_extracted or not archive.read_only or \
                not archive.packed_dirs:
            return False
        base = os.path.join(archive.tmpdir, 'cleaner')
        os.makedirs(base, exist_ok=True)
        self.shadow = tempfile.mkdtemp(prefix='packed-', dir=base)
        try:
            if archive.unpack_dirs(into=self.shadow):
                return True
        except BaseException:
            self.remove_shadow()
            raise
        self.remove_shadow()
        return False

    @contextlib.contextmanager
    def in_shadow(self):
        """Within this, the archive's files are those ``shadow_packed()``
        unpacked, at their paths in the archive."""
        archive = self.archive
        was, archive.extracted_path = archive.extracted_path, self.shadow
        try:
            yield
        finally:
            archive.extracted_path = was

    def remove_shadow(self):
        """Remove what ``shadow_packed()`` unpacked, if anything."""
        shadow, self.shadow = self.shadow, None
        if shadow is not None:
            shutil.rmtree(shadow, ignore_errors=True)

    def scan_names(self, result):
        """Pass one over the names the parent renames after the workers,
        see ``scan_names()``.

        :param result:      Where the items go
        :type result:       ``ScanResult``
        """
        scan_names(self.archive, self.context.parsers, result)

    def allocate(self, last=True):
        """The allocation round for what pass one found. It readies the
        archive for pass two, or for a dry run ends with it: what the round
        gave new values is proposed, see ``RunResults.propose()``, with
        where it was first seen as a path that starts with the archive's
        name, and the archive's extraction is removed.

        :param last:    Whether it is the last pass one of the run, after
                        which the short names left as written are said,
                        see ``RunContext.warn_of_short_names()``
        :type last:     ``bool``

        :returns:   Whether pass two follows
        :rtype:     ``bool``
        """
        rounds = self.context.rounds
        result, self.result = self.result, None
        with rounds.locked(), rounds.values_as_found(self.archive):
            summary = rounds.allocate(result)
            # and those of the manifest sos report --clean writes once
            # cleaned
            plugins = result.plugins | manifest_plugins(
                self.archive.latest_manifest())
            self.context.leave_plugin_words(plugins, result.files)
            self.context.heed_keywords()
            add_summary(summary, rounds.allocate_noted(result))
        self.context.add_short_names(summary)
        if last:
            self.context.warn_of_short_names()
        if self.dry:
            for key, booty in summary.items():
                for item, position in booty.items():
                    self.context.results.propose(
                        key, item, os.path.join(self.archive.archive_name,
                                                position[0]))
            self.archive.report_msg("Scan completed")
            self.remove_extraction()
            return False
        self.ready_pass_two(result.files)
        return True

    def ready_pass_two(self, files):
        """Ready the archive for pass two, with ``files``, the
        classification pass one gave each file, ``{path: FileAction}``.
        """
        self.archive.report_msg("Beginning obfuscation...")
        self.compressed = sorted(
            name for name, action in (files or {}).items()
            if action.action == REMOVE and COMPRESSED.search(name))
        self.certificates = {name for name, action in (files or {}).items()
                             if action.action == CERTIFICATE}
        if not self.archive.is_tarfile:
            # cleaned where it is, not in an extraction of ours
            self.context.results.changed_in_place = True
            # before any value is written, as a run that stops part
            # way leaves them in it
            self.archive.note_cleaned()
        self.archive.engine.file_actions = files
        self.context.prepare_lookups()

    def end_pass_two(self, parts):
        """What follows the workers of pass two: add up what they sent,
        do the parent's renames, and report the misses, the directories
        that could not be renamed and the files removed.

        :param parts:   What each worker sent, see ``archive_worker()``
        :type parts:    ``list``

        :returns:   The archive's obfuscated name, and what pass two
                    counted
        :rtype:     ``tuple``, ``(str, ArchiveCounts)``
        """
        archive = self.archive
        context = self.context
        archive.engine.file_actions = None
        files_obfuscated_count = total_sub_count = removed_file_count = 0
        misses = {}
        failed = []
        written = []
        renaming = []
        self.missed_in = set()
        for foc, tsc, rfc, found, dropped, renamed, made, left, named in \
                parts:
            files_obfuscated_count += foc
            total_sub_count += tsc
            removed_file_count += rfc
            add_misses(misses, found)
            self.missed_in.update(left)
            failed.extend(dropped)
            written.extend(made)
            renaming.extend(named)
            # before the parent's own renames, which these parents predate
            for parent, new_name, old_name, current in renamed:
                archive.ledger.note_rename(parent, new_name, old_name,
                                           current=current)
        unrenamed = []
        with context.rounds.values_as_found(archive):
            joined = self.rename(misses, unrenamed, written, renaming)
            top_name = joined[0]
            files_obfuscated_count += joined[1]
            total_sub_count += joined[2]
            context.dress_ledger(archive.ledger)
        archive.note_cleaned()
        # under the names the renames gave them, and with the owner names
        # the maps write
        archive.repack_dirs()
        self.counts = ArchiveCounts(
            files_obfuscated_count, total_sub_count, removed_file_count,
            self.report_misses(misses), self.report_unrenamed(unrenamed),
            context.report_failed_files(archive, self.md, failed),
            self.report_missed_in())
        return top_name, self.counts

    def rename(self, misses, unrenamed, written=(), renaming=()):
        """What pass two leaves to the parent: the files the workers
        cleaned in parts, put together; the names of the files the workers
        cleaned, see ``FileEngine.rename_files()``; directory names and
        symlinks; and the name the archive is repacked under. They run
        with the maps frozen, as the workers did, so a name pass one did
        not see is added to ``misses`` rather than given a value.

        :param misses:      The workers' misses, ``{key: {item: path}}``
        :type misses:       ``dict``

        :param unrenamed:   Where the directories and symlinks that could
                            not be renamed go, by their paths in the archive
        :type unrenamed:    ``list``

        :param written:     What the workers made of each part
        :type written:      ``list`` of ``PartWritten``

        :param renaming:    The names the workers gave the files they
                            cleaned, see ``FileEngine.obfuscate_filename()``
        :type renaming:     ``list``

        :returns:   The archive's obfuscated name, and how many of the
                    files put together had matches, and how many
        :rtype:     ``tuple``, ``(str, int, int)``

        :raises CleanerFatalError: if the archive's name cannot be cleaned
        """
        run_pass = self.context.run_pass
        run_pass.freeze()
        engine = self.archive.engine
        try:
            engine.renaming = list(renaming)
            try:
                joined = engine.join_parts(written)
                engine.rename_files(engine.renaming)
            finally:
                engine.renaming = None
            unrenamed.extend(self.rename_directories())
            unrenamed.extend(self.rename_symlinks())
            self.archive.engine.set_miss_context('')
            name = self.archive.archive_name
            if self.archive.cleaned_before:
                # named for the tarball sos clean wrote, to which the
                # repack adds '-obfuscated' again: its top directory keeps
                # the name it had. A node's replaces it in the collect, and
                # a report given alone is never written over the archive
                # it was given, see SoSCleaner.beside_target()
                name = name.removesuffix('-obfuscated')
            return (self.context.obfuscate_string(name),) + joined
        finally:
            self.missed_in.update(run_pass.missed_in)
            thawed = run_pass.thaw()
            add_misses(misses, {p.map_file_key: thawed.get(p.mapping, {})
                                for p in self.context.parsers})

    def rename_symlinks(self):
        """Iterate over symlinks in the archive and obfuscate their names.
        The content of the link target will have already been cleaned, and this
        second pass over just the names of the links is to ensure we avoid a
        possible race condition dependent on the order in which the link or the
        target get obfuscated.

        :returns:   The symlinks that could not be renamed, by their paths
                    in the archive
        :rtype:     ``list``
        """
        archive = self.archive
        context = self.context
        context.log_info("Obfuscating symlink names",
                         caller=archive.archive_name)
        unrenamed = []
        for symlink, _sym, skipped in renamed_symlinks(archive,
                                                       context.parsers):
            try:
                if skipped:
                    context.log_debug(
                        f"Skipping obfuscation of symlink {_sym} due to skip "
                        f"pattern match"
                    )
                    continue
                context.log_debug(f"Obfuscating symlink {_sym}",
                                  caller=archive.archive_name)
                archive.engine.set_miss_context(_sym)
                self._rename_symlink(symlink, _sym)
            except CleanerFatalError:
                raise
            except Exception as err:
                self._fail_on_system(err, f"symlink '{_sym}'")
                unrenamed.append(_sym)
                context.log_debug(f"could not rename symlink '{_sym}': "
                                  f"{error_text(err)}",
                                  caller=archive.archive_name)
        return unrenamed

    def _rename_symlink(self, symlink, rel_path):
        """Give ``symlink``, at ``rel_path`` in the archive, the obfuscated
        form of its own name, the directories it is in being renamed
        already, and of its target: a new link, made before the old one
        is removed, so that a link that cannot be made leaves the old one.
        A name something beside it has already is given the first free
        one of that name with -1, -2 and so on appended.
        """
        archive = self.archive
        obfuscate = self.context.obfuscate_name
        dirpath, name = os.path.split(symlink)
        target = os.readlink(symlink)
        new_name = archive.fit_name_max(obfuscate(name))
        new_target = self._text_target(rel_path, target) or \
            archive.fit_path_name_max(obfuscate(target), target)
        if new_name == name:
            if new_target != target:
                # replaced where it is, in one step
                rollerblade = free_path(dirpath, ".sos-clean-link")
                os.symlink(new_target, rollerblade)
                try:
                    os.replace(rollerblade, symlink)
                except OSError:
                    os.remove(rollerblade)
                    raise
            return
        new_path = free_path(dirpath, new_name)
        os.symlink(new_target, new_path)
        os.remove(symlink)
        # where the directory renames have left it
        archive.note_rename(os.path.dirname(rel_path),
                            os.path.basename(new_path), name, current=True)

    def _text_target(self, rel_path, target):
        """Where the link at ``rel_path`` in the archive, to ``target``,
        is to point once its target, a certificate, is written as text
        under another name, see ``FileEngine.certificate_to_text()``: at
        that, by the path the renames gave it, as it named the certificate,
        from its own directory or from the archive's root. None for a link
        to anything else.
        """
        ledger = self.archive.ledger
        if not self.certificates or ledger is None:
            return None
        link_was = ledger.original(rel_path)
        if os.path.isabs(target):
            found = os.path.normpath(target.lstrip('/'))
        else:
            found = os.path.normpath(
                os.path.join(os.path.dirname(link_was), target))
        if found not in self.certificates:
            return None
        text = ledger.current(found)
        top = self.archive.extracted_path
        if not os.path.isfile(os.path.join(top, text)):
            return None
        if os.path.isabs(target):
            return f"/{text}"
        return os.path.relpath(os.path.join(top, text),
                               os.path.join(top, os.path.dirname(rel_path)))

    def rename_directories(self):
        """For all directories that exist within the archive, obfuscate the
        directory name if it contains sensitive strings found during
        execution. A directory whose obfuscated name something beside it
        has already, as when two names obfuscate to one, is given the first
        free one of that name with -1, -2 and so on appended. A directory
        that still cannot be renamed keeps its name, and the others are
        still renamed.

        :returns:   The directories that could not be renamed, by their
                    paths in the archive
        :rtype:     ``list``
        """
        archive = self.archive
        context = self.context
        context.log_info("Obfuscating directory names in archive "
                         f"{archive.archive_name}")
        unrenamed = []
        for dirpath, _name in renamed_directories(archive):
            _dirname = os.path.join(dirpath, _name)
            rel_dir = os.path.relpath(_dirname, archive.extracted_path)
            archive.engine.set_miss_context(rel_dir)
            try:
                _ob_dirname = archive.fit_name_max(
                    context.obfuscate_name(_name)
                )
            except CleanerFatalError:
                raise
            except Exception as err:
                self._fail_on_system(err, f"directory '{rel_dir}'")
                unrenamed.append(rel_dir)
                context.log_debug(f"could not obfuscate the name of "
                                  f"directory '{rel_dir}': "
                                  f"{error_text(err)}",
                                  caller=archive.archive_name)
                continue
            if _ob_dirname != _name:
                _ob_path = free_path(dirpath, _ob_dirname)
                try:
                    os.rename(_dirname, _ob_path)
                    archive.note_rename(os.path.dirname(rel_dir),
                                        os.path.basename(_ob_path), _name)
                except OSError as err:
                    self._fail_on_system(err, f"directory '{rel_dir}'")
                    unrenamed.append(rel_dir)
                    context.log_debug(f"could not rename directory "
                                      f"'{rel_dir}': {error_text(err)}",
                                      caller=archive.archive_name)
        return unrenamed

    def report_misses(self, misses):
        """Report the items pass two found that pass one did not, which
        were left as written: their number as a warning on the console and
        in the log, the items at debug, and their number per map in the
        archive's manifest section.

        :returns:   How many there are
        :rtype:     ``int``
        """
        context = self.context
        archive = self.archive
        counts = {key: len(found) for key, found in sorted(misses.items())
                  if found}
        self.md.add_field('pass_two_misses', counts)
        total = sum(counts.values())
        if not total:
            return 0
        msg = (f"{total} {'item' if total == 1 else 'items'} found only by "
               f"the second pass {'was' if total == 1 else 'were'} left as "
               f"written: {counts}")
        # the sos log's own warnings are echoed to the console
        context.ui_log.warning(f"WARNING: {archive.ui_name}: {msg}")
        context.log_info(msg, caller=archive.archive_name)
        for key, found in sorted(misses.items()):
            for item, path in sorted(found.items()):
                context.log_debug(f"missed {key} item '{item}' in '{path}'",
                                  caller=archive.archive_name)
        return total

    def report_missed_in(self):
        """Name in the log, at info, each file and name of the archive that
        pass two left an item in, see ``report_misses()``: where to look
        before the archive is sent, which a run at debug level is not
        needed for. The archive's own name is named as it was given.

        :returns:   How many there are
        :rtype:     ``int``
        """
        context = self.context
        archive = self.archive
        for path in sorted(self.missed_in):
            context.log_info(
                f"incomplete obfuscation in '{path or archive.archive_name}'",
                caller=archive.archive_name)
        return len(self.missed_in)

    def report_unrenamed(self, unrenamed):
        """Report the directories and symlinks of the archive that could
        not be renamed and keep names that were to be obfuscated: their
        number as a warning on the console, in the log and in the archive's
        manifest section. ``rename_directories()`` and
        ``rename_symlinks()`` log each at debug.

        :returns:   How many there are
        :rtype:     ``int``
        """
        context = self.context
        archive = self.archive
        self.md.add_field('paths_not_renamed', len(unrenamed))
        if unrenamed:
            msg = unrenamed_text(len(unrenamed))
            context.ui_log.warning(f"WARNING: {archive.ui_name}: {msg}")
            context.log_info(msg, caller=archive.archive_name)
        return len(unrenamed)

    def _fail_on_system(self, err, what):
        """Fail the run where renaming ``what`` failed for an error of
        the system, as a full disk, which would leave the archive part
        renamed, as no other name or node would fare better.

        :raises CleanerFatalError: for an error of the system
        """
        if system_failure(err):
            raise CleanerFatalError(
                f"{self.archive.archive_name}: could not rename {what}: "
                f"{error_text(err)}") from err

    def repack_failed(self, err):
        """Say that the archive was cleaned but could not be repacked,
        which leaves it out of what is written. An error of the system,
        as a full disk, fails the run instead, as no other node would fare
        better.

        :raises CleanerFatalError: for an error of the system
        """
        name = self.archive.archive_name
        if system_failure(err):
            raise CleanerFatalError(
                f"{name}: failed to re-compress: {error_text(err)}") from err
        self.context.log_debug(f"Archive {name} failed to compress: "
                               f"{error_text(err)}")
        self.archive.report_msg(f"Failed to re-compress archive: "
                                f"{error_text(err)}")
        self.context.results.report_errors.append(
            f"{name}: failed to re-compress: {error_text(err)}")

    def complete(self):
        """Close the manifest section of an archive that was cleaned, and
        say so."""
        counts = self.counts
        end_time = datetime.now()
        self.md.add_field('end_time', end_time)
        self.md.add_field('run_time', end_time - self.started)
        self.md.add_field('files_obfuscated', counts.files_obfuscated)
        self.md.add_field('total_substitutions', counts.substitutions)
        rmsg = ''
        if counts.removed_files:
            removed = counts.removed_files
            rmsg = (f" [removed {removed} unprocessable "
                    f"{'file' if removed == 1 else 'files'}")
            if self.compressed:
                named = ', '.join(self.compressed[:3])
                if len(self.compressed) > 3:
                    named += f" and {len(self.compressed) - 3} more"
                if len(self.compressed) < removed:
                    which = f"{len(self.compressed)} of them compressed"
                else:
                    which = 'compressed' if removed == 1 else 'all compressed'
                rmsg += f", {which}: {named}"
            rmsg += "]"
        self.archive.report_msg(f"Obfuscation completed{rmsg}")

    def give_up(self, why, said=False):
        """Leave out an archive that could not be cleaned, or scanned, for
        ``why``: from what is written, or from a dry run's proposal. Its
        extraction is removed. The collect archive's own files cannot be
        left out, as they would be written as they are beside the cleaned
        nodes, so for them the run fails.

        :param said:    Whether ``why`` was said already
        :type said:     ``bool``

        :raises CleanerFatalError: for the collect archive's own files
        """
        name = self.archive.archive_name
        if self.outer and not self.dry:
            self.archive.report_msg(self.failed_msg)
            raise CleanerFatalError(f"{name}: {error_text(why)}")
        results = self.context.results
        if not said:
            self.context.ui_log.info(
                f"Exception while processing {name}: {error_text(why)}")
            results.report_errors.append(f"{name}: {error_text(why)}")
        if self.dry:
            results.unscanned.append(name)
        self.archive.engine.file_actions = None
        self.pool = self.step = self.result = None
        self.held = []
        self.remove_shadow()
        self.remove_extraction()
        self.stage = self.FAILED

    def remove_extraction(self):
        """Remove the archive's extraction, if it was extracted into the
        tmp dir: never a directory target."""
        archive = self.archive
        if not archive.is_extracted or \
                archive.extracted_path == archive.archive_path:
            return
        try:
            archive.remove_extracted_path()
        except OSError as err:
            self.context.log_debug(
                f"Failed to remove extraction directory: "
                f"{error_text(err)}",
                caller=archive.archive_name)
        archive.remove_extraction_dir()


class ArchivePipeline():
    """Clean archives, or in a dry run scan them, each as an
    ``ArchiveRun``, with up to ``at_once`` of them extracted at one time.
    The nodes of a sos collect archive go two at a time unless
    --no-overlap says otherwise; any other archive goes alone.

    The nodes come scanned and the maps do not change while they are
    cleaned, see ``CollectScan``, so whatever order their steps take,
    every process sees the maps the round left. Two at a time, the next
    node is extracted while the current one is rewritten and packed, and
    each starts pass two once it is extracted. A node counts as extracted
    from the start of its extraction until its repack has removed it.
    ``--jobs`` bounds the worker processes of every pool together. A
    worker is forked for one pool and exits when that pool has no file
    left to take; the parent then starts one where files are waiting, for
    the older node first. An extraction or a repack is one more process
    each.

    :param context:     What the run works with
    :type context:      ``RunContext``

    :param archives:    The archives, in the order to clean them
    :type archives:     ``list``

    :param at_once:     How many may be extracted at one time
    :type at_once:      ``int``

    :param scan:        What scanned the archives already, if anything
    :type scan:         ``CollectScan``

    :param outer:       The sos collect archive whose own files are among
                        ``archives``, if any
    :type outer:        ``SoSCollectorArchive``
    """

    def __init__(self, context, archives, at_once=1, scan=None,
                 outer=None):
        self.context = context
        self.results = context.results
        self.at_once = at_once
        self.jobs = context.options.jobs
        self.runs = [ArchiveRun(context, index, archive,
                                outer=archive is outer,
                                node=outer not in (None, archive))
                     for index, archive in enumerate(archives)]
        self.scan = scan
        if scan is not None:
            for run in self.runs:
                run.found = scan.files.get(run.archive)
        self.children = context.children
        self.peak_nodes = 0
        self.peak_bytes = 0
        self._bar = None
        self._bar_pool = None

    @property
    def _nodes_on_disk(self):
        return sum(1 for run in self.runs if run.on_disk)

    def run(self):
        """Clean every archive. Those cleaned are added to the run's
        ``completed_reports`` in order; one that could not be is reported
        and left out, see ``ArchiveRun.give_up()``.

        :raises CleanerFatalError: for an error no other archive would
                                   fare better with, or on the collect
                                   archive's own files. Every child
                                   process is stopped first
        """
        try:
            self._settle_scanned()
            while not all(run.over for run in self.runs):
                if self._advance():
                    continue
                heard = self.children.hear()
                if heard is not None:
                    tag, sent = heard
                    self._take(self.runs[tag[0]], tag[1], sent)
                if self.children.idle_due(heard):
                    self._idle()
                self._show_progress()
        except BaseException:
            # first, as blanking the bar may fail too
            self.children.stop()
            self._hide_bar()
            raise
        # where the last archive to scan was given up instead
        if not self.context.results.short_names_said:
            self._hide_bar()
            self.context.warn_of_short_names()
        self.results.completed_reports.extend(
            run.archive for run in self.runs if run.cleaned)
        if len(self.runs) > 1:
            nodes = ('1 node was' if self.peak_nodes == 1 else
                     f"{self.peak_nodes} nodes were")
            self.context.log_info(
                f"At most {nodes} extracted at one time, with "
                f"{get_human_readable(self.peak_bytes)} of files")

    # what moves the archives on

    def _settle_scanned(self):
        """Give up each archive the collect's scan could not scan, and in
        a dry run, end each it did: its round is done.
        """
        if self.scan is None:
            return
        for run in self.runs:
            why = self.scan.failed.get(run.archive)
            if why is not None:
                run.give_up(why)
            elif run.found is not None and run.dry:
                run.stage = ArchiveRun.DONE

    def _advance(self):
        """Start whatever may start now.

        :returns:   Whether anything did, so that more may follow
        :rtype:     ``bool``
        """
        self._check_pools()
        moved = False
        for run in self.runs:
            if run.stage != ArchiveRun.WAITING:
                continue
            if self._nodes_on_disk >= self.at_once:
                break
            self._node_step(run, self._start_extract)
            moved = True
        for run in self.runs:
            if run.stage == ArchiveRun.EXTRACTED:
                self._node_step(run, self._start_scan if run.found is None
                                else self._rewrite)
                moved = True
            elif run.stage == ArchiveRun.SCANNED:
                self._node_step(run, self._allocate)
                moved = True
        return self._fill_slots() or moved

    def _busy(self):
        """How many of the ``--jobs`` workers and pack threads are at
        work"""
        return sum(run.pool.alive for run in self.runs
                   if run.pool is not None) + \
            sum(run.pack_threads for run in self.runs
                if run.stage == ArchiveRun.PACKING)

    def _held(self):
        """How many slots are held for packs about to start: one for each
        node whose workers have all taken their last file and gone, while
        what they sent is not all heard"""
        return sum(1 for run in self.runs
                   if run.pool is not None and not run.outer and
                   run.pool.task == 'obfuscate' and run.pool.processes and
                   run.pool.pending == 0 and run.pool.alive == 0)

    def _fill_slots(self):
        """Start workers while fewer than ``--jobs`` workers and pack
        threads are at work, for the older archive's pool first, and no
        more for a pool than it has files not done. None is started for a
        pool with a worker that is gone and not heard from: if it sent
        nothing, its file will never be done, and starting others in its
        place would not end; nor for one with a worker that failed or said
        it fails, which may exit after ``_check_pools()`` looked; nor for
        a slot held, see ``_held()``.
        """
        runs = [run for run in self.runs if run.pool is not None]
        free = self.jobs - self._busy() - self._held()
        started = False
        for run in runs:
            pool = run.pool
            if pool.unheard > 0 or pool.errors or pool.failed:
                continue
            for _ in range(min(free, pool.unfinished - pool.alive)):
                try:
                    self.children.start_worker(pool)
                except OSError as err:
                    run.archive.report_msg(run.failed_msg)
                    raise CleanerFatalError(
                        f"could not start a worker for "
                        f"{run.archive.archive_name}: {err}") from err
                free -= 1
                started = True
        return started

    def _node_step(self, run, step, *args):
        """Do one step of an archive in this process. An archive whose
        step fails is given up, and the others go on.
        """
        self._hide_bar()
        try:
            step(run, *args)
        except CleanerFatalError:
            run.archive.report_msg(run.failed_msg)
            raise
        except Exception as err:
            if system_failure(err):
                # no other node would fare better
                run.archive.report_msg(run.failed_msg)
                raise CleanerFatalError(
                    f"{run.archive.archive_name}: "
                    f"{err.__class__.__name__}: {error_text(err)}") from err
            run.give_up(f"{err.__class__.__name__}: {error_text(err)}")

    def _start_extract(self, run):
        run.begin()
        archive = run.archive
        if archive.is_extracted or not archive.is_tarfile:
            if not archive.is_extracted:
                archive.extract()
            run.stage = ArchiveRun.EXTRACTED
        else:
            archive.report_msg("Extracting...")
            run.step = self.children.step(
                extract_archive, (archive.archive_path, archive.tmpdir),
                (run.index, 'extract'))
            run.stage = ArchiveRun.EXTRACTING
        self.peak_nodes = max(self.peak_nodes, self._nodes_on_disk)

    def _start_scan(self, run):
        run.archive.report_msg("Scanning...")
        self.context.scan_starts()
        run.pool = self._pool(run, 'scan')
        run.size = run.pool.total_bytes
        self.peak_bytes = max(
            self.peak_bytes,
            sum(other.size for other in self.runs if other.on_disk))
        run.stage = ArchiveRun.SCANNING

    def _pool(self, run, task):
        return WorkerPool(run.archive, task, run.work(task), archive_worker,
                          (run.index, task))

    def _allocate(self, run):
        last = all(other is run or other.found is not None or
                   other.stage > ArchiveRun.SCANNED for other in self.runs)
        if not run.allocate(last):
            run.stage = ArchiveRun.DONE
            return
        self._start_rewrite(run)

    def _rewrite(self, run):
        run.ready_pass_two(run.found)
        self._start_rewrite(run)

    def _start_rewrite(self, run):
        run.pool = self._pool(run, 'obfuscate')
        if run.found is not None:
            run.size = run.pool.total_bytes
            self.peak_bytes = max(
                self.peak_bytes,
                sum(other.size for other in self.runs if other.on_disk))
        run.stage = ArchiveRun.REWRITING

    # what the children send

    def _take(self, run, what, sent):
        if run.over:
            # from a child of an archive already given up
            return
        if what in ('scan', 'obfuscate'):
            pool = run.pool
            pool.take(sent)
            # the worker that sent it is on its way out: see it gone, so
            # that the place it leaves is filled now and not a tick later.
            # Each worker sends one result, so with as many gone as have
            # sent, the sender is gone already, and the others are busy
            alive = [proc.sentinel for proc in pool.processes
                     if proc.exitcode is None]
            if alive and len(pool.processes) - len(alive) < \
                    len(pool.results) + len(pool.errors):
                connection.wait(alive, timeout=LEAVE)
            return
        outcome, value = sent
        if outcome == Step.SAID:
            self._hide_bar()
            self.context.soslog.log(*value)
            return
        run.step.process.join()
        run.step = None
        self.children.heard_from(run.index)
        if outcome == Step.FATAL:
            self._hide_bar()
            run.archive.report_msg(run.failed_msg)
            name = run.archive.archive_name
            if what == 'extract':
                raise CleanerFatalError(f"could not extract {name}: {value}")
            raise CleanerFatalError(f"{name}: failed to re-compress: {value}")
        if outcome == Step.FAILED:
            self._step_failed(run, what, value)
        elif what == 'extract':
            self._node_step(run, self._extracted, value)
        else:
            self._node_step(run, self._packed, value)

    def _step_failed(self, run, what, why):
        """Give up the archive whose ``what`` step, 'extract' or 'pack',
        failed for ``why``. A failed pack is said by ``repack_failed()``,
        and not again.
        """
        self._hide_bar()
        said = what == 'pack'
        if said:
            run.repack_failed(why)
        run.give_up(why, said=said)

    def _extracted(self, run, extracted):
        # the path and the ledger extract_archive() returns
        run.archive.set_extracted(*extracted)
        run.stage = ArchiveRun.EXTRACTED

    def _packed(self, run, path):
        run.archive.final_archive_path = path
        self._completed(run)

    def _completed(self, run):
        run.complete()
        run.stage = ArchiveRun.DONE

    def _check_pools(self):
        """Fail on a pool with a worker that failed, and move on each
        archive whose pool is over: every file taken, and a result from
        every worker started.
        """
        for run in self.runs:
            pool = run.pool
            if pool is None:
                continue
            if pool.failed:
                self._broken(run)
            if pool.pending > 0 or pool.silent:
                continue
            for proc in pool.processes:
                proc.join()
            if pool is self._bar_pool:
                self._end_bar()
            run.pool = None
            self.children.heard_from(run.index)
            if run.stage == ArchiveRun.SCANNING:
                self._node_step(run, self._scanned, pool.results)
            else:
                self._node_step(run, self._rewritten, pool.results)

    def _broken(self, run):
        self._hide_bar()
        # why its workers failed, sent before they exited: the run stops
        # here, so nothing else that came is taken
        while True:
            gill = self.children.hear(timeout=0)
            if gill is None:
                break
            tag, sent = gill
            if tag == run.pool.tag and isinstance(sent, WorkerFailed):
                run.pool.take(sent)
        run.archive.report_msg(run.failed_msg)
        raise CleanerFatalError(
            f"{run.pool.why_broken()}; some files were not obfuscated")

    def _scanned(self, run, parts):
        if run.shadow is None and not run.held and run.shadow_packed():
            # pass one goes on over the files of the tarballs, unpacked
            # elsewhere, and the archive stays where it is for the rest
            run.held = list(parts)
            with run.in_shadow():
                run.pool = self._pool(run, 'scan')
            run.pool.root = run.shadow
            return
        run.end_pass_one(parts)
        run.stage = ArchiveRun.SCANNED

    def _rewritten(self, run, parts):
        archive = run.archive
        top_name, counts = run.end_pass_two(parts)
        self.results.count(counts)
        method = None if run.outer else archive.get_compression()
        if not method:
            self._completed(run)
            return
        archive.report_msg("Re-compressing...")
        try:
            archive.rename_top_dir(top_name)
            # what --jobs leaves beside the workers at work and the packs
            # about to start
            run.pack_threads = max(1, self.jobs - self._busy() -
                                   self._held())
            run.step = self.children.step(
                _pack_node, (archive, method, run.pack_threads),
                (run.index, 'pack'))
        except CleanerFatalError:
            raise
        except Exception as err:
            run.repack_failed(err)
            run.give_up(str(err), said=True)
            return
        run.stage = ArchiveRun.PACKING

    def _idle(self):
        """See whether a child has gone without sending what it was to
        send, see ``Children.settled()``.
        """
        for run in self.runs:
            gone, tag = False, None
            if run.step is not None:
                gone, tag = run.step.process.exitcode is not None, \
                    run.step.tag
            elif run.pool is not None:
                gone, tag = run.pool.unheard > 0, run.pool.tag
            if not self.children.settled(run.index, gone, tag):
                continue
            if run.pool is not None:
                self._broken(run)
            code = run.step.process.exitcode
            what = run.step.tag[1]
            self._step_failed(run, what,
                              f"the {what} process exited with code {code}")

    # the progress line: one at a time, for the older archive's pool

    def _show_progress(self):
        if self.context.options.quiet:
            return
        pool = next((run.pool for run in self.runs
                     if run.pool is not None and run.pool.total_bytes), None)
        if pool is not self._bar_pool:
            self._end_bar()
            if pool is not None:
                self._bar = ProgressBar(
                    f"{pool.archive.ui_name + ' :':<50} ", pool.total_bytes,
                    format_fn=get_human_readable)
            self._bar_pool = pool
        if pool is not None:
            self._bar.update(pool.progress)

    def _end_bar(self):
        if self._bar is not None:
            self._bar.finish(self._bar_pool.progress)
        self._bar = self._bar_pool = None

    def _hide_bar(self):
        """Blank the progress line before something else is written; the
        next update draws it again.
        """
        if self._bar is not None:
            self._bar.clear()

# vim: set et ts=4 sw=4 :
