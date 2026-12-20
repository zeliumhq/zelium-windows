# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Building with zelium's remote cache: every step runs here, siso only looks results up.

In CI the stage action starts reapi-trust-proxy on loopback (.github/actions/stage) and sets

  SISO_REAPI_ADDRESS   the proxy, 127.0.0.1:9092. helium-windows (scripts/remoteexec.py and
                       scripts/gn.py) takes it as the switch for its NativeLink build: args.gn gets
                       use_remoteexec=true and use_clang_modules=false and no cc_wrapper, siso gets
                       Helium's NativeLink config, whose clang-cl rules are marked remote (only
                       those steps consult a cache), and the tree gets what those rules list as
                       inputs: the Linux clang (fetch_linux_clang) and a copy of the Windows SDK
                       headers (setup_toolchain.py, at gn gen).
  ZELIUM_REMOTE_CACHE  read or write: whether siso also stores the results of its own steps.

Helium's build then executes remotely; siso_flags() turns that into a cache: no remote
execution, so a miss, or a blob the proxy rejected as tampered with, runs locally with the
Windows clang-cl, exactly as without a cache. The action keys still cover what the build reads:
clang-cl.exe, the Linux clang of the same LLVM revision, the staged SDK headers and the sources.
"""

import ipaddress
import os

ENV = 'ZELIUM_REMOTE_CACHE'
MODES = ('read', 'write')

# helium-windows' remoteexec.configure() writes this instance into .sisoenv when none is set.
DEFAULT_INSTANCE = 'main'


class RemoteCacheError(Exception):
    """The environment asks for a remote cache that cannot be used as asked"""


def _is_loopback(address):
    host, _, port = address.rpartition(':')
    if not host or not port.isdigit():
        return False
    host = host.strip('[]')
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def mode(environ=None):
    """'read', 'write', or None when the build runs without the cache"""
    environ = os.environ if environ is None else environ
    value = environ.get(ENV, '').strip().lower()
    if value in ('', 'off'):
        return None
    if value not in MODES:
        raise RemoteCacheError(f'{ENV} is {value!r}; expected off, read or write')
    address = environ.get('SISO_REAPI_ADDRESS', '')
    if not address:
        raise RemoteCacheError(f'{ENV}={value} needs SISO_REAPI_ADDRESS, the reapi-trust-proxy')
    # -reapi_insecure: plain gRPC, which only the proxy on this machine may get.
    if not _is_loopback(address):
        raise RemoteCacheError(f'SISO_REAPI_ADDRESS {address!r} is not a loopback address; the '
                               'remote cache is reached through reapi-trust-proxy on loopback')
    return value


def siso_flags(cache_mode, jobs=None, environ=None):
    """siso ninja flags that make Helium's remote build a cache-only one

    jobs replaces autoninja's -j, which it passes on as -remote_jobs when use_remoteexec is set.
    """
    if cache_mode not in MODES:
        raise ValueError(f'unknown remote cache mode {cache_mode!r}')
    environ = os.environ if environ is None else environ
    flags = [
        # No Google Cloud project: no credentials, no cloud logging or tracing.
        '-project=',
        f'-reapi_address={environ["SISO_REAPI_ADDRESS"]}',
        f'-reapi_instance={environ.get("SISO_REAPI_INSTANCE") or DEFAULT_INSTANCE}',
        # Plain gRPC on loopback; the proxy holds the mTLS credentials of the cache server.
        '-reapi_insecure',
        # Nothing runs remotely: a miss, or an output the proxy refused, runs locally.
        '-re_exec_enable=false',
        # Cache the generator rules without changing the Windows compiler.
        '-config=zelium-generators',
        # Outputs are downloaded when the step hits, where a missing blob still falls back to
        # running the step; lazier strategies fail a later step instead.
        '-output_local_strategy=full',
    ]
    if cache_mode == 'write':
        # siso uploads the results of its local steps; the proxy keeps them for the manifest.
        flags.append('-re_cache_enable_write')
    if jobs:
        flags.append(f'-local_jobs={jobs}')
    return flags


def check_gn_args(args):
    """Raises RemoteCacheError unless args.gn (parsed) makes siso consult the cache

    __disable_remote in Chromium's siso config turns every rule local without
    use_remoteexec=true, and a compiler wrapper would change every action.
    """
    problems = []
    if args.get('use_remoteexec') != 'true':
        problems.append('use_remoteexec is not true, so siso never consults the cache')
    if args.get('use_clang_modules') != 'false':
        problems.append('use_clang_modules is not false')
    if args.get('use_siso') == 'false':
        problems.append('use_siso is false')
    if 'cc_wrapper' in args:
        problems.append(f'cc_wrapper is set ({args["cc_wrapper"]})')
    if problems:
        raise RemoteCacheError('args.gn does not fit the remote cache: ' + '; '.join(problems))
