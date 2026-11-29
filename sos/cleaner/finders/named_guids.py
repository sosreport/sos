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

# one the line names a GUID, as ibstat's 'Port GUID: 0x0002c90300a1b2c5'
NAMED_GUID = re.compile(
    r'GUID: *(?:0x)?([0-9a-fA-F]{16})(?![0-9a-zA-Z])', re.IGNORECASE)


class NamedGUIDs(Finder):
    """Each GUID a line names as one, written as 16 digits. Pass two
    first replaces every GUID the map knows, wherever it stands, in the
    MAC parser's ``_parse_known_forms()``; this replaces what that left,
    as a GUID after '0X', or counts it as a miss.
    """

    map_file_key = 'mac_map'
    priority = 40

    def find(self, line):
        if 'GUID' not in line.upper():
            return []
        return [(match.start(1), match.end(1), colons(match.group(1)))
                for match in NAMED_GUID.finditer(line)]

    def write(self, value, written, how=None):
        """The value as 16 digits, in upper case where the GUID is."""
        return as_written(value.replace(':', ''), written)

# vim: set et ts=4 sw=4 :
