# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Zelium's Windows build, on top of helium-windows.

helium-windows (a submodule, pinned to the commit whose helium-chromium is the one zelium's
helium-linux pins) prepares, builds and packages Helium. This package adds zelium's own patches
and files to its source tree and packages the result as Zelium.

Importing it puts helium-windows' `scripts` package and helium-chromium's `utils` on sys.path, the
way helium-windows' own build.py finds them.
"""

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
HELIUM_WINDOWS = ROOT_DIR / 'helium-windows'
HELIUM_REPO = HELIUM_WINDOWS / 'helium-chromium'

# Windows-only zelium patches (quilt series), applied after zelium's own series.
WINDOWS_PATCHES = ROOT_DIR / 'patches'

# The zeliumhq/zelium checkout. CI checks it out here; ZELIUM_DIR points elsewhere.
ZELIUM_DIR = Path(os.environ.get('ZELIUM_DIR') or ROOT_DIR / 'zelium').resolve()

for _path in (HELIUM_REPO / 'utils', HELIUM_WINDOWS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
