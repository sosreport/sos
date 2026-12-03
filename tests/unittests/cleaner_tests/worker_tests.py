# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import errno
import logging
import multiprocessing
import os
import signal
import sys
import threading
import time
import unittest
from os.path import join
from unittest import mock

from sos.cleaner.exceptions import CleanerFatalError, CleanerTerminated
from sos.cleaner.archives import extract_archive
from sos.cleaner.archives.sos import SoSReportArchive, SoSReportDirectory
from sos.cleaner.engine.pipeline import ArchivePipeline
from sos.cleaner.engine.workers import (Children, FileProgress, Step,
                                        StepFailed, WorkerPool, send_up,
                                        start_child)
from tests.unittests.cleaner_tests.cleaner_utils import (_pack, _stop_after,
                                                         _warn_then_return,
                                                         _workdir, _write_tree)


def _kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _names_worker(pool):
    """A worker for WorkerPoolTests: sends back the names it took. It
    holds the file named 'gibson' until the archive's gate opens, and
    fails on one named 'davinci'."""
    took = []
    while True:
        item = pool.next_file()
        if item is None:
            break
        name, size = item
        if name == 'davinci':
            pool.send_failure('the Da Vinci virus')
            sys.exit(3)
        if name == 'gibson':
            pool.archive.gate.wait(30)
        took.append(name)
        pool.file_done(size)
    pool.send(took)


# signals a child sends itself as soon as it is forked, before any of its
# own code runs
_SIGNALS_AT_FORK = []


def _signal_at_fork():
    for signum in _SIGNALS_AT_FORK:
        os.kill(os.getpid(), signum)


os.register_at_fork(after_in_child=_signal_at_fork)


def _check_signals_before_the_child_runs(test, start):
    """For a test: a signal that reaches a child started by ``start()``
    before its own code runs ends it before its work, never in the
    parent's code. SIGTERM and SIGHUP stop it as their default actions do.
    SIGINT is
    raised in start_child()'s code, where the handler it inherited raises
    KeyboardInterrupt as Ctrl-C does, and the child exits 0. Without the
    signals held across the fork, that handler runs as fork() returns
    and exits 99, where an exception would carry the child into the
    parent's code."""
    parent = os.getpid()
    own = start_child.__code__.co_filename

    def inherited(signum, frame):  # pylint: disable=unused-argument
        if os.getpid() == parent:
            return
        while frame is not None:
            if frame.f_code.co_name == '_child' and \
                    frame.f_code.co_filename == own:
                raise KeyboardInterrupt
            frame = frame.f_back
        os._exit(99)

    for signum, exitcode in ((signal.SIGTERM, -signal.SIGTERM),
                             (signal.SIGHUP, -signal.SIGHUP),
                             (signal.SIGINT, 0)):
        with test.subTest(signal=signal.Signals(signum).name):
            previous = signal.signal(signum, inherited)
            _SIGNALS_AT_FORK[:] = [signum]
            try:
                proc = start()
            finally:
                _SIGNALS_AT_FORK.clear()
                signal.signal(signum, previous)
            proc.join(30)
            test.assertEqual(proc.exitcode, exitcode)


class WorkerPoolTests(unittest.TestCase):
    """The workers of a pool share out its files between them whenever
    each is started, and the parent is told what is left to do."""

    FILES = [('gibson', 5), ('garbage', 2), ('file', 1), ('cookie', 1)]

    def setUp(self):
        self.children = Children()

    def _pool(self, files=None, **kwargs):
        archive = mock.Mock(archive_name='sosreport-zerocool',
                            gate=multiprocessing.Event())
        pool = WorkerPool(archive, 'names',
                          self.FILES if files is None else files,
                          _names_worker, **kwargs)
        self.addCleanup(self._stop, pool)
        return pool

    @staticmethod
    def _stop(pool):
        for proc in pool.processes:
            if proc.is_alive():
                proc.kill()
            proc.join()

    @staticmethod
    def _wait(test, what):
        deadline = time.monotonic() + 30
        while not test():
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}")
            time.sleep(0.01)

    def test_worker_started_later_takes_the_files_left(self):
        pool = self._pool()
        self.assertEqual((pool.pending, pool.alive, pool.silent), (4, 0, 0))
        self.assertEqual(pool.total_bytes, 9)
        first = self.children.start_worker(pool)
        # the largest file first, and it is held
        self._wait(lambda: pool.pending == 3, 'the first file to be taken')
        self.assertEqual((pool.alive, pool.silent), (1, 1))
        self.assertEqual(pool.unfinished, 4)
        second = self.children.start_worker(pool)
        tag, took = self.children.hear(30)
        self.assertIsNone(tag)
        self.assertEqual(took, ['garbage', 'file', 'cookie'])
        second.join(30)
        self.assertEqual((pool.pending, pool.alive), (0, 1))
        self.assertEqual(pool.bytes_done.value, 4)
        # the file still held is the one not done
        self.assertEqual(pool.unfinished, 1)
        # one started with nothing left sends an empty result
        third = self.children.start_worker(pool)
        self.assertEqual(self.children.hear(30), (None, []))
        third.join(30)
        pool.archive.gate.set()
        self.assertEqual(self.children.hear(30), (None, ['gibson']))
        first.join(30)
        self.assertEqual(pool.bytes_done.value, 9)
        self.assertEqual((pool.alive, pool.failed), (0, []))
        self.assertEqual(pool.unfinished, 0)

    def test_a_worker_killed_holding_a_counter_stops_no_read(self):
        pool = self._pool()

        def killed_holding(pool):
            for counter in (pool.taken, pool.bytes_done):
                counter.get_lock().acquire()
            os.kill(os.getpid(), signal.SIGKILL)

        burned = multiprocessing.Process(target=killed_holding, args=(pool,))
        burned.start()
        burned.join(30)
        self.assertEqual(burned.exitcode, -signal.SIGKILL)
        # as the parent reads them, for the progress line and to decide
        # whether a worker is still needed
        read = []
        reader = threading.Thread(target=lambda: read.append(
            (pool.pending, pool.unfinished, pool.progress)), daemon=True)
        reader.start()
        reader.join(10)
        self.assertEqual(read, [(4, 4, 0)])

    def test_a_file_is_counted_as_it_is_read_and_whole_once_done(self):
        pool = self._pool()
        progress = FileProgress(pool, 5)
        progress(2)
        self.assertEqual((pool.bytes_done.value, pool.unfinished), (2, 4))
        # never past its size, as a certificate's text may be longer
        progress(7)
        self.assertEqual(pool.bytes_done.value, 5)
        progress.done()
        self.assertEqual((pool.bytes_done.value, pool.unfinished), (5, 3))
        progress = FileProgress(pool, 2)
        progress.done()
        self.assertEqual((pool.bytes_done.value, pool.unfinished), (7, 2))

    def test_pools_heard_together_are_told_apart_by_tag(self):
        scan = self._pool(files=[('file', 1)], tag='scan')
        clean = self._pool(files=[('cookie', 1)], tag='clean')
        self.children.start_worker(scan)
        self.children.start_worker(clean)
        got = dict(self.children.hear(30) for _ in range(2))
        self.assertEqual(got, {'scan': ['file'], 'clean': ['cookie']})

    def test_broken_pool_says_what_happened(self):
        pool = self._pool(files=[('davinci', 1), ('file', 1)])
        failed = self.children.start_worker(pool)
        failed.join(30)
        self.children.start_worker(pool)
        for _ in range(2):
            pool.take(self.children.hear(30)[1])
        self.assertEqual(pool.results, [['file']])
        self.assertEqual((pool.failed, pool.silent), ([3], 1))
        # with why, as the worker said
        self.assertEqual(pool.why_broken(),
                         '1 of 2 workers failed on sosreport-zerocool '
                         '(exit code [3]): the Da Vinci virus')
        # a worker that exits cleanly without a result, while another
        # still works
        quiet = self._pool(files=[('gibson', 1)])
        busy = self.children.start_worker(quiet)
        self._wait(lambda: quiet.pending == 0, 'the file to be taken')
        with mock.patch.object(WorkerPool, 'send'):
            self.children.start_worker(quiet).join(30)
        self.assertIsNone(busy.exitcode)
        self.assertEqual((quiet.failed, quiet.silent), ([], 2))
        self.assertEqual(quiet.why_broken(),
                         '1 of 2 workers stopped before finishing '
                         'sosreport-zerocool')

    def test_a_signal_before_the_worker_runs_ends_it_there(self):
        _check_signals_before_the_child_runs(
            self, lambda: start_child(os._exit, (97,)))

    def test_a_child_keeps_a_sighup_the_run_ignores(self):
        # as under nohup: a SIGHUP, as at the fork, stops it no more than
        # it stops the parent
        self.addCleanup(signal.signal, signal.SIGHUP,
                        signal.signal(signal.SIGHUP, signal.SIG_IGN))
        _SIGNALS_AT_FORK[:] = [signal.SIGHUP]
        try:
            proc = start_child(os._exit, (97,))
        finally:
            _SIGNALS_AT_FORK.clear()
        proc.join(30)
        self.assertEqual(proc.exitcode, 97)

    def test_a_result_waits_for_its_worker_only_while_it_may_be_there(self):
        pool = self._pool()
        run = mock.Mock(over=False, pool=pool)
        gone, busy = mock.Mock(exitcode=0), mock.Mock(exitcode=None)
        # the sender exits right after its result, or is gone already
        for processes, waited in (([busy], True), ([gone, busy], False),
                                  ([gone], False), ([busy, busy], True)):
            with self.subTest(processes=processes), \
                    mock.patch('sos.cleaner.engine.pipeline.connection.wait'
                               ) as wait:
                pool.processes, pool.results = processes, []
                ArchivePipeline._take(None, run, 'obfuscate', 'result')
                self.assertEqual(wait.called, waited)
        pool.processes = []


def _crash_override(kind):
    """Work for StepTests that fails in the way asked for"""
    if kind == 'fatal':
        raise CleanerFatalError('the gibson is down')
    if kind == 'killed':
        os.kill(os.getpid(), signal.SIGKILL)
    if kind == 'full':
        raise OSError(28, 'No space left on device')
    raise PermissionError(13, 'Permission denied')


def _die_sending():
    """A child's work: send the parent more than a pipe holds, which it
    does not read, and be killed part way through, as the OOM killer
    kills a child"""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(1)
    send_up(b'\0' * (1 << 22))


def _send_then_exit(sent, code):
    """A child's work: send ``sent``, then exit with ``code`` at once"""
    send_up(sent)
    os._exit(code)


def _sleep_then(seconds, value):
    """A step's work: sleep, then give ``value``, or raise it if it is
    an exception"""
    time.sleep(seconds)
    if isinstance(value, Exception):
        raise value
    return value


class ChildrenTests(unittest.TestCase):
    """One loop hears from every child process, and stops them all."""

    def test_a_lone_step_gives_its_value_or_its_error(self):
        self.assertEqual(Children().run(_sleep_then, (0, 'zerocool')),
                         'zerocool')
        with self.assertRaises(StepFailed) as err:
            Children().run(_sleep_then, (0, ValueError('garbage file')))
        self.assertEqual(str(err.exception), 'ValueError: garbage file')
        with self.assertRaises(CleanerFatalError):
            Children().run(_sleep_then,
                           (0, OSError(errno.ENOSPC, 'No space left')))

    def test_what_stops_the_wait_stops_the_step(self):
        children = Children()
        start = time.monotonic()

        def hear(timeout=None):  # pylint: disable=unused-argument
            raise CleanerTerminated

        with mock.patch.object(children, 'hear', hear), \
                self.assertRaises(CleanerTerminated):
            children.run(_sleep_then, (60, None))
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(children.processes, [])

    def test_a_child_that_dies_part_way_through_a_send_stops_no_other(self):
        children = Children()
        self.addCleanup(children.stop)
        dying = children.start(_die_sending, (), 'dying')
        dying.join(30)
        self.assertEqual(dying.exitcode, -signal.SIGALRM)
        _stop_after(self, 60, 'the next child was never heard')
        # a queue that every child sent to would be left with its lock
        # taken, and the next could never end; and what the dead one began
        # to send would be read as the start of the next message
        step = children.step(divmod, (7, 2), 'next')
        self.assertEqual(children.hear(30), ('next', (Step.DONE, (3, 1))))
        step.process.join(30)
        self.assertEqual(step.process.exitcode, 0)
        self.assertIsNone(children.hear(timeout=0))
        # both pipes are let go
        self.assertEqual(children._pipes, {})

    def test_the_end_of_a_childs_pipe_is_heard_after_all_it_sent(self):
        children = Children()
        self.addCleanup(children.stop)
        _stop_after(self, 60, 'the end of a pipe was never heard')
        children.start(_send_then_exit, ('cereal', 3), 'told',
                       tell_end=True)
        children.start(_send_then_exit, ('killer', 0), 'quiet')
        heard = [children.hear(30) for _ in range(3)]
        self.assertEqual([sent for tag, sent in heard if tag == 'told'],
                         ['cereal', (Children.ENDED, 3)])
        self.assertIn(('quiet', 'killer'), heard)
        # nothing is heard of the end of a child not started to tell it
        self.assertIsNone(children.hear(timeout=1))
        self.assertEqual(children._pipes, {})
        self.assertEqual(children._told, set())

    def test_a_child_gone_quiet_is_settled_on_the_second_tick(self):
        children = Children()
        self.assertFalse(children.settled('gibson', True))
        self.assertFalse(children.settled('gibson', False))
        self.assertFalse(children.settled('gibson', True))
        self.assertTrue(children.settled('gibson', True))
        children.heard_from('gibson')
        self.assertFalse(children.settled('gibson', True))
        # once settled, the key's next child has two ticks of its own, as
        # the run of the next pipeline under the same index does
        self.assertTrue(children.settled('gibson', True))
        self.assertFalse(children.settled('gibson', True))
        self.assertTrue(children.settled('gibson', True))
        self.assertEqual(children._quiet, {})

    def test_a_child_whose_last_word_is_on_its_way_is_not_settled(self):
        children = Children()
        self.addCleanup(children.stop)
        step = children.step(divmod, (7, 2), 'cereal')
        step.process.join(30)
        # looked at while others kept the parent busy: what it sent is
        # still in its pipe
        for _ in range(3):
            self.assertFalse(children.settled('cereal', True))
        self.assertEqual(children.hear(30),
                         ('cereal', (Step.DONE, (3, 1))))
        children.heard_from('cereal')

    def test_a_worker_gone_without_a_word_is_settled_beside_a_busy_one(self):
        children = Children()
        self.addCleanup(children.stop)
        # as a pool's workers, under one tag
        gone = children.start(os._exit, (0,), ('obfuscate', 1))
        children.start(time.sleep, (30,), ('obfuscate', 1))
        gone.join(30)
        while children.hear(timeout=0.1) is not None:
            pass
        self.assertFalse(children.settled(1, True, ('obfuscate', 1)))
        self.assertTrue(children.settled(1, True, ('obfuscate', 1)))

    def test_children_are_looked_at_once_a_tick_while_they_talk(self):
        with mock.patch('sos.cleaner.engine.workers.time.monotonic',
                        return_value=100.0) as clock:
            children = Children()
            said = ('acidburn', (Step.SAID, (logging.INFO, 'hack')))
            self.assertTrue(children.idle_due(None))
            clock.return_value = 100.2
            self.assertFalse(children.idle_due(said))
            self.assertTrue(children.idle_due(None))
            clock.return_value = 100.5
            self.assertFalse(children.idle_due(said))
            clock.return_value = 100.7
            self.assertTrue(children.idle_due(said))

    def test_a_child_is_noted_before_a_held_signal_is_let_through(self):
        # a SIGTERM that came during the fork raises its exception as the
        # signals are let through, before the process is returned
        class Stopped(Exception):
            pass

        def crash_override(signum, frame):  # pylint: disable=unused-argument
            raise Stopped()

        real_start = multiprocessing.Process.start

        def start(process):
            real_start(process)
            os.kill(os.getpid(), signal.SIGTERM)

        self.addCleanup(lambda: [child.kill() for child in
                                 multiprocessing.active_children()])
        self.addCleanup(signal.signal, signal.SIGTERM,
                        signal.signal(signal.SIGTERM, crash_override))
        children = Children()
        with mock.patch.object(multiprocessing.Process, 'start', start), \
                self.assertRaises(Stopped):
            children.step(time.sleep, (30,), 'step')
        self.assertEqual(len(children.processes), 1)
        child = children.processes[0]
        children.stop()
        self.assertFalse(child.is_alive())


class StepTests(unittest.TestCase):
    """A step runs in a child process and tells the parent how it ended;
    a tarball extracted by one is taken up by its archive."""

    def _step(self, work, *args, tag='step'):
        children = Children()
        step = children.step(work, args, tag)
        self.addCleanup(step.process.join)
        self.addCleanup(_kill, step.process.pid)
        return step, children

    def test_step_sends_what_the_work_returned(self):
        step, children = self._step(divmod, 7, 2, tag=('pack', 3))
        self.assertEqual(children.hear(30),
                         (('pack', 3), (Step.DONE, (3, 1))))
        step.process.join(30)
        self.assertEqual(step.process.exitcode, 0)
        # the work ran in another process
        _, children = self._step(os.getpid)
        self.assertNotEqual(children.hear(30)[1][1], os.getpid())

    def test_step_sends_how_the_work_failed(self):
        _, children = self._step(_crash_override, 'denied')
        self.assertEqual(
            children.hear(30),
            ('step', (Step.FAILED,
                      'PermissionError: [Errno 13] Permission denied')))
        # a full disk is no fault of the work's
        for kind, text in (
                ('full', 'OSError: [Errno 28] No space left on device'),
                ('fatal', 'the gibson is down')):
            _, children = self._step(_crash_override, kind)
            self.assertEqual(children.hear(30),
                             ('step', (Step.FATAL, text)))

    def test_step_sends_what_the_work_logs_and_does_not_log_it(self):
        soslog = logging.getLogger('sos')
        workdir = _workdir(self)
        with open(join(workdir, 'console'), 'w+', encoding='utf-8') as out:
            console = logging.StreamHandler(out)
            soslog.addHandler(console)
            self.addCleanup(soslog.removeHandler, console)
            step, children = self._step(_warn_then_return, 'hack')
            self.assertEqual(
                [children.hear(30), children.hear(30)],
                [('step', (Step.SAID, (logging.WARNING, 'hack the planet'))),
                 ('step', (Step.DONE, 'hack'))])
            step.process.join(30)
            out.seek(0)
            self.assertEqual(out.read(), '')

    def test_archive_takes_up_a_tarball_a_step_extracted(self):
        workdir = _workdir(self)
        root = join(workdir, 'sosreport-joey')
        _write_tree(root, {'etc/motd': 'hack the planet\n'})
        tarball = f"{root}.tar.xz"
        _pack(root, tarball)
        tmpdir = join(workdir, 'tmp')
        os.makedirs(tmpdir)
        archive = SoSReportArchive(tarball, tmpdir, False, 'obfuscate')
        _, children = self._step(extract_archive, archive.archive_path,
                                 archive.tmpdir)
        outcome, extracted = children.hear(30)[1]
        self.assertEqual(outcome, Step.DONE)
        self.assertFalse(archive.is_extracted)
        path, ledger = extracted
        archive.set_extracted(path, ledger)
        self.assertIs(archive.ledger, ledger)
        self.assertTrue(archive.is_extracted)
        self.assertEqual(archive.extracted_path, path)
        self.assertEqual(os.path.basename(path), 'sosreport-joey')
        self.assertTrue(path.startswith(tmpdir))
        self.assertEqual(
            [os.path.relpath(name, path) for name in archive.get_files()],
            ['etc/motd'])
        # a directory target is used where it is
        report = SoSReportDirectory(path, tmpdir, False, 'obfuscate')
        report.set_extracted(None)
        self.assertFalse(report.is_extracted)
        self.assertEqual(report.extracted_path, path)
