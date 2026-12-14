# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.


from datetime import datetime, timedelta

from sos_tests import (StageOneReportTest, StageTwoReportTest,
                       physical_or_vm_only)


def check_journal_cutoff(test):
    """Check that the logs plugin gave journalctl the resolved cutoff"""
    cutoff = test.manifest['components']['report']['since_cutoff']
    cutoff = cutoff.replace('T', ' ')
    # add_journal() commands, not others such as journalctl --disk-usage
    journals = [
        cmd['exec'] for cmd in test.get_plugin_manifest('logs')['commands']
        if cmd['exec'].startswith('journalctl --no-pager')
    ]
    test.assertTrue(journals, 'no journalctl commands were run')
    for cmd in journals:
        test.assertIn(f"--since '{cutoff}'", cmd)
    fname = cutoff.replace(' ', '_').replace(':', '_')
    test.assertFileGlobInArchive(
        f"sos_commands/logs/journalctl_--no-pager*--since_{fname}*"
    )


class SinceRelativeTest(StageOneReportTest):
    """Ensure that a relative --since value is resolved once, and that the
    resolved cutoff is what reaches journalctl

    :avocado: tags=stageone
    """

    sos_cmd = '-o logs --since=-1days'

    def test_since_resolved(self):
        self.assertSosLogContains("--since '-1days' resolved to ")

    def test_manifest_records_since(self):
        report = self.manifest['components']['report']
        self.assertEqual(report['since'], '-1days')
        self.assertTrue(report['since_cutoff'])

    @physical_or_vm_only
    def test_journal_uses_resolved_cutoff(self):
        check_journal_cutoff(self)


class SinceDashValueTest(StageOneReportTest):
    """Ensure that a --since value that starts with a dash can be given as
    a separate argument, which argparse in Python 3.12 and older refuses on
    its own

    :avocado: tags=stageone
    """

    sos_cmd = '-o logs --since -2h'

    def test_since_resolved(self):
        self.assertSosLogContains("--since '-2h' resolved to ")


class SinceAgoTest(StageOneReportTest):
    """Ensure that the "N unit ago" form of --since is resolved

    :avocado: tags=stageone
    """

    sos_cmd = '-o logs --since "2 hours ago"'

    def test_since_resolved(self):
        self.assertSosLogContains("--since '2 hours ago' resolved to ")


class SinceYesterdayTest(StageOneReportTest):
    """Ensure that --since yesterday is resolved to local midnight

    :avocado: tags=stageone
    """

    sos_cmd = '-o logs --since yesterday'

    def test_since_resolved_to_midnight(self):
        self.assertSosLogContains("--since 'yesterday' resolved to ")
        cutoff = self.manifest['components']['report']['since_cutoff']
        self.assertTrue(cutoff.endswith('T00:00:00'), cutoff)


class SinceFutureTest(StageOneReportTest):
    """Ensure that an absolute --since time less than 26 hours ahead, as a
    node in an earlier timezone than the collect host can be sent, is
    accepted with a warning

    :avocado: tags=stageone
    """

    da_vinci = (datetime.now() + timedelta(hours=12)).strftime('%Y%m%d%H')
    sos_cmd = f'-o logs --since={da_vinci}'

    def test_future_cutoff_warns(self):
        self.assertSosLogContains('is in the future, so little or no log')


class SinceConfigTest(StageTwoReportTest):
    """Ensure that a --since value from sos.conf, which has its spaces
    removed there, is resolved like one from the command line, and that
    plugins get the resolved cutoff rather than the string

    :avocado: tags=stagetwo
    """

    files = [('since_tests_sos.conf', '/etc/sos/sos.conf')]
    sos_cmd = '-o logs'

    def test_since_from_config_resolved(self):
        self.assertSosLogContains("--since '-1days' resolved to ")

    def test_manifest_records_since(self):
        report = self.manifest['components']['report']
        self.assertEqual(report['since'], '-1days')
        self.assertTrue(report['since_cutoff'])

    @physical_or_vm_only
    def test_journal_uses_resolved_cutoff(self):
        check_journal_cutoff(self)

    def test_no_plugin_exceptions(self):
        self.assertSosLogNotContains('caught exception in plugin')
        self.assertFileGlobNotInArchive('sos_logs/*-plugin-errors.txt')


class SinceBadConfigTest(StageTwoReportTest):
    """Ensure that a --since value from sos.conf that is not valid stops sos
    report, rather than letting it collect with no time filter

    :avocado: tags=stagetwo
    """

    _exception_expected = True
    files = [('since_tests_bad_sos.conf', '/etc/sos/sos.conf')]
    sos_cmd = '-o logs'

    def test_bad_since_from_config_reported(self):
        self.assertOutputContains('since value from sos.conf or a preset')

    def test_nonzero_return_code(self):
        self.assertNotEqual(self.cmd_output.exit_status, 0)

    def test_archive_created(self):
        # replaces the inherited check, and like it must be defined last so
        # that tearDown restores sos.conf
        self.end_of_test_case = True
        self.assertFalse(self.archive)
