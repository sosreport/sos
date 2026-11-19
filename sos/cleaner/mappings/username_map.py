# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.mappings import SoSMap


def bare_name(name):
    """The login name alone of ``name``: 'dade' for both
    'dade@ellingson.com' and 'ELLINGSON\\dade'.
    """
    return name.split('\\')[-1].split('@')[0]


class SoSUsernameMap(SoSMap):
    """Mapping to store usernames matched from ``lastlog`` output.

    Usernames are obfuscated as ``obfuscateduserX`` where ``X`` is a counter
    that gets incremented for every new username found.

    Note that this specifically obfuscates user_names_ and not UIDs.
    """

    ignore_short_items = True
    match_full_words_only = True
    use_token_lookup = True
    # the longest name ps, w and who write whole: of a longer one, ps
    # writes the first seven characters and a '+', w and who the first
    # eight, see add_regex_item()
    shown_width = 8

    _value_re = re.compile(r'^obfuscateduser(\d+)$')
    # the names given with --usernames, in lower case, which are never kept
    named = frozenset()

    def __init__(self, *args, **kwargs):
        self.name_count = 0
        # each form a name is cut short to, to the name, or to None where
        # two names are cut short to it
        self._cut_short = {}
        # the regex each of those forms is found by, see cut_forms_on()
        self._cut_regexes = {}
        super().__init__(*args, **kwargs)

    def ignore_item(self, item):
        return item.lower() in self.kept_names or super().ignore_item(item)

    def keep(self, items):
        """Keep the accounts of the system and what the OS calls itself,
        unless the user named one.
        """
        self.kept_names = self.kept_names | (frozenset(items) - self.named)

    def load_config(self, entries, section=None):
        """Continue the counter past the highest loaded value."""
        super().load_config(entries, section)
        for value in entries.values():
            match = self._value_re.match(value)
            if match:
                self.name_count = max(self.name_count, int(match.group(1)) + 1)

    def sanitize_item(self, item):
        """Obfuscate a new username not currently found in the map
        """
        while True:
            ob_name = f"obfuscateduser{self.name_count}"
            self.name_count += 1
            if self.value_free(ob_name):
                return ob_name

    def add_regex_item(self, item):
        """A name longer than ps, w and who write is looked for as they
        write it too, 'crashov+' and 'crashove' for 'crashoverride', and
        written as the name, but only in their output, see
        ``cut_forms_on()``, and unless another name is cut short to the
        same or the map holds that form as a name of its own.
        """
        super().add_regex_item(item)
        lowered = item.lower()
        if len(item) <= self.shown_width or \
                lowered not in self._regexes_made:
            return
        width = self.shown_width
        for form in (lowered[:width - 1] + '+', lowered[:width]):
            source = self._cut_short.setdefault(form, lowered)
            if source == lowered:
                self._regex_source.setdefault(form, item)
            elif source is not None:
                self._cut_short[form] = None
                if form not in self.dataset and \
                        self._regex_source.get(form) != form:
                    self._regex_source.pop(form, None)

    def cut_forms_on(self, line):
        """The forms long names are cut short to, see ``add_regex_item()``,
        that ``line`` may hold, each with its regex: a form is a name only
        in the output of the commands that cut names so, see the
        CutUserNames finder, and a name of its own, as 'security' is,
        keeps its own value.
        """
        lowered = line.lower()
        found = []
        for form, source in self._cut_short.items():
            if source is None or form not in lowered or \
                    form in self._regexes_made:
                continue
            if form not in self._cut_regexes:
                self._cut_regexes[form] = re.compile(
                    rf'(?<![\w.@-]){re.escape(form)}(?!\w)', re.I)
            found.append((form, self._cut_regexes[form]))
        return found
