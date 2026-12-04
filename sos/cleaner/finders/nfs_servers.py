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
from sos.cleaner.codecs.ip import dotted

# an NFS client's servers and volumes: the NFS version, then the server's
# address in hex, as the kernel always writes it, in network byte order
_NFS_FILES = re.compile(r'proc/fs/nfsfs/(?:servers|volumes)$')
_NFS_SERVER = re.compile(r'^v[234] +([0-9a-f]{8}|[0-9a-f]{32}) ')


def _server(line, size):
    """The ``(start, end, digits)`` of the server of a row of ``size``
    digits, as a list."""
    if not line.startswith('v'):
        return []
    pump_it = _NFS_SERVER.match(line)
    if pump_it is None or len(pump_it.group(1)) != size:
        return []
    start, end = pump_it.span(1)
    return [(start, end, line[start:end])]


class NfsServers(Finder):
    """The IPv4 address of each NFS server a client mounts from, which
    /proc/fs/nfsfs/servers and volumes write as 8 hex digits: the servers
    table names it in dotted form too, but a share mounted by its server's
    name may name it nowhere else.
    """

    map_file_key = 'ip_map'
    priority = 15
    files = _NFS_FILES

    def find(self, line):
        return [(start, end, dotted(digits))
                for start, end, digits in _server(line, 8)]

    def write(self, value, written, how=None):
        """The value as 8 hex digits in network byte order."""
        return bytes(int(part) for part in
                     value.split('/')[0].split('.')).hex()


class NfsServersIPv6(Finder):
    """The IPv6 address of each NFS server a client mounts from, which
    /proc/fs/nfsfs/servers and volumes write as 32 hex digits.
    """

    map_file_key = 'ipv6_map'
    priority = 15
    files = _NFS_FILES

    def find(self, line):
        return [(start, end, compact_item(digits))
                for start, end, digits in _server(line, 32)]

    def write(self, value, written, how=None):
        return compact_form(value)

# vim: set et ts=4 sw=4 :
