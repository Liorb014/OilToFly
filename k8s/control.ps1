<#
OilToFly control: watches the game's pods in Docker Desktop's Kubernetes, shows what crashed and why, and lets you
restart, roll back or fix things from this computer or your phone. Auto mode fixes common problems by itself.

  powershell -ExecutionPolicy Bypass -File k8s\control.ps1                this computer and your phone at home
  powershell -ExecutionPolicy Bypass -File k8s\control.ps1 -LocalOnly     this computer only
  powershell -ExecutionPolicy Bypass -File k8s\control.ps1 -NewPassword   a new phone password (signs every phone out)

It needs Python 3.9 or newer (nothing to install with pip) and kubectl, which comes with Docker Desktop.
Keep the window open: closing it stops the control app. DEPLOY.md, "Control app", says more.
#>
param(
  [switch]$LocalOnly,    # only this computer can open it, not your phone
  [switch]$NewPassword,  # make a new phone password; every phone has to sign in again
  [switch]$NoBrowser,    # don't open the page on start
  [int]$Port = 8090
)
# Not "Stop": Windows PowerShell 5.1 would treat a program's messages on stderr as failures. Exit codes are checked instead.
$ErrorActionPreference = "Continue"
$app = Join-Path $PSScriptRoot "control\control.py"

# Python 3.9 or newer: the project's .venv if there is one, else the py launcher or python on PATH. The "python" that
# only points to the Microsoft Store (when Python isn't installed) fails the check below and is skipped.
$tries = @()
$venv = Join-Path (Split-Path $PSScriptRoot) ".venv\Scripts\python.exe"
if (Test-Path $venv) { $tries += , @($venv) }
$tries += , @("py", "-3")
$tries += , @("python")
$tries += , @("python3")
$python = $null
foreach ($try in $tries) {
  if (-not (Get-Command $try[0] -ErrorAction SilentlyContinue)) { continue }
  $rest = @($try | Select-Object -Skip 1)
  $answer = & $try[0] @rest -c "import sys; print(sys.version_info >= (3, 9))" 2>$null
  if ($LASTEXITCODE -eq 0 -and "$answer".Trim() -eq "True") { $python = $try; break }
}
if (-not $python) {
  Write-Host "OilToFly control needs Python 3.9 or newer: get it from https://www.python.org/downloads/ (tick" `
    "'Add python.exe to PATH' while installing), then run this again." -ForegroundColor Red
  exit 1
}
if (-not (Get-Command kubectl -ErrorAction SilentlyContinue)) {
  Write-Host "kubectl wasn't found. It comes with Docker Desktop: install it and switch on Kubernetes" `
    "(Settings > Kubernetes). The control app starts anyway and shows what's missing." -ForegroundColor Yellow
}

$arguments = @($app, "--port", "$Port")
if ($LocalOnly) { $arguments += "--local-only" }
if ($NewPassword) { $arguments += "--new-password" }
if ($NoBrowser) { $arguments += "--no-browser" }
$exe = $python[0]
$rest = @($python | Select-Object -Skip 1)
& $exe @rest @arguments
exit $LASTEXITCODE
