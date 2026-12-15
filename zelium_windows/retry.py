# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
"""Trying network operations again, so that a CDN or service failing for a moment fails no build.

call() is the loop. helium_downloads() makes Helium's downloader, which helium-windows'
source.fetch() runs, go through it.
"""

import http.client
import os
import subprocess
import time
import urllib.error
from pathlib import Path

ATTEMPTS = 4
# Seconds before the second attempt, doubled before each one after it.
DELAY = 15

# What a failed transfer raises: socket and urllib errors (OSError), http.client's own, and a
# download command's exit.
NETWORK_ERRORS = (OSError, http.client.HTTPException, subprocess.CalledProcessError)

# curl's exit codes when it cannot continue a partial download: the server ignored the range (33)
# or refused the offset (36). The next attempt starts over.
_CURL_CANNOT_RESUME = (33, 36)


def is_transient(error):
    """Whether another attempt may succeed: not after an HTTP answer that will be the same"""
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500 or error.code in (408, 429)
    return True


def warn(message):
    """Prints message, as a warning annotation in GitHub Actions"""
    prefix = '::warning::' if os.environ.get('GITHUB_ACTIONS') else 'warning: '
    print(prefix + message, flush=True)


def call(action, what, errors=NETWORK_ERRORS, attempts=ATTEMPTS, delay=DELAY):
    """Returns action(), calling it again after one of errors, attempts times in all"""
    for attempt in range(1, attempts):
        try:
            return action()
        except errors as error:
            if not is_transient(error):
                raise
            wait = delay * 2**(attempt - 1)
            reason = str(error).rstrip('.')
            warn(f'{what} failed (attempt {attempt} of {attempts}): {reason}. '
                 f'Trying again in {wait} seconds')
            time.sleep(wait)
    return action()


def helium_downloads():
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

        call(attempt, f'Downloading {url}')

    def check_downloads(download_info, cache_dir, components, *args, **kwargs):
        for attempt in range(1, ATTEMPTS):
            try:
                return check_once(download_info, cache_dir, components, *args, **kwargs)
            except downloads.HashMismatchError as error:  # a BaseException
                bad = Path(error.args[0])
                warn(f'{bad.name} does not match its hash (attempt {attempt} of {ATTEMPTS}); '
                     'downloading it again')
                bad.unlink(missing_ok=True)
            downloads.retrieve_downloads(download_info, cache_dir, components, True)
        return check_once(download_info, cache_dir, components, *args, **kwargs)

    downloads._download_if_needed = download_if_needed
    downloads.check_downloads = check_downloads
    downloads._zelium_retries = True
