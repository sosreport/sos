# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import multiprocessing
import queue

from datetime import datetime
from multiprocessing import connection

from sos.cleaner.archives import extract_archive
from sos.cleaner.exceptions import CleanerFatalError
from sos.cleaner.engine.workers import Step, WorkerPool
from sos.utilities import ProgressBar, get_human_readable

# how long the parent waits for news from a child before it looks at
# whether they are all still running
TICK = 0.5
# and for a worker that has sent its result to exit
LEAVE = 0.2
# how many nodes may be extracted at one time
NODE_LIMIT = 2


def _pack_node(archive, method, threads):
    """The work of a node's repack step: its tarball's path"""
    archive.compress(method, threads)
    return archive.final_archive_path


class NodeRun():
    """Where one node of a sos collect archive stands in the pipeline.

    :param index:       Its place among the nodes, in name order
    :type index:        ``int``

    :param archive:     The node's report
    :type archive:      ``SoSObfuscationArchive``
    """

    (WAITING, EXTRACTING, EXTRACTED, SCANNING, SCANNED, REWRITING, PACKING,
     DONE, FAILED) = range(9)

    def __init__(self, index, archive):
        self.index = index
        self.archive = archive
        self.stage = self.WAITING
        # the extraction or repack running, or the pool scanning or
        # rewriting its files
        self.step = None
        self.pool = None
        # what pass one found, until the allocation round has used it
        self.result = None
        self.md = None
        self.started = None
        self.counts = (0, 0, 0)
        self.size = 0
        # ticks for which a child has been gone without a word
        self.quiet = 0

    @property
    def on_disk(self):
        """Whether its extraction takes up room in the tmp dir"""
        return self.EXTRACTING <= self.stage <= self.PACKING

    @property
    def over(self):
        return self.stage >= self.DONE


class NodePipeline():
    """Clean the nodes of a sos collect archive two at a time.

    Each node goes through the steps a single report does: extract, pass
    one, the allocation round, pass two, the parent's renames, repack.
    Here the next node is extracted and scanned while the current one is
    rewritten and packed, by these rules, which leave every process
    seeing the maps it would see with one node at a time, so that the
    output is the same:

    - a node's pass one starts after the allocation round of the node
      before it, since what a scan takes for a candidate depends on what
      the maps hold;
    - a node's allocation round runs after the parent's renames of the
      node before it, which use the maps as that node's round left them;
    - a node's pass two starts after its own round.

    No more than ``NODE_LIMIT`` nodes are extracted at once: a node counts
    from the start of its extraction until its repack has removed it.
    ``--jobs`` bounds the worker processes of both pools together. A
    worker is forked for one pool and exits when that pool has no file
    left to take; the parent then starts one where files are waiting, for
    the older node first. An extraction or a repack is one more process
    each, as they are for a single report.

    :param cleaner:     The cleaner whose nodes they are
    :type cleaner:      ``SoSCleaner``

    :param archives:    The nodes, in the order to clean them
    :type archives:     ``list``

    :param body:        What a worker process runs, see ``WorkerPool``
    :type body:         ``callable``
    """

    def __init__(self, cleaner, archives, body):
        self.cleaner = cleaner
        self.body = body
        self.jobs = max(cleaner.opts.jobs, 1)
        self.runs = [NodeRun(index, archive)
                     for index, archive in enumerate(archives)]
        self.outbox = multiprocessing.Queue()
        self.peak_nodes = 0
        self.peak_bytes = 0
        self._bar = None
        self._bar_pool = None

    @property
    def _nodes_on_disk(self):
        return sum(1 for run in self.runs if run.on_disk)

    def run(self):
        """Clean every node. Those cleaned are added to the cleaner's
        ``completed_reports`` in node order; one that could not be is
        reported as ``obfuscate_report()`` reports it.

        :raises CleanerFatalError: as ``obfuscate_report()`` does. Every
                                   child process is stopped first
        """
        try:
            while not all(run.over for run in self.runs):
                if self._advance():
                    continue
                try:
                    tag, sent = self.outbox.get(timeout=TICK)
                except queue.Empty:
                    self._idle()
                else:
                    self._take(self.runs[tag[0]], tag[1], sent)
                self._show_progress()
        except BaseException:
            self._hide_bar()
            self.cleaner.stop_workers()
            raise
        self.cleaner.completed_reports.extend(
            run.archive for run in self.runs if run.stage == NodeRun.DONE)
        self.cleaner.log_info(
            f"At most {self.peak_nodes} nodes were extracted at one time, "
            f"with {get_human_readable(self.peak_bytes)} of files")

    # what moves the nodes on

    def _advance(self):
        """Start whatever may start now.

        :returns:   Whether anything did, so that more may follow
        :rtype:     ``bool``
        """
        self._check_pools()
        moved = False
        for run in self.runs:
            if run.stage != NodeRun.WAITING:
                continue
            if self._nodes_on_disk >= NODE_LIMIT:
                break
            self._node_step(run, self._start_extract)
            moved = True
        for run in self.runs:
            earlier = self.runs[:run.index]
            if run.stage == NodeRun.EXTRACTED and all(
                    other.stage >= NodeRun.REWRITING for other in earlier):
                self._node_step(run, self._start_scan)
                moved = True
            elif run.stage == NodeRun.SCANNED and all(
                    other.stage >= NodeRun.PACKING for other in earlier):
                self._node_step(run, self._allocate)
                moved = True
        return self._fill_slots() or moved

    def _fill_slots(self):
        """Start workers while fewer than ``--jobs`` are alive, for the
        older node's pool first, and no more for a pool than it has files
        not done. None is started for a pool with a worker that is gone
        and not heard from: if it sent nothing, its file will never be
        done, and starting others in its place would not end.
        """
        pools = [run.pool for run in self.runs if run.pool is not None]
        free = self.jobs - sum(pool.alive for pool in pools)
        started = False
        for pool in pools:
            if pool.unheard > 0:
                continue
            for _ in range(min(free, pool.unfinished - pool.alive)):
                try:
                    self._child(pool.start_worker())
                except OSError as err:
                    raise CleanerFatalError(
                        f"could not start a worker for "
                        f"{pool.archive.archive_name}: {err}") from err
                free -= 1
                started = True
        return started

    def _child(self, process):
        """Note a child process for ``SoSCleaner.stop_workers()``"""
        # pylint: disable=protected-access
        self.cleaner._workers = [
            proc for proc in self.cleaner._workers if proc.exitcode is None
        ] + [process]

    def _node_step(self, run, step, *args):
        """Do one step of a node in this process. A node whose step fails
        is given up as ``obfuscate_report()`` gives up a report, and the
        others go on.
        """
        self._hide_bar()
        try:
            step(run, *args)
        except CleanerFatalError:
            run.archive.report_msg("Obfuscation failed")
            raise
        except Exception as err:
            self._give_up(run, f"{err.__class__.__name__}: {err}")

    def _give_up(self, run, why, said=False):
        if not said:
            self.cleaner.ui_log.info(
                f"Exception while processing {run.archive.archive_name}: "
                f"{why}")
            self.cleaner.report_errors.append(
                f"{run.archive.archive_name}: {why}")
        run.archive.file_actions = None
        run.pool = run.step = run.result = None
        if run.archive.is_extracted:
            # it would count against the nodes extracted at once
            try:
                run.archive.remove_extracted_path()
            except OSError as err:
                self.cleaner.log_debug(
                    f"Failed to remove extraction directory: {err}",
                    caller=run.archive.archive_name)
        run.stage = NodeRun.FAILED

    def _start_extract(self, run):
        archive = run.archive
        self.cleaner.ui_log.info(f"Obfuscating {archive.archive_path}")
        run.md = self.cleaner.cleaner_md.add_section(archive.archive_name)
        run.started = datetime.now()
        run.md.add_field('start_time', run.started)
        if archive.is_extracted or not archive.is_tarfile:
            if not archive.is_extracted:
                archive.extract()
            run.stage = NodeRun.EXTRACTED
        else:
            archive.report_msg("Extracting...")
            run.step = Step(extract_archive,
                            (archive.archive_path, archive.tmpdir),
                            self.outbox, (run.index, 'extract'))
            self._child(run.step.process)
            run.stage = NodeRun.EXTRACTING
        self.peak_nodes = max(self.peak_nodes, self._nodes_on_disk)

    def _start_scan(self, run):
        run.archive.report_msg("Scanning...")
        run.pool = self._pool(run, 'scan')
        run.size = run.pool.total_bytes
        self.peak_bytes = max(
            self.peak_bytes,
            sum(other.size for other in self.runs if other.on_disk))
        run.stage = NodeRun.SCANNING

    def _pool(self, run, task):
        # pylint: disable=protected-access
        return WorkerPool(run.archive, task,
                          self.cleaner._files_by_size(run.archive),
                          self.body, self.outbox, (run.index, task))

    def _allocate(self, run):
        with self.cleaner.locked_round(), \
                self.cleaner.values_as_found(run.archive):
            self.cleaner.allocate_round(run.result)
        run.archive.report_msg("Beginning obfuscation...")
        self.cleaner.pass_two_started = True
        run.archive.file_actions = run.result.files
        run.result = None
        self.cleaner.prepare_lookups()
        run.pool = self._pool(run, 'obfuscate')
        run.stage = NodeRun.REWRITING

    # what the children send

    def _take(self, run, what, sent):
        if run.over:
            # from a child of a node already given up
            return
        if what in ('scan', 'obfuscate'):
            run.pool.results.append(sent)
            # the worker that sent it is on its way out: see it gone, so
            # that the place it leaves is filled now and not a tick later
            connection.wait([proc.sentinel for proc in run.pool.processes
                             if proc.exitcode is None], timeout=LEAVE)
            return
        outcome, value = sent
        if outcome == Step.SAID:
            self._hide_bar()
            self.cleaner.soslog.log(*value)
            return
        run.step.process.join()
        run.step = None
        run.quiet = 0
        if outcome == Step.FATAL:
            run.archive.report_msg("Obfuscation failed")
            raise CleanerFatalError(value)
        if outcome == Step.FAILED:
            self._step_failed(run, what, value)
        elif what == 'extract':
            self._node_step(run, self._extracted, value)
        else:
            self._node_step(run, self._packed, value)

    def _step_failed(self, run, what, why):
        """Give up the node whose ``what`` step, 'extract' or 'pack',
        failed for ``why``. A failed pack is said by ``_repack_failed()``,
        and not again.
        """
        self._hide_bar()
        said = what == 'pack'
        if said:
            # pylint: disable=protected-access
            self.cleaner._repack_failed(run.archive, why)
        self._give_up(run, why, said=said)

    def _extracted(self, run, extracted):
        # the path and the ledger extract_archive() returns
        run.archive.set_extracted(*extracted)
        run.stage = NodeRun.EXTRACTED

    def _packed(self, run, path):
        run.archive.final_archive_path = path
        self._completed(run)

    def _completed(self, run):
        # pylint: disable=protected-access
        self.cleaner._end_report(run.archive, run.md, run.started,
                                 run.counts)
        run.stage = NodeRun.DONE

    def _check_pools(self):
        """Fail on a pool with a worker that failed, and move on each node
        whose pool is over: every file taken, and a result from every
        worker started.
        """
        for run in self.runs:
            pool = run.pool
            if pool is None:
                continue
            if pool.failed:
                self._broken(pool)
            if pool.pending > 0 or pool.silent:
                continue
            for proc in pool.processes:
                proc.join()
            if pool is self._bar_pool:
                self._end_bar()
            run.pool = None
            run.quiet = 0
            if run.stage == NodeRun.SCANNING:
                self._node_step(run, self._scanned, pool.results)
            else:
                self._node_step(run, self._rewritten, pool.results)

    def _broken(self, pool):
        raise CleanerFatalError(
            f"{pool.why_broken()}; some files were not obfuscated")

    def _scanned(self, run, parts):
        # pylint: disable=protected-access
        run.result = self.cleaner._end_pass_one(run.archive, parts)
        run.stage = NodeRun.SCANNED

    def _rewritten(self, run, parts):
        archive = run.archive
        archive.file_actions = None
        # pylint: disable=protected-access
        run.counts, top_name = self.cleaner._end_pass_two(archive, run.md,
                                                          parts)
        method = archive.get_compression()
        if not method:
            self._completed(run)
            return
        archive.report_msg("Re-compressing...")
        try:
            archive.rename_top_dir(top_name)
            run.step = Step(_pack_node, (archive, method, self.jobs),
                            self.outbox, (run.index, 'pack'))
        except CleanerFatalError:
            raise
        except Exception as err:
            self.cleaner._repack_failed(archive, err)
            self._give_up(run, str(err), said=True)
            return
        self._child(run.step.process)
        run.stage = NodeRun.PACKING

    def _idle(self):
        """Nothing came for a tick: see whether a child has gone without
        sending what it was to send. One that exited had sent all it was
        going to, so a second quiet tick settles it.
        """
        for run in self.runs:
            gone = False
            if run.step is not None:
                gone = run.step.process.exitcode is not None
            elif run.pool is not None:
                gone = run.pool.unheard > 0
            run.quiet = run.quiet + 1 if gone else 0
            if run.quiet < 2:
                continue
            if run.pool is not None:
                self._broken(run.pool)
            code = run.step.process.exitcode
            what = run.step.tag[1]
            self._step_failed(run, what,
                              f"the {what} process exited with code {code}")

    # the progress line: one at a time, for the older node's pool

    def _show_progress(self):
        if self.cleaner.opts.quiet:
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
            self._bar.update(pool.bytes_done.value)

    def _end_bar(self):
        if self._bar is not None:
            self._bar.finish(self._bar_pool.bytes_done.value)
        self._bar = self._bar_pool = None

    def _hide_bar(self):
        """Blank the progress line before something else is written; the
        next update draws it again.
        """
        if self._bar is not None:
            self._bar.clear()

# vim: set et ts=4 sw=4 :
