# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of zelium_windows/branding.py: how the build runs zelium's apply_branding.py.

    python3 -m unittest discover -s tests
"""

import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# pylint: disable=wrong-import-position
from zelium_windows import branding  # noqa: E402

# A stand-in for zelium's scripts/apply_branding.py: writes its one argument into the tree, or
# fails when the tree asks it to.
FAKE_APPLY_BRANDING = textwrap.dedent('''\
    import sys
    from pathlib import Path

    tree = Path(sys.argv[1])
    if (tree / 'fail').exists():
        sys.exit(3)
    (tree / 'branded').write_text(sys.argv[1], encoding='utf-8')
''')


class ApplyBrandingTest(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.addCleanup(temp.cleanup)
        self.tree = Path(temp.name) / 'src'
        self.tree.mkdir()
        self.zelium = Path(temp.name) / 'zelium'
        (self.zelium / 'scripts').mkdir(parents=True)

    def test_runs_zeliums_script_over_the_tree(self):
        (self.zelium / branding.APPLY_BRANDING).write_text(FAKE_APPLY_BRANDING, encoding='utf-8')
        branding.apply_branding(self.tree, self.zelium)
        self.assertEqual((self.tree / 'branded').read_text(encoding='utf-8'),
                         str(self.tree.resolve()))

    def test_a_failing_script_raises(self):
        (self.zelium / branding.APPLY_BRANDING).write_text(FAKE_APPLY_BRANDING, encoding='utf-8')
        (self.tree / 'fail').touch()
        with self.assertRaisesRegex(branding.BrandingError, 'exit code 3'):
            branding.apply_branding(self.tree, self.zelium)

    def test_a_zelium_without_the_script_keeps_heliums_logo(self):
        branding.apply_branding(self.tree, self.zelium)
        self.assertEqual(list(self.tree.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
