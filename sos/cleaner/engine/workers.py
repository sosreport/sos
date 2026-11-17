# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import multiprocessing
import signal

# held from before a fork until the child is ready for them, see
# start_child()
HELD_SIGNALS = {signal.SIGINT, signal.SIGTERM}


def start_child(target, args):
    """Start ``target(*args)`` in a forked child and return its process.

    A signal that reaches the child between the fork and its own first
    line runs the handler the child inherited, in multiprocessing's code,
    and the exception it raises there, as sos's SIGTERM handler or Ctrl-C
    does, escapes the code that ends the child: the child then goes on to
    run the parent's code as a second parent. So SIGINT and SIGTERM are
    held from before the fork until the child has set SIGTERM to its
    default action. A SIGTERM held for the child then stops it, and a
    SIGINT ends it before ``target`` runs, as Ctrl-C ends a worker.

    :raises OSError: if the process cannot be started
    """
    held = signal.pthread_sigmask(signal.SIG_BLOCK, HELD_SIGNALS)
    try:
        process = multiprocessing.Process(target=_child,
                                          args=(target, args, held))
        process.start()
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, held)
    return process


def _child(target, args, mask):
    # sos exits 0 on a SIGTERM; a child stopped by one must not look as
    # though it finished
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    except KeyboardInterrupt:
        # the parent is told of the same interrupt
        return None
    return target(*args)


class WorkerPool():
    """The worker processes that do one task to the files of one archive.

    Every worker is forked holding the same list of files, largest first,
    and takes the next one nobody has taken until none is left; it then
    sends its result and exits. Nothing is handed out by the parent, so a
    worker can be started whenever there are files left, and the parent
    is free between the results it reads from ``outbox``.

    :param archive:     The archive whose files they are
    :type archive:      ``SoSObfuscationArchive``

    :param task:        What to do to each file, as ``body`` understands it
    :type task:         ``str``

    :param files:       ``(path, size)`` of every file, in the order to
                        take them
    :type files:        ``list``

    :param body:        What a worker runs, called with this pool
    :type body:         ``callable``

    :param outbox:      Where each worker sends ``(tag, result)`` when it
                        is done; a queue of the pool's own if not given
    :type outbox:       ``multiprocessing.Queue``

    :param tag:         What tells this pool's results from another's on
                        a shared outbox
    """

    def __init__(self, archive, task, files, body, outbox=None, tag=None):
        self.archive = archive
        self.task = task
        self.files = files
        self.body = body
        self.outbox = multiprocessing.Queue() if outbox is None else outbox
        self.tag = tag
        self.total_bytes = sum(size for _, size in files)
        # how many files have been taken, and the bytes of those finished
        self.taken = multiprocessing.Value('L', 0)
        self.bytes_done = multiprocessing.Value('L', 0)
        self.processes = []
        self.results = []

    def start_worker(self):
        """Fork one more worker. It sees the cleaner's maps as they are
        now.

        :raises OSError: if the process cannot be started
        """
        process = start_child(self.body, (self,))
        self.processes.append(process)
        return process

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
        """For a worker: count a finished file of ``size`` bytes"""
        with self.bytes_done.get_lock():
            self.bytes_done.value += size

    def send(self, result):
        """For a worker: send back its one result"""
        self.outbox.put((self.tag, result))

    @property
    def pending(self):
        """How many files no worker has taken yet"""
        return len(self.files) - self.taken.value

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

    def why_broken(self):
        """What to say of a pool that ``failed`` or has workers that
        exited ``silent``.
        """
        failed = self.failed
        if failed:
            return (f"{len(failed)} of {len(self.processes)} workers failed "
                    f"on {self.archive.archive_name} (exit codes {failed})")
        return (f"{self.silent} of {len(self.processes)} workers stopped "
                f"before finishing {self.archive.archive_name}")

# vim: set et ts=4 sw=4 :
