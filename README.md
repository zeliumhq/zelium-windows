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
| `main.yml` (run by hand) | checks the sources on Linux, builds each architecture in stages, packages, smoke-tests, publishes |
| `smoke.yml` | starts a build's packages on a fresh GitHub-hosted runner before they are published: [Smoke test](#smoke-test) |
| `build-steps.yml` | the stage chain, written by zelium's CI package: [Build stages](#build-stages) |
| `lint.yml` | the workflows (actionlint), that `build-steps.yml` is the chain's, the scripts and their tests, and the patches against zelium `main` |
| `warm-helium-cache.yml` (run by hand) | fills the remote cache for a new Helium release before zelium moves to it: [Cache warm-up](#cache-warm-up) |
| `warm-helium-shard.yml` | one shard of it |
| `bump.yml` (daily) | checks and commits an update to `main` when zelium moves to a Helium that helium-windows has, or changes its CI package: [zelium's CI package](#zeliums-ci-package) |

`main.yml` first runs, on a Linux runner and in a few minutes, everything that can fail before
compiling: the Helium alignment, zelium's `scripts/check_patches.py`, and every patch against the
real Windows sources (`tools/patch_check.py`, which streams only the files the patches touch out
of the published archives). That `check` job runs the scripts of the zelium commit being built,
so it gets no secret, and no later job takes anything from it but whether it passed. Then each
architecture's chain of Windows stages ([Build stages](#build-stages)) builds until its job's
time is nearly up and hands the tree (tens of GB, zipped) to the next as an artifact, with the
zip's SHA-256 as a job output; the next stage checks the download against it before it unpacks
anything. At that deadline `build.py` interrupts siso once and waits for it to save its state
(`.siso_fs_state`), so the next stage builds only what is left (`zelium_windows/stage.py`). The
stage that finishes packages if 75 minutes remain and the build is not a release from `main`;
otherwise the `package` job does, on a fresh runner, and only that job gets the signing secrets.
The packages' SHA-256 lines are a job output too, and `check_packages` takes no other files for
the build's packages ([Verifying a release](#verifying-a-release)). Once packaged, the tree
artifact is deleted.

Inputs: `zelium-ref` (default `main`: the zelium sources to build; the CI code comes from the
`zelium` submodule, [below](#zeliums-ci-package)), `arch` (`x64`, `arm64` or `both`), `runner` (one
GitHub-hosted runner label, default `windows-2025`: [Runners](#runners-and-what-a-build-costs)),
`profile` (`official`, or `fast` to only check that it builds: no LTO, no PGO, no symbols),
`do-release` and `release-to` (a pre-release here, tagged `<helium version>-<zelium commit>`, or the
Windows files of zelium's `dev` pre-release), `use-cache` (on by default: the remote cache below,
when its secrets are set and the zelium commit is on zelium's `main`), `thinlto-check` (`auto`,
`always` or `never`: [ThinLTO cache](#thinlto-cache)), `repro` (a build from nothing:
[Reproducible builds](#reproducible-builds)).

### Build stages

`build-steps.yml` is the build of one architecture: up to 12 stages of up to 6 hours
(`stage-N`), each of which hands its tree to the next, and `package` when the stage that
finished did not package. Beside them run Linux jobs that run none of the build's code: `setup`
plans the ThinLTO check, `cache-N` signs the cache manifest of stage N, `thinlto` publishes the
ThinLTO cache, `gate` decides whether a release may ship the link, `delete-tree` deletes the tree
once the packages exist, and `incomplete` fails the run when 12 stages were not enough. GitHub
Actions has no loops, so zelium's CI package writes the file (`ci/zelium_ci/chain.py`), with
each action pinned to the commit the other workflows and actions here pin it to; it is not edited
by hand. Its Windows jobs use `.github/actions/prepare-environment`, `stage` and `package`, whose
inputs and outputs the chain names. After a change of the pins or of the `zelium` submodule,
write it again with the pinned zelium:

```sh
git submodule update --init --checkout zelium
python3 zelium/ci/zelium_ci chain --platform windows --output .github/workflows/build-steps.yml \
    --pins '.github/workflows/*.yml' --pins '.github/actions/*/action.yml'
```

`lint.yml` runs the same with `--check`, which fails with a diff when the file is not what the
chain writes.

### zelium's CI package

The code the workflows share with zelium-linux is zelium's `ci/zelium_ci`
([ci/README.md](https://github.com/zeliumhq/zelium/blob/main/ci/README.md)): the remote cache
around a build (`cache run`), the ThinLTO cache, the warm-up, artifact digests, the smoke test,
releases, and the chain above. The `zelium` submodule pins the commit whose package they run. No
checkout fetches it (`update = none` in `.gitmodules`): `.github/actions/zelium-ci` reads the pin
with `git rev-parse HEAD:zelium`, fetches only `ci/` and `tools/reapi-trust-proxy/` of that
commit into the runner's temporary directory, and checks that it got that commit. So
`zelium-ref` chooses the sources a build applies, not the code that holds its tokens and keys:
the stage, package, smoke, release and warm-up steps run the pinned package whichever zelium
commit they build. Two kinds of jobs take code from the commit being built: `main.yml`'s `check`
job runs its `scripts/check_patches.py`, with no secret; and `build-steps.yml`'s Linux jobs check
out its `ci/`, as zelium's chain writes them, where those that sign or publish run only for a
build that writes the cache, of a commit on zelium's `main`.

`bump.yml` moves the submodule to zelium's `main` when `ci/` or `tools/reapi-trust-proxy/`
changed there and the new package writes the same `build-steps.yml`. Otherwise it leaves a
notice when the workflow needs to change. Check out the new commit in `zelium`, write
`build-steps.yml` again ([Build stages](#build-stages)), and commit both.

The workflow checks the proposed commit on a temporary branch. Lint runs with read-only
permissions and checks the scripts, generated workflow and patches against zelium's `main`.
Once both jobs pass, the workflow fast-forwards this repository's `main` to that exact commit
and removes the temporary branch. If either repository advances during validation, run
**Follow zelium** again on `main` to check the new commits.

### Smoke test

Before anything is published, `smoke.yml` (`tools/smoke_packages.py`, zelium's `ci/smoke.py`)
tests the packages of every build except a `repro` one, on `windows-2025` (`windows-11-arm` for
arm64), with no secret and no write permission, in about 3 minutes:

1. the portable zip, unpacked: its files and `chrome.exe`'s version resource (Zelium, Helium's
   version);
2. the installer, run silently (`/S`) as a user would: the browser it installs under
   `%LOCALAPPDATA%` and its entry among the installed programs (named Zelium);
3. each browser started headless with a new profile: the DevTools endpoint answers,
   `chrome://version` shows Zelium, Helium's version and Chromium's, a page from a local server
   runs its script, a screenshot is taken, it lives 30 seconds without a crash or a crash dump,
   and `Browser.close` ends it with status 0.

A failure to start, connect or load the page is tried once more with a new profile; a crash, a
hang or a wrong version is not. `publish` needs it to pass. To test an earlier run's packages:
`gh workflow run smoke.yml --ref main -f run-id=<run> -f arch=x64` (with `-f legacy=true` for a
zelium from before 2026-12-18, whose files still say Helium and Chromium). The browser check is
`ci/smoke.py` of the pinned zelium, the one zelium-linux runs; the installer and the browsers run
without the job's token and the runner's file commands.

### Tags and main's workflows

GitHub refuses `GITHUB_TOKEN` a new ref (HTTP 403, "Resource not accessible by integration") on a
commit whose `.github/workflows` differ from main's, unless a branch or another ref that isn't a
tag points at that commit already. A build takes many hours, and main may change meanwhile, so
the `anchor` job of a run that publishes here points `refs/zelium-builds/<run id>` at the commit
in its first minute; `publish` tags the commit (`POST git/refs`), creates the pre-release on that
tag and deletes the ref. If the ref could not be made and the workflows changed, `publish` fails
and prints the command that makes the tag with a token that may change workflows; run it and
re-run the job.

When the pre-release exists already (a re-run here, or zelium's `dev`), `publish` replaces the
files of the same names and then removes those an earlier upload left that this one did not
replace, such as the arm64 files after an x64-only build. Here it also refreshes the notes; in
zelium's `dev` pre-release it touches only the `zelium-dev-windows-` files.

### Remote cache

With the `ZELIUM_CACHE_*` secrets set and `use-cache` on, siso looks each step up in zelium's
shared REAPI cache before it runs it. A step it misses runs on the runner, as without the cache:
nothing is executed remotely. The cache server is treated as untrusted storage. Each stage runs
[reapi-trust-proxy](https://github.com/zeliumhq/zelium/tree/main/tools/reapi-trust-proxy)
between siso and the server (mTLS), on a loopback port that the system picks. zelium's `cache run`
builds it from the pinned zelium commit, starts it, deletes the client key from the disk once the
proxy holds it, and runs `build.py` without the job's tokens, the cache's credentials and the
runner's file commands, with the proxy's address in `SISO_REAPI_ADDRESS`. The proxy:

- hashes every blob the server sends and rejects any that does not match its digest. siso then
  builds that step itself, but the stage fails with `SECURITY: CAS SHA-256 mismatch detected`
  and its results are not published. A mismatch in what the stage pulls before it builds (the
  manifest, the warm-up manifests, the ThinLTO archive) fails the stage at once;
- never takes an action result (which outputs a step has) from the server. It takes them from
  this build, and from the slot's manifest (`win-<arch>-<profile>`) only if
  `gh attestation verify` shows that this repository's `build-steps.yml` signed it on `main` on
  a GitHub-hosted runner. A manifest that fails the check is ignored, with a warning in the job
  summary, and the stage starts with no cached results. It is replaced only by a stage that
  stored new results; a check that could not be made (GitHub's API or Sigstore did not answer)
  never lets a stage replace it.

The cache is only for zelium commits on zelium's `main`. A build of any other commit (a branch,
a pull request) does not use it at all: that code runs as the runner's administrator, beside the
proxy and its mTLS key, so its stages do not even get the cache's secrets. Only a run from
`main` on one of GitHub's standard Windows runners (`windows-2025`, `windows-2022`,
`windows-latest`, `windows-11-arm`) writes to the cache. Each of its stages saves the merged
manifest when the proxy found every blob it served intact, and reports its SHA-256; the `cache-N`
job after the stage checks the download against it and with `reapi-trust-proxy inspect` (`cache
inspect-manifest`), signs it (`actions/attest-build-provenance`) and uploads it. That job runs on
Linux and runs none of the build's code; the stage jobs get no OIDC token, so the
build cannot sign a manifest, and `cache-N` signs nothing a stage on another runner saved. Every
other build of a commit on zelium's `main` reads `main`'s results and adds none. Each stage's job
summary shows the proxy's hits, misses and writes.

Every compile's key covers all of the Windows SDK's headers, not only those it includes:
helium-windows mirrors the SDK's include directories into the tree
(`third_party/helium_win_headers`), and its siso rule for `clang-cl` takes all of them as inputs.
So every job that builds installs all of the SDK's features (`windows-sdk.ps1`, `/features +`),
as the builds whose results are in the cache did. A selection of features leaves headers out
(without `OptionId.DesktopCPParm64`: `shared\ksarm64.h`, `kxarm64.h` and `kxarm64unw.h`) and
turns every compile into a miss.

The cache does not replace the tree a stage hands on: every stage that does not finish hands its
tree on, with the cache or without it. A stage that started from fresh sources instead would spend
13 minutes preparing them and then replay every step of the stages before it, cache hits and the
steps the cache does not hold (Python, mojom, GN actions) alike: stage 2 of a cold official build
took 48 minutes to get back to where stage 1 stopped, and each later stage would take longer.
Packing, moving and unpacking a third of a build's tree took 14 minutes, and spares the next stage
preparing the sources. The next stage checks that the files kept their mtimes to 100 ns, which siso
builds on, before it builds.

### Cache warm-up

A new Helium is a new Chromium, and the first build of zelium on it misses the cache almost
everywhere: days of stages. `warm-helium-cache.yml` compiles that Helium before zelium moves to
it, in parallel jobs, so that the build finds most of its compiles in the cache.

```sh
gh workflow run warm-helium-cache.yml -R zeliumhq/zelium-windows --ref main \
    -f helium-tag=0.23.3.1 -f shards=16
```

- `check` takes a published imputnet/helium-windows release only, resolves its tag to a commit
  and that commit's helium-chromium, and zelium's `main`. It runs on `main` only.
- Each shard (`warm-helium-shard.yml`, `windows-2025`) prepares the tree as a build does
  (`build.py --warm N/M`), but with helium-windows at the release, and with zelium's and this
  repository's patches applied file by file at `--fuzz=0` (zelium's `ci/zelium_ci/warm`): a file of
  which one section does not apply stays as Helium has it, because zelium's port to the new Helium
  will most likely leave it that way. Every compile whose inputs come out the same as in that
  port's build is a hit for it. A compile that fails (a file whose patch went in, but not that of
  a header it needs) is reported and skipped.
- The shard then compiles its share of the compiles of `chrome`, `setup` and `mini_installer`:
  each compile's output path, hashed, picks its shard, so the shares are disjoint, stable from one
  Helium to the next and within a few per cent of each other. A shard that runs out of time stops
  siso cleanly and publishes what it compiled.
- Its `publish` job (Linux, no build code, `main` only) checks the manifest against the SHA-256
  the shard reported and with `reapi-trust-proxy inspect`, signs it and uploads
  it to its own slot, `win-x64-official.helium-<version>-<helium-chromium>.shard-<n>`. The signer
  is `warm-helium-shard.yml` on `main`, not `build-steps.yml`: the shards' manifests can never
  stand in for a build's, nor a build's for a shard's.
- `main.yml` derives the same `<version>-<helium-chromium>` from the helium-windows it pins, and
  every stage loads the shards' manifests next to its slot's (`cache run --warm-key`), each only
  after `gh attestation verify` against `warm-helium-shard.yml`. A
  build of another Helium never looks at them.

A shard needs about 20 minutes to prepare the tree. Then it runs some 10,400 steps that every
shard needs before its own share, 4,300 of them compiles and 5,500 actions: the host tools that
generate sources (`protoc`, `torque`, `flatc`, the tablegens) and what they link (Skia, base, ICU,
BoringSSL, Perfetto). Runners also differ: in the 0.23.3.1 warm-up (12 shards, 47,603 compiles),
one shard had run half as many steps as another after the first hour, on the same shared work,
and took 5 h 14 min of its 6 h where the fastest took 2 h 19 min. So the default is the most
shards, 16. A shard that runs out of time stops siso cleanly and publishes what it compiled, and
the build compiles the rest. The organization runs at most 20 jobs at once, for all its
repositories; shards beyond the free slots wait.

### ThinLTO cache

The ThinLTO link of `chrome.dll` generates native code for each of its modules, which takes most
of the link. `lld-link` keeps that code in `out\Default\thinlto-cache` (Chromium's
`/lldltocache`), one entry per module, keyed by the module's bitcode, its imports and exports and
the code generation options, and reads it from there when the key comes up again. A rebuild of the
same Helium with a few zelium changes finds most modules unchanged. The official x64 build carries
that cache from one build to the next (zelium's `ci/zelium_ci/thinlto`, which
`zelium_windows/ci.py` calls):

- The first stage fetches `win-x64-official.thinlto` from the cache server, verifies it with
  `gh attestation verify` against `build-steps.yml` on `main`, and `build.py` unpacks it once GN has
  configured the tree, unless the archive's salt (clang's revision, the link rules, and the
  `ldflags` and `libs` of `chrome.dll`, `chrome.exe`, `setup.exe` and `mini_installer.exe`, which
  LLVM's key does not cover in full) is not the tree's. The tree carries it to the stages after.
- Before each stage builds, `build.py` sets every entry's times two days back; `lld-link` sets an
  entry's access time when it reads it, and a new entry has a new modification time. Each stage
  that does not finish notes the entries it used in the tree; the stage that finishes packs all the
  build used.
- `build-steps.yml`'s `thinlto` job (Linux, no build code, `main` only) checks the archive's digest
  and format, signs it and publishes it, but only if the slot still holds the archive this build
  started from: a build that restored an archive which a newer build replaced, or a check reset,
  puts nothing back.

Chromium warns that the cache can make builds non-deterministic (`build/config/compiler/BUILD.gn`,
crbug.com/1486045), so it is checked. `build-steps.yml`'s `setup` job (`thinlto plan`) asks for a
check until three checks in a row have passed, and again once the newest is a week old
(`thinlto-check`: `auto`, `always` or `never`). When a link needs checking, the finishing
stage runs the comparison and packages on the same runner if more than 210 minutes remain. With
less time, or in a release from `main`, which only the package job signs, it hands the original
tree to the package job. The job that packages sets the cache and `chrome.dll` aside, links
`chrome.dll` with an empty cache, rebuilds the mini installer and compares the binary and every
entry the cold link wrote with the one of the same key. The packages use that second link. When
anything differs, the `thinlto` job replaces the slot with a reset marker, and the next builds
link cold until one publishes a new cache; the steps `ThinLTO cache check passed` and `ThinLTO
cache check found differences` are what the plan counts.

A link needs checking when the plan asks for it and the first stage was handed a verified archive,
restored or not: `cache run` reports the digest of an archive it handed the build as what the link
started from, and the release gate and the `thinlto` job accept such a link only after this run's
comparison. With an archive of another configuration, neither link has a cache; their identical
verdict lets the `thinlto` job replace that archive with this build's.

For publication the workflow requires a commit on zelium main and a standard GitHub-hosted
runner on this repository's main. Official x64 releases can restore a verified ThinLTO archive
for the same Helium revision and link configuration. A missing or incompatible archive means
a fresh link. When a comparison is due, it must pass before packaging a release. Only a fresh
link or a successful comparison can replace the cache. Other cache hits skip the archive upload.

Use `release-check` with `do-release` off to exercise the same source, cache and smoke checks.
It attests the unsigned installers and zips and verifies their provenance. It has no access to
package signing credentials and creates no tag or release.

### Reproducible builds

`repro: true` builds the same commits as a cached build would, from nothing, so that the two
builds' packages can be compared file by file:

```sh
gh workflow run main.yml -R zeliumhq/zelium-windows --ref main -f repro=true
```

A truly cold official build is some 45 runner hours of compiling, nine stages and two days. So
the compiles go to 16 shards of `warm-helium-shard.yml` first, on the tree the build has: the
Helium this repository pins and zelium's and this repository's patches whole (`build.py --warm N/M
--warm-exact`). Each stores what it compiled in a slot of this run's own,
`win-x64-repro-<run id in hex>.helium-<version>-<helium-chromium>.shard-<n>`, and its `publish`
job signs it as a warm-up shard's. The build then runs as any other, with three differences: its
slot is `win-x64-repro-<run id in hex>`, which holds no manifest, so it loads only this run's
shards' manifests; it only reads the cache; and it links without a ThinLTO cache. Nothing it
compiled, linked or packaged came from another build, while the GN args, and so every action, are
the ones of a cached build: a build without the cache at all would differ there, as
helium-windows builds with `use_remoteexec` when it has a cache. A shard that fails leaves its
compiles to the build: its first stage's summary says how many of the shards' manifests it
loaded. A repro build is official x64 on `windows-2025` only (as the shards), runs from `main` for a
zelium commit on zelium's `main` (the shards write), and is never released.

Compare unsigned builds with the same zelium and zelium-windows commits, using Python 3.11+
and 7-Zip with NSIS and PE support. Use a fresh directory for each artifact.

```sh
gh run download "$CACHED" -n zelium-windows-x64 -D cached
gh run download "$REPRO" -n zelium-windows-x64 -D repro
python3 tools/compare_builds.py cached repro
```

The check compares each package byte for byte, extracts both installers without executing
them, verifies that their setup programs and archives match within each build, and reports
differences by path in the portable and installed trees. Any difference fails the check.
The two builds of zelium `a2649e1` differed in `chrome.dll` in both trees, even though neither
restored a previous link. Their matching file counts do not establish reproducibility.

The official x64 build keeps PGO and ThinLTO but disables LLD's call graph profile sort.
This keeps tied profile weights from making function placement in `chrome.dll` depend on
the order of the profile records.
Changing the link flags also invalidates the previous ThinLTO archive.

### Secrets and variables

| Name | |
| --- | --- |
| `ZELIUM_REPO_TOKEN` (secret) | optional, only for `release-to: zelium-dev`: a fine-grained token with Contents read and write on zeliumhq/zelium. zeliumhq/zelium is public: reading it needs no token |
| `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, `AZURE_SIGNING_ENDPOINT`, `AZURE_SIGNING_ACCOUNT`, `AZURE_SIGNING_CERTIFICATE_NAME` (secrets) | optional: sign with Azure Artifact Signing. All six or none |
| `WINDOWS_PFX_BASE64`, `WINDOWS_PFX_PASSWORD` (secrets) | optional: sign with a certificate file instead (`base64 -w0 cert.pfx`) |
| `EVS_PASSWD` (secret), `EVS_ACCOUNT_NAME` (variable) | optional: castLabs VMP signing for Widevine |
| `ZELIUM_CACHE_ENDPOINT`, `ZELIUM_CACHE_CA_CERT`, `ZELIUM_CACHE_CLIENT_CERT`, `ZELIUM_CACHE_CLIENT_KEY` (secrets) | optional: the remote cache, `grpcs://host:port` and the PEM files of its mTLS client. All four or none |

Without signing secrets the packages are unsigned and SmartScreen warns on first run.

Each job gets only the secrets it uses, and the workflow calls pass them explicitly, never
`secrets: inherit`. `ZELIUM_REPO_TOKEN` reaches only the `publish` job of a run with
`release-to: zelium-dev`; the cache secrets reach a stage only when the `cache` job chose to use
the cache, and there only `cache run` and the proxy see them, not `build.py`; the signing secrets
reach only the `package` job of a release from `main`. The `prepare` and
`check` jobs get none. A repository secret can still be read by a workflow on any branch of this
repository, so anyone who may push a branch here can read it. Keep that to people you trust, or
keep the zelium-dev token and the cache secrets in an environment that only `main` may deploy to
(Settings, Environments, Deployment branches). The jobs that use them then have to name that
environment, and a run from another branch fails at those jobs instead of reading the secrets.

### Runners and what a build costs

These are estimates until the first build has run; each stage's log shows how far ninja got.
A Chromium official build (ThinLTO, PGO) takes very roughly 60 to 100 core hours on Windows.
It optimizes with Helium's PGO profile, or with the one Chromium pins when Helium publishes none
for the architecture (arm64 so far); without either the build stops before compiling. It has no
debug symbols (zelium publishes none), which keeps the PDB of `chrome.dll` small.

- **`windows-2025` in a private repository** has 2 cores and 8 GB of RAM, and a job ends after
  6 hours, about 4 of them building once the tree is unpacked and packed again; its 2 vCPUs are
  two threads of one core. An official x64 build without the cache then takes some nine of the
  chain's 12 stages ([Reproducible builds](#reproducible-builds)), two days, and at GitHub's
  $0.010 per Windows minute about $35. The link of `chrome.dll` with ThinLTO in 8 GB is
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

Each stage builds in `\zw` on the runner's fixed drive with the most free space: on
`windows-2025`, `D:` with about 220 GB, while `C:` has about 25 GB left after setup. Only when no
drive has 130 GB free does a GitHub-hosted stage first remove toolchains the build does not use
(Android, Haskell, MSYS2, databases, most of the tool cache) from `C:`.

The tree artifact is billed by the hour while it exists (a day at most).

## Verifying a release

Release checks and releases verify the same packages after the smoke test. `check_packages`,
which has no release permissions, requires exactly the installer, mini installer, zip and
checksums file of each architecture, each package with the SHA-256 its producer job reported,
attests them, and verifies the attestations of the exact signer: `main.yml` on this run's ref and
commit, in this run (`release verify-packages`). `publish` checks the files against that job's
digest again before it creates a tag or uploads anything.

Each installer and zip that `main.yml` publishes has a signed SLSA build provenance attestation,
listed at <https://github.com/zeliumhq/zelium-windows/attestations>. With the
[GitHub CLI](https://cli.github.com):

```
gh attestation verify zelium_<version>_x64-installer.exe \
  --repo zeliumhq/zelium-windows \
  --cert-identity https://github.com/zeliumhq/zelium-windows/.github/workflows/main.yml@refs/heads/main \
  --source-ref refs/heads/main \
  --deny-self-hosted-runners
```

It checks that a GitHub-hosted run of this repository's `main.yml` from `main` attested these exact
bytes. A successful release check also produces attestations without publishing a release. The
command in a release's notes additionally pins the zelium-windows commit with `--source-digest`.
The Windows files in zelium's `dev` pre-release are renamed copies, and the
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

The clone leaves `zelium` empty (the submodule has `update = none`), and the second `git clone`
puts zelium's `main` there: the patches the build applies, and the `ci/zelium_ci` it imports.
`git submodule update --init --checkout zelium` checks out the pinned commit instead.
`--zelium DIR` (or `ZELIUM_DIR`) points at another zelium checkout, and `ZELIUM_CI` at another
`ci` directory. The tree is in `helium-windows\build\src`; a second run of `build.py` starts
again from the archives.

## Keeping up

- `tools/align.py check|find|bump`: whether helium-windows pins zelium's Helium, which commit
  does, and moving the submodule there. `bump.yml` runs it every day, and moves the `zelium`
  submodule ([zelium's CI package](#zeliums-ci-package)).
- `tools/patch_check.py --cache DIR`: every patch and the string rewrites on Linux, without a
  Windows machine. Run it after changing a patch here or in zelium.
- Every action the workflows use is pinned to a commit, with its version in a comment, and
  Dependabot proposes new ones every week (`.github/dependabot.yml`); write `build-steps.yml`
  again on its pull request ([Build stages](#build-stages)), since `lint.yml` checks that it is
  up to date. `lint.yml` also pins actionlint's release archive by its SHA-256.
- The Python packages CI installs are pinned with their hashes in each action's
  `requirements*.txt`, made from the `.in` file beside it with `uv pip compile` (the command is at
  the top of each file) for Python 3.12 on Windows. pip installs nothing else.
