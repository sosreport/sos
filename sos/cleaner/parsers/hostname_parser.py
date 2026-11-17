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
    # a short name is replaced only once the map knows it in full
    reads_ahead = True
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

    def _parse_stages(self, line, tokens):
        """We are overriding parent method since we need to swap ordering of
        _parse_line_with_compiled_regexes and _parse_line calls.
        """
        line, count = self._parse_known_forms(line)
        line, _count = self._parse_line(line)
        count += _count
        if self.compile_regexes:
            line, _rcount = self._parse_line_with_compiled_regexes(line,
                                                                   tokens)
            count += _rcount
        return line, count

    def _matches(self, line):
        """The matches of the pattern and, where there are any, of the
        runs of dc= components that write a domain as an LDAP DN and of
        the names the map knows that hold a '_', in order: of two that
        overlap, the one that starts first.
        """
        dns = list(self.dn_pattern.finditer(line)) if '=' in line else []
        named = self.mapping.underscore_names() if '_' in line else None
        if named is not None:
            # first, of two that start in one place
            dns = list(named.finditer(line)) + dns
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
        name, count = self._parse_known_forms(name)
        name, more = self._replace_matches(name, self.mapping.get_in_name)
        return name, count + more

    def prepare_lookups(self):
        for sep in self.mapping.joined_separators:
            self.mapping.joined_values(sep)
        self.mapping.reversed_domains()
        self.mapping.underscore_names()

    def _parse_known_forms(self, line):
        """Replace the names and domains the map knows where they are
        written in another form, by lookup alone: with '_' or '-' in place
        of each '.', as in 'gibson_acme_com', or escaped, as in
        'gibson\\.acme\\.com', the longest one that a run of labels joined
        so ends in; and a domain written from its top-level domain, as
        'com.acme' in a Java package's name.
        """
        found = []
        for sep in self.mapping.joined_separators:
            if sep not in line:
                continue
            pattern, table, gate = self.mapping.joined_values(sep)
            if pattern is None or not gate.search(line):
                continue
            for match in pattern.finditer(line):
                labels = match.group().split(sep)
                start = match.start()
                for first in range(len(labels) - 1):
                    value = table.get(sep.join(labels[first:]).lower())
                    if value is not None:
                        found.append((start, match.end(), value))
                        break
                    start += len(labels[first]) + len(sep)
        if '.' in line:
            pattern, table = self.mapping.reversed_domains()
            if pattern is not None:
                found.extend((match.start(), match.end(),
                              table[match.group().lower()])
                             for match in pattern.finditer(line))
        return self._put_values(line, found)

    def scan_name(self, name):
        return self._scan_matches(name, self.mapping.candidate_in_name)
