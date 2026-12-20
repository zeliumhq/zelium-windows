# zelium's remote cache in a stage: reapi-trust-proxy between siso and the cache server.
# Dot-sourced by the cache steps of .github/actions/stage/action.yml:
#   . (Join-Path $env:GITHUB_ACTION_PATH 'remote-cache.ps1')
#
# The cache server is untrusted storage (zeliumhq/zelium tools/reapi-trust-proxy/README.md): the
# proxy hashes every blob it sends siso, and takes action results only from this build and from
# a manifest that this repository's main branch signed, which gh attestation verify checks here.
# The manifest a stage saves is signed and published by the cache-N job after it (see
# tools/gen_build_steps.py), which runs none of the build's code.

. (Join-Path $PSScriptRoot '..' 'retry.ps1')

# Where siso finds the proxy (zelium_windows/remote_cache.py turns off TLS for loopback only).
$CacheListen = '127.0.0.1:9092'
$CacheDir = Join-Path $env:RUNNER_TEMP 'zelium-cache'
$CacheProxy = Join-Path $CacheDir 'bin' 'reapi-trust-proxy.exe'
$CachePki = Join-Path $CacheDir 'pki'
$CacheControl = Join-Path $CacheDir 'proxy.json'
$CacheSummary = Join-Path $CacheDir 'summary.md'
# Each start of the proxy logs to a file of its own, serve-<n>.log, so that what a proxy that did
# not get to serve logged neither hides behind the next one's log nor stands in for its stats. The
# one that serves is in the process file (see Get-ProxyLog).
$CacheLogFilter = 'serve-*.log'
# What pull-manifest and pull-file said: a blob that did not match its digest is a SECURITY: line
# there, as it is in the proxy's own log.
$CachePullLog = Join-Path $CacheDir 'pull.log'
# Which process the proxy is, for the steps after the one that starts it (see Get-ProxyProcess).
$CacheProcessFile = Join-Path $CacheDir 'proxy.process.json'
# The verified manifest the proxy loads, and the one it saves at the end.
$CacheLoaded = Join-Path $CacheDir 'ac.zst'
$CacheSaved = Join-Path $CacheDir 'ac.new.zst'

# The workflow whose jobs sign a slot's manifests. A build's slot: build-steps.yml, whose cache-N
# jobs sign (main.yml is only its caller). A warm-up shard's (warm-helium-shard.yml): its publish
# job. Only main's are trusted.
$BuildSigner = 'build-steps.yml'
$WarmSigner = 'warm-helium-shard.yml'
# A warm-up has at most this many shards (warm-helium-cache.yml), each with a slot of its own.
$WarmMaxShards = 16
# The linker's ThinLTO cache (zelium_windows/thinlto.py) is in <slot>.thinlto, signed by
# build-steps.yml's thinlto job. A check that found that it changed the output replaces it with
# these bytes, which builds take for none; no archive is ever bigger than ThinltoMaxSize
# (thinlto.py's MAX_ARCHIVE).
$ThinltoResetMarker = 'zelium-thinlto-reset-1'
$ThinltoMaxSize = 8GB

function Get-CacheSigner([string] $Workflow = $BuildSigner) {
  "$env:GITHUB_REPOSITORY/.github/workflows/$Workflow@refs/heads/main"
}

# GitHub masks the secret's exact value (grpcs://host:port), but a network error names the server
# as host:port or host, and the masks hold for the rest of the job.
function Get-CacheEndpointMasks([string] $Endpoint) {
  $hostPort = $Endpoint.Trim() -replace '^[A-Za-z][A-Za-z0-9+.-]*://', ''
  $hostPort = ($hostPort -split '/', 2)[0]
  $hostPort = ($hostPort -split '@')[-1]
  $hostName = if ($hostPort -match '^\[([^\]]*)\]') { $Matches[1] } else { $hostPort -replace ':[^:]*$', '' }
  @($hostPort, $hostName) | Where-Object { $_ } | Select-Object -Unique
}

function Register-CacheEndpointMasks {
  foreach ($value in @(Get-CacheEndpointMasks "$env:ZELIUM_CACHE_ENDPOINT")) { Write-Host "::add-mask::$value" }
}

function Get-UpstreamArgs {
  @('-upstream', $env:ZELIUM_CACHE_ENDPOINT,
    '-upstream-ca', (Join-Path $CachePki 'ca.crt'),
    '-upstream-cert', (Join-Path $CachePki 'client.crt'),
    '-upstream-key', (Join-Path $CachePki 'client.key'))
}

# Start-Process joins its arguments with spaces and quotes none of them.
function ConvertTo-CommandLine([string[]] $Arguments) {
  ($Arguments | ForEach-Object {
      if ($_ -eq '' -or $_ -match '[\s"]') { '"' + ($_ -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"' } else { $_ }
    }) -join ' '
}

function Add-CacheSummary([string] $Markdown) {
  if ($env:GITHUB_STEP_SUMMARY) { Add-Content -LiteralPath $env:GITHUB_STEP_SUMMARY -Value $Markdown }
}

function Show-ProxyLog([int] $Lines = 60) {
  $log = Get-ProxyLog
  if ($log -and (Test-Path -LiteralPath $log)) {
    Write-Host '::group::reapi-trust-proxy log'
    Get-Content -LiteralPath $log -Tail $Lines | Write-Host
    Write-Host '::endgroup::'
  }
}

# Runs reapi-trust-proxy's pull-manifest or pull-file with $Arguments, for Invoke-WithRetry (it
# leaves the command's exit code in $LASTEXITCODE). What the command says goes to the log and to
# pull.log, where a blob of the untrusted server that did not match its digest is a SECURITY: line.
function Invoke-CachePull([string[]] $Arguments) {
  New-Item -ItemType Directory -Force $CacheDir | Out-Null
  & $CacheProxy @Arguments 2>&1 | ForEach-Object {
    $line = "$_"
    Add-Content -LiteralPath $CachePullLog -Value $line
    Write-Host $line
  }
}

# The SECURITY: lines of pull.log (see Invoke-CachePull).
function Get-PullSecurityLines {
  if (-not (Test-Path -LiteralPath $CachePullLog)) { return @() }
  @(Select-String -LiteralPath $CachePullLog -SimpleMatch 'SECURITY:' | ForEach-Object Line)
}

# The SECURITY: lines of every log of this stage's proxy and of its pulls.
function Get-CacheSecurityLines {
  $logs = @(Get-ChildItem -LiteralPath $CacheDir -Filter $CacheLogFilter -File -ErrorAction SilentlyContinue |
      ForEach-Object FullName)
  if (Test-Path -LiteralPath $CachePullLog) { $logs += $CachePullLog }
  if (-not $logs) { return @() }
  @(Select-String -LiteralPath $logs -SimpleMatch 'SECURITY:' | ForEach-Object Line)
}

# Fails when a pull got a blob that did not match its digest, even in an attempt that a later one
# made up for: the cache server is corrupt or tampered with, and the stage stops before it builds
# anything. Stop-ReapiProxy fails the stage for the same lines, should anything get past this.
function Assert-PullsUntampered {
  $lines = @(Get-PullSecurityLines)
  if (-not $lines) { return }
  foreach ($line in $lines) { Write-Host "::error::$line" }
  throw "SECURITY: CAS SHA-256 mismatch detected: the cache server sent $($lines.Count) blob(s) that did not match their digests. Nothing of this stage is signed or published. Check the cache server."
}

function Remove-CacheCredentials {
  Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $CachePki
}

# Whether gh attestation verify's output says that the manifest is not main's, which no retry
# changes: GitHub has no attestation of it (HTTP 404), or the signature or the signer's identity
# does not hold up. Anything else (a 5xx, a rate limit, a timeout, no network) leaves it unknown.
function Test-AttestationRejected([string[]] $Output) {
  ($Output -join "`n") -match '(?i)no attestations found|HTTP 404|sigstore verification failed|policy verification failed'
}

# gh attestation verify of the slot's manifest: 'verified', 'rejected' (see
# Test-AttestationRejected), or 'unchecked' when it failed $Attempts times in some other way.
function Get-ManifestVerdict([string] $Path, [string] $Signer, [int] $Attempts = 4, [int] $DelaySeconds = 5) {
  for ($attempt = 1; ; $attempt++) {
    try {
      $output = @(& gh attestation verify $Path --repo $env:GITHUB_REPOSITORY --signer-workflow $Signer `
          --source-ref refs/heads/main --deny-self-hosted-runners 2>&1 | ForEach-Object { "$_" })
      $code = $LASTEXITCODE
    } catch {
      $output = @("$_")
      $code = -1
    }
    $output | Write-Host
    if ($code -eq 0) { return 'verified' }
    if (Test-AttestationRejected $output) { return 'rejected' }
    if ($attempt -ge $Attempts) { return 'unchecked' }
    $wait = $DelaySeconds * [math]::Pow(2, $attempt - 1)
    Write-Host "::warning::gh attestation verify failed (attempt $attempt of $Attempts, exit $code). Trying again in $wait seconds"
    Start-Sleep -Seconds $wait
  }
}

# Environment variables the proxy must not inherit: the cache credentials (it reads the files
# Start-ReapiProxy writes from them, which are gone once it serves) and the job's tokens.
function Test-ProxySecretName([string] $Name) {
  $Name -in @('GH_TOKEN', 'GITHUB_TOKEN') -or $Name -like 'ZELIUM_CACHE_*' -or $Name -like 'ACTIONS_*'
}

# The proxy's whole environment, as NAME=value: this step's without the secrets. It keeps
# RUNNER_TRACKING_ID, by which the runner ends whatever is left of the job's processes when the
# job ends, cancelled or not.
function Get-ProxyEnvironment {
  $variables = [Environment]::GetEnvironmentVariables()
  @($variables.Keys | Where-Object { -not (Test-ProxySecretName $_) } | ForEach-Object { "$_=$($variables[$_])" })
}

# Records which process the proxy is, the log it writes, and when it started serving (see
# Assert-ProxyServing).
function Save-ProxyProcess([System.Diagnostics.Process] $Process, [string] $Log = (Get-ProxyLog)) {
  [ordered]@{
    pid     = $Process.Id
    started = $Process.StartTime.ToUniversalTime().Ticks
    saved   = [DateTime]::UtcNow.Ticks
    log     = $Log
  } | ConvertTo-Json -Compress | Set-Content -LiteralPath $CacheProcessFile
}

# The log of the proxy that this stage started last (see Save-ProxyProcess), or $null.
function Get-ProxyLog {
  if (-not (Test-Path -LiteralPath $CacheProcessFile)) { return $null }
  try {
    $log = (Get-Content -Raw -LiteralPath $CacheProcessFile | ConvertFrom-Json).log
    if ($log) { return [string]$log }
  } catch {
    Write-Host "Cannot tell which log reapi-trust-proxy writes: $_"
  }
  $null
}

# The proxy this stage started, while it runs, or $null. A process that has since taken its PID
# started at another time.
function Get-ProxyProcess {
  if (-not (Test-Path -LiteralPath $CacheProcessFile)) { return $null }
  try {
    $saved = Get-Content -Raw -LiteralPath $CacheProcessFile | ConvertFrom-Json
    $process = Get-Process -Id ([int]$saved.pid) -ErrorAction SilentlyContinue
    if ($process -and [math]::Abs($process.StartTime.ToUniversalTime().Ticks - [long]$saved.started) -le [TimeSpan]::TicksPerSecond) {
      return $process
    }
  } catch {
    Write-Host "Cannot tell whether reapi-trust-proxy runs: $_"
  }
  $null
}

# Whether the proxy this stage started runs and takes connections where siso connects.
function Test-ProxyServing {
  if (-not (Get-ProxyProcess)) { return $false }
  $address, $port = $CacheListen -split ':'
  $client = [Net.Sockets.TcpClient]::new()
  try {
    $client.ConnectAsync($address, [int]$port).Wait(5000) -and $client.Connected
  } catch {
    $false
  } finally {
    $client.Dispose()
  }
}

# Fails unless the proxy outlived the step that started it, which the step after it checks, so that
# a stage never spends the ten minutes before siso's first connection on a proxy that is gone. The
# runner kills what a step leaves behind 5 seconds after the step's shell exits (see
# detached-process.cs), so a proxy that serves is checked again once $AfterSeconds have passed
# since it was handed over.
function Assert-ProxyServing([int] $AfterSeconds = 8) {
  $serving = Test-ProxyServing
  if ($serving -and (Test-Path -LiteralPath $CacheProcessFile)) {
    $saved = Get-Content -Raw -LiteralPath $CacheProcessFile | ConvertFrom-Json
    $wait = [TimeSpan]::FromSeconds($AfterSeconds) - [TimeSpan]::FromTicks([DateTime]::UtcNow.Ticks - [long]$saved.saved)
    if ($wait -gt [TimeSpan]::Zero) {
      Start-Sleep -Milliseconds ([int]$wait.TotalMilliseconds)
      $serving = Test-ProxyServing
    }
  }
  if ($serving) {
    Write-Host "reapi-trust-proxy $((Get-ProxyProcess).Id) still serves on $CacheListen"
    return
  }
  Show-ProxyLog
  throw "reapi-trust-proxy no longer serves on ${CacheListen}: it did not outlive the step that started it"
}

# Compiles detached-process.cs once per shell.
function Initialize-DetachedProcess {
  if (-not ('ZeliumDetachedProcess' -as [type])) {
    Add-Type -Path (Join-Path $PSScriptRoot 'detached-process.cs')
  }
}

# Starts the proxy and waits until it serves (its control file appears; loading a large manifest
# and probing an unreachable server, 15 s, come first). Returns the process, or $null when it
# exited before it served.
function Start-ProxyProcess([string[]] $Arguments) {
  Remove-Item -Force -ErrorAction SilentlyContinue $CacheControl, $CacheProcessFile
  New-Item -ItemType Directory -Force $CacheDir | Out-Null
  $start = @(Get-ChildItem -LiteralPath $CacheDir -Filter $CacheLogFilter -File -ErrorAction SilentlyContinue).Count + 1
  $log = Join-Path $CacheDir "serve-$start.log"
  $out = Join-Path $CacheDir "serve-$start.out"
  if ($IsWindows) {
    # Not Start-Process, which passes the proxy this shell's stdout and stderr, so that the runner
    # kills it when this step ends (see detached-process.cs). Started this way, it outlives the
    # step, inherits no handle but its own three, and attaches to no console: the Ctrl+Break that
    # stops siso at the deadline never reaches it.
    Initialize-DetachedProcess
    $process = [ZeliumDetachedProcess]::Start($CacheProxy, (ConvertTo-CommandLine (@($CacheProxy) + $Arguments)),
      $CacheDir, [string[]](Get-ProxyEnvironment), $out, $log)
  } else {
    # For a try of these scripts elsewhere; the stage itself runs on Windows.
    $saved = @{}
    foreach ($name in @([Environment]::GetEnvironmentVariables().Keys | Where-Object { Test-ProxySecretName $_ })) {
      $saved[$name] = [Environment]::GetEnvironmentVariable($name)
      [Environment]::SetEnvironmentVariable($name, $null)
    }
    try {
      $process = Start-Process -FilePath $CacheProxy -ArgumentList (ConvertTo-CommandLine $Arguments) `
        -RedirectStandardOutput $out -RedirectStandardError $log -PassThru
    } finally {
      foreach ($name in $saved.Keys) { [Environment]::SetEnvironmentVariable($name, $saved[$name]) }
    }
    $null = $process.Handle  # keeps the exit code readable
  }
  Save-ProxyProcess $process $log
  $deadline = (Get-Date).AddSeconds(90)
  while (-not (Test-Path $CacheControl)) {
    if ($process.HasExited) {
      Show-ProxyLog
      Write-Host "::warning::reapi-trust-proxy exited with $($process.ExitCode) before it served"
      return $null
    }
    if ((Get-Date) -gt $deadline) {
      Show-ProxyLog
      Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
      throw 'reapi-trust-proxy did not start serving within 90 seconds'
    }
    Start-Sleep -Milliseconds 250
  }
  $process
}

# With $WarmKey (<Helium version>-<12 hex digits of its helium-chromium commit>, the Helium this
# build is of): the manifests that a warm-up for that Helium (warm-helium-cache.yml) left in the
# slots under this one, <slot>.helium-<key>.shard-1 to -16, each that warm-helium-shard.yml on main
# signed, as -load-ac-slot arguments. A missing or unverified one only means fewer hits; once the
# server or GitHub cannot be asked, it stops looking. Returns the arguments and a note for the
# summary.
function Get-WarmManifests([string] $Slot, [string] $WarmKey, [string[]] $Upstream) {
  $result = [pscustomobject]@{ Args = @(); Note = '' }
  if (-not $WarmKey) { return $result }
  if ($WarmKey -notmatch '^[0-9]{1,4}(\.[0-9]{1,4}){3}-[0-9a-f]{12}$') {
    Write-Host "::warning::The warm-up key '$WarmKey' is not <Helium version>-<12 hex digits>; no warm-up manifests"
    return $result
  }
  $signer = Get-CacheSigner $WarmSigner
  New-Item -ItemType Directory -Force $CacheDir | Out-Null
  $count = 0
  $corrupt = $false
  for ($i = 1; $i -le $WarmMaxShards; $i++) {
    $warmSlot = "$Slot.helium-$WarmKey.shard-$i"
    if ($warmSlot.Length -gt 64) {
      Write-Host "::warning::The warm-up slot $warmSlot is longer than 64 characters; not looked for"
      break
    }
    $file = Join-Path $CacheDir "warm-$i.zst"
    Remove-Item -Force -ErrorAction SilentlyContinue $file
    $tampered = @(Get-PullSecurityLines).Count
    try {
      Invoke-WithRetry "Downloading the warm-up manifest of shard $i" -Attempts 2 {
        Invoke-CachePull (@('pull-manifest', '-slot', $warmSlot, '-out', $file, '-allow-missing') + $Upstream)
      }
    } catch {
      Write-Host "::warning::$_; not looking for more warm-up manifests"
      Remove-Item -Force -ErrorAction SilentlyContinue $file
      if (@(Get-PullSecurityLines).Count -gt $tampered) { $corrupt = $true }
      break
    }
    if (-not (Test-Path $file)) { continue }
    $verdict = Get-ManifestVerdict $file $signer
    if ($verdict -eq 'verified') {
      & $CacheProxy inspect -in $file -expected-slot $warmSlot 2>&1 | ForEach-Object { "$_" } | Write-Host
      if ($LASTEXITCODE -eq 0) {
        $result.Args += @('-load-ac-slot', "$warmSlot=$file")
        $count++
        continue
      }
      Write-Host "::warning::The warm-up manifest of $warmSlot is main's, but reapi-trust-proxy cannot load it"
    } elseif ($verdict -eq 'rejected') {
      Write-Host "::warning::The warm-up manifest of $warmSlot is not signed by $signer; not loaded"
    } else {
      Write-Host "::warning::The warm-up manifest of $warmSlot could not be checked; not loading any more"
      Remove-Item -Force -ErrorAction SilentlyContinue $file
      break
    }
    Remove-Item -Force -ErrorAction SilentlyContinue $file
  }
  $result.Note = if ($corrupt) {
    "**corrupt**: the cache server sent a manifest that does not match its digest"
  } elseif ($count) {
    "$count verified (signed by $signer) for Helium $WarmKey"
  } else {
    "none for Helium $WarmKey"
  }
  $result
}

# The linker's ThinLTO cache that main's last build published for $Slot (README.md, "ThinLTO
# cache"), in <slot>.thinlto, verified as build-steps.yml's on main, moved to $Out for build.py to
# unpack. Whatever goes wrong, the build links without it. Returns its status (missing, reset,
# unreachable, corrupt (bytes that do not match their digest, which Assert-PullsUntampered fails
# the stage for), verified, unverified or unchecked), the SHA-256 of what it verified (build.py
# unpacks nothing else) and a note for the summary.
function Get-ThinltoArchive([string] $Slot, [string] $Out, [string[]] $Upstream) {
  $tslot = "$Slot.thinlto"
  $file = Join-Path $CacheDir 'thinlto.tar.zst'
  $result = [pscustomobject]@{ Status = ''; Note = ''; Sha256 = '' }
  New-Item -ItemType Directory -Force $CacheDir | Out-Null
  Remove-Item -Force -ErrorAction SilentlyContinue $Out, $file
  $tampered = @(Get-PullSecurityLines).Count
  try {
    Invoke-WithRetry 'Downloading the ThinLTO cache' -Attempts 2 {
      Invoke-CachePull (@('pull-file', '-slot', $tslot, '-out', $file, '-allow-missing', '-max-size', $ThinltoMaxSize,
          '-timeout', '20m') + $Upstream)
    }
  } catch {
    Remove-Item -Force -ErrorAction SilentlyContinue $file
    Write-Host "::warning::$_; linking without the ThinLTO cache"
    if (@(Get-PullSecurityLines).Count -gt $tampered) {
      $result.Status = 'corrupt'
      $result.Note = '**corrupt**: the cache server sent bytes that do not match their digest'
    } else {
      $result.Status = 'unreachable'
      $result.Note = 'not fetched: the cache server did not send it'
    }
    return $result
  }
  if (-not (Test-Path -LiteralPath $file)) {
    $result.Status = 'missing'
    $result.Note = "none in ``$tslot`` yet: a cold link"
    return $result
  }
  $head = [byte[]]::new($ThinltoResetMarker.Length)
  $stream = [IO.File]::OpenRead($file)
  try { $read = $stream.Read($head, 0, $head.Length) } finally { $stream.Dispose() }
  if ($read -eq $head.Length -and [Text.Encoding]::ASCII.GetString($head) -eq $ThinltoResetMarker -and
      (Get-Item -LiteralPath $file).Length -eq $head.Length) {
    Remove-Item -Force $file
    $result.Status = 'reset'
    $result.Note = 'reset by a ThinLTO cache check that found differences: a cold link'
    return $result
  }
  $signer = Get-CacheSigner $BuildSigner
  $verdict = Get-ManifestVerdict $file $signer
  if ($verdict -eq 'verified') {
    New-Item -ItemType Directory -Force (Split-Path -Parent $Out) | Out-Null
    $size = (Get-Item -LiteralPath $file).Length
    $result.Sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash.ToLowerInvariant()
    Move-Item -Force -LiteralPath $file -Destination $Out
    $result.Status = 'verified'
    $result.Note = "verified (signed by $signer): $([math]::Round($size / 1MB)) MiB from ``$tslot``"
  } elseif ($verdict -eq 'rejected') {
    Write-Host "::warning::The ThinLTO cache of $tslot is not signed by $signer; linking without it"
    $result.Status = 'unverified'
    $result.Note = "**unverified**: not signed by $signer; not loaded"
  } else {
    Write-Host "::warning::The ThinLTO cache of $tslot could not be checked; linking without it"
    $result.Status = 'unchecked'
    $result.Note = '**unchecked**: gh attestation verify could not reach GitHub or Sigstore; not loaded'
  }
  Remove-Item -Force -ErrorAction SilentlyContinue $file
  $result
}

# Fetches and verifies the slot's manifest, starts the proxy and waits until it serves. $Signer is
# the workflow that signs this slot's manifests (see Get-CacheSigner); $WarmKey, see
# Get-WarmManifests; with $ThinltoOut, the slot's ThinLTO cache goes there (Get-ThinltoArchive).
# Writes the step outputs `address` (for SISO_REAPI_ADDRESS), `mode` (read or write, as granted
# here), `thinlto` (Get-ThinltoArchive's status) and `base`: what the proxy started from, which
# decides whether its manifest may replace the server's (see Stop-ReapiProxy):
#   missing      the server has no manifest for the slot yet
#   loaded       the server's manifest, verified as main's and loaded
#   unverified   the server's manifest is not main's (no attestation, or one that does not hold
#                up), and is not loaded
#   unchecked    gh attestation verify could not tell (GitHub or Sigstore did not answer), so the
#                manifest is not loaded
#   unloadable   verified, but the proxy cannot load it (reapi-trust-proxy inspect fails)
#   unreachable  the server's manifest could not be fetched
# A pull that got bytes which do not match their digest fails the step instead (see
# Assert-PullsUntampered).
function Start-ReapiProxy([string] $Mode, [string] $Slot, [string] $Signer = $BuildSigner, [string] $WarmKey = '',
  [string] $ThinltoOut = '') {
  Register-CacheEndpointMasks
  if ($Mode -notin @('read', 'write')) { throw "unknown cache mode '$Mode'" }
  if (-not (Test-Path $CacheProxy)) { throw "reapi-trust-proxy is missing: $CacheProxy" }
  $expectedSha = if ($env:CACHE_PROXY_SHA256) { $env:CACHE_PROXY_SHA256.Trim().ToLowerInvariant() } else { '' }
  if ($expectedSha) {
    $actualSha = (Get-FileHash -Algorithm SHA256 -Path $CacheProxy).Hash.ToLowerInvariant()
    if ($actualSha -ne $expectedSha) {
      throw "SECURITY: reapi-trust-proxy SHA-256 mismatch (expected $expectedSha, got $actualSha)"
    }
  } elseif ($env:GITHUB_ACTIONS -eq 'true') {
    throw 'SECURITY: CACHE_PROXY_SHA256 is required in GitHub Actions'
  }
  # Only main's own builds on GitHub's runners write, whatever the caller asked for.
  if ($Mode -eq 'write' -and ($env:GITHUB_REF -ne 'refs/heads/main' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted')) {
    Write-Host "::warning::The cache is read-only here ($env:GITHUB_REF, $env:RUNNER_ENVIRONMENT runner): only main writes, on GitHub-hosted runners"
    $Mode = 'read'
  }

  New-Item -ItemType Directory -Force $CachePki | Out-Null
  Remove-Item -Force -ErrorAction SilentlyContinue $CacheControl, $CacheProcessFile, $CacheSummary, $CachePullLog,
    $CacheLoaded, $CacheSaved
  Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $CacheDir 'warm-*.zst'), (Join-Path $CacheDir $CacheLogFilter),
    (Join-Path $CacheDir 'serve-*.out')
  $pki = [ordered]@{
    'ca.crt'     = $env:ZELIUM_CACHE_CA_CERT
    'client.crt' = $env:ZELIUM_CACHE_CLIENT_CERT
    'client.key' = $env:ZELIUM_CACHE_CLIENT_KEY
  }
  foreach ($name in $pki.Keys) {
    if (-not $pki[$name]) { throw "the cache credentials have no $name" }
    [IO.File]::WriteAllText((Join-Path $CachePki $name), $pki[$name])
  }
  $upstream = Get-UpstreamArgs

  # The slot's manifest, if the server has one. A server that cannot be reached is a cold cache,
  # not a failed build: the proxy then misses every lookup and siso builds everything here.
  $base = 'missing'
  try {
    Invoke-WithRetry 'Downloading the cache manifest' -Attempts 3 {
      Invoke-CachePull (@('pull-manifest', '-slot', $Slot, '-out', $CacheLoaded, '-allow-missing') + $upstream)
    }
  } catch {
    # Nothing known of the server's manifest, so this stage's must not replace it.
    $base = 'unreachable'
    Remove-Item -Force -ErrorAction SilentlyContinue $CacheLoaded
    Assert-PullsUntampered
    Write-Host "::warning::$_; building without the cache's earlier results"
  }
  Assert-PullsUntampered

  # Only a manifest that this repository's main branch signed on a GitHub-hosted runner is
  # loaded; anything else starts the proxy with no action results at all (fail closed).
  $load = @()
  $manifestNote = if ($base -eq 'missing') { 'none on the server yet: a cold cache' } else { 'unreachable' }
  if (Test-Path $CacheLoaded) {
    $signer = Get-CacheSigner $Signer
    $verdict = Get-ManifestVerdict $CacheLoaded $signer
    if ($verdict -eq 'verified') {
      # Signed by main, but a proxy of another manifest format, say, cannot load it.
      & $CacheProxy inspect -in $CacheLoaded -expected-slot $Slot 2>&1 | ForEach-Object { "$_" } | Write-Host
      if ($LASTEXITCODE -eq 0) {
        $load = @('-load-ac', $CacheLoaded)
        $base = 'loaded'
        $manifestNote = "verified, signed by $signer"
      } else {
        $base = 'unloadable'
      }
    } elseif ($verdict -eq 'rejected') {
      # A stage that stores results replaces it, so that the cache heals.
      $base = 'unverified'
      $manifestNote = 'NOT verified, not loaded: this stage starts with no cached results'
      Write-Host "::warning::The cache manifest of $Slot failed gh attestation verify; building without its results"
      Add-CacheSummary @"
> [!WARNING]
> The remote cache's manifest for ``$Slot`` failed ``gh attestation verify`` (signer ``$signer``,
> source ref ``refs/heads/main``), so it was not loaded: this stage takes no action results from
> the cache.

"@
    } else {
      # It may well be main's: this stage's manifest must not replace it.
      $base = 'unchecked'
      $manifestNote = 'could not be verified, not loaded: this stage starts with no cached results'
      Write-Host "::warning::gh attestation verify could not check the cache manifest of $Slot; building without its results, and without replacing it"
      Add-CacheSummary @"
> [!WARNING]
> The remote cache's manifest for ``$Slot`` could not be checked (``gh attestation verify``
> failed without a verdict: GitHub's API or Sigstore did not answer), so it was not loaded, and
> this stage's manifest does not replace it.

"@
    }
    if ($base -ne 'loaded') { Remove-Item -Force -ErrorAction SilentlyContinue $CacheLoaded }
  }

  # Only when the slot's own manifest is known (see Stop-ReapiProxy): a stage whose manifest may
  # not replace the server's has nothing to gain from more hits it cannot publish either way.
  # Neither may fail the stage: without them it builds with fewer hits, or links cold.
  $warm = [pscustomobject]@{ Args = @(); Note = '' }
  if ($base -notin @('unreachable')) {
    try {
      $warm = Get-WarmManifests $Slot $WarmKey $upstream
    } catch {
      Write-Host "::warning::Could not load the warm-up manifests: $_"
      Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $CacheDir 'warm-*.zst')
      $warm = [pscustomobject]@{ Args = @(); Note = 'not loaded: an error (see the log)' }
    }
  }
  $thinlto = [pscustomobject]@{ Status = ''; Note = ''; Sha256 = '' }
  if ($ThinltoOut) {
    try {
      $thinlto = Get-ThinltoArchive $Slot $ThinltoOut $upstream
    } catch {
      Write-Host "::warning::Could not fetch the ThinLTO cache: $_; linking without it"
      Remove-Item -Force -ErrorAction SilentlyContinue $ThinltoOut
      $thinlto = [pscustomobject]@{ Status = 'failed'; Note = 'not loaded: an error (see the log)'; Sha256 = '' }
    }
  }
  # The warm-up manifests and the ThinLTO cache come from the same server.
  if (@(Get-PullSecurityLines)) {
    Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $CacheDir 'warm-*.zst')
    if ($ThinltoOut) { Remove-Item -Force -ErrorAction SilentlyContinue -LiteralPath $ThinltoOut }
    Assert-PullsUntampered
  }

  $serve = @('serve', '-listen', $CacheListen, '-expected-slot', $Slot,
    '-summary-out', $CacheSummary, '-control-file', $CacheControl) + $upstream
  if ($Mode -eq 'write') { $serve += @('-allow-write', '-save-ac', $CacheSaved) }
  $process = Start-ProxyProcess ($serve + $load + $warm.Args)
  if (-not $process -and $warm.Args) {
    # A proxy without -load-ac-slot, or a warm-up manifest it cannot hold: without them, then.
    Write-Host '::warning::reapi-trust-proxy did not start with the warm-up manifests; starting it without them'
    Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $CacheDir 'warm-*.zst')
    $warm.Note = 'not loaded: reapi-trust-proxy did not start with them'
    $warm.Args = @()
    $process = Start-ProxyProcess ($serve + $load)
  }
  if (-not $process -and $load) {
    # Out of memory while loading, say. The proxy starts without it, as a cold cache.
    Remove-Item -Force -ErrorAction SilentlyContinue $CacheLoaded
    $base = 'unloadable'
    $process = Start-ProxyProcess $serve
  }
  if (-not $process) {
    throw 'reapi-trust-proxy exited before it served'
  }
  if ($base -eq 'unloadable') {
    $manifestNote = 'verified, but reapi-trust-proxy cannot load it: this stage starts with no cached results'
    Write-Host "::warning::The cache manifest of $Slot is main's, but reapi-trust-proxy cannot load it; building without its results, and without replacing it"
    Add-CacheSummary @"
> [!WARNING]
> The remote cache's manifest for ``$Slot`` is signed by main, but reapi-trust-proxy cannot load
> it, so this stage takes no action results from the cache, and its manifest does not replace it.

"@
  }
  # The proxy read the credentials when it started; nothing needs them on disk any more.
  Remove-CacheCredentials
  # Handed over: Assert-ProxyServing counts from here.
  Save-ProxyProcess $process

  Write-Host "reapi-trust-proxy $($process.Id) serves $Slot on $CacheListen ($Mode); manifest: $manifestNote"
  if ($warm.Note) {
    Write-Host "Warm-up manifests: $($warm.Note)"
    Add-CacheSummary "Remote cache warm-up manifests: $($warm.Note)`n"
  }
  if ($thinlto.Note) {
    Write-Host "ThinLTO cache: $($thinlto.Note)"
    Add-CacheSummary "ThinLTO cache: $($thinlto.Note)`n"
  }
  "thinlto=$($thinlto.Status)" >> $env:GITHUB_OUTPUT
  "thinlto-sha256=$($thinlto.Sha256)" >> $env:GITHUB_OUTPUT
  "address=$CacheListen" >> $env:GITHUB_OUTPUT
  "mode=$Mode" >> $env:GITHUB_OUTPUT
  "base=$base" >> $env:GITHUB_OUTPUT
}

# Stops the proxy, which saves the manifest (in write mode) and its summary, and fails when the
# cache server sent a blob that did not match its digest. Writes the step outputs
# `manifest-ready` (ac.new.zst is there to be signed and replace the server's), `writes` and
# `mismatches`. $Base is Start-ReapiProxy's `base`.
function Stop-ReapiProxy([string] $Mode, [string] $Base) {
  $stats = $null
  $saved = $false
  if (Test-Path $CacheControl) {
    $output = @(& $CacheProxy stop -control-file $CacheControl 2>&1 | ForEach-Object { "$_" })
    $saved = $LASTEXITCODE -eq 0
    $output | Write-Host
    $line = $output | Where-Object { $_.StartsWith('stats: ') } | Select-Object -Last 1
    if ($line) { $stats = $line.Substring(7) | ConvertFrom-Json }
  } else {
    Write-Host '::warning::reapi-trust-proxy is not running (it has no control file); it saved nothing'
  }
  # stop returns once the proxy has saved its manifest and summary, and it exits right after. One
  # that does not (it hangs, or stop could not reach it) is killed: nothing of it outlives the stage.
  $process = Get-ProxyProcess
  if ($process -and -not $process.WaitForExit(60000)) {
    Write-Host "::warning::reapi-trust-proxy $($process.Id) is still running; killing it"
    Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
  }
  # A proxy that died still logged what it saw: the one that served, never one started before it.
  $log = Get-ProxyLog
  if (-not $stats -and $log -and (Test-Path -LiteralPath $log)) {
    $saved = $false
    $line = Select-String -LiteralPath $log -Pattern 'final stats: (\{.*\})' | Select-Object -Last 1
    if ($line) { $stats = $line.Matches[0].Groups[1].Value | ConvertFrom-Json }
  }
  Show-ProxyLog
  if (Test-Path $CacheSummary) { Add-CacheSummary (Get-Content -Raw $CacheSummary) }

  $mismatches = $stats.cas_mismatch_count
  if ($mismatches -isnot [long] -and $mismatches -isnot [int]) { $mismatches = -1 }
  $writes = if ($stats) { [long]$stats.ac_writes } else { 0 }
  # Every start's log and the pulls', which the proxy's count does not cover.
  $security = @(Get-CacheSecurityLines)
  "writes=$writes" >> $env:GITHUB_OUTPUT
  "mismatches=$mismatches" >> $env:GITHUB_OUTPUT

  if ($mismatches -gt 0 -or $security.Count -gt 0) {
    foreach ($line in $security) { Write-Host "::error::$line" }
    Write-Host "::error::SECURITY: CAS SHA-256 mismatch detected: the cache server sent blobs that did not match their digests ($mismatches, $($security.Count) logged). siso built those steps itself, but this stage's manifest is neither signed nor published. Check the cache server."
    Add-CacheSummary @"
> [!CAUTION]
> **SECURITY: CAS SHA-256 mismatch detected.** The cache server sent blobs that did not match
> their digests. They were rejected and built locally, and this stage's manifest is neither
> signed nor published. The cache server is corrupt or has been tampered with.

"@
    exit 1
  }
  if ($mismatches -lt 0) {
    throw 'The cache proxy did not report a valid CAS mismatch count'
  }
  $ready = $Mode -eq 'write' -and $saved -and (Test-Path $CacheSaved)
  if ($Mode -eq 'write' -and -not $ready) {
    Write-Host "::warning::reapi-trust-proxy saved no manifest; this stage's results are not published"
  } elseif ($ready -and $Base -notin @('loaded', 'missing', 'unverified')) {
    # unreachable, unchecked or unloadable: the server's manifest may be main's, and this one,
    # which holds this stage's results alone, would drop everything it has.
    Write-Host "::warning::The cache manifest could not be fetched, checked or loaded at the start ($Base); this stage's results are not published"
    $ready = $false
  } elseif ($ready -and $writes -le 0) {
    # Nothing new to sign: the server's manifest already holds all of it. Nor does an empty one
    # replace a manifest that failed verification: only a stage that stored results does.
    Write-Host "This stage stored no new results, so its manifest is not published"
    $ready = $false
  }
  "manifest-ready=$("$ready".ToLower())" >> $env:GITHUB_OUTPUT
  Write-Host "Remote cache: $writes results stored, $mismatches digest mismatches, manifest to sign: $ready"
}
