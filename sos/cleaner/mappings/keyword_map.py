# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.mappings import SoSMap, words_pattern


class SoSKeywordMap(SoSMap):
    """Mapping store for user provided keywords

    By default, this map will perform no matching or obfuscation. It relies
    entirely on the use of the --keywords option by the user.

    Any keywords provided are then obfuscated into 'obfuscatedwordX', where X
    is an incrementing integer.
    """

    match_full_words_only = True
    use_token_lookup = True

    _value_re = re.compile(r'^obfuscatedword(\d+)$')
    takes_word_values = True
    # keywords and people's full names, see add_item()
    obfuscated_everywhere = True
    # a Java system property, as a command line or a unit file sets one:
    # '-Dnightjar.db.host=db1' holds the word 'nightjar'
    _define = re.compile(r'(?<![\w-])-D(?=[A-Za-z0-9])')

    def __init__(self, *args, **kwargs):
        self.word_count = 0
        # the full names of people, and the keywords asked for, in lower
        # case, see add_item()
        self._people = set()
        self._asked = set()
        # the last token of each keyword of more than one word
        self._last_tokens = {}
        super().__init__(*args, **kwargs)

    def load_config(self, entries, section=None):
        """Continue the counter past the highest loaded value, and find the
        full names of people the section gives as a person's are found, see
        ``add_item()``."""
        people = {name.lower() for name in (section or {}).get('people', [])
                  if isinstance(name, str)} - self._people
        self._people |= people
        for lowered in people:
            self._regex_dict.pop(lowered, None)
        super().load_config(entries, section)
        for value in entries.values():
            match = self._value_re.match(value)
            if match:
                self.word_count = max(self.word_count, int(match.group(1)) + 1)

    def export_section(self):
        """The section, with the full names of people, see ``add_item()``:
        two runs' sections are merged by joining these."""
        section = super().export_section()
        if self._people:
            section['people'] = sorted(self._people)
        return section

    def get_matched_items(self, line, tokens=None):
        """As ``SoSMap.get_matched_items()``, and the keywords that start
        right after a '-D', see _define."""
        matched = super().get_matched_items(line, tokens)
        if '-D' not in line or not self._define.search(line):
            return matched
        have = {item for item, _ in matched}
        matched.extend(pair for pair in super().get_matched_items(
            self._define.sub(' ', line)) if pair[0] not in have)
        matched.sort(key=lambda pair: len(pair[0]), reverse=True)
        return matched

    def add_item(self, item, kind=None):
        """A keyword asked for with --keywords or --keyword-file, or, of
        kind 'person', the full name of a person with an account, which
        the usernames prepper gives: its words are found joined by dots or
        '_' only, see ``get_regex_escape()``, so that a service account
        named 'Kafka Broker' does not rename kafka-broker.service. A name
        also asked for is found as a keyword is.
        """
        if kind not in (None, 'person'):
            return super().add_item(item, kind)
        lowered = item.lower()
        dance_floor = self._people if kind else self._asked
        if lowered not in dance_floor:
            dance_floor.add(lowered)
            # a regex made before is made again, with the forms it now has
            self._regex_dict.pop(lowered, None)
        return self.add(item)

    def get_regex_escape(self, item):
        """A keyword of more than one word, as a full name, is found with
        its words joined as a name joins them, see ``words_pattern()``,
        and a person's full name only by dots or '_', see ``add_item()``.
        """
        lowered = item.lower()
        if lowered in self._people and lowered not in self._asked:
            return words_pattern(item, joiners='._')
        return words_pattern(item)

    def _complex_in(self, first, line_lower, tokens=None):
        """As ``SoSMap._complex_in()``, and the keywords of more than one
        word filed under ``first`` that ``line_lower`` writes with other
        than one space between them, see ``get_regex_escape()``. Joined so,
        a keyword's last word is a token of the line as well: the search
        of the line is made only for one whose last word is among
        ``tokens``, which on a line that holds many first words of
        thousands of people's names spares a search for each.
        """
        found = super()._complex_in(first, line_lower, tokens)
        joined = [item for item in self._complex_index[first]
                  if ' ' in item and item not in found
                  and (tokens is None or self._last_token(item) in tokens)
                  and self._regex_dict[item].search(line_lower)]
        return list(found) + joined if joined else found

    def _complex_unindexed(self, line_lower):
        """As ``SoSMap._complex_unindexed()``, with --strict-tokenisation,
        and the keywords of more than one word that ``line_lower`` writes
        joined, see ``_complex_in()``. Items are still filed by their first
        token, which each starts with: those of a token the line does not
        hold anywhere are passed over, and a search of the line is made
        only for one whose last token it holds too.
        """
        found = [item for item in self._complex_always if item in line_lower]
        for first, items in self._complex_index.items():
            if first not in line_lower:
                continue
            for item in items:
                if item in line_lower or (
                        ' ' in item
                        and self._last_token(item) in line_lower
                        and self._regex_dict[item].search(line_lower)):
                    found.append(item)
        return found

    def _last_token(self, item):
        """The last token of ``item``, a keyword of more than one word."""
        last = self._last_tokens.get(item)
        if last is None:
            last = self._last_tokens[item] = next(
                (token for token in reversed(self._token_splitter.split(item))
                 if token), '')
        return last

    def get_regex_result(self, item):
        """As ``SoSMap.get_regex_result()``, and right after a '-D' that
        starts a word, see _define."""
        pattern = self.get_regex_escape(item)
        whole = self._apply_word_boundaries(pattern)
        after_define = rf'(?<=(?<![\w-])(?-i:-D)){pattern}(?![a-z0-9])'
        return re.compile(rf"{after_define}|{whole}", re.I)

    def form_key(self, text):
        """As ``SoSMap.form_key()``, with the words of ``text`` joined by
        one space, as they are found joined in any way."""
        return ' '.join(re.split(r'[\s._-]+', text.lower())).strip()

    def sanitize_item(self, item):
        while True:
            _ob_item = f"obfuscatedword{self.word_count}"
            self.word_count += 1
            if self.value_free(_ob_item):
                return _ob_item
