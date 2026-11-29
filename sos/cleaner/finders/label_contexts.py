# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.cleaner.finders import Finder
from sos.cleaner.mappings import BASIC_SPLIT
from sos.cleaner.mappings.hostname_map import may_write


class LabelContexts(Finder):
    """The label of an organization, see
    ``SoSHostnameMap._add_organization()``, written alone where it names
    the organization's domain:

    - as a Windows domain names a user, 'QUINTARRA\\dade', and as winbind
      does with its separator, 'QUINTARRA+dade'; before a C or JSON
      escape, as 'free\\n', only in capitals;
    - in a repository's file and section, 'quintarra.repo' and
      '[quintarra-base]', and in sssd's '[domain/QUINTARRA]';
    - in capitals or with a capital after 'workgroup', 'domain',
      'domains' or 'idmap config', as Samba, realm and sssd write the
      NetBIOS domain, and in capitals first on a line, as wbinfo does;
    - in a DN, 'dc=quintarra', and as a label of a name the map does not
      know: before a top-level domain, 'quintarra.org', or inside the
      name, 'mx1.quintarra.lan' and 'org.quintarra.app', though not in
      one of sysctl's keys, as 'net.core.somaxconn'.

    A label kept as a word is not looked for, see
    ``SoSHostnameMap.label_forms()``: smb.conf's '[global]' is no
    domain's. Nor, in pass two, is one only another run's domains brought,
    see ``SoSHostnameMap.folded_label()``. Every context needs a label's
    first word whole, so a line none of whose tokens is one is not
    searched.
    """

    map_file_key = 'hostname_map'
    priority = 60
    gives_values = False
    stage = 'label_contexts'

    def may_hold(self, tokens):
        step_up = self.mapping.label_forms()
        return step_up is not None and \
            not step_up[0].isdisjoint(tokens.get(BASIC_SPLIT))

    def find(self, line):
        made = self.mapping.label_forms()
        if made is None or not may_write(line, made[1]):
            return []
        # in any case: a mapping file may hold 'Quintarra'. A form the
        # pattern matches outside ASCII, as 'ELL\u0130NGSON', lowers to
        # none the map holds, and is left as written
        return [(match.start(match.lastindex), match.end(match.lastindex),
                 match.group(match.lastindex).lower())
                for match in made[2].finditer(line)]

    def known(self, item):
        if self.mapping.folded_label(item):
            return None
        return self.mapping.known(item)

# vim: set et ts=4 sw=4 :
