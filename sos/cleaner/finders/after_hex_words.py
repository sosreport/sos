# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.codecs.mac import as_written, colons
from sos.cleaner.finders import Finder

# cheap pre-filter matching five octet pairs separated by ':', '-', or '_'
# what every match of AFTER_HEX_WORD holds, a scan that costs a fraction of
# its own: the MAC parser's quick check
_QUICK_CHECK = re.compile(r'[:\-_](?:[0-9a-fA-F]{2}[:\-_]){4}')
# a 48-bit address after a separator that ends a word of hex digits other
# than one octet, as in 'fdb add:aa:bb:cc:dd:ee:ff' or 'vlan-1-aa-bb-...':
# the pattern takes such a word for the start of a longer run and matches
# nothing there, so only an address the map knows is replaced
# a 48-bit address after a separator that ends a word of hex digits other
# than one octet, as in 'fdb add:aa:bb:cc:dd:ee:ff' or 'vlan-1-aa-bb-...':
# the pattern takes such a word for the start of a longer run and matches
# nothing there, so only an address the map knows is replaced
AFTER_HEX_WORD = re.compile(
    r'(?<![0-9a-fA-F])(?:[0-9a-fA-F]|[0-9a-fA-F]{3,})[:\-_]'
    r'((?:[0-9a-fA-F]{2}[:\-_]){5}[0-9a-fA-F]{2})'
    r'(?![0-9a-fA-F])(?![:\-_][0-9a-fA-F])'
)


class AfterHexWordMacs(Finder):
    """The 48-bit MAC addresses standing after a word of hex digits and a
    separator, see AFTER_HEX_WORD, where the map knows them, written with
    the separators and case they have.
    """

    map_file_key = 'mac_map'
    priority = 110
    gives_values = False

    def prepare(self):
        self.mapping.bare_values()

    def find(self, line):
        if _QUICK_CHECK.search(line) is None:
            return []
        found = []
        for match in AFTER_HEX_WORD.finditer(line):
            written = match.group(1)
            digits = ''.join(written[at:at + 2]
                             for at in range(0, len(written), 3))
            found.append((match.start(1), match.end(1),
                          colons(digits.lower())))
        return found

    def known(self, item):
        return self.mapping.bare_values().get(item.replace(':', ''))

    def write(self, value, written, how=None):
        formatted = ''.join(value[2 * octet:2 * octet + 2] +
                            written[3 * octet + 2:3 * octet + 3]
                            for octet in range(6))
        return as_written(formatted, written)

# vim: set et ts=4 sw=4 :
