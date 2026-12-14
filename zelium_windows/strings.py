# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""The rewrites helium-windows runs over the patched tree, without Helium's renaming.

helium-windows' `source.substitute()` runs three: domain substitution, name substitution and
Helium's translations. zelium's Windows build runs the first and the last and leaves out the
name substitution:

- zelium names the browser where grit writes a string out (zelium's branding patch, see its
  docs/product-name.md), and its Linux build never renames the .grd files. Helium's renaming
  would only turn Chromium into Helium on the way to Zelium, and the two platforms would get
  their strings by different routes.
- It also turns every chrome:// in a string into helium://, a scheme zelium no longer has: 19
  addresses in settings, policy and management pages would open nothing, two of them links.

Without it the .grd and .xtb files keep Chromium's text and ids. Helium's translations are added
as helium-windows adds them: of Helium's 349, the 3 written for a text Helium only renamed (the
memory saver, energy saver and preload descriptions) are then not used and show in English,
as do the strings zelium rewrote itself.
"""

from . import HELIUM_REPO

DOMAIN_REGEXES = HELIUM_REPO / 'domain_regex.list'
DOMAIN_FILES = HELIUM_REPO / 'domain_substitution.list'


def substitute(tree, domain_files=DOMAIN_FILES):
    """Domain substitution over the files listed in domain_files, then Helium's translations"""
    # helium-chromium/utils, on sys.path through zelium_windows.
    import domain_substitution  # pylint: disable=import-outside-toplevel
    import i18n_apply  # pylint: disable=import-outside-toplevel

    domain_substitution.apply_substitution(DOMAIN_REGEXES, domain_files, tree, None)
    i18n_apply.apply_translations(tree)
