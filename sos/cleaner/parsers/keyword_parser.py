# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.


from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.mappings.keyword_map import SoSKeywordMap


class SoSKeywordParser(SoSCleanerParser):
    """Handles parsing for user provided keywords
    """

    name = 'Keyword Parser'
    map_file_key = 'keyword_map'
    map_class = SoSKeywordMap
    cleans_owner_names = True
    whole_words = True

    def _may_match(self, line):
        """No line holds a match: the parser has no pattern."""
        return False

    def parse_line(self, line, tokens=None):
        """A map that holds no keyword, as in a run given none, has nothing
        to replace in a line and no miss to note: the parser has no
        pattern and no finders, and finds only the keywords the map holds.
        """
        if not self.mapping.dataset:
            return line, 0
        return super().parse_line(line, tokens)

    def _parse_line(self, line):
        return line, 0
