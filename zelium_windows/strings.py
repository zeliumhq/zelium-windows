# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""The string rewrites of the Windows build: Helium's domain substitution and zelium's translations.

helium-windows' `source.substitute()` runs three: domain substitution, name substitution and
Helium's translations (helium-chromium's utils/i18n_apply.py). zelium's Windows build runs the
domain substitution, leaves out the name substitution, and writes the translations with zelium's
own scripts/apply_i18n.py, as zelium's Linux build does (zelium's docs/translations.md).

Why not the name substitution:

- zelium names the browser where grit writes a string out (zelium's branding patch, see its
  docs/product-name.md), and its Linux build never renames the .grd files. Helium's renaming
  would only turn Chromium into Helium on the way to Zelium, and the two platforms would get
  their strings by different routes.
- It also turns every chrome:// in a string into helium://, a scheme zelium no longer has: 19
  addresses in settings, policy and management pages would open nothing, two of them links.

Without it the .grd and .xtb files keep Chromium's text and ids. apply_i18n.py finds Helium's
translations by message name instead of by the id of Helium's renamed text, adds the ones of the
messages zelium's patches change, and writes chrome/app/resources/zelium_strings_<lang>.xtb, which
zelium's zelium_strings.grd lists: grit stops the build when one of them is missing.

apply_i18n.py reads Helium's translations and tools from zelium's helium-linux submodule
(helium-linux/helium-chromium), which CI does not check out. It then gets helium-windows'
helium-chromium instead, the same commit (tools/align.py check), with --helium PATH. The zelium
being built can be older than that option, which came on 2026-12-21 (zelium aa48e7c): such an
apply_i18n.py reads helium-chromium from its globals HELIUM and HELIUM_I18N only, so it runs
through

    python -m zelium_windows.strings SCRIPT HELIUM_CHROMIUM [ARGS...]

which runs zelium's apply_i18n.py (SCRIPT) with ARGS and HELIUM_CHROMIUM as its helium-chromium.
A zelium from before apply_i18n.py (2026-12-15) gets Helium's translations from i18n_apply.py,
as helium-windows writes them.
"""

import importlib.util
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from . import HELIUM_REPO, ROOT_DIR

DOMAIN_REGEXES = HELIUM_REPO / 'domain_regex.list'
DOMAIN_FILES = HELIUM_REPO / 'domain_substitution.list'

# In a zelium checkout: its translation script, and the helium-chromium that script reads.
APPLY_I18N = Path('scripts') / 'apply_i18n.py'
ZELIUM_HELIUM = Path('helium-linux') / 'helium-chromium'

# The globals through which an apply_i18n.py older than its --helium finds helium-chromium. Every
# later one has no HELIUM_I18N.
_HELIUM_GLOBALS = ('HELIUM', 'HELIUM_I18N')
_HELIUM_I18N_GLOBAL = re.compile(r'^HELIUM_I18N\s*=', re.MULTILINE)


class TranslationError(RuntimeError):
    """zelium's apply_i18n.py failed"""


def substitute(tree, zelium_dir, domain_files=DOMAIN_FILES):
    """Domain substitution over the files listed in domain_files, then the translations"""
    # helium-chromium/utils, on sys.path through zelium_windows.
    import domain_substitution  # pylint: disable=import-outside-toplevel

    domain_substitution.apply_substitution(DOMAIN_REGEXES, domain_files, tree, None)
    apply_translations(tree, zelium_dir)


def helium_for(zelium_dir):
    """The helium-chromium for apply_i18n.py: zelium's own when its submodule is checked out,
    else helium-windows'"""
    own = Path(zelium_dir) / ZELIUM_HELIUM
    if (own / 'i18n' / 'source.gen.json').is_file():
        return own
    return HELIUM_REPO


def takes_helium_option(script):
    """Whether zelium's apply_i18n.py takes its helium-chromium with --helium: every one but those
    that still read it from the global HELIUM_I18N"""
    return not _HELIUM_I18N_GLOBAL.search(Path(script).read_text(encoding='utf-8'))


def apply_i18n_command(tree, zelium_dir):
    """The command that runs zelium's apply_i18n.py over tree"""
    script = Path(zelium_dir) / APPLY_I18N
    helium = str(helium_for(zelium_dir))
    tree = str(Path(tree).resolve())
    if takes_helium_option(script):
        return [sys.executable, str(script), '--helium', helium, '--tree', tree]
    return [sys.executable, '-m', __name__, str(script), helium, '--tree', tree]


def apply_translations(tree, zelium_dir):
    """Writes Helium's and zelium's translations into the .xtb files of tree.

    Raises TranslationError when zelium's apply_i18n.py fails."""
    script = Path(zelium_dir) / APPLY_I18N
    if not script.is_file():
        import i18n_apply  # pylint: disable=import-outside-toplevel

        print(f'No {APPLY_I18N} in {zelium_dir}: Helium\'s translations with i18n_apply.py',
              flush=True)
        i18n_apply.apply_translations(tree)
        return
    # Python's output in Windows is in the ANSI code page when it is not a console, which has no
    # letters for most of the languages a warning of the script may quote.
    env = {**os.environ, 'PYTHONUTF8': '1'}
    env['PYTHONPATH'] = os.pathsep.join(filter(None, [str(ROOT_DIR), env.get('PYTHONPATH')]))
    result = subprocess.run(apply_i18n_command(tree, zelium_dir), env=env, check=False)
    if result.returncode:
        raise TranslationError(f'{script} failed with exit code {result.returncode}')


def missing_translations(tree, grd_paths):
    """(.grd, .xtb) for each .xtb file that a .grd's <translations> lists and tree does not have.

    grit stops the build at the first such file. Paths are relative to tree, with /."""
    tree = Path(tree)
    missing = []
    for grd in grd_paths:
        grd_path = tree / grd
        for node in ET.parse(grd_path).getroot().iter('file'):
            path = node.get('path', '')
            if path.endswith('.xtb') and not (grd_path.parent / path).is_file():
                xtb = os.path.normpath(grd_path.parent / path)
                missing.append((Path(grd).as_posix(), Path(os.path.relpath(xtb, tree)).as_posix()))
    return missing


def _run_apply_i18n(argv):
    """Runs an apply_i18n.py older than its --helium (argv[0]) with argv[2:], its helium-chromium
    set to argv[1]"""
    if len(argv) < 2:
        sys.exit('usage: python -m zelium_windows.strings SCRIPT HELIUM_CHROMIUM [ARGS...]')
    script, helium = Path(argv[0]), Path(argv[1])
    spec = importlib.util.spec_from_file_location('apply_i18n', script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    missing = [name for name in _HELIUM_GLOBALS if not hasattr(module, name)]
    if missing:
        sys.exit(f'{script} has no {" or ".join(missing)}: zelium_windows/strings.py has to learn '
                 'how it finds helium-chromium now')
    module.HELIUM = helium
    module.HELIUM_I18N = helium / 'i18n'
    sys.argv = [str(script), *argv[2:]]
    module.main()


if __name__ == '__main__':
    _run_apply_i18n(sys.argv[1:])
