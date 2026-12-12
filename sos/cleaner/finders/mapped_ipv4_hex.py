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

# an IPv4-mapped IPv6 address whose last 32 bits are written in hex, as two
# groups: compressed, '::ffff:a2c:1118', or in full, as a RoCE device's GID
# is written, '0000:0000:0000:0000:0000:ffff:0a2c:1118'. What is before
# 'ffff' is checked to be zeros by parsing the whole. A prefix length of
# 96 or more is that of the IPv4 address's network, less 96
MAPPED_HEX = re.compile(
    r'(?<![\w:.])[0:]{2,29}(?:ffff|FFFF):([0-9a-fA-F]{1,4}):'
    r'([0-9a-fA-F]{1,4})(?:/(12[0-8]|1[01][0-9]|9[6-9]))?'
    r'(?![\w:]|[./][0-9])'
)


class MappedIPv4Hex(Finder):
    """The IPv4 address of each IPv4-mapped IPv6 address written in hex,
    see MAPPED_HEX: its two groups are written from the value, so that the
    address agrees with the IPv4 address written elsewhere, as
    '::ffff:10.44.17.24' is, which the pattern takes. The IPv6 parser,
    which cleans a line after this parser, then leaves the address alone.
    With a prefix length, as '::ffff:a2c:1100/120', it is the address in
    its IPv4 network, '10.44.17.0/24', and the length is left as written.

    Each is found as ``(start, end, address, (padded, upper))``: whether
    both groups are written with four digits, and whether the address is
    written in upper case.
    """

    map_file_key = 'ip_map'
    priority = 70

    def find(self, line):
        if 'ffff:' not in line and 'FFFF:' not in line:
            return []
        found = []
        for match in MAPPED_HEX.finditer(line):
            try:
                mapped = ipaddress.IPv6Address(
                    match.group().split('/')[0]).ipv4_mapped
            except ValueError:
                continue
            if mapped is None:
                continue
            item = str(mapped)
            plen = match.group(3)
            if plen not in (None, '128'):
                item = f"{item}/{int(plen) - 96}"
            padded = len(match.group(1)) == len(match.group(2)) == 4
            found.append((match.start(1), match.end(2), item,
                          (padded, match.group().isupper())))
        return found

    def write(self, value, written, how=None):
        """The value's 32 bits as two groups of hex, padded and in upper
        case where the address was written so."""
        padded, upper = how
        number = int(ipaddress.IPv4Address(value.split('/')[0]))
        width = '04x' if padded else 'x'
        text = f"{number >> 16:{width}}:{number & 0xffff:{width}}"
        return text.upper() if upper else text

# vim: set et ts=4 sw=4 :
