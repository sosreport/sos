# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

"""Stateless MAC address and long-octet-run encoding/decoding helpers shared
by ``sos.cleaner.parsers`` and ``sos.cleaner.finders``.
"""

import ipaddress

from sos.cleaner.codecs.ipv6 import full_form

# the layouts of a long run that hold an address, by the run's length in
# octets: the octets it must have and where (ANY for one that may be
# anything), then where the address is and how long. A DUID of type 1
# (link-layer address plus time) or 3 (link-layer address) for hardware
# type 1, Ethernet, ends in the MAC address; the last eight octets of an
# IPoIB address, after its link-local prefix, are the port GUID. A DHCP
# client identifier is 'ff', four octets of IAID and a DUID: one of those
# two, or for IPoIB the one that ends in the port GUID
ANY = None
CLIENT_ID = ['ff', ANY, ANY, ANY, ANY]
LONG_RUN_LAYOUTS = {
    14: [(0, ['00', '01', '00', '01'], 8, 6)],
    10: [(0, ['00', '03', '00', '01'], 4, 6)],
    20: [(4, ['fe', '80', '00', '00', '00', '00', '00', '00'], 12, 8),
         (0, CLIENT_ID + ['00', '02', '00', '00', '02', 'c9', '00'], 12, 8)],
    19: [(0, CLIENT_ID + ['00', '01', '00', '01'], 13, 6)],
    15: [(0, CLIENT_ID + ['00', '03', '00', '01'], 9, 6)],
}
# the link-layer header netfilter's LOG target writes after 'MAC=': the
# destination and source addresses, an 802.1Q tag if the frame has one,
# then the ethertype, which is kept
FRAME_LAYOUTS = {
    14: [ANY] * 12,
    18: [ANY] * 12 + ['81', '00'],
}
FRAME_ADDRESSES = (range(0, 6), range(6, 12))


def eui64_mac(address):
    """The MAC address the link-local IPv6 ``address`` was formed from
    by modified EUI-64, as the kernel forms one: the interface ID is the
    MAC with ff:fe between its halves and the universal/local bit of its
    first octet flipped. None for any other address.
    """
    try:
        addr = ipaddress.IPv6Address(address)
    except ValueError:
        return None
    iid = addr.packed[8:]
    if not addr.is_link_local or iid[3:5] != b'\xff\xfe':
        return None
    # ^ 0x02 flips the universal/local bit, the second lowest of the first
    # octet, back; the ff:fe between the halves is left out
    octets = bytes([iid[0] ^ 0x02]) + iid[1:3] + iid[5:]
    return ':'.join(f"{octet:02x}" for octet in octets)


def colons(digits):
    """12 or 16 hex ``digits`` as the map stores an address: in lower
    case, in pairs joined by colons."""
    digits = digits.lower()
    return ':'.join(digits[at:at + 2] for at in range(0, len(digits), 2))


def held_spans(octets, frame=False):
    """The octets of each address a long run's layout says it holds, see
    LONG_RUN_LAYOUTS: a frame header's two, with ``frame``, or the one of
    a DUID or client identifier.

    :param octets:  The run's octets, each two digits in lower case
    :type octets:   ``list``

    :returns:   A ``range`` of the octets of each
    :rtype:     ``tuple``
    """
    marks = FRAME_LAYOUTS.get(len(octets)) if frame else None
    if marks and all(mark in (ANY, octet)
                     for mark, octet in zip(marks, octets)):
        return FRAME_ADDRESSES
    for where, marks, first, size in LONG_RUN_LAYOUTS.get(len(octets), ()):
        if all(mark in (ANY, octet)
               for mark, octet in zip(marks, octets[where:])):
            return (range(first, first + size),)
    return ()


def unpadded(value):
    """``value``, a MAC address as the map stores it, with no leading zero
    in any octet, as iproute2 and dhclient write some addresses."""
    return ':'.join(f"{int(octet, 16):x}" for octet in value.split(':'))


def as_written(value, written):
    """``value``, in upper case where ``written`` is."""
    return value.upper() if written.isupper() else value


def with_eui64(address, mac, flip=True):
    """``address`` with its interface ID formed from ``mac`` instead,
    written as ``address`` was, see full_form(): from a 48-bit address by
    modified EUI-64, and from a 64-bit one as it is, with its universal/
    local bit flipped if ``flip``.
    """
    addr = ipaddress.IPv6Address(address)
    octets = bytes.fromhex(mac.replace(':', ''))
    # as eui64_mac() reads it: ^ 0x02 flips the universal/local bit of the
    # first octet, and ff:fe goes between the halves
    iid = bytes([octets[0] ^ (0x02 if flip else 0)]) + octets[1:3]
    iid += octets[3:] if len(octets) == 8 else b'\xff\xfe' + octets[3:]
    formed = ipaddress.IPv6Address(addr.packed[:8] + iid)
    return full_form(formed, address)

# vim: set et ts=4 sw=4 :
