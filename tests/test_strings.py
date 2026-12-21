# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of zelium_windows/strings.py: how the build runs zelium's apply_i18n.py.

    python3 -m unittest discover -s tests
"""

import json
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# pylint: disable=wrong-import-position
from zelium_windows import HELIUM_REPO, strings  # noqa: E402

# Stand-ins for zelium's scripts/apply_i18n.py: they find helium-chromium the way the real one
# does and record what they were run with. This part is the same in all of them.
_FAKE_COMMON = textwrap.dedent('''\
    import argparse
    import json
    import os
    import sys
    from pathlib import Path

    ROOT = Path(__file__).resolve().parent.parent
    HELIUM = ROOT / 'helium-linux' / 'helium-chromium'


    def record(tree, helium, helium_i18n):
        (tree / 'record.json').write_text(json.dumps({
            'helium': str(helium),
            'helium_i18n': str(helium_i18n),
            'argv': sys.argv,
            'utf8_mode': sys.flags.utf8_mode,
            'stdout': sys.stdout.encoding,
        }), encoding='utf-8')
        print('Zelium в дереве: 你好', flush=True)
        sys.exit(int(os.environ.get('FAKE_EXIT', '0')))
''')

# zelium's since 2026-12-21: helium-chromium from --helium, helium-linux's by default.
FAKE_APPLY_I18N = _FAKE_COMMON + textwrap.dedent('''\


    def main():
        parser = argparse.ArgumentParser()
        parser.add_argument('--tree', type=Path, required=True)
        parser.add_argument('--helium', type=Path, default=HELIUM)
        args = parser.parse_args()
        record(args.tree, args.helium, args.helium / 'i18n')


    if __name__ == '__main__':
        main()
''')

# zelium's before: helium-chromium from the globals HELIUM and HELIUM_I18N only.
FAKE_APPLY_I18N_GLOBALS = _FAKE_COMMON + textwrap.dedent('''\
    HELIUM_I18N = HELIUM / 'i18n'


    def main():
        tree = Path(sys.argv[sys.argv.index('--tree') + 1])
        record(tree, HELIUM, HELIUM_I18N)


    if __name__ == '__main__':
        main()
''')

# One that finds helium-chromium neither way.
FAKE_APPLY_I18N_NEITHER = FAKE_APPLY_I18N.replace(
    "    parser.add_argument('--helium', type=Path, default=HELIUM)\n", '')
assert FAKE_APPLY_I18N_NEITHER != FAKE_APPLY_I18N


class ZeliumCheckout:
    """A temporary zelium checkout with a stand-in apply_i18n.py, and a tree beside it"""

    def __init__(self, script=FAKE_APPLY_I18N, helium_submodule=False):
        # pylint: disable-next=consider-using-with
        self._temp = tempfile.TemporaryDirectory(prefix='zelium-strings-test-')
        root = Path(self._temp.name)
        self.zelium = root / 'zelium'
        self.tree = root / 'src'
        self.tree.mkdir()
        if script is not None:
            (self.zelium / 'scripts').mkdir(parents=True)
            (self.zelium / 'scripts' / 'apply_i18n.py').write_text(script, encoding='utf-8')
        # Without a checked-out submodule, as actions/checkout leaves it: an empty directory.
        (self.zelium / 'helium-linux').mkdir(parents=True, exist_ok=True)
        if helium_submodule:
            i18n = self.zelium / 'helium-linux' / 'helium-chromium' / 'i18n'
            i18n.mkdir(parents=True)
            (i18n / 'source.gen.json').write_text('[]', encoding='utf-8')

    def record(self):
        return json.loads((self.tree / 'record.json').read_text(encoding='utf-8'))

    def close(self):
        self._temp.cleanup()


class HeliumForTest(unittest.TestCase):

    def test_without_the_submodule_helium_windows(self):
        checkout = ZeliumCheckout()
        self.addCleanup(checkout.close)
        self.assertEqual(strings.helium_for(checkout.zelium), HELIUM_REPO)

    def test_with_the_submodule_zeliums_own(self):
        checkout = ZeliumCheckout(helium_submodule=True)
        self.addCleanup(checkout.close)
        self.assertEqual(strings.helium_for(checkout.zelium),
                         checkout.zelium / 'helium-linux' / 'helium-chromium')


class TakesHeliumOptionTest(unittest.TestCase):

    def test_which_scripts(self):
        for name, script, expected in (('current', FAKE_APPLY_I18N, True),
                                       ('older', FAKE_APPLY_I18N_GLOBALS, False),
                                       ('neither', FAKE_APPLY_I18N_NEITHER, True)):
            checkout = ZeliumCheckout(script)
            self.addCleanup(checkout.close)
            with self.subTest(name):
                self.assertEqual(
                    strings.takes_helium_option(checkout.zelium / 'scripts' / 'apply_i18n.py'),
                    expected)


class ApplyTranslationsTest(unittest.TestCase):

    def assert_ran_in_utf8(self, record):
        # Warnings that quote a translation print in any language, in Windows too.
        self.assertEqual(record['utf8_mode'], 1)
        self.assertEqual(record['stdout'].lower().replace('-', ''), 'utf8')

    def test_runs_apply_i18n_with_helium_windows_helium(self):
        checkout = ZeliumCheckout()
        self.addCleanup(checkout.close)
        strings.apply_translations(checkout.tree, checkout.zelium)
        record = checkout.record()
        self.assertEqual(Path(record['helium']), HELIUM_REPO)
        self.assertEqual(Path(record['helium_i18n']), HELIUM_REPO / 'i18n')
        self.assertEqual(Path(record['argv'][0]), checkout.zelium / 'scripts' / 'apply_i18n.py')
        self.assertEqual(record['argv'][1:],
                         ['--helium', str(HELIUM_REPO), '--tree',
                          str(checkout.tree.resolve())])
        self.assert_ran_in_utf8(record)

    def test_runs_apply_i18n_with_zeliums_own_helium(self):
        checkout = ZeliumCheckout(helium_submodule=True)
        self.addCleanup(checkout.close)
        strings.apply_translations(checkout.tree, checkout.zelium)
        self.assertEqual(Path(checkout.record()['helium']),
                         checkout.zelium / 'helium-linux' / 'helium-chromium')

    def test_older_apply_i18n_gets_helium_windows_helium_in_its_globals(self):
        checkout = ZeliumCheckout(FAKE_APPLY_I18N_GLOBALS)
        self.addCleanup(checkout.close)
        strings.apply_translations(checkout.tree, checkout.zelium)
        record = checkout.record()
        self.assertEqual(Path(record['helium']), HELIUM_REPO)
        self.assertEqual(Path(record['helium_i18n']), HELIUM_REPO / 'i18n')
        self.assertEqual(Path(record['argv'][0]), checkout.zelium / 'scripts' / 'apply_i18n.py')
        self.assertEqual(record['argv'][1:], ['--tree', str(checkout.tree.resolve())])
        self.assert_ran_in_utf8(record)

    def test_older_apply_i18n_with_zeliums_own_helium(self):
        checkout = ZeliumCheckout(FAKE_APPLY_I18N_GLOBALS, helium_submodule=True)
        self.addCleanup(checkout.close)
        strings.apply_translations(checkout.tree, checkout.zelium)
        self.assertEqual(Path(checkout.record()['helium']),
                         checkout.zelium / 'helium-linux' / 'helium-chromium')

    def test_failure_raises(self):
        for script in (FAKE_APPLY_I18N, FAKE_APPLY_I18N_GLOBALS):
            checkout = ZeliumCheckout(script)
            self.addCleanup(checkout.close)
            with self.subTest(older=script is FAKE_APPLY_I18N_GLOBALS):
                with mock.patch.dict('os.environ', {'FAKE_EXIT': '1'}):
                    with self.assertRaisesRegex(strings.TranslationError, 'exit code 1'):
                        strings.apply_translations(checkout.tree, checkout.zelium)

    def test_script_that_finds_helium_otherwise_fails(self):
        checkout = ZeliumCheckout(FAKE_APPLY_I18N_NEITHER)
        self.addCleanup(checkout.close)
        with self.assertRaisesRegex(strings.TranslationError, 'exit code 2'):
            strings.apply_translations(checkout.tree, checkout.zelium)
        self.assertFalse((checkout.tree / 'record.json').exists())

    def test_older_zelium_gets_heliums_translations(self):
        checkout = ZeliumCheckout(script=None)
        self.addCleanup(checkout.close)
        heliums = mock.Mock()
        i18n_apply = types.ModuleType('i18n_apply')
        i18n_apply.apply_translations = heliums
        with mock.patch.dict(sys.modules, {'i18n_apply': i18n_apply}):
            strings.apply_translations(checkout.tree, checkout.zelium)
        heliums.assert_called_once_with(checkout.tree)


class MissingTranslationsTest(unittest.TestCase):

    def test_lists_the_missing_ones(self):
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp)
            app = tree / 'chrome' / 'app'
            (app / 'resources').mkdir(parents=True)
            (app / 'zelium_strings.grd').write_text(
                textwrap.dedent('''\
                    <?xml version="1.0" encoding="utf-8"?>
                    <grit base_dir="." latest_public_release="0" current_release="1">
                      <translations>
                        <file path="resources/zelium_strings_cs.xtb" lang="cs" />
                        <file path="resources/zelium_strings_de.xtb" lang="de" />
                        <file path="../../third_party/other_ru.xtb" lang="ru" />
                      </translations>
                      <release seq="1"><messages /></release>
                    </grit>
                '''),
                encoding='utf-8')
            (app / 'resources' / 'zelium_strings_de.xtb').write_text('', encoding='utf-8')
            self.assertEqual(strings.missing_translations(tree, ['chrome/app/zelium_strings.grd']),
                             [('chrome/app/zelium_strings.grd',
                               'chrome/app/resources/zelium_strings_cs.xtb'),
                              ('chrome/app/zelium_strings.grd', 'third_party/other_ru.xtb')])


if __name__ == '__main__':
    unittest.main()
