# Dot-sourced by the composite actions' steps that use the network:
#   . (Join-Path $env:GITHUB_ACTION_PATH '..\retry.ps1')

# Runs $Action until it succeeds, $Attempts times at most. It fails by throwing or by leaving a
# non-zero $LASTEXITCODE (a native command's). The wait after the first failure is $DelaySeconds,
# and doubles after each one after it.
function Invoke-WithRetry {
  param(
    [Parameter(Mandatory, Position = 0)] [string] $What,
    [Parameter(Mandatory, Position = 1)] [scriptblock] $Action,
    [int] $Attempts = 4,
    [int] $DelaySeconds = 15
  )
  for ($attempt = 1; ; $attempt++) {
    $global:LASTEXITCODE = 0
    try {
      & $Action
      if (-not $global:LASTEXITCODE) { return }
      $failure = "exit code $global:LASTEXITCODE"
    } catch {
      $failure = "$_".TrimEnd('.')
    }
    if ($attempt -ge $Attempts) {
      throw "$What failed $Attempts times; the last time: $failure"
    }
    $wait = $DelaySeconds * [math]::Pow(2, $attempt - 1)
    Write-Host "::warning::$What failed (attempt $attempt of $Attempts): $failure. Trying again in $wait seconds"
    Start-Sleep -Seconds $wait
  }
}
