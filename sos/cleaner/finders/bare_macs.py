# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.codecs.mac import as_written, colons, held_spans
from sos.cleaner.finders import Finder

# a 48-bit address written as 12 digits with no separators, or as Cisco
# writes it, three groups of four joined by dots. Neither is told from
# other hex by its shape, so either is only looked up. A match runs on to
# the end of the hex digits it ends in, so one longer than either form is
# inside a longer run; what comes before it is checked by bare_macs()
# a 48-bit address written as 12 digits with no separators, or as Cisco
# writes it, three groups of four joined by dots. Neither is told from
# other hex by its shape, so either is only looked up. A match runs on to
# the end of the hex digits it ends in, so one longer than either form is
# inside a longer run; what comes before it is checked by bare_macs()
BARE_MAC = re.compile(
    r'[0-9a-fA-F]{4}(?:[0-9a-fA-F]{8}|\.[0-9a-fA-F]{4}\.[0-9a-fA-F]{4})'
    r'[0-9a-fA-F]*'
)
HEX_DIGITS = frozenset('0123456789abcdefABCDEF')
# the lengths in digits of a client identifier or DUID written as bare hex
# that may hold a 48-bit address, as NetworkManager writes one in a lease,
# 'CLIENTID=010050569a3c1e': the hardware type of Ethernet then the
# address, and each length of LONG_RUN_LAYOUTS that holds one
# the lengths in digits of a client identifier or DUID written as bare hex
# that may hold a 48-bit address, as NetworkManager writes one in a lease,
# 'CLIENTID=010050569a3c1e': the hardware type of Ethernet then the
# address, and each length of LONG_RUN_LAYOUTS that holds one
BARE_ID_DIGITS = frozenset((14, 20, 28, 30, 38))
# a GUID as 16 digits, after '0x' as ibstat writes one, or alone
# a GUID as 16 digits, after '0x' as ibstat writes one, or alone
GUID_DIGITS = re.compile(
    r'(?<![0-9a-zA-Z])(?:0x)?([0-9a-fA-F]{16})(?![0-9a-zA-Z])')


def bare_macs(line):
    """The ``(start, end, digits)`` of each 48-bit address in ``line``
    written as 12 hex digits, with no separators or as Cisco writes it,
    with the 12 ``digits`` as they are written. Neither form may be part
    of a longer run of hex digits, nor the dotted form of a dotted run,
    but for what a client identifier or DUID written in bare hex holds,
    see ``_bare_id_macs()``.
    """
    found = []
    for match in BARE_MAC.finditer(line):
        start, end = match.span()
        if start and line[start - 1] in HEX_DIGITS:
            continue
        if end - start == 12:
            found.append((start, end, match.group()))
        elif end - start == 14 and line[start + 4] == '.':
            if (start and line[start - 1] == '.') or \
                    (line[end:end + 1] == '.' and
                     line[end + 1:end + 2] in HEX_DIGITS):
                continue
            found.append((start, end, match.group().replace('.', '')))
        elif end - start in BARE_ID_DIGITS and line[start + 4] != '.':
            found.extend(_bare_id_macs(match.group(), start))
    return found


def _bare_id_macs(digits, start):
    """The ``(start, end, digits)`` of the address that ``digits``, a run
    of hex digits at ``start`` of a line, holds as a client identifier or
    DUID, see BARE_ID_DIGITS, with its 12 digits; and of a client
    identifier's IAID made of the address's last four octets, with the
    address's 12 digits too: 8 digits long, it is written from the last
    four octets of the address's value. A run of no layout that holds an
    address has none.
    """
    octets = [digits[at:at + 2].lower() for at in range(0, len(digits), 2)]
    if len(octets) == 7:
        spans = (range(1, 7),) if octets[0] == '01' else ()
    else:
        spans = [span for span in held_spans(octets) if len(span) == 6]
    found = []
    for span in spans:
        mac = digits[2 * span.start:2 * span.stop]
        found.append((start + 2 * span.start, start + 2 * span.stop, mac))
        if octets[0] == 'ff' and octets[1:5] == octets[-4:]:
            found.append((start + 2, start + 10, mac))
    return found


class BareMacs(Finder):
    """The known MAC addresses and 64-bit GUIDs written as bare runs of hex
    digits: 12-digit bare MACs, Cisco dotted ``aabb.ccdd.eeff``, bare DHCP
    client IDs/DUIDs (with matching IAIDs), 16-digit GUIDs, and Open
    vSwitch datapath IDs (``0000`` followed by a bridge's MAC). None is
    distinguishable from arbitrary hex by shape alone, so all are lookup
    only and gated by a single ``BARE_MAC`` pre-filter.
    """

    map_file_key = 'mac_map'
    priority = 95
    gives_values = False

    def prepare(self):
        self.mapping.bare_values()
        self.mapping.guid_values()

    def resolve(self, line, claimed):
        # every form here holds a match of BARE_MAC, a scan that costs a
        # fraction of theirs
        if not BARE_MAC.search(line):
            return []
        found = []
        written = bare_macs(line)
        if written:
            bare = self.mapping.bare_values()
            for start, end, digits in written:
                if claimed(start, end):
                    continue
                fake = bare.get(digits.lower())
                if fake is None or self.mapping.taken_as_fake(colons(digits)):
                    continue
                if end - start == 14:
                    fake = f"{fake[:4]}.{fake[4:8]}.{fake[8:]}"
                elif end - start == 8:
                    fake = fake[4:]
                found.append((start, end, as_written(fake, digits)))
        guids = self.mapping.guid_values()
        for match in GUID_DIGITS.finditer(line) if guids else ():
            if claimed(match.start(1), match.end(1)):
                continue
            digits = match.group(1)
            fake = guids.get(digits.lower())
            if fake is None or self.mapping.taken_as_fake(colons(digits)):
                continue
            found.append((match.start(1), match.end(1),
                          as_written(fake, digits)))
        found.extend(self._datapath_ids(line, guids, claimed))
        return found

    def _datapath_ids(self, line, guids, claimed):
        """The ``(start, end, value)`` of the address of each Open vSwitch
        datapath ID the map knows, 16 digits that are '0000' and the MAC of
        the bridge, as 'dpid:0000525400123456' of ovs-ofctl show and the
        datapath_id of ovs-vsctl list bridge: a bridge such as br-ex takes
        the MAC of its port, a NIC's. A run of 16 digits may be no MAC, so
        one is looked up, never given a value.
        """
        if '0000' not in line:
            return []
        bare = self.mapping.bare_values()
        found = []
        for match in GUID_DIGITS.finditer(line) if bare else ():
            digits = match.group(1)
            if not digits.startswith('0000') or digits.lower() in guids:
                continue
            start, end = match.start(1) + 4, match.end(1)
            if claimed(start, end):
                continue
            fake = bare.get(digits[4:].lower())
            if fake is None or \
                    self.mapping.taken_as_fake(colons(digits[4:])):
                continue
            found.append((start, end, as_written(fake, digits[4:])))
        return found

# vim: set et ts=4 sw=4 :
