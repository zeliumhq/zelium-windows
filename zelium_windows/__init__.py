# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Zelium's Windows build, on top of helium-windows.

helium-windows (a submodule, pinned to the commit whose helium-chromium is the one zelium's
helium-linux pins) prepares, builds and packages Helium. This package adds zelium's own patches
and files to its source tree and packages the result as Zelium.

Importing it puts helium-windows' `scripts` package and helium-chromium's `utils` on sys.path, the
way helium-windows' own build.py finds them, and zelium's CI package (`zelium_ci`, which the Linux
and Windows builds share) from CI_DIR.
"""

import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
HELIUM_WINDOWS = ROOT_DIR / 'helium-windows'
HELIUM_REPO = HELIUM_WINDOWS / 'helium-chromium'

# Windows-only zelium patches (quilt series), applied after zelium's own series.
WINDOWS_PATCHES = ROOT_DIR / 'patches'

# The zeliumhq/zelium checkout whose patches and files the build applies. CI checks the commit it
# builds out here; ZELIUM_DIR points elsewhere.
ZELIUM_DIR = Path(os.environ.get('ZELIUM_DIR') or ROOT_DIR / 'zelium').resolve()

# zelium's CI package, ci/ of the zelium commit that the zelium submodule pins: in CI the checkout
# of .github/actions/zelium-ci (ZELIUM_CI), never the zelium being built; elsewhere the
# submodule's (git submodule update --init --checkout zelium).
CI_DIR = Path(os.environ.get('ZELIUM_CI') or ROOT_DIR / 'zelium' / 'ci').resolve()

for _path in (CI_DIR, HELIUM_REPO / 'utils', HELIUM_WINDOWS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
