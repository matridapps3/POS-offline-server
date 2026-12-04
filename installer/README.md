# CTC offline server: setting up the counter PC

The offline server is the cafe hub. Every POS screen in the cafe is opened
from this PC (the "CTC POS" desktop shortcut, or `http://<this PC>:8765/` on a
tablet). While the internet is up it passes every call to the live server, so
nothing changes. When the internet drops, it runs the cafe itself: counter and
table orders, the kitchen screen, kitchen steps, taking cash and UPI, split
bills, settling tables, cancel, refund and removing items. When the internet
comes back it hands every order it took or changed back to the live server by
itself, then carries on passing calls through.

What waits for the internet: app and Zomato or Swiggy orders, online payments
and refunds of them, opening or closing the cash drawer, reports, and menu,
staff or settings changes.

## Install

1. Copy this whole "CTC Offline Server" folder to the counter PC.
2. Open PowerShell in the folder and run:
   `powershell -ExecutionPolicy Bypass -File install.ps1`
3. It asks for:
   - the live POS address (so the POS website may talk to it),
   - the OFFLINE_SERVER_KEY value from Railway (paste it with a
     right-click; Ctrl+V does not paste here; the input is hidden),
   - whether other devices (kitchen tablet, waiter phone) will use the POS
     through this PC, and if so a password for the old kitchen page.
4. It shows the database key once. **Write it down and keep it safe.** Without
   it the saved bills can never be read. To see it again later:
   `offline-server-tool secret show db_key`

The server then runs now and every time this Windows user signs in.

## Using it

- On this PC, open the POS from the **CTC POS** shortcut on the desktop. Sign
  in once; it stays signed in through an outage.
- On a tablet or phone on the cafe Wi-Fi, open `http://<this PC's address>:8765/`.
- When the internet drops, a red strip says "Internet down" and the badge says
  "Counter PC". Carry on as normal. When it is back, the strip says "Catching
  up" while the outage's orders go back, then goes away.
- Someone who signs in during an outage is asked to sign in again once the
  internet is back. Their orders are not affected.
- Orders taken during an outage have numbers starting with H (H1, H2...) and
  invoice numbers like CTC/26-27/HUB-00001, so they never clash with live's.
- `http://127.0.0.1:8765/status` shows `hub.serving_locally`,
  `hub.waiting_orders`, and any `hub.problem_orders` that need a person.

Once this PC runs the hub, the owner can switch on **Pause app orders when the
cafe is offline** (POS, Bill and GST settings), so the app stops taking orders
the kitchen cannot see during an outage.

## The website POS's own offline billing (older, still works)

The first time the POS talks to the offline server, Chrome may ask to allow the
site to reach devices on the local network. Choose **Allow**. Check it worked:
switch the POS to offline billing; the red strip should say
"Counter PC backup on".

## Kitchen tablet

On the tablet, on the same Wi-Fi, open `http://<counter PC address>:8765/kitchen`
and sign in with the kitchen login. It opens the POS's own Kitchen Display
through this PC, so it keeps working during an outage. The counter PC's address
is shown by `ipconfig` (IPv4 Address).

The older kitchen page, which only lists bills from the website POS's manual
offline billing, is at `http://<counter PC address>:8765/kitchen/bills` and asks
for the kitchen page password.

## Keep it running after a restart or a power cut

The offline server starts when this Windows user signs in, and is checked
again every five minutes while they are signed in. After a restart (a power
cut, a Windows update) it stays down until someone signs in, and the tills and
the kitchen tablet show "Counter PC not reachable" until then. It cannot start
before sign-in, because its keys are kept in this user's Windows Credential
Manager, which opens only with that user's sign-in. So on the cafe's counter PC:

1. **Sign in to Windows automatically.** Press Win+R, type `netplwiz`, Enter.
   Untick "Users must enter a user name and password to use this computer",
   click OK and type the Windows password twice. If that box is missing, first
   turn off Settings, Accounts, Sign-in options, "Require Windows Hello sign-in
   for Microsoft accounts". (Microsoft's free Autologon tool does the same.)
2. **Power back on by itself after a power cut.** In the PC's BIOS or UEFI
   setup, set "Restore on AC power loss" (or "AC power recovery") to "Power On".
3. **Keep Windows updates out of opening hours.** Settings, Update & Security,
   Windows Update, "Change active hours": set them to cover the cafe's hours.
4. **A small UPS** for the counter PC and the Wi-Fi router keeps both running
   through short power cuts. Without power to the router, the tablets and tills
   cannot reach the counter PC either.

Nothing done at the counter PC is lost in a restart: outage bills, sign-ins,
staff passwords and the menu copy are all saved on disk, and bills waiting for
live are sent once it is back.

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
