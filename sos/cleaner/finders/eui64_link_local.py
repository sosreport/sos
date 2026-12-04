# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import re

from sos.cleaner.finders import Finder
from sos.cleaner.finders.ipv6_reverse_dns import REVERSE_NAME
from sos.cleaner.codecs.ipv6 import (compact_addresses, compact_form,
                                     netstat_addresses, socket_addresses,
                                     socket_form)
from sos.cleaner.codecs.mac import colons, eui64_mac, with_eui64

# a link-local IPv6 address, which may end in an interface ID formed from a
# MAC address by modified EUI-64: after a label and a colon too, as in
# openssl's 'IP Address:fe80::...', and before a colon that ends it, as in
# tcpdump's '> fe80::...: ICMP6'
LINK_LOCAL = re.compile(
    r'(?<![0-9a-fA-F.])(?<![0-9a-fA-F]:)(?<!::)(fe80:[0-9a-fA-F:]*[0-9a-fA-F])'
    r'(?!:?[0-9a-fA-F]|::)',
    re.IGNORECASE
)


class EUI64LinkLocal(Finder):
    """The MAC address, or GUID, the interface ID of a link-local IPv6
    address was formed from, see ``key()``. Such an address names the MAC
    as surely as the MAC itself does, and the IPv6 parser keeps link-local
    addresses as they are. Every one found is counted.

    Each is found as ``(start, end, mac, (form, flip))``: ``form`` 'compact'
    for an address /proc/net writes as 32 digits, 'reverse' for one named
    for reverse DNS, its digits in reverse order a label each, else None;
    and ``flip`` whether the universal/local bit was flipped.
    """

    map_file_key = 'mac_map'
    priority = 10
    counts_all = True

    def prepare(self):
        self.mapping.guid_values()

    def key(self, address):
        """The address the interface ID of the link-local IPv6 ``address``
        was formed from, and whether its universal/local bit was flipped: a
        48-bit MAC address, by modified EUI-64, or a GUID the map knows,
        flipped in an IPoIB address and as it is in a GID. None for any
        other address.
        """
        mac = eui64_mac(address)
        if mac is not None:
            return mac, True
        libby = self.mapping.guid_values()
        try:
            addr = ipaddress.IPv6Address(address)
        except ValueError:
            return None
        if not libby or not addr.is_link_local:
            return None
        iid = addr.packed[8:]
        for flip in (True, False):
            digits = (bytes([iid[0] ^ (0x02 if flip else 0)]) + iid[1:]).hex()
            if digits in libby:
                return colons(digits), flip
        return None

    def find(self, line):
        found = []
        for start, end, item in compact_addresses(line):
            key = self.key(item.split('/', maxsplit=1)[0])
            if key is not None:
                found.append((start, end, key[0], ('compact', key[1])))
        lower = line.lower()
        if 'ip6.arpa' in lower:
            for name in REVERSE_NAME.finditer(line):
                digits = name.group(1)[::-2]
                if len(digits) != 32:
                    continue
                key = self.key(str(ipaddress.IPv6Address(int(digits, 16))))
                if key is not None:
                    found.append((name.start(1), name.end(1), key[0],
                                  ('reverse', key[1])))
        if 'fe80:' not in lower:
            return found
        # netstat writes the port after the address, with a colon
        columns = netstat_addresses(line)
        spans = ((start, end, line[start:end])
                 for start, end, _ in columns) if columns else \
            ((match.start(1), match.end(1), match.group(1))
             for match in LINK_LOCAL.finditer(line))
        for start, end, address in spans:
            key = self.key(address)
            if key is not None:
                found.append((start, end, key[0], (None, key[1])))
        return found

    def write(self, value, written, how=None):
        """The address with the interface ID formed from the MAC's value,
        so that the two stay as consistent as they were."""
        form, flip = how
        if form == 'compact':
            address = ipaddress.IPv6Address(int(written, 16))
            return compact_form(with_eui64(address.compressed, value, flip))
        if form == 'reverse':
            address = ipaddress.IPv6Address(int(written[::-2], 16))
            nibbles = compact_form(
                with_eui64(address.compressed, value, flip))
            if written.isupper():
                nibbles = nibbles.upper()
            return '.'.join(reversed(nibbles))
        return with_eui64(written, value, flip)


class EUI64SocketTable(Finder):
    """The EUI-64 link-local addresses /proc/net/tcp6, udp6 and raw6 write
    as 32 hex digits in host-endian 32-bit words, see
    ``socket_addresses()``, where the MAC map knows the underlying MAC
    address. Each slot is tried word-swapped first and then as it stands,
    and is never given a value here.
    """

    map_file_key = 'mac_map'
    priority = 100
    gives_values = False
    in_names = False

    def resolve(self, line, claimed):
        found = []
        for start, end, forms in socket_addresses(line):
            if claimed(start, end):
                continue
            for address, swapped in forms:
                mac = eui64_mac(address.compressed)
                fake = (None if mac is None or self.mapping.taken_as_fake(mac)
                        else self.mapping.known(mac))
                if fake is not None:
                    found.append((start, end, socket_form(
                        with_eui64(address.compressed, fake), swapped)))
                    break
        return found

# vim: set et ts=4 sw=4 :
