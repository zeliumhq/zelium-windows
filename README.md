# zelium-windows

Builds [zelium](https://github.com/zeliumhq/zelium) for Windows on top of
[helium-windows](https://github.com/imputnet/helium-windows), and packages it as Zelium: an
installer, Chromium's mini installer and a portable zip.

## How a build goes

helium-windows is a submodule, pinned to the commit whose `helium-chromium` is the one zelium's
`helium-linux` pins (`tools/align.py check`). zelium's patches are written against that
helium-chromium; a helium-windows commit on another one is not used, however new.

`build.py` prepares the source tree as helium-windows' own `build.py` does, with zelium added:

1. Chromium's prepared archives, pruned (helium-windows; ARM64 clones with gclient instead)
2. helium-chromium's patches and `chromium/` files, then helium-windows' patches
3. zelium's `patches/series` with `--fuzz=0`, then zelium's `chromium/` files
4. this repository's `patches/series` with `--fuzz=0` (Windows-only zelium patches), then its
   `chromium/` files if there are any
5. Helium's domain substitution, not its name substitution, and the translations of Helium and
   zelium written by zelium's `scripts/apply_i18n.py`, as on Linux
   ([zelium_windows/strings.py](zelium_windows/strings.py) says why)
6. helium-windows' version, resources and GN args, with Helium's updater left off, then zelium's
   logo over Helium's with zelium's `scripts/apply_branding.py`, as on Linux
   ([zelium_windows/branding.py](zelium_windows/branding.py))
7. `autoninja chrome setup mini_installer`

`package.py` signs the build when signing credentials are set and makes:

- `zelium_<helium version>-<zelium commit>_<cpu>-installer.exe`, the NSIS installer
  ([installer/zelium.nsi](installer/zelium.nsi))
- `zelium_..._<cpu>-mini-installer.exe`, Chromium's own installer
- `zelium_..._<cpu>-windows.zip`, the portable build
- `SHA256SUMS-<cpu>.txt`

### Zelium beside Helium

Helium's branding patch gives Windows Helium's install directory, registry keys, GUIDs, ProgIDs,
COM class ids and policy key, and zelium keeps them. Installed as it is, Zelium would replace an
installed Helium, share its profile, or refuse to install over a newer one.
[patches/zelium-windows/side-by-side-install.patch](patches/zelium-windows/side-by-side-install.patch)
gives Zelium its own: `%LOCALAPPDATA%\Zelium`, `HKCU\Software\Zelium`,
`{B6E83606-A76B-4C8B-95A9-F4F84827468E}`, `ZeliumHTM`/`ZeliumPDF`, `zelium://` launch URLs and
`SOFTWARE\Policies\Zelium`. It belongs in zelium's own series; it is here until zelium builds
for Windows itself.

### Chromium fixes ahead of Helium

`patches/upstream-fixes/` holds Chromium commits that Helium's Chromium does not have yet and
that only a Windows build needs. Each goes once Helium moves to a Chromium that has it.

- [backport-ts-library-in-files-response-file.patch](patches/upstream-fixes/backport-ts-library-in-files-response-file.patch)
  ([crrev.com/c/8854196](https://chromium-review.googlesource.com/c/chromium/src/+/8854196)):
  the command line of `//chrome/browser/resources/settings:build_ts` lists every settings
  source and has outgrown Windows' 32,767 characters (33,357 in zelium's build), so siso
  cannot start it. On a Windows host `ts_library()` now passes the list in a response file,
  and siso's `typescript/ts_library` handler reads it from there. Helium's own Windows build
  never meets the limit because NativeLink runs its TypeScript steps on Linux workers; zelium's
  runs every step on the runner and only looks results up in the cache.

## GitHub Actions

| Workflow | What it does |
| --- | --- |
| `main.yml` (run by hand) | checks the sources on Linux, builds each architecture in stages, packages, publishes |
| `build-steps.yml` | the stage chain, written by `tools/gen_build_steps.py` |
| `lint.yml` | the workflows (actionlint), the scripts, and the patches against zelium `main` |
| `bump.yml` (daily) | opens a pull request when zelium moves to a Helium that helium-windows has |

`main.yml` first runs, on a Linux runner and in a few minutes, everything that can fail before
compiling: the Helium alignment, zelium's `scripts/check_patches.py`, and every patch against the
real Windows sources (`tools/patch_check.py`, which streams only the files the patches touch out
of the published archives). Then each Windows stage builds until its job's time is nearly up and
hands the tree (tens of GB, zipped) to the next as an artifact. At that deadline `build.py`
interrupts siso once and waits for it to save its state (`.siso_fs_state`), so the next stage
builds only what is left (`zelium_windows/stage.py`). The stage that finishes packages
if it has an hour left; otherwise a last job does. Once packaged, the tree artifact is deleted.

Inputs: `zelium-ref` (default `main`), `arch` (`x64`, `arm64` or `both`), `runner`, `job-minutes`,
`profile` (`official`, or `fast` to only check that it builds: no LTO, no PGO, no symbols),
`do-release` and `release-to` (a pre-release here, tagged `<helium version>-<zelium commit>`, or the
Windows files of zelium's `dev` pre-release), `use-cache` (on by default: the remote cache below,
when its secrets are set and the zelium commit is on zelium's `main`).

### Remote cache

With the `ZELIUM_CACHE_*` secrets set and `use-cache` on, siso looks each step up in zelium's
shared REAPI cache before it runs it. A step it misses runs on the runner, as without the cache:
nothing is executed remotely. The cache server is treated as untrusted storage. Each stage runs
[reapi-trust-proxy](https://github.com/zeliumhq/zelium/tree/main/tools/reapi-trust-proxy) on
`127.0.0.1:9092` between siso and the server (mTLS); the `cache` job builds it from zelium's
`main`, whichever zelium commit is being built. The proxy:

- hashes every blob the server sends and rejects any that does not match its digest. siso then
  builds that step itself, but the stage fails with `SECURITY: CAS SHA-256 mismatch detected`
  and its results are not published;
- never takes an action result (which outputs a step has) from the server. It takes them from
  this build, and from the slot's manifest (`win-<arch>-<profile>`) only if
  `gh attestation verify` shows that this repository's `build-steps.yml` signed it on `main` on
  a GitHub-hosted runner. A manifest that fails the check is ignored, with a warning in the job
  summary, and the stage starts with no cached results. It is replaced only by a stage that
  stored new results; a check that could not be made (GitHub's API or Sigstore did not answer)
  never lets a stage replace it.

The cache is only for zelium commits on zelium's `main`. A build of any other commit (a branch,
a pull request) does not use it at all: that code runs as the runner's administrator, beside the
proxy and its mTLS key. Only a run from `main` on one of GitHub's standard Windows runners
(`windows-2025`, `windows-2022`, `windows-latest`, `windows-11-arm`) writes to the cache. Each of
its stages saves the merged manifest, and the `cache-N` job after the stage checks it
(`reapi-trust-proxy inspect`), signs it (`actions/attest-build-provenance`) and uploads it. That
job runs on Linux and runs none of the build's code; the stage jobs get no OIDC token, so the
build cannot sign a manifest, and `cache-N` signs nothing a stage on another runner saved. Every
other build of a commit on zelium's `main` reads `main`'s results and adds none. Each stage's job
summary shows the proxy's hits, misses and writes.

The cache does not replace the tree a stage hands on: every stage that does not finish hands its
tree on, with the cache or without it. A stage that started from fresh sources instead would spend
13 minutes preparing them and then replay every step of the stages before it, cache hits and the
steps the cache does not hold (Python, mojom, GN actions) alike: stage 2 of a cold official build
took 48 minutes to get back to where stage 1 stopped, and each later stage would take longer.
Packing, moving and unpacking a third of a build's tree took 14 minutes, and spares the next stage
preparing the sources. The next stage checks that the files kept their mtimes to 100 ns, which siso
builds on, before it builds.

### Secrets and variables

| Name | |
| --- | --- |
| `ZELIUM_REPO_TOKEN` (secret) | **required**: a fine-grained token with Contents read on zeliumhq/zelium; read and write for `release-to: zelium-dev` |
| `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, `AZURE_SIGNING_ENDPOINT`, `AZURE_SIGNING_ACCOUNT`, `AZURE_SIGNING_CERTIFICATE_NAME` (secrets) | optional: sign with Azure Artifact Signing. All six or none |
| `WINDOWS_PFX_BASE64`, `WINDOWS_PFX_PASSWORD` (secrets) | optional: sign with a certificate file instead (`base64 -w0 cert.pfx`) |
| `EVS_PASSWD` (secret), `EVS_ACCOUNT_NAME` (variable) | optional: castLabs VMP signing for Widevine |
| `ZELIUM_CACHE_ENDPOINT`, `ZELIUM_CACHE_CA_CERT`, `ZELIUM_CACHE_CLIENT_CERT`, `ZELIUM_CACHE_CLIENT_KEY` (secrets) | optional: the remote cache, `grpcs://host:port` and the PEM files of its mTLS client. All four or none |

Without signing secrets the packages are unsigned and SmartScreen warns on first run.

### Runners and what a build costs

These are estimates until the first build has run; each stage's log shows how far ninja got.
A Chromium official build (ThinLTO, PGO) takes very roughly 60 to 100 core hours on Windows.
It optimizes with Helium's PGO profile, or with the one Chromium pins when Helium publishes none
for the architecture (arm64 so far); without either the build stops before compiling. It has no
debug symbols (zelium publishes none), which keeps the PDB of `chrome.dll` small.

- **`windows-2025` in a private repository** has 2 cores and 8 GB of RAM, and a job ends after
  6 hours, about 4 of them building once the tree is unpacked and packed again; its 2 vCPUs are
  two threads of one core. An official x64 build then takes some 10 to 20 stages (the chain has
  24), two to five days, and at GitHub's $0.010 per Windows minute about $35 to $70. The link of `chrome.dll` with ThinLTO in 8 GB is
  the step most likely to fail; each stage on a GitHub-hosted runner first adds a pagefile of up
  to 32 GB on the drive with the most room to spare, so that the link can commit far more memory
  than the runner has.
- A GitHub Free organization includes $12 of Actions minutes a month and 500 MB of artifact
  storage; without a payment method Actions stop there, before the first tree is handed on. A
  payment method and an Actions budget are needed either way.
- **Larger runners** (Team plan or above) take a label in `runner`: 16 cores ($0.082 per minute)
  should finish in one or two stages for about the same price per build, with no tree to hand on.
  They only read the remote cache: a label alone does not tell one from a self-hosted runner.
- **A public repository** gets 4 cores and 16 GB for free, with public logs and artifacts.
- **A self-hosted runner**: pass a JSON array of its labels in `runner` and raise `job-minutes`
  (one stage then does the whole build); it only reads the remote cache. It builds in `\zw` on
  its fixed drive with the most free space, which needs about 150 GB, unless the runner's
  environment sets `ZELIUM_ROOT`.

Each stage builds in `\zw` on the runner's fixed drive with the most free space: on
`windows-2025`, `D:` with about 220 GB, while `C:` has about 25 GB left after setup. Only when no
drive has 130 GB free does a GitHub-hosted stage first remove toolchains the build does not use
(Android, Haskell, MSYS2, databases, most of the tool cache) from `C:`.

The tree artifact is billed by the hour while it exists (a day at most).

## Verifying a release

Each installer and zip that `main.yml` publishes has a signed SLSA build provenance attestation,
listed at <https://github.com/zeliumhq/zelium-windows/attestations>. With the
[GitHub CLI](https://cli.github.com):

```
gh attestation verify zelium_<version>_x64-installer.exe \
  --repo zeliumhq/zelium-windows \
  --signer-workflow zeliumhq/zelium-windows/.github/workflows/main.yml@refs/heads/main \
  --source-ref refs/heads/main \
  --deny-self-hosted-runners
```

It checks that the file is exactly what a run of this repository's `main.yml` from `main`
published on a GitHub-hosted runner, and names that run. Each release's notes give the command
for its own files. The Windows files in zelium's `dev` pre-release are renamed copies, and the
check goes by content, so they verify the same way.

## Locally (Windows)

Set up the machine as helium-windows' README says (Visual Studio, Windows SDK 10.0.28000.0,
Python 3.12, 7-Zip). Then:

```
git clone --recurse-submodules https://github.com/zeliumhq/zelium-windows
cd zelium-windows
git clone https://github.com/zeliumhq/zelium
python build.py --profile fast
python package.py
```

`--zelium DIR` (or `ZELIUM_DIR`) points at another zelium checkout. The tree is in
`helium-windows\build\src`; a second run of `build.py` starts again from the archives.

## Keeping up

- `tools/align.py check|find|bump`: whether helium-windows pins zelium's Helium, which commit
  does, and moving the submodule there. `bump.yml` runs it every day.
- `tools/patch_check.py --cache DIR`: every patch and the string rewrites on Linux, without a
  Windows machine. Run it after changing a patch here or in zelium.
- `tools/gen_build_steps.py [--stages N]`: rewrite `build-steps.yml` after changing it.
