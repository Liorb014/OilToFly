<#
Keeps an eye on OilToFly in Docker Desktop's Kubernetes. Refreshes every few seconds and beeps when
something goes wrong: a pod restarts or crashes, a pod isn't ready, or the game stops answering.
  powershell -ExecutionPolicy Bypass -File k8s\watch.ps1            (Ctrl+C to stop)
  powershell -ExecutionPolicy Bypass -File k8s\watch.ps1 -Once      (one check; exit code 1 if something is wrong)
#>
param([int]$Every = 5, [switch]$Once)
$kube = @("--context", "docker-desktop", "-n", "oiltofly")
$seen = @{}   # restarts per pod at the last check, to beep only on new trouble

function Get-Age($from) {
  $s = [int]((Get-Date).ToUniversalTime() - [datetime]::Parse($from).ToUniversalTime()).TotalSeconds
  if ($s -lt 120) { "${s}s" } elseif ($s -lt 7200) { "$([int]($s / 60))m" } else { "$([int]($s / 3600))h" }
}

while ($true) {
  $problems = @()
  $lines = @()
  $json = & kubectl @kube get pods -o json 2>$null
  if ($LASTEXITCODE -ne 0) {
    $problems += "Can't reach Kubernetes. Is Docker Desktop running with Kubernetes on?"
  } else {
    foreach ($pod in ($json | ConvertFrom-Json).items) {
      $c = @($pod.status.containerStatuses)[0]
      $name = $pod.metadata.name
      $restarts = if ($c) { [int]$c.restartCount } else { 0 }
      $state = if ($c.state.waiting) { $c.state.waiting.reason } elseif ($c.state.terminated) { $c.state.terminated.reason } else { $pod.status.phase }
      $ready = [bool]($c -and $c.ready)
      $last = ""
      if ($c.lastState.terminated) {
        $t = $c.lastState.terminated
        $last = "last crash: $($t.reason), exit $($t.exitCode), $(Get-Age $t.finishedAt) ago"
      }
      $color = if (-not $ready) { "Red" } elseif ($restarts -gt 0) { "Yellow" } else { "Green" }
      $lines += ,@(("{0,-32} {1,-18} {2,-6} {3,-9} {4,-5} {5}" -f $name, $state, $(if ($ready) { "yes" } else { "NO" }), $restarts, (Get-Age $pod.metadata.creationTimestamp), $last), $color)
      if (-not $ready) { $problems += "$name is not ready ($state)" }
      if ($seen.ContainsKey($name) -and $restarts -gt $seen[$name]) { $problems += "$name restarted ($last)" }
      $seen[$name] = $restarts
    }
  }
  $answer = try { (Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 http://localhost:8080/readyz).StatusCode } catch { "no answer" }
  if ($answer -ne 200) { $problems += "The game at http://localhost:8080 isn't answering ($answer)" }
  $warnings = @()
  $events = & kubectl @kube get events --field-selector type=Warning -o json 2>$null
  if ($LASTEXITCODE -eq 0) {
    $warnings = ($events | ConvertFrom-Json).items | Where-Object { $_.lastTimestamp -and ((Get-Date).ToUniversalTime() - [datetime]::Parse($_.lastTimestamp).ToUniversalTime()).TotalMinutes -lt 10 } |
      Sort-Object lastTimestamp | Select-Object -Last 5
  }

  if (-not $Once) { Clear-Host }
  Write-Host ("OilToFly pods   {0}   game: {1}" -f (Get-Date -Format "HH:mm:ss"), $(if ($answer -eq 200) { "answering" } else { $answer })) -ForegroundColor Cyan
  Write-Host ("{0,-32} {1,-18} {2,-6} {3,-9} {4,-5} {5}" -f "POD", "STATE", "READY", "RESTARTS", "AGE", "")
  foreach ($l in $lines) { Write-Host $l[0] -ForegroundColor $l[1] }
  if ($warnings) {
    Write-Host "`nWarnings in the last 10 minutes:" -ForegroundColor Yellow
    foreach ($w in $warnings) { Write-Host ("  {0} {1}: {2}" -f (Get-Age $w.lastTimestamp), $w.involvedObject.name, $w.message) }
  }
  if ($problems) {
    Write-Host "`nNEEDS A LOOK:" -ForegroundColor Red
    $problems | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
    Write-Host "  Why a pod crashed:  kubectl -n oiltofly logs POD-NAME --previous" -ForegroundColor DarkGray
    if (-not $Once) { [console]::Beep(880, 250) }
  }
  if ($Once) { if ($problems) { exit 1 } else { exit 0 } }
  Start-Sleep -Seconds $Every
}
