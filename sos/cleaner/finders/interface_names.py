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
from sos.cleaner.parsers.mac_parser import as_written, colons

# the name systemd gives an Ethernet, wireless or WWAN interface after its
# MAC address: en, wl or ww, then x and the address's 12 digits
MAC_NAME = re.compile(
    r'(?<![0-9a-zA-Z])(?:en|wl|ww)x([0-9a-fA-F]{12})(?![0-9a-fA-F])')


class InterfaceNames(Finder):
    """The MAC address in each name systemd gives an interface after one,
    as 'enx525400123456', written back in the same case.
    """

    map_file_key = 'mac_map'
    priority = 20

    def find(self, line):
        if 'enx' not in line and 'wlx' not in line and 'wwx' not in line:
            return []
        return [(match.start(1), match.end(1), colons(match.group(1)))
                for match in MAC_NAME.finditer(line)]

    def write(self, value, written, how=None):
        return as_written(value.replace(':', ''), written)

# vim: set et ts=4 sw=4 :
