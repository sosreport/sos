# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.


import errno
import os
import traceback


# exit statuses of sos clean, and of sos report and sos collect when they
# clean, that say what became of the obfuscation. Something was written,
# with items left in it as collected or a node's report left out of it:
EXIT_INCOMPLETE = 3
# obfuscation failed, and nothing was written or packaged:
EXIT_FAILED = 4
# sos clean was stopped by a SIGTERM, as by the shell's 128 + 15:
EXIT_TERMINATED = 143


# errors of the system rather than of a file: a full, failing or
# read-only disk, a quota or file size limit reached, no memory, or no
# more files the process or the system may open
SYSTEM_ERRNOS = frozenset((errno.ENOSPC, errno.EDQUOT, errno.EFBIG,
                           errno.EIO, errno.EROFS, errno.ENOMEM,
                           errno.EMFILE, errno.ENFILE))


def error_text(err):
    """``err`` as a line of the log may give it. An ``OSError`` of the
    system is given by its errno and reason alone: its text names the files
    it was about by their full paths, which the log, shipped in a report or
    collect, must not hold. Any other is given by its text, or by its type
    where it has none, as a ``MemoryError``.
    """
    if isinstance(err, OSError) and err.strerror:
        if err.errno is None:
            return err.strerror
        return f"[Errno {err.errno}] {err.strerror}"
    return str(err) or type(err).__name__


def file_failure(err):
    """``err``, which a file was removed for, as the log names it. A
    reason the cleaner gives as text is given whole, and an ``OSError``,
    the file's, as ``error_text()`` gives it. Any other error is one in
    sos, named by its type and the last place in sos it passed through,
    not by its message, which can hold what the file holds.
    """
    if isinstance(err, str):
        return err
    if isinstance(err, OSError):
        return error_text(err)
    capsize = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    frames = [frame for frame in traceback.extract_tb(err.__traceback__)
              if frame.filename.startswith(os.path.join(capsize, 'sos',
                                                        ''))]
    where = (f" at {os.path.relpath(frames[-1].filename, capsize)}:"
             f"{frames[-1].lineno}") if frames else ''
    return f"{type(err).__name__}{where}, an error in sos"


def system_failure(err):
    """Whether ``err`` is an error of the system the cleaner runs on
    rather than of the file it was cleaning. A file it stops is not at
    fault, and is not removed: the run cannot go on.
    """
    return isinstance(err, MemoryError) or (
        isinstance(err, OSError) and err.errno in SYSTEM_ERRNOS)


class CleanerFatalError(Exception):
    """The cleaner can no longer guarantee that what it writes is
    obfuscated, so nothing it touched may be packaged or shipped.
    """


class CleanerTerminated(KeyboardInterrupt):
    """A SIGTERM, or a SIGHUP the run does not ignore, reached the
    cleaner's process while it ran, which stops the run as a cancel does.
    It is raised with the signal's name.
    """

    @property
    def signal_name(self):
        """The name of the signal that stopped the run"""
        return self.args[0] if self.args else 'SIGTERM'


class CleanerMoveError(CleanerFatalError):
    """The run obfuscated its target, but what it wrote could not be moved
    to where it is written.
    """


class MappingLockError(CleanerFatalError):
    """The mapping file could not be locked: another run kept its lock for
    too long.
    """

# vim: set et ts=4 sw=4 :
