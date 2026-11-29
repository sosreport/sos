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
from sos.cleaner.codecs.mac import as_written, colons

# a MACsec secure channel's identifier, a MAC address then a port, as one
# run of 16 hex digits: as 'ip macsec show' writes a transmit and a receive
# channel's, 'TXSC: 525400b8a9a80001 on SA 0', and 'ip -d link' a device's,
# 'macsec sci 525400b8a9a80001 protect on'
SCI = re.compile(
    r'(?<![\w-])(?:[TR]XSC:|sci|SCI) +([0-9a-fA-F]{12})[0-9a-fA-F]{4}'
    r'(?![0-9a-zA-Z])'
)


class MacsecSCIs(Finder):
    """The MAC address of each MACsec SCI, see SCI, where the map knows it:
    the value is written in the same 12 digits, and the port kept. As in a
    bare run of 12 digits, an address is only looked up here.
    """

    map_file_key = 'mac_map'
    priority = 90
    gives_values = False

    def prepare(self):
        self.mapping.bare_values()

    def find(self, line):
        if 'XSC:' not in line and 'sci ' not in line and 'SCI ' not in line:
            return []
        return [(match.start(1), match.end(1), colons(match.group(1)))
                for match in SCI.finditer(line)]

    def known(self, item):
        return self.mapping.bare_values().get(item.replace(':', ''))

    def write(self, value, written, how=None):
        """The value's digits, in upper case where the address is."""
        return as_written(value, written)

# vim: set et ts=4 sw=4 :
