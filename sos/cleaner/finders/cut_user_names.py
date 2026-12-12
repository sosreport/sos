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


class CutUserNames(Finder):
    """The forms long user names are cut short to by ps, top, iotop and
    pidstat, 'crashov+' for 'crashoverride', in their output alone, by
    any plugin, see ``SoSUsernameMap.cut_forms_on()``. A form is replaced
    with the value of the name it was cut from, and gives no values. The
    first eight characters are no form there, as ps writes a name of
    eight whole: 'postgres' of 'postgresadm' is the database's account.
    """

    map_file_key = 'username_map'
    priority = 10
    files = re.compile(
        r'sos_commands/[^/]+/(?:ps|top|iotop|pidstat)(?:_|$)')
    gives_values = False
    # whether the forms are those with a '+' alone
    plus_only = True

    def find(self, line):
        return [(match.start(), match.end(), form)
                for form, reg in self.mapping.cut_forms_on(line,
                                                           self.plus_only)
                for match in reg.finditer(line)]

    def known(self, item):
        value = self.mapping.get_known(item)
        return None if value.lower() == item else value

# vim: set et ts=4 sw=4 :
