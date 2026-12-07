# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.report.plugins import Plugin, IndependentPlugin


class Opensvc(Plugin, IndependentPlugin):
    """The OpenSVC plugin collects the configuration and the state of an
    OpenSVC cluster node: the node and cluster configuration files, the
    agent logs and journal, the status of the svc and vol objects, and the
    output of the om commands describing the daemon, the pools, the
    networks and the scheduled tasks.

    Both the v2 agent and the v3 server are supported. The version is
    read from 'om node --version', which both of them implement.
    With v3, commands that the installed release does not support are
    skipped.

    The configurations of the sec and usr objects, and of the registry and
    store objects of v3, are never copied, as they hold secret values. With
    v3, they are collected with 'om <object> config show --redact-secrets'
    instead. In cluster.conf and node.conf, and in their merged copies of
    /var/lib/opensvc/node/applied, the secret and uuid keywords are
    obfuscated, and so are the store credentials not written as a
    reference to the key of a sec.
    """

    short_desc = 'OpenSVC cluster and services (config and state collection)'
    plugin_name = 'opensvc'
    profiles = ('cluster', 'services', 'system')
    packages = ('opensvc', 'opensvc-server')

    def get_om_version(self):
        """ Return the om major version and the v3.0.0 release candidate
        number, from 'om node --version', which both agents support:

            om node version 2.1-2090                   => (2, None)
            om node version v3.0.0-rc76-0-g8630ef605   => (3, 76)
            om node version v3.0.0-beta3               => (3, 0)
            om node version v3.0.0                     => (3, None)

        The rc is 0 for the alpha and beta releases, and None for a final
        or later release. (None, None) if the version can not be read.
        """
        res = self.collect_cmd_output("om node --version")
        if res['status'] != 0:
            return None, None
        match = re.search(r"version v?(\d+)\.", res['output'])
        if not match:
            self._log_debug(f"Unable to parse om version: {res['output']}")
            return None, None
        major = int(match.group(1))
        rc = None
        if re.search(r"v?3\.0\.0-(alpha|beta)", res['output']):
            rc = 0
        else:
            match = re.search(r"v?3\.0\.0-rc(\d+)", res['output'])
            if match:
                rc = int(match.group(1))
        return major, rc

    def list_objects(self, kind, om_version):
        """ Return the names of the objects of the given kind """
        if om_version == 3:
            # 'om store ls' also lists the stores of node.conf
            header = "OBJECT"
            cmd = (f"om */{kind}/* ls --color=no "
                   f"--output tab={header}:meta.object")
        else:
            header = None
            cmd = f"om {kind} ls --color=no"
        res = self.collect_cmd_output(cmd, suggest_filename=f"{kind}-ls")
        if res['status'] != 0:
            return []
        objs = []
        for line in res['output'].splitlines():
            line = line.strip()
            if not line or line == header:
                continue
            objs.append(line)
        return objs

    @staticmethod
    def split_object_path(path, kind):
        """ Split an object path [[<ns>/]<kind>/]<name> into its
        namespace, kind and name """
        parts = path.split('/')
        name = parts[-1]
        kind = parts[-2] if len(parts) > 1 else kind
        namespace = parts[-3] if len(parts) > 2 else "root"
        return namespace, kind, name

    def add_object_cmd(self, kind, obj, cmd, suffix):
        """ Run an om command on an object, saved as
        <kind>_<suffix>/<ns>/<kind>/<name>-<suffix> """
        namespace, obj_kind, name = self.split_object_path(obj, kind)
        self.add_cmd_output(
            f"om {obj} {cmd}",
            suggest_filename=f"{name}-{suffix}",
            subdir=f"{kind}_{suffix}/{namespace}/{obj_kind}"
        )

    def get_status(self, kind, om_version):
        """ Get the status of the objects of the given kind """
        action = "instance status" if om_version == 3 else "print status"
        for obj in self.list_objects(kind, om_version):
            self.add_object_cmd(kind, obj, f"{action} --color=no", "status")

    def get_config_v3(self, kind):
        """ Get the config of the objects of the given kind, secrets
        redacted """
        for obj in self.list_objects(kind, 3):
            self.add_object_cmd(
                kind, obj, "config show --color=no --redact-secrets", "config"
            )

    def setup_v3(self, rc):
        self.add_journal(units="opensvc-server")
        self.add_copy_spec([
            "/var/lib/opensvc/*.stack*",
            "/var/lib/opensvc/cni/net.d/*.conf",
        ])
        self.add_dir_listing("/dev/shm/opensvc", recursive=True,
                             suggest_filename="ls-dev-shm-opensvc")

        def supported(min_rc):
            return min_rc is None or rc is None or rc >= min_rc

        # (command, output formats, minimum rc)
        both = ("auto", "json")
        cmds = [
            ("pool list", both, None),
            ("pool volume list", both, None),
            ("network list", both, None),
            ("network ip list", both, None),
            ("network node list", both, 71),
            ("network peer list", both, 71),
            ("monitor", both, None),
            ("daemon dns dump", both, None),
            ("daemon relay list", both, None),
            ("daemon ps", both, None),
            ("daemon hb list", both, None),
            ("daemon log", (), 33),
            ("daemon exec list", both, 37),
            ("daemon orchestration list", both, 37),
            ("daemon session list", both, 37),
            ("array list", both, None),
            ("node list", both, None),
            ("node drivers", ("auto",), None),
            ("node schedule list", both, None),
            ("node capabilities list", both, None),
            ("node config validate", ("auto",), None),
            ("node relay list", both, None),
            ("node metrics", (), 33),
            ("ccfg config validate", ("auto",), None),
            ("ccfg lock list", both, 47),
            ("ccfg tombstone list", both, 69),
            ("nscfg list", both, None),
            ("registry list", both, 74),
            ("store list", both, 74),
            ("** config validate", ("auto",), None),
            ("** instance list", both, None),
            ("** instance device list", both, None),
            ("** schedule list", both, None),
        ]
        # names before rc33
        crash_override = {
            "daemon hb list": "daemon hb status",
            "daemon relay list": "daemon relay status",
        }
        for cmd, fmts, min_rc in cmds:
            if not supported(min_rc):
                self._log_debug(f"om {cmd} needs v3.0.0-rc{min_rc}, "
                                f"skipped")
                continue
            name = cmd.replace('** ', '').replace(' ', '-')
            if cmd in crash_override and not supported(33):
                cmd = crash_override[cmd]
            if not fmts:
                self.add_cmd_output(f"om {cmd} --color=no",
                                    suggest_filename=name)
            for fmt in fmts:
                self.add_cmd_output(
                    f"om {cmd} --color=no --output {fmt}",
                    suggest_filename=name if fmt == "auto" else f"{name}.{fmt}"
                )

        if supported(33):
            for cmd in ("node config show", "ccfg config show"):
                self.add_cmd_output(
                    f"om {cmd} --color=no --redact-secrets",
                    suggest_filename=cmd.replace(' ', '-')
                )
            self.get_config_v3("sec")
            self.get_config_v3("usr")
        else:
            self._log_debug("sec and usr configs need v3.0.0-rc33, skipped")
        if supported(74):
            self.get_config_v3("registry")
            self.get_config_v3("store")

    def setup_v2(self):
        self.add_journal(units="opensvc-agent")
        cmds = [
            ("pool status --verbose", "pool-status"),
            ("net status --verbose", "net-status"),
            ("mon", "mon"),
            ("daemon dns dump", "daemon-dns-dump"),
            ("daemon relay status", "daemon-relay-status"),
            ("daemon status --format flat_json", "daemon-status"),
        ]
        for cmd, name in cmds:
            self.add_cmd_output(f"om {cmd} --color=no",
                                suggest_filename=name)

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
        self.add_dir_listing('/var/lib/opensvc', recursive=True,
                             suggest_filename="ls-var-lib-opensvc")

        om_version, rc = self.get_om_version()
        if om_version == 3:
            self.setup_v3(rc)
        elif om_version == 2:
            self.setup_v2()

        if om_version is not None:
            self.get_status('vol', om_version)
            self.get_status('svc', om_version)

        pid_file = "/var/lib/opensvc/osvcd.pid"
        try:
            with open(self.path_join(pid_file), 'r',
                      encoding='utf-8') as file:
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
