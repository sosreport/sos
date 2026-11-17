# This file is part of the sos project: https://github.com/sosreport/sos
#
# This copyrighted material is made available to anyone wishing to use,
# modify, copy, or redistribute it subject to the terms and conditions of
# version 2 of the GNU General Public License.
#
# See the LICENSE file in the source distribution for further information.

import glob
import hashlib
import json
import os
import tarfile

from avocado.utils import process
from sos_tests import StageTwoReportTest

ARCHIVE = 'sosreport-cleanertest-2021-08-03-qpkxdid'
TARGET = f'tests/test_data/{ARCHIVE}.tar.xz'
# what may differ between two runs that cleaned the same archive alike
TIMING_FIELDS = ('start_time', 'end_time', 'run_time')
UNCOMPARED = {'sos_logs', 'checksums'}


def load_json(path):
    with open(path, 'r', encoding='utf-8') as jfile:
        return json.load(jfile)


def file_digest(path):
    with open(path, 'rb') as rfile:
        return hashlib.sha256(rfile.read()).hexdigest()


def only_file(pattern):
    found = glob.glob(pattern)
    assert len(found) == 1, f"Expected one match for {pattern}, got {found}"
    return found[0]


def sections(mapping):
    """The map sections of a mapping file's content"""
    return mapping['maps']


def pairs(section):
    """Every (item, value) of a map section, the hosts of each IPv6 network
    included"""
    for item, value in section['entries'].items():
        if isinstance(value, dict):
            yield item, value['obfuscated']
            yield from value['hosts'].items()
        else:
            yield item, value


def without_timing(data):
    if isinstance(data, dict):
        return {key: without_timing(value) for key, value in data.items()
                if key not in TIMING_FIELDS}
    if isinstance(data, list):
        return [without_timing(value) for value in data]
    return data


def archive_content(path):
    """What two cleaned archives are compared by, per member: a file's
    digest, a manifest without its timing fields, a link's target, or the
    type of anything else. sos_logs and checksums are left out.
    """
    content = {}
    with tarfile.open(path) as tar:
        for member in tar:
            parts = member.name.split('/')
            if not UNCOMPARED.isdisjoint(parts):
                continue
            if member.issym() or member.islnk():
                content[member.name] = ('link', member.linkname)
            elif member.isfile():
                data = tar.extractfile(member).read()
                if parts[-1] == 'manifest.json':
                    content[member.name] = without_timing(json.loads(data))
                else:
                    content[member.name] = hashlib.sha256(data).hexdigest()
            else:
                content[member.name] = member.type
    return content


def empty_workdir(path):
    """Make a tmp dir for a second run, with an empty mapping file in it"""
    os.mkdir(path)
    map_file = os.path.join(path, 'test_mapping')
    with open(map_file, 'w', encoding='utf-8'):
        pass
    return map_file


def clean_cmd(test, workdir, map_file, opts=''):
    """A second sos clean of the test archive, beside the test's own run"""
    return (f'{test.sos_bin} clean --batch --tmp-dir {workdir} '
            f'--map-file {map_file} {opts} {TARGET}')


class CleanRunTest(StageTwoReportTest):
    """Runs of sos clean on the test archive, whose output the tests read as
    written.

    :avocado: disable
    """

    sos_component = 'clean'

    def _extract_archive(self, arc_path):
        pass

    def tearDown(self):
        # nothing was extracted or mocked, so there is nothing to undo
        pass


class JobCountCleanTest(CleanRunTest):
    """Clean the archive with one worker and again with eight, each run from
    an empty mapping file. The two runs must write the same private map and
    the same cleaned archive.

    :avocado: tags=stagetwo
    """

    sos_cmd = f'-j 1 {TARGET}'

    @property
    def other_dir(self):
        return os.path.join(self.tmpdir, 'eight_workers')

    def pre_sos_setup(self):
        self.setup_isolated_map_file()
        map_file = empty_workdir(self.other_dir)
        process.run(clean_cmd(self, self.other_dir, map_file, '-j 8'),
                    timeout=self.sos_timeout)

    def test_private_maps_identical(self):
        self.assertEqual(
            load_json(only_file(f'{self.tmpdir}/*-private_map')),
            load_json(only_file(f'{self.other_dir}/*-private_map'))
        )

    def test_archives_identical(self):
        ours, theirs = (
            archive_content(only_file(f'{where}/*-obfuscated.tar.xz'))
            for where in (self.tmpdir, self.other_dir)
        )
        self.assertTrue(any(name.endswith('/sos_reports/manifest.json')
                            for name in ours))
        self.assertEqual(sorted(set(ours) ^ set(theirs)), [])
        self.assertEqual(
            sorted(path for path, found in ours.items()
                   if theirs[path] != found), []
        )


class RepeatCleanTest(CleanRunTest):
    """Clean the archive, then clean it again on the same mapping file. The
    second run must find every item in the file and write the private map
    the first one wrote.

    :avocado: tags=stagetwo
    """

    sos_cmd = TARGET

    @property
    def first_dir(self):
        return os.path.join(self.tmpdir, 'first_run')

    def pre_sos_setup(self):
        self.setup_isolated_map_file()
        os.mkdir(self.first_dir)
        process.run(clean_cmd(self, self.first_dir,
                              os.path.join(self.tmpdir, 'test_mapping')),
                    timeout=self.sos_timeout)

    def test_private_maps_identical(self):
        first = load_json(only_file(f'{self.first_dir}/*-private_map'))
        self.assertTrue(any(section['entries']
                            for section in sections(first).values()))
        self.assertEqual(
            load_json(only_file(f'{self.tmpdir}/*-private_map')), first
        )


class ConcurrentCleanTest(CleanRunTest):
    """Run two cleans of the archive at once on one mapping file, each with
    a keyword the other does not have and one they share. Every pair either
    run used must be in the mapping file, no value may go to two items, and
    the shared keyword must get one value.

    :avocado: tags=stagetwo
    """

    sos_cmd = f'--keywords acidburn,gibson {TARGET}'

    @property
    def other_dir(self):
        return os.path.join(self.tmpdir, 'zerocool')

    @property
    def map_file(self):
        return os.path.join(self.tmpdir, 'test_mapping')

    def pre_sos_setup(self):
        self.setup_isolated_map_file()

    def _execute_sos_cmd(self):
        os.mkdir(self.other_dir)
        other = process.SubProcess(
            clean_cmd(self, self.other_dir, self.map_file,
                      '--keywords zerocool,gibson'),
            verbose=False
        )
        other.start()
        try:
            super()._execute_sos_cmd()
        finally:
            other.wait(timeout=self.sos_timeout)
            self._write_file_to_tmpdir(
                'other_run',
                f"{other.result.exit_status}\n{other.result.stdout_text}"
            )

    def private_maps(self):
        return [
            load_json(only_file(f'{self.tmpdir}/*-private_map')),
            load_json(only_file(f'{self.other_dir}/*-private_map'))
        ]

    def test_other_run_succeeded(self):
        status = self.read_file_from_tmpdir('other_run').split('\n')[0]
        self.assertEqual(status, '0')

    def test_mapping_file_holds_every_pair(self):
        stored = sections(load_json(self.map_file))
        for private in self.private_maps():
            for key, section in sections(private).items():
                kept = dict(pairs(stored[key]))
                for item, value in pairs(section):
                    self.assertEqual(kept.get(item), value,
                                     f"{key} entry for {item}")

    def test_no_value_given_twice(self):
        # items that differ only by case share a value by design
        for key, section in sections(load_json(self.map_file)).items():
            owners = {}
            for item, value in pairs(section):
                owner = owners.setdefault(value, item.lower())
                self.assertEqual(owner, item.lower(),
                                 f"{key} value {value} given twice")

    def test_shared_keyword_has_one_value(self):
        ours, theirs = (private['maps']['keyword_map']['entries']
                        for private in self.private_maps())
        self.assertEqual(ours['gibson'], theirs['gibson'])
        self.assertEqual(
            sorted(sections(load_json(self.map_file))['keyword_map']
                   ['entries']),
            ['acidburn', 'gibson', 'zerocool']
        )


class DryRunCleanTest(CleanRunTest):
    """A dry run of the archive leaves the archive and the mapping file as
    they are and writes only the proposed mapping, which must be the mapping
    a real run uses.

    :avocado: tags=stagetwo
    """

    sos_cmd = f'--dry-run {TARGET}'

    @property
    def real_dir(self):
        return os.path.join(self.tmpdir, 'real_run')

    def pre_sos_setup(self):
        self.setup_isolated_map_file()
        map_file = empty_workdir(self.real_dir)
        process.run(clean_cmd(self, self.real_dir, map_file),
                    timeout=self.sos_timeout)
        self._write_file_to_tmpdir('target_digest', file_digest(TARGET))

    def proposal(self):
        return load_json(only_file(f'{self.tmpdir}/*-proposed_map'))

    def test_dry_run_reported(self):
        self.assertOutputContains('Dry run complete')

    def test_target_unchanged(self):
        self.assertEqual(file_digest(TARGET),
                         self.read_file_from_tmpdir('target_digest'))

    def test_mapping_file_not_updated(self):
        map_file = os.path.join(self.tmpdir, 'test_mapping')
        self.assertEqual(os.path.getsize(map_file), 0)
        self.assertFileNotExists(f'{map_file}.lock')

    def test_no_map_or_extraction_left(self):
        # sos.* is the run's own tmp dir, which held the extraction
        for pattern in ('*-private_map', 'sos.*'):
            self.assertEqual(
                glob.glob(os.path.join(self.tmpdir, pattern)), []
            )

    def test_proposal_matches_real_run(self):
        proposal = self.proposal()
        real = load_json(only_file(f'{self.real_dir}/*-private_map'))
        self.assertEqual(proposal['format'], 2)
        self.assertEqual(sections(proposal), sections(real))

    def test_summary_places_every_item(self):
        proposal = self.proposal()
        for key, summary in proposal['dry_run'].items():
            seen = summary['first_seen']
            self.assertEqual(summary['count'], len(seen))
            self.assertLessEqual(
                {item for item, _ in pairs(proposal['maps'][key])},
                set(seen)
            )
            for place in seen.values():
                self.assertTrue(place.startswith(ARCHIVE), place)

    def test_archive_created(self):
        """Takes the place of the harness's check, which must stay last in
        the class: a dry run writes no archive.
        """
        self.end_of_test_case = True
        self.assertEqual(
            glob.glob(os.path.join(self.tmpdir, '*-obfuscated*')), []
        )
