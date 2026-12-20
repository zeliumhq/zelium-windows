# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""The build profiles: helium-windows' own GN args, with a profile over them.

`official` is Helium's release configuration as helium-windows writes it (is_official_build,
ThinLTO, PGO), without debug info, and with Chromium's PGO profile when Helium publishes none
(see pgo.py). `fast` is for checking that zelium builds on Windows at all: no LTO, no PGO, no
symbols, not a component build, so setup.exe and the mini installer still package it. It is not
for release.

The args are merged as zelium_ci.gn_args does for Windows: an arg stays where it was first set,
`name=value`, so that an unchanged args.gn stays byte for byte the same.
"""

import os

from zelium_ci import gn_args

from . import pgo

PROFILES = ('official', 'fast')

# Helium's flags.gn has symbol_level=1: every object carries line tables, and the ThinLTO link
# of chrome.dll merges them into a large PDB, at a cost in RAM and disk a GitHub-hosted runner
# does not have. Zelium publishes no symbols and its packages leave PDBs out (filescfg skips them). Windows
# links with /DEBUG at symbol_level=0 too, so chrome.dll.pdb keeps the publics stream that the
# official build's resource allowlist is read from.
_OFFICIAL = {
    'symbol_level': '0',
    'blink_symbol_level': '0',
    'v8_symbol_level': '0',
}

_FAST = {
    'is_official_build': 'false',
    'is_component_build': 'false',
    'chrome_pgo_phase': '0',
    'symbol_level': '0',
    'blink_symbol_level': '0',
    'v8_symbol_level': '0',
    'dcheck_always_on': 'false',
}

# helium-windows enables its WinSparkle updater when these are set. It would offer Helium's
# updates to Zelium, so they never reach a zelium build.
UPDATER_ENV = ('WINSPARKLE_ED_KEY', 'WINSPARKLE_AUTHENTICODE_ORG')


def merge(*layers):
    """args.gn text of layers (texts or dicts), merged the Windows way: later values win"""
    return gn_args.format_args(gn_args.merge(*layers, order='first'), style='compact')


def windows_args(arm, profile):
    """Returns args.gn for a profile, starting from helium-windows' scripts/gn.py"""
    from scripts import SOURCE_TREE, gn  # helium-windows, on sys.path from zelium_windows

    if profile not in PROFILES:
        raise ValueError(f'unknown profile {profile!r}, expected one of {PROFILES}')
    for name in UPDATER_ENV:
        if os.environ.pop(name, None):
            print(f'Ignoring {name}: Helium\'s updater stays off in zelium builds', flush=True)

    # dev=True is helium-windows' component build without PGO; the fast profile overrides it.
    # dev=False also downloads Helium's PGO profile, when there is one.
    helium = gn.args(arm, dev=profile != 'official')
    if profile == 'official':
        flags = pgo.official_args(arm, gn_args.parse(helium), SOURCE_TREE)
        if not arm:
            # Keep PGO and ThinLTO. LLD can order equally weighted functions by the
            # order of profile records, changing chrome.dll across x64 builds.
            flags['enable_call_graph_profile_sort'] = 'false'
        if os.environ.get('SIGNING') == 'true':
            # A signed release (build-steps.yml's SIGNING) ships no installer archive of the
            # build's own: repack makes it again from the signed binaries with full compression,
            # so the build makes its own with 7-Zip's fastest setting, minutes sooner. Unsigned
            # packaging refuses a build with it (zelium_windows/packaging.py). Not in the ThinLTO
            # cache's salt, which only the link edges' flags are.
            flags['fast_archive_compression'] = 'true'
        return merge(helium, _OFFICIAL, flags)
    return merge(helium, _FAST)
