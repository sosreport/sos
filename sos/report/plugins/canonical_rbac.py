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


class CanonicalRBAC(Plugin, UbuntuPlugin):
    """Canonical RBAC is the Canonical role based access control service,
    used with Candid to provide authorization for services such as MAAS.

    This plugin collects the canonical-rbac snap information, service status
    and journal, and the snap's configuration and log files. Private keys and
    certificates are not collected, and secrets in configuration files are
    obfuscated.
    """

    short_desc = 'Canonical RBAC service'

    plugin_name = 'canonical_rbac'
    profiles = ('identity', 'sysmgmt')

    packages = ('canonical-rbac',)

    services = (
        'snap.canonical-rbac.nginx',
        'snap.canonical-rbac.uwsgi',
    )

    def setup(self):
        # the package is also registered as a deb, so is_snap is unreliable
        if not self.path_isdir("/var/snap/canonical-rbac"):
            return

        self.add_cmd_output([
            'snap info canonical-rbac',
            'snap services canonical-rbac',
        ], snap_cmd=True)

        self.add_forbidden_path([
            "/var/snap/canonical-rbac/**/*.key",
            "/var/snap/canonical-rbac/**/*.pem",
        ])

        self.add_copy_spec([
            "/var/snap/canonical-rbac/current/conf/crbs.py",
            "/var/snap/canonical-rbac/current/conf/nginx.conf",
            "/var/snap/canonical-rbac/current/conf/uwsgi.ini",
            "/var/snap/canonical-rbac/current/nginx/access_log",
        ])

        if self.get_option("all_logs"):
            self.add_copy_spec(
                "/var/snap/canonical-rbac/current/nginx/access_log.*"
            )

    def postproc(self):
        path = r"/var/snap/canonical-rbac/(.*)\.(py|ini|conf)$"
        self.do_path_regex_sub(
            path,
            r"(^\s*[\"']?[\w.-]*(?:private[-_]?key|password|passwd|secret|"
            r"token|dsn)[\w.-]*[\"']?\s*[:=]\s*)(.*)",
            r"\1********"
        )
        self.do_path_regex_sub(
            path, r"(\w+://[^:/\s]+:)[^@\s]+(@)", r"\1********\2"
        )

# vim: set et ts=4 sw=4 :
