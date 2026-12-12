# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.finders import Finder
from sos.cleaner.mappings.hostname_map import may_write

# the key of a kernel setting, as sysctl writes it and a file of
# /etc/sysctl.d sets it: 'net.core.somaxconn = 4096'. Its first labels
# under net. or dev. name a part of the kernel, not a domain written from
# its top-level domain, though core.net or raid.dev may be a domain
_SYSCTL_KEY = re.compile(
    r'\s*-?((?:net\.(?:core|ipv4|ipv6|unix|netfilter|bridge|mptcp|sctp|'
    r'vrf|xfrm|mpls|tipc|rds|smc|can|llc|phonet)|dev\.(?:raid|cdrom|tty|'
    r'scsi|hpet|parport))\.[\w.-]+)\s*=')


class ReversedDomains(Finder):
    """A domain the map knows written from its top-level domain, as a Java
    package's name or an iSCSI name writes it, 'com.ellingson' for
    'ellingson.com', see ``SoSHostnameMap.reversed_forms()``: from each
    place one of their top-level domains starts a run of labels, the
    longest of the run's first labels that is one, or none there; then on
    after it. The key of a kernel setting is none, see _SYSCTL_KEY, and
    nor is a run that lies in a name under a loaded domain, which is
    replaced whole. It is looked up, and its value written reversed too.
    """

    map_file_key = 'hostname_map'
    priority = 30
    gives_values = False
    stage = 'known_forms'

    def find(self, line):
        if '.' not in line:
            return []
        gate, table, run, ends = self.mapping.reversed_forms()
        if gate is None or not may_write(line, ends):
            return []
        found = []
        place = 0
        davinci = _SYSCTL_KEY.match(line)
        while True:
            worm = gate.search(line, place)
            if worm is None:
                return found
            start = worm.start()
            place = start + 1
            if davinci is not None and start == davinci.start(1):
                place = davinci.end(1)
                continue
            labels = run.match(line, start)
            if labels is None:
                continue
            labels = labels.group().split('.')
            for count in range(len(labels), 1, -1):
                written = '.'.join(labels[:count])
                domain = table.get(written.lower())
                if domain is not None:
                    place = start + len(written)
                    if not self.mapping.in_a_name(line, start, place):
                        found.append((start, place, domain))
                    break

    def write(self, value, written, how=None):
        """The value from its top-level domain, as the domain was."""
        return '.'.join(reversed(value.split('.')))

# vim: set et ts=4 sw=4 :
