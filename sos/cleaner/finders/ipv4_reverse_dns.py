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
from sos.cleaner.codecs.ip import reverse_items, reverse_value

# the networks of a /8 or /16 zone for reverse DNS that stay as they are
# written, however the map knows the network: private and special-use
# ranges, whose zones resolvers name on every host, as systemd-resolved's
# negative trust anchors '10.in-addr.arpa' and '168.192.in-addr.arpa' do
_KEPT_ZONES = tuple(ipaddress.IPv4Network(net) for net in (
    '0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8',
    '169.254.0.0/16', '172.16.0.0/12', '192.168.0.0/16',
    '198.18.0.0/15'))


class IPv4ReverseDNS(Finder):
    """The addresses, and the /24 networks of zones, that names for
    reverse DNS hold, as '5.30.20.10.in-addr.arpa' does 10.20.30.5. A zone
    of a /16 or a /8 is only looked up, by ``IPv4ReverseDNSZones``: DNS
    servers name the zones of every private and reserved one, which would
    each take as much of the fake range.
    """

    map_file_key = 'ip_map'
    priority = 20

    def find(self, line):
        return [found for found in reverse_items(line)
                if not found[2].endswith(('/8', '/16'))]

    def write(self, value, written, how=None):
        return reverse_value(value, written)


class IPv4ReverseDNSZones(Finder):
    """The octets of each name for reverse DNS of a /16 or /8 zone, see
    ``IPv4ReverseDNS``, if the map knows its network and it is in no range
    of _KEPT_ZONES.
    """

    map_file_key = 'ip_map'
    priority = 90
    gives_values = False

    def find(self, line):
        found = []
        for start, end, item in reverse_items(line):
            if not item.endswith(('/8', '/16')):
                continue
            network = ipaddress.IPv4Network(item)
            if any(network.subnet_of(kept) for kept in _KEPT_ZONES):
                continue
            found.append((start, end, item))
        return found

    def write(self, value, written, how=None):
        return reverse_value(value, written)

# vim: set et ts=4 sw=4 :
