# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import logging
import multiprocessing
import multiprocessing.connection
import signal
import threading
import time

from collections import deque, namedtuple

from sos.cleaner.exceptions import (CleanerFatalError, error_text,
                                    system_failure)

# held from before a fork until the child is ready for them, see
# start_child()
HELD_SIGNALS = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
# how long the parent waits for news from a child before it looks at
# whether they are all still running
TICK = 0.5
# how long a child that is stopped has to exit on SIGTERM before SIGKILL
STOP_TIMEOUT = 5


def start_child(target, args, note=None, up=None):
    """Start ``target(*args)`` in a forked child and return its process.

    A signal that reaches the child between the fork and its own first
    line runs the handler the child inherited, in multiprocessing's code,
    and the exception it raises there, as sos's SIGTERM handler or Ctrl-C
    does, escapes the code that ends the child: the child then goes on to
    run the parent's code as a second parent. So SIGINT, SIGTERM and
    SIGHUP are held from before the fork until the child has set SIGTERM
    and SIGHUP to their default actions. A SIGTERM or SIGHUP held for the
    child then stops it, and a SIGINT ends it before ``target`` runs, as
    Ctrl-C ends a worker. A SIGHUP the run ignores stays ignored, see
    ``SoSCleaner.sigterm_cancels()``.

    A signal held for the parent raises its exception as soon as the
    signals are let through, before the process is returned, so whatever
    is to stop the process, as ``Children.stop()``, is handed it in
    ``note`` while they are still held.

    :param note:    Called with the process once it is started
    :type note:     ``callable``

    :param up:      The child's end of its pipe to the parent, see
                    ``Children.start()``
    :type up:       ``multiprocessing.connection.Connection``

    :raises OSError: if the process cannot be started
    """
    held = signal.pthread_sigmask(signal.SIG_BLOCK, HELD_SIGNALS)
    try:
        process = multiprocessing.Process(target=_child,
                                          args=(target, args, held, up))
        process.start()
        if note is not None:
            note(process)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, held)
    return process


class _Up():
    """In a child started by ``Children``: its end of its pipe to the
    parent, and a lock for the threads that send on it, see send_up()"""

    pipe = None
    lock = threading.Lock()


def send_up(sent):
    """For a child started by ``Children``: send ``sent`` to the parent,
    which hears it as ``(tag, sent)``, see ``Children.hear()``.

    :raises OSError: if the parent is gone
    """
    with _Up.lock:
        _Up.pipe.send(sent)


def _child(target, args, mask, up):
    # sos exits 0 on a SIGTERM; a child stopped by one must not look as
    # though it finished
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
    _Up.pipe = up
    # a lock of its own: a thread of the parent may have held the one it
    # inherited
    _Up.lock = threading.Lock()
    try:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        # one sent before the target's own handling starts is taken here
        return target(*args)
    except KeyboardInterrupt:
        # the parent is told of the same interrupt
        return None


class _StepLog(logging.Handler):
    """Sends what the child of a ``Step`` logs to the parent"""

    def emit(self, record):
        send_up((Step.SAID, (record.levelno, record.getMessage())))


class Step():
    """One piece of work done in a child process of its own while the
    parent goes on, such as extracting a tarball or packing one:
    ``work(*args)``. The child is started at once. When it is over it
    sends ``(outcome, value)``, which the parent hears under ``tag``:
    DONE and what the work returned, FAILED and the error as text, or
    FATAL and the text of a ``CleanerFatalError``. Before that, whatever
    the work logs is sent as it is logged, as ``(SAID, (level, text))``,
    and is not logged by the child: the parent may have a progress bar on
    the line the child would write to, and logs it when that is out of
    the way.

    :param work:        What to run in the child
    :type work:         ``callable``

    :param args:        Its arguments
    :type args:         ``tuple``

    :param tag:         What tells this step from whatever else the
                        parent hears from

    :param children:    What starts the child and hears from it
    :type children:     ``Children``

    :raises OSError: if the process cannot be started
    """

    DONE = 'done'
    FAILED = 'failed'
    FATAL = 'fatal'
    SAID = 'said'

    def __init__(self, work, args, tag, children):
        self.tag = tag
        self.process = children.start(self._run, (work, args), tag)

    @classmethod
    def _run(cls, work, args):
        soslog = logging.getLogger('sos')
        for handler in list(soslog.handlers):
            soslog.removeHandler(handler)
        soslog.addHandler(_StepLog())
        try:
            end = (cls.DONE, work(*args))
        except CleanerFatalError as err:
            end = (cls.FATAL, str(err))
        except Exception as err:
            # a full disk is no fault of the node's: the run cannot go on
            end = (cls.FATAL if system_failure(err) else cls.FAILED,
                   f"{err.__class__.__name__}: {error_text(err)}")
        except KeyboardInterrupt:
            # the parent is told of the same interrupt
            return
        send_up(end)


class StepFailed(Exception):
    """A ``Step`` run by ``Children.run()`` failed: the text is what the
    child sent, the error's class and message."""


class Children():
    """The child processes of a run, and the parent's one way of hearing
    from them, each on a pipe of its own, see ``hear()``. Every ``Step``
    and every worker of a ``WorkerPool`` is started here and noted, so
    ``stop()`` stops whatever is still running, as a cancel or a fatal
    error needs.

    A child that is gone without sending what it was to send is settled
    by one rule, see ``settled()``: having exited, and its pipe read to
    the end, it had sent all it was going to, so a second look a tick
    later that finds nothing of it is the end of it. One started with
    ``tell_end`` is heard of as it ends instead, see ``start()``.
    """

    ENDED = 'ended'

    def __init__(self):
        self.processes = []
        # the parent's end of each child's pipe, and the tag of what comes
        # on it
        self._pipes = {}
        # the process at the other end of each pipe, as a pool's workers
        # share a tag
        self._ends = {}
        # the pipes whose end is to be heard, see start()
        self._told = set()
        # what came and is not yet heard, in order
        self._heard = deque()
        # looks in a row in which each child waited on, by key, has been
        # gone without a word
        self._quiet = {}
        self._idled = time.monotonic()

    def note(self, process):
        """Note a child process started elsewhere, for ``stop()``."""
        self.processes = [proc for proc in self.processes
                          if proc.exitcode is None]
        self.processes.append(process)
        return process

    def start(self, target, args, tag, note=None, tell_end=False):
        """Start ``target(*args)`` in a child, see ``start_child()``, with a
        pipe of its own to the parent: what it sends with ``send_up()`` is
        heard as ``(tag, sent)``.

        :param note:    Called with the process as well once it is started

        :param tell_end: Hear the end of its pipe too, as it exits and
                         after all it sent, as
                         ``(tag, (Children.ENDED, exitcode))``

        :raises OSError: if the process cannot be started
        """
        mine, its = multiprocessing.Pipe(duplex=False)

        def noted(process):
            self.note(process)
            self._pipes[mine] = tag
            self._ends[mine] = process
            if tell_end:
                self._told.add(mine)
            if note is not None:
                note(process)

        try:
            return start_child(target, args, noted, its)
        finally:
            # the child holds the only other end, and no child started
            # later inherits one: the pipe ends when the child does
            its.close()

    def step(self, work, args, tag):
        """Start ``work(*args)`` as a ``Step``.

        :raises OSError: if the process cannot be started
        """
        return Step(work, args, tag, self)

    def start_worker(self, pool):
        """Fork one more worker of ``pool``, see ``WorkerPool``. It sees
        the cleaner's maps as they are now.

        :raises OSError: if the process cannot be started
        """
        return self.start(pool.body, (pool,), pool.tag,
                          pool.processes.append)

    def hear(self, timeout=TICK):
        """The next ``(tag, sent)`` a child sent, or None after a tick in
        which nothing came. A child that dies part way through a send ends
        only its own pipe, which is then let go: what it was sending is
        lost, and every other child is heard as before. The end of the
        pipe of a child started with ``tell_end`` is heard last of it.
        """
        deadline = time.monotonic() + timeout
        while not self._heard:
            ready = multiprocessing.connection.wait(
                list(self._pipes), max(0, deadline - time.monotonic()))
            if not ready:
                return None
            for pipe in ready:
                try:
                    self._heard.append((self._pipes[pipe], pipe.recv()))
                except (EOFError, OSError):
                    self._end(pipe)
        return self._heard.popleft()

    def _end(self, pipe):
        tag = self._pipes.pop(pipe)
        process = self._ends.pop(pipe)
        pipe.close()
        if pipe in self._told:
            self._told.discard(pipe)
            # its end of the pipe closed as it exited
            process.join()
            self._heard.append((tag, (self.ENDED, process.exitcode)))

    def idle_due(self, heard):
        """Whether to look for a child gone without a word, given what
        ``hear()`` gave: after a quiet tick, and once a tick while children
        keep sending, as one gone among them would not be found until they
        all ended.
        """
        now = time.monotonic()
        if heard is not None and now - self._idled < TICK:
            return False
        self._idled = now
        return True

    def settled(self, key, gone, tag=None):
        """When ``idle_due()``: whether the child or pool waited on under
        ``key``, which is ``gone`` without a word or not, has been so for a
        second look in a row and is to be taken as failed. Its count then
        starts over, so that a later child under the same key, as a run of
        another pipeline is, is given its own two looks.

        It is not yet gone while what its children sent may still be on
        its way: one of them that has exited still has a pipe to be read
        to its end, or something it sent is not yet heard. Those come on
        ``tag``, ``key`` if not given.
        """
        count = self._quiet.pop(key, 0) + 1
        if not gone or not self._drained(key if tag is None else tag):
            count = 0
        elif count < 2:
            self._quiet[key] = count
        return count >= 2

    def _drained(self, tag):
        # the pipes of children that have exited, with what they sent yet
        # to be read to the end
        pumping = [pipe for pipe, its_tag in self._pipes.items()
                   if its_tag == tag and self._ends[pipe].exitcode is not None]
        if pumping:
            return False
        return all(heard[0] != tag for heard in self._heard)

    def heard_from(self, key):
        """``key`` sent what it was to send: start its quiet count over."""
        self._quiet.pop(key, None)

    def run(self, work, args, tag='run'):
        """Run ``work(*args)`` in a ``Step`` of its own and wait for it,
        passing on what it logs. Whatever is raised in the parent while it
        waits, as a SIGTERM's or a Ctrl-C's exception, stops the child
        first: a step can be stopped where a pool of the standard library
        waits for its child to end. This is for a ``Children`` that runs
        nothing else, as whatever is heard is taken for the step's.

        :returns:   What ``work`` returned

        :raises CleanerFatalError: as the child sent it, or for an error
                                   of the system
        :raises StepFailed: when ``work`` raised anything else, or the
                            child ended without a word
        """
        step = self.step(work, args, tag)
        try:
            while True:
                heard = self.hear()
                if heard is None:
                    if self.settled(tag, step.process.exitcode is not None):
                        raise StepFailed(f"the process exited with code "
                                         f"{step.process.exitcode}")
                    continue
                outcome, value = heard[1]
                if outcome == Step.SAID:
                    logging.getLogger('sos').log(*value)
                    continue
                step.process.join()
                self.heard_from(tag)
                if outcome == Step.FATAL:
                    raise CleanerFatalError(value)
                if outcome == Step.FAILED:
                    raise StepFailed(value)
                return value
        except BaseException:
            self.stop()
            raise

    def stop(self):
        """Stop every child still running: SIGTERM first, then SIGKILL for
        one that has not exited within ``STOP_TIMEOUT`` seconds. What they
        sent that was not heard is let go.
        """
        for proc in self.processes:
            if proc.is_alive():
                proc.terminate()
        # from here on SIGKILL overrides the SIGTERM
        override = time.monotonic() + STOP_TIMEOUT
        for proc in self.processes:
            proc.join(max(0, override - time.monotonic()))
            if proc.is_alive():
                proc.kill()
                proc.join()
        self.processes = []
        for pipe in self._pipes:
            pipe.close()
        self._pipes = {}
        self._ends = {}
        self._told = set()
        self._heard.clear()


class FileProgress():
    """What a worker of a ``WorkerPool`` has read of the file it works,
    counted into the pool's ``bytes_done`` as it reads, so that the
    progress line moves while one large file is worked, see
    ``FileEngine.progress``. What is read is counted in characters, which
    are no more than the bytes they are read from, and never past the
    file's size, which ``done()`` makes up.

    :param pool:    The worker's pool
    :type pool:     ``WorkerPool``

    :param size:    The size of the file, or of the part of one, in bytes
    :type size:     ``int``
    """

    def __init__(self, pool, size):
        self.pool = pool
        self.size = size
        self.counted = 0

    def __call__(self, read):
        """Count ``read`` characters more of the file"""
        read = min(read, self.size - self.counted)
        if read > 0:
            self.counted += read
            self.pool.file_progress(read)

    def done(self):
        """Count the file as finished, with what is left of its size"""
        self.pool.file_done(self.size - self.counted)


# what a worker of a WorkerPool that fails sends in place of its result,
# see WorkerPool.send_failure(); at module level, to be pickled
WorkerFailed = namedtuple('WorkerFailed', ('why',))


class WorkerPool():
    """The worker processes that do one task to the files of one archive.

    Every worker is forked holding the same list of files, largest first,
    and takes the next one nobody has taken until none is left; it then
    sends its result and exits. Nothing is handed out by the parent, so a
    worker can be started whenever there are files left, see
    ``Children.start_worker()``, and the parent is free between the
    results it hears.

    :param archive:     The archive whose files they are
    :type archive:      ``SoSObfuscationArchive``

    :param task:        What to do to each file, as ``body`` understands it
    :type task:         ``str``

    :param files:       ``(path, size)`` of every file, in the order to
                        take them
    :type files:        ``list``

    :param body:        What a worker runs, called with this pool
    :type body:         ``callable``

    :param tag:         What the parent hears the workers' results under,
                        which tells them from another pool's
    """

    def __init__(self, archive, task, files, body, tag=None):
        self.archive = archive
        self.task = task
        self.files = files
        self.body = body
        self.tag = tag
        self.total_bytes = sum(size for _, size in files)
        # the root the workers take the archive's files to be under, where
        # it is not the archive's own, see ArchiveRun.shadow_packed()
        self.root = None
        # how many files have been taken, how many are finished, and the
        # bytes of those
        self.taken = multiprocessing.Value('L', 0)
        self.finished = multiprocessing.Value('L', 0)
        self.bytes_done = multiprocessing.Value('L', 0)
        self.processes = []
        self.results = []
        # why workers failed, as they said before they exited
        self.errors = []

    def next_file(self):
        """For a worker: the next ``(path, size)`` to do, or None when
        every file has been taken.
        """
        with self.taken.get_lock():
            mine = self.taken.value
            if mine >= len(self.files):
                return None
            self.taken.value = mine + 1
        return self.files[mine]

    def file_done(self, size):
        """For a worker: count a finished file, and ``size`` bytes of it
        that ``file_progress()`` did not count"""
        with self.bytes_done.get_lock():
            self.bytes_done.value += size
            self.finished.value += 1

    def file_progress(self, size):
        """For a worker: count ``size`` bytes more of the file it works,
        see ``FileProgress``"""
        with self.bytes_done.get_lock():
            self.bytes_done.value += size

    def send(self, result):
        """For a worker: send back its one result"""
        send_up(result)

    def send_failure(self, why):
        """For a worker that is about to exit as failed: say why, for
        ``why_broken()``. It is sent before the worker exits, so it is in
        the worker's pipe once the parent sees the worker gone.
        """
        send_up(WorkerFailed(str(why)))

    def take(self, sent):
        """Take what a worker sent: its result, or why it failed"""
        if isinstance(sent, WorkerFailed):
            self.errors.append(sent.why)
        else:
            self.results.append(sent)

    # The parent reads the counters without their locks, which a worker
    # killed while it held one would hold for good: they only ever grow,
    # so a read a worker is part way through changing is behind at most

    @property
    def pending(self):
        """How many files no worker has taken yet"""
        return len(self.files) - self.taken.get_obj().value

    @property
    def unfinished(self):
        """How many files are not done yet, taken or not"""
        return len(self.files) - self.finished.get_obj().value

    @property
    def progress(self):
        """How many bytes of the files the workers have done"""
        return self.bytes_done.get_obj().value

    @property
    def alive(self):
        """How many of the workers started have not exited"""
        return sum(1 for proc in self.processes if proc.exitcode is None)

    @property
    def failed(self):
        """The exit codes of the workers that failed"""
        return [proc.exitcode for proc in self.processes if proc.exitcode]

    @property
    def silent(self):
        """How many workers have not sent a result"""
        return len(self.processes) - len(self.results)

    @property
    def unheard(self):
        """How many workers have exited as if done whose result has not
        been taken: it is still on its way, or they never sent one
        """
        return sum(1 for proc in self.processes
                   if proc.exitcode == 0) - len(self.results)

    def why_broken(self):
        """What to say of a pool that ``failed``, with why, as the workers
        said, or has workers that exited ``unheard``.
        """
        failed = self.failed
        rabbits = len(self.processes)
        workers = f"{rabbits} {'worker' if rabbits == 1 else 'workers'}"
        if failed:
            codes = 'exit code' if len(failed) == 1 else 'exit codes'
            why = (f"{len(failed)} of {workers} failed on "
                   f"{self.archive.archive_name} ({codes} {failed})")
            if self.errors:
                why += f": {'; '.join(dict.fromkeys(self.errors))}"
            return why
        return (f"{self.unheard} of {workers} stopped before finishing "
                f"{self.archive.archive_name}")

# vim: set et ts=4 sw=4 :
