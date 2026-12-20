# The Windows SDK 10.0.28000.0 that helium-windows builds with, installed in the background while
# the job does other things: prepare-environment starts it, and the stage action (and any job that
# builds) waits for it right before the build.
#   download  one attempt at the installer, only a whole one that Microsoft signed (1.4 MB, a WiX
#             bundle)
#   install   one attempt at installing the features the build uses (FEATURES, with -Arm64 those
#             of an arm64 build, with -Full all of them), which the installer downloads from the
#             same CDN; another attempt after a failure picks up what the last one left
#   start     starts `run` in the background, unless the SDK is there already
#   run       download and install, each through zelium_ci's retry, then writes the exit status
#   wait      waits for `run`, shows its log and checks the files the build needs; installs what
#             an arm64 build needs besides (-Arm64), and falls back to all features when a file is
#             missing
param(
  [Parameter(Mandatory)] [ValidateSet('download', 'install', 'start', 'run', 'wait')] [string] $Step,
  [switch] $Arm64,
  [switch] $Full,
  [int] $TimeoutMinutes = 90
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'  # the progress bar slows Invoke-WebRequest down
$version = '10.0.28000.0'
$kits = "${env:ProgramFiles(x86)}\Windows Kits\10"
$setup = "$env:RUNNER_TEMP\winsdksetup.exe"
$log = "$env:RUNNER_TEMP\winsdksetup.log"
$state = Join-Path $env:RUNNER_TEMP 'zelium-windows-sdk'
$status = Join-Path $state 'status'
$output = Join-Path $state 'run.log'

# Only the features the build uses, not all of the SDK: signtool, the UWP headers and metadata
# the build includes, the desktop headers and libraries for x86 and x64, and the debuggers
# (dbghelp.dll, which the build copies next to the binaries).
$FEATURES = @(
  'OptionId.SigningTools'
  'OptionId.UWPManaged'
  'OptionId.UWPCPP'
  'OptionId.DesktopCPPx86'
  'OptionId.DesktopCPPx64'
  'OptionId.WindowsDesktopDebuggers'
)
$ARM64_FEATURES = @('OptionId.DesktopCPParm64')

# What the build needs of them: checked once the installer is done.
$REQUIRED = @(
  "Include\$version\um\Windows.h"
  'Debuggers\x64\dbghelp.dll'
  "bin\$version\x64\rc.exe"
  "Lib\$version\ucrt\x64\ucrt.lib"
)
$ARM64_REQUIRED = @(
  "Lib\$version\ucrt\arm64\ucrt.lib"
  "Lib\$version\um\arm64\kernel32.lib"
  'Debuggers\arm64\dbghelp.dll'
)

function Get-Missing([string[]] $files) {
  @($files | Where-Object { -not (Test-Path -LiteralPath (Join-Path $kits $_)) })
}

function Invoke-Retried([string] $what, [string[]] $arguments, [string[]] $retry = @()) {
  $ci = Join-Path $env:ZELIUM_CI 'zelium_ci'
  python $ci retry @retry --what $what '--' pwsh -NoProfile -NonInteractive -File $PSCommandPath @arguments
  if ($LASTEXITCODE) { throw "${what}: $LASTEXITCODE" }
}

function Install-Retried([string[]] $arguments) {
  if (-not (Test-Path -LiteralPath $setup)) {
    Invoke-Retried 'Downloading the Windows SDK installer' @('download')
  }
  Invoke-Retried 'Installing the Windows SDK' (@('install') + $arguments) @('--attempts', '3', '--delay', '30')
}

switch ($Step) {
  'download' {
    # Microsoft's CDN has answered with a truncated file or an error page, which Start-Process
    # then refuses as "not a valid application".
    Remove-Item $setup -Force -ErrorAction SilentlyContinue
    Invoke-WebRequest 'https://go.microsoft.com/fwlink/?linkid=2370315' -OutFile $setup -TimeoutSec 300
    $size = (Get-Item $setup).Length
    if ($size -lt 100KB) { throw "got $size bytes, not an installer" }
    $magic = -join [char[]](Get-Content $setup -AsByteStream -TotalCount 2)
    if ($magic -cne 'MZ') { throw 'got something other than a Windows executable' }
    $signature = Get-AuthenticodeSignature $setup
    if ($signature.Status -ne 'Valid') {
      throw "its signature is $($signature.Status): $($signature.StatusMessage)"
    }
    $signer = $signature.SignerCertificate.Subject
    if ($signer -notmatch '(^|, )O=Microsoft Corporation(,|$)') { throw "signed by $signer" }
    Write-Host "winsdksetup.exe: $size bytes, signed by $signer"
    exit 0
  }

  'install' {
    $features = if ($Full) { @('+') } elseif ($Arm64) { $ARM64_FEATURES } else { $FEATURES }
    $required = if ($Arm64) { $ARM64_REQUIRED } else { $REQUIRED }
    $arguments = @('/quiet', '/norestart', '/features') + $features + @('/log', $log)
    Write-Host "Installing the Windows SDK $version`: $($features -join ' ')"
    $installer = Start-Process $setup -ArgumentList $arguments -Wait -PassThru
    $code = $installer.ExitCode
    $missing = Get-Missing $required
    if ($code -in @(0, 3010) -and -not $missing) { exit 0 }
    if (Test-Path $log) { Get-Content $log -Tail 25 | Write-Host }
    if ($code -in @(0, 3010)) { throw "the installer exited with $code, but $($missing -join ', ') is missing" }
    throw "the installer exited with $code"
  }

  'start' {
    Remove-Item -Recurse -Force $state -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force $state | Out-Null
    if (-not (Get-Missing $REQUIRED)) {
      Write-Host "The Windows SDK $version is installed"
      Set-Content -LiteralPath $status -Value 0 -NoNewline
      exit 0
    }
    $process = Start-Process pwsh -PassThru -WindowStyle Hidden `
      -ArgumentList @('-NoProfile', '-NonInteractive', '-File', "`"$PSCommandPath`"", 'run') `
      -RedirectStandardOutput $output -RedirectStandardError "$output.err"
    Set-Content -LiteralPath (Join-Path $state 'pid') -Value $process.Id -NoNewline
    Write-Host "Installing the Windows SDK $version in the background (process $($process.Id), log $output)"
    exit 0
  }

  'run' {
    $code = 0
    try {
      Invoke-Retried 'Downloading the Windows SDK installer' @('download')
      Install-Retried @()
    } catch {
      Write-Host "::warning::$_"
      $code = 1
    }
    # Whole or not at all, for wait.
    Set-Content -LiteralPath "$status.new" -Value $code -NoNewline
    Move-Item -Force -LiteralPath "$status.new" -Destination $status
    exit $code
  }

  'wait' {
    if (-not (Test-Path -LiteralPath $state)) {
      # Nothing started it (a job without prepare-environment): install it now.
      Install-Retried @()
    } else {
      $started = Get-Date
      $deadline = $started.AddMinutes($TimeoutMinutes)
      $pidFile = Join-Path $state 'pid'
      $background = if (Test-Path -LiteralPath $pidFile) { [int](Get-Content -LiteralPath $pidFile -Raw) } else { 0 }
      $code = $null
      while ($null -eq $code) {
        if (Test-Path -LiteralPath $status) {
          $code = (Get-Content -LiteralPath $status -Raw).Trim()
        } elseif ($background -and -not (Get-Process -Id $background -ErrorAction SilentlyContinue)) {
          # Once more: the status may have landed as the process ended.
          if (Test-Path -LiteralPath $status) { continue }
          $code = 'stopped'
        } elseif ((Get-Date) -gt $deadline) {
          $code = 'timeout'
        } else {
          Start-Sleep -Seconds 5
        }
      }
      foreach ($file in $output, "$output.err") {
        if (Test-Path -LiteralPath $file) { Get-Content -LiteralPath $file | Write-Host }
      }
      Write-Host ('Waited {0:N1} minutes for the Windows SDK: {1}' -f ((Get-Date) - $started).TotalMinutes, $code)
      if ($code -eq 'stopped') {
        Write-Host '::warning::The background install of the Windows SDK stopped without a result; installing it now'
        Install-Retried @()
      } elseif ($code -ne '0') {
        throw "The Windows SDK did not install: $code"
      }
    }
    $missing = Get-Missing $REQUIRED
    if ($missing) {
      Write-Host "::warning::The Windows SDK lacks $($missing -join ', '); installing all of its features"
      Install-Retried @('-Full')
    }
    if ($Arm64 -and (Get-Missing $ARM64_REQUIRED)) {
      try {
        Install-Retried @('-Arm64')
      } catch {
        Write-Host "::warning::$_; installing all of the Windows SDK's features"
        Install-Retried @('-Full', '-Arm64')
      }
    }
    $missing = Get-Missing ($REQUIRED + $(if ($Arm64) { $ARM64_REQUIRED } else { @() }))
    if ($missing) { throw "The Windows SDK $version lacks $($missing -join ', ')" }
    Write-Host "The Windows SDK $version is ready"
    exit 0
  }
}
