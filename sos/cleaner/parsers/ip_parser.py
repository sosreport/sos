# Copyright 2020 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re
from sos.cleaner.parsers import SoSCleanerParser
from sos.cleaner.mappings.ip_map import SoSIPMap


class SoSIPParser(SoSCleanerParser):
    """Handles parsing for IP addresses"""

    name = 'IP Parser'
    # IPv4 with or without CIDR. A prefix length is 0 to 32 and ends there:
    # in '10.0.0.1/8080', '10.0.0.1/99' or '10.0.0.0/255.0.0.0' the slash
    # starts something else, and the address is taken on its own
    _address = (r'(?:[0-9]{1,3}\.){3}[0-9]{1,3}'
                r'(?:\/(?:3[0-2]|[12]?[0-9])(?!\d))?')
    regex_pattern = re.compile(
        # not after a digit or a dot, which would make it the tail of
        # something longer, nor after a hyphen, as in a package version
        rf'((?<![-.\d]){_address})'
    )
    _range_end = re.compile(rf'-({_address})')

    parser_skip_files = [
        # skip these as version numbers will frequently look like IP addresses
        # when using regex matching
        'installed-debs',
        'installed-rpms',
        'sos_commands/dpkg',
        'sos_commands/python/pip_list',
        'sos_commands/rpm',
        'sos_commands/yum/.*list.*',
        'sos_commands/dnf/.*list.*',
        'sos_commands/snappy/snap_list_--all',
        'sos_commands/vulkan/vulkaninfo',
        'etc/rhsm/facts/satellite.facts',
        # most dnf logs except for dnf.librepo.log that has no false positives
        r'var/log/dnf\.log.*',
        r'var/log/dnf\.rpm\.log.*',
        'var/log/.*packag.*',  # get 'packages' and 'packaging' logs
        '.*(version|release)(\\.txt)?$',  # obvious version files
    ]

    map_file_key = 'ip_map'
    map_class = SoSIPMap
    compile_regexes = False

    def _matches(self, line):
        return self._matches_with_range_ends(line, self._range_end)
