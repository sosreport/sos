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
from sos.cleaner.codecs.mac import as_written

# the IAID of a DHCPv6 lease as dhclient writes it in its leases,
# 'ia-na 00:9a:bc:de {', and in its log, 'X-- IA_NA 00:9a:bc:de'
IAID = re.compile(
    r'(?<![\w-])(?:ia-(?:na|ta|pd)|IA_(?:NA|TA|PD))\s+'
    r'((?:[0-9a-fA-F]{2}:){3}[0-9a-fA-F]{2})(?![\w:])'
)
# the IAID of a DHCPv6 lease dnsmasq gave, in decimal, after a 'T' for a
# temporary address, as the status of the leases libvirt keeps writes it,
# '"iaid": "10140894"'. dnsmasq's own leases write it with no word before
# it, '1700000000 10140894 fd00::45 ...', in a line shaped as mountinfo's
# '6 5 0:5 / /' is, and there it stays as written
STATUS_IAID = re.compile(r'"iaid": *"T?([0-9]{1,10})"')
# the leases of one kind dhclient takes on one interface after the first,
# 'dhclient -N -N', whose IAIDs it makes of the address with the lease's
# index added to the last octet: 15 is more than any host takes
LATER_LEASES = 15


class DHCPIAIDs(Finder):
    """The IAID of a DHCPv6 lease dhclient took, see IAID, where it is made
    of a known MAC address's last four octets, as dhclient makes one: it
    is written as the last four of the address's value, see
    ``SoSMacMap.iaid_values()``, and in decimal where libvirt's dnsmasq
    gave the lease, see STATUS_IAID. The IAID of a later lease of
    one interface, which dhclient makes of those octets with the lease's
    index added to the last, is written from the value's the same way, see
    ``_later_lease()``. Any other IAID stays as written.
    """

    map_file_key = 'mac_map'
    priority = 80
    gives_values = False

    def prepare(self):
        self.mapping.iaid_values()
        self.mapping.shared_iaids()

    def find(self, line):
        found = []
        if 'ia-' in line or 'IA_' in line:
            found.extend((match.start(1), match.end(1), match.group(1).lower())
                         for match in IAID.finditer(line))
        if '"iaid"' not in line:
            return found
        for match in STATUS_IAID.finditer(line):
            number = int(match.group(1))
            if number <= 0xffffffff:
                digits = f"{number:08x}"
                found.append((match.start(1), match.end(1), ':'.join(
                    digits[at:at + 2] for at in range(0, 8, 2)), 'decimal'))
        return found

    def known(self, item):
        digits = item.replace(':', '')
        iaids = self.mapping.iaid_values()
        fake = iaids.get(digits)
        if fake is None:
            fake = self._later_lease(digits, iaids)
        if fake is None:
            return None
        return ':'.join(fake[at:at + 2] for at in range(0, 8, 2))

    def _later_lease(self, digits, iaids):
        """The value of ``digits``, an IAID that is no known address's last
        four octets, where it is that of a later lease, see LATER_LEASES:
        the value's last four octets with the same index added to the last.
        dhclient adds the index to that octet alone, which wraps past ff
        into no other, as its dhc6_create_iaid() does. None where no known
        address gives the IAID, or more than one may.
        """
        last = int(digits[6:], 16)
        found = [(f"{digits[:6]}{(last - index) % 256:02x}", index)
                 for index in range(1, LATER_LEASES + 1)]
        found = [(end, index) for end, index in found if end in iaids]
        if len(found) != 1 or found[0][0] in self.mapping.shared_iaids():
            return None
        end, index = found[0]
        fake = iaids[end]
        return f"{fake[:6]}{(int(fake[6:], 16) + index) % 256:02x}"

    def write(self, value, written, how=None):
        """The value, in upper case where the IAID is, or in decimal where
        it was written so."""
        if how == 'decimal':
            return str(int(value.replace(':', ''), 16))
        return as_written(value, written)

# vim: set et ts=4 sw=4 :
