# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.cleaner.finders import Finder


class JoinedNames(Finder):
    """A name or domain the map knows written with '_' or '-' in place of
    each '.', as in 'gibson_ellingson_com', or escaped, as in
    'gibson\\.ellingson\\.com': the longest one that a run of labels
    joined so ends in, see ``SoSHostnameMap.joined_forms()``, but where
    the run lies in a name under a loaded domain, which is replaced whole.
    It is looked up, and its value written joined as it is.
    """

    map_file_key = 'hostname_map'
    priority = 20
    gives_values = False
    stage = 'known_forms'

    def find(self, line):
        found = []
        for sep in self.mapping.joined_separators:
            if sep not in line:
                continue
            pattern, table, gate = self.mapping.joined_forms(sep)
            if pattern is None or not gate.search(line):
                continue
            for blade in pattern.finditer(line):
                labels = blade.group().split(sep)
                start = blade.start()
                for first in range(len(labels) - 1):
                    name = table.get(sep.join(labels[first:]).lower())
                    if name is not None:
                        if not self.mapping.in_a_name(line, start,
                                                      blade.end()):
                            found.append((start, blade.end(), name, sep))
                        break
                    start += len(labels[first]) + len(sep)
        return found

    def write(self, value, written, how=None):
        """The value joined as the name was."""
        return value.replace('.', how)

# vim: set et ts=4 sw=4 :
