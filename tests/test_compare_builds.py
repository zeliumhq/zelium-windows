# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.

import contextlib
import io
import unittest

from tools.compare_builds import compare


class BuildComparisonTest(unittest.TestCase):
    def test_outer_only_payload_only_and_missing_files(self):
        same = {'packages': {'setup.exe': 'a'}, 'installed': {'chrome.dll': 'b'}}
        changed = [
            {**same, 'packages': {'setup.exe': 'different'}},
            {**same, 'installed': {'chrome.dll': 'different'}},
            {**same, 'installed': {}},
            {**same, 'installed': {'chrome.dll': 'b', 'added.dll': 'c'}},
        ]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(compare(same, same), 0)
            for other in changed:
                with self.subTest(other=other):
                    self.assertEqual(compare(same, other), 1)
