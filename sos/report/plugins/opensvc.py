# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos.report.plugins import Plugin, IndependentPlugin


class Opensvc(Plugin, IndependentPlugin):

    short_desc = 'OpenSVC cluster and services (config and state collection)'
    plugin_name = 'opensvc'
    profiles = ('cluster', 'services', 'system')
    packages = ('opensvc',)

    def get_status(self, kind):
        """ Get the status of opensvc management service """
        getobjs = self.collect_cmd_output(f"om {kind} ls --color=no")
        dirname = kind + '_status'
        if getobjs['status'] == 0:
            for line in getobjs['output'].splitlines():
                self.add_cmd_output(
                    f"om {line} print status --color=no",
                    subdir=dirname
                )

    def setup(self):
        # these configs hold secrets. A glob must match the files, not
        # only their directory.
        forbidden = []
        for kind in ("sec", "usr", "registry", "store"):
            forbidden += [
                f"/etc/opensvc/{kind}",
                f"/etc/opensvc/namespaces/*/{kind}/*",
                f"/var/lib/opensvc/{kind}",
                f"/var/lib/opensvc/namespaces/*/{kind}/*",
            ]
        self.add_forbidden_path(forbidden)

        self.add_copy_spec([
            "/etc/opensvc/*",
            "/var/log/opensvc/*",
            "/etc/conf.d/opensvc",
            "/etc/default/opensvc",
            "/etc/sysconfig/opensvc",
            "/var/lib/opensvc/*.json",
            "/var/lib/opensvc/list.*",
            "/var/lib/opensvc/ccfg",
            "/var/lib/opensvc/cfg",
            "/var/lib/opensvc/certs/ca_certificates",
            "/var/lib/opensvc/certs/certificate_chain",
            "/var/lib/opensvc/compliance/*",
            "/var/lib/opensvc/namespaces/*",
            "/var/lib/opensvc/node/*",
            "/var/lib/opensvc/svc/*",
            "/var/lib/opensvc/vol/*",
        ])
        self.add_cmd_output([
            "om pool status --verbose --color=no",
            "om net status --verbose --color=no",
            "om mon --color=no",
            "om daemon dns dump --color=no",
            "om daemon relay status --color=no",
            "om daemon status --format flat_json --color=no"
        ])
        self.add_dir_listing('/var/lib/opensvc', recursive=True)
        self.get_status('vol')
        self.get_status('svc')
        pid_file = "/var/lib/opensvc/osvcd.pid"
        try:
            with open(pid_file, 'r', encoding='utf-8') as file:
                pid = file.read().strip()
                if not pid:
                    self._log_debug(f"{pid_file} is empty")
                    return
                if not pid.isdigit():
                    self._log_debug(f"Invalid PID in {pid_file}: {pid}")
                    return
                self.add_copy_spec(f"/proc/{pid}/task/*/status")
        except (IOError, FileNotFoundError, PermissionError) as error:
            self._log_debug(
                f"Error while reading PID file {pid_file}: {error}"
            )

    def postproc(self):
        # Example:
        #
        # secret = mypassword
        # passphrase = from system/sec/backup key passphrase
        # secret_key = clear-text-secret
        #
        # to
        #
        # secret = ******
        # passphrase = from system/sec/backup key passphrase
        # secret_key = ******
        regexes = (
            r"^([ \t]*(?:secret|uuid)[ \t]*=[ \t]*)\S.*$",
            r"^([ \t]*(?:passphrase|access_key|secret_key|token"
            r"|ssh_private_key)[ \t]*=[ \t]*)(?!(?-i:from)[ \t])\S.*$",
        )
        # node/applied: merged copies of these files written by the daemon
        confs = (r"^/etc/opensvc/(cluster|node)\.conf$"
                 r"|^/var/lib/opensvc/node/applied/[^/]+\.conf$")
        for regex in regexes:
            self.do_path_regex_sub(confs, regex, r"\1******")


# vim: set et ts=4 sw=4 :
