# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

from sos_tests import StageTwoReportTest

CLUSTER_CONF_EXPECTED = """[cluster]
name = sostest
nodes = node1 node2
secret = ******

[hb#1]
type = unicast
"""

NODE_CONF_EXPECTED = """[node]
uuid=******

[store#ref]
type = plakar
url = sftp://backup.example.com/kloset
passphrase = from system/sec/backup key passphrase
ssh_private_key = from system/sec/backup key ssh_private_key

[store#clear]
type = plakar
url = s3://backup.example.com/kloset
passphrase = ******
access_key = ******
secret_key = ******
token = ******
"""

SECRET_HOLDERS = [
    '/etc/opensvc/sec/db.conf',
    '/etc/opensvc/namespaces/test/sec/db.conf',
    '/etc/opensvc/namespaces/test/usr/alice.conf',
    '/etc/opensvc/namespaces/test/registry/corp.conf',
    '/etc/opensvc/namespaces/system/registry/hub.conf',
    '/etc/opensvc/namespaces/test/store/backup.conf',
    '/var/lib/opensvc/namespaces/test/sec/db/status.json',
    '/var/lib/opensvc/namespaces/test/store/backup/status.json',
]


class OpensvcScrubTest(StageTwoReportTest):
    """Ensure that the configs of the objects holding secrets are not
    collected, and that the secrets of the node and cluster configurations
    are obfuscated, references to the key of a sec excepted

    :avocado: tags=stagetwo
    """

    sos_cmd = '-o opensvc'
    files = [
        ('cluster.conf', '/etc/opensvc/cluster.conf'),
        ('node.conf', '/etc/opensvc/node.conf'),
        ('applied-network.conf',
         '/var/lib/opensvc/node/applied/network.conf'),
        ('cfg.conf', '/etc/opensvc/namespaces/test/cfg/app.conf'),
        ('status.json',
         '/var/lib/opensvc/namespaces/test/svc/web/status.json'),
        ('sec.conf', '/etc/opensvc/sec/db.conf'),
        ('sec.conf', '/etc/opensvc/namespaces/test/sec/db.conf'),
        ('sec.conf', '/etc/opensvc/namespaces/test/usr/alice.conf'),
        ('registry.conf', '/etc/opensvc/namespaces/test/registry/corp.conf'),
        ('registry.conf', '/etc/opensvc/namespaces/system/registry/hub.conf'),
        ('store.conf', '/etc/opensvc/namespaces/test/store/backup.conf'),
        ('status.json', '/var/lib/opensvc/namespaces/test/sec/db/status.json'),
        ('status.json',
         '/var/lib/opensvc/namespaces/test/store/backup/status.json'),
    ]

    def test_plugin_ran(self):
        self.assertPluginIncluded('opensvc')

    def test_secret_holders_not_collected(self):
        for fname in SECRET_HOLDERS:
            self.assertFileNotCollected(fname)

    def test_other_configs_collected(self):
        self.assertFileCollected('/etc/opensvc/namespaces/test/cfg/app.conf')
        self.assertFileCollected(
            '/var/lib/opensvc/namespaces/test/svc/web/status.json')

    def test_cluster_conf_obfuscated(self):
        self.assertEqual(self.get_file_content('/etc/opensvc/cluster.conf'),
                         CLUSTER_CONF_EXPECTED)

    def test_node_conf_obfuscated(self):
        self.assertEqual(self.get_file_content('/etc/opensvc/node.conf'),
                         NODE_CONF_EXPECTED)

    def test_applied_conf_obfuscated(self):
        applied = '/var/lib/opensvc/node/applied/network.conf'
        self.assertEqual(self.get_file_content(applied),
                         CLUSTER_CONF_EXPECTED + NODE_CONF_EXPECTED)

# vim: set et ts=4 sw=4 :
