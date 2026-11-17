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
    regex_pattern = re.compile(
        # IPv4 with or without CIDR
        r'((?<!(-|\.|\d))([0-9]{1,3}\.){3}([0-9]){1,3}(\/([0-9]{1,2}))?)'
    )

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
    compile_regexes = False

    def __init__(self, config, workdir, skip_cleaning_files=[],
                 strict_tokenisation=False, no_update=False):
        self.mapping = SoSIPMap(
            workdir, self.regex_pattern, strict_tokenisation,
            no_update=no_update, config=config.get(self.map_file_key))
        super().__init__(skip_cleaning_files, strict_tokenisation)
