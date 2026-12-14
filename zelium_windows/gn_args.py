# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""GN args of the Windows build: helium-windows' own, with a build profile over them.

`official` is Helium's release configuration as helium-windows writes it (is_official_build,
ThinLTO, Helium's PGO profile when one is published). `fast` is for checking that zelium builds
on Windows at all: no LTO, no PGO, no symbols, not a component build, so setup.exe and the mini
installer still package it. It is not for release.
"""

import os

PROFILES = ('official', 'fast')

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
    from scripts import gn  # helium-windows, on sys.path from zelium_windows

    if profile not in PROFILES:
        raise ValueError(f'unknown profile {profile!r}, expected one of {PROFILES}')
    for name in UPDATER_ENV:
        if os.environ.pop(name, None):
            print(f'Ignoring {name}: Helium\'s updater stays off in zelium builds', flush=True)

    # dev=True is helium-windows' component build without PGO; the fast profile overrides it.
    helium = gn.args(arm, dev=profile != 'official')
    if profile == 'official':
        return merge(helium)
    return merge(helium, _FAST)
