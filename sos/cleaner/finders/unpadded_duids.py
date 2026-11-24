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
from sos.cleaner.codecs.mac import as_written, held_spans, unpadded

# a run of ten octets or more with colons, some with no leading zero, as
# dhclient writes a DUID or client identifier in its leases:
# 'option dhcp6.client-id 0:1:0:1:2a:bb:cc:dd:52:54:0:77:72:2;'
UNPADDED_RUN = re.compile(
    r'(?<![0-9a-fA-F:])((?:[0-9a-fA-F]{1,2}:){9,}[0-9a-fA-F]{1,2})'
    r'(?![0-9a-fA-F:])'
)


class UnpaddedDUIDs(Finder):
    """The MAC address in a DUID or client identifier written with no
    leading zeros, see UNPADDED_RUN, where its octets padded have a layout
    that holds one, see held_spans(): the MAC parser reads such a run only
    padded. It gives them values in DHCP lease files, and replaces them
    where else they are known.

    Each is found as ``(start, end, mac, True)``, so that the value is
    written with no leading zeros, as the run is, wherever it stands.
    """

    map_file_key = 'mac_map'
    priority = 60
    files = re.compile(r'(?:.*/)?[^/]+\.leases?$')
    looked_up_elsewhere = True

    def find(self, line):
        if line.count(':') < 9:
            return []
        found = []
        for match in UNPADDED_RUN.finditer(line):
            written = match.group(1).split(':')
            if all(len(octet) == 2 for octet in written):
                continue
            octets = [f"{int(octet, 16):02x}" for octet in written]
            # where each octet starts in the line
            starts = [match.start(1)]
            for octet in written[:-1]:
                starts.append(starts[-1] + len(octet) + 1)
            for span in held_spans(octets):
                first, last = span[0], span[-1]
                found.append((starts[first],
                              starts[last] + len(written[last]),
                              ':'.join(octets[first:last + 1]), True))
        return found

    def write(self, value, written, how=None):
        """The value with no leading zeros, as the run is written."""
        return as_written(unpadded(value), written)

# vim: set et ts=4 sw=4 :
