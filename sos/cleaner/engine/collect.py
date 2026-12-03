# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""Pass one over every report of a sos collect archive, and the one
allocation round that follows it, before any report is cleaned.

Each node's tarball is streamed once by a reader, a child process of its
own, up to ``--jobs`` at a time. A reader writes every file to a scratch
directory of the node's and hands it, through the parent, to a pool of
``--jobs`` scanners that all the nodes share, which run pass one over it
and remove it; it holds no more than ``WAITING`` files per job that are
not yet removed. A large text file is handed in parts, which the scanners
take side by side. The collect archive's own files are handed to the
scanners where they are. One round then gives every item of every report
its value, the reports taken in order and the items of each in the order
its own round would take them, so the whole collect is allocated as one
archive is. Each node is then extracted, cleaned with the maps as the
round left them and packed, see ``ArchivePipeline``: an item is never
first found once a report has been written.
"""

import collections
import contextlib
import itertools
import logging
import multiprocessing
import os
import shutil
import sys
import tarfile
import tempfile
import time

from sos.cleaner.archives import (extract_archive,
                                  make_safer_extract_filter,
                                  tarball_damage, unpack_dir)
from sos.cleaner.engine import MANIFEST, SPLIT_SIZE, FilePart, part_count
from sos.cleaner.exceptions import (CleanerFatalError, error_text,
                                    system_failure)
from sos.cleaner.archives.members import member_parts
from sos.cleaner.engine.pipeline import add_summary, scan_names
from sos.cleaner.engine.scan import ScanResult
from sos.cleaner.engine.workers import Children, Step, send_up
from sos.utilities import ProgressBar, get_human_readable

# how many files per job a reader may have written that the scanners have
# not yet removed
WAITING = 4
# how often a reader looks again for a file of the same name to be gone
SETTLE = 0.01
# how many files a scanner is handed that it is not yet done with: one to
# scan, and the next at hand
AHEAD = 2
# what the parent is sent of each file a reader hands to the scanners, see
# hand(), and of each a scanner is done with, its size
HAND = 'hand'
SCANNED = 'scanned'
# the least time between two draws of the progress line, in seconds: the
# parent hears of every file
REDRAW = 0.1


def stream_node(scan, index):
    """Stream the tarball of the node ``index`` of ``scan``, a
    ``CollectScan``, once from start to end: what its extraction would
    hold is made in a scratch directory of the node's, every file is
    handed to the scanners, and the names the parent renames after pass
    two are scanned here, from the directories and links left once the
    stream is done. Run as a ``Step``, in a child process of its own.

    :returns:   What the names held, and the paths of the files the
                tarball holds more than once
    :rtype:     ``tuple``, ``(ScanResult, set)``

    :raises tarfile.ReadError: if the tarball is damaged
    """
    archive = scan.archives[index]
    base = os.path.join(scan.scratch, str(index))
    os.makedirs(base)
    top = archive.top_read
    # what it skips is said by the extraction for pass two, but in a dry
    # run, which extracts no node
    filt = make_safer_extract_filter(base, warn=scan.dry)
    seen = set()
    twice = set()
    # the '--pack-dir' tarballs, unpacked once the stream is done
    margo = []
    # the hard links whose file was scanned and removed before them
    relink = {}
    with tarfile.open(archive.archive_path, 'r|*') as tar:
        last = _keep_last_read(tar)
        for member in tar:
            if top is None:
                # the read ahead could not tell: as the first member says
                top = (member_parts(member.name) or ('',))[0]
            member = filt(member, base)
            if member is None or member_parts(member.name)[:1] != (top,):
                continue
            root = os.path.join(base, top)
            path = os.path.join(base, member.name)
            rel_name = os.path.relpath(path, root)
            if member.isdir():
                os.makedirs(path, exist_ok=True)
                continue
            fifo = member.isfifo()
            if not (fifo or member.isfile() or member.issym() or
                    member.islnk()):
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if rel_name in seen:
                # an extraction keeps the last: the scanners see both, and
                # remove the first
                twice.add(rel_name)
                seen.discard(rel_name)
                relink.pop(path, None)
                if rel_name in margo:
                    margo.remove(rel_name)
                    os.remove(path)
                while os.path.lexists(path):
                    time.sleep(SETTLE)
            elif os.path.lexists(path) and not os.path.isdir(path):
                # a link of the same name
                os.remove(path)
            if member.issym():
                os.symlink(member.linkname, path)
                continue
            seen.add(rel_name)
            if rel_name in archive.packed_dirs:
                _write(tar, member, path)
                margo.append(rel_name)
                continue
            with _slot(scan, index):
                if member.islnk():
                    try:
                        os.link(os.path.join(base, member.linkname), path)
                    except FileNotFoundError:
                        scan.slots[index].release()
                        relink[path] = member.linkname
                        continue
                elif fifo:
                    # for its name, see FileEngine.classify_file(): pass
                    # two renames it
                    os.mkfifo(path)
                else:
                    _write(tar, member, path)
                scan.hand(index, root, path)
        damage = tarball_damage(tar, last[0])
        if damage:
            raise tarfile.ReadError(f"the tarball is damaged: {damage}")
    if top is None:
        raise tarfile.ReadError("the tarball holds nothing")
    root = os.path.join(base, top)
    if relink:
        _read_again(scan, index, root, relink)
    for rel_tar in margo:
        _unpack(scan, index, root, rel_tar, seen)
    archive.extracted_path = root
    names = ScanResult()
    scan.context.run_pass.values_real = not archive.cleaned_before
    scan_names(archive, scan.parsers, names)
    return names, twice


def _keep_last_read(tar):
    """Have the stream of ``tar`` keep what its last read gave, in the
    list returned: once the members are read, the block where tarfile
    stopped, see ``tarball_damage()``.
    """
    last = [b'']
    read = tar.fileobj.read

    def keeping(*args):
        last[0] = read(*args)
        return last[0]

    tar.fileobj.read = keeping
    return last


@contextlib.contextmanager
def _slot(scan, index):
    """Take a slot of the archive ``index`` for a file a reader is about
    to write and hand to the scanners, see ``CollectScan.hand()``, and
    give it back if the file is not handed: a node given up for a member
    that cannot be read would hold it for good, and under --no-overlap no
    other node would then be read.
    """
    scan.slots[index].acquire()
    try:
        yield
    except BaseException:
        scan.slots[index].release()
        raise


def _write(tar, member, path):
    with tar.extractfile(member) as source, open(path, 'wb') as dest:
        shutil.copyfileobj(source, dest)


def _read_again(scan, index, root, relink):
    """Stream the node's tarball a second time for the files the hard
    links of ``relink``, ``{path: member name of its file}``, are other
    names of, which the scanners removed before the link came, and hand
    each link to them with that content.
    """
    wanted = {}
    for path, name in relink.items():
        wanted.setdefault(os.path.normpath(name.lstrip('/')), []).append(path)
    archive = scan.archives[index]
    with tarfile.open(archive.archive_path, 'r|*') as tar:
        for member in tar:
            if not member.isfile():
                # a directory or a link of the same name, met first
                continue
            paths = wanted.pop(os.path.normpath(member.name.lstrip('/')), ())
            if len(paths) == 1:
                with _slot(scan, index):
                    _write(tar, member, paths[0])
                    scan.hand(index, root, paths[0])
            elif paths:
                _link_each(scan, index, root, tar, member, paths)
            if not wanted:
                break


def _link_each(scan, index, root, tar, member, paths):
    """Hand each of ``paths``, links to ``member`` of ``tar``, to the
    scanners with its content: a stream gives a member once, so it is
    written once, beside the parts, and each path is a link to that.
    """
    # pylint: disable-next=consider-using-with
    staged = tempfile.NamedTemporaryFile(
        dir=os.path.join(scan.scratch, 'parts'), delete=False)
    try:
        with staged, tar.extractfile(member) as cereal_box:
            shutil.copyfileobj(cereal_box, staged)
        for path in paths:
            with _slot(scan, index):
                os.link(staged.name, path)
                scan.hand(index, root, path)
    finally:
        os.remove(staged.name)


def _unpack(scan, index, root, rel_tar, seen):
    """Unpack a tarball '--pack-dir' made where the node's extraction
    would unpack it, see ``SoSObfuscationArchive.unpack_dirs()``, and hand
    each of its files to the scanners; one that cannot be unpacked is
    handed as it is, a file pass two removes.
    """
    path = os.path.join(root, rel_tar)
    rel_dir = rel_tar[:-len('.tar')]
    try:
        if rel_dir in seen:
            raise ValueError(f"'{rel_dir}' is in the archive already")
        unpack_dir(path, root, rel_dir)
        os.remove(path)
    except Exception as err:
        if system_failure(err):
            raise CleanerFatalError(
                f"'{rel_tar}' could not be unpacked: "
                f"{error_text(err)}") from err
        with _slot(scan, index):
            scan.hand(index, root, path)
        return
    for dirpath, _, files in os.walk(os.path.join(root, rel_dir)):
        for name in sorted(files):
            unpacked = os.path.join(dirpath, name)
            if os.path.islink(unpacked):
                continue
            with _slot(scan, index):
                scan.hand(index, root, unpacked)


def walk_own_files(scan, index, leave):
    """Hand every file of the collect archive itself to the scanners
    where it is, but for the nodes' tarballs, ``leave``, and scan the
    names the parent renames. Run as a ``Step``.

    :returns:   What the names held, and no path held twice
    :rtype:     ``tuple``, ``(ScanResult, set)``
    """
    archive = scan.archives[index]
    for path in archive.get_files():
        if path not in leave:
            scan.hand(index, archive.extracted_path, path, owned=False)
    names = ScanResult()
    scan.context.run_pass.values_real = not archive.cleaned_before
    scan_names(archive, scan.parsers, names)
    return names, set()


def scan_worker(scan, pipe):
    """Body of one scanner of ``scan``, a ``CollectScan``: take each file,
    or part of a file, the parent hands it on ``pipe``, run pass one over
    it and, if a reader wrote it, remove it, until told there are no more;
    then send what was found in each archive, ``{index: ScanResult}``.
    """
    results = {}
    real = None
    try:
        while True:
            handed = pipe.recv()
            if handed is None:
                break
            index, root, path, size, owned = handed
            archive = scan.archives[index]
            archive.extracted_path = root
            if real != (not archive.cleaned_before):
                # a remembered answer holds only for the archive it was
                # given for
                real = not archive.cleaned_before
                scan.context.run_pass.values_real = real
                for parser in scan.parsers:
                    parser.remember()
            found = results.setdefault(index, ScanResult())
            part = path if isinstance(path, FilePart) else None
            try:
                if part is None:
                    archive.engine.scan_arc_file(path, found)
                else:
                    archive.engine.scan_part(part, found)
            finally:
                if owned:
                    os.remove(path if part is None
                              else part.read or part.path)
                    scan.slots[index].release()
            send_up((SCANNED, size))
        send_up((Step.DONE, results))
    except KeyboardInterrupt:
        # the parent is told of the same interrupt
        pass
    except CleanerFatalError as err:
        # the parent fails the run with it: the console is the parent's,
        # whose progress line a log of this process's own would break
        logging.getLogger('sos').debug(
            f"[cleaner] Scanner {os.getpid()} stopping: {err}")
        send_up((Step.FATAL, str(err)))
        sys.exit(1)


class CollectScan():
    """Pass one over the reports of a sos collect archive and its own
    files, and the round that gives what it found its values, see the
    module's docstring. While it scans, the first reports are extracted
    for pass two, which needs nothing of the maps.

    :param context:     What the run works with
    :type context:      ``RunContext``

    :param nodes:       Its reports, in the order they are cleaned
    :type nodes:        ``list``

    :param outer:       The collect archive, whose own files go last
    :type outer:        ``SoSCollectorArchive``

    :param extract:     How many of the reports to extract meanwhile
    :type extract:      ``int``

    :param unreadable:  The files of the collect archive named as its
                        reports are that cannot be read, which are not
                        scanned with its own files
    :type unreadable:   ``list``

    :param readers:     How many reports are read at a time, see ``run()``;
                        by default one more than ``--jobs``
    :type readers:      ``int``

    :param one_node:    Read the next report only once every file read so
                        far is scanned, as ``--no-overlap`` asks: a reader
                        ends once it has handed out its files, and the
                        scratch directory would otherwise hold those of
                        every report read since
    :type one_node:     ``bool``
    """

    def __init__(self, context, nodes, outer, extract=0, unreadable=(),
                 readers=None, one_node=False):
        self.context = context
        self.archives = list(nodes) + [outer]
        self.parsers = context.parsers
        self.jobs = context.options.jobs
        self.dry = context.options.dry_run
        self.extract = min(extract, len(nodes))
        self.unreadable = list(unreadable)
        self.readers = readers or self.jobs + 1
        self.one_node = one_node
        # a file larger than this is handed to the scanners in parts, as
        # FileEngine.plan_work() cuts one
        self.split_at = SPLIT_SIZE
        self._cut = itertools.count()
        self.children = context.children
        self.slots = [multiprocessing.Semaphore(self.jobs * WAITING)
                      for _ in self.archives]
        self.bytes_done = 0
        self.scratch = None
        # by archive: the classification of each file, for pass two, and
        # why one could not be scanned
        self.files = {}
        self.failed = {}
        self._found = {}
        self._names = {}
        self._twice = {}
        # the readers, the walk of the collect archive's own files and the
        # extractions, by tag
        self._steps = {}
        self._scanners = []
        # the parent's end of each scanner's pipe, how many files each is
        # handed that it is not done with, and what is yet to be handed
        self._down = []
        self._ahead = {}
        self._handed = collections.deque()
        self._results = {}
        # the scanners whose pipe broke as a file was sent, see _send(),
        # and those whose pipe up has ended, see _hear_scanner()
        self._broken = set()
        self._ended = set()
        self._bar = None
        self._drawn = 0

    def hand(self, index, root, path, owned=True):
        """For a reader: hand the file at ``path`` of the archive
        ``index``, whose root is ``root``, to the scanners, through the
        parent, see ``_deal()``: whole, or one larger than ``split_at`` in
        parts, see ``FileEngine.cut()``, but for the report's manifest, see
        ``FileEngine.plan_work()``. One it ``owned``, which it wrote,
        is removed once it is scanned, and was given a slot first; each
        part after the first takes one more, and is read through a link of
        its own in the scratch directory, so that the file is gone once
        every part is scanned.

        :raises CleanerFatalError: if the system fails the file's read
        """
        size = os.path.getsize(path)
        parts = None
        if self.jobs > 1 and size > self.split_at and \
                os.path.relpath(path, root) != MANIFEST:
            archive = self.archives[index]
            archive.extracted_path = root
            try:
                parts = archive.engine.cut(
                    path, part_count(size, self.jobs, self.split_at),
                    key=next(self._cut))
            except Exception as err:
                if system_failure(err):
                    raise CleanerFatalError(
                        f"'{os.path.relpath(path, root)}' could not be read: "
                        f"{error_text(err)}") from err
        if not parts:
            send_up((HAND, (index, root, path, size, owned)))
            return
        if owned:
            for number, part in enumerate(parts[1:], start=1):
                with _slot(self, index):
                    rabbit = os.path.join(self.scratch, 'parts',
                                          f"{index}-{part.key}-{part.index}")
                    os.link(path, rabbit)
                parts[number] = part._replace(read=rabbit)
        for part in parts:
            send_up((HAND, (index, root, part, part.end - part.start,
                            owned)))

    @property
    def _streaming(self):
        return sum(1 for what, _ in self._steps if what == 'stream')

    def _may_read(self):
        """Whether another report may be read: under ``one_node``, only
        once every slot is back, so that no file a reader wrote is left
        unscanned, see ``hand()``. The slots of a report given up are not
        waited for: a reader killed with a file in hand never gives its
        slot back."""
        if not self.one_node:
            return True
        full = self.jobs * WAITING
        for hal, slot in zip(self.archives, self.slots):
            if hal not in self.failed and slot.get_value() != full:
                return False
        return True

    def run(self):
        """Scan every report and the collect archive's own files. Up to
        ``readers`` stream at a time, by default one more than ``--jobs``
        so that the scanners are not left waiting while one ends: a reader
        spends most of its time waiting for them. Each holds what it has
        read and the scanners have not, so fewer hold less.

        :raises CleanerFatalError: when the system fails a child, or a
                                   scanner fails. Every child process is
                                   stopped first
        """
        context = self.context
        context.ui_log.info("Scanning every report before obfuscating "
                            "any...")
        context.scan_starts()
        base = os.path.join(context.options.tmpdir, 'cleaner')
        os.makedirs(base, exist_ok=True)
        self.scratch = tempfile.mkdtemp(prefix='scan-', dir=base)
        os.makedirs(os.path.join(self.scratch, 'parts'))
        try:
            for number in range(self.jobs):
                theirs, ours = multiprocessing.Pipe(duplex=False)
                try:
                    self._scanners.append(self.children.start(
                        scan_worker, (self, theirs), ('scanner', number),
                        tell_end=True))
                except OSError as err:
                    ours.close()
                    raise CleanerFatalError(
                        f"could not start a process to scan the reports: "
                        f"{error_text(err)}") from err
                finally:
                    theirs.close()
                self._down.append(ours)
                self._ahead[number] = 0
            outer = len(self.archives) - 1
            leave = {node.archive_path for node in self.archives[:outer]}
            leave.update(self.unreadable)
            self._start(('walk', outer), walk_own_files, (self, outer, leave))
            for index in range(self.extract):
                archive = self.archives[index]
                self._start(('extract', index), extract_archive,
                            (archive.archive_path, archive.tmpdir))
            waiting = list(range(outer))
            while waiting or self._steps or self._handed:
                while waiting and self._streaming < self.readers and \
                        self._may_read():
                    index = waiting.pop(0)
                    self._start(('stream', index), stream_node,
                                (self, index))
                self._hear()
            for number in self._ahead:
                self._send(number, None)
            # until each has ended, so that nothing of one is left for
            # what hears the children next
            while len(self._ended) < len(self._scanners):
                self._hear()
        except BaseException:
            # first, as blanking the bar may fail too
            self.children.stop()
            self._hide_bar()
            raise
        finally:
            for pipe in self._down:
                pipe.close()
            shutil.rmtree(self.scratch, ignore_errors=True)
        self._end_bar()
        self._gather()

    def _start(self, tag, work, args):
        try:
            self._steps[tag] = self.children.step(work, args, tag)
        except OSError as err:
            raise CleanerFatalError(
                f"could not start a process to read "
                f"{self.archives[tag[1]].archive_name}: {err}") from err

    def _hear(self):
        heard = self.children.hear()
        if heard is not None:
            tag, sent = heard
            if tag[0] == 'scanner':
                self._hear_scanner(tag[1], *sent)
            elif sent[0] == HAND:
                self._handed.append(sent[1])
            else:
                self._take(tag, sent)
        if self.children.idle_due(heard):
            self._idle()
        self._deal()
        self._show_progress()

    def _hear_scanner(self, number, outcome, value):
        """What scanner ``number`` sent. The end of its pipe is heard
        after all it sent, as ``Children.ENDED``: one that ended without
        its results, or why it failed, fails the run then, as what it took
        is not scanned and the scan would go on to the end for nothing.
        """
        if outcome == SCANNED:
            self._ahead[number] -= 1
            self.bytes_done += value
        elif outcome == Step.FATAL:
            self._hide_bar()
            raise CleanerFatalError(f"a scanner failed: {value}")
        elif outcome == Children.ENDED:
            self._ended.add(number)
            if number not in self._results:
                self._hide_bar()
                raise CleanerFatalError(
                    f"a scanner exited with code {value}; some files were "
                    f"not scanned")
        else:
            self._results[number] = value
            self.children.heard_from(('scanner', number))

    def _deal(self):
        """Hand the scanners what the readers handed, in order: the next
        file to the scanner with the fewest it is not done with, while it
        has fewer than ``AHEAD``. No queue is shared between the children:
        one that died part way through a send to it would leave its lock
        taken, and the others that send to it would never end.
        """
        while self._handed:
            ready = [number for number in self._ahead
                     if number not in self._broken]
            if not ready:
                return
            number = min(ready, key=self._ahead.get)
            if self._ahead[number] >= AHEAD:
                return
            if self._send(number, self._handed[0]):
                self._handed.popleft()
                self._ahead[number] += 1

    def _send(self, number, handed):
        """Send ``handed`` to scanner ``number``, and say whether it went.
        A scanner that is gone, and its end of the pipe with it, is handed
        no more: the run fails as the end of its pipe up is heard, after
        all it sent, see ``_hear_scanner()``.
        """
        try:
            self._down[number].send(handed)
        except OSError:
            self._broken.add(number)
            return False
        return True

    def _take(self, tag, sent):
        outcome, value = sent
        if outcome == Step.SAID:
            self._hide_bar()
            self.context.soslog.log(*value)
            return
        step = self._steps.pop(tag)
        step.process.join()
        self.children.heard_from(tag)
        what, index = tag
        archive = self.archives[index]
        if outcome == Step.FATAL:
            if what == 'extract':
                value = f"could not extract {archive.archive_name}: {value}"
            self._fatal(archive, value)
        if outcome == Step.FAILED:
            self._failed(archive, value)
        elif what == 'extract':
            # the path and the ledger extract_archive() returns
            self._hide_bar()
            archive.set_extracted(*value)
        else:
            self._names[archive], self._twice[archive] = value

    def _idle(self):
        """A reader or an extraction gone without a word for two looks
        fails its node, see ``Children.settled()``.
        """
        for tag, step in list(self._steps.items()):
            if self.children.settled(tag, step.process.exitcode is not None):
                del self._steps[tag]
                self._failed(self.archives[tag[1]],
                             f"the process exited with code "
                             f"{step.process.exitcode}")

    def _failed(self, archive, why):
        if archive is self.archives[-1]:
            self._fatal(archive,
                        f"{archive.archive_name} could not be scanned: {why}")
        self.failed.setdefault(archive, why)

    def _fatal(self, archive, why):
        """Fail the run for ``why``, on ``archive``, as the pipeline would
        fail it"""
        self._hide_bar()
        archive.report_msg("Scan failed" if self.dry
                           else "Obfuscation failed")
        raise CleanerFatalError(why)

    def _gather(self):
        """Put together what the readers and the scanners found, by
        archive. A file a tarball holds twice is classified again in pass
        two, as the scanners saw both.
        """
        for index, archive in enumerate(self.archives):
            if archive in self.failed:
                continue
            found = ScanResult()
            found.merge(self._names[archive])
            for results in self._results.values():
                if index in results:
                    found.merge(results[index])
            found.join_parts()
            for rel_name in self._twice[archive]:
                found.files.pop(rel_name, None)
            self._found[archive] = found
            self.files[archive] = found.files
        self._results = {}

    def allocate(self):
        """The collect's allocation round: what every report but those
        that could not be scanned holds, in the order of the reports. In a
        dry run, what the round gave new values is proposed, see
        ``RunResults.propose()``, with where it was first seen as a path
        that starts with the report's name.
        """
        context = self.context
        result = ScanResult()
        for index, archive in enumerate(self.archives):
            if archive in self._found:
                result.merge(self._found.pop(archive), source=index)
        rounds = context.rounds

        def real(at):
            return not self.archives[at[0]].cleaned_before

        with rounds.locked():
            summary = rounds.allocate(result, real=real)
            # over every report: one node's name would rewrite another's
            # files
            context.leave_plugin_words(
                result.plugins,
                (path for files in self.files.values() for path in files))
            context.heed_keywords()
            add_summary(summary, rounds.allocate_noted(result, real=real))
        context.add_short_names(summary)
        context.warn_of_short_names()
        if self.dry:
            for key, found in summary.items():
                for item, at in found.items():
                    context.results.propose(
                        key, item, os.path.join(
                            self.archives[at[0]].archive_name, at[1]))
            return
        context.prepare_lookups()

    # the progress line, over what the read ahead found the nodes hold

    def _show_progress(self):
        if self.context.options.quiet:
            return
        total = sum(archive.size_read or 0 for archive in self.archives)
        if not total or time.monotonic() < self._drawn + REDRAW:
            return
        self._drawn = time.monotonic()
        if self._bar is None:
            self._bar = ProgressBar(
                f"{self.archives[-1].ui_name + ' :':<50} ", total,
                format_fn=get_human_readable)
        self._bar.update(min(self.bytes_done, total))

    def _end_bar(self):
        if self._bar is not None:
            self._bar.finish()
        self._bar = None

    def _hide_bar(self):
        if self._bar is not None:
            self._bar.clear()

# vim: set et ts=4 sw=4 :
