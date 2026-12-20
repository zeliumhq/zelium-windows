# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Tests of zelium_windows/remote_cache.py, and of the GN args helium-windows writes for it.

    python3 -m unittest discover -s tests
"""

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# pylint: disable=wrong-import-position
from zelium_windows import gn_args, remote_cache  # noqa: E402

PROXY = {'SISO_REAPI_ADDRESS': '127.0.0.1:9092'}


class ModeTest(unittest.TestCase):

    def test_off(self):
        for value in ('', 'off', 'OFF', ' off '):
            with self.subTest(value=value):
                self.assertIsNone(remote_cache.mode({**PROXY, remote_cache.ENV: value}))
        self.assertIsNone(remote_cache.mode({}))

    def test_read_and_write(self):
        for value in ('read', 'write', 'Write'):
            with self.subTest(value=value):
                self.assertEqual(remote_cache.mode({
                    **PROXY, remote_cache.ENV: value
                }), value.lower())

    def test_unknown_mode(self):
        with self.assertRaises(remote_cache.RemoteCacheError):
            remote_cache.mode({**PROXY, remote_cache.ENV: 'yes'})

    def test_needs_the_proxy(self):
        with self.assertRaises(remote_cache.RemoteCacheError):
            remote_cache.mode({remote_cache.ENV: 'read'})

    def test_loopback_only(self):
        for address in ('127.0.0.1:9092', 'localhost:9092', '[::1]:9092', '127.0.0.2:1'):
            with self.subTest(address=address):
                self.assertEqual(
                    remote_cache.mode({
                        'SISO_REAPI_ADDRESS': address,
                        remote_cache.ENV: 'read'
                    }), 'read')
        for address in ('203.0.113.10:57796', 'cache.example:443', '0.0.0.0:9092',
                        '127.0.0.1', 'grpcs://127.0.0.1:9092'):
            with self.subTest(address=address), self.assertRaises(remote_cache.RemoteCacheError):
                remote_cache.mode({'SISO_REAPI_ADDRESS': address, remote_cache.ENV: 'read'})


class SisoFlagsTest(unittest.TestCase):

    def test_read(self):
        flags = remote_cache.siso_flags('read', '4', PROXY)
        self.assertIn('-re_exec_enable=false', flags)
        self.assertIn('-config=zelium-generators', flags)
        self.assertIn('-reapi_insecure', flags)
        self.assertIn('-reapi_address=127.0.0.1:9092', flags)
        self.assertIn('-reapi_instance=main', flags)
        self.assertIn('-output_local_strategy=full', flags)
        self.assertIn('-local_jobs=4', flags)
        self.assertNotIn('-re_cache_enable_write', flags)
        self.assertFalse([flag for flag in flags if flag.startswith(('-j', '-remote_jobs'))])

    def test_write(self):
        flags = remote_cache.siso_flags('write', None, PROXY)
        self.assertIn('-re_cache_enable_write', flags)
        self.assertIn('-re_exec_enable=false', flags)
        self.assertIn('-config=zelium-generators', flags)
        self.assertFalse([flag for flag in flags if flag.startswith('-local_jobs')])

    def test_instance(self):
        flags = remote_cache.siso_flags('read', None, {**PROXY, 'SISO_REAPI_INSTANCE': 'other'})
        self.assertIn('-reapi_instance=other', flags)

    def test_autoninja_leaves_them_to_siso(self):
        # autoninja.py reads -j..., -t..., -C..., -o and --offline itself (and -project).
        for flag in remote_cache.siso_flags('write', '2', PROXY):
            with self.subTest(flag=flag):
                self.assertFalse(flag.startswith(('-j', '-t', '-C')), flag)
                self.assertNotIn(flag, ('-o', '--offline'))

    def test_unknown_mode(self):
        with self.assertRaises(ValueError):
            remote_cache.siso_flags('off', None, PROXY)


class GnArgsTest(unittest.TestCase):

    def test_check(self):
        good = {'use_remoteexec': 'true', 'use_clang_modules': 'false', 'is_official_build': 'true'}
        remote_cache.check_gn_args(good)
        for change in ({
                'use_remoteexec': 'false'
        }, {
                'use_clang_modules': 'true'
        }, {
                'use_siso': 'false'
        }, {
                'cc_wrapper': '"sccache"'
        }):
            with self.subTest(change=change), self.assertRaises(remote_cache.RemoteCacheError):
                remote_cache.check_gn_args({**good, **change})
        with self.assertRaises(remote_cache.RemoteCacheError):
            remote_cache.check_gn_args({'use_clang_modules': 'false'})

    def _windows_args(self, environ):
        """gn_args.windows_args(fast), with an sccache on PATH that helium-windows would pick"""
        with tempfile.TemporaryDirectory() as directory:
            sccache = Path(directory) / ('sccache.exe' if os.name == 'nt' else 'sccache')
            sccache.write_text('', encoding='utf-8')
            sccache.chmod(sccache.stat().st_mode | stat.S_IXUSR)
            path = directory + os.pathsep + os.environ.get('PATH', '')
            with mock.patch.dict(os.environ, {**environ, 'PATH': path}):
                return gn_args.parse(gn_args.windows_args(False, 'fast'))

    def test_official_x64_uses_stable_link_order_with_pgo(self):
        from scripts import gn
        with mock.patch.object(gn, 'fetch_pgo_profile', return_value=True), \
                mock.patch.object(gn_args.pgo, 'is_profile', return_value=True):
            x64 = gn_args.parse(gn_args.windows_args(False, 'official'))
            arm = gn_args.parse(gn_args.windows_args(True, 'official'))
        self.assertEqual(x64['enable_call_graph_profile_sort'], 'false')
        self.assertEqual(x64['is_official_build'], 'true')
        self.assertEqual(x64['pgo_data_path'], '"//chrome/build/pgo_profiles/helium.profdata"')
        self.assertEqual(x64.get('chrome_pgo_phase', '2'), '2')
        self.assertNotIn('enable_call_graph_profile_sort', arm)
        self.assertNotIn('enable_call_graph_profile_sort', self._windows_args({}))

    def test_helium_windows_args_with_the_cache(self):
        with mock.patch.dict(os.environ):
            os.environ.pop('SISO_REAPI_ADDRESS', None)
            args = self._windows_args({**PROXY, remote_cache.ENV: 'write'})
        remote_cache.check_gn_args(args)
        self.assertEqual(args['use_remoteexec'], 'true')
        self.assertEqual(args['use_clang_modules'], 'false')
        self.assertNotIn('cc_wrapper', args)

    def test_helium_windows_args_without_it(self):
        with mock.patch.dict(os.environ):
            os.environ.pop('SISO_REAPI_ADDRESS', None)
            args = self._windows_args({})
        self.assertNotIn('use_remoteexec', args)
        # The fallback a runner with sccache on PATH would get; the cache rules it out.
        self.assertEqual(args.get('cc_wrapper'), '"sccache"')


if __name__ == '__main__':
    unittest.main()
