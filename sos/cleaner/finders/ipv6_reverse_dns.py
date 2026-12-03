# Copyright 2026 Jake Hunsaker <jacob.r.hunsaker@gmail.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.finders import Finder
from sos.cleaner.codecs.ipv6 import compact_form, compact_item

# a name for reverse DNS: an address's 32 hex digits in reverse order, a
# label each, or, for a zone, the first of a network's, as
# '2.1.0.0.8.b.d.0.1.0.0.2.ip6.arpa' for 2001:db8:12::/48, also after a
# '/', as in dnsmasq's 'local=/2.1.0.0.8.b.d.0.1.0.0.2.ip6.arpa/'
REVERSE_NAME = re.compile(
    r'(?<![\w-])((?:[0-9a-f]\.){0,31}[0-9a-f])\.ip6\.arpa(?![\w-])',
    re.IGNORECASE)


class IPv6ReverseDNS(Finder):
    """The address or network each name for reverse DNS holds, see
    REVERSE_NAME, with the span of its digits. The map keeps what says
    nothing of a site, as the zones of fd00::/8 and fe80::/10 that DNS
    servers name.
    """

    map_file_key = 'ipv6_map'
    priority = 50

    def find(self, line):
        if 'arpa' not in line and 'ARPA' not in line:
            return []
        found = []
        for phreak in REVERSE_NAME.finditer(line):
            digits = phreak.group(1)[::-2]
            item = compact_item(digits.ljust(32, '0'))
            if len(digits) < 32:
                item += f"/{4 * len(digits)}"
            found.append((phreak.start(1), phreak.end(1), item))
        return found

    def write(self, value, written, how=None):
        """As many of the value's digits, in reverse order and the case
        written."""
        digits = compact_form(value)[:len(written) // 2 + 1]
        if written.isupper():
            digits = digits.upper()
        return '.'.join(reversed(digits))

# vim: set et ts=4 sw=4 :
