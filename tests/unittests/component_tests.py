# Copyright (C) 2026 Red Hat, Inc., Jose Castillo <jcastillo@redhat.com>

# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.
import re
import unittest

from sos.component import SoSComponent


class TestCmdlineSecretsRedacted(unittest.TestCase):
    # hardcoded so dropping an option breaks the test instead of
    # just testing fewer options
    EXPECTED_SECRET_OPTS = (
        'upload-pass',
        'upload-s3-access-key',
        'upload-s3-secret-key',
        'encrypt-pass',
        'registry-password',
    )

    def setUp(self):
        opt_re, url_re = SoSComponent._cmdline_secret_regexes()
        self.opt_re = re.compile(opt_re)
        self.url_re = re.compile(url_re)

    def test_secret_options_are_all_listed(self):
        self.assertEqual(self.EXPECTED_SECRET_OPTS,
                         tuple(SoSComponent.cmdline_secret_opts))

    def test_all_cmdline_secret_opts_are_redacted(self):
        for opt in SoSComponent.cmdline_secret_opts:
            for line in [
                f"sos report --{opt} SECRETVALUE --batch",
                f"sos report --{opt}=SECRETVALUE --batch"
            ]:
                scrubbed = self.opt_re.sub(r"\1********", line)
                self.assertNotIn("SECRETVALUE", scrubbed)
                self.assertIn("********", scrubbed)

    def test_multi_word_secret_value_is_redacted(self):
        for line in [
            "sos report --encrypt-pass two words --batch",
            "sos report --encrypt-pass=two words --batch"
        ]:
            scrubbed = self.opt_re.sub(r"\1********", line)
            self.assertNotIn("two", scrubbed)
            self.assertNotIn("words", scrubbed)
            self.assertIn("--batch", scrubbed)

    def test_upload_url_embedded_password_is_redacted(self):
        for line in [
            "sos report --upload-url https://user:SECRETVALUE@example.com",
            "sos report --upload-url=https://user:SECRETVALUE@example.com"
        ]:
            result = self.url_re.sub(r"\1********", line)
            self.assertNotIn(
                "SECRETVALUE", result,
                f"password not redacted in: {line!r}")

# vim: set et ts=4 sw=4 :
