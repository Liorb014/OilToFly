<#
Deploys this folder's code to the Kubernetes in Docker Desktop, or updates it.
  powershell -ExecutionPolicy Bypass -File k8s\up.ps1
It builds the image, makes the database password the first time, and rolls the new version out one pod at a time.
If the new version doesn't start, it shows why, puts the previous version back, and exits with an error.
#>
# Not "Stop": Windows PowerShell 5.1 would treat kubectl's normal messages on stderr as failures. Exit codes are checked instead.
$ErrorActionPreference = "Continue"
$root = Split-Path $PSScriptRoot
$kube = @("--context", "docker-desktop", "-n", "oiltofly")

function Invoke-Kube { & kubectl @kube @args; if ($LASTEXITCODE -ne 0) { throw "kubectl $args failed" } }

& kubectl config get-contexts docker-desktop *> $null
if ($LASTEXITCODE -ne 0) {
  Write-Host "Kubernetes isn't on in Docker Desktop: Settings > Kubernetes > Enable Kubernetes, then run this again." -ForegroundColor Red
  exit 1
}

# A new tag for every build, so Kubernetes always sees the update.
$tag = (& git -C $root rev-parse --short HEAD)
if (& git -C $root status --porcelain) { $tag += "-" + (Get-Date -Format "MMdd-HHmmss") }
Write-Host "Building image oiltofly:$tag ..." -ForegroundColor Cyan
& docker build -q -t "oiltofly:$tag" $root
if ($LASTEXITCODE -ne 0) { throw "docker build failed" }

& kubectl --context docker-desktop apply -f (Join-Path $PSScriptRoot "namespace.yaml") | Out-Null
& kubectl @kube get secret oiltofly-db *> $null
if ($LASTEXITCODE -ne 0) {
  $bytes = New-Object byte[] 24
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  $password = -join ($bytes | ForEach-Object { $_.ToString("x2") })
  Invoke-Kube create secret generic oiltofly-db "--from-literal=password=$password" | Out-Null
  Write-Host "Made a new database password (kept only inside Kubernetes)." -ForegroundColor Cyan
}

# Apply the files with the new image already in them, so there is exactly one rollout.
$files = (& kubectl kustomize $PSScriptRoot) -join "`n"
if ($LASTEXITCODE -ne 0) { throw "the files in k8s are not valid" }
$files.Replace("image: oiltofly:local", "image: oiltofly:$tag") | & kubectl @kube apply -f - | Out-Null
if ($LASTEXITCODE -ne 0) { throw "kubectl apply failed" }
Write-Host "Rolling out (one pod at a time)..." -ForegroundColor Cyan
& kubectl @kube rollout status deployment/oiltofly --timeout=150s
if ($LASTEXITCODE -ne 0) {
  Write-Host "`nThe new version did not start. Its pods:" -ForegroundColor Red
  & kubectl @kube get pods -l app=oiltofly
  $bad = & kubectl @kube get pods -l app=oiltofly --sort-by=.metadata.creationTimestamp -o name | Select-Object -Last 1
  Write-Host "`nLast lines it printed before crashing ($bad):" -ForegroundColor Red
  & kubectl @kube logs $bad --previous --tail=25 2>$null
  if ($LASTEXITCODE -ne 0) { & kubectl @kube logs $bad --tail=25 }
  & kubectl @kube rollout undo deployment/oiltofly 2>$null | Out-Null
  if ($LASTEXITCODE -eq 0) { Write-Host "`nPut the previous version back; it kept serving players the whole time." -ForegroundColor Yellow }
  exit 1
}
Write-Host "`nOilToFly is running: http://localhost:8080" -ForegroundColor Green
Write-Host "Watch the pods:     powershell -ExecutionPolicy Bypass -File k8s\watch.ps1"
