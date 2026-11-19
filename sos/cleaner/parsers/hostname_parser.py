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
from sos.cleaner.mappings import ESCAPE_END
from sos.cleaner.mappings.hostname_map import SoSHostnameMap

# where a line names the client of a login as an audit record does: after
# sshd's tag, as in 'sshd[812]: Invalid user admin from <host> port 41022',
# and after a PAM module's 'rhost=', as in 'pam_unix(vsftpd:auth):
# authentication failure; ... rhost=<host>', in the secure log, the
# messages and the journal, and after the type of a failed login in
# faillock's list, as in '2026-11-17 10:00:01 RHOST <host>  V'. The name
# before the tag is the host that wrote the line. The tag has the pid:
# 'sshd: <host>' in hosts.allow is a rule
_LOGIN = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:]{8} RHOST +|'
                    r'\bsshd(?:-session|-auth)?\[[0-9]+\]: |\brhost=')


def _client_start(line):
    """Where the part of ``line`` that names the client of a login starts,
    see _LOGIN, or None for a line that names none."""
    if 'sshd' not in line and 'rhost=' not in line and \
            'RHOST' not in line:
        return None
    login = _LOGIN.search(line)
    return None if login is None else login.end()


class SoSHostnameParser(SoSCleanerParser):

    name = 'Hostname Parser'
    map_file_key = 'hostname_map'
    map_class = SoSHostnameMap
    # a '_' before a name is a separator, as in 'ip_gibson.example.com',
    # only after a word: '_msdcs.example.com' starts with a service label,
    # which stays, and the match then starts at the domain after it. A
    # name after a '%XX' escape of a space or punctuation, as in
    # 'https%3A%2F%2Fgibson.example.com', starts after the escape's two
    # digits, and one after a '%' that is neither such an escape nor a
    # one-letter directive, as printf's '%s.' or systemd's '%H.', right
    # after it: SQL's LIKE '%example.com', sudoers' '%EXAMPLE.COM', and
    # '%dbserver.example.com', whose first two letters are hex digits. One
    # after a backslash escape, as JSON writes a newline,
    # '\ngibson.example.com', starts after the escape too, see ESCAPE_END.
    # The %XX escapes of a space or punctuation are those of 20 to 2F, 3A
    # to 40, 5B to 60 and 7B to 7E
    url_escaped = r'(?:2[0-9a-fA-F]|3[a-fA-F]|40|5[b-fB-F]|60|7[b-eB-E])'
    regex_pattern = re.compile(
        r'((((?<!%)(?!(?<=(?<!\\)\\)(?:[ntr]|u[0-9a-fA-F]{4}))\b|'
        rf'(?<=%{url_escaped})|'
        rf'(?<=%)(?!{url_escaped}|[a-zA-Z]\.)|{ESCAPE_END}|(?<=\w)_)'
        r'[a-zA-Z0-9-\.]{1,200}\.[a-zA-Z]{1,63}(\b|_)))'
    )
    # the same for a line with no backslash, so no escape: what looks
    # for one takes about as long as all the rest
    plain_pattern = re.compile(
        r'((((?<!%)\b|'
        rf'(?<=%{url_escaped})|'
        rf'(?<=%)(?!{url_escaped}|[a-zA-Z]\.)|(?<=\w)_)'
        r'[a-zA-Z0-9-\.]{1,200}\.[a-zA-Z]{1,63}(\b|_)))'
    )
    # a domain written as an LDAP DN, as 'dc=ad,dc=initech,dc=com', also
    # as a setting's value: 'ldap_search_base=dc=initech,dc=com'
    dn_pattern = re.compile(
        r'(?<![\w-])((?:dc=[a-z0-9-]+\s*,\s*)+dc=[a-z0-9-]+)(?![\w-])',
        re.I)

    def _parse_stages(self, line, tokens):
        """We are overriding parent method since we need to swap ordering of
        _parse_line_with_compiled_regexes and _parse_line calls. A short
        name kept as a word is replaced where the line holds its full name
        too, see ``SoSHostnameMap.held_with_full_name()``.
        """
        held = self.mapping.held_with_full_name(line)
        line, count = self._parse_known_forms(line)
        line, _count = self._parse_line(line)
        count += _count
        if self.compile_regexes:
            line, _rcount = self._parse_line_with_compiled_regexes(line,
                                                                   tokens)
            count += _rcount
        for word in held:
            line, _hcount = self._put_known(
                line, word, self.mapping.get_regex_result(word))
            count += _hcount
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
        pattern = self.regex_pattern if '\\' in line else self.plain_pattern
        if not dns:
            return self._not_settings(line, pattern.finditer(line))
        found = []
        done = 0
        for match in sorted(dns + list(pattern.finditer(line)),
                            key=lambda match: match.start(1)):
            if match.start(1) >= done:
                found.append(match)
                done = match.end(1)
        return self._not_settings(line, found)

    def _not_settings(self, line, matches):
        """``matches`` without those that a setting is, right before an
        '=' or the whole of a '${}', and that are names only for being
        under a domain of one label: 'java.home' in '-Djava.home=/usr/lib'
        and 'user.home' in '${user.home}/.m2' with 'home' one, see
        ``SoSHostnameMap.add_domain()``.
        """
        if '=' not in line and '${' not in line:
            return matches
        return [match for match in matches
                if not self._setting(line, match) or
                not self.mapping.single_label_name(match.group(1))]

    @staticmethod
    def _setting(line, match):
        """Whether ``match`` is written where a setting's name is"""
        start, end = match.start(1), match.end(1)
        after = line[end:end + 1]
        return after == '=' or \
            (after == '}' and line[max(0, start - 2):start] == '${')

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

    def scan_line(self, line):
        """A line that names the client of a login, see _LOGIN, is scanned
        as an audit record is from where it does, see scan_record().
        """
        found = super().scan_line(line)
        start = _client_start(line) if found else None
        if start is None:
            return found
        return self._without_held(found, start)

    def scan_record(self, text):
        """A known name an audit record holds gives no short name an audit
        record held back its key, see ``SoSHostnameMap.add_item()``: such a
        name's candidate is that short name.
        """
        found = super().scan_line(text)
        if not found:
            return found
        return self._without_held(found)

    def _without_held(self, found, start=0):
        """``found`` without the short names an audit record held back that
        the names from ``start`` on would give their keys."""
        held_back = self.mapping.held_back
        return [(item, at) for item, at in found
                if at < start or held_back(item) != item]

    def match_kind(self, line, start):
        """A name right after '*.' is one a wildcard stands under, as
        'apps.example.com' in a certificate's '*.apps.example.com': the
        map gives it its value as a domain, see
        ``SoSHostnameMap.add_wildcard()``. One where a line names the
        client of a login, see _LOGIN, is given its value as a name the
        audit logs gave the preppers, see ``SoSHostnameMap.add_item()``:
        its short name is given no key.
        """
        if start >= 2 and line[start - 2:start] == '*.':
            return 'wildcard'
        client = _client_start(line)
        if client is not None and start >= client:
            return 'audit'
        return None
