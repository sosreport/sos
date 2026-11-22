# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
"""Shared fixtures and helpers of the cleaner test modules: what more than
one of them uses.
"""
from sos.cleaner import SoSCleaner


class _FakeCleaner:
    """Just enough of SoSCleaner to run its renaming passes"""

    obfuscate_string = SoSCleaner.obfuscate_string
    obfuscate_directory_names = SoSCleaner.obfuscate_directory_names
    obfuscate_symlinks = SoSCleaner.obfuscate_symlinks

    def __init__(self, parsers):
        self.parsers = parsers

    def log_info(self, *args, **kwargs):
        pass

    log_debug = log_info
