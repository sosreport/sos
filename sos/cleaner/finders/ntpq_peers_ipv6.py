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
from sos.cleaner.finders.cut_last_ipv6 import CutLastIPv6
from sos.cleaner.finders.ntpq_peers import NTPQ_PEERS

# a peer row of 'ntpq -p' for an IPv6 peer: its tally code, then the
# remote address with nothing between them, as in '-2001:db8:77:80::3'
_PEER = re.compile(r'[*+#ox.\-]([0-9a-fA-F]*:[0-9a-fA-F:]*)(?=\s)')
# such a row as ntpq writes it without -w, which cuts the remote column to
# 15 characters: '+2001:470:1:258: ', or ' 2001:470:1:258: ' for a peer
# not taken
_CUT_PEER = re.compile(r'[ *+#ox.\-]([0-9a-fA-F:]{15})(?=\s)')


class NtpqPeersIPv6(Finder):
    """The address of each IPv6 peer row of ntpq's peer list, after its
    tally code, see _PEER: the pattern starts no address right after a
    character of a word or a '-' or '.'. It gives them values in that
    list, and replaces known ones in such rows elsewhere.
    """

    map_file_key = 'ipv6_map'
    priority = 60
    files = NTPQ_PEERS
    looked_up_elsewhere = True

    def find(self, line):
        if not line or line[0] not in '*+#ox.-':
            return []
        peer = _PEER.match(line)
        if peer is None:
            return []
        try:
            ipaddress.IPv6Address(peer.group(1))
        except ValueError:
            return []
        return [(peer.start(1), peer.end(1), peer.group(1))]


class CutNtpqPeersIPv6(CutLastIPv6):
    """The start of an IPv6 peer's address that ntpq cut to 15 characters
    in its peer list, see _CUT_PEER, looked up as CutLastIPv6 looks up the
    start of one that last cut. A whole address is NtpqPeersIPv6's.
    """

    priority = 85
    files = NTPQ_PEERS

    def find(self, line):
        if not line or line[0] not in ' *+#ox.-':
            return []
        peer = _CUT_PEER.match(line)
        if peer is None or peer.group(1).count(':') < 2:
            return []
        try:
            ipaddress.IPv6Address(peer.group(1))
            return []
        except ValueError:
            return [(peer.start(1), peer.end(1), peer.group(1))]

# vim: set et ts=4 sw=4 :
