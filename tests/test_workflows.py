# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of what the workflows guarantee about zelium's remote cache, and of their scripts.

    python3 -m unittest discover -s tests
"""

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
