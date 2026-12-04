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
from sos.cleaner.codecs.mac import as_written, unpadded

# a bridge's ID as iproute2 writes it, its priority then its MAC address
# with no leading zero in an octet: 'bridge_id 8000.c:c4:7a:9e:31:62', in
# the text of 'ip -d' and its JSON
BRIDGE_ID = re.compile(
    r'(?<!\w)(?:bridge_id|designated_root|designated_bridge|root_id)'
    r'"?(?: |: ?)"?[0-9a-fA-F]{4}\.'
    r'((?:[0-9a-fA-F]{1,2}:){5}[0-9a-fA-F]{1,2})(?![0-9a-fA-F:])'
)


class BridgeIDs(Finder):
    """The MAC address in each bridge ID iproute2 writes, see BRIDGE_ID,
    where an octet has no leading zero, as the pattern takes no such
    address: the bridge's own, and those of the root and designated
    bridges, which may be other hosts' switches. It gives them values in
    the detail output of ip, and replaces them where else they are known.
    """

    map_file_key = 'mac_map'
    priority = 50
    files = re.compile(r'sos_commands/networking/(?:.*/)?'
                       r'(?:ip_netns_exec_[^/]*_)?ip_(?:-\w+_)*-d_')
    looked_up_elsewhere = True

    def find(self, line):
        if '_id' not in line and 'designated_' not in line:
            return []
        found = []
        for match in BRIDGE_ID.finditer(line):
            octets = match.group(1).split(':')
            if all(len(octet) == 2 for octet in octets):
                continue
            found.append((match.start(1), match.end(1),
                          ':'.join(f"{int(octet, 16):02x}"
                                   for octet in octets)))
        return found

    def write(self, value, written, how=None):
        """The value with no leading zeros, as iproute2 writes it."""
        return as_written(unpadded(value), written)

# vim: set et ts=4 sw=4 :
