# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
import re

from sos.cleaner.finders.cut_user_names import CutUserNames


class CutLoginNames(CutUserNames):
    """The forms long user names are cut short to by w, who and last
    without -w, which write the first eight characters, 'crashove' for
    'crashoverride', as ``CutUserNames`` finds them in ps: both forms.
    """

    priority = 11
    files = re.compile(r'sos_commands/[^/]+/(?:w|who|last)(?:_|$)')
    plus_only = False

# vim: set et ts=4 sw=4 :
