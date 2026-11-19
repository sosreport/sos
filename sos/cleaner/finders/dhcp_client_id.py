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
from sos.cleaner.parsers.mac_parser import as_written

# a DHCP client identifier for an Ethernet address as dhclient writes one:
# the hardware type 1, then each octet with no leading zero, as in
# 'dhcp-client-identifier 1:0:c:29:7c:d1:5e;'
CLIENT_ID_MAC = re.compile(
    r'(?<![0-9a-fA-F:.\-])1:((?:[0-9a-fA-F]{1,2}:){5}[0-9a-fA-F]{1,2})'
    r'(?![0-9a-fA-F:])'
)


class DHCPClientID(Finder):
    """The MAC address in each DHCP client identifier dhclient writes for
    one, see CLIENT_ID_MAC.
    """

    map_file_key = 'mac_map'
    priority = 30

    def find(self, line):
        if '1:' not in line:
            return []
        return [(match.start(1), match.end(1),
                 ':'.join(f"{int(octet, 16):02x}"
                          for octet in match.group(1).split(':')))
                for match in CLIENT_ID_MAC.finditer(line)]

    def write(self, value, written, how=None):
        """The value, with no leading zeros where the address was written
        without them."""
        if len(written) < 17:
            value = ':'.join(f"{int(octet, 16):x}"
                             for octet in value.split(':'))
        return as_written(value, written)

# vim: set et ts=4 sw=4 :
