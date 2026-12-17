# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""The remote cache's warm-up for a new Helium release (.github/workflows/warm-helium-cache.yml).

Before zelium moves to a new Helium, a dozen jobs compile that Helium's Windows build in parallel,
each a share of the compiles, with the remote cache in write mode. The first zelium build on that
Helium then finds most of its compiles in the cache instead of spending days on them.

Two things here:

apply_zelium  puts as much of zelium into the new Helium's tree as goes in without a conflict.
              zelium's patches were written against the Helium it pins; some no longer apply to
              a newer one until someone ports them. Every file that zelium changes and that the
              port will leave as it is should still be compiled the way the port will compile
              it. So the series is applied file by file: all sections of all patches for one
              file with `patch --fuzz=0` (as patching.apply_series applies whole patches), and a
              file of which one section does not apply is put back as Helium has it (half of
              zelium's changes to a file would match neither Helium nor the port). zelium's and
              this repository's chromium/ files go in where Helium has no file of that name.
              Then this repository's Windows series, the same way.

pick          one shard's share of the compiles (`siso query graph` on stdin): every step the
              release targets need, and of those the C/C++ compiles, the only steps siso looks
              up in the remote cache. A compile belongs to shard sha256(output) mod SHARDS + 1:
              the same file lands in the same shard on every Helium, the shards never overlap,
              and with tens of thousands of compiles their shares come out within a few per cent.

    python -m zelium_windows.warm pick SHARD SHARDS TARGETS STATS.json < graph.jsonl
"""

import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import ROOT_DIR, WINDOWS_PATCHES
from .patching import find_patch, read_series

# What a release build builds (build.py's TARGETS).
ROOTS = ('chrome', 'setup', 'mini_installer')
# The compile rules of Chromium's toolchain, with or without a toolchain prefix
# (build/toolchain/win/toolchain.gni): cc, cxx, and their assembler and resource cousins, of which
# siso's config only sends the clang-cl ones to the cache.
COMPILE_RULE = re.compile(r'(.*_)?(cc|cxx)')
# The compiler of a compile step: on Windows the command starts with `ninja -t msvc -e
# environment.x64 --`, which sets its environment, and clang-cl comes after that.
CLANG_CL = re.compile(r'(^|[\s"\\/])clang-cl(\.exe)?"?(\s|$)')
MAX_SHARDS = 64


class WarmError(RuntimeError):
    """The warm-up cannot go on"""


def _lines(data):
    """The lines of data (bytes), each with its line feed"""
    start = 0
    while start < len(data):
        end = data.find(b'\n', start)
        end = len(data) if end < 0 else end + 1
        yield data[start:end]
        start = end


def sections(patch_data):
    """Yields (path, data, plain) for each file of a git-style patch (bytes), in order. plain is
    False for a section that is not a text change of one file (a rename, a binary patch, a quoted
    path); path then describes it."""
    current = []
    path = None
    header = None

    def flush():
        if current:
            yield (path if path is not None else f'(unsupported) {header}'), b''.join(current), \
                path is not None

    for line in _lines(patch_data):
        if line.startswith(b'diff --git '):
            yield from flush()
            current = [line]
            path = None
            header = line[11:].rstrip(b'\r\n').decode('utf-8', 'replace')
            continue
        if not current:
            continue  # a preamble before the first file
        current.append(line)
        if path is None and line.startswith(b'+++ '):
            target = line[4:].rstrip(b'\r\n').split(b'\t', 1)[0]
            if target.startswith(b'b/'):
                path = target[2:].decode('utf-8', 'surrogateescape')
            elif target == b'/dev/null':
                for prev in current:
                    if prev.startswith(b'--- a/'):
                        path = prev[6:].rstrip(b'\r\n').split(b'\t', 1)[0].decode(
                            'utf-8', 'surrogateescape')
    yield from flush()


def _safe(path):
    parts = Path(path).parts
    return bool(path) and not Path(path).is_absolute() and '..' not in parts and '\0' not in path \
        and ':' not in path


def _patch(patch_bin, tree, text, dry_run):
    command = [str(patch_bin), '-p1', '--forward', '--fuzz=0', '--no-backup-if-mismatch',
               '--batch', '-s', '-r', '-', '-d', str(tree)]
    if dry_run:
        command.append('--dry-run')
    return subprocess.run(command, input=text, capture_output=True, check=False).returncode == 0


def _apply_series(tree, patches_dir, patch_bin, label, report):
    """One series, file by file. Appends to report's applied and skipped lists."""
    files, order = {}, []
    for name in read_series(patches_dir):
        for path, data, plain in sections((patches_dir / name).read_bytes()):
            if not plain:
                report['skipped'].append({'series': label, 'file': path, 'patches': [name],
                                          'why': 'not a plain change of one file'})
                continue
            if not _safe(path):
                raise WarmError(f'{label}: {name} names the path {path!r}')
            if path not in files:
                files[path] = []
                order.append(path)
            files[path].append((name, data))

    for path in order:
        patches = [name for name, _ in files[path]]
        target = tree / path
        if target.is_symlink() or (target.exists() and not target.is_file()):
            report['skipped'].append({'series': label, 'file': path, 'patches': patches,
                                      'why': 'not a regular file in the tree'})
            continue
        saved = target.read_bytes() if target.is_file() else None
        failed = None
        for name, text in files[path]:
            if not _patch(patch_bin, tree, text, True) or not _patch(patch_bin, tree, text, False):
                failed = name
                break
        if failed:
            if saved is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(saved)
            report['skipped'].append({'series': label, 'file': path, 'patches': patches,
                                      'why': f'{failed} does not apply'})
        else:
            report['applied'].append({'series': label, 'file': path, 'patches': patches})


def _copy_new_files(tree, overlay, label, report):
    """Copies an overlay's files where the tree has none of that name"""
    if not overlay.is_dir():
        return
    for source in sorted(overlay.rglob('*')):
        if not source.is_file() or source.is_symlink():
            continue
        rel = source.relative_to(overlay).as_posix()
        target = tree / rel
        if target.exists() or target.is_symlink():
            report['clashing'].append(f'{label}: {rel}')
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        report['new_files'] += 1


def apply_zelium(tree, zelium_dir, patch_bin=None, report_path=None,
                 windows_patches=WINDOWS_PATCHES, windows_files=ROOT_DIR / 'chromium'):
    """patching.apply_zelium for a newer Helium: whatever applies, file by file"""
    tree, zelium_dir = Path(tree), Path(zelium_dir)
    if not (zelium_dir / 'patches' / 'series').is_file():
        raise FileNotFoundError(f'no zelium checkout at {zelium_dir} (patches/series is missing)')
    patch_bin = find_patch(patch_bin)
    report = {'applied': [], 'skipped': [], 'clashing': [], 'new_files': 0}
    _apply_series(tree, zelium_dir / 'patches', patch_bin, 'zelium', report)
    _copy_new_files(tree, zelium_dir / 'chromium', 'zelium', report)
    _apply_series(tree, Path(windows_patches), patch_bin, 'zelium-windows', report)
    _copy_new_files(tree, Path(windows_files), 'zelium-windows', report)
    if report_path:
        Path(report_path).write_text(json.dumps(report, indent=1, sort_keys=True) + '\n',
                                     encoding='utf-8')
    print(f'zelium for the warm-up: {len(report["applied"])} patched files applied, '
          f'{len(report["skipped"])} left as Helium has them, {report["new_files"]} new files',
          flush=True)
    for item in report['skipped']:
        print(f'  skipped {item["series"]} {item["file"]}: {item["why"]}', flush=True)
    for item in report['clashing']:
        print(f'  not copied (Helium has it): {item}', flush=True)
    return report


def shard_of(output, shards):
    """The shard (1 to shards) of a compile's output"""
    return int.from_bytes(hashlib.sha256(output.encode()).digest()[:8], 'big') % shards + 1


def pick(graph, shard, shards, roots=ROOTS):
    """This shard's compiles among the steps that roots need, and the counts of every shard.

    graph is `siso query graph`'s output, JSON Lines."""
    if not 1 <= shard <= shards <= MAX_SHARDS:
        raise WarmError(f'shard {shard} of {shards}: want 1 <= SHARD <= SHARDS <= {MAX_SHARDS}')
    edges = {}
    for line in graph:
        if not line.strip():
            continue
        step = json.loads(line)
        edge = (step['rule'], step.get('command', ''), step.get('inputs', []),
                step.get('implicit_inputs', []), step.get('order_only_inputs', []))
        edges[step['output']] = edge
        for extra in step.get('extra_outputs', []):
            edges[extra] = edge
    missing = [root for root in roots if root not in edges]
    if missing:
        raise WarmError(f'the build graph has no {", ".join(missing)}')

    seen, stack = set(), list(roots)
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        edge = edges.get(node)
        if edge:
            for inputs in edge[2:]:
                stack.extend(x for x in inputs if x not in seen)

    compiles = sorted(node for node in seen if node in edges
                      and COMPILE_RULE.fullmatch(edges[node][0])
                      and CLANG_CL.search(edges[node][1]))
    if not compiles:
        raise WarmError(f'no clang-cl compiles in the build graph of {", ".join(roots)}')
    counts = [0] * shards
    mine = []
    for output in compiles:
        n = shard_of(output, shards)
        counts[n - 1] += 1
        if n == shard:
            mine.append(output)
    stats = {'shard': shard, 'shards': shards, 'steps': len(seen), 'compiles': len(compiles),
             'shard_compiles': counts}
    return mine, stats


def write_ninja(out_dir, targets, name='zelium_warm'):
    """A manifest that includes build.ninja and adds one phony target for this shard's compiles,
    so that siso gets them by name (-f): thousands of paths go on no Windows command line."""
    path = Path(out_dir) / f'{name}.ninja'

    def escape(target):
        return re.sub(r'([$ :])', r'$\1', target)

    lines = ['include build.ninja\n', f'build {name}: phony']
    lines += [f' $\n    {escape(target)}' for target in targets]
    path.write_text(''.join(lines) + '\n', encoding='utf-8')
    return path


def main(argv):
    if len(argv) == 6 and argv[1] == 'pick':
        shard, shards = int(argv[2]), int(argv[3])
        try:
            mine, stats = pick(sys.stdin, shard, shards)
        except WarmError as error:
            sys.exit(f'error: {error}')
        Path(argv[4]).write_text(''.join(f'{target}\n' for target in mine), encoding='utf-8')
        Path(argv[5]).write_text(json.dumps(stats, sort_keys=True) + '\n', encoding='utf-8')
        print(f'{stats["compiles"]} compiles in the {stats["steps"]} steps of '
              f'{", ".join(ROOTS)}; shard {shard} of {shards} takes {len(mine)}')
        print('compiles per shard: ' + ' '.join(str(c) for c in stats['shard_compiles']))
        return 0
    sys.exit(__doc__)


if __name__ == '__main__':
    sys.exit(main(sys.argv))
