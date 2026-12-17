# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""zelium's logo over Helium's, written by zelium's own scripts/apply_branding.py.

helium-windows' resources (its source.copy_resources()) put Helium's logo in the tree: its .ico
files and helium-chromium's shared resources. zelium's apply_branding.py then writes zelium's over
them and over the Chromium logo Helium leaves (the Start menu tiles), from the list in zelium's
branding/resources.txt, as zelium's Linux build does (zelium's docs/branding.md). A zelium from
before apply_branding.py (2026-12-16) keeps Helium's logo.
"""

import os
import subprocess
import sys
from pathlib import Path

APPLY_BRANDING = Path('scripts') / 'apply_branding.py'


class BrandingError(RuntimeError):
    """zelium's apply_branding.py failed"""


def apply_branding(tree, zelium_dir):
    """Writes zelium's logo into tree. Raises BrandingError when apply_branding.py fails."""
    script = Path(zelium_dir) / APPLY_BRANDING
    if not script.is_file():
        print(f'No {APPLY_BRANDING} in {zelium_dir}: Helium\'s logo', flush=True)
        return
    env = {**os.environ, 'PYTHONUTF8': '1'}
    result = subprocess.run([sys.executable, str(script), str(Path(tree).resolve())], env=env,
                            check=False)
    if result.returncode:
        raise BrandingError(f'{script} failed with exit code {result.returncode}')
