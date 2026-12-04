# Install the CTC offline server on the counter PC.
#
# Run from inside the "CTC Offline Server" folder made by build.ps1:
#   powershell -ExecutionPolicy Bypass -File install.ps1
#
# For the Windows user who signs in at the counter. Needs no administrator.
# It copies the program to that user's AppData, stores the three secrets in
# Windows Credential Manager, writes the plain settings to .env, and starts the
# server now and every time that user signs in. Running it again updates the
# program and keeps the database, the settings and the secrets.

$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$app = Join-Path $env:LOCALAPPDATA "CTC Offline Server"
$tool = Join-Path $app "offline-server-tool.exe"
$server = Join-Path $app "offline-server.exe"
$task = "CTC Offline Server"

Write-Host "Installing to $app"

if ((Resolve-Path $here).Path -eq $app) {
  Write-Host "Run this from the new build folder, not from the installed copy."
  exit 1
}

# Stop a running copy first, so its files can be replaced: the start-up task
# first (or it would start it again), then the program itself.
Stop-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
Get-Process -Name "offline-server" -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 1

New-Item -ItemType Directory -Force $app | Out-Null
# Old program files go first, so nothing from the previous version is left
# behind to be loaded by mistake. The database (data\), the logs and .env are
# never part of the program files, so an update never touches them.
Get-ChildItem $app -Exclude "data", "logs", ".env" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
Get-ChildItem $here -Exclude "data", "logs", ".env" | Copy-Item -Destination $app -Recurse -Force

# ---- settings that are not secret
$envFile = Join-Path $app ".env"
if (-not (Test-Path $envFile)) {
  $cors = ""
  while (-not $cors) {
    $cors = (Read-Host "The live POS address, e.g. https://pos.example.com").Trim().TrimEnd("/")
    if ($cors) {
      # Only the site part counts (https://name.example.com). A path or a
      # #screen copied from the address bar would stop the POS reaching this PC.
      $text = $cors
      if ($text -notmatch "^[a-zA-Z][a-zA-Z0-9+.-]*://") { $text = "https://$text" }
      $uri = $null
      if ([Uri]::TryCreate($text, [UriKind]::Absolute, [ref]$uri) -and $uri.Host) {
        $cors = $uri.GetLeftPart([UriPartial]::Authority).ToLower()
        Write-Host "Using $cors"
      } else {
        Write-Host "That is not a web address. Type it like https://pos.example.com"
        $cors = ""
        continue
      }
    }
    if (-not $cors) {
      $skip = Read-Host "Without it the POS cannot reach this server. Leave it empty anyway? (y/n)"
      if ($skip -match "^[yY]") { break }
    }
  }
  $lines = @(
    "MAIN_SERVER_URL=https://ctcserver.up.railway.app",
    "HOST=127.0.0.1",
    "PORT=8765",
    "DB_PATH=data/offline.db",
    "CORS_ORIGINS=$cors"
  )
  Set-Content -Path $envFile -Value $lines -Encoding utf8
  Write-Host "Settings written to $envFile"
} else {
  Write-Host "Keeping the existing settings in $envFile"
}

# ---- secrets, in Windows Credential Manager
function Set-Secret([string]$name) {
  # Ask until it is stored or the person chooses to stop. Read hidden here in
  # PowerShell, then handed to the tool; its own hidden prompt cannot take a
  # paste. In this window Ctrl+V types one stray character into a hidden
  # prompt instead of pasting: right-click is what pastes. Each character
  # shows as one *, so a pasted key shows as a long row of them.
  while ($true) {
    $secure = Read-Host "$name (hidden: RIGHT-CLICK once to paste, you should see a long row of *, then Enter)" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    $plain | & $tool secret set $name --stdin
    $plain = $null
    if ($LASTEXITCODE -eq 0) { return $true }
    $again = Read-Host "$name was not stored. Try again? (y/n)"
    if ($again -notmatch "^[yY]") { return $false }
  }
}

$status = & $tool secret status
$dbFile = Join-Path $app "data\offline.db"
if (($status -match "db_key: not stored") -and (Test-Path $dbFile)) {
  # A database is already here but its key is not: making a new key would
  # lock the bills in it away for good. The written-down key is needed.
  Write-Host "A database already exists but its key is not stored on this PC."
  Write-Host "Type in the database key that was written down at the first install (input is hidden)."
  if (-not (Set-Secret "db_key")) {
    Write-Host "Stopped. Without the old key the existing bills cannot be read."
    exit 1
  }
} elseif ($status -match "db_key: not stored") {
  & $tool secret set db_key --generate
  if ($LASTEXITCODE -ne 0) { Write-Host "The database key could not be made."; exit 1 }
  Write-Host ""
  Write-Host "IMPORTANT: write the database key down and keep it somewhere safe."
  Write-Host "Without it the saved bills can never be read. It is:"
  & $tool secret show db_key
  Write-Host ""
  Read-Host "Press Enter once it is written down"
} else {
  Write-Host "The database key is already stored."
}
if ($status -match "offline_server_key: not stored") {
  Write-Host "Paste the OFFLINE_SERVER_KEY value set on Railway (input is hidden)."
  if (-not (Set-Secret "offline_server_key")) {
    Write-Host "Not stored: bills will be kept here but not sent until it is set with"
    Write-Host "  offline-server-tool secret set offline_server_key"
  }
}
if ($status -match "lan_password: not stored") {
  $answer = Read-Host "Will other devices (kitchen tablet, waiter phone) use the POS through this PC over Wi-Fi? (y/n)"
  if ($answer -match "^[yY]") {
    Write-Host "Choose the kitchen page password (input is hidden)."
    if (Set-Secret "lan_password") {
      # Let devices on the Wi-Fi reach it.
      (Get-Content $envFile) -replace "^HOST=.*", "HOST=0.0.0.0" | Set-Content $envFile -Encoding utf8
    }
    Write-Host "Windows may ask to allow offline-server through the firewall: allow it on Private networks only."
  }
}

# ---- start with Windows, for this user
$action = New-ScheduledTaskAction -Execute $server -WorkingDirectory $app
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
# Asked again every five minutes while this user is signed in. A server
# already running is left alone (IgnoreNew); one that crashed or was closed
# is started again within five minutes instead of staying down until the
# next sign-in.
$watch = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
  -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
$trigger = @($trigger, $watch)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $task

# ---- check it answers
$ok = $false
for ($i = 0; $i -lt 20; $i++) {
  Start-Sleep -Seconds 1
  try {
    $s = Invoke-RestMethod -Uri "http://127.0.0.1:8765/status" -TimeoutSec 2
    if ($s.alive) { $ok = $true; break }
  } catch {}
}
if ($ok) {
  # A desktop shortcut to the POS served by this PC: the one to use in the
  # cafe, since it keeps working when the internet goes.
  try {
    $desktop = [Environment]::GetFolderPath("Desktop")
    Set-Content -Path (Join-Path $desktop "CTC POS.url") -Encoding ascii -Value @("[InternetShortcut]", "URL=http://127.0.0.1:8765/")
    Write-Host "Desktop shortcut made: CTC POS"
  } catch { Write-Host "Could not make the desktop shortcut. The POS is at http://127.0.0.1:8765/" }
  Write-Host "The offline server is running: http://127.0.0.1:8765/status"
  Write-Host "POS on this PC (works with or without internet): http://127.0.0.1:8765/"
  Write-Host "POS on other devices on the Wi-Fi: http://<this PC's address>:8765/"
  Write-Host "Kitchen screen on the tablet: http://<this PC's address>:8765/kitchen (sign in with the kitchen login)"
  Write-Host "On the cafe's counter PC, set Windows to sign in by itself so this starts after a restart (README: Keep it running)."
} else {
  Write-Host "The server did not answer. Look in $app\logs\offline-server.log"
  exit 1
}
