# Build the offline server for the counter PC.
#
#   cd offline-server
#   powershell -ExecutionPolicy Bypass -File installer\build.ps1
#
# Makes dist\CTC Offline Server\ holding two programs and everything they need,
# so the counter PC needs no Python:
#   offline-server.exe       the server itself, no window, logs to logs\
#   offline-server-tool.exe  the secret commands, in a console
#   pos\                     the POS screens the hub serves to the cafe
# Copy that whole folder to the counter PC and run install.ps1 from it.

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# Full paths throughout: PyInstaller reads relative ones from the spec folder.
$src = Join-Path $root "src"
$static = Join-Path $src "offline_server\static"
$out = Join-Path $root "build\out"
$work = Join-Path $root "build\work"
$spec = Join-Path $root "build"

$common = @(
  "--noconfirm", "--clean", "--onedir",
  "--paths", $src,
  "--collect-all", "sqlcipher3",
  "--collect-submodules", "uvicorn",
  "--collect-submodules", "keyring",
  "--copy-metadata", "keyring",
  "--copy-metadata", "offline-server",
  "--add-data", "$static;offline_server/static",
  "--distpath", $out, "--workpath", $work, "--specpath", $spec
)

uv run pyinstaller @common --noconsole --name offline-server (Join-Path $root "installer\run_server.py")
if ($LASTEXITCODE -ne 0) { throw "Building offline-server.exe failed" }
uv run pyinstaller @common --console --name offline-server-tool (Join-Path $root "installer\run_tool.py")
if ($LASTEXITCODE -ne 0) { throw "Building offline-server-tool.exe failed" }

$dest = Join-Path $root "dist\CTC Offline Server"
if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
New-Item -ItemType Directory -Force $dest | Out-Null
Copy-Item -Recurse (Join-Path $out "offline-server\*") $dest
# The tool shares the same libraries; only its own program file is added.
Copy-Item (Join-Path $out "offline-server-tool\offline-server-tool.exe") $dest
foreach ($f in "install.ps1", "uninstall.ps1", "README.md") {
  Copy-Item (Join-Path $root "installer\$f") $dest
}
Copy-Item (Join-Path $root ".env.example") (Join-Path $dest ".env.example")

# The POS the hub serves to the cafe's devices: the same screens as the POS
# website, built to talk to the counter PC that served them (POS/.env.hub).
$pos = Join-Path (Split-Path -Parent $root) "POS"
npm --prefix $pos run build:hub
if ($LASTEXITCODE -ne 0) { throw "Building the POS for the hub failed" }
Copy-Item -Recurse (Join-Path $pos "dist-hub") (Join-Path $dest "pos")
Write-Host "Built: $dest"
