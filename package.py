#!/usr/bin/env python3
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Packages a finished Windows build as Zelium: installer, mini installer and portable zip.

    python package.py [--arch x64|arm64] [--output-dir DIR]

Signs when signing credentials are in the environment (see zelium_windows/packaging.py) and
makes unsigned packages otherwise. In GitHub Actions the output directory is written to the
step output `artifacts`.
"""

import argparse
import os
from pathlib import Path

# Puts helium-windows and helium-chromium/utils on sys.path.
import zelium_windows  # pylint: disable=unused-import
from zelium_windows.packaging import package

from scripts import BUILD_DIR, OUT_DIR  # helium-windows, pylint: disable=wrong-import-order


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--build-outputs', type=Path, default=OUT_DIR)
    parser.add_argument('--output-dir', type=Path, default=BUILD_DIR / 'packages')
    parser.add_argument('--arch', choices=('x64', 'arm64'))
    args = parser.parse_args()

    output_dir = package(args.build_outputs, args.output_dir, args.arch)
    for file in sorted(output_dir.iterdir()):
        print(f'{file.name}  {file.stat().st_size / 2**20:.1f} MiB')
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as out:
            out.write(f'artifacts={output_dir}\n')


if __name__ == '__main__':
    main()
