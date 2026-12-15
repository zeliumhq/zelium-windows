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
$CacheLog = Join-Path $CacheDir 'serve.log'
# Which process the proxy is, for the steps after the one that starts it (see Get-ProxyProcess).
$CacheProcessFile = Join-Path $CacheDir 'proxy.process.json'
# The verified manifest the proxy loads, and the one it saves at the end.
$CacheLoaded = Join-Path $CacheDir 'ac.zst'
$CacheSaved = Join-Path $CacheDir 'ac.new.zst'

function Get-CacheSigner {
  # The job that signs a manifest runs in the reusable build-steps.yml, which is therefore the
  # signer workflow (main.yml is only its caller), and only main's are trusted.
  "$env:GITHUB_REPOSITORY/.github/workflows/build-steps.yml@refs/heads/main"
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
  if (Test-Path $CacheLog) {
    Write-Host '::group::reapi-trust-proxy log'
    Get-Content $CacheLog -Tail $Lines | Write-Host
    Write-Host '::endgroup::'
  }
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

# Records which process the proxy is, and when it started serving (see Assert-ProxyServing).
function Save-ProxyProcess([System.Diagnostics.Process] $Process) {
  [ordered]@{
    pid     = $Process.Id
    started = $Process.StartTime.ToUniversalTime().Ticks
    saved   = [DateTime]::UtcNow.Ticks
  } | ConvertTo-Json -Compress | Set-Content -LiteralPath $CacheProcessFile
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
  $out = Join-Path $CacheDir 'serve.out'
  if ($IsWindows) {
    # Not Start-Process, which passes the proxy this shell's stdout and stderr, so that the runner
    # kills it when this step ends (see detached-process.cs). Started this way, it outlives the
    # step, inherits no handle but its own three, and attaches to no console: the Ctrl+Break that
    # stops siso at the deadline never reaches it.
    Initialize-DetachedProcess
    $process = [ZeliumDetachedProcess]::Start($CacheProxy, (ConvertTo-CommandLine (@($CacheProxy) + $Arguments)),
      $CacheDir, [string[]](Get-ProxyEnvironment), $out, $CacheLog)
  } else {
    # For a try of these scripts elsewhere; the stage itself runs on Windows.
    $saved = @{}
    foreach ($name in @([Environment]::GetEnvironmentVariables().Keys | Where-Object { Test-ProxySecretName $_ })) {
      $saved[$name] = [Environment]::GetEnvironmentVariable($name)
      [Environment]::SetEnvironmentVariable($name, $null)
    }
    try {
      $process = Start-Process -FilePath $CacheProxy -ArgumentList (ConvertTo-CommandLine $Arguments) `
        -RedirectStandardOutput $out -RedirectStandardError $CacheLog -PassThru
    } finally {
      foreach ($name in $saved.Keys) { [Environment]::SetEnvironmentVariable($name, $saved[$name]) }
    }
    $null = $process.Handle  # keeps the exit code readable
  }
  Save-ProxyProcess $process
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

# Fetches and verifies the slot's manifest, starts the proxy and waits until it serves. Writes the
# step outputs `address` (for SISO_REAPI_ADDRESS), `mode` (read or write, as granted here) and
# `base`: what the proxy started from, which decides whether its manifest may replace the server's
# (see Stop-ReapiProxy):
#   missing      the server has no manifest for the slot yet
#   loaded       the server's manifest, verified as main's and loaded
#   unverified   the server's manifest is not main's (no attestation, or one that does not hold
#                up), and is not loaded
#   unchecked    gh attestation verify could not tell (GitHub or Sigstore did not answer), so the
#                manifest is not loaded
#   unloadable   verified, but the proxy cannot load it (reapi-trust-proxy inspect fails)
#   unreachable  the server's manifest could not be fetched
function Start-ReapiProxy([string] $Mode, [string] $Slot) {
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
  Remove-Item -Force -ErrorAction SilentlyContinue $CacheControl, $CacheSummary, $CacheLog, $CacheLoaded, $CacheSaved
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
      & $CacheProxy pull-manifest -slot $Slot -out $CacheLoaded -allow-missing @upstream
    }
  } catch {
    # Nothing known of the server's manifest, so this stage's must not replace it.
    $base = 'unreachable'
    Write-Host "::warning::$_; building without the cache's earlier results"
    Remove-Item -Force -ErrorAction SilentlyContinue $CacheLoaded
  }

  # Only a manifest that this repository's main branch signed on a GitHub-hosted runner is
  # loaded; anything else starts the proxy with no action results at all (fail closed).
  $load = @()
  $manifestNote = if ($base -eq 'missing') { 'none on the server yet: a cold cache' } else { 'unreachable' }
  if (Test-Path $CacheLoaded) {
    $signer = Get-CacheSigner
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

  $serve = @('serve', '-listen', $CacheListen, '-expected-slot', $Slot,
    '-summary-out', $CacheSummary, '-control-file', $CacheControl) + $upstream
  if ($Mode -eq 'write') { $serve += @('-allow-write', '-save-ac', $CacheSaved) }
  $process = Start-ProxyProcess ($serve + $load)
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
  "address=$CacheListen" >> $env:GITHUB_OUTPUT
  "mode=$Mode" >> $env:GITHUB_OUTPUT
  "base=$base" >> $env:GITHUB_OUTPUT
}

# Stops the proxy, which saves the manifest (in write mode) and its summary, and fails when the
# cache server sent a blob that did not match its digest. Writes the step outputs
# `manifest-ready` (ac.new.zst is there to be signed and replace the server's), `progress` (this
# stage stored results in it, so the next stage can start from the cache instead of this tree),
# `writes` and `mismatches`. $Base is Start-ReapiProxy's `base`.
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
  # A proxy that died still logged what it saw.
  if (-not $stats -and (Test-Path $CacheLog)) {
    $line = Select-String -LiteralPath $CacheLog -Pattern 'final stats: (\{.*\})' | Select-Object -Last 1
    if ($line) { $stats = $line.Matches[0].Groups[1].Value | ConvertFrom-Json }
  }
  Show-ProxyLog
  if (Test-Path $CacheSummary) { Add-CacheSummary (Get-Content -Raw $CacheSummary) }

  $mismatches = if ($stats) { [long]$stats.cas_mismatch_count } else { -1 }
  $writes = if ($stats) { [long]$stats.ac_writes } else { 0 }
  $security = @(if (Test-Path $CacheLog) { Select-String -LiteralPath $CacheLog -SimpleMatch 'SECURITY:' })
  "writes=$writes" >> $env:GITHUB_OUTPUT
  "mismatches=$mismatches" >> $env:GITHUB_OUTPUT

  if ($mismatches -gt 0 -or $security.Count -gt 0) {
    foreach ($match in $security) { Write-Host "::error::$($match.Line)" }
    Write-Host "::error::SECURITY: CAS SHA-256 mismatch detected: the cache server sent blobs that did not match their digests ($mismatches, $($security.Count) logged). siso built those steps itself, but this stage's manifest is neither signed nor published. Check the cache server."
    Add-CacheSummary @"
> [!CAUTION]
> **SECURITY: CAS SHA-256 mismatch detected.** The cache server sent blobs that did not match
> their digests. They were rejected and built locally, and this stage's manifest is neither
> signed nor published. The cache server is corrupt or has been tampered with.

"@
    exit 1
  }
  if (-not $stats) {
    Write-Host "::warning::reapi-trust-proxy reported no stats; this stage's manifest is not published"
  }
  $ready = $Mode -eq 'write' -and $saved -and $null -ne $stats -and (Test-Path $CacheSaved)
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
  "progress=$("$($ready -and $writes -gt 0)".ToLower())" >> $env:GITHUB_OUTPUT
  Write-Host "Remote cache: $writes results stored, $mismatches digest mismatches, manifest to sign: $ready"
}
