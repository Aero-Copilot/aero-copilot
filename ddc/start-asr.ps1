#requires -Version 5.1
param([switch]$Install)
$ErrorActionPreference = 'Stop'
$base = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path $env:USERPROFILE '.cache' }
$venv = if ($env:AERO_VENV) { $env:AERO_VENV } else { Join-Path $base 'AeroCopilot\venv' }
$python = Join-Path $venv 'Scripts/python.exe'
if ($Install) {
    if (!(Test-Path $python -PathType Leaf)) {
        & py -3.12 -m venv $venv
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    & $python -m pip install --disable-pip-version-check -r (Join-Path $PSScriptRoot 'requirements-asr.txt')
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $python (Join-Path $PSScriptRoot 'asr_app.py') --prepare
    exit $LASTEXITCODE
}
if (!(Test-Path $python -PathType Leaf)) {
    throw 'Run .\start-asr.ps1 -Install first.'
}
& $python (Join-Path $PSScriptRoot 'asr_app.py')
exit $LASTEXITCODE
