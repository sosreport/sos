# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.codecs.mac import colons
from sos.cleaner.finders import Finder

# an address an Open vSwitch flow loads into a field that holds one, as
# 'load:0x163e112233->NXM_OF_ETH_DST[]': a number in hex without its
# leading zeros. Twelve digits are a bare address, see BareMacs
# an address an Open vSwitch flow loads into a field that holds one, as
# 'load:0x163e112233->NXM_OF_ETH_DST[]': a number in hex without its
# leading zeros. Twelve digits are a bare address, see BareMacs
FLOW_MAC = re.compile(
    r'\b(?:load|set_field):0x([0-9a-f]{1,11})->'
    r'(?:NXM_OF_ETH_(?:SRC|DST)\[\]|NXM_NX_ARP_[ST]HA\[\]|'
    r'NXM_NX_ND_[ST]LL\[\]|eth_(?:src|dst)|arp_[st]ha|nd_[st]ll)')


class FlowMacs(Finder):
    """The MAC addresses an Open vSwitch flow loads into an Ethernet/ARP/ND
    field without leading zeros, see FLOW_MAC, where the map knows them,
    written as the flow writes them.
    """

    map_file_key = 'mac_map'
    priority = 105
    gives_values = False
    in_names = False

    def prepare(self):
        self.mapping.bare_values()

    def find(self, line):
        if '0x' not in line:
            return []
        return [(match.start(1), match.end(1),
                 colons(match.group(1).zfill(12)))
                for match in FLOW_MAC.finditer(line)]

    def known(self, item):
        return self.mapping.bare_values().get(item.replace(':', ''))

    def write(self, value, written, how=None):
        return value.lstrip('0') or '0'

# vim: set et ts=4 sw=4 :
