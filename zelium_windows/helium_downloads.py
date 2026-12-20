# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Helium's downloader, made to try again: a CDN failing for a moment fails no build.

retry_failures() makes helium-chromium's utils/downloads.py, which helium-windows' source.fetch()
runs, go through zelium_ci's retry.call().
"""

import subprocess
from pathlib import Path

from zelium_ci import gha, retry

# curl's exit codes when it cannot continue a partial download: the server ignored the range (33)
# or refused the offset (36). The next attempt starts over.
_CURL_CANNOT_RESUME = (33, 36)


def retry_failures():
    """Makes helium-chromium's utils/downloads.py try again after a network failure

    Helium's downloader stops at the first failed transfer, and the build at the first file that
    does not match its hash (a truncated transfer, an error page). Here a failed download is tried
    again, curl continuing its .partial file, and a file that fails its hash check is deleted and
    downloaded again.
    """
    import downloads  # pylint: disable=import-outside-toplevel  # helium-chromium/utils

    if getattr(downloads, '_zelium_retries', False):
        return
    # pylint: disable=protected-access
    download_once = downloads._download_if_needed
    check_once = downloads.check_downloads

    def download_if_needed(file_path, url, show_progress):
        partial = file_path.with_name(file_path.name + '.partial')  # as Helium names it

        def attempt():
            try:
                download_once(file_path, url, show_progress)
            except subprocess.CalledProcessError as error:
                if error.returncode in _CURL_CANNOT_RESUME:
                    partial.unlink(missing_ok=True)
                raise

        retry.call(attempt, f'Downloading {url}')

    def check_downloads(download_info, cache_dir, components, *args, **kwargs):
        for attempt in range(1, retry.ATTEMPTS):
            try:
                return check_once(download_info, cache_dir, components, *args, **kwargs)
            except downloads.HashMismatchError as error:  # a BaseException
                bad = Path(error.args[0])
                gha.warning(f'{bad.name} does not match its hash (attempt {attempt} of '
                            f'{retry.ATTEMPTS}); downloading it again')
                bad.unlink(missing_ok=True)
            downloads.retrieve_downloads(download_info, cache_dir, components, True)
        return check_once(download_info, cache_dir, components, *args, **kwargs)

    downloads._download_if_needed = download_if_needed
    downloads.check_downloads = check_downloads
    downloads._zelium_retries = True
