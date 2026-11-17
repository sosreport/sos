# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re
from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.mappings.hostname_map import SoSHostnameMap


class SoSHostnameParser(SoSCleanerParser):

    name = 'Hostname Parser'
    map_file_key = 'hostname_map'
    map_class = SoSHostnameMap
    # a '_' before a name is a separator, as in 'ip_gibson.example.com',
    # only after a word: '_msdcs.example.com' starts with a service label,
    # which stays, and the match then starts at the domain after it. A
    # name after a '%XX' escape, as in 'https%3A%2F%2Fgibson.example.com',
    # starts after the escape's two digits, and one after a '%' that is
    # neither an escape nor a one-letter directive, as printf's '%s.' or
    # systemd's '%H.', right after it: SQL's LIKE '%example.com', sudoers'
    # '%EXAMPLE.COM'
    regex_pattern = re.compile(
        r'((((?<!%)\b|(?<=%[0-9a-fA-F]{2})|'
        r'(?<=%)(?![0-9a-fA-F]{2}|[a-zA-Z]\.)|(?<=\w)_)'
        r'[a-zA-Z0-9-\.]{1,200}\.[a-zA-Z]{1,63}(\b|_)))'
    )
    # a domain written as an LDAP DN, as 'dc=ad,dc=initech,dc=com', also
    # as a setting's value: 'ldap_search_base=dc=initech,dc=com'
    dn_pattern = re.compile(
        r'(?<![\w-])((?:dc=[a-z0-9-]+\s*,\s*)+dc=[a-z0-9-]+)(?![\w-])',
        re.I)

    def parse_line(self, line, tokens=None):
        """This will be called for every line in every file we process, so that
        every parser has a chance to scrub everything.

        We are overriding parent method since we need to swap ordering of
        _parse_line_with_compiled_regexes and _parse_line calls.
        """
        count = 0
        line, _count = self._parse_line(line)
        count += _count
        if self.compile_regexes:
            line, _rcount = self._parse_line_with_compiled_regexes(line,
                                                                   tokens)
            count += _rcount
        return line, count

    def _matches(self, line):
        """The matches of the pattern and, where there are any, of the
        runs of dc= components that write a domain as an LDAP DN, in
        order: of two that overlap, the one that starts first.
        """
        dns = list(self.dn_pattern.finditer(line)) if '=' in line else []
        if not dns:
            return self.regex_pattern.finditer(line)
        found = []
        done = 0
        for match in sorted(dns + list(self.regex_pattern.finditer(line)),
                            key=lambda match: match.start(1)):
            if match.start(1) >= done:
                found.append(match)
                done = match.end(1)
        return found

    def _parse_name(self, name):
        return self._replace_matches(name, self.mapping.get_in_name)

    def scan_name(self, name):
        return self._scan_matches(name, self.mapping.candidate_in_name)
