# One attempt at installing the Azure signing client into the working directory; the package
# action runs it through zelium_ci's retry. nuget may take what a failed attempt left for an
# installed package, so each attempt starts without it.
$ErrorActionPreference = 'Stop'
$dlib = Join-Path $PWD 'Microsoft.ArtifactSigning.Client\bin\x64\Azure.CodeSigning.Dlib.dll'
Remove-Item -Recurse -Force Microsoft.ArtifactSigning.Client -ErrorAction SilentlyContinue
nuget install Microsoft.ArtifactSigning.Client -Version 1.0.128 -ExcludeVersion -NonInteractive
if ($LASTEXITCODE) { exit $LASTEXITCODE }
if (-not (Test-Path $dlib)) { throw "nuget left no $dlib" }
