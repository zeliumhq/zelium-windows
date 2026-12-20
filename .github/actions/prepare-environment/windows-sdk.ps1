# One attempt at a step of installing the Windows SDK 10.0.28000.0; prepare-environment runs it
# through zelium_ci's retry.
#   download   the installer, only a whole one that Microsoft signed (1.4 MB, a WiX bundle)
#   install    the SDK, which the installer downloads from the same CDN; another attempt after a
#              failure picks up what the last one left
param(
  [Parameter(Mandatory)] [ValidateSet('download', 'install')] [string] $Step
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'  # the progress bar slows Invoke-WebRequest down
$header = "${env:ProgramFiles(x86)}\Windows Kits\10\Include\10.0.28000.0\um\Windows.h"
$setup = "$env:RUNNER_TEMP\winsdksetup.exe"
$log = "$env:RUNNER_TEMP\winsdksetup.log"

if ($Step -eq 'download') {
  # Microsoft's CDN has answered with a truncated file or an error page, which Start-Process then
  # refuses as "not a valid application".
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

$installer = Start-Process $setup -ArgumentList '/quiet', '/norestart', '/features', '+', '/log', $log -Wait -PassThru
$code = $installer.ExitCode
if ($code -in @(0, 3010) -and (Test-Path $header)) { exit 0 }
if (Test-Path $log) { Get-Content $log -Tail 25 | Write-Host }
if ($code -in @(0, 3010)) { throw "the installer exited with $code, but $header is missing" }
throw "the installer exited with $code"
