# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.cleaner.finders import Finder
from sos.cleaner.parsers.ip_parser import reverse_items, reverse_value


class IPv4ReverseDNS(Finder):
    """The addresses, and the /24 networks of zones, that names for
    reverse DNS hold, as '5.30.20.10.in-addr.arpa' does 10.20.30.5. A zone
    of a /16 or a /8 is only looked up, by the IPv4 parser's
    ``_known_zones()``: DNS servers name the zones of every private and
    reserved one, which would each take as much of the fake range.
    """

    map_file_key = 'ip_map'
    priority = 20

    def find(self, line):
        return [found for found in reverse_items(line)
                if not found[2].endswith(('/8', '/16'))]

    def write(self, value, written, how=None):
        return reverse_value(value, written)

# vim: set et ts=4 sw=4 :
