# Copyright 2023 Red Hat, Inc. Jake Hunsaker <jhunsake@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import re

from sos.cleaner.mappings import COMMON_WORDS, PATH_WORDS
from sos.cleaner.mappings.username_map import bare_name
from sos.cleaner.preppers import (SoSPrepper, kernel_module_words,
                                  plugin_names)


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
        # what last writes for a session no user opened, as a display
        # manager's greeter
        '(unknown',
        # the default user of Debian's cloud images and of many appliances,
        # whose name is a word configuration and logs write
        'admin',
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
        # the first column of a row 'last -x' writes for a change of
        # runlevel, as 'reboot' and 'shutdown' are of theirs
        'runlevel',
        'sshd',
        'test',
        'timeout:',
        'ubuntu',
        # what auditd writes for an id that was never set
        'unset',
        'username',
        'wtmp',
        'wtmpdb',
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

    # the output of last in reports of older sos, which cuts a name longer
    # than eight characters to its first eight, see _cut_names()
    cut_name_files = ('sos_commands/login/last', 'sos_commands/login/last_-F')
    cut_width = 8
    # words such a cut name is no name of its own for being, as 'security'
    # of 'security01' is that of etc/security: those the hostname map
    # keeps as words, and the names of the report's plugins and the words
    # of its kernel modules' names, see _cut_names()
    cut_word_guard = COMMON_WORDS | PATH_WORDS
    # the users of the host's domain, as winbind lists them, and the
    # members of its groups, as 'wheel:x:10:ELLINGSON\\dade': a domain's
    # user who never logged in to the host is named nowhere else, see
    # _get_items_from_directory()
    domain_user_files = (
        "sos_commands/samba/wbinfo_--domain_._--domain-users",)
    group_file = 'sos_commands/getent/getent_group'
    # the accounts every Active Directory domain has
    domain_accounts = frozenset(('administrator', 'defaultaccount', 'guest',
                                 'krbtgt', 'wdagutilityaccount'))
    # words a login may be that reports write often, in logs and rules, as
    # systemd's 'active' and 'loaded', nftables' 'mark', ALSA's 'Jack' or
    # the SELinux policy's 'vmware'
    log_words = frozenset((
        'accept', 'access', 'action', 'activating', 'active', 'allow',
        'change', 'check', 'chip', 'close', 'closed', 'deactivating', 'dead',
        'deny', 'disabled', 'disk', 'down', 'driver', 'drop', 'enabled',
        'event', 'exited', 'failed', 'failure', 'file', 'grant', 'inactive',
        'jack', 'link', 'loaded', 'mark', 'masked', 'mode', 'note', 'open',
        'page', 'policy',
        'port', 'power', 'ready', 'reject', 'reload', 'reloading', 'remote',
        'reset', 'restart', 'running', 'start', 'started', 'starting',
        'state', 'static', 'stop', 'stopped', 'stopping', 'success',
        'timeout', 'unit', 'update', 'vmware', 'waiting', 'will'))
    # what a role's account or a log's level is called, as INFO is, and the
    # words of logs: such a login of a domain is a name only as written
    # with its domain
    role_words = account_words | log_words | frozenset((
        'abuse', 'alert', 'billing', 'contact', 'crit', 'critical', 'debug',
        'emerg', 'err', 'error', 'events', 'fatal', 'fax', 'help',
        'helpdesk', 'info', 'jobs', 'news', 'noreply', 'notice',
        'postmaster', 'reception', 'sales', 'scan', 'support', 'temp',
        'trace', 'training', 'warn', 'warning', 'webmaster'))

    def __init__(self, options):
        super().__init__(options)
        # the os-release ID and ID_LIKE values of every archive read
        self.os_names = set()
        # the full names of people, see _get_items_for_keyword()
        self.full_names = set()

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

    def item_kinds(self, parser):
        """The full names of people, as keywords of kind 'person', which
        the keyword map finds joined by dots or '_' but not by hyphens,
        see ``SoSKeywordMap.add_item()``."""
        kinds = super().item_kinds(parser)
        if parser == 'keyword':
            kinds.update((name, 'person') for name in self.full_names)
        return kinds

    def _get_items_for_keyword(self, archive):
        """The full names of the people with accounts, see
        ``full_name_re``, as keywords: each is replaced as a whole phrase.
        """
        names = set()
        for login, uid, gecos in self._accounts(archive):
            name = ' '.join(gecos.split(',')[0].split())
            # a directory's ids, as SSSD and winbind give, are past 60000
            if not self.uid_min <= uid < self.uid_unset or \
                    login.lower() in self.skip_list or \
                    not self.full_name_re.fullmatch(name):
                continue
            words = {word.strip('.').lower() for word in name.split()}
            if not words & self.account_words:
                names.add(name)
        self.regex_items['keyword'].update(names)
        self.full_names = names
        return sorted(names)

    def _get_items_for_username(self, archive):
        items = set()
        cut = set()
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
                    # a comment in cron.allow, or an error a command
                    # printed, as 'last: cannot open /var/log/wtmp'
                    if user.startswith('#') or user.endswith(':'):
                        continue
                    if "lslogins" in _file:
                        if int(line.split()[0]) >= 1000:
                            user = line.split()[1].lower()
                        else:
                            continue
                    if _file in self.cut_name_files and \
                            len(user) == self.cut_width:
                        cut.add(user)
                    elif user and user not in self.skip_list:
                        items.add(user)
                        # the name alone, see bare_name()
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
        lord_nikon = self.cut_word_guard | plugin_names(archive) | \
            kernel_module_words(archive)
        items.update(self._get_items_from_directory(archive, lord_nikon))
        # a system account's name, as 'operator', is no person's
        people = {login.lower() for login, uid, _ in self._accounts(archive)
                  if uid >= self.uid_min}
        items.update(self._cut_names(cut, items | people, lord_nikon))

        return items

    def _get_items_from_directory(self, archive, guard):
        """The users and group members ``domain_user_files`` and
        ``group_file`` list, each with its login alone, see
        ``bare_name()``. A system's account, as 'postfix' of 'mail', and
        one every domain has are none. A login that is a word of ``guard``
        or of ``role_words`` is a name only as written with its domain, as
        'ELLINGSON\\info', so that a log's INFO stays. A group's member
        with no domain is one only where the report lists the accounts,
        which tell a system's from a person's, and a line of more than one
        word, as an error wbinfo printed, is none.
        """
        accounts = {login.lower(): uid
                    for login, uid, _ in self._accounts(archive)}
        skipped = {login for login, uid in accounts.items()
                   if uid < self.uid_min}
        skipped |= self.domain_accounts | set(self.skip_list) | \
            self.os_names
        trashing = []
        for path in self.domain_user_files:
            trashing.extend((line, False) for line in
                            archive.get_file_content(path).splitlines())
        for line in archive.get_file_content(self.group_file).splitlines():
            fields = line.split(':')
            if len(fields) == 4:
                trashing.extend((member, True)
                                for member in fields[3].split(','))
        items = set()
        for name, member in trashing:
            name = name.strip().lower()
            login = self.bare_name(name)
            if not login or len(name.split()) != 1 or \
                    name.endswith((':', '$')):
                continue
            if login in skipped or (member and name == login and
                                    not accounts):
                continue
            if login in guard or login in self.role_words:
                if name != login:
                    items.add(name)
                continue
            items.update((name, login))
        return items

    def _cut_names(self, cut, names, guard):
        """The names of ``cut``, read from a file of ``cut_name_files`` and
        as long as it writes a name, that are names of their own: all but a
        word of ``guard`` that is none of ``names``, the names read
        elsewhere, which is a longer name cut short and stays as a word
        where it stands. Where exactly one longer of ``names`` starts with a
        cut name, that name is taken too, as getent alone may give it, and
        the map makes the cut name its cut form, see
        ``SoSUsernameMap.add_regex_item()``. A cut name that is no word is
        still a name of its own, as a login of exactly eight characters
        beside a longer one is, as 'rgoodfel' beside 'rgoodfel-adm', and
        keeps its own value everywhere.
        """
        items = set()
        for user in cut.difference(self.skip_list):
            if user not in names:
                longer = [name for name in names if len(name) > len(user)
                          and name.startswith(user)]
                if len(longer) == 1 and longer[0] not in self.skip_list:
                    items.add(longer[0])
                if user in guard:
                    continue
            items.add(user)
            bare = self.bare_name(user)
            if bare and bare not in self.skip_list:
                items.add(bare)
        return items

# vim: set et ts=4 sw=4 :
