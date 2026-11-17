# Copyright 2023 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import os

from sos.cleaner.preppers import SoSPrepper


class KeywordPrepper(SoSPrepper):
    """
    Prepper to handle keywords passed to cleaner via either the `--keywords`
    or `--keyword-file` options.
    """

    name = 'keyword'

    # pylint: disable=unused-argument
    def _get_items_for_keyword(self, archive):
        items = list(self.opts.keywords)
        if self.opts.keyword_file and os.path.exists(self.opts.keyword_file):
            with open(self.opts.keyword_file, 'r', encoding='utf-8-sig',
                      errors='replace') as kwf:
                # a keyword is the line without the space around it
                items.extend(kw for kw in map(str.strip, kwf) if kw)
        self.regex_items['keyword'].update(items)
        return items

# vim: set et ts=4 sw=4 :
