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


class CutLastHosts(Finder):
    """A host name that last cut to 16 characters, see _CUT_NAME, whose
    last labels are the start of one loaded domain and not the whole of
    one: 'cereal.ellingson' for 'cereal.ellingson.com', and 'a.b.ellingson.co'
    for 'a.b.ellingson.com'. The name in that domain is given a value,
    written cut to as many characters. A name whose last labels are a
    loaded domain, or a name under one, that starts no longer loaded
    domain is whole: 'db1.ellingson.de' is, with 'ellingson.de' loaded,
    though its last label starts 'dev.ellingson.de'.
    """

    map_file_key = 'hostname_map'
    priority = 10
    files = CUT_LAST

    def find(self, line):
        found = []
        for match in _CUT_NAME.finditer(line):
            cut = match.group(1)
            if len(cut) != 16:
                continue
            labels = cut.split('.')
            for at in range(1, len(labels)):
                razor_and_blade = '.'.join(labels[at:]).lower()
                domains = self.mapping.domains_after(razor_and_blade)
                if len(domains) == 1:
                    found.append((match.start(1), match.end(1),
                                  '.'.join(labels[:at] + domains)))
                if domains or \
                        self.mapping.domain_name_in_loaded_domains(
                            razor_and_blade):
                    break
        return found

    def write(self, value, written, how=None):
        """As many characters of the value as were written."""
        return value[:len(written)].ljust(len(written))

# vim: set et ts=4 sw=4 :
