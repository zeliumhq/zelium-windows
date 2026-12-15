# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of what the workflows guarantee about zelium's remote cache, and of their scripts.

    python3 -m unittest discover -s tests
"""

import json
import re
import sys
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

# pylint: disable=wrong-import-position
from tools import gen_build_steps  # noqa: E402

GITHUB_DIR = ROOT_DIR / '.github'
MAIN_YML = GITHUB_DIR / 'workflows' / 'main.yml'
BUILD_STEPS_YML = GITHUB_DIR / 'workflows' / 'build-steps.yml'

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
        # pylint: disable=import-outside-toplevel
        import subprocess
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
