# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of what the workflows and composite actions guarantee, and of their scripts.

zelium's CI package (ci/zelium_ci of the zelium commit the submodule pins) does the work: these
check that this repository runs it as it should. The tests that run its commands look for it in
ZELIUM_CI, else in the submodule's checkout, and are skipped without it.

    python3 -m unittest discover -s tests
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

# pylint: disable=wrong-import-position
from zelium_windows import CI_DIR  # noqa: E402

GITHUB_DIR = ROOT_DIR / '.github'
WORKFLOWS = GITHUB_DIR / 'workflows'
ACTIONS = GITHUB_DIR / 'actions'
MAIN_YML = WORKFLOWS / 'main.yml'
BUILD_STEPS_YML = WORKFLOWS / 'build-steps.yml'
SHARD_YML = WORKFLOWS / 'warm-helium-shard.yml'
STAGE_DIR = ACTIONS / 'stage'
LOADER_DIR = ACTIONS / 'zelium-ci'
ZELIUM_CI = CI_DIR / 'zelium_ci'

RUN_KEY = re.compile(r'^(?P<indent> *)(?P<item>- )?run: ?(?P<value>.*)$')


def has_ci_package():
    return (ZELIUM_CI / '__main__.py').is_file()


def run_blocks(text):
    """The `run:` scripts of a workflow or action, as (line number, script) pairs"""
    lines = text.splitlines()
    blocks = []
    for number, line in enumerate(lines):
        match = RUN_KEY.match(line)
        if not match:
            continue
        value = match['value']
        if value and value[0] not in '|>':
            blocks.append((number + 1, value))
            continue
        indent = len(match['indent']) + (2 if match['item'] else 0)
        script = []
        for following in lines[number + 1:]:
            if following.strip() and len(following) - len(following.lstrip(' ')) <= indent:
                break
            script.append(following)
        blocks.append((number + 1, '\n'.join(script)))
    return blocks


def jobs(text):
    """The jobs of a workflow by name, each as its text"""
    found = {}
    name = None
    for line in text.split('\njobs:\n', 1)[-1].splitlines():
        match = re.match(r'^  ([A-Za-z0-9_-]+):$', line)
        if match:
            name = match[1]
            found[name] = []
        elif name and line and not line.startswith('  '):
            name = None
        if name:
            found[name].append(line)
    return {name: '\n'.join(lines) for name, lines in found.items()}


def steps(text, indent=4):
    """The steps of an action (or, indented by 6, of a job) by name, each as its text"""
    found = {}
    for block in re.split(rf'\n(?= {{{indent}}}- name: )', text)[1:]:
        found[block.split('\n', 1)[0].split('- name: ', 1)[1].strip()] = block
    return found


def step_script(text, name):
    """The `run:` script of the step called name"""
    step = text.split(f'- name: {name}\n', 1)[1]
    step = re.split(r'\n {4,6}- (?:name|uses): ', step, maxsplit=1)[0]
    return run_blocks(step)[0][1]


def condition(step):
    """A step's `if:`, on one line"""
    match = re.search(r'^ {6,8}if: (>-\n(?: {8,10}.*\n)+|.*\n)', step + '\n', re.MULTILINE)
    return ' '.join(match[1].replace('>-', '').split()) if match else None


def output_value(text, name):
    """The expression in ${{ }} of an action's output, on one line"""
    text = text.split('\noutputs:\n', 1)[1].split('\nruns:\n', 1)[0] + '\n'
    block = re.search(r'^  ' + re.escape(name) + r':\n((?:    .*\n)+)', text, re.MULTILINE)
    if not block:
        return None
    value = re.search(r'^    value: (>-\n(?:      .*\n)+|.*\n)', block[1], re.MULTILINE)
    if not value:
        return None
    expression = ' '.join(value[1].replace('>-', '').split())
    match = re.fullmatch(r'\$\{\{ (.*) \}\}', expression)
    return match[1] if match else None


def step_id(step):
    match = re.search(r'^      id: (\S+)$', step, re.MULTILINE)
    return match[1] if match else None


def bash_script(script, env, cwd=None):
    bash = shutil.which('bash')
    if not bash:
        raise unittest.SkipTest('no bash')
    return subprocess.run([bash, '-eo', 'pipefail', '-c', script], env=env, cwd=cwd,
                          capture_output=True, text=True, check=False)


class RunnerTest(unittest.TestCase):
    """The Windows jobs run on the one GitHub-hosted runner label main.yml was given"""

    def setUp(self):
        self.main = MAIN_YML.read_text()

    def test_only_github_images_write(self):
        match = re.search(r'^ *([^\n]*)\) hosted=true ;;$', self.main, re.MULTILINE)
        self.assertIsNotNone(match, 'main.yml has no "...) hosted=true ;;" case')
        labels = tuple(label.strip() for label in match[1].split('|'))
        self.assertEqual(labels, ('windows-2025', 'windows-2022', 'windows-latest', 'windows-11-arm'))

    def test_one_label(self):
        build_steps = BUILD_STEPS_YML.read_text()
        self.assertNotIn('fromJSON(inputs.runs-on)', build_steps)
        for path in sorted(WORKFLOWS.glob('*.yml')):
            with self.subTest(file=path.name):
                self.assertNotRegex(path.read_text(), r'runs-on: .*(self-hosted|\[)')
                self.assertNotIn('HOSTED_RUNNERS', path.read_text())
                self.assertNotIn('job-minutes', path.read_text().split('\njobs:\n', 1)[0])
        runs_on = set(re.findall(r'^    runs-on: (.*)$', build_steps, re.MULTILINE))
        self.assertEqual(runs_on, {'${{ inputs.runs-on }}', 'ubuntu-latest', 'windows-2025'})
        # The signing jobs, which run no build code, on a standard image of their own.
        self.assertEqual(sorted(name for name, job in jobs(build_steps).items()
                                if '    runs-on: windows-2025\n' in job),
                         ['sign', 'sign-installers'])
        self.assertEqual(self.main.count('      runs-on: ${{ inputs.runner }}\n'), 2)

    def test_runner_must_be_one_label(self):
        script = step_script(self.main, 'Check the inputs')
        env = {'PATH': os.environ['PATH'], 'PROFILE': 'official', 'DO_RELEASE': 'false',
               'CONFLICT': 'false', 'REPRO': 'false', 'ARCH': 'x64'}
        for runner, accepted in (('windows-2025', True), ('windows-11-arm', True),
                                 ('zelium-windows-16-core', True), ('', False),
                                 ('["self-hosted","windows","x64"]', False),
                                 ('windows-2025 self-hosted', False)):
            with self.subTest(runner=runner):
                result = bash_script(script, {**env, 'RUNNER': runner})
                self.assertEqual(result.returncode == 0, accepted, result.stdout)


class SubmoduleTest(unittest.TestCase):
    """The CI package comes from the commit the zelium submodule pins, and from nothing else"""

    def test_gitmodules(self):
        text = (ROOT_DIR / '.gitmodules').read_text()
        block = text.split('[submodule "zelium"]\n', 1)[1].split('[submodule', 1)[0]
        self.assertIn('\tpath = zelium\n', block)
        self.assertIn('\turl = https://github.com/zeliumhq/zelium.git\n', block)
        # Checkouts with submodules leave it alone: the zelium a job builds goes there.
        self.assertIn('\tupdate = none\n', block)

    def test_gitlink(self):
        git = shutil.which('git')
        if not git or not (ROOT_DIR / '.git').exists():
            self.skipTest('not a git checkout')
        entry = subprocess.run([git, '-C', str(ROOT_DIR), 'ls-files', '--stage', 'zelium'],
                               capture_output=True, text=True, check=False).stdout
        self.assertRegex(entry, r'^160000 [0-9a-f]{40} 0\tzelium\n$')

    def test_loader_reads_the_gitlink_of_the_workspace_commit(self):
        script = run_blocks((LOADER_DIR / 'action.yml').read_text())[0][1]
        self.assertIn('rev-parse --verify --quiet HEAD:zelium', script)
        self.assertIn('ls-tree HEAD zelium', script)
        self.assertIn('https://github.com/zeliumhq/zelium.git', script)
        self.assertIn('sparse-checkout set ci tools/reapi-trust-proxy', script)
        # The commit is checked after the fetch, and the directory is a fresh one.
        self.assertLess(script.index('rm -rf "$root"'), script.index('fetch'))
        self.assertLess(script.index('checkout -q --detach FETCH_HEAD'),
                        script.index('rev-parse HEAD)" != "$sha"'))
        self.assertIn('ZELIUM_CI=', script)
        self.assertIn('ZELIUM_CI_ROOT=', script)
        # Never the submodule's working tree, which another zelium may fill.
        self.assertNotIn('git -C zelium', script)
        self.assertNotIn('submodule update', script)

    def test_loader_refuses_a_checkout_without_the_gitlink(self):
        git = shutil.which('git')
        if not git:
            self.skipTest('no git')
        script = run_blocks((LOADER_DIR / 'action.yml').read_text())[0][1]
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            workspace = temp / 'workspace'
            subprocess.run([git, 'init', '-q', str(workspace)], check=True)
            (workspace / 'zelium').mkdir()
            (workspace / 'zelium' / 'file').write_text('a directory, not a gitlink\n')
            subprocess.run([git, '-C', str(workspace), 'add', '.'], check=True)
            subprocess.run([git, '-C', str(workspace), '-c', 'user.name=t', '-c', 'user.email=t@t',
                            'commit', '-qm', 'x'], check=True)
            env = {'PATH': os.environ['PATH'], 'GITHUB_WORKSPACE': str(workspace),
                   'RUNNER_TEMP': str(temp), 'GITHUB_OUTPUT': str(temp / 'out'),
                   'GITHUB_ENV': str(temp / 'env'), 'HOME': str(temp)}
            result = bash_script(script, env)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn('pins no zelium submodule', result.stdout)
            self.assertFalse((temp / 'zelium-ci').exists())

    def test_ci_package_is_loaded_before_it_runs(self):
        """Every job that runs $ZELIUM_CI loads it first: the loader, or prepare-environment"""
        loaders = ('uses: ./.github/actions/zelium-ci', 'uses: ./.github/actions/prepare-environment')
        found = 0
        for path in sorted(WORKFLOWS.glob('*.yml')):
            for name, job in jobs(path.read_text()).items():
                if 'ZELIUM_CI' not in job:
                    continue
                found += 1
                with self.subTest(file=path.name, job=name):
                    first_use = min(job.index(word) for word in ('$ZELIUM_CI', '$env:ZELIUM_CI',
                                                                  'env.ZELIUM_CI')
                                    if word in job)
                    loaded = [job.index(loader) for loader in loaders if loader in job]
                    self.assertTrue(loaded)
                    self.assertLess(min(loaded), first_use)
        self.assertGreater(found, 8)
        prepare = (ACTIONS / 'prepare-environment' / 'action.yml').read_text()
        self.assertLess(prepare.index('uses: ./.github/actions/zelium-ci'),
                        prepare.index('$env:ZELIUM_CI'))

    def test_only_the_generated_chain_runs_the_built_zeliums_package(self):
        """build-steps.yml's trusted jobs check out zelium-sha themselves; bump.yml checks main's
        chain. Nothing else runs the CI package of the zelium being built."""
        for path in sorted(GITHUB_DIR.rglob('*.yml')):
            if path in (BUILD_STEPS_YML, WORKFLOWS / 'bump.yml'):
                continue
            with self.subTest(file=str(path.relative_to(ROOT_DIR))):
                self.assertNotIn('zelium/ci/', path.read_text())
        bump = (WORKFLOWS / 'bump.yml').read_text()
        self.assertEqual(bump.count('zelium/ci/zelium_ci'), 1)
        self.assertIn('zelium/ci/zelium_ci chain --platform windows --check', bump)

    def test_package_finds_it(self):
        self.assertTrue(str(CI_DIR).endswith('ci'))
        if os.environ.get('ZELIUM_CI'):
            self.assertEqual(CI_DIR, Path(os.environ['ZELIUM_CI']).resolve())
        else:
            self.assertEqual(CI_DIR, (ROOT_DIR / 'zelium' / 'ci').resolve())


@unittest.skipUnless(has_ci_package(), 'no zelium CI package (ZELIUM_CI or the submodule)')
class ChainTest(unittest.TestCase):
    """build-steps.yml is the chain of the pinned CI package, and the actions keep its contract"""

    STAGE_INPUTS = {'arch', 'profile', 'tree-sha256', 'save-tree', 'job-minutes',
                    'manifest-artifact', 'cache', 'cache-slot', 'cache-min-epoch',
                    'cache-endpoint', 'cache-ca-cert', 'cache-client-cert', 'cache-client-key',
                    'cache-warm-key', 'thinlto-check', 'thinlto-base-in', 'repro-slot',
                    'package-allowed'}
    STAGE_OUTPUTS = {'finished', 'package-here', 'tree-sha256', 'manifest-sha256',
                     'thinlto-check', 'thinlto-sha256', 'thinlto-base', 'thinlto-base-out',
                     'thinlto-verdict'}
    SIGNING_INPUTS = {'azure-tenant-id', 'azure-client-id', 'azure-client-secret',
                      'azure-signing-endpoint', 'azure-signing-account',
                      'azure-signing-certificate-name', 'windows-pfx-base64',
                      'windows-pfx-password', 'evs-account-name', 'evs-passwd'}

    @staticmethod
    def names(text, section):
        block = text.split(f'\n{section}:\n', 1)[1]
        block = re.split(r'\n(?=[a-z])', block, maxsplit=1)[0]
        return set(re.findall(r'^  ([a-z0-9-]+):$', block, re.MULTILINE))

    def test_build_steps_yml_is_generated(self):
        result = subprocess.run(
            [sys.executable, str(ZELIUM_CI), 'chain', '--platform', 'windows', '--check',
             '--output', '.github/workflows/build-steps.yml', '--pins', '.github/workflows/*.yml',
             '--pins', '.github/actions/*/action.yml'],
            cwd=ROOT_DIR, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_twelve_stages(self):
        text = BUILD_STEPS_YML.read_text()
        self.assertTrue(text.startswith('# Generated by `python3 ci/zelium_ci chain --platform windows`'))
        stages = sorted(int(n) for n in re.findall(r'^  stage-([0-9]+):$', text, re.MULTILINE))
        self.assertEqual(stages, list(range(1, 13)))

    def test_stage_action_contract(self):
        text = (STAGE_DIR / 'action.yml').read_text()
        self.assertEqual(self.names(text, 'inputs'), self.STAGE_INPUTS)
        self.assertEqual(self.names(text, 'outputs'), self.STAGE_OUTPUTS)
        package = (ACTIONS / 'package' / 'action.yml').read_text()
        self.assertEqual(self.names(package, 'inputs'), {'arch', 'prepare-signing'})
        self.assertEqual(self.names(package, 'outputs'), {'packages-sha256', 'unsigned-pe-sha256'})
        prepare = (ACTIONS / 'prepare-environment' / 'action.yml').read_text()
        self.assertEqual(self.names(prepare, 'inputs'), {'zelium-sha'})

    def test_signing_action_contracts(self):
        """sign gets what and where, and the credentials; repack and package get none of them"""
        sign = (ACTIONS / 'sign' / 'action.yml').read_text()
        self.assertEqual(self.names(sign, 'inputs'),
                         {'what', 'input', 'output'} | self.SIGNING_INPUTS)
        self.assertNotIn('\noutputs:\n', sign)
        repack = (ACTIONS / 'repack' / 'action.yml').read_text()
        self.assertEqual(self.names(repack, 'inputs'), {'arch', 'signed-pe', 'tree-sha256'})
        self.assertEqual(self.names(repack, 'outputs'), {'repacked-sha256'})
        for name in ('package', 'repack', 'stage', 'prepare-environment'):
            text = (ACTIONS / name / 'action.yml').read_text()
            with self.subTest(action=name):
                for word in ('azure-', 'windows-pfx', 'evs-', 'AZURE_', 'WINDOWS_PFX', 'EVS_',
                             'signtool', 'secrets.'):
                    self.assertNotIn(word, text)

    def test_forwarded_outputs(self):
        """The stage forwards what build.py reports (zelium_windows/ci.py), none of the names that
        `cache run` writes itself"""
        from zelium_windows import ci  # pylint: disable=import-outside-toplevel
        build = steps((STAGE_DIR / 'action.yml').read_text())['Build']
        forwarded = re.search(r"foreach \(\$name in ([^)]*)\)", build)[1]
        names = tuple(re.findall(r"'([a-z-]+)'", forwarded))
        self.assertEqual(names, ci.OUTPUTS)
        sys.path.insert(0, str(CI_DIR))
        from zelium_ci import cache  # pylint: disable=import-outside-toplevel
        self.assertFalse(set(names) & set(cache.OUTPUTS))
        # Names `cache run` refuses to forward: what the link started from is its own finding.
        self.assertFalse(set(names) & cache.RESERVED_OUTPUTS)
        self.assertFalse(set(names) & {'thinlto-base', 'thinlto-check', 'thinlto-publish',
                                       'thinlto-reset', 'thinlto-archive-sha256',
                                       'thinlto-reason'})


class StageActionTest(unittest.TestCase):
    """The stage action: the tree checked before it is unpacked, the build under `cache run`"""

    def setUp(self):
        self.text = (STAGE_DIR / 'action.yml').read_text()
        self.steps = steps(self.text)
        self.order = list(self.steps)

    def test_tree_checked_before_it_is_unpacked(self):
        names = ('Enlarge the pagefile', 'Download the tree', 'Download the tree again',
                 'Check the tree', 'Unpack the tree', 'Build')
        self.assertEqual([self.order.index(name) for name in names],
                         sorted(self.order.index(name) for name in names))
        check = self.steps['Check the tree']
        self.assertIn('TREE_SHA256: ${{ inputs.tree-sha256 }}', check)
        self.assertIn("artifact verify tree.zip --expected-sha256 $env:TREE_SHA256", check)
        self.assertNotIn('continue-on-error', check)
        for name in ('Download the tree', 'Check the tree', 'Unpack the tree'):
            with self.subTest(step=name):
                self.assertTrue(condition(self.steps[name]).startswith("inputs.tree-sha256 != ''"))

    def test_marked_before_packing_and_checked_after_unpacking(self):
        pack = self.steps['Pack the tree']
        self.assertLess(pack.index('python -m zelium_windows.tree mark src'),
                        pack.index('7z a -tzip tree.zip src'))
        self.assertIn('-mtc=on', pack)
        unpack = self.steps['Unpack the tree']
        self.assertLess(unpack.index('python -m zelium_windows.tree unpack tree.zip --jobs 4'),
                        unpack.index('python -m zelium_windows.tree check src'))
        self.assertIn('PYTHONPATH: ${{ env.ZELIUM_ROOT }}', unpack)

    def test_every_unfinished_stage_packs(self):
        """The cache is no reason to start the next stage from fresh sources"""
        self.assertEqual(condition(self.steps['Pack the tree']),
                         "inputs.save-tree == 'true' && steps.build.outputs.package-here != 'true'")
        self.assertLess(self.order.index('Build'), self.order.index('Pack the tree'))
        hashed = self.steps['Hash the tree']
        self.assertIn('artifact hash tree.zip --output sha256', hashed)
        self.assertLess(self.order.index('Hash the tree'), self.order.index('Upload the tree'))

    def test_build_runs_under_cache_run(self):
        build = self.steps['Build']
        for part in ("'cache', 'run', '--platform', 'windows'", "'--ok-status', '0,42'",
                     "'--address-env', 'SISO_REAPI_ADDRESS'", "'--mode-env', 'ZELIUM_REMOTE_CACHE'",
                     "@run '--' @build", "@('python', 'build.py', '--ci', $env:ZELIUM_JOB_STARTED_AT"):
            with self.subTest(part=part):
                self.assertIn(part, build)
        self.assertNotIn('--allow-workflow-commands', build)
        self.assertNotIn('GITHUB_OUTPUT', build)

    def test_credentials_only_in_the_build_step(self):
        for name, step in self.steps.items():
            with self.subTest(step=name):
                if name == 'Build':
                    self.assertIn('ZELIUM_CACHE_CLIENT_KEY: ${{ inputs.cache-client-key }}', step)
                else:
                    self.assertNotIn('ZELIUM_CACHE_', step)
                    self.assertNotIn('inputs.cache-client-key', step)

    def test_repro_reads_its_own_slot_without_a_thinlto_cache(self):
        build = self.steps['Build']
        self.assertIn("CACHE_MODE: ${{ inputs.repro-slot != '' && inputs.cache != 'off' && 'read' || "
                      "inputs.cache }}", build)
        self.assertIn("CACHE_SLOT: >-\n          ${{ inputs.repro-slot || inputs.cache-slot || "
                      "format('win-{0}-{1}', inputs.arch,\n          inputs.profile) }}", build)
        thinlto_slot = build.split('ZELIUM_THINLTO_SLOT: >-\n', 1)[1].split('\n        ZELIUM_', 1)[0]
        self.assertIn("inputs.repro-slot == ''", thinlto_slot)
        self.assertIn("inputs.arch == 'x64' && inputs.profile == 'official'", thinlto_slot)

    def test_thinlto_cache_restored_only_in_the_first_stage(self):
        build = self.steps['Build']
        restore = build.split('if ($env:ZELIUM_THINLTO_SLOT', 1)[1].split('}', 1)[0]
        self.assertIn('-not $env:TREE_SHA256', restore)
        self.assertIn("$env:COLD_LINK -ne 'true'", restore)
        self.assertIn("'--thinlto-out', $env:ZELIUM_THINLTO_ARCHIVE", restore)
        self.assertNotIn('--thinlto-archive', build)

    def test_thinlto_cache_handed_on_only_from_a_clean_write(self):
        hashed = condition(self.steps['Hash the ThinLTO cache'])
        for term in ("steps.build.outputs.cache-mode == 'write'",
                     "steps.build.outputs.build-status == '0'",
                     "steps.build.outputs.finished == 'true'",
                     "steps.build.outputs.thinlto-packed == 'true'"):
            self.assertIn(term, hashed)
        self.assertLess(self.order.index('Build'), self.order.index('Hash the ThinLTO cache'))
        self.assertLess(self.order.index('Hash the ThinLTO cache'),
                        self.order.index('Upload the ThinLTO cache'))
        self.assertEqual(output_value(self.text, 'thinlto-sha256'),
                         "steps.thinlto-upload.outcome == 'success' && "
                         "steps.thinlto-hash.outputs.sha256 || ''")

    def test_manifest_handed_on_with_its_digest(self):
        self.assertEqual(condition(self.steps['Save the cache manifest']),
                         "inputs.manifest-artifact != '' && steps.build.outputs.manifest-sha256 != ''")
        self.assertIn('name: ${{ inputs.manifest-artifact }}', self.steps['Save the cache manifest'])
        self.assertEqual(output_value(self.text, 'manifest-sha256'),
                         "steps.manifest.outcome == 'success' && "
                         "steps.build.outputs.manifest-sha256 || ''")

    def test_finished_and_package_here(self):
        finished = output_value(self.text, 'finished')
        self.assertIn("steps.build.outputs.build-status == '0'", finished)
        self.assertTrue(finished.endswith("&& 'true' || 'false'"))
        package_here = output_value(self.text, 'package-here')
        self.assertIn("inputs.package-allowed == 'true'", package_here)
        self.assertIn("steps.build.outputs.package-here == 'true'", package_here)

    def test_cache_run_takes_the_epoch_the_revoked_list_and_the_base(self):
        build = self.steps['Build']
        self.assertIn('CACHE_MIN_EPOCH: ${{ inputs.cache-min-epoch }}', build)
        self.assertIn('THINLTO_BASE_IN: ${{ inputs.thinlto-base-in }}', build)
        self.assertIn("'--revoked-file', (Join-Path $env:ZELIUM_CI 'revoked.txt')", build)
        self.assertIn("if ($env:CACHE_MIN_EPOCH) { $run += @('--min-epoch', $env:CACHE_MIN_EPOCH) }",
                      build)
        self.assertIn("if ($env:THINLTO_BASE_IN) { $run += @('--thinlto-base-in', "
                      "$env:THINLTO_BASE_IN) }", build)
        self.assertEqual(output_value(self.text, 'thinlto-base-out'), 'steps.build.outputs.thinlto-base')
        self.assertNotIn('thinlto-link-base', self.text)

    def test_cache_run_builds_the_proxy(self):
        # Once, in the build step: a proxy that a step's shell starts building in the background
        # dies with that step (StepsDoNotStartBackgroundProcessesTest), and `cache run` then
        # downloaded the Go modules and built it again.
        self.assertLess(self.order.index('Set up Go'), self.order.index('Build'))
        self.assertEqual([name for name in self.order if 'proxy' in name.lower()], [])
        build = self.steps['Build']
        self.assertNotIn('--proxy', build)
        self.assertNotIn('zelium-proxy', self.text)

    def test_sdk_ready_before_the_build(self):
        names = ('Unpack the tree', 'Wait for the Windows SDK', 'Build')
        self.assertEqual([self.order.index(name) for name in names],
                         sorted(self.order.index(name) for name in names))
        wait = self.steps['Wait for the Windows SDK']
        self.assertIn("'..\\prepare-environment\\windows-sdk.ps1'", wait)
        self.assertIn('pwsh -NoProfile -NonInteractive -File $script wait\n', wait)
        # All features for either architecture (windows-sdk.ps1): no second install for arm64.
        self.assertNotIn('Arm64', wait)
        self.assertNotIn('continue-on-error', wait)

    def test_build_leaves_time_to_pack(self):
        build = (ROOT_DIR / 'build.py').read_text()
        self.assertIn("(int(os.environ.get('ZELIUM_JOB_MINUTES') or 360) - 45) * 60", build)


class UploadIsLastTest(unittest.TestCase):
    """A job that uploaded its tree or packages cannot fail after the upload

    Their outputs are read from the uploads' outcomes, and no step runs after them: a stage once
    failed 5 hours in, its tree uploaded, because the runner could not find pwsh for a step that
    only reported the upload.
    """

    # The action, its output, the upload, the second try at it, the step that hashed it
    UPLOADS = (
        (STAGE_DIR, 'tree-sha256', 'Upload the tree', 'Upload the tree again', 'tree-hash'),
        (ACTIONS / 'package', 'packages-sha256', 'Upload the packages',
         'Upload the packages again', 'hash'),
        (ACTIONS / 'package', 'unsigned-pe-sha256', 'Upload the packages',
         'Upload the packages again', 'hash'),
        (ACTIONS / 'repack', 'repacked-sha256', 'Upload the packages',
         'Upload the packages again', 'hash'),
    )

    # The two uploads' outcomes (the runner's steps.<id>.outcome) and whether there is an output
    CASES = (
        ('uploaded', 'success', 'skipped', True),
        ('uploaded again', 'failure', 'success', True),
        ('both failed', 'failure', 'failure', False),
        ('nothing to upload', 'skipped', 'skipped', False),
        ('cancelled', 'cancelled', 'skipped', False),
    )

    def test_upload_is_the_last_step(self):
        for action, output, upload, retry, _ in self.UPLOADS:
            with self.subTest(action=action.name, output=output):
                found = steps((action / 'action.yml').read_text())
                order = list(found)
                self.assertEqual(order[-1], retry)
                self.assertEqual(order.index(retry), order.index(upload) + 1)
                for name in (upload, retry):
                    self.assertIn('uses: actions/upload-artifact@', found[name])
                    self.assertNotRegex(found[name], r'(?m)^      (shell|run):')

    def test_second_try_after_a_failed_first(self):
        for action, _, upload, retry, _ in self.UPLOADS:
            with self.subTest(action=action.name):
                found = steps((action / 'action.yml').read_text())
                self.assertIn('continue-on-error: true', found[upload])
                self.assertIn(f"if: steps.{step_id(found[upload])}.outcome == 'failure'",
                              found[retry])
                # A second failure fails the job.
                self.assertNotIn('continue-on-error', found[retry])

    def test_output_is_read_from_the_uploads(self):
        for action, output, upload, retry, hashed in self.UPLOADS:
            text = (action / 'action.yml').read_text()
            found = steps(text)
            ids = {name: step_id(found[name]) for name in (upload, retry)}
            expression = output_value(text, output) or ''
            match = re.fullmatch(r"\((.*)\) && steps\.([a-z-]+)\.outputs\.[a-z0-9]+ \|\| ''",
                                 expression)
            terms = [re.fullmatch(r"steps\.([a-z-]+)\.outcome == '([a-z]+)'", term)
                     for term in match[1].split(' || ')] if match else []
            with self.subTest(action=action.name, output=output):
                self.assertIsNotNone(match, f'{output}: {expression!r}')
                self.assertEqual(match[2], hashed)
                # A failed first try's conclusion is success (continue-on-error).
                self.assertNotIn('conclusion', expression)
                self.assertTrue(terms and all(terms), expression)
                self.assertEqual({term[1] for term in terms}, set(ids.values()))
            for case, first, second, expected in self.CASES:
                with self.subTest(action=action.name, case=case):
                    outcomes = {ids[upload]: first, ids[retry]: second}
                    self.assertEqual(any(outcomes[term[1]] == term[2] for term in terms),
                                     expected)


class RunScriptTest(unittest.TestCase):

    def test_no_expressions_in_scripts(self):
        """Inputs reach scripts through env:, never pasted into the script by ${{ }}"""
        files = sorted(GITHUB_DIR.rglob('*.yml'))
        self.assertIn(BUILD_STEPS_YML, files)
        for path in files:
            for line, script in run_blocks(path.read_text()):
                with self.subTest(file=str(path.relative_to(ROOT_DIR)), line=line):
                    self.assertNotIn('${{', script)

    def test_run_blocks_finds_scripts(self):
        text = ('steps:\n  - run: echo one\n'
                '  - name: two\n    run: |\n      echo two\n\n      x\n  - x\n')
        self.assertEqual(run_blocks(text), [(2, 'echo one'), (4, '      echo two\n\n      x')])

    def test_no_duplicates_of_the_ci_package(self):
        """Retries, the remote cache, the ThinLTO cache, warm-ups and the smoke test are the CI
        package's; nothing here brings its own copy back"""
        for name in ('.github/actions/retry.ps1', '.github/actions/stage/remote-cache.ps1',
                     '.github/actions/stage/detached-process.cs', 'tools/gen_build_steps.py',
                     'tools/smoke.py', 'zelium_windows/thinlto.py', 'zelium_windows/warm.py',
                     'zelium_windows/remote_cache.py', 'zelium_windows/retry.py',
                     'zelium_windows/gn_args.py'):
            with self.subTest(file=name):
                self.assertFalse((ROOT_DIR / name).exists())
        for path in sorted(GITHUB_DIR.rglob('*')):
            if path.is_file():
                text = path.read_text(errors='replace')
                with self.subTest(file=str(path.relative_to(ROOT_DIR))):
                    for word in ('retry.ps1', 'Invoke-WithRetry', 'remote-cache.ps1',
                                 'gen_build_steps', 'proxy-sha256-', 'name: reapi-trust-proxy\n'):
                        self.assertNotIn(word, text)


class SecretsTest(unittest.TestCase):
    """No job that runs code of an unchecked zelium commit gets a secret it could take"""

    def setUp(self):
        self.main = MAIN_YML.read_text()
        self.main_jobs = jobs(self.main)
        self.build_steps = BUILD_STEPS_YML.read_text()

    def test_no_job_inherits_every_secret(self):
        for path in sorted(GITHUB_DIR.rglob('*.yml')):
            with self.subTest(file=str(path.relative_to(ROOT_DIR))):
                self.assertNotIn('secrets: inherit', path.read_text())

    def test_zelium_token_only_where_it_writes(self):
        """zeliumhq/zelium is public: only publishing to its dev pre-release takes a token"""
        for path in sorted(GITHUB_DIR.rglob('*.yml')):
            if path != MAIN_YML:
                with self.subTest(file=str(path.relative_to(ROOT_DIR))):
                    self.assertNotIn('ZELIUM_REPO_TOKEN', path.read_text())
        for name, job in self.main_jobs.items():
            if name != 'publish':
                with self.subTest(job=name):
                    self.assertNotIn('ZELIUM_REPO_TOKEN', job)
        publish = steps(self.main_jobs['publish'], 6)
        for name, step in publish.items():
            step = '\n'.join(line for line in step.splitlines() if not line.lstrip().startswith('#'))
            with self.subTest(step=name):
                if name == "Publish to zelium's dev pre-release":
                    self.assertIn("GH_TOKEN: ${{ inputs.release-to == 'zelium-dev' && "
                                  "secrets.ZELIUM_REPO_TOKEN || '' }}", step)
                    self.assertEqual(step.count('secrets.'), 1)
                else:
                    self.assertNotIn('ZELIUM_REPO_TOKEN', step)

    def test_jobs_with_zelium_code_have_no_secret(self):
        check = self.main_jobs['check']
        for script in ('zelium/scripts/check_patches.py', 'python3 tools/patch_check.py'):
            with self.subTest(script=script):
                self.assertEqual([name for name, job in self.main_jobs.items() if script in job],
                                 ['check'])
        for name in ('prepare', 'check'):
            with self.subTest(job=name):
                self.assertNotIn('secrets.', self.main_jobs[name])
                self.assertIn('permissions:\n      contents: read\n', self.main_jobs[name])
        # Nothing a later job takes: it could write anything there.
        self.assertNotIn('outputs:', check)
        self.assertIn('ref: ${{ needs.prepare.outputs.zelium-sha }}', check)
        self.assertIn('check_patches.py --helium helium-windows/helium-chromium', check)
        self.assertNotIn('ln -s', check)
        # The builds start beside it (their cache credentials are the cache job's decision);
        # nothing is attested or released unless it passed.
        for name in ('repro-shards', 'check_packages', 'publish'):
            with self.subTest(job=name):
                self.assertIn('check', re.search(r'needs: \[(.*)\]', self.main_jobs[name])[1].split(', '))
        for name in ('check_packages', 'publish'):
            self.assertIn("needs.check.result == 'success'", self.main_jobs[name])
        for name in ('build-x64', 'build-arm64'):
            with self.subTest(job=name):
                self.assertNotIn('check', re.search(r'needs: \[(.*)\]', self.main_jobs[name])[1].split(', '))

    def test_cache_credentials_only_with_the_cache(self):
        for name in ('build-x64', 'repro-shards'):
            lines = [line for line in self.main_jobs[name].splitlines() if 'secrets.ZELIUM_CACHE_' in line]
            with self.subTest(job=name):
                self.assertEqual(len(lines), 4)
                for line in lines:
                    self.assertRegex(line, r"^      (ZELIUM_CACHE_[A-Z_]+): \$\{\{ needs\.cache\.outputs\.mode "
                                           r"!= 'off' && secrets\.\1 \|\| '' \}\}$")
        self.assertIn('    secrets: *build-secrets\n', self.main_jobs['build-arm64'])
        windows = {name: job for name, job in jobs(self.build_steps).items()
                   if 'uses: ./.github/actions/stage' in job}
        self.assertIn('package', windows)
        for name, job in windows.items():
            lines = [line for line in job.splitlines() if 'secrets.ZELIUM_CACHE_' in line]
            with self.subTest(job=name):
                self.assertEqual(len(lines), 4)
                for line in lines:
                    self.assertIn("${{ inputs.cache != 'off' && secrets.ZELIUM_CACHE_", line)

    def test_signing_credentials_only_for_a_release(self):
        lines = [line for line in self.main_jobs['build-x64'].splitlines()
                 if re.search(r'secrets\.(AZURE_|WINDOWS_PFX_|EVS_)', line)]
        self.assertEqual(len(lines), 9)
        for line in lines:
            self.assertRegex(line, r"^      ([A-Z0-9_]+): \$\{\{ inputs\.do-release && !inputs\.release-check && "
                                   r"!inputs\.repro && github\.ref == 'refs/heads/main' && secrets\.\1 \|\| '' \}\}$")
        declared = re.findall(r'^      ([A-Z0-9_]+):\n        required: false$',
                              self.build_steps.split('\njobs:\n', 1)[0], re.MULTILINE)
        passed = re.findall(r'^      ([A-Z0-9_]+): \$\{\{',
                            self.main_jobs['build-x64'].split('    with:\n', 1)[0], re.MULTILINE)
        self.assertEqual(sorted(declared), sorted(passed))
        # In build-steps.yml, only the jobs in the environment release that run no build code.
        signing = re.compile(r'(secrets|vars)\.(AZURE_|WINDOWS_PFX_|EVS_)')
        holders = {name: job for name, job in jobs(self.build_steps).items() if signing.search(job)}
        self.assertEqual(sorted(holders), ['sign', 'sign-installers'])
        for name, job in holders.items():
            with self.subTest(job=name):
                self.assertIn('    environment: release\n', job)
                self.assertIn('    runs-on: windows-2025\n', job)
                self.assertIn('    permissions:\n      contents: read\n', job)
                for action in ('stage', 'package', 'repack', 'prepare-environment'):
                    self.assertNotIn(f'uses: ./.github/actions/{action}', job)
                self.assertNotIn('submodules:', job)
                self.assertNotIn('zelium-tree', job)
                self.assertNotIn('build.py', job)
                self.assertLess(job.index('artifact verify-set'), job.index('uses: ./.github/actions/sign'))
        self.assertNotIn('EVS_', holders['sign-installers'])
        self.assertNotIn('secrets.', self.build_steps.split('\njobs:\n', 1)[1].split('\n  sign:\n', 1)[0]
                         .replace('secrets.ZELIUM_CACHE_', ''))
        self.assertIn("SIGNING: ${{ inputs.release-build && !inputs.release-check && "
                      "inputs.repro-slot == '' && github.ref == 'refs/heads/main' }}",
                      self.build_steps)

    def test_signing_jobs_run_no_build_code(self):
        for path in (BUILD_STEPS_YML, SHARD_YML, MAIN_YML):
            text = path.read_text()
            anchors = {}
            for name, job in jobs(text).items():
                match = re.search(r'permissions: &([a-z-]+)\n', job)
                if match:
                    anchors[match[1]] = job
                signs = 'id-token: write' in job or any(
                    f'permissions: *{anchor}' in job and 'id-token: write' in body
                    for anchor, body in anchors.items())
                if not signs or 'uses: ./.github/workflows/' in job:
                    continue
                with self.subTest(file=path.name, job=name):
                    for action in ('stage', 'package', 'prepare-environment'):
                        self.assertNotIn(f'uses: ./.github/actions/{action}', job)
                    self.assertNotIn('build.py', job)
                    self.assertIn('runs-on: ubuntu-latest', job)


class CacheModeTest(unittest.TestCase):
    """main.yml's cache job, the only place that grants write mode (cache-N signs only then)"""

    def mode(self, runner='windows-2025', ref='refs/heads/main', status='behind', **env):
        script = step_script(MAIN_YML.read_text(), 'Choose how the build uses the cache')
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            (temp / 'gh').write_text('#!/bin/bash\necho "$FAKE_STATUS"\n')
            (temp / 'gh').chmod(0o755)
            output = temp / 'output'
            result = bash_script(script, {
                'PATH': f'{temp}:{os.environ["PATH"]}', 'FAKE_STATUS': status, 'USE_CACHE': 'true',
                'RELEASE': 'false', 'HAS_CACHE': 'true', 'REF': ref, 'RUNNER': runner, 'SHA': '0' * 40,
                'REPRO': 'false', 'GITHUB_OUTPUT': str(output),
                'GITHUB_STEP_SUMMARY': str(temp / 'summary'), **env
            })
            if result.returncode:
                return None
            return output.read_text().strip().removeprefix('mode=')

    def test_write_only_from_main_on_github_images(self):
        for runner in ('windows-2025', 'windows-2022', 'windows-latest', 'windows-11-arm'):
            with self.subTest(runner=runner):
                self.assertEqual(self.mode(runner), 'write')
        self.assertEqual(self.mode(status='identical'), 'write')
        self.assertEqual(self.mode('zelium-windows-16-core'), 'read')
        self.assertEqual(self.mode(ref='refs/heads/topic'), 'read')

    def test_off_for_any_other_commit(self):
        for status in ('diverged', 'ahead', ''):
            with self.subTest(status=status):
                self.assertEqual(self.mode(status=status), 'off')
        self.assertEqual(self.mode(USE_CACHE='false'), 'off')
        self.assertEqual(self.mode(HAS_CACHE='false'), 'off')

    def test_release_only_from_main_on_github_images(self):
        self.assertEqual(self.mode(RELEASE='true'), 'write')
        self.assertIsNone(self.mode('zelium-windows-16-core', RELEASE='true'))
        self.assertIsNone(self.mode(ref='refs/heads/topic', RELEASE='true'))
        self.assertIsNone(self.mode(status='diverged', RELEASE='true'))

    def test_repro_reads(self):
        self.assertEqual(self.mode(REPRO='true'), 'read')
        self.assertIsNone(self.mode(ref='refs/heads/topic', REPRO='true'))

    def test_the_cache_job_builds_nothing(self):
        cache = jobs(MAIN_YML.read_text())['cache']
        self.assertNotIn('uses:', cache)
        self.assertNotIn('go build', cache)
        self.assertNotIn('thinlto', cache.lower().split('\n    steps:\n', 1)[1])


PIN = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(/[A-Za-z0-9_./-]+)?@[0-9a-f]{40} # v\d+(\.\d+)*$')


class PinnedActionsTest(unittest.TestCase):

    def test_every_action_is_pinned_to_a_commit(self):
        found = 0
        pins = {}
        for path in sorted(GITHUB_DIR.rglob('*.yml')):
            for line in path.read_text().splitlines():
                match = re.match(r'^ *(?:- )?uses: (.*)$', line)
                if not match or match[1].startswith('./'):
                    continue
                found += 1
                with self.subTest(file=str(path.relative_to(ROOT_DIR)), uses=match[1]):
                    self.assertRegex(match[1], PIN)
                    action, pin = match[1].split('@', 1)
                    # One version of each action everywhere, which the chain takes too.
                    self.assertEqual(pins.setdefault(action, pin), pin)
        self.assertGreater(found, 30)

    def test_dependabot_updates_them(self):
        text = (GITHUB_DIR / 'dependabot.yml').read_text()
        self.assertIn('package-ecosystem: github-actions', text)
        directories = set(re.findall(r'^      - (/\S*)$', text, re.MULTILINE))
        actions = {'/' + path.parent.relative_to(ROOT_DIR).as_posix()
                   for path in ACTIONS.glob('*/action.yml')}
        self.assertEqual(directories, {'/'} | actions)
        self.assertIn('interval: weekly', text)

    def test_actionlint_is_checked_before_it_runs(self):
        lint = steps(jobs((WORKFLOWS / 'lint.yml').read_text())['lint'], 6)['actionlint']
        self.assertRegex(lint, r'\n          SHA256: [0-9a-f]{64}\n')
        self.assertIn('VERSION: 1.7.12', lint)
        script = run_blocks(lint)[0][1]
        self.assertLess(script.index('sha256sum -c -'), script.index('tar -xzf'))
        self.assertNotIn('download-actionlint', script)
        self.assertNotIn('| bash', script)


REQUIREMENT = re.compile(r'^([a-z0-9][a-z0-9._-]*)==([^ ]+) \\$')
HASH = re.compile(r'^    --hash=sha256:[0-9a-f]{64}( \\)?$')


def requirements(path):
    """name -> (version, number of hashes) of a requirements file uv pip compile wrote"""
    found = {}
    name = None
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        match = REQUIREMENT.match(line)
        if match:
            name = match[1]
            found[name] = (match[2], 0)
            continue
        if not HASH.match(line) or name is None:
            raise AssertionError(f'{path.name}: not a pinned requirement or its hash: {line!r}')
        found[name] = (found[name][0], found[name][1] + 1)
    return found


class PythonPackagesTest(unittest.TestCase):
    """CI installs only pinned wheels whose files' hashes it knows (the package job signs)"""

    FILES = {
        ACTIONS / 'prepare-environment' / 'requirements.txt': ('requests', 'pillow'),
        ACTIONS / 'repack' / 'requirements-pywin32.txt': ('pywin32',),
        ACTIONS / 'sign' / 'requirements-evs.txt': ('pywin32', 'castlabs-evs'),
    }

    def test_pinned_with_hashes(self):
        for path, top in self.FILES.items():
            with self.subTest(file=path.name):
                found = requirements(path)
                for name in top:
                    self.assertIn(name, found)
                for name, (_, hashes) in found.items():
                    self.assertGreater(hashes, 0, name)
                source = path.with_suffix('.in').read_text().lower()
                for name in top:
                    self.assertIn(name, source)

    def test_the_same_versions_everywhere(self):
        """A package both install is not swapped for another version in the job that signs"""
        versions = {}
        for path in self.FILES:
            for name, (version, _) in requirements(path).items():
                with self.subTest(file=path.name, package=name):
                    self.assertEqual(versions.setdefault(name, version), version)

    def test_installed_from_them(self):
        install = '--require-hashes --only-binary :all: -r $requirements'
        repack = steps((ACTIONS / 'repack' / 'action.yml').read_text())['Install Python packages']
        self.assertIn(install, repack)
        self.assertIn("'requirements-pywin32.txt'", repack)
        sign = (ACTIONS / 'sign' / 'action.yml').read_text()
        evs = steps(sign)["Install castLabs' VMP signing client"]
        self.assertIn(install, evs)
        self.assertIn("'requirements-evs.txt'", evs)
        self.assertEqual(condition(evs), "inputs.what == 'binaries' && inputs.evs-passwd != ''")
        self.assertIn("python-version: '3.12'", steps(sign)['Set up Python 3.12'])
        self.assertLess(list(steps(sign)).index('Set up Python 3.12'),
                        list(steps(sign)).index("Install castLabs' VMP signing client"))
        self.assertNotIn('pip install', (ACTIONS / 'package' / 'action.yml').read_text())
        prepare = (ACTIONS / 'prepare-environment' / 'action.yml').read_text()
        self.assertIn(install, steps(prepare)['Install Python packages'])
        self.assertIn("python-version: '3.12'", steps(prepare)['Set up Python 3.12'])
        for path in sorted(GITHUB_DIR.rglob('*.yml')):
            for line in path.read_text().splitlines():
                if 'pip install' in line:
                    with self.subTest(file=str(path.relative_to(ROOT_DIR)), line=line.strip()):
                        self.assertIn(install, line)


class WarmUpTest(unittest.TestCase):
    """warm-helium-shard.yml signs only from a job without build code, on main"""

    def setUp(self):
        self.text = SHARD_YML.read_text()
        self.jobs = jobs(self.text)

    def test_only_publish_signs(self):
        self.assertEqual(sorted(self.jobs), ['compile', 'publish'])
        self.assertNotIn('id-token', self.jobs['compile'])
        self.assertNotIn('attestations: write', self.jobs['compile'])
        self.assertIn('permissions:\n  contents: read\n', self.text)
        publish = self.jobs['publish']
        self.assertIn("github.ref == 'refs/heads/main'", publish)
        self.assertIn("needs.compile.outputs.manifest-sha256 != ''", publish)
        self.assertIn('runs-on: ubuntu-latest', publish)

    def test_checks_the_reported_digest_before_signing(self):
        publish = self.jobs['publish']
        self.assertLess(publish.index('cache inspect-manifest'),
                        publish.index('actions/attest-build-provenance'))
        self.assertLess(publish.index('actions/attest-build-provenance'),
                        publish.index('cache publish-manifest'))
        self.assertEqual(publish.count('SHA256: ${{ needs.compile.outputs.manifest-sha256 }}'), 2)
        self.assertIn('subject-path: ${{ steps.check.outputs.manifest }}', publish)

    def test_shards_check_their_own_signer(self):
        compile_ = self.jobs['compile']
        self.assertIn("'--signer-workflow', 'warm-helium-shard.yml'", compile_)
        self.assertIn("'--mode', 'write', '--slot', $env:WARM_SLOT", compile_)
        self.assertIn("manifest-sha256: ${{ steps.manifest.outcome == 'success' && "
                      "steps.build.outputs.manifest-sha256 || '' }}", compile_)

    def test_dispatch_runs_on_main_only(self):
        text = (WORKFLOWS / 'warm-helium-cache.yml').read_text()
        self.assertIn('if [ "$GITHUB_REF" != refs/heads/main ]; then', text)
        self.assertNotIn('\n  cache:\n', text)
        self.assertIn('slot check "$slot" --warm-key "$key"', text)
        self.assertIn('slot: ${{ needs.check.outputs.slot }}', text)


class ReleaseTest(unittest.TestCase):
    """The packages released are the ones the build jobs reported, attested by main.yml"""

    def setUp(self):
        self.main = MAIN_YML.read_text()
        self.main_jobs = jobs(self.main)

    def test_one_build_job_per_architecture(self):
        """A matrix job's outputs are one leg's: each architecture's digests need their own job"""
        for arch in ('x64', 'arm64'):
            job = self.main_jobs[f'build-{arch}']
            with self.subTest(arch=arch):
                self.assertIn('uses: ./.github/workflows/build-steps.yml', job)
                self.assertIn(f'      arch: {arch}\n', job)
                self.assertIn(f"needs.prepare.outputs.{arch} == 'true'", job)
                self.assertNotIn('matrix', job)
        self.assertNotIn('\n  build:\n', self.main)

    def test_check_packages(self):
        check = self.main_jobs['check_packages']
        self.assertIn('needs: [prepare, check, build-x64, build-arm64]', check)
        # Outside the environment release: a release check never waits for it.
        self.assertNotIn('environment:', check)
        self.assertIn('(inputs.release-check || inputs.do-release)', check)
        self.assertIn("!inputs.repro && github.ref == 'refs/heads/main'", check)
        self.assertNotIn('contents: write', check)
        self.assertIn('X64_SUMS: ${{ needs.build-x64.outputs.packages-sha256 }}', check)
        self.assertIn('ARM64_SUMS: ${{ needs.build-arm64.outputs.packages-sha256 }}', check)
        self.assertIn('X64_OK: ${{ needs.build-x64.outputs.thinlto-ok }}', check)
        found = steps(check, 6)
        order = list(found)
        dry = found['Check the packages']
        self.assertIn('--no-attestations', dry)
        self.assertIn('--producer-sums', dry)
        self.assertLess(order.index('Check the packages'), order.index('Verify each installer and archive'))
        self.assertLess(check.index('--no-attestations'), check.index('actions/attest-build-provenance'))
        verify = found['Verify each installer and archive']
        for part in ('--signer-workflow main.yml', '--ref "$GITHUB_REF"', '--source-digest "$GITHUB_SHA"',
                     '--run-id "$GITHUB_RUN_ID"', '--run-attempt "$GITHUB_RUN_ATTEMPT"', '--producer-sums'):
            with self.subTest(part=part):
                self.assertIn(part, verify)
        self.assertNotIn('--no-attestations', verify)
        self.assertIn('checksums-sha256: ${{ steps.verify.outputs.digest }}', check)

    def test_publisher_requires_verified_digests_and_cannot_sign(self):
        publish = self.main_jobs['publish']
        self.assertIn("needs.check_packages.result == 'success'", publish)
        self.assertNotIn('id-token: write', publish)
        self.assertNotIn('attestations: write', publish)
        self.assertIn('needs.check_packages.outputs.checksums-sha256', publish)
        self.assertLess(publish.index('sha256sum -c -'), publish.index('release publish'))
        own = steps(publish, 6)['Publish to this repository']
        for part in ('dist/*.exe dist/*.zip SHA256SUMS.txt', '--existing reuse-prerelease',
                     "--prune-prefix ''", '--anchor-run-id "$GITHUB_RUN_ID"', '--target "$GITHUB_SHA"'):
            with self.subTest(part=part):
                self.assertIn(part, own)
        dev = steps(publish, 6)["Publish to zelium's dev pre-release"]
        for part in ('release dev-assets --platform windows', '--repo zeliumhq/zelium --tag dev',
                     '--no-tag', '--prune-prefix zelium-dev-windows-'):
            with self.subTest(part=part):
                self.assertIn(part, dev)
        notes = steps(publish, 6)['Write how to verify the packages']
        self.assertIn('release notes --signer-workflow main.yml', notes)

    def test_release_check_has_no_publication_rights(self):
        for name in ('build-x64', 'build-arm64'):
            self.assertIn('release-build: ${{ inputs.do-release || inputs.release-check }}',
                          self.main_jobs[name])
            self.assertIn('release-check: ${{ inputs.release-check }}', self.main_jobs[name])
        for name in ('publish', 'anchor'):
            self.assertIn('inputs.do-release && !inputs.release-check', self.main_jobs[name])
        self.assertIn('release anchor create', self.main_jobs['anchor'])

    def test_never_released_without_the_smoke_test(self):
        """build-steps.yml runs smoke.yml (smoke: true) and fails with it; check_packages and
        publish need both builds to have succeeded"""
        self.assertNotIn('\n  smoke:\n', self.main)
        self.assertNotIn('uses: ./.github/workflows/smoke.yml', self.main)
        for name in ('build-x64', 'build-arm64'):
            with self.subTest(job=name):
                self.assertIn('      smoke: ${{ !inputs.repro }}\n', self.main_jobs[name])
        text = BUILD_STEPS_YML.read_text()
        smoke = jobs(text)['smoke']
        self.assertIn('uses: ./.github/workflows/smoke.yml', smoke)
        self.assertIn('inputs.smoke', smoke)
        publish = self.main_jobs['publish']
        self.assertIn('needs: [prepare, check, build-x64, build-arm64, check_packages]', publish)
        self.assertIn('inputs.do-release && !inputs.release-check && !inputs.repro', publish)
        self.assertIn('!cancelled() && !failure()', publish)
        for job in (publish, self.main_jobs['check_packages']):
            for term in ("needs.prepare.result == 'success'", "needs.check.result == 'success'",
                         "needs.build-x64.result == 'success'", "needs.build-arm64.result == 'success'"):
                self.assertIn(term, ' '.join(job.split()))
        self.assertIn("needs.check_packages.result == 'success'", publish)

    def test_publish_in_the_environment_release(self):
        self.assertIn('    environment: release\n', self.main_jobs['publish'])
        for name, job in self.main_jobs.items():
            if name != 'publish':
                with self.subTest(job=name):
                    self.assertNotIn('environment:', job)

    @unittest.skipUnless(has_ci_package(), 'no zelium CI package (ZELIUM_CI or the submodule)')
    def test_only_the_reported_packages_pass(self):
        check = steps(self.main_jobs['check_packages'], 6)['Check the packages']
        dry = run_blocks(check)[0][1]
        verify = run_blocks(steps(self.main_jobs['publish'], 6)[
            'Require the exact packages verified after smoke testing'])[0][1]
        tag = '0.23.3.1-01234567'
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            dist = temp / 'dist'
            dist.mkdir()
            sums = {}
            for arch in ('x64', 'arm64'):
                lines = []
                for suffix in ('installer.exe', 'mini-installer.exe', 'windows.zip'):
                    name = f'zelium_{tag}_{arch}-{suffix}'
                    (dist / name).write_bytes(name.encode())
                    lines.append(f'{hashlib.sha256(name.encode()).hexdigest()}  {name}\n')
                (dist / f'SHA256SUMS-{arch}.txt').write_text(''.join(lines).replace('\n', '\r\n'))
                sums[arch] = ''.join(lines)

            def run(script, arch_args, **env):
                return bash_script(script, {
                    'PATH': os.environ['PATH'], 'ZELIUM_CI': str(CI_DIR), 'RUNNER_TEMP': str(temp),
                    'TAG': tag, 'ARCH_ARGS': arch_args, 'GITHUB_OUTPUT': str(temp / 'out'),
                    'GITHUB_STEP_SUMMARY': str(temp / 'summary'), **env}, cwd=temp)

            (temp / 'producer-sums.txt').write_text(sums['x64'] + sums['arm64'])
            result = run(dry, '--arch x64 --arch arm64')
            self.assertEqual(result.returncode, 0, result.stderr)
            # Not the set of one architecture.
            self.assertNotEqual(run(dry, '--arch x64').returncode, 0)
            # The checksums of all packages, sorted by name, as `release verify-packages` writes.
            combined = ''.join(sorted(sums['x64'].splitlines(True) + sums['arm64'].splitlines(True),
                                      key=lambda line: line.split('  ', 1)[1]))
            digest = hashlib.sha256(combined.encode()).hexdigest()
            ok = run(verify, '', ARCH='both', EXPECTED=digest, X64_SUMS=sums['x64'],
                     ARM64_SUMS=sums['arm64'])
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertEqual((temp / 'SHA256SUMS.txt').read_text(), combined)
            # A package swapped after the build, even with its checksums file rewritten to match.
            archive = dist / f'zelium_{tag}_x64-windows.zip'
            original = archive.read_bytes()
            archive.write_bytes(b'changed')
            listed = dist / 'SHA256SUMS-x64.txt'
            listed.write_text(listed.read_text().replace(hashlib.sha256(original).hexdigest(),
                                                         hashlib.sha256(b'changed').hexdigest()))
            self.assertNotEqual(run(dry, '--arch x64 --arch arm64').returncode, 0)
            self.assertNotEqual(run(verify, '', ARCH='both', EXPECTED=digest, X64_SUMS=sums['x64'],
                                    ARM64_SUMS=sums['arm64']).returncode, 0)
            archive.write_bytes(original)
            listed.write_text(sums['x64'])
            extra = dist / 'extra.txt'
            extra.write_text('unexpected')
            self.assertNotEqual(run(dry, '--arch x64 --arch arm64').returncode, 0)


class ReproTest(unittest.TestCase):
    """main.yml's repro build reads only what its own shards compiled, and is never released"""

    def setUp(self):
        self.main = MAIN_YML.read_text()
        self.main_jobs = jobs(self.main)

    def test_cold_link_and_own_slot(self):
        for name in ('build-x64', 'build-arm64'):
            with self.subTest(job=name):
                self.assertIn('cold-link: ${{ inputs.repro }}', self.main_jobs[name])
                self.assertIn("repro-slot: ${{ inputs.repro && needs.prepare.outputs.repro-slot || '' }}",
                              self.main_jobs[name])
                self.assertIn('thinlto-check: ${{ inputs.thinlto-check }}', self.main_jobs[name])
        self.assertIn("COLD_LINK: ${{ inputs.cold-link && 'true' || 'false' }}", BUILD_STEPS_YML.read_text())
        text = BUILD_STEPS_YML.read_text()
        stages = text.count('- uses: ./.github/actions/stage\n')
        self.assertEqual(stages, 2)  # the anchored stage steps and the package job
        self.assertEqual(text.count('          repro-slot: ${{ inputs.repro-slot }}\n'), stages)

    def test_never_released(self):
        check = [block for _, block in run_blocks(self.main_jobs['prepare'])
                 if 'A repro build is official x64' in block]
        self.assertEqual(len(check), 1)
        condition_ = check[0].split('if [ "$REPRO" = true ]', 1)[1].split('::error::A repro', 1)[0]
        for term in ('[ "$DO_RELEASE" = true ]', '[ "$PROFILE" != official ]', '[ "$ARCH" != x64 ]',
                     '[ "$RUNNER" != windows-2025 ]'):
            self.assertIn(term, condition_)
        # As the shards, whose compiles the build has to find.
        self.assertIn('runs-on: windows-2025\n', SHARD_YML.read_text())

    def test_shards_compile_the_build_tree_into_the_runs_slot(self):
        shards = self.main_jobs['repro-shards']
        self.assertIn('if: inputs.repro\n', shards)
        self.assertIn('uses: ./.github/workflows/warm-helium-shard.yml\n', shards)
        self.assertIn('slot: ${{ needs.prepare.outputs.repro-slot }}\n', shards)
        # The Helium this repository pins: no helium-commit.
        self.assertNotIn('helium-commit', shards)
        build = self.main_jobs['build-x64']
        self.assertIn('repro-shards', build.split('\n    if:', 1)[0])
        # Without !cancelled(), the skipped shards of any other build would skip it.
        self.assertIn('if: >-\n      !cancelled() && ', build)
        self.assertIn('slot repro --platform windows --arch x64 --run-id "$GITHUB_RUN_ID"', self.main)
        shard = SHARD_YML.read_text()
        self.assertIn('WARM_SLOT: ${{ inputs.slot }}.helium-${{ inputs.warm-key }}.shard-'
                      '${{ inputs.shard }}\n', shard)
        self.assertIn("if (-not $env:HELIUM_COMMIT) { $warm += '--warm-exact' }", shard)
        self.assertIn("- name: Check out Helium ${{ inputs.warm-key }}\n"
                      "        if: inputs.helium-commit != ''\n", shard)


class BumpTest(unittest.TestCase):
    """bump.yml moves the submodule only to a CI package that writes the same chain"""

    def test_chain_checked_before_the_submodule_moves(self):
        bump = (WORKFLOWS / 'bump.yml').read_text()
        script = step_script(bump, "Move the zelium submodule to zelium's main")
        self.assertLess(script.index('chain --platform windows --check'), script.index('echo "commit=$main"'))
        self.assertIn('diff --quiet "$pin" "$main" -- ci tools/reapi-trust-proxy', script)
        self.assertNotIn('.github/workflows/build-steps.yml\n          git add', script)
        self.assertNotIn('git add .github', bump)

    def test_only_publish_the_checked_commit(self):
        bump = (WORKFLOWS / 'bump.yml').read_text()
        flow = jobs(bump)
        self.assertNotIn('pull-requests:', bump)
        self.assertNotIn('gh pr', bump)
        self.assertIn('permissions:\n  contents: read', bump)
        for job in ('bump', 'validate'):
            self.assertNotIn('contents: write', flow[job])
        self.assertIn("if: github.ref == 'refs/heads/main'", flow['bump'])
        self.assertIn("if: steps.bump.outputs.waiting != 'true'", flow['bump'])
        self.assertIn("if: needs.bump.outputs.helium != '' || needs.bump.outputs.zelium != ''", flow['stage'])
        self.assertIn('uses: ./.github/workflows/lint.yml', flow['validate'])
        self.assertIn('candidate: ${{ needs.stage.outputs.candidate }}', flow['validate'])
        self.assertIn('needs: [bump, stage, validate]', flow['publish'])
        self.assertIn("if: github.ref == 'refs/heads/main' && needs.validate.result == 'success'",
                      flow['publish'])
        self.assertIn('ref: ${{ needs.stage.outputs.candidate }}', flow['publish'])
        self.assertIn("if: always() && needs.stage.result == 'success'", flow['cleanup'])
        self.assertIn('BRANCH: ${{ needs.stage.outputs.branch }}', flow['cleanup'])
        self.assertEqual(bump.count('actions/checkout@'), bump.count('persist-credentials: false'))
        for job in ('stage', 'publish'):
            self.assertNotIn('submodules:', flow[job])
            self.assertIn('echo "::add-mask::$auth"', flow[job])
        self.assertNotIn('git config http', bump)
        self.assertNotIn('gh auth setup-git', bump)

    def test_fast_forward(self):
        bump = (WORKFLOWS / 'bump.yml').read_text()
        commit = step_script(bump, 'Commit the submodule updates')
        stage = step_script(bump, 'Push the candidate')
        publish = step_script(bump, 'Fast-forward main')
        for helium, zelium, race in (('1' * 40, '', ''), ('', '2' * 40, ''),
                                     ('1' * 40, '2' * 40, ''), ('1' * 40, '', 'windows'),
                                     ('', '2' * 40, 'zelium')):
            with self.subTest(helium=helium, zelium=zelium, race=race), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                remote = root / 'origin.git'
                output = root / 'output'

                def git(*args):
                    return subprocess.check_output(['git', *args], cwd=root, text=True).strip()

                git('init', '-q', '-b', 'main')
                git('init', '-q', '--bare', '-b', 'main', str(remote))
                git('remote', 'add', 'origin', str(remote))
                git('config', 'url.' + str(remote) + '.insteadOf', 'https://github.com/zeliumhq/zelium.git')
                for path in ('helium-windows', 'zelium'):
                    git('update-index', '--add', '--cacheinfo', '160000,' + 'a' * 40 + ',' + path)
                git('-c', 'user.name=Test', '-c', 'user.email=test@example.org', 'commit', '-qm', 'Base')
                git('push', '-q', 'origin', 'main')
                base = git('rev-parse', 'HEAD')
                env = dict(PATH=os.environ['PATH'], GITHUB_OUTPUT=str(output), GITHUB_SHA=base,
                           GITHUB_RUN_ID='42', GITHUB_RUN_ATTEMPT='1', HELIUM=helium, ZELIUM=zelium,
                           GH_TOKEN='', SOURCE=base)
                result = bash_script(commit, env, root)
                self.assertEqual(result.returncode, 0, result.stderr)
                values = dict(line.split('=', 1) for line in output.read_text().splitlines())
                env['BRANCH'] = values['branch']
                result = bash_script(stage, env, root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(git('--git-dir', str(remote), 'rev-parse', 'main'), base)
                self.assertEqual(git('rev-parse', 'HEAD:helium-windows'), helium or 'a' * 40)
                self.assertEqual(git('rev-parse', 'HEAD:zelium'), zelium or 'a' * 40)
                expected = values['candidate']
                if race == 'windows':
                    other = git('commit-tree', 'HEAD^{tree}', '-p', base, '-m', 'Concurrent update')
                    git('push', '-q', 'origin', other + ':refs/heads/main')
                    env['SOURCE'] = expected = other
                elif race == 'zelium':
                    env['SOURCE'] = 'f' * 40
                    expected = base
                result = bash_script(publish, env, root)
                self.assertEqual(result.returncode == 0, not race, result.stderr)
                self.assertEqual(git('--git-dir', str(remote), 'rev-parse', 'main'), expected)


class WindowsSdkTest(unittest.TestCase):
    """The Windows SDK: all of its features, installed while the job does other work"""

    def setUp(self):
        self.script = (ACTIONS / 'prepare-environment' / 'windows-sdk.ps1').read_text()
        self.code = '\n'.join(line for line in self.script.splitlines()
                              if not line.lstrip().startswith('#'))

    def test_all_features(self):
        # Every compile's cache key covers all of the SDK's headers (helium-windows'
        # third_party/helium_win_headers), and the cache's results were all made with every
        # feature: a selection without OptionId.DesktopCPParm64 lacks shared\ksarm64.h, and a
        # build with it missed every compile.
        self.assertIn("-ArgumentList '/quiet', '/norestart', '/features', '+', '/log', $log", self.code)
        self.assertEqual(self.code.count("'/features'"), 1)
        self.assertNotIn('OptionId.', self.code)
        self.assertNotIn('$Arm64', self.code)
        self.assertNotIn('$Full', self.code)

    def test_checks_the_files_the_build_needs(self):
        required = self.script.split('$REQUIRED = @(', 1)[1].split('\n)', 1)[0]
        for path in ('"Include\\$version\\um\\Windows.h"', "'Debuggers\\x64\\dbghelp.dll'",
                     '"bin\\$version\\x64\\rc.exe"', '"Lib\\$version\\ucrt\\x64\\ucrt.lib"',
                     "'Debuggers\\arm64\\dbghelp.dll'", '"Lib\\$version\\ucrt\\arm64\\ucrt.lib"',
                     '"Lib\\$version\\um\\arm64\\kernel32.lib"',
                     # Only a full install has it: a guard for the cache key.
                     '"Include\\$version\\shared\\ksarm64.h"'):
            with self.subTest(path=path):
                self.assertIn(path, required)
        self.assertIn("$version = '10.0.28000.0'", self.script)

    def test_started_by_prepare_environment_and_awaited(self):
        prepare = (ACTIONS / 'prepare-environment' / 'action.yml').read_text()
        self.assertIn("(Join-Path $env:GITHUB_ACTION_PATH 'windows-sdk.ps1') start", prepare)
        self.assertNotIn('windows-sdk.ps1 wait', ''.join(block for _, block in run_blocks(prepare)))
        self.assertIn("'start' {", self.script)
        self.assertIn('Start-Process', self.script.split("'start' {", 1)[1].split("\n  '", 1)[0])
        shard = jobs(SHARD_YML.read_text())['compile']
        shard_steps = steps(shard, indent=6)
        order = list(shard_steps)
        self.assertIn('windows-sdk.ps1 wait', shard_steps['Wait for the Windows SDK'])
        compile_step = next(name for name in order if name.startswith('Compile shard'))
        self.assertIn("'cache', 'run'", shard_steps[compile_step])
        self.assertEqual(order.index('Wait for the Windows SDK') + 1, order.index(compile_step))

    def test_parses(self):
        pwsh = shutil.which('pwsh')
        if not pwsh:
            self.skipTest('no pwsh')
        files = sorted(GITHUB_DIR.rglob('*.ps1'))
        script = ''.join(
            f"$e = $null; [void][Management.Automation.Language.Parser]::ParseFile('{path}', "
            f"[ref]$null, [ref]$e); if ($e) {{ $e | ForEach-Object {{ Write-Output \"{path}: $_\" }} }}\n"
            for path in files)
        result = subprocess.run([pwsh, '-NoProfile', '-NonInteractive', '-Command', script],
                                capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (0, ''), result.stderr)


class StepsDoNotStartBackgroundProcessesTest(unittest.TestCase):
    """A process that a step's shell starts and leaves running holds the step's output, so 5
    seconds after the shell exits the runner kills the step's process tree, which it finds by
    parent process ID from the shell's (actions/runner's ProcessInvoker). The one background job,
    the Windows SDK's, is started by a pwsh of its own (windows-sdk.ps1 start) that has exited by
    then, which that walk never gets past."""

    def test_no_run_block_starts_one(self):
        files = sorted(WORKFLOWS.glob('*.yml')) + sorted(ACTIONS.glob('*/action.yml'))
        self.assertIn(ACTIONS / 'stage' / 'action.yml', files)
        for path in files:
            for number, block in run_blocks(path.read_text()):
                for word in ('Start-Process', 'Start-Job', 'nohup', 'disown'):
                    with self.subTest(path=path.name, line=number, word=word):
                        self.assertNotIn(word, block)


class EpochTest(unittest.TestCase):
    """Slots carry the cache's epoch (_e<N>) when the variable ZELIUM_CACHE_MIN_EPOCH sets one,
    as build-steps.yml's ZELIUM_CACHE_SLOT does"""

    def check(self, script, variable, base='base'):
        for epoch, suffix in (('', ''), ('0', ''), ('7', '_e7'), ('12', '_e12')):
            with self.subTest(epoch=epoch):
                result = bash_script(f'{variable}=base\n{script}\necho "${variable}"',
                                     {'PATH': os.environ['PATH'], 'EPOCH': epoch})
                self.assertEqual((result.returncode, result.stdout.strip().splitlines()[-1]),
                                 (0, base + suffix), result.stderr)
        result = bash_script(f'{variable}=base\n{script}', {'PATH': os.environ['PATH'],
                                                            'EPOCH': '1; true'})
        self.assertNotEqual(result.returncode, 0)

    def test_warm_up_slot(self):
        text = (WORKFLOWS / 'warm-helium-cache.yml').read_text()
        self.assertIn('EPOCH: ${{ vars.ZELIUM_CACHE_MIN_EPOCH }}', text)
        script = text.split('if ! [[ "$EPOCH" =~ ^[0-9]*$ ]]; then', 1)[1].split('fi\n', 2)
        self.check('if ! [[ "$EPOCH" =~ ^[0-9]*$ ]]; then' + script[0] + 'fi\n' + script[1] + 'fi\n',
                   'slot', 'win-x64-official')

    def test_repro_slot(self):
        text = MAIN_YML.read_text()
        self.assertIn('EPOCH: ${{ vars.ZELIUM_CACHE_MIN_EPOCH }}', text)
        script = text.split('if ! [[ "$EPOCH" =~ ^[0-9]*$ ]]; then', 1)[1].split('fi\n', 2)
        self.check('if ! [[ "$EPOCH" =~ ^[0-9]*$ ]]; then' + script[0] + 'fi\n' + script[1] + 'fi\n',
                   'repro_slot')

    def test_chain_slot(self):
        text = BUILD_STEPS_YML.read_text()
        self.assertIn("ZELIUM_CACHE_MIN_EPOCH: ${{ vars.ZELIUM_CACHE_MIN_EPOCH || '0' }}", text)
        self.assertIn('cache-min-epoch: ${{ env.ZELIUM_CACHE_MIN_EPOCH }}', text)

    def test_shards_require_it(self):
        shard = SHARD_YML.read_text()
        self.assertIn("ZELIUM_CACHE_MIN_EPOCH: ${{ vars.ZELIUM_CACHE_MIN_EPOCH || '0' }}", shard)
        compile_ = jobs(shard)['compile']
        self.assertIn("'--min-epoch', $env:ZELIUM_CACHE_MIN_EPOCH,", compile_)
        self.assertIn("'--revoked-file', (Join-Path $env:ZELIUM_CI 'revoked.txt')", compile_)
        self.assertIn('    environment: cache-write\n', jobs(shard)['publish'])


if __name__ == '__main__':
    unittest.main()
