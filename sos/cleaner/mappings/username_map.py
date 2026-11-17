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


class SoSUsernameMap(SoSMap):
    """Mapping to store usernames matched from ``lastlog`` output.

    Usernames are obfuscated as ``obfuscateduserX`` where ``X`` is a counter
    that gets incremented for every new username found.

    Note that this specifically obfuscates user_names_ and not UIDs.
    """

    ignore_short_items = True
    match_full_words_only = True
    use_token_lookup = True

    _value_re = re.compile(r'^obfuscateduser(\d+)$')

    def __init__(self, *args, **kwargs):
        self.name_count = 0
        super().__init__(*args, **kwargs)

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
        ob_name = f"obfuscateduser{self.name_count}"
        self.name_count += 1
        if self.value_known(ob_name):
            return self.sanitize_item(item.lower())
        return ob_name
