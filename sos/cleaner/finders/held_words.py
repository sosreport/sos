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

# a name where a word starts, its first label group 1
_NAME = re.compile(r'(?<![\w.-])([\w-]+)\.[a-z0-9.-]*[a-z0-9]')


class HeldWords(Finder):
    """A short name kept as a word, see
    ``SoSHostnameMap.add_regex_item()``, where the line holds its full
    name too, as an /etc/hosts or a known_hosts line does: there the word
    is the host's name, and is found wherever its regex matches in the
    line. A few held words are looked for one by one. Beyond that, as
    where a domain of one label holds thousands of hosts, see
    ``SoSHostnameMap._named_elsewhere()``, the names of the line are
    looked up. Each is written with the value of the word as it is kept,
    in any case, and one whose value is itself is left as written. One
    joined to a word by '_' on either side is part of an identifier, not
    the host's name, as 'proxy' is in 'http_proxy=' and 'smtp' in
    'smtp_tls_security_level', and is left as written too.
    """

    map_file_key = 'hostname_map'
    priority = 50
    gives_values = False
    stage = 'held_words'
    # the most held words looked for one by one
    one_by_one = 32

    def find(self, line):
        held = self.mapping.held_words()
        if not held or '.' not in line:
            return []
        lowered = line.lower()
        if len(held) > self.one_by_one:
            god_password = sorted({
                name.group(1) for name in _NAME.finditer(lowered)
                if name.group(1) in held and self._named(name.group(0))})
        else:
            god_password = sorted(
                word for word in held
                if f"{word}." in lowered and any(
                    self._named(name) for name in re.findall(
                        rf'(?<![\w.-]){re.escape(word)}\.[a-z0-9.-]*'
                        rf'[a-z0-9]', lowered)))
        return [(match.start(), match.end(), word) for word in god_password
                for match in self.mapping.get_regex_result(word).finditer(
                    line)
                if not _joined(line, match.start(), match.end())]

    def _named(self, name):
        """Whether the map holds ``name``, in lower case, in any case."""
        return self.mapping.known(name) is not None

    def known(self, item):
        value = self.mapping.known(item)
        return None if value is None or value.lower() == item else value


def _joined(line, start, end):
    """Whether what stands from ``start`` to ``end`` of ``line`` is joined
    to a word by '_' on either side."""
    return line[start - 1:start] == '_' or line[end:end + 1] == '_'

# vim: set et ts=4 sw=4 :
