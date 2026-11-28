# CTC offline server: setting up the counter PC

The offline server keeps the counter billing and the kitchen working when the
internet is down, and sends the outage bills to Railway by itself afterwards.

## Install

1. Copy this whole "CTC Offline Server" folder to the counter PC.
2. Open PowerShell in the folder and run:
   `powershell -ExecutionPolicy Bypass -File install.ps1`
3. It asks for:
   - the live POS address (so the POS website may talk to it),
   - the OFFLINE_SERVER_KEY value from Railway (paste it; the input is hidden),
   - whether a kitchen tablet will use it, and if so a kitchen password.
4. It shows the database key once. **Write it down and keep it safe.** Without
   it the saved bills can never be read. To see it again later:
   `offline-server-tool secret show db_key`

The server then runs now and every time this Windows user signs in.

## In Chrome on the counter PC

The first time the POS talks to the offline server, Chrome may ask to allow the
site to reach devices on the local network. Choose **Allow**. Check it worked:
switch the POS to offline billing; the red strip should say
"Counter PC backup on".

## Kitchen tablet

On the tablet, on the same Wi-Fi, open `http://<counter PC address>:8765/kitchen`
and enter the kitchen password. The counter PC's address is shown by `ipconfig`
(IPv4 Address).

## Where things are

`%LOCALAPPDATA%\CTC Offline Server\`
- `data\offline.db`: the encrypted database
- `logs\offline-server.log`: what the server did
- `.env`: the plain settings (no secrets in it)

The secrets are in Windows Credential Manager under "CTC Offline Server".

## Update or remove

- Update: build the new version and run `install.ps1` again. The database,
  settings and secrets are kept.
- Remove: `powershell -ExecutionPolicy Bypass -File uninstall.ps1`
  keeps the database; add `-Everything` to delete it too.
