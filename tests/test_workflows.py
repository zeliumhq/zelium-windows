# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of what the workflows guarantee about zelium's remote cache, and of their scripts.

    python3 -m unittest discover -s tests
"""

import hashlib
import json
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
from tools import gen_build_steps  # noqa: E402

GITHUB_DIR = ROOT_DIR / '.github'
MAIN_YML = GITHUB_DIR / 'workflows' / 'main.yml'
BUILD_STEPS_YML = GITHUB_DIR / 'workflows' / 'build-steps.yml'
STAGE_DIR = GITHUB_DIR / 'actions' / 'stage'

RUN_KEY = re.compile(r'^(?P<indent> *)(?P<item>- )?run: ?(?P<value>.*)$')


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
    for line in text.splitlines():
        match = re.match(r'^  ([A-Za-z0-9_-]+):$', line)
        if match:
            name = match[1]
            found[name] = []
        elif name and line and not line.startswith('  '):
            name = None
        if name:
            found[name].append(line)
    return {name: '\n'.join(lines) for name, lines in found.items()}


class HostedRunnersTest(unittest.TestCase):

    def test_main_yml_allows_write_on_the_same_runners(self):
        text = MAIN_YML.read_text()
        match = re.search(r'^ *([^\n]*)\) hosted=true ;;$', text, re.MULTILINE)
        self.assertIsNotNone(match, 'main.yml has no "...) hosted=true ;;" case')
        labels = tuple(label.strip() for label in match[1].split('|'))
        self.assertEqual(labels, gen_build_steps.HOSTED_RUNNERS)

    def test_only_github_images(self):
        for label in gen_build_steps.HOSTED_RUNNERS:
            with self.subTest(label=label):
                self.assertRegex(label, r'^windows-[a-z0-9-]+$')
                self.assertNotIn('self-hosted', label)


class CacheJobTest(unittest.TestCase):

    def setUp(self):
        self.jobs = jobs(BUILD_STEPS_YML.read_text())
        self.cache_jobs = {
            name: job for name, job in self.jobs.items() if name.startswith('cache-')
        }

    def test_build_steps_yml_is_generated(self):
        self.assertEqual(BUILD_STEPS_YML.read_text(),
                         gen_build_steps.generate(gen_build_steps.current_stages()))

    def test_one_per_stage(self):
        stages = [name for name in self.jobs if name.startswith('stage-')]
        self.assertTrue(stages)
        self.assertEqual(len(self.cache_jobs), len(stages))

    def test_signs_only_main_writes_from_github_runners(self):
        hosted = json.dumps(list(gen_build_steps.HOSTED_RUNNERS), separators=(',', ':'))
        for name, job in self.cache_jobs.items():
            with self.subTest(job=name):
                condition = job.split('    if: >-\n', 1)[1].split('\n    runs-on:', 1)[0]
                condition = ' '.join(condition.split())
                self.assertIn("inputs.cache == 'write'", condition)
                self.assertIn("github.ref == 'refs/heads/main'", condition)
                # fromJSON(inputs.runs-on) is what the stage ran on: one label, or an array of a
                # self-hosted runner's, which contains() never finds in the list.
                self.assertIn(f"contains(fromJSON('{hosted}'), fromJSON(inputs.runs-on))",
                              condition)
                self.assertIn('runs-on: ubuntu-latest', job)

    def test_inspects_before_signing(self):
        for name, job in self.cache_jobs.items():
            with self.subTest(job=name):
                inspect = job.index('reapi-trust-proxy inspect -in manifest/ac.new.zst '
                                    '-expected-slot "$SLOT"')
                attest = job.index('uses: actions/attest-build-provenance@')
                publish = job.index('push-manifest')
                self.assertLess(inspect, attest)
                self.assertLess(attest, publish)

    def test_masks_the_server_before_using_it(self):
        for name, job in self.cache_jobs.items():
            with self.subTest(job=name):
                script = [block for _, block in run_blocks(job) if 'push-manifest' in block][0]
                self.assertLess(script.index('::add-mask::'), script.index('push-manifest'))

    def test_mask_script(self):
        """The publish step's masking, run with bash on a few endpoints"""
        bash = Path('/bin/bash')
        if not bash.exists():
            self.skipTest('no bash')
        job = next(iter(self.cache_jobs.values()))
        script = [block for _, block in run_blocks(job) if 'push-manifest' in block][0]
        script = script[:script.index('pki=')]
        for endpoint, masks in (
            ('grpcs://203.0.113.10:57796', ['203.0.113.10:57796', '203.0.113.10']),
            ('grpcs://cache.example:443/', ['cache.example:443', 'cache.example']),
            ('cache.example', ['cache.example', 'cache.example']),
            ('grpcs://[2001:db8::1]:443', ['[2001:db8::1]:443', '2001:db8::1']),
        ):
            with self.subTest(endpoint=endpoint):
                result = subprocess.run([str(bash), '-eo', 'pipefail', '-c', script],
                                        env={'ZELIUM_CACHE_ENDPOINT': endpoint},
                                        capture_output=True,
                                        text=True,
                                        check=True)
                self.assertEqual(result.stdout.splitlines(), [f'::add-mask::{m}' for m in masks])


def steps(text):
    """The steps of an action or job by name, each as its text"""
    found = {}
    for block in re.split(r'\n(?=    - name: )', text)[1:]:
        found[block.split('\n', 1)[0].split('- name: ', 1)[1].strip()] = block
    return found


class WarmUpTest(unittest.TestCase):
    """warm-helium-shard.yml signs only from a job without build code, on main"""

    def setUp(self):
        self.text = (GITHUB_DIR / 'workflows' / 'warm-helium-shard.yml').read_text()
        self.jobs = jobs(self.text.split('\njobs:\n', 1)[1])

    def test_only_publish_signs(self):
        self.assertEqual(sorted(self.jobs), ['compile', 'publish'])
        self.assertNotIn('id-token', self.jobs['compile'])
        self.assertNotIn('attestations: write', self.jobs['compile'])
        self.assertIn('permissions:\n  contents: read\n', self.text)
        publish = self.jobs['publish']
        self.assertIn('runs-on: ubuntu-latest', publish)
        self.assertIn("github.ref == 'refs/heads/main'", publish)
        self.assertNotIn('actions/checkout', publish)

    def test_inspects_before_signing(self):
        publish = self.jobs['publish']
        inspect = publish.index('reapi-trust-proxy inspect -in manifest/ac.new.zst '
                                '-expected-slot "$WARM_SLOT"')
        attest = publish.index('uses: actions/attest-build-provenance@')
        self.assertLess(publish.index('sha256sum -c -'), inspect)
        self.assertLess(inspect, attest)
        self.assertLess(attest, publish.index('push-manifest -slot "$WARM_SLOT"'))

    def test_shards_check_their_own_signer(self):
        script = (STAGE_DIR / 'remote-cache.ps1').read_text()
        self.assertIn("$WarmSigner = 'warm-helium-shard.yml'", script)
        self.assertIn('Start-ReapiProxy write $env:WARM_SLOT $WarmSigner', self.jobs['compile'])
        # Builds verify the shards' manifests against the shards' signer, never their own.
        warm = script.split('function Get-WarmManifests', 1)[1].split('\nfunction ', 1)[0]
        self.assertIn('Get-CacheSigner $WarmSigner', warm)
        self.assertIn("-expected-slot $warmSlot", warm)

    def test_dispatch_runs_on_main_only(self):
        text = (GITHUB_DIR / 'workflows' / 'warm-helium-cache.yml').read_text()
        self.assertIn('if [ "$GITHUB_REF" != refs/heads/main ]; then', text)


class CacheProxyStepsTest(unittest.TestCase):
    """The stage's proxy is started in one step and serves siso in a later one"""

    def setUp(self):
        self.steps = steps((STAGE_DIR / 'action.yml').read_text())
        self.order = list(self.steps)

    def test_checked_before_the_build(self):
        names = ('Start the cache proxy', 'Remove the cache credentials', 'Check the cache proxy',
                 'Build', 'Stop the cache proxy')
        self.assertEqual([self.order.index(name) for name in names],
                         sorted(self.order.index(name) for name in names))
        check = self.steps['Check the cache proxy']
        self.assertIn("if: steps.cache-start.outcome == 'success'", check)
        self.assertIn('Assert-ProxyServing', check)

    def test_credentials_stay_in_the_start_step(self):
        for name, step in self.steps.items():
            with self.subTest(step=name):
                if name == 'Start the cache proxy':
                    self.assertIn('ZELIUM_CACHE_CLIENT_KEY:', step)
                else:
                    self.assertNotIn('ZELIUM_CACHE_', step)
                    self.assertNotIn('inputs.cache-client-key', step)


@unittest.skipUnless(shutil.which('pwsh'), 'no pwsh')
class CacheProxyScriptTest(unittest.TestCase):
    """remote-cache.ps1 and detached-process.cs, run with pwsh (Windows' process calls aside)"""

    def pwsh(self, script, env=None):
        with tempfile.TemporaryDirectory() as temp:
            environ = {**os.environ, 'RUNNER_TEMP': temp, **(env or {})}
            return subprocess.run([
                'pwsh', '-NoLogo', '-NoProfile', '-NonInteractive', '-Command',
                f". '{STAGE_DIR / 'remote-cache.ps1'}'\n{script}"
            ],
                                  env=environ,
                                  capture_output=True,
                                  text=True,
                                  check=False,
                                  timeout=120)

    def test_detached_process_compiles(self):
        result = self.pwsh(
            'Initialize-DetachedProcess; [ZeliumDetachedProcess]::Start.OverloadDefinitions')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('static System.Diagnostics.Process Start(', result.stdout)

    def test_proxy_environment_has_no_secrets(self):
        secrets = {
            'GH_TOKEN': 'gh-secret',
            'GITHUB_TOKEN': 'github-secret',
            'ZELIUM_CACHE_ENDPOINT': 'grpcs://cache.example:443',
            'ZELIUM_CACHE_CA_CERT': 'ca-secret',
            'ZELIUM_CACHE_CLIENT_CERT': 'cert-secret',
            'ZELIUM_CACHE_CLIENT_KEY': 'key-secret',
            'ACTIONS_ID_TOKEN_REQUEST_TOKEN': 'oidc-secret',
        }
        result = self.pwsh('Get-ProxyEnvironment', {
            **secrets, 'RUNNER_TRACKING_ID': 'github_tracking', 'ZELIUM_ROOT': 'D:\\zw'
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertIn('RUNNER_TRACKING_ID=github_tracking', lines)
        self.assertIn('ZELIUM_ROOT=D:\\zw', lines)
        for name, value in secrets.items():
            with self.subTest(name=name):
                self.assertFalse([line for line in lines if line.startswith(f'{name}=')])
                self.assertNotIn(value, result.stdout)

    def test_warm_manifests(self):
        with tempfile.TemporaryDirectory() as fake:
            fake = Path(fake)
            # Shards 1 and 3 are main's, 2 is not signed, 4 says it is another slot, 5 to 16 are
            # missing.
            (fake / 'proxy').write_text('''#!/bin/bash
case "$1" in
  pull-manifest)
    slot=$3 out=$5
    case "$slot" in
      *.shard-1 | *.shard-3) printf '%s' "$slot" > "$out" ;;
      *.shard-2) printf bad > "$out" ;;
      *.shard-4) printf other > "$out" ;;
      *) echo "missing slot=$slot" ;;
    esac ;;
  inspect) [ "$(cat "$3")" = "$5" ] ;;
  *) exit 2 ;;
esac
''')
            (fake / 'gh').write_text('''#!/bin/bash
[ "$1 $2" = "attestation verify" ] || exit 2
case "$*" in *"--signer-workflow zeliumhq/zelium-windows/.github/workflows/warm-helium-shard.yml@refs/heads/main "*) ;; *) echo "policy verification failed"; exit 1 ;; esac
if [ "$(cat "$3")" = bad ]; then echo "no attestations found"; exit 1; fi
''')
            for name in ('proxy', 'gh'):
                (fake / name).chmod(0o755)
            result = self.pwsh(
                f"$CacheProxy = '{fake / 'proxy'}'\n"
                "$r = Get-WarmManifests 'win-x64-official' '0.23.3.1-0123456789ab' @('-upstream', 'x')\n"
                "'ARGS ' + ($r.Args -join '|')\n'NOTE ' + $r.Note\n"
                "$s = Get-WarmManifests 'win-x64-official' '' @()\n'EMPTY ' + $s.Args.Count\n"
                "$t = Get-WarmManifests 'win-x64-official' 'not-a-key' @()\n'BAD ' + $t.Args.Count",
                {'PATH': f'{fake}:{os.environ["PATH"]}',
                 'GITHUB_REPOSITORY': 'zeliumhq/zelium-windows'})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            lines = result.stdout.splitlines()
            args = next(line for line in lines if line.startswith('ARGS ')).split(' ', 1)[1]
            slot = 'win-x64-official.helium-0.23.3.1-0123456789ab.shard-'
            parts = args.split('|')
            self.assertEqual(parts[0::2], ['-load-ac-slot', '-load-ac-slot'])
            self.assertEqual([p.split('=', 1)[0] for p in parts[1::2]], [f'{slot}1', f'{slot}3'])
            self.assertTrue(parts[1].endswith('warm-1.zst'), parts[1])
            self.assertIn('NOTE 2 verified (signed by zeliumhq/zelium-windows/.github/workflows/'
                          'warm-helium-shard.yml@refs/heads/main) for Helium 0.23.3.1-0123456789ab',
                          lines)
            self.assertIn('EMPTY 0', lines)
            self.assertIn('BAD 0', lines)

    def test_thinlto_archive(self):
        """Get-ThinltoArchive hands build.py only what build-steps.yml on main signed"""
        with tempfile.TemporaryDirectory() as fake:
            fake = Path(fake)
            (fake / 'proxy').write_text('''#!/bin/bash
[ "$1" = pull-file ] && [ "$3" = win-x64-official.thinlto ] || exit 2
case "$FAKE_THINLTO" in
  signed | bad) printf '%s' "$FAKE_THINLTO" > "$5" ;;
  reset) printf zelium-thinlto-reset-1 > "$5" ;;
  missing) echo "missing slot=$3" ;;
  *) exit 1 ;;
esac
''')
            (fake / 'gh').write_text('''#!/bin/bash
[ "$1 $2" = "attestation verify" ] || exit 2
case "$*" in *"--signer-workflow zeliumhq/zelium-windows/.github/workflows/build-steps.yml@refs/heads/main "*) ;; *) echo "policy verification failed"; exit 1 ;; esac
if [ "$(cat "$3")" = bad ]; then echo "no attestations found"; exit 1; fi
''')
            for name in ('proxy', 'gh'):
                (fake / name).chmod(0o755)
            out = fake / 'out' / 'restore.tar.zst'
            for case, status in (('signed', 'verified'), ('bad', 'unverified'),
                                 ('reset', 'reset'), ('missing', 'missing'),
                                 ('fail', 'unreachable')):
                with self.subTest(case=case):
                    result = self.pwsh(
                        f"$CacheProxy = '{fake / 'proxy'}'\n"
                        "function Start-Sleep {}\n"
                        f"$r = Get-ThinltoArchive 'win-x64-official' '{out}' @('-upstream', 'x')\n"
                        "'STATUS ' + $r.Status",
                        {'PATH': f'{fake}:{os.environ["PATH"]}', 'FAKE_THINLTO': case,
                         'GITHUB_REPOSITORY': 'zeliumhq/zelium-windows'})
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(f'STATUS {status}', result.stdout.splitlines())
                    self.assertEqual(out.exists(), case == 'signed')
                    if case == 'signed':
                        self.assertEqual(out.read_text(), 'signed')
                        out.unlink()

    def test_stop_requires_a_clean_cas_report(self):
        for count in ('0', '1', '-1', 'null', '"0"', None):
            with self.subTest(count=count):
                result = self.pwsh("""
                    $ErrorActionPreference = 'Stop'
                    $env:GITHUB_OUTPUT = Join-Path $env:RUNNER_TEMP 'output'
                    $env:GITHUB_STEP_SUMMARY = Join-Path $env:RUNNER_TEMP 'summary'
                    New-Item -ItemType Directory $CacheDir | Out-Null
                    if ($env:REPORT) {
                        Set-Content -LiteralPath $CacheLog -Value "final stats: $env:REPORT"
                    }
                    Stop-ReapiProxy 'read' 'loaded'
                """, {'REPORT': '{"cas_mismatch_count":' + count + '}' if count else ''})
                self.assertEqual(result.returncode == 0, count == '0', result.stdout + result.stderr)

    def test_check_fails_at_once_without_a_proxy(self):
        result = self.pwsh('Assert-ProxyServing')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('no longer serves on 127.0.0.1:9092', result.stdout + result.stderr)


class TreeHandoffTest(unittest.TestCase):
    """Each stage hands its tree on, and the next one checks that it kept its mtimes"""

    def setUp(self):
        self.steps = steps((STAGE_DIR / 'action.yml').read_text())
        self.order = list(self.steps)

    @staticmethod
    def condition(step):
        match = re.search(r'^      if: (>-\n(?:        .*\n)+|.*\n)', step + '\n', re.MULTILINE)
        return ' '.join(match[1].replace('>-', '').split()) if match else None

    def test_every_unfinished_stage_packs(self):
        """The cache is no reason to start the next stage from fresh sources"""
        self.assertEqual(self.condition(self.steps['Pack the tree']),
                         "inputs.save-tree == 'true' && steps.build.outputs.package-here != 'true'")

    def test_marked_before_packing_and_checked_after_unpacking(self):
        pack = self.steps['Pack the tree']
        self.assertLess(pack.index('python -m zelium_windows.tree mark src'),
                        pack.index('7z a -tzip tree.zip src'))
        self.assertIn('-mtc=on', pack)
        unpack = self.steps['Unpack the tree']
        self.assertLess(unpack.index('7z x tree.zip'),
                        unpack.index('python -m zelium_windows.tree check src'))
        self.assertIn('PYTHONPATH: ${{ env.ZELIUM_ROOT }}', unpack)

    def test_pagefile_before_the_tree(self):
        """The pagefile's reserve for the tree is measured while the tree is not there yet"""
        self.assertLess(self.order.index('Enlarge the pagefile'),
                        self.order.index('Download the tree'))

    def test_build_stops_before_the_pack(self):
        build = self.steps['Build']
        self.assertIn('$env:ZELIUM_STAGE_SECONDS = $jobSeconds - 45 * 60', build)
        self.assertLess(self.order.index('Build'), self.order.index('Pack the tree'))


OUTCOME_TERM = re.compile(r"^steps\.([A-Za-z0-9_-]+)\.outcome == '([a-z]+)'$")


def output_value(text, name):
    """The expression in ${{ }} of an action's output"""
    block = re.search(r'^  ' + re.escape(name) + r':\n((?:    .*\n)+)', text, re.MULTILINE)
    if not block:
        return None
    value = re.search(r'^    value: \$\{\{ (.*) \}\}$', block[1], re.MULTILINE)
    return value[1] if value else None


def step_id(step):
    match = re.search(r'^      id: (\S+)$', step, re.MULTILINE)
    return match[1] if match else None


class UploadIsLastTest(unittest.TestCase):
    """A job that uploaded its tree or packages cannot fail after the upload

    Their outputs are read from the uploads' outcomes, and no step runs after them: a stage once
    failed 5 hours in, its tree uploaded, because the runner could not find pwsh for a step that
    only reported the upload.
    """

    # The action, its output, the upload, the second try at it
    UPLOADS = (
        (STAGE_DIR, 'tree-saved', 'Upload the tree', 'Upload the tree again'),
        (GITHUB_DIR / 'actions' / 'package', 'packaged', 'Upload the packages',
         'Upload the packages again'),
    )

    # The two uploads' outcomes (the runner's steps.<id>.outcome) and the output's value
    CASES = (
        ('uploaded', 'success', 'skipped', True),
        ('uploaded again', 'failure', 'success', True),
        ('both failed', 'failure', 'failure', False),
        ('nothing to upload', 'skipped', 'skipped', False),
        ('cancelled', 'cancelled', 'skipped', False),
    )

    def test_upload_is_the_last_step(self):
        for action, _, upload, retry in self.UPLOADS:
            with self.subTest(action=action.name):
                found = steps((action / 'action.yml').read_text())
                order = list(found)
                self.assertEqual(order[-1], retry)
                self.assertEqual(order.index(retry), order.index(upload) + 1)
                for name in (upload, retry):
                    self.assertIn('uses: actions/upload-artifact@', found[name])
                    self.assertNotRegex(found[name], r'(?m)^      (shell|run):')

    def test_second_try_after_a_failed_first(self):
        for action, _, upload, retry in self.UPLOADS:
            with self.subTest(action=action.name):
                found = steps((action / 'action.yml').read_text())
                self.assertIn('continue-on-error: true', found[upload])
                self.assertIn(f"if: steps.{step_id(found[upload])}.outcome == 'failure'",
                              found[retry])
                # A second failure fails the job.
                self.assertNotIn('continue-on-error', found[retry])

    def test_output_is_read_from_the_uploads(self):
        for action, output, upload, retry in self.UPLOADS:
            text = (action / 'action.yml').read_text()
            found = steps(text)
            ids = {name: step_id(found[name]) for name in (upload, retry)}
            expression = output_value(text, output) or ''
            terms = [OUTCOME_TERM.match(term) for term in expression.split(' || ')]
            with self.subTest(action=action.name):
                self.assertTrue(all(ids.values()), ids)
                # A failed first try's conclusion is success (continue-on-error).
                self.assertNotIn('conclusion', expression)
                self.assertTrue(all(terms), f'{output}: {expression!r}')
                self.assertEqual({term[1] for term in terms}, set(ids.values()))
            if not all(terms) or not all(ids.values()):
                continue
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


if __name__ == '__main__':
    unittest.main()


class ThinltoStepsTest(unittest.TestCase):
    """The stage action's ThinLTO cache steps (zelium_windows/thinlto.py)"""

    def setUp(self):
        self.text = (STAGE_DIR / 'action.yml').read_text()
        self.steps = steps(self.text)
        self.order = list(self.steps)

    def test_order(self):
        names = ('Start the cache proxy', 'Build', 'Pack the ThinLTO cache',
                 'Check the ThinLTO cache', 'Stop the cache proxy', 'Note the ThinLTO cache',
                 'Upload the ThinLTO cache',
                 'Pack the tree')
        self.assertEqual([self.order.index(name) for name in names],
                         sorted(self.order.index(name) for name in names))

    def test_published_only_from_a_clean_write(self):
        condition = TreeHandoffTest.condition(self.steps['Pack the ThinLTO cache'])
        self.assertIn("steps.cache-start.outputs.mode == 'write'", condition)
        self.assertIn("steps.build.outputs.finished == 'true'", condition)
        # Not after the proxy saw a blob that did not match its digest.
        upload = TreeHandoffTest.condition(self.steps['Upload the ThinLTO cache'])
        self.assertIn("steps.cache-stop.outcome == 'success'", upload)
        self.assertIn("steps.thinlto.outcome == 'success'", upload)
        for name in ('Note the ThinLTO cache', 'Pack the ThinLTO cache', 'Upload the ThinLTO cache',
                     'Check the ThinLTO cache'):
            with self.subTest(step=name):
                self.assertIn('continue-on-error: true', self.steps[name])

    def test_restored_only_in_the_first_stage(self):
        start = self.steps['Start the cache proxy']
        self.assertIn("inputs.restore != 'true'", start)
        self.assertIn('$BuildSigner $env:CACHE_WARM_KEY $env:THINLTO_OUT', start)
        build = self.steps['Build']
        self.assertIn("ZELIUM_THINLTO_ARCHIVE: >-\n          ${{ steps.cache-start.outputs.thinlto == 'verified'",
                      build)
        script = (STAGE_DIR / 'remote-cache.ps1').read_text()
        fetch = script.split('function Get-ThinltoArchive', 1)[1].split('\nfunction ', 1)[0]
        self.assertIn('Get-CacheSigner $BuildSigner', fetch)
        self.assertIn('-max-size $ThinltoMaxSize', fetch)

    def test_only_the_job_that_packages_relinks_for_comparison(self):
        condition = TreeHandoffTest.condition(self.steps['Check the ThinLTO cache'])
        self.assertIn("(inputs.save-tree == 'false' || steps.build.outputs.package-here == 'true') &&",
                      condition)
        self.assertIn("inputs.thinlto-check == 'true'", condition)
        self.assertIn("steps.build.outputs.finished == 'true'", condition)
        workflow = jobs(BUILD_STEPS_YML.read_text().split('\njobs:\n', 1)[1])
        callers = {name: job for name, job in workflow.items() if 'uses: ./.github/actions/stage' in job}
        self.assertIn('stage-1', callers)
        self.assertIn('package', callers)
        self.assertRegex(self.text, r"  save-tree:\n(?:    .*\n)*?    default: 'true'")
        for name, job in callers.items():
            with self.subTest(job=name):
                self.assertIn('thinlto-check: ${{ inputs.thinlto-check }}', job)
                self.assertEqual('save-tree: false' in job, name == 'package')

    def test_a_checked_build_is_packaged_after_the_check(self):
        workflow = jobs(BUILD_STEPS_YML.read_text().split('\njobs:\n', 1)[1])
        for name, job in workflow.items():
            if not name.startswith('stage-'):
                continue
            with self.subTest(stage=name):
                self.assertIn('thinlto-verdict: ${{ steps.stage.outputs.thinlto-verdict }}', job)
                self.assertIn("steps.stage.outputs.package-here == 'true' && "
                              "steps.stage.outputs.thinlto-check == 'true'", job)
                self.assertLess(job.index("inputs.release-build && steps.stage.outputs.thinlto-verdict != 'identical'"),
                                job.index('uses: ./.github/actions/package'))
        self.assertIn("join(needs.*.outputs.thinlto-verdict, '')", workflow['thinlto'])
        self.assertIn("contains(needs.*.outputs.thinlto-verdict, 'differ')", workflow['thinlto'])
        check = self.steps['Check the ThinLTO cache']
        self.assertLess(check.index('thinlto.py aside'), check.index('python build.py'))
        self.assertLess(check.index('python build.py'), check.index('thinlto.py verdict'))
        self.assertIn('thinlto.py put-back', check)

    @unittest.skipUnless(shutil.which('pwsh'), 'no pwsh')
    def test_time_for_comparison_and_packaging(self):
        build = self.steps['Build']
        decision = build[build.index('$reserveMinutes ='):build.index('"finished=')]
        script = """
        $jobSeconds = 360 * 60
        $env:ZELIUM_PACKAGE_HERE = 'true'
        function Decide($minutes, $checkRequired, $finished) {
            $elapsed = $minutes * 60
        """ + decision + """
            $packageHere
        }
        Decide 116 $true $true
        Decide 150 $true $true
        Decide 150 $false $true
        Decide 285 $false $true
        Decide 116 $true $false
        $env:ZELIUM_PACKAGE_HERE = 'false'
        Decide 116 $true $true
        """
        result = subprocess.run(['pwsh', '-NoProfile', '-NonInteractive', '-Command', script],
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.splitlines(),
                         ['True', 'False', 'True', 'False', 'False', 'False'])


class ThinltoJobTest(unittest.TestCase):
    """build-steps.yml's thinlto job signs only an archive it checked, from main"""

    def setUp(self):
        self.jobs = jobs(BUILD_STEPS_YML.read_text().split('\njobs:\n', 1)[1])
        self.job = self.jobs['thinlto']

    def test_only_jobs_without_build_code_sign(self):
        for name, job in self.jobs.items():
            with self.subTest(job=name):
                signs = 'id-token: write' in job
                self.assertEqual(signs, name == 'thinlto' or name.startswith('cache-'))
                if signs:
                    self.assertIn('runs-on: ubuntu-latest', job)
                    self.assertNotIn('submodules', job)

    def test_condition(self):
        hosted = json.dumps(list(gen_build_steps.HOSTED_RUNNERS), separators=(',', ':'))
        condition = ' '.join(self.job.split('    if: >-\n', 1)[1].split('\n    runs-on:', 1)[0].split())
        self.assertIn("inputs.cache == 'write'", condition)
        self.assertIn("github.ref == 'refs/heads/main'", condition)
        self.assertIn(f"contains(fromJSON('{hosted}'), fromJSON(inputs.runs-on))", condition)

    def test_checks_before_signing(self):
        job = self.job
        digest = job.index('printf \'%s  %s\\n\' "$ARCHIVE_SHA256" thinlto.tar.zst | sha256sum -c -')
        check = job.index('python3 zelium_windows/thinlto.py check thinlto.tar.zst "$SLOT"')
        attest = job.index('uses: actions/attest-build-provenance@')
        publish = job.index('push-file -slot "$SLOT" -in thinlto.tar.zst')
        self.assertLess(digest, check)
        self.assertLess(check, attest)
        self.assertLess(attest, publish)
        script = [block for _, block in run_blocks(job) if 'push-file' in block][0]
        self.assertLess(script.index('::add-mask::'), script.index('push-file'))
        # Replaces only the archive this build restored.
        self.assertLess(script.index('stat-file -slot "$SLOT"'),
                        script.index('push-file -slot "$SLOT" -in thinlto.tar.zst'))

    def test_plan_reads_the_verdict_steps(self):
        main = MAIN_YML.read_text()
        for name in ('ThinLTO cache check passed', 'ThinLTO cache check found differences'):
            with self.subTest(step=name):
                self.assertIn(f'- name: {name}\n', self.job)
                self.assertIn(f'"{name}"', main)
        self.assertIn('endswith("Publish the ThinLTO cache")', main)
        self.assertIn('name: Publish the ThinLTO cache\n', self.job)


class ReproTest(unittest.TestCase):
    """main.yml's repro build reads only what its own shards compiled, and is never released"""

    def setUp(self):
        self.main = MAIN_YML.read_text()
        self.main_jobs = jobs(self.main.split('\njobs:\n', 1)[1])
        self.stage = steps((STAGE_DIR / 'action.yml').read_text())

    def test_release_can_restore_verified_objects_and_requires_smoke(self):
        self.assertIn('cold-link: ${{ inputs.repro }}', self.main_jobs['build'])
        self.assertIn("COLD_LINK: ${{ inputs.cold-link && 'true' || 'false' }}", BUILD_STEPS_YML.read_text())
        self.assertIn("env.COLD_LINK == 'false'", self.stage['Start the cache proxy'])
        self.assertIn('needs: [prepare, build, smoke, check_packages]', self.main_jobs['publish'])

    def test_release_comparison_blocks_packaging_until_it_passes(self):
        package = jobs(BUILD_STEPS_YML.read_text().split('\njobs:\n', 1)[1])['package']
        self.assertIn("inputs.release-build && contains(needs.*.outputs.thinlto-check, 'true')", package)
        self.assertLess(package.index("steps.stage.outputs.thinlto-verdict != 'identical'"),
                        package.index('uses: ./.github/actions/package'))
        self.assertIn("steps.build.outputs.thinlto-restored != 'true' || steps.build.outputs.thinlto-check == 'true'",
                      self.stage['Pack the ThinLTO cache'])

    def test_release_check_has_no_publication_rights(self):
        self.assertIn('release-build: ${{ inputs.do-release || inputs.release-check }}', self.main_jobs['build'])
        self.assertIn('release-check: ${{ inputs.release-check }}', self.main_jobs['build'])
        for name in ('publish', 'anchor'):
            self.assertIn('inputs.do-release && !inputs.release-check', self.main_jobs[name])
        check = self.main_jobs['check_packages']
        self.assertIn('needs: [prepare, build, smoke]', check)
        self.assertIn('!cancelled()', check)
        for job in ('prepare', 'build', 'smoke'):
            self.assertIn(f"needs.{job}.result == 'success'", check)
        self.assertIn('(inputs.release-check || inputs.do-release)', check)
        self.assertIn("!inputs.repro && github.ref == 'refs/heads/main'", check)
        self.assertLess(check.index('installer.exe mini-installer.exe windows.zip'),
                        check.index('actions/attest-build-provenance'))
        self.assertNotIn('contents: write', check)
        self.assertIn('gh attestation verify', check)
        self.assertIn('--deny-self-hosted-runners', check)

    def test_publisher_requires_verified_digests_and_cannot_sign(self):
        check = self.main_jobs['check_packages']
        self.assertIn('--source-digest "$GITHUB_SHA"', check)
        self.assertIn('steps.validate.outputs.digest', check)
        publish = self.main_jobs['publish']
        self.assertIn("needs.check_packages.result == 'success'", publish)
        self.assertNotIn('id-token: write', publish)
        self.assertNotIn('attestations: write', publish)
        self.assertIn('needs.check_packages.outputs.checksums-sha256', publish)
        self.assertLess(publish.index('sha256sum -c -'), publish.index('gh release'))
        self.assertNotIn('dist/* SHA256SUMS.txt', publish)

    def test_provenance_requires_complete_package_sets(self):
        validate, = [s for _, s in run_blocks(self.main_jobs['check_packages'])
                     if 'installer.exe mini-installer.exe windows.zip' in s]
        verify, = [s for _, s in run_blocks(self.main_jobs['publish']) if 'sha256sum -c -' in s]
        with tempfile.TemporaryDirectory() as temp:
            dist = Path(temp) / 'dist'
            dist.mkdir()
            output = Path(temp) / 'output'

            def accepted(arch, script=validate, expected=''):
                output.write_text('')
                result = subprocess.run(['bash', '-eo', 'pipefail', '-c', script], cwd=temp,
                                        env=dict(os.environ, ARCH=arch, TAG='1', EXPECTED=expected,
                                                 GITHUB_OUTPUT=str(output)), capture_output=True)
                return result.returncode == 0

            for arch in ('x64', 'arm64'):
                sums = []
                for suffix in ('installer.exe', 'mini-installer.exe', 'windows.zip'):
                    name = f'zelium_1_{arch}-{suffix}'
                    data = name.encode()
                    (dist / name).write_bytes(data)
                    sums.append(f'{hashlib.sha256(data).hexdigest()}  {name}\r\n')
                (dist / f'SHA256SUMS-{arch}.txt').write_bytes(''.join(sums).encode())
                self.assertEqual(accepted('x64'), arch == 'x64')
                self.assertEqual(accepted('both'), arch == 'arm64')
            expected = output.read_text().strip().removeprefix('digest=')
            self.assertTrue(accepted('both', verify, expected))
            extra = dist / 'extra.txt'
            extra.write_text('unexpected')
            self.assertFalse(accepted('both'))
            extra.unlink()
            archive = dist / 'zelium_1_x64-windows.zip'
            original = archive.read_bytes()
            archive.write_bytes(b'changed')
            self.assertFalse(accepted('both'))
            # Even replacing the checksums cannot change the approved package set.
            sums = dist / 'SHA256SUMS-x64.txt'
            sums.write_text(sums.read_text().replace(hashlib.sha256(original).hexdigest(),
                                                     hashlib.sha256(b'changed').hexdigest()))
            self.assertTrue(accepted('both'))
            self.assertFalse(accepted('both', verify, expected))
            archive.write_bytes(b'')
            self.assertFalse(accepted('both'))

    def test_signing_credentials_are_for_release_packages_only(self):
        for line in BUILD_STEPS_YML.read_text().splitlines():
            if any(name in line for name in ('secrets.AZURE_', 'secrets.WINDOWS_PFX_', 'secrets.EVS_')):
                self.assertIn("inputs.release-build && !inputs.release-check && inputs.repro-slot == '' && github.ref == 'refs/heads/main'", line)

    def test_never_released(self):
        publish = self.main_jobs['publish']
        self.assertIn('inputs.do-release && !inputs.release-check && !inputs.repro', publish)
        self.assertIn('!cancelled() && !failure()', publish)
        for job in ('prepare', 'build', 'smoke'):
            self.assertIn(f"needs.{job}.result == 'success'", publish)
        check = [block for _, block in run_blocks(self.main_jobs['prepare'])
                 if 'A repro build is official x64' in block]
        self.assertEqual(len(check), 1)
        condition = check[0].split('if [ "$REPRO" = true ]', 1)[1].split('::error::A repro', 1)[0]
        for term in ('[ "$DO_RELEASE" = true ]', '[ "$PROFILE" != official ]', '[ "$ARCH" != x64 ]',
                     '[ "$RUNNER" != windows-2025 ]'):
            self.assertIn(term, condition)
        # As the shards, whose compiles the build has to find.
        self.assertIn('runs-on: windows-2025\n',
                      (GITHUB_DIR / 'workflows' / 'warm-helium-shard.yml').read_text())

    def test_build_only_reads(self):
        script = [block for _, block in run_blocks(self.main_jobs['cache'])
                  if 'mode=write why=' in block][0]
        repro = script.split('if [ "$REPRO" = true ]; then', 1)[1]
        self.assertLess(repro.index('if [ "$mode" != write ]; then'), repro.index('exit 1'))
        self.assertLess(repro.index('exit 1'), repro.index('mode=read why='))
        self.assertLess(repro.index('mode=read why='), repro.index('echo "mode=$mode"'))
        start = self.stage['Start the cache proxy']
        self.assertIn("CACHE_MODE: ${{ inputs.repro-slot != '' && 'read' || inputs.cache }}", start)
        self.assertIn("CACHE_SLOT: ${{ inputs.repro-slot || format('win-{0}-{1}', inputs.arch, "
                      "inputs.profile) }}", start)

    def test_every_stage_gets_the_slot(self):
        text = BUILD_STEPS_YML.read_text()
        stages = text.count('- uses: ./.github/actions/stage\n')
        self.assertGreater(stages, 1)
        self.assertEqual(text.count('          repro-slot: ${{ inputs.repro-slot }}\n'), stages)
        self.assertIn("repro-slot: ${{ inputs.repro && needs.prepare.outputs.repro-slot || '' }}",
                      self.main_jobs['build'])

    def test_no_thinlto_cache(self):
        start = self.stage['Start the cache proxy']
        thinlto_out = start.split('THINLTO_OUT: >-\n', 1)[1].split('\n        ZELIUM_', 1)[0]
        self.assertIn("inputs.repro-slot == ''", thinlto_out)
        build = self.stage['Build']
        thinlto_slot = build.split('ZELIUM_THINLTO_SLOT: >-\n', 1)[1].split('\n        ZELIUM_', 1)[0]
        self.assertIn("inputs.repro-slot == ''", thinlto_slot)

    def test_shards_compile_the_build_tree_into_the_runs_slot(self):
        shards = self.main_jobs['repro-shards']
        self.assertIn('if: inputs.repro\n', shards)
        self.assertIn('uses: ./.github/workflows/warm-helium-shard.yml\n', shards)
        self.assertIn('slot: ${{ needs.prepare.outputs.repro-slot }}\n', shards)
        # The Helium this repository pins: no helium-commit.
        self.assertNotIn('helium-commit', shards)
        build = self.main_jobs['build']
        self.assertIn('repro-shards', build.split('\n    if:', 1)[0])
        # Without !cancelled(), the skipped shards of any other build would skip it.
        self.assertIn('if: >-\n      !cancelled() && ', build)
        self.assertIn('repro_slot="win-x64-repro-$(printf \'%x\' "$GITHUB_RUN_ID")"', self.main)
        shard = (GITHUB_DIR / 'workflows' / 'warm-helium-shard.yml').read_text()
        self.assertIn('WARM_SLOT: ${{ inputs.slot }}.helium-${{ inputs.warm-key }}.shard-'
                      '${{ inputs.shard }}\n', shard)
        self.assertIn("if (-not $env:HELIUM_COMMIT) { $warm += '--warm-exact' }", shard)
        self.assertIn("- name: Check out Helium ${{ inputs.warm-key }}\n"
                      "        if: inputs.helium-commit != ''\n", shard)
