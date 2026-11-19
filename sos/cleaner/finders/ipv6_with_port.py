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


class IPv6WithPort(Finder):
    """Each address in full with a port after it, see _FULL_WITH_PORT: a
    word of the line with eight colons.
    """

    map_file_key = 'ipv6_map'
    priority = 40

    def find(self, line):
        if line.count(':') < 8 or \
                all(word.count(':') < 8 for word in line.split()):
            return []
        return [(match.start(1), match.end(1), match.group(1))
                for match in _FULL_WITH_PORT.finditer(line)]

    def write(self, value, written, how=None):
        """The value in full, each group without its leading zeros, as
        Java writes it."""
        return ':'.join(f"{int(group, 16):x}" for group in
                        ipaddress.IPv6Address(value).exploded.split(':'))

# vim: set et ts=4 sw=4 :
