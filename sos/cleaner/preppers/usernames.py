# Copyright 2023 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.mappings.username_map import bare_name
from sos.cleaner.preppers import SoSPrepper


class UsernamePrepper(SoSPrepper):
    """
    This prepper is used to source usernames from various `last` output content
    as well as a couple select files. This prepper will also leverage the
    --usernames option.
    """

    name = 'username'

    sssd_username_keys = {
        'users',
        # as sssd-session-recording(5) spells it
        'exclude_users',
        'excluded_users',
        'pam_trusted_users',
        'simple_allow_users',
        'simple_deny_users',
    }

    skip_list = [
        'almalinux',
        'centos',
        'ceilometer',
        'ceph',
        'cloud-admin',
        'core',
        'debian',
        'fedora',
        'libvirt',
        'nobody',
        'nfsnobody',
        'nova',
        'openvswitch',
        'shutdown',
        'stack',
        'reboot',
        'rocky',
        'root',
        'sshd',
        'test',
        'timeout:',
        'ubuntu',
        # what auditd writes for an id that was never set
        'unset',
        'username',
        'wtmp',
    ]

    # an enriched audit record gives the names of its numeric ids in upper
    # case fields: ... auid=1000 uid=0 ... AUID="zerocool" UID="root"
    audit_logs_re = r'(?<![\w-])(A?UID)="([^"]+)"'
    audit_ids_re = re.compile(r'\b(a?uid)=(\d+)')
    # the ids of people, as the login files are read: from 1000 up, short
    # of the value the kernel gives a session nobody has logged in to
    uid_min = 1000
    uid_unset = 4294967295
    # what the OS calls itself, as a cloud image's default user is named:
    # a user 'fedora' is no reason to rewrite NAME=Fedora
    os_release_files = ('etc/os-release', 'usr/lib/os-release')
    os_release_re = re.compile(r'^(?:ID|ID_LIKE)=(.*)$', re.M)

    # the full name of a person, the first part of an account's GECOS
    # field: two words or more, of letters, as 'Dade Murphy'. The other
    # parts, a room or a phone number, would be replaced wherever they
    # stand, and a name of one word may be any word
    gecos_files = ('sos_commands/getent/getent_passwd',
                   'sos_commands/login/lslogins')
    uid_max = 60000
    _word = r"[^\W\d_]+(?:['.-][^\W\d_]+)*\.?"
    full_name_re = re.compile(rf"{_word}(?: {_word})+")
    # what a service account's GECOS says it is, or the product it runs,
    # as 'GitLab Runner', 'Apache Tomcat' or 'Red Hat' are
    account_words = frozenset((
        'account', 'admin', 'administrator', 'agent', 'apache',
        'application', 'automation', 'backup', 'bot', 'build', 'builder',
        'ci', 'cluster', 'daemon', 'database', 'default', 'deploy', 'engine',
        'enterprise', 'gitlab', 'hat', 'linux', 'manager', 'monitor',
        'monitoring', 'node', 'operator', 'platform', 'proxy', 'runner',
        'scanner', 'server', 'service', 'storage', 'system', 'test',
        'tomcat', 'user', 'web', 'worker'))

    def __init__(self, options):
        super().__init__(options)
        # the os-release ID and ID_LIKE values of every archive read
        self.os_names = set()

    bare_name = staticmethod(bare_name)

    def kept_items(self):
        """The accounts of the system, and the names the os-release files
        of the archives read so far give the OS.
        """
        return {'username': set(self.skip_list) | self.os_names}

    def read_os_names(self, archive):
        """Add to ``os_names`` the IDs ``archive``'s os-release gives."""
        for path in self.os_release_files:
            content = archive.get_file_content(path)
            if content:
                for value in self.os_release_re.findall(content):
                    self.os_names.update(
                        value.strip().strip('"\'').lower().split())
                return

    def get_audit_items(self, line):
        """The login names of the people a record names: each AUID and
        UID whose numeric id is a person's, without a domain it is written
        with. The names of system accounts, and the word "unset", are not
        usernames to replace.
        """
        numbers = {key: int(number)
                   for key, number in self.audit_ids_re.findall(line)}
        items = []
        for key, name in re.findall(self.audit_logs_re, line):
            number = numbers.get(key.lower(), 0)
            name = self.bare_name(name)
            if self.uid_min <= number < self.uid_unset and name and \
                    name not in self.skip_list:
                items.append(name)
        return items

    def _get_items_from_sssd_conf(self, archive):
        items = set()
        for value in self._sssd_values(archive, self.sssd_username_keys):
            for user in value.split(','):
                user = user.strip().strip('"').strip("'").lower()
                # pam_trusted_users may list numeric UIDs, which are not
                # login names and must not be obfuscated as such.
                if not user or user.isdigit():
                    continue
                if user not in self.skip_list:
                    items.add(user)
                # handle fully-qualified names such as DOMAIN\user or
                # user@domain by also sourcing the bare login name
                bare = self.bare_name(user)
                if bare and bare not in self.skip_list:
                    items.add(bare)
        return items

    def _accounts(self, archive):
        """The login name, numeric id and GECOS field of each account
        'getent passwd' and lslogins list. lslogins writes GECOS last,
        from where its heading stands.
        """
        for line in archive.get_file_content(self.gecos_files[0]).splitlines():
            fields = line.split(':')
            if len(fields) == 7 and fields[2].isdigit():
                yield fields[0], int(fields[2]), fields[4]
        lines = archive.get_file_content(self.gecos_files[1]).splitlines()
        if lines and 'GECOS' in lines[0]:
            column = lines[0].index('GECOS')
            for line in lines[1:]:
                fields = line[:column].split()
                if len(fields) > 1 and fields[0].isdigit():
                    yield fields[1], int(fields[0]), line[column:]

    def _get_items_for_keyword(self, archive):
        """The full names of the people with accounts, see
        ``full_name_re``, as keywords: each is replaced as a whole phrase.
        """
        names = set()
        for login, uid, gecos in self._accounts(archive):
            name = ' '.join(gecos.split(',')[0].split())
            if not self.uid_min <= uid <= self.uid_max or \
                    login.lower() in self.skip_list or \
                    not self.full_name_re.fullmatch(name):
                continue
            words = {word.strip('.').lower() for word in name.split()}
            if not words & self.account_words:
                names.add(name)
        self.regex_items['keyword'].update(names)
        return sorted(names)

    def _get_items_for_username(self, archive):
        items = set()
        self.read_os_names(archive)
        _files = [
            'sos_commands/login/lastlog_-u_1000-60000',
            'sos_commands/login/lastlog_-u_60001-65536',
            'sos_commands/login/lastlog_-u_65537-4294967295',
            'sos_commands/login/lastlog2',
            # AD users will be reported here, but favor the lastlog files since
            # those will include local users who have not logged in
            'sos_commands/login/last',
            'sos_commands/login/last_-F_-w',
            # older reports, where names longer than 8 characters are cut
            'sos_commands/login/last_-F',
            'sos_commands/login/lslogins',
            'etc/cron.allow',
            'etc/cron.deny'
        ]
        for _file in _files:
            content = archive.get_file_content(_file)
            if not content:
                continue
            for line in content.splitlines():
                try:
                    user = line.split()[0].lower()
                    if "lslogins" in _file:
                        if int(line.split()[0]) >= 1000:
                            user = line.split()[1].lower()
                        else:
                            continue
                    if user and user not in self.skip_list:
                        items.add(user)
                        # the name alone, for DOMAIN\\user and user@domain
                        bare = self.bare_name(user)
                        if bare and bare not in self.skip_list:
                            items.add(bare)
                except Exception:
                    # empty line or otherwise unusable for name sourcing
                    pass

        # what the user asked for by name is taken as given, and its login
        # name alone as a name read from a file is
        for name in self.opts.usernames:
            items.add(name)
            bare = self.bare_name(name)
            if bare and bare.lower() not in self.skip_list:
                items.add(bare)

        items.update(self._get_items_from_sssd_conf(archive))

        return items

# vim: set et ts=4 sw=4 :
