#!/usr/bin/env python3
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Packages a finished Windows build as Zelium: installer, mini installer and portable zip.

    python package.py [--arch x64|arm64] [--output-dir DIR]
    python package.py [--arch x64|arm64] --prepare-signing --output-dir DIR
    python package.py [--arch x64|arm64] --repack SIGNED_DIR --output-dir DIR

Without an option it makes unsigned packages and their checksums. A signed release sets the
binaries to sign aside (--prepare-signing), and packages the signed ones (--repack); nothing here
signs (see zelium_windows/packaging.py). The package and repack actions pass the output directory
they upload.
"""

import argparse
from pathlib import Path

# Puts helium-windows, helium-chromium/utils and zelium's CI package on sys.path.
import zelium_windows  # pylint: disable=unused-import
from zelium_windows.packaging import package, prepare_signing, repack

from scripts import BUILD_DIR, OUT_DIR  # helium-windows, pylint: disable=wrong-import-order


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--build-outputs', type=Path, default=OUT_DIR)
    parser.add_argument('--output-dir', type=Path, default=BUILD_DIR / 'packages')
    parser.add_argument('--arch', choices=('x64', 'arm64'))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--prepare-signing', action='store_true',
                      help='set the binaries to sign aside in the output directory')
    mode.add_argument('--repack', type=Path, metavar='SIGNED_DIR',
                      help='package the signed binaries of this directory')
    args = parser.parse_args()

    if args.prepare_signing:
        prepare_signing(args.build_outputs, args.output_dir, args.arch)
        return
    if args.repack:
        output_dir = repack(args.build_outputs, args.repack, args.output_dir, args.arch)
    else:
        output_dir = package(args.build_outputs, args.output_dir, args.arch)
    for file in sorted(output_dir.iterdir()):
        print(f'{file.name}  {file.stat().st_size / 2**20:.1f} MiB')


if __name__ == '__main__':
    main()
