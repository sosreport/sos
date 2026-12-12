# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress

from sos.cleaner.finders import Finder
from sos.cleaner.finders.eui64_link_local import LINK_LOCAL
from sos.cleaner.codecs.ipv6 import (compact_addresses, compact_form,
                                     full_form, netstat_addresses,
                                     socket_addresses, socket_form)

# the IPv4 networks for whose addresses the kernel leaves the universal/
# local bit of an ISATAP interface ID unset, as __ipv6_isatap_ifid() in the
# Linux kernel's net/ipv6/addrconf.c does
_LOCAL_IPV4 = tuple(ipaddress.IPv4Network(net) for net in (
    '0.0.0.0/8', '10.0.0.0/8', '127.0.0.0/8', '169.254.0.0/16',
    '172.16.0.0/12', '192.0.2.0/24', '192.88.99.0/24', '192.168.0.0/16',
    '198.18.0.0/15', '224.0.0.0/4', '255.255.255.255/32'))


def embedded_ipv4(address):
    """The IPv4 address that the interface ID of the link-local IPv6
    ``address`` holds, where the kernel formed it from one: for a GRE or
    ISATAP device, '0:5efe:' or '200:5efe:' and the address, and for a sit
    device, the address after 32 zero bits. None for any other address.
    """
    try:
        addr = ipaddress.IPv6Address(address)
    except ValueError:
        return None
    iid = addr.packed[8:]
    if not addr.is_link_local or not any(iid[4:]):
        return None
    if iid[0] in (0x00, 0x02) and iid[1:4] == b'\x00\x5e\xfe' or \
            not any(iid[:4]):
        return str(ipaddress.IPv4Address(iid[4:]))
    return None


class TunnelLinkLocal(Finder):
    """The IPv4 address in the interface ID of a tunnel's link-local IPv6
    address, see ``embedded_ipv4()``, where the map holds it: the address
    is written in hex there, as in 'fe80::5efe:a4d:d15', and the IPv6
    parser keeps link-local addresses as they are. Only a known address is
    replaced, so 'fe80::1' and the like stay.

    Each is found as ``(start, end, ipv4, (form, swapped, address))``: the
    form it is written in, 'socket' for an IPv6 socket table, with its
    words swapped where ``swapped``, 'compact' for the 32 digits of
    /proc/net/if_inet6, or 'text', and the IPv6 address.
    """

    map_file_key = 'ip_map'
    priority = 50
    gives_values = False

    def find(self, line):
        found = []
        for start, end, forms in socket_addresses(line):
            for wabbit, swapped in forms:
                ipv4 = embedded_ipv4(wabbit)
                if ipv4 is not None:
                    found.append((start, end, ipv4,
                                  ('socket', swapped, wabbit)))
                    break
        if 'fe80' not in line.lower():
            return found
        for start, end, item in compact_addresses(line):
            self._add(found, start, end, item.split('/')[0], 'compact')
        # netstat writes the port after the address, with a colon
        columns = netstat_addresses(line)
        spans = ((start, end, line[start:end])
                 for start, end, _ in columns) if columns else \
            ((match.start(1), match.end(1), match.group(1))
             for match in LINK_LOCAL.finditer(line))
        for start, end, address in spans:
            self._add(found, start, end, address, 'text')
        return found

    @staticmethod
    def _add(found, start, end, address, form):
        ipv4 = embedded_ipv4(address)
        if ipv4 is not None:
            found.append((start, end, ipv4,
                          (form, False, ipaddress.IPv6Address(address))))

    def write(self, value, written, how=None):
        """The address with the IPv4 address's value in its last 32 bits,
        and in an ISATAP one the universal/local bit the kernel would set
        for the value, written as it was: in a socket table, as 32 digits,
        compressed or in full."""
        form, swapped, addr = how
        fake = ipaddress.IPv4Address(value.split('/')[0])
        iid = bytearray(addr.packed[8:12])
        if iid[1:] == b'\x00\x5e\xfe':
            iid[0] = 0x00 if any(fake in net for net in _LOCAL_IPV4) \
                else 0x02
        formed = ipaddress.IPv6Address(addr.packed[:8] + bytes(iid) +
                                       fake.packed)
        if form == 'socket':
            return socket_form(formed, swapped)
        if form == 'compact':
            return compact_form(str(formed))
        return full_form(formed, written)

# vim: set et ts=4 sw=4 :
