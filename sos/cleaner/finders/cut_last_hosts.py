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
from sos.cleaner.finders.cut_last_ipv6 import CUT_LAST

# a host name cut to 16 characters, as last and lastlog write a remote
# host
_CUT_NAME = re.compile(r'(?<!\S)([a-zA-Z0-9][\w-]*\.[\w.-]+)(?=\s)')
# a row last writes for the system itself, whose host column holds the
# kernel's release, as '4.18.0-372.9.1.e': no host's name, though cut
_SYSTEM_ROW = re.compile(
    r'(?:reboot\s+system boot|shutdown\s+system down|runlevel\s+\(to lvl'
    r' \S+\))\s')


class CutLastHosts(Finder):
    """A host name that last cut to 16 characters, see _CUT_NAME, whose
    last labels are the start of one loaded domain and not the whole of
    one: 'cereal.ellingson' for 'cereal.ellingson.com', and 'a.b.ellingson.co'
    for 'a.b.ellingson.com'. The name in that domain is given a value,
    written cut to as many characters. Where the labels start several
    loaded domains, it is the name in one the map knows, else in the first
    of them in order: what is written of the value is short of its domain
    either way. A name whose last labels are a loaded domain, or a name
    under one, that starts no longer loaded domain is whole:
    'db1.ellingson.de' is, with 'ellingson.de' loaded, though its last
    label starts 'dev.ellingson.de'.
    """

    map_file_key = 'hostname_map'
    priority = 10
    files = CUT_LAST
    # the length of the column the name is cut to
    width = 16

    def find(self, line):
        found = []
        if _SYSTEM_ROW.match(line):
            return found
        for match in _CUT_NAME.finditer(line):
            name = self.cut_name(match.group(1))
            if name is not None:
                found.append((match.start(1), match.end(1), name))
        return found

    def cut_name(self, cut):
        """The name in a loaded domain that ``cut``, a name written cut to
        the column's width, is the start of, or None."""
        if len(cut) != self.width:
            return None
        labels = cut.split('.')
        for at in range(1, len(labels)):
            razor_and_blade = '.'.join(labels[at:]).lower()
            # what a cut after a dot leaves starts every domain
            if not razor_and_blade:
                break
            domains = self.mapping.domains_after(razor_and_blade)
            if domains:
                names = ['.'.join(labels[:at] + [domain])
                         for domain in sorted(domains)]
                held = [name for name in names if self.mapping.known(name)]
                return (held or names)[0]
            if self.mapping.domain_name_in_loaded_domains(razor_and_blade):
                break
        return None

    def write(self, value, written, how=None):
        """As many characters of the value as were written."""
        return value[:len(written)].ljust(len(written))

# vim: set et ts=4 sw=4 :
