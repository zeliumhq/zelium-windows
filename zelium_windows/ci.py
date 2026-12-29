# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""What build.py does in a CI job around the build, as the child of zelium_ci's `cache run`.

The stage action (.github/actions/stage) runs build.py under `cache run`, which gives it no way to
talk to the runner: no GITHUB_OUTPUT, no step summary, and workflow commands it prints are not
acted on. build.py reports what the action needs as name=value lines in the file that
ZELIUM_CHILD_OUTPUT names (report()), and `cache run --forward-output NAME` makes those the step's
outputs:

    finished            true when the build is complete (and build.py exits with 0)
    package-here        true when this job packages: the build finished with the time for it (and
                        for the comparison first, when that is required), and the job may
                        (ZELIUM_PACKAGE_ALLOWED)
    thinlto-required    true when `cache run` handed the build a ThinLTO cache archive and this
                        run checks (ZELIUM_THINLTO_CHECK, the plan of build-steps.yml's setup job)
    thinlto-verdict     identical, differ or incomplete, when this job compared
    thinlto-packed      true when the entries the build used are packed in ZELIUM_THINLTO_PACK,
                        for build-steps.yml's thinlto job to check, sign and publish

What the link started from (thinlto-base) is `cache run`'s own finding, never the build's: build.py
reads the base it restored only for its own plan, and `cache run` refuses to forward it. That
finding is the archive's SHA-256 whenever `cache run` handed the build one, also when the build
did not restore it (another link configuration's, or a reset marker), and the gate of a release
requires this run's comparison for every such link. So the build compares whenever it was handed
an archive: before_build() notes that in the tree (HANDED_FILE), for the job that finishes the
build, which may be a later one.

The ThinLTO cache itself is zelium_ci.thinlto's: before_build() restores it once per build and
marks it before each job of a build that writes the remote cache; stopped() notes what a job that
ran out of time used; finish() ends a build that finished as `thinlto stage-plan` says: it packs
the cache (a build that writes the remote cache, after a cold link or before a required
comparison), and compares when this job has the time: it sets the cache and the binaries linked
with it aside (`thinlto aside`, every one of them: a tree that lacks one is not checked), links
again without the cache, and compares (`thinlto verdict`).
A link without the cache that does not finish puts the build back (`thinlto put-back`) and builds
on from it: the packages never mix the two links.
"""

import collections
import contextlib
import dataclasses
import os
import shutil
import time
from pathlib import Path

from zelium_ci import gha, platforms
from zelium_ci.cache import CHILD_OUTPUT_ENV
from zelium_ci.thinlto import Refused, before_build as thinlto_before_build
from zelium_ci.thinlto import cache as thinlto_cache
from zelium_ci.thinlto import check as thinlto_check
from zelium_ci.thinlto import policy
from zelium_ci.thinlto.files import read_regular, write_text

OUTPUTS = ('finished', 'package-here', 'thinlto-required', 'thinlto-verdict', 'thinlto-packed')
PLATFORM = 'windows'
TITLE = 'ThinLTO cache'
# Of the job's time: what the link without the cache leaves for putting the build back and
# packaging, and what a build put back leaves for packaging (zelium_ci.thinlto.policy keeps
# CHECK_RESERVE for both and the link).
CHECK_KEEP = 120 * 60
REBUILD_KEEP = 60 * 60
# In OUT_DIR, carried by the tree from job to job: the job that was handed an archive (the first)
# writes what came of it, restored, stale, reset or unknown.
HANDED_FILE = 'zelium-windows-thinlto-handed'
HANDED_STATUSES = ('restored', 'stale', 'reset', 'unknown')


@contextlib.contextmanager
def siso_limits(cache):
    """Bound concurrent CI cache hits through output materialization, including retries."""
    if cache == 'off':
        yield
        return

    # The proxy verifies each blob before sending the first byte. Queuing thousands of
    # steps can trip siso's five-second first-byte watchdog and repeat large downloads.
    # Limit steps, not local compiler jobs or just the action-cache lookups.
    previous = _warning_logs()
    override = 'SISO_LIMITS' not in os.environ
    if override:
        os.environ['SISO_LIMITS'] = 'step=80'
    try:
        yield
    finally:
        if override:
            os.environ.pop('SISO_LIMITS', None)
        _report_flush(_warning_logs() - previous)


def _warning_logs():
    # Windows glog creates a new file per process in the temporary directory.
    try:
        return set(Path(os.environ['TMP']).glob('siso.exe.*.log.WARNING.*'))
    except (KeyError, OSError):
        return set()


def _report_flush(logs):
    """Only print fixed counters. Paths and RPC errors may contain sensitive data."""
    counts = collections.Counter()
    for path in logs:
        try:
            with path.open('rb') as stream:
                for line in stream:
                    if b'retry backoff=' in line:
                        if b'no first byte in ' in line:
                            counts['first-byte-retries'] += 1
                        elif b'no ops in ' in line:
                            counts['stalled-retries'] += 1
                    elif b'failed to flush ' in line:
                        error = line.lower()
                        for marker, category in (
                                (b'no ops in ', 'stalled'), (b'deadline exceeded', 'deadline'),
                                (b'code = notfound', 'missing'), (b'code = unavailable', 'unavailable'),
                                (b'code = dataloss', 'data-loss'), (b'access is denied', 'denied'),
                                (b'being used by another process', 'locked')):
                            if marker in error:
                                counts[category] += 1
                                break
                        else:
                            counts['other'] += 1
        except OSError:
            counts['unreadable'] += 1
    print(f'siso flush: logs={len(logs)}', *(f'{k}={v}' for k, v in sorted(counts.items())),
          flush=True)


def _flag(value):
    return 'true' if value else 'false'


def report(values, environ=None):
    """Hands name=value lines to `cache run`, which forwards those it was told to; prints them"""
    environ = os.environ if environ is None else environ
    text = ''.join(f'{name}={value}\n' for name, value in values.items())
    print(text, end='', flush=True)
    path = environ.get(CHILD_OUTPUT_ENV)
    if path:
        with open(path, 'a', encoding='utf-8', newline='\n') as file:
            file.write(text)


@dataclasses.dataclass(frozen=True)
class Settings:
    """What the stage action tells the build of its job"""

    slot: str = ''  # ZELIUM_THINLTO_SLOT: <build slot>.thinlto; empty without a ThinLTO cache
    write: bool = False  # ZELIUM_REMOTE_CACHE=write: this build publishes the cache
    check: bool = False  # ZELIUM_THINLTO_CHECK=true: the plan checks a restored cache
    package_allowed: bool = True  # ZELIUM_PACKAGE_ALLOWED
    pack_to: str = ''  # ZELIUM_THINLTO_PACK: where the archive to publish goes
    started: int = 0  # ZELIUM_JOB_STARTED_AT, Unix time
    job_seconds: int = 360 * 60  # ZELIUM_JOB_MINUTES

    @classmethod
    def from_env(cls, environ=None):
        environ = os.environ if environ is None else environ
        return cls(slot=environ.get('ZELIUM_THINLTO_SLOT', ''),
                   write=environ.get('ZELIUM_REMOTE_CACHE', '') == 'write',
                   check=environ.get('ZELIUM_THINLTO_CHECK', '') == 'true',
                   package_allowed=environ.get('ZELIUM_PACKAGE_ALLOWED', 'true') == 'true',
                   pack_to=environ.get('ZELIUM_THINLTO_PACK', ''),
                   started=int(environ.get('ZELIUM_JOB_STARTED_AT') or time.time()),
                   job_seconds=int(environ.get('ZELIUM_JOB_MINUTES') or 360) * 60)


def before_build(out_dir, environ=None):
    """zelium_ci.thinlto.before_build, marking in a build that writes the remote cache

    `cache run` puts only an archive it verified at ZELIUM_THINLTO_ARCHIVE, and then reports its
    SHA-256 as what the link started from, whatever the restore makes of it: when one is there,
    HANDED_FILE notes it in the tree.
    """
    environ = dict(os.environ if environ is None else environ)
    environ['ZELIUM_THINLTO_MARK'] = _flag(environ.get('ZELIUM_REMOTE_CACHE') == 'write')
    archive = environ.get('ZELIUM_THINLTO_ARCHIVE', '')
    handed = bool(environ.get('ZELIUM_THINLTO_SLOT') and archive and os.path.isfile(archive))
    status = thinlto_before_build(out_dir, PLATFORM, environ)
    if handed:
        try:
            write_text(Path(out_dir) / HANDED_FILE, f'{status or "unknown"}\n')
        except (OSError, Refused) as error:
            # Without the note, the build would not compare a link that a release has to.
            raise SystemExit(f'error: could not note that the build was handed a ThinLTO cache '
                             f'archive: {error}') from error
    return status


def read_handed(out_dir):
    """What came of the archive `cache run` handed the build (HANDED_FILE): restored, stale,
    reset or unknown; '' when it was handed none"""
    path = Path(out_dir) / HANDED_FILE
    if not os.path.lexists(path):
        return ''
    try:
        words = read_regular(path, 64).decode('ascii', 'replace').split()
    except (OSError, Refused):
        words = []
    return words[0] if len(words) == 1 and words[0] in HANDED_STATUSES else 'unknown'


def stopped(out_dir, settings=None, environ=None):
    """A CI job that ran out of time: notes the ThinLTO cache entries it used; reports"""
    settings = settings or Settings.from_env(environ)
    if settings.slot and settings.write:
        try:
            state, entries, used = thinlto_cache.note(out_dir)
            print(f'{len(entries)} entries in the ThinLTO cache; this job read or wrote '
                  f'{len(used)}, the build so far {len(state["used"])}', flush=True)
        except (OSError, Refused) as error:
            gha.warning(f'could not note the entries this job used: {error}', title=TITLE)
    report({'finished': 'false', 'package-here': 'false'}, environ)


def pack(out_dir, settings):
    """Packs the entries the build used to settings.pack_to; whether it holds an archive now"""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(settings.pack_to)), exist_ok=True)
        done = thinlto_cache.pack(out_dir, settings.pack_to, settings.slot,
                                  platforms.get(PLATFORM).thinlto_format)
    except (OSError, Refused) as error:
        gha.warning(f'could not pack the ThinLTO cache: {error}', title=TITLE)
        return False
    return bool(done['sha256'])


def compare(out_dir, check_dir, rebuild, settings):
    """Links the binaries once more without the cache and compares: (verdict, finished)

    rebuild(stage_seconds) builds until stage_seconds into the job: whether it finished.
    """
    check_dir = Path(check_dir)
    shutil.rmtree(check_dir, ignore_errors=True)
    adapter = platforms.get(PLATFORM)
    try:
        thinlto_check.aside(out_dir, check_dir, thinlto_check.default_binaries(adapter),
                            thinlto_check.ADVISORY.get(PLATFORM, ()), require_all=True,
                            alternatives=thinlto_check.ALTERNATIVES.get(PLATFORM, ()))
    except (OSError, Refused) as error:
        # Nothing was moved: the build stands as it was, unchecked.
        gha.warning(f'the ThinLTO cache is not checked: {error}', title=TITLE)
        return '', True
    started = time.monotonic()
    linked = rebuild(settings.job_seconds - CHECK_KEEP)
    minutes = round((time.monotonic() - started) / 60)
    if not linked:
        print(f'The link without the cache did not finish in {minutes} minutes; the cache is not '
              'checked, and not published. The build goes on from the link with it.', flush=True)
        try:
            thinlto_check.put_back(check_dir, out_dir)
        except (OSError, Refused) as error:
            raise SystemExit(f'error: could not put the build back after the check: {error}') \
                from error
        shutil.rmtree(check_dir, ignore_errors=True)
        return 'incomplete', rebuild(settings.job_seconds - REBUILD_KEEP)
    try:
        found = thinlto_check.verdict(check_dir, out_dir)
        verdict = found['result']
    except (OSError, Refused) as error:
        # The tree holds the link without the cache, whole: it says nothing of the cache.
        gha.warning(f'could not compare the two links: {error}', title=TITLE)
        verdict = 'incomplete'
    shutil.rmtree(check_dir, ignore_errors=True)
    print(f'ThinLTO cache check: {verdict} ({minutes} minutes to link without the cache; the '
          'packages come from that link)', flush=True)
    return verdict, True


def finish(out_dir, check_dir, rebuild, settings=None, environ=None, now=time.time):
    """The end of a CI build that finished: the ThinLTO cache as above, and the report

    Returns whether the build is still complete: False only when a comparison's link without the
    cache did not finish and the build put back could not finish either.
    """
    settings = settings or Settings.from_env(environ)
    base = thinlto_cache.base_digest(thinlto_cache.read_base(out_dir)) if settings.slot else ''
    handed = read_handed(out_dir) if settings.slot else ''
    # As the gate sees it: an archive handed to the build counts as restored, used or not.
    restored = base not in ('', 'cold') or bool(handed)
    plan = policy.stage_plan(finished=True, restored=restored, check=settings.check,
                             # The plan checks only builds that publish the cache.
                             mark=True, package_allowed=settings.package_allowed,
                             elapsed_seconds=int(now() - settings.started),
                             job_seconds=settings.job_seconds)
    print(f'ThinLTO cache: {base or "none"}'
          + (f' (an archive was handed to the build: {handed})' if handed else '')
          + f'; {plan.reason}', flush=True)
    packed = False
    if settings.slot and settings.write and settings.pack_to and (
            not restored or plan.check_required):
        packed = pack(out_dir, settings)
    verdict, finished = '', True
    if plan.check_here:
        verdict, finished = compare(out_dir, check_dir, rebuild, settings)
    report({
        'finished': _flag(finished),
        'package-here': _flag(finished and plan.package_here),
        'thinlto-required': _flag(plan.check_required),
        'thinlto-verdict': verdict,
        'thinlto-packed': _flag(packed),
    }, environ)
    return finished
