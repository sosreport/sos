# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.finders import Finder
from sos.cleaner.parsers.ip_parser import dotted

# chronyc ntpdata: an address, then the same in hex
_CHRONY_ADDRESS = re.compile(
    r'^(?:Remote|Local) address\s*: \S+ \(([0-9A-F]{8})\)')
# chronyc tracking and ntpdata: the reference ID, which for a source that
# keeps time from another over IPv4 is the address of that one. A reference
# clock's ID is its name in ASCII, as the parentheses then give it
_REFERENCE_ID = re.compile(r'^Reference ID\s*: ([0-9A-F]{8}) \(([^)]*)\)')


class ChronyHex(Finder):
    """The addresses chronyc writes in hex, in network byte order: the
    address of a source, given beside it, and a reference ID other than a
    reference clock's name.
    """

    map_file_key = 'ip_map'
    priority = 10

    def find(self, line):
        if not line.startswith(('Re', 'Lo')):
            return []
        entry = _CHRONY_ADDRESS.match(line)
        if entry is None:
            entry = _REFERENCE_ID.match(line)
            if entry is None:
                return []
            name = bytes.fromhex(entry.group(1)).rstrip(b'\0')
            if name and name.decode('latin-1') == entry.group(2).strip():
                return []
        return [(entry.start(1), entry.end(1), dotted(entry.group(1)))]

    def write(self, value, written, how=None):
        """The value, or the address of a network, as 8 hex digits in
        network byte order."""
        return bytes(int(part) for part in
                     value.split('/')[0].split('.')).hex().upper()

# vim: set et ts=4 sw=4 :
