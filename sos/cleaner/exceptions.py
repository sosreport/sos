# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.


# exit statuses of sos clean, and of sos report and sos collect when they
# clean, that say what became of the obfuscation. Something was written,
# with items left in it as collected or a node's report left out of it:
EXIT_INCOMPLETE = 3
# obfuscation failed, and nothing was written or packaged:
EXIT_FAILED = 4


class CleanerFatalError(Exception):
    """The cleaner can no longer guarantee that what it writes is
    obfuscated, so nothing it touched may be packaged or shipped.
    """


class MappingLockError(CleanerFatalError):
    """The mapping file could not be locked: another run kept its lock for
    too long.
    """

# vim: set et ts=4 sw=4 :
