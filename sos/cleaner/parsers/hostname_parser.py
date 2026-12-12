# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import itertools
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


# the rest of a host name from where one may start, its end group 4: the
# same in each of the parser's patterns. A '_' after the name is left to
# the next one, which may start there
_NAME = r'[a-zA-Z0-9-\.]{1,200}\.[a-zA-Z]{1,63}(\b|(?=_))'


def _name_pattern(start):
    """The host name pattern for a name that starts where ``start``
    matches: groups 1 and 2 are the whole name, 3 its start and 4 its
    end, in every such pattern."""
    return re.compile(rf'((({start}){_NAME}))')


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
    priority = 10
    map_file_key = 'hostname_map'
    map_class = SoSHostnameMap
    # the line match_kind() was last asked about, and _client_start() of it
    _client = (None, None)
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
    # '\ngibson.example.com', or a color, as in '[32mgibson.example.com',
    # starts after the escape too, see ESCAPE_END.
    # The %XX escapes of a space or punctuation are those of 20 to 2F, 3A
    # to 40, 5B to 60 and 7B to 7E
    url_escaped = r'(?:2[0-9a-fA-F]|3[a-fA-F]|40|5[b-fB-F]|60|7[b-eB-E])'
    # what an escape has before its end: no name starts there
    escape_rest = (r'(?<=(?<!\\)\\)(?:[ntr]|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2})|'
                   r'(?<=[\[;])[0-9]{1,3}m|(?<=\x1b\[)m|'
                   r'(?<=(?:033|[x0]1b)\[)m')
    regex_pattern = _name_pattern(
        rf'(?<!%)(?!{escape_rest})\b|'
        rf'(?<=%{url_escaped})|'
        rf'(?<=%)(?!{url_escaped}|[a-zA-Z]\.)|{ESCAPE_END}|(?<=\w)_')
    # the same for a line with no backslash and no color, so no escape:
    # what looks for one takes about as long as all the rest
    _color = re.compile(
        r'[\[;](?:[0-9]{1,3}|(?<=\x1b\[)|(?<=(?:033|[x0]1b)\[))m')
    plain_pattern = _name_pattern(
        r'(?<!%)\b|'
        rf'(?<=%{url_escaped})|'
        rf'(?<=%)(?!{url_escaped}|[a-zA-Z]\.)|(?<=\w)_')
    # the same for a line with no '%' either, where neither start after one
    # can match, and one with a '_': the start after a word written with
    # the '_' first, which fails sooner everywhere else; and for a line
    # with neither, where only a word's start is left. Most lines are one
    # of these, on which the pattern takes half the time or less
    underscore_pattern = _name_pattern(r'\b|_(?<=\w_)')
    word_pattern = _name_pattern(r'\b')
    # a domain written as an LDAP DN, as 'dc=ad,dc=initech,dc=com', also
    # as a setting's value: 'ldap_search_base=dc=initech,dc=com', and as
    # OpenSSL before 3.2 prints a subject, 'DC = ad, DC = initech'
    dn_pattern = re.compile(
        r'(?<![\w-])((?:dc\s*=\s*[a-z0-9-]+\s*,\s*)+dc\s*=\s*[a-z0-9-]+)'
        r'(?![\w-])', re.I)
    _dc = re.compile(r'dc\s*=', re.I)
    # the names the pattern finds come before the items the map holds,
    # then the short names held as words and the labels of organizations
    line_stages = ('_look_up', '_parse_line', '_known_items', '_held_words',
                   '_label_contexts')
    finder_stages = frozenset(('pattern', 'known_forms', 'held_words',
                               'label_contexts'))
    # the last label of a name, with the separator before it, see _claim()
    _last_label = re.compile(r'[._-][^._-]*\Z')

    def _claim(self, found, ordered=False):
        """A value claims the labels it ends with as the name is written,
        but for case, as a domain of one label the map keeps or the
        top-level domain, as an open tail, see ``LineClaims``: a later
        parser replaces what it finds there, as the keyword parser does
        such a label given as a keyword, and the value stands elsewhere.
        A first label the value writes as it is, as the common word
        'vault' of 'vault.myhost.example.com', is not claimed at all.
        """
        return super()._claim(self._opened(found), ordered)

    def _opened(self, found):
        """Each of ``found`` with where its open tail starts."""
        line = self._claims.line
        for start, end, value in found:
            text = line[start:end]
            head = text.split('.', 1)[0]
            if head != text and value.startswith(f"{head}."):
                start += len(head) + 1
                text, value = text[len(head) + 1:], value[len(head) + 1:]
            text_end, value_end = len(text), len(value)
            while True:
                cut = self._last_label.search(text, 0, text_end)
                kept = self._last_label.search(value, 0, value_end)
                if not (cut and kept and cut.start() and kept.start()) or \
                        len(cut.group()) != len(kept.group()) or \
                        cut.group().lower() != kept.group().lower():
                    break
                text_end, value_end = cut.start(), kept.start()
            yield start, end, value, start + text_end

    def _held_words(self, line):
        """The stage that replaces a short name kept as a word where the
        line holds its full name too: the finders of the stage
        'held_words', see ``HeldWords``.

        :returns: The number of places replaced
        :rtype: ``int``
        """
        return self._run_lookups(line, 'held_words')

    def _label_contexts(self, line):
        """The stage that replaces the label of an organization where it
        names the organization's domain: the finders of the stage
        'label_contexts', see ``LabelContexts``.

        :returns: The number of labels replaced
        :rtype: ``int``
        """
        return self._run_lookups(line, 'label_contexts')

    def _matches(self, line):
        """The matches of the pattern and, where there are any, of the
        runs of dc= components that write a domain as an LDAP DN and of
        the patterns of the finders of the stage 'pattern', see
        ``UnderscoreNames``, in order: of two that overlap, the one that
        starts first, and of two that start in one place, a finder's.
        """
        # a DN holds 'dc=' in some case, and under re.I only 'D' and 'C'
        # match 'd' and 'c' besides themselves
        dns = list(self.dn_pattern.finditer(line)) \
            if '=' in line and self._dc.search(line) else []
        for finder in self._running.looking_up:
            named = finder.pattern(line) if finder.stage == 'pattern' \
                else None
            if named is not None:
                dns = list(named.finditer(line)) + dns
        pattern = self._pattern(line)
        if not dns:
            return self._not_settings(line, pattern.finditer(line))
        found = []
        done = 0

        def start(match):
            # a name the pattern starts at its '_' starts after it, where the
            # match of a known name may start too, and wins
            return match.start(1) + (match.re is pattern and
                                     match.group(1).startswith('_'))

        for match in sorted(dns + list(pattern.finditer(line)), key=start):
            if match.start(1) >= done:
                found.append(match)
                done = match.end(1)
        return self._not_settings(line, found)

    def _pattern(self, line):
        """The pattern that finds in ``line`` what the plain one would, or
        the one for escapes in a line that may hold one, at the least cost:
        see ``underscore_pattern`` and ``word_pattern``."""
        if '\\' in line or '[' in line and self._color.search(line):
            return self.regex_pattern
        if '%' in line:
            return self.plain_pattern
        return self.underscore_pattern if '_' in line else self.word_pattern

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
        # the '_' the name leaves to the next is the setting's too
        end += line.startswith('_', end)
        after = line[end:end + 1]
        return after == '=' or \
            (after == '}' and line[max(0, start - 2):start] == '${')

    def _parse_name(self, name):
        return self._known_forms(name) + \
            self._replace_matches(name, self.mapping.get_in_name)

    def prepare_lookups(self):
        super().prepare_lookups()
        self.mapping.make_lookup_tables()

    def _look_up(self, line):
        """The lookups of every parser, then ``_known_forms()``."""
        return super()._look_up(line) + self._known_forms(line)

    def _known_forms(self, line):
        """Replace the names and domains the map knows where they are
        written in another form: the finders of the stage
        'known_forms', see ``Finder.stage``.
        """
        return self._run_lookups(line, 'known_forms')

    def _cuts(self, word):
        """Also what the pattern takes: a domain inside a user name or a
        keyword is as much a part of it as a short name is."""
        return self.parse_line(word)[0] != word or \
            self.parse_string_for_keys(word) != word

    def scan_name(self, name):
        # with the finders that run in a name, as the other name paths
        with self._naming():
            return list(self._scan_matches(name,
                                           self.mapping.candidate_in_name))

    def scan_items(self, line):
        """A line that names the client of a login, see _LOGIN, is scanned
        as an audit record is from where it does, see scan_record().
        """
        found = iter(super().scan_items(line))
        first = next(found, None)
        if first is None:
            return ()
        found = itertools.chain((first,), found)
        start = _client_start(line)
        if start is None:
            return found
        return self._without_held(found, start)

    def scan_record(self, text):
        """A known name an audit record holds gives no short name an audit
        record held back its key, see ``SoSHostnameMap.add_item()``: such a
        name's candidate is that short name.
        """
        found = list(super().scan_items(text))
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
        its short name is given no key. One after '://' or 'user@' is a
        host's, whose short name the map replaces wherever it stands, see
        ``SoSHostnameMap._named_elsewhere()``.
        """
        if start >= 2 and line[start - 2:start] == '*.':
            return 'wildcard'
        asked, client = self._client
        if asked is not line:
            # the kind of each match of a line is asked for in turn, and a
            # line of a megabyte may hold thousands
            client = _client_start(line)
            self._client = (line, client)
        if client is not None and start >= client:
            return 'audit'
        if line.endswith('://', 0, start) or (
                line.endswith('@', 0, start) and start > 1 and
                (line[start - 2].isalnum() or line[start - 2] in '._-')):
            return 'host'
        return None
