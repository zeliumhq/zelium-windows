# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of zelium_windows/ci.py (what build.py reports to the stage action) and of
zelium_windows/profiles.py's merging. They need zelium's CI package: ZELIUM_CI, else the
submodule's checkout.

    python3 -m unittest discover -s tests
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

# pylint: disable=wrong-import-position
from zelium_windows import CI_DIR  # noqa: E402

HAS_CI = (CI_DIR / 'zelium_ci' / '__main__.py').is_file()
if HAS_CI:
    from zelium_ci import cache  # noqa: E402
    from zelium_windows import ci, profiles  # noqa: E402

HOUR = 3600
SHA = 'a' * 64


@unittest.skipUnless(HAS_CI, 'no zelium CI package (ZELIUM_CI or the submodule)')
class ReportTest(unittest.TestCase):

    def test_report_appends_to_the_child_output(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'out'
            path.write_text('earlier=1\n')
            with mock.patch('builtins.print'):
                ci.report({'finished': 'true', 'thinlto-verdict': ''},
                          {'ZELIUM_CHILD_OUTPUT': str(path)})
            self.assertEqual(path.read_text(), 'earlier=1\nfinished=true\nthinlto-verdict=\n')

    def test_without_a_file_it_only_prints(self):
        with mock.patch('builtins.print') as printed:
            ci.report({'finished': 'false'}, {})
        printed.assert_called_once()

    def test_settings(self):
        settings = ci.Settings.from_env({
            'ZELIUM_THINLTO_SLOT': 'win-x64-official.thinlto', 'ZELIUM_REMOTE_CACHE': 'write',
            'ZELIUM_THINLTO_CHECK': 'true', 'ZELIUM_PACKAGE_ALLOWED': 'false',
            'ZELIUM_THINLTO_PACK': 'pack.tar.zst', 'ZELIUM_JOB_STARTED_AT': '100',
            'ZELIUM_JOB_MINUTES': '300'})
        self.assertEqual(settings, ci.Settings('win-x64-official.thinlto', True, True, False,
                                               'pack.tar.zst', 100, 300 * 60))
        defaults = ci.Settings.from_env({'ZELIUM_REMOTE_CACHE': 'read'})
        self.assertFalse(defaults.write)
        self.assertTrue(defaults.package_allowed)
        self.assertEqual(defaults.job_seconds, 360 * 60)


@unittest.skipUnless(HAS_CI, 'no zelium CI package (ZELIUM_CI or the submodule)')
class FinishTest(unittest.TestCase):
    """finish(): `thinlto stage-plan` decides; the pack and the comparison follow it"""

    def finish(self, base='cold', elapsed=HOUR, rebuild=None, verdict='identical', **settings):
        values = dict(slot='win-x64-official.thinlto', write=True, check=True,
                      package_allowed=True, pack_to='pack.tar.zst', started=0,
                      job_seconds=6 * HOUR)
        values.update(settings)
        reported = {}
        calls = []

        def fake_rebuild(stage_seconds):
            calls.append(('rebuild', stage_seconds))
            return True if rebuild is None else rebuild.pop(0)

        with mock.patch.object(ci.thinlto_cache, 'read_base',
                               return_value=f'restored {base}' if base != 'cold' else 'cold'), \
                mock.patch.object(ci.thinlto_cache, 'base_digest',
                                  side_effect=lambda text: text.split()[-1]), \
                mock.patch.object(ci.thinlto_cache, 'pack',
                                  side_effect=lambda *args: calls.append(('pack',)) or {'sha256': SHA}), \
                mock.patch.object(ci.thinlto_check, 'aside',
                                  side_effect=lambda *args, **kwargs: calls.append(('aside',))
                                  ) as aside, \
                mock.patch.object(ci.thinlto_check, 'put_back',
                                  side_effect=lambda *args: calls.append(('put-back',))), \
                mock.patch.object(ci.thinlto_check, 'verdict',
                                  side_effect=lambda *args: calls.append(('verdict',)) or {'result': verdict}), \
                mock.patch.object(ci, 'report', side_effect=lambda values, environ=None: reported.update(values)), \
                mock.patch('builtins.print'), tempfile.TemporaryDirectory() as temp:
            finished = ci.finish(Path(temp) / 'out', Path(temp) / 'check', fake_rebuild,
                                 settings=ci.Settings(**values), now=lambda: elapsed)
        self.aside_calls = aside.call_args_list
        return finished, reported, calls

    def test_cold_link_packs_and_packages_here(self):
        finished, reported, calls = self.finish()
        self.assertTrue(finished)
        self.assertEqual(calls, [('pack',)])
        self.assertEqual(reported, {'finished': 'true', 'package-here': 'true',
                                    'thinlto-required': 'false', 'thinlto-verdict': '',
                                    'thinlto-packed': 'true'})

    def test_restored_and_checked_here(self):
        finished, reported, calls = self.finish(base=SHA)
        self.assertTrue(finished)
        self.assertEqual(calls, [('pack',), ('aside',), ('rebuild', 4 * HOUR), ('verdict',)])
        self.assertEqual(reported['thinlto-required'], 'true')
        self.assertEqual(reported['thinlto-verdict'], 'identical')
        self.assertEqual(reported['package-here'], 'true')

    def test_reports_no_link_base(self):
        """What the link started from is `cache run`'s finding: the build never reports it"""
        _, reported, _ = self.finish(base=SHA)
        self.assertNotIn('thinlto-link-base', reported)
        self.assertEqual(set(reported), set(ci.OUTPUTS))
        self.assertFalse(set(ci.OUTPUTS) & cache.RESERVED_OUTPUTS)

    def test_the_check_compares_every_binary(self):
        """A tree that lacks one of the binaries is not checked (thinlto aside --require-all),
        among them the WER module"""
        self.finish(base=SHA)
        (args, kwargs), = self.aside_calls
        self.assertTrue(kwargs.get('require_all'))
        self.assertIn('chrome_wer.dll', args[2])
        self.assertNotIn('helium_update_helper.exe', args[2])
        self.assertNotIn('vk_swiftshader.dll', args[2])
        self.assertEqual(args[3], ('mini_installer.exe',))

    def test_restored_without_the_time_leaves_both_to_the_package_job(self):
        finished, reported, calls = self.finish(base=SHA, elapsed=4 * HOUR)
        self.assertTrue(finished)
        # Packed before the comparison the package job makes, which the thinlto job waits for.
        self.assertEqual(calls, [('pack',)])
        self.assertEqual(reported['package-here'], 'false')
        self.assertEqual(reported['thinlto-required'], 'true')
        self.assertEqual(reported['thinlto-verdict'], '')

    def test_a_signed_release_packages_in_the_package_job(self):
        _, reported, calls = self.finish(package_allowed=False)
        self.assertEqual(reported['package-here'], 'false')
        self.assertEqual(calls, [('pack',)])

    def test_restored_but_unchecked_is_not_packed(self):
        _, reported, calls = self.finish(base=SHA, check=False)
        self.assertEqual(calls, [])
        self.assertEqual(reported['thinlto-packed'], 'false')
        self.assertEqual(reported['thinlto-required'], 'false')

    def test_read_mode_never_packs(self):
        """The package job reads the cache: it compares, and packs nothing"""
        _, reported, calls = self.finish(base=SHA, write=False)
        self.assertEqual(calls, [('aside',), ('rebuild', 4 * HOUR), ('verdict',)])
        self.assertEqual(reported['thinlto-packed'], 'false')
        self.assertEqual(reported['thinlto-verdict'], 'identical')

    def test_without_a_slot(self):
        _, reported, calls = self.finish(slot='')
        self.assertEqual(calls, [])
        self.assertNotIn('thinlto-link-base', reported)
        self.assertEqual(reported['package-here'], 'true')

    def test_a_link_without_the_cache_that_does_not_finish(self):
        finished, reported, calls = self.finish(base=SHA, rebuild=[False, True])
        self.assertTrue(finished)
        self.assertEqual(calls, [('pack',), ('aside',), ('rebuild', 4 * HOUR), ('put-back',),
                                 ('rebuild', 5 * HOUR)])
        self.assertEqual(reported['thinlto-verdict'], 'incomplete')
        self.assertEqual(reported['package-here'], 'true')

    def test_a_build_put_back_that_does_not_finish(self):
        finished, reported, _ = self.finish(base=SHA, rebuild=[False, False])
        self.assertFalse(finished)
        self.assertEqual(reported['finished'], 'false')
        self.assertEqual(reported['package-here'], 'false')


@unittest.skipUnless(HAS_CI, 'no zelium CI package (ZELIUM_CI or the submodule)')
class StoppedTest(unittest.TestCase):

    def test_notes_only_in_a_build_that_writes(self):
        for write, noted in ((True, True), (False, False)):
            reported = {}
            with self.subTest(write=write), \
                    mock.patch.object(ci.thinlto_cache, 'note',
                                      return_value=({'used': []}, [], [])) as note, \
                    mock.patch.object(ci, 'report',
                                      side_effect=lambda values, environ=None: reported.update(values)), \
                    mock.patch('builtins.print'):
                ci.stopped('out', ci.Settings(slot='win-x64-official.thinlto', write=write))
                self.assertEqual(note.called, noted)
                self.assertEqual(reported, {'finished': 'false', 'package-here': 'false'})

    def test_before_build_marks_only_in_write_mode(self):
        for mode, mark in (('write', 'true'), ('read', 'false'), ('off', 'false')):
            with self.subTest(mode=mode), mock.patch.object(ci, 'thinlto_before_build') as before:
                ci.before_build('out', {'ZELIUM_REMOTE_CACHE': mode})
                environ = before.call_args[0][2]
                self.assertEqual(environ['ZELIUM_THINLTO_MARK'], mark)
                self.assertEqual(before.call_args[0][1], 'windows')


@unittest.skipUnless(HAS_CI, 'no zelium CI package (ZELIUM_CI or the submodule)')
class ProfilesTest(unittest.TestCase):

    def test_later_layers_win_in_the_first_place(self):
        """As helium-windows' args with the profile's over them: an unchanged args.gn stays the
        same byte for byte"""
        text = profiles.merge({'a': '1', 'b': 'true'}, {'b': 'false', 'c': '"x"'})
        self.assertEqual(text.splitlines(), ['a=1', 'b=false', 'c="x"'])

    def test_profiles(self):
        self.assertEqual(profiles.PROFILES, ('official', 'fast'))

    def windows_args(self, profile, signing):
        helium = 'is_official_build=true\ntarget_cpu="x64"\n'
        environ = {'SIGNING': signing} if signing is not None else {}
        with mock.patch('scripts.gn.args', return_value=helium), \
                mock.patch.object(profiles.pgo, 'official_args', return_value={}), \
                mock.patch.dict(os.environ, environ), mock.patch('builtins.print'):
            if signing is None:
                os.environ.pop('SIGNING', None)
            return profiles.merge(profiles.windows_args(False, profile)).splitlines()

    def test_a_signed_release_compresses_its_own_installer_archive_fast(self):
        """Its installer archive is made again from the signed binaries with full compression
        (zelium_windows/packaging.py, repack), so the build's own may be fast"""
        self.assertIn('fast_archive_compression=true', self.windows_args('official', 'true'))
        for profile, signing in (('official', 'false'), ('official', None), ('fast', 'true')):
            with self.subTest(profile=profile, signing=signing):
                self.assertFalse([line for line in self.windows_args(profile, signing)
                                  if line.startswith('fast_archive_compression')])


if __name__ == '__main__':
    unittest.main()
