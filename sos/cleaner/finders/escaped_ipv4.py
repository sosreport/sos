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

# an IPv4 address escaped for a regex, with one backslash before each dot,
# as in a regex in a configuration file, '^10\.44\.17\.24$', or two, as a
# JSON string holds such a regex, "10\\.44\\.17\\.24": not inside a longer
# run of numbers, escaped or not
ESCAPED = re.compile(
    r'(?<![0-9.])([0-9]{1,3})(\\\\?)\.([0-9]{1,3})\2\.([0-9]{1,3})\2\.'
    r'([0-9]{1,3})(?![0-9])(?!\\{0,2}\.[0-9])'
)


class EscapedIPv4(Finder):
    """Each IPv4 address escaped for a regex, see ESCAPED, where the map
    knows it: the value is written with the same escapes. A regex is
    written for what it matches, which may be no address, so none is given
    a value here.

    Each is found as ``(start, end, address, escape)``, with the backslashes
    written before each dot.
    """

    map_file_key = 'ip_map'
    priority = 60
    gives_values = False

    def find(self, line):
        if '\\.' not in line:
            return []
        return [(match.start(1), match.end(5),
                 '.'.join(match.group(1, 3, 4, 5)), match.group(2))
                for match in ESCAPED.finditer(line)]

    def write(self, value, written, how=None):
        """The value without its prefix length, with ``how`` before each
        dot."""
        return value.split('/')[0].replace('.', f"{how}.")

# vim: set et ts=4 sw=4 :
