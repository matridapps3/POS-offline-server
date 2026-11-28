# Remove the CTC offline server from this PC.
#
#   powershell -ExecutionPolicy Bypass -File uninstall.ps1
#
# Stops it and removes it from start-up. The program files go; the database,
# the logs and the stored secrets stay unless -Everything is given, because
# bills that never reached Railway may still be in the database.

param([switch]$Everything)

$ErrorActionPreference = "Stop"
$app = Join-Path $env:LOCALAPPDATA "CTC Offline Server"
$task = "CTC Offline Server"

Unregister-ScheduledTask -TaskName $task -Confirm:$false -ErrorAction SilentlyContinue
Get-Process -Name "offline-server" -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 1

if (-not (Test-Path $app)) { Write-Host "Nothing installed at $app"; exit 0 }

if ($Everything) {
  $sure = Read-Host "This deletes the database too, including bills not yet sent. Type DELETE to confirm"
  if ($sure -ne "DELETE") { Write-Host "Stopped, nothing deleted."; exit 1 }
  # Credential Manager names the first secret by the service alone and the
  # others as name@service, so both forms are removed.
  cmdkey /delete:"CTC Offline Server" 2>$null | Out-Null
  foreach ($name in "db_key", "offline_server_key", "lan_password") {
    cmdkey /delete:"$name@CTC Offline Server" 2>$null | Out-Null
  }
  Remove-Item -Recurse -Force $app
  Write-Host "Removed everything."
} else {
  Get-ChildItem $app -Exclude "data", "logs", ".env" | Remove-Item -Recurse -Force
  Write-Host "Program removed. Kept: $app\data, logs, .env and the stored secrets."
}
