# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.cleaner.codecs.ip import short_networks
from sos.cleaner.finders import Finder


class ShortNetworks(Finder):
    """The octets of each IPv4 network written by its first two or three
    octets, see ``short_networks()``, where the map knows the network: as
    many of its value's octets. A version may be written so, and so may a
    network the map knows by its hosts alone, so none is given a value
    here.
    """

    map_file_key = 'ip_map'
    priority = 95
    gives_values = False

    def prepare(self):
        self.mapping.short_starts()

    def find(self, line):
        return short_networks(line)

    def resolve(self, line, claimed):
        if not any(start in line for start in self.mapping.short_starts()):
            return []
        return super().resolve(line, claimed)

    def write(self, value, written, how=None):
        count = written.count('.') + 1
        return '.'.join(value.split('/')[0].split('.')[:count])

# vim: set et ts=4 sw=4 :
