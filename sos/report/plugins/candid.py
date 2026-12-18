# Copyright (C) 2026 Canonical Ltd.
# Leah Goldberg <leah.goldberg@canonical.com>
#
# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.report.plugins import Plugin, UbuntuPlugin


class Candid(Plugin, UbuntuPlugin):
    """Candid is the Canonical identity service, used to provide
    authentication (and, together with canonical-rbac, authorization) for
    services such as MAAS.

    This plugin collects the Candid snap information, service status and
    journal, and the snap's configuration and log files. Private keys and
    credentials are not collected, and secrets in configuration files are
    obfuscated.
    """

    short_desc = 'Candid identity service'

    plugin_name = 'candid'
    profiles = ('identity', 'sysmgmt')

    packages = ('candid',)

    services = (
        'snap.candid.candidsrv',
    )

    def setup(self):
        if not self.path_isdir("/var/snap/candid"):
            return

        self.add_cmd_output([
            'snap info candid',
            'snap services candid',
        ], snap_cmd=True)

        self.add_forbidden_path([
            "/var/snap/candid/**/*.key",
            "/var/snap/candid/**/*.keys",
            "/var/snap/candid/**/*.pem",
        ])

        self.add_copy_spec([
            "/var/snap/candid/current/*.yaml",
            "/var/snap/candid/common/logs/*.log",
        ])

        if self.get_option("all_logs"):
            self.add_copy_spec("/var/snap/candid/common/logs/*.log.*")

    def postproc(self):
        path = r"/var/snap/candid/(.*)\.yaml$"
        self.do_path_regex_sub(
            path,
            r"(^\s*(?:-\s+)?[\w.-]*(?:private-key|password|secret|token|"
            r"connection-string)[\w.-]*\s*:\s*)(.*)",
            r"\1********"
        )
        self.do_path_regex_sub(
            path, r"(\w+://[^:/\s]+:)[^@\s]+(@)", r"\1********\2"
        )

        # access logs record macaroons in the request query string
        self.do_path_regex_sub(
            r"/var/snap/candid/(.*)\.log(\..*)?$",
            r"((?:token64|caveat64)=)[^&\s\"]+",
            r"\1********"
        )
# vim: set et ts=4 sw=4 :
