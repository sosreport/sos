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

# an address in full, eight groups, then a colon and a port, as Java
# writes a socket address, '/2001:db8:0:0:0:0:0:5:51234': nine groups with
# no '::' are no address, so the last is a port. Eight groups of two hex
# digits each are bytes, as a certificate's modulus or serial is written
_FULL_WITH_PORT = re.compile(
    r'(?<![\w:.-])(?!(?:[0-9a-fA-F]{2}:){8})'
    r'((?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4})'
    r'(?:%[\w.-]+)?:[0-9]{1,5}(?![\w:]|\.[0-9])')
# an address with '::', then a colon and a port of five digits, as HAProxy
# and OpenVPN write a client, '2001:db8:77:1::99:51234': no group has five
# digits, so the last is a port. Neither side of '::' is longer than an
# address
_COMPRESSED_WITH_PORT = re.compile(
    r'(?<![\w:.\[-])([0-9a-fA-F:]{0,37}::[0-9a-fA-F:]{0,37}?)'
    r'(?:%[\w.-]+)?:[0-9]{5}(?![\w:]|\.[0-9])')


class IPv6WithPort(Finder):
    """Each address with a port after it that the pattern cannot part from
    it: one in full, see _FULL_WITH_PORT, a word of the line with eight
    colons, and one with '::' before a port of five digits, see
    _COMPRESSED_WITH_PORT. The value is written as the address was, in
    full or compressed.
    """

    map_file_key = 'ipv6_map'
    priority = 40

    def find(self, line):
        found = []
        if '::' in line:
            for match in _COMPRESSED_WITH_PORT.finditer(line):
                try:
                    ipaddress.IPv6Address(match.group(1))
                except ValueError:
                    continue
                found.append((match.start(1), match.end(1), match.group(1)))
        if line.count(':') < 8 or \
                all(word.count(':') < 8 for word in line.split()):
            return found
        return found + [(match.start(1), match.end(1), match.group(1))
                        for match in _FULL_WITH_PORT.finditer(line)]

    def write(self, value, written, how=None):
        """The value as the address is written: compressed where it has
        '::', else in full, each group without its leading zeros, as Java
        writes it."""
        if '::' in written:
            return value
        return ':'.join(f"{int(group, 16):x}" for group in
                        ipaddress.IPv6Address(value).exploded.split(':'))

# vim: set et ts=4 sw=4 :
