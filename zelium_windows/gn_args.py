# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""GN args of the Windows build: helium-windows' own, with a build profile over them.

`official` is Helium's release configuration as helium-windows writes it (is_official_build,
ThinLTO, PGO), without debug info, and with Chromium's PGO profile when Helium publishes none
(see pgo.py). `fast` is for checking that zelium builds on Windows at all: no LTO, no PGO, no
symbols, not a component build, so setup.exe and the mini installer still package it. It is not
for release.
"""

import os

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


def parse(text):
    """Returns the key = value assignments of args.gn text, in order, without comments"""
    args = {}
    for line in text.splitlines():
        line = line.split('#', 1)[0].strip()
        if line:
            key, _, value = line.partition('=')
            args[key.strip()] = value.strip()
    return args


def merge(*layers):
    """Merges args.gn texts or dicts by key; later ones win (GN rejects a second assignment)"""
    args = {}
    for layer in layers:
        args.update(parse(layer) if isinstance(layer, str) else layer)
    return ''.join(f'{key}={value}\n' for key, value in args.items())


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
        flags = pgo.official_args(arm, parse(helium), SOURCE_TREE)
        if not arm:
            # Keep PGO and ThinLTO. LLD can order equally weighted functions by the
            # order of profile records, changing chrome.dll across x64 builds.
            flags['enable_call_graph_profile_sort'] = 'false'
        return merge(helium, _OFFICIAL, flags)
    return merge(helium, _FAST)
