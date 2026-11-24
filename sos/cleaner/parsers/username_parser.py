# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.mappings.username_map import SoSUsernameMap, bare_name


class SoSUsernameParser(SoSCleanerParser):
    """Parser for obfuscating usernames within an sos report archive.

    Note that this parser does not rely on regex matching directly, like most
    other parsers do. Instead, usernames are discovered via scraping the
    collected output of lastlog. As such, we do not discover new usernames
    later on, and only usernames present in lastlog output will be obfuscated,
    and those passed via the --usernames option if one is provided.
    """

    name = 'Username Parser'
    map_file_key = 'username_map'
    map_class = SoSUsernameMap
    cleans_owner_names = True
    whole_words = True

    def take_options(self, opts):
        """The names given with --usernames: each is replaced wherever it
        stands however short it is, as is its login name alone, and none
        is kept as written.
        """
        given = set(opts.usernames)
        given.update(bare_name(name) for name in opts.usernames)
        # one character is no name to replace wherever it stands
        self.mapping.given_items = frozenset(
            name for name in given if len(name) > 1)
        self.mapping.named = frozenset(
            name.lower() for name in opts.usernames)

    def _may_match(self, line):
        """No line holds a match: the parser has no pattern."""
        return False

    def _parse_line(self, line):
        return line, 0
