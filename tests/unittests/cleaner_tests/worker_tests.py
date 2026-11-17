# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import multiprocessing
import os
import signal
import sys
import time
import unittest
from unittest import mock

from sos.cleaner.engine.workers import WorkerPool, start_child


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
    parent's code. SIGTERM stops it as its default action does. SIGINT is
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
        first = pool.start_worker()
        # the largest file first, and it is held
        self._wait(lambda: pool.pending == 3, 'the first file to be taken')
        self.assertEqual((pool.alive, pool.silent), (1, 1))
        second = pool.start_worker()
        tag, took = pool.outbox.get(timeout=30)
        self.assertIsNone(tag)
        self.assertEqual(took, ['garbage', 'file', 'cookie'])
        second.join(30)
        self.assertEqual((pool.pending, pool.alive), (0, 1))
        self.assertEqual(pool.bytes_done.value, 4)
        # one started with nothing left sends an empty result
        third = pool.start_worker()
        self.assertEqual(pool.outbox.get(timeout=30), (None, []))
        third.join(30)
        pool.archive.gate.set()
        self.assertEqual(pool.outbox.get(timeout=30), (None, ['gibson']))
        first.join(30)
        self.assertEqual(pool.bytes_done.value, 9)
        self.assertEqual((pool.alive, pool.failed), (0, []))

    def test_pools_on_one_outbox_are_told_apart_by_tag(self):
        outbox = multiprocessing.Queue()
        scan = self._pool(files=[('file', 1)], outbox=outbox, tag='scan')
        clean = self._pool(files=[('cookie', 1)], outbox=outbox, tag='clean')
        scan.start_worker()
        clean.start_worker()
        got = dict(outbox.get(timeout=30) for _ in range(2))
        self.assertEqual(got, {'scan': ['file'], 'clean': ['cookie']})

    def test_broken_pool_says_what_happened(self):
        pool = self._pool(files=[('davinci', 1), ('file', 1)])
        failed = pool.start_worker()
        failed.join(30)
        pool.start_worker()
        pool.results.append(pool.outbox.get(timeout=30)[1])
        self.assertEqual(pool.results, [['file']])
        self.assertEqual((pool.failed, pool.silent), ([3], 1))
        self.assertEqual(pool.why_broken(),
                         '1 of 2 workers failed on sosreport-zerocool '
                         '(exit codes [3])')
        # a worker that exits cleanly without a result
        quiet = self._pool(files=[])
        with mock.patch.object(WorkerPool, 'send'):
            quiet.start_worker().join(30)
        self.assertEqual((quiet.failed, quiet.silent), ([], 1))
        self.assertEqual(quiet.why_broken(),
                         '1 of 1 workers stopped before finishing '
                         'sosreport-zerocool')

    def test_a_signal_before_the_worker_runs_ends_it_there(self):
        _check_signals_before_the_child_runs(
            self, lambda: start_child(os._exit, (97,)))
