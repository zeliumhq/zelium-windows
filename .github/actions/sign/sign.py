#!/usr/bin/env python3
# Copyright 2026 The zelium Authors
# You can use, redistribute, and/or modify this source code under
# the terms of the GPL-3.0 license that can be found in the LICENSE file.
#
# Based on helium-windows' scripts/signing.py (GPL-3.0, The Helium Authors).
"""Signs the files of a release, in a job that runs no build code (the sign action).

    python sign.py --what binaries|installers --input DIR --output DIR

It imports nothing of the build (no zelium_windows, no helium-windows, no source tree): only the
standard library and zelium's CI package (ZELIUM_CI, which .github/actions/zelium-ci loaded from
the commit this repository pins). The job checked input against the digest the job before it
reported; output, which must not exist yet, gets exactly the signed files:

  binaries    input holds the package job's binaries, <SHA-256>/<name> (zelium_windows/
              packaging.py, prepare_signing), each checked here against its directory's name.
              Each is copied to the same path in output and signed with Authenticode once:
              helium_update_helper.exe as "Zelium Update Helper", the others as "Zelium". With
              EVS_PASSWD (and EVS_ACCOUNT_NAME), castLabs' VMP signatures of chrome.exe and
              chrome.dll for Widevine, made after Authenticode as Helium makes them, go to
              output/vmp/.
  installers  input holds the three packages the repack job made; output gets them, the installer
              and the mini installer signed as "Zelium Installer", and SHA256SUMS-<cpu>.txt, the
              checksums file the release's checks require beside them.

Authenticode is chosen by what the environment has:
  - Azure Artifact Signing: AZURE_TENANT_ID, AZURE_CLIENT_ID, AZURE_CLIENT_SECRET,
    AZURE_SIGNING_ENDPOINT, AZURE_SIGNING_ACCOUNT, AZURE_SIGNING_CERTIFICATE_NAME and
    AZURE_SIGNING_DLIB (path to Azure.CodeSigning.Dlib.dll), as helium-windows signs.
  - A PFX certificate: WINDOWS_PFX_PATH and WINDOWS_PFX_PASSWORD.
  - Neither: the files are passed on unsigned, with a warning, as a build without signing
    credentials always made its packages. Some but not all of the Azure values is an error.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.environ['ZELIUM_CI'])
from zelium_ci import gha, retry  # pylint: disable=wrong-import-position

PRODUCT = 'Zelium'
PROJECT_URL = 'https://github.com/zeliumhq/zelium'
AZURE_ENV = ('AZURE_TENANT_ID', 'AZURE_CLIENT_ID', 'AZURE_CLIENT_SECRET', 'AZURE_SIGNING_ENDPOINT',
             'AZURE_SIGNING_ACCOUNT', 'AZURE_SIGNING_CERTIFICATE_NAME')
DIGEST = re.compile(r'[0-9a-f]{64}')
BINARY = re.compile(r'[^/\\:*?"<>|]+\.(exe|dll)', re.IGNORECASE)
# zelium_windows/packaging.py's names: zelium_<version>-<revision>_<cpu>-<kind>.
PACKAGE = re.compile(r'(zelium_[0-9A-Za-z.+~-]+_(x64|arm64))-(installer\.exe|mini-installer\.exe|'
                     r'windows\.zip)')
INSTALLERS = ('installer.exe', 'mini-installer.exe')
VMP_DIR = 'vmp'
VMP_BINARIES = ('chrome.exe', 'chrome.dll')
BATCH = 32


class SignError(Exception):
    pass


def file_digest(path):
    with open(path, 'rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _files(directory):
    """Every file under directory, by its path relative to it with /; refuses anything else"""
    found = {}
    for root, dirs, names in os.walk(directory):
        for name in dirs + names:
            path = Path(root, name)
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise SignError(f'{path} is not a regular file or directory')
        for name in names:
            path = Path(root, name)
            found[path.relative_to(directory).as_posix()] = path
    return found


def binaries_of(directory):
    """{relative path: file} of the package job's binaries, each checked against its digest"""
    files = _files(directory)
    if not files:
        raise SignError(f'{directory} holds no binaries')
    for relative, path in files.items():
        digest, _, name = relative.partition('/')
        if not DIGEST.fullmatch(digest) or not BINARY.fullmatch(name):
            raise SignError(f'{relative} is not <SHA-256>/<name>.exe or .dll')
        if file_digest(path) != digest:
            raise SignError(f'{relative} is not the file of that digest')
    return files


def packages_of(directory):
    """(stem, cpu, {kind: file}) of the repack job's three packages; refuses anything else"""
    files = _files(directory)
    stems, found = set(), {}
    for relative, path in files.items():
        match = PACKAGE.fullmatch(relative)
        if not match:
            raise SignError(f'{relative} is not one of the three packages')
        stems.add((match[1], match[2]))
        found[match[3]] = path
    if len(stems) != 1 or len(found) != 3:
        raise SignError('expected the installer, the mini installer and the zip of one build, '
                        f'found: {", ".join(sorted(files)) or "nothing"}')
    (stem, cpu), = stems
    return stem, cpu, found


def find_signtool():
    program_files = os.environ.get('ProgramFiles(x86)', 'C:/Program Files (x86)')
    tools = list((Path(program_files) / 'Windows Kits/10/bin').glob('*/x64/signtool.exe'))
    if tools:
        return max(tools, key=lambda p: tuple(int(n) for n in p.parents[1].name.split('.')
                                              if n.isdigit()))
    found = shutil.which('signtool')
    if found:
        return Path(found)
    raise SignError('signtool.exe not found; install the Windows SDK')


def _run_online(command, what):
    """Runs a command that uses a service on the network, again when it fails"""
    retry.call(lambda: subprocess.run(command, check=True), what,
               errors=(subprocess.CalledProcessError,))


class Signer:
    """Authenticode signing with signtool, through Azure Artifact Signing or a PFX file"""

    def __init__(self, mode, signtool, work):
        self.mode = mode
        self.signtool = signtool
        self.work = Path(work)
        self.timestamp = os.environ.get('WINDOWS_TIMESTAMP_URL') or (
            'http://timestamp.acs.microsoft.com' if mode == 'azure' else
            'http://timestamp.digicert.com')
        self.metadata = None

    @classmethod
    def from_env(cls, work, environ=None):
        """A signer for the credentials in the environment, or None for none"""
        environ = os.environ if environ is None else environ
        azure = [name for name in AZURE_ENV if environ.get(name)]
        if azure and len(azure) != len(AZURE_ENV):
            missing = sorted(set(AZURE_ENV) - set(azure))
            raise SignError('Azure Artifact Signing is half configured, missing: ' +
                            ', '.join(missing))
        if azure:
            dlib = environ.get('AZURE_SIGNING_DLIB')
            if not dlib or not Path(dlib).is_file():
                raise SignError(f'AZURE_SIGNING_DLIB is not a file: {dlib!r}')
            return cls('azure', find_signtool(), work)
        if environ.get('WINDOWS_PFX_PATH'):
            if not Path(environ['WINDOWS_PFX_PATH']).is_file():
                raise SignError('WINDOWS_PFX_PATH is not a file')
            return cls('pfx', find_signtool(), work)
        return None

    def _credentials(self):
        if self.mode == 'pfx':
            return ['/f', os.environ['WINDOWS_PFX_PATH'], '/p',
                    os.environ.get('WINDOWS_PFX_PASSWORD', '')]
        if not self.metadata:
            self.metadata = self.work / 'metadata.json'
            self.metadata.write_text(json.dumps({
                'Endpoint': os.environ['AZURE_SIGNING_ENDPOINT'],
                'CodeSigningAccountName': os.environ['AZURE_SIGNING_ACCOUNT'],
                'CertificateProfileName': os.environ['AZURE_SIGNING_CERTIFICATE_NAME'],
                # Only EnvironmentCredential, never a runner's cached login.
                'ExcludeCredentials': [
                    'ManagedIdentityCredential', 'WorkloadIdentityCredential',
                    'SharedTokenCacheCredential', 'VisualStudioCredential',
                    'VisualStudioCodeCredential', 'AzureCliCredential',
                    'AzurePowerShellCredential', 'AzureDeveloperCliCredential',
                    'InteractiveBrowserCredential'
                ],
            }), encoding='utf-8')
        return ['/dlib', os.environ['AZURE_SIGNING_DLIB'], '/dmdf', str(self.metadata)]

    def sign(self, files, description):
        files = [str(f) for f in files]
        for start in range(0, len(files), BATCH):
            # The timestamp server and Azure's signing service fail now and then. Signing a file
            # again replaces its signature.
            _run_online([
                str(self.signtool), 'sign', '/fd', 'SHA256', '/tr', self.timestamp, '/td',
                'SHA256', *self._credentials(), '/d', description, '/du', PROJECT_URL,
                *files[start:start + BATCH]
            ], 'signtool sign')
        if os.environ.get('WINDOWS_SIGN_VERIFY', '1') != '0':
            # /pa: Authenticode policy; /tw warns on a missing timestamp, and check=True fails
            # on warnings (2) as on errors (1).
            for start in range(0, len(files), BATCH):
                subprocess.run([str(self.signtool), 'verify', '/pa', '/all', '/tw',
                                *files[start:start + BATCH]], check=True)


def description_of(name):
    return f'{PRODUCT} Update Helper' if name.lower() == 'helium_update_helper.exe' else PRODUCT


def vmp_sign(output, work):
    """castLabs' VMP signatures of the signed chrome.exe and chrome.dll, in output/vmp/"""
    found = {}
    for name in VMP_BINARIES:
        matches = sorted(output.glob(f'*/{name}'))
        if len(matches) != 1:
            raise SignError(f'VMP signing needs exactly one {name}, found {len(matches)}')
        found[name] = matches[0]
    # Side by side, as in the build's own layout.
    side = Path(tempfile.mkdtemp(prefix='vmp-', dir=work))
    for name, path in found.items():
        shutil.copy2(path, side / name)
    evs = (sys.executable, '-m', 'castlabs_evs.vmp', '-n', 'sign')
    # castLabs' service; a second run keeps a signature the first one wrote.
    _run_online([*evs, '--intermediate', str(side / 'chrome.dll')], 'VMP signing')
    _run_online([*evs, str(side / 'chrome.exe'), str(side / 'chrome.exe.sig')], 'VMP signing')
    (output / VMP_DIR).mkdir()
    for name, path in found.items():
        signature = side / f'{name}.sig'
        if not signature.is_file():
            raise SignError(f'VMP signing left no {signature.name}')
        shutil.copy2(signature, output / VMP_DIR / signature.name)
        # The binary as the signature covers it.
        shutil.copy2(side / name, path)


def sign_binaries(source, output, work, signer, vmp):
    files = binaries_of(source)
    copies = {}
    for relative, path in files.items():
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        copies.setdefault(description_of(target.name), []).append(target)
    if signer:
        for description in sorted(copies):
            signer.sign(copies[description], description)
    if vmp:
        vmp_sign(output, work)
    print(f'Signed {len(files)} binaries{" and their VMP signatures" if vmp else ""}', flush=True)


def sign_installers(source, output, signer):
    stem, cpu, packages = packages_of(source)
    output.mkdir(parents=True, exist_ok=True)
    copies = {kind: Path(shutil.copy2(path, output / path.name)) for kind, path in packages.items()}
    if signer:
        signer.sign([copies[kind] for kind in INSTALLERS], f'{PRODUCT} Installer')
    lines = ''.join(f'{file_digest(path)}  {path.name}\n'
                    for path in sorted(copies.values(), key=lambda p: p.name))
    (output / f'SHA256SUMS-{cpu}.txt').write_text(lines, encoding='utf-8', newline='\n')
    print(f'Signed the installers of {stem}', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--what', choices=('binaries', 'installers'), required=True)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)

    vmp = bool(os.environ.get('EVS_PASSWD'))
    try:
        if not args.input.is_dir() or args.input.is_symlink():
            raise SignError(f'{args.input} is not a directory')
        if args.output.exists():
            raise SignError(f'{args.output} exists already')
        if vmp and args.what != 'binaries':
            raise SignError('VMP signatures are only for the binaries')
        work = Path(tempfile.mkdtemp(prefix='zelium-sign-'))
        try:
            signer = Signer.from_env(work)
            if signer:
                print(f'Signing with {signer.mode}', flush=True)
            else:
                gha.warning('no Authenticode credentials: the files are passed on unsigned',
                            title='Signing')
            args.output.mkdir(parents=True)
            if args.what == 'binaries':
                sign_binaries(args.input, args.output, work, signer, vmp)
            else:
                sign_installers(args.input, args.output, signer)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    except (SignError, OSError, subprocess.CalledProcessError) as error:
        gha.error(str(error), title='Signing', out=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
