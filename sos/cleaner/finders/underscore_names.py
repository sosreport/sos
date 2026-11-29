# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.cleaner.finders import Finder


class UnderscoreNames(Finder):
    """A name the map knows that holds a '_', as 'gibson_01.example.com',
    in any case, see ``SoSHostnameMap.underscore_names()``: the parser's
    pattern takes a '_' for a separator, and would find '01.example.com'
    in it. Its matches are the pattern's too, in both passes, the first at
    a start they share, see ``SoSHostnameParser._matches()``; as the
    names are known, none is given a value.
    """

    map_file_key = 'hostname_map'
    priority = 40
    gives_values = False
    stage = 'pattern'

    def pattern(self, line):
        """The pattern of the names, the name being group 1, where
        ``line`` may hold one, else None.

        :rtype: ``re.Pattern`` or ``None``
        """
        return self.mapping.underscore_names() if '_' in line else None

    def find(self, line):
        names_re = self.pattern(line)
        if names_re is None:
            return []
        return [(match.start(1), match.end(1), match.group(1))
                for match in names_re.finditer(line)]

# vim: set et ts=4 sw=4 :
