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

# A stand-in for zelium's scripts/apply_i18n.py: it finds helium-chromium the way the real one
# does and records what it was run with.
FAKE_APPLY_I18N = textwrap.dedent('''\
    import json
    import os
    import sys
    from pathlib import Path

    ROOT = Path(__file__).resolve().parent.parent
    HELIUM = ROOT / 'helium-linux' / 'helium-chromium'
    HELIUM_I18N = HELIUM / 'i18n'

    def main():
        tree = Path(sys.argv[sys.argv.index('--tree') + 1])
        (tree / 'record.json').write_text(json.dumps({
            'helium': str(HELIUM),
            'helium_i18n': str(HELIUM_I18N),
            'argv': sys.argv,
            'utf8_mode': sys.flags.utf8_mode,
            'stdout': sys.stdout.encoding,
        }), encoding='utf-8')
        print('Zelium в дереве: 你好', flush=True)
        sys.exit(int(os.environ.get('FAKE_EXIT', '0')))

    if __name__ == '__main__':
        main()
''')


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


class ApplyTranslationsTest(unittest.TestCase):

    def test_runs_apply_i18n_with_helium_windows_helium(self):
        checkout = ZeliumCheckout()
        self.addCleanup(checkout.close)
        strings.apply_translations(checkout.tree, checkout.zelium)
        record = checkout.record()
        self.assertEqual(Path(record['helium']), HELIUM_REPO)
        self.assertEqual(Path(record['helium_i18n']), HELIUM_REPO / 'i18n')
        self.assertEqual(Path(record['argv'][0]), checkout.zelium / 'scripts' / 'apply_i18n.py')
        self.assertEqual(record['argv'][1:], ['--tree', str(checkout.tree.resolve())])
        # Warnings that quote a translation print in any language, in Windows too.
        self.assertEqual(record['utf8_mode'], 1)
        self.assertEqual(record['stdout'].lower().replace('-', ''), 'utf8')

    def test_runs_apply_i18n_with_zeliums_own_helium(self):
        checkout = ZeliumCheckout(helium_submodule=True)
        self.addCleanup(checkout.close)
        strings.apply_translations(checkout.tree, checkout.zelium)
        self.assertEqual(Path(checkout.record()['helium']),
                         checkout.zelium / 'helium-linux' / 'helium-chromium')

    def test_failure_raises(self):
        checkout = ZeliumCheckout()
        self.addCleanup(checkout.close)
        with mock.patch.dict('os.environ', {'FAKE_EXIT': '1'}):
            with self.assertRaisesRegex(strings.TranslationError, 'exit code 1'):
                strings.apply_translations(checkout.tree, checkout.zelium)

    def test_script_that_finds_helium_otherwise_fails(self):
        checkout = ZeliumCheckout(FAKE_APPLY_I18N.replace('HELIUM_I18N', 'HELIUM_STRINGS'))
        self.addCleanup(checkout.close)
        with self.assertRaises(strings.TranslationError):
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
