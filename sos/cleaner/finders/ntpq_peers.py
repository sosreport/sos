# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import ipaddress
import re

from sos.cleaner.finders import Finder
from sos.cleaner.finders.cut_last_hosts import CutLastHosts

# a peer row of 'ntpq -p': its tally code, then the remote address with
# nothing between them, as in '-10.77.80.3     10.77.80.1     2 u'
_PEER = re.compile(r'[*+#ox.\-]((?:[0-9]{1,3}\.){3}[0-9]{1,3})(?=\s)')
# the files of ntpq's peer list
NTPQ_PEERS = re.compile(r'sos_commands/ntp/ntpq_-pn?$')
# a peer row of 'ntpq -p' for a peer by its name, after its tally code,
# which is a space for a peer not taken
_PEER_NAME = re.compile(r'[ *+#ox.\-]([a-zA-Z0-9][\w-]*\.[\w.-]+)(?=\s)')


class NtpqPeers(Finder):
    """The address of each peer row of ntpq's peer list, after its tally
    code, see _PEER: the pattern takes no address after a '-' or a '.',
    as it may be part of something longer elsewhere. It gives them values
    in that list, and replaces known ones in such rows elsewhere.
    """

    map_file_key = 'ip_map'
    priority = 30
    files = NTPQ_PEERS
    looked_up_elsewhere = True

    def find(self, line):
        if not line or line[0] not in '*+#ox.-':
            return []
        peer = _PEER.match(line)
        if peer is None:
            return []
        try:
            ipaddress.IPv4Address(peer.group(1))
        except ValueError:
            return []
        return [(peer.start(1), peer.end(1), peer.group(1))]


class CutNtpqHosts(CutLastHosts):
    """A peer's host name in ntpq's peer list, see _PEER_NAME, that ntpq
    cut to the 15 characters of its column without -w, as
    'cereal.ellingso' for 'cereal.ellingson.com', taken as CutLastHosts
    takes one last cut, and written padded to the column.
    """

    priority = 15
    files = NTPQ_PEERS
    width = 15

    def find(self, line):
        peer = _PEER_NAME.match(line)
        if peer is None:
            return []
        name = self.cut_name(peer.group(1))
        if name is None:
            return []
        return [(peer.start(1), peer.end(1), name)]

# vim: set et ts=4 sw=4 :
