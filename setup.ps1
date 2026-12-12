$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
py -m venv .venv
if ($LASTEXITCODE) { throw "Install Python 3.11+ with the Windows launcher." }
$python = ".\.venv\Scripts\python.exe"
& $python -m pip install -r requirements.txt
if ($LASTEXITCODE) { throw "Dependency install failed." }
& $python -m unittest
if ($LASTEXITCODE) { throw "Offline tests failed." }
Write-Host "Offline checks passed. Run .\start.cmd models, .\start.cmd phone, then .\start.cmd run"

