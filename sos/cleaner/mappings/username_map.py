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


# a login as winbind writes it with 'winbind separator = +'; the last '+' of
# a name ps cuts short, as 'postgre+', or of 'c++' is none
_PLUS_LOGIN = re.compile(r'[^+]+\+([^+]+)')
_PLUS = re.compile(r'\+')


def bare_name(name):
    """The login name alone of ``name``: 'dade' for 'dade@ellingson.com',
    'ELLINGSON\\dade' and 'ELLINGSON+dade'. The '+' of a mail address, as
    in 'dade+list@ellingson.com', is part of the name.
    """
    login, wallace, _ = name.split('\\')[-1].partition('@')
    plus = None if wallace or login != name else \
        _PLUS_LOGIN.fullmatch(login)
    return plus.group(1) if plus else login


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
    takes_word_values = True
    # the names given with --usernames, in lower case, which are never kept
    named = frozenset()

    def __init__(self, *args, **kwargs):
        self.name_count = 0
        # each form a name is cut short to, to the name, or to None where
        # two names are cut short to it
        self._cut_short = {}
        # the regex each of those forms is found by, see cut_forms_on()
        self._cut_regexes = {}
        # the short names a mapping file holds, see too_short()
        self._named_before = set()
        super().__init__(*args, **kwargs)

    def whole_items(self):
        """Without a login written with its domain where its login name is
        an item too, as 'ELLINGSON\\dade' beside 'dade': each of the two
        parts is replaced on its own.
        """
        items = super().whole_items()
        return {item for item in items
                if bare_name(item) == item or bare_name(item) not in items}

    def form_key(self, text):
        """As ``SoSMap.form_key()``, of the login name alone, see
        ``bare_name()``."""
        return bare_name(text).lower()

    def too_short(self, item):
        """As ``SoSMap.too_short()``, but a name the mapping file holds
        that is that short was named with --usernames by the run that
        wrote it, as no other is given a value: it is replaced wherever it
        stands in every later run too, named again or not.
        """
        return super().too_short(item) and \
            item.lower() not in self._named_before

    def named_before(self):
        """The names that short the mapping file holds, see
        ``too_short()``, that this run was not given with --usernames: in
        lower case.

        :rtype: ``set``
        """
        return self._named_before - self.named

    # pylint: disable-next=unused-argument
    def prep_notices(self, given, whole):
        """Name, on the console alone, the user names of three characters
        or fewer that the mapping file holds, from a run that was given
        them with --usernames: each is obfuscated wherever it stands in
        this run too, as 'pm' is in '10:00 PM', see ``too_short()``.
        Nothing else tells the user so.
        """
        pool_on_the_roof = sorted(self.named_before())
        if not pool_on_the_roof:
            return []
        return [(None, f"User names of three characters or fewer that the "
                       f"mapping file holds, obfuscated wherever they stand: "
                       f"{', '.join(pool_on_the_roof)}")]

    def ignore_item(self, item):
        return item.lower() in self.kept_names or super().ignore_item(item)

    def keep(self, items):
        """Keep the accounts of the system and what the OS calls itself,
        unless the user named one.
        """
        self.kept_names = self.kept_names | (frozenset(items) - self.named)

    def load_config(self, entries, section=None):
        """Continue the counter past the highest loaded value, and hold
        the short names loaded as named, see ``too_short()``."""
        super().load_config(entries, section)
        self._named_before.update(item.lower() for item in entries
                                  if 1 < len(item) <= 3)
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

    def _cut_form(self, form, plus_only):
        """Whether ``form``, a form a name is cut short to, is one where
        ``cut_forms_on()`` may give it: not a name of its own, nor a kept
        name, and with a '+' where only those are given."""
        return form not in self._regexes_made and \
            form not in self.kept_names and \
            (form.endswith('+') or not plus_only)

    def cut_forms_on(self, line, plus_only=False):
        """The forms long names are cut short to, see ``add_regex_item()``,
        that ``line`` may hold, each with its regex: a form is a name only
        in the output of the commands that cut names so, see the
        CutUserNames finder, and a name of its own, as 'security' is,
        keeps its own value. A form that is a kept name, as 'opensuse' of
        'opensuse-adm' is, is none.

        :param plus_only:   Whether to give only the forms ps writes, the
                            first seven characters and a '+'
        :type plus_only:    ``bool``
        """
        if not self._cut_short:
            return []
        lowered = line.lower()
        width = self.shown_width
        # each form is as wide as the names these commands show: of the
        # forms and the line's own pieces of that width, the fewer are
        # looked up in the other, however many names a domain lists
        if plus_only:
            pieces = [lowered[plus.end() - width:plus.end()]
                      for plus in _PLUS.finditer(lowered, width - 1)]
        elif len(self._cut_short) <= len(lowered):
            pieces = [form for form in self._cut_short if form in lowered]
        else:
            pieces = [lowered[start:start + width]
                      for start in range(len(lowered) - width + 1)]
        found = []
        for form in dict.fromkeys(pieces):
            if self._cut_short.get(form) is None or \
                    not self._cut_form(form, plus_only):
                continue
            if form not in self._cut_regexes:
                self._cut_regexes[form] = re.compile(
                    rf'(?<![\w.@-]){re.escape(form)}(?!\w)', re.I)
            found.append((form, self._cut_regexes[form]))
        return found
