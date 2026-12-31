# EmiratesCo System — Operations Manual

_Last verified against the live machine: 2026-08-04._

---

## 1. For shop workers — daily use

1. Turn on the laptop.
2. **Currently**: sign in with the `emirates` account password (auto-login isn't active yet — see §6 Known Gaps).
3. Once signed in, open the **EmiratesCo** app (installed as a PWA — a dedicated icon, not a browser tab). If it's not pinned yet, go to `http://127.0.0.1:8000` in Edge and install it (address bar → install icon).
4. Log into the app itself with your employee account (this is separate from the Windows login).

That's it — the backend is already running in the background at all times; nothing else needs to be started.

---

## 2. What's running, and why it doesn't need daily attention

| Component | What it is | Status check |
|---|---|---|
| **EmiratesCoAPI** | The FastAPI backend, installed as a Windows service via NSSM. Auto-starts on boot, auto-restarts if it crashes (`AppExit=Restart`). Bound to `0.0.0.0:8000`, reachable over Tailscale only — Windows Firewall rule `EmiratesCo API - Tailscale` restricts inbound port 8000 to the `100.64.0.0/10` tailnet range, so it is not exposed to the open LAN or internet. | `Get-Service EmiratesCoAPI` |
| **postgresql-x64-17** | The Postgres database — all orders, products, users, payments live here. | `Get-Service postgresql-x64-17` |
| **EmiratesCo DB Backup** | Scheduled Task, runs `server\backup_db.ps1` nightly at 23:30. Writes a `pg_dump` to `server\backups\`, keeps 14 days, prunes older ones automatically. | `Get-ScheduledTask "EmiratesCo DB Backup"` |

Quick health check from any browser or terminal on the machine:
```
http://127.0.0.1:8000/health
```
Should return `{"status":"healthy", ...}`.

### Managing the service manually (rare — e.g. after a code update)
```powershell
# as Administrator
nssm restart EmiratesCoAPI
nssm stop EmiratesCoAPI
nssm start EmiratesCoAPI
```

---

## 3. Accounts

| Account | Role | Notes |
|---|---|---|
| `mohas` | Owner / Administrator | Full admin rights. Use this for maintenance, updates, installing the service, anything system-level. |
| `emirates` | Shop worker (standard user, no admin rights) | Cannot see or delete the project folder — verified via NTFS permissions (only `SYSTEM`, `Administrators`, and `mohas` have access). Was recreated on 2026-08-04; you set your own password for it directly on the machine. |

The project lives at `C:\Users\mohas\Desktop\EmiratesCo project` — inside `mohas`'s own profile, which Windows already keeps private from other standard accounts by default.

---

## 4. Development workflow

Production and development are fully separated so testing code never risks the live shop app:

```
Production:  EmiratesCoAPI service → port 8000 → always running, don't touch directly
Development: server\dev.bat        → port 8001 → auto-reloads on save, run manually when working
             cd client && npm run dev → port 5173 → hot-reloads, talks to 8001
```

Open `http://localhost:5173` for dev work — never `127.0.0.1:8000`, that's what workers are using live.

**Before shipping a change**, run every test on the development machine (needs `bash` and
PostgreSQL's own programs; it uses throwaway databases, never the live one):
```bash
tests/run_all.sh                # ship only if it ends with ALL PASSED
```

**Shipping a change to production once tested in dev:**
```powershell
cd client && npm run build      # rebuilds client/dist
nssm restart EmiratesCoAPI      # as Administrator — picks up new frontend + backend code
```

**Known shared-DB risk**: `dev.bat` and the production service currently read the same `.env`, meaning dev work hits the **same live database** as the shop. A test order or payment made in dev is a real record. A separate `EmiratesCo_Database_dev` database has been discussed but not yet set up — worth doing before heavier feature testing.

---

## 5. Setting up a new machine

To bring the app up on a different Windows machine (replacement laptop, second shop, backup box):

```powershell
git clone https://github.com/mohaski/EmiratesCo-project.git "EmiratesCo project"
cd "EmiratesCo project\server"
.\setup_new_machine.ps1   # run as Administrator
```

This installs Python deps into a venv, writes `.env` (prompts for the Postgres password,
auto-generates `SECRET_KEY`/`JWT_SECRET_KEY`), creates the Postgres database, builds the
frontend, and registers the NSSM service — i.e. everything in §4 above, scripted. It
requires Python, Node.js, PostgreSQL, and NSSM to already be installed (the script checks
and tells you what's missing). What it does **not** do — because they're one-time,
machine-specific, UI steps — is PWA install/pinning, the `emirates` account and its NTFS
lockdown, auto-login, and the screensaver setting; do those manually per §1 and §6 below,
and set up the nightly backup task (command printed at the end of the script, or see
`backup_db.ps1`).

---

## 6. Known gaps / open items

- **Auto-login for `emirates` is not currently active.** `AutoAdminLogon` was intentionally turned off when the account was recreated on 2026-08-04, pending you setting your own password and re-enabling it via `netplwiz` (Win+R → `netplwiz` → select `emirates` → uncheck "Users must enter a user name and password" → enter password). Until that's done, workers get a normal Windows password prompt at boot.
- **PWA install + Startup-folder auto-launch** under the `emirates` profile — needs to be done once, logged in as `emirates` (see §1, step 3, and the Startup folder step: `Win+R` → `shell:startup` → drop the installed app's shortcut there).
- **Screensaver** — was disabled for the *previous* `emirates` profile; since the account was recreated, this needs to be redone once under the new profile (Settings → Personalization → Lock screen → Screen saver → None). Password-on-wake is already disabled machine-wide, so this is the one remaining lock trigger.
- **Dev database isolation** — not yet set up (see §4).
- **UPS** on this machine — still unconfirmed whether one is in place. Matters because Postgres is the source of truth for all shop data.
- **Old leaked DB password** — the original hardcoded Postgres password is still visible in this repo's git history on GitHub (rotating it made the password itself dead, but the history entry remains unless rewritten, which wasn't done since it's a destructive operation on shared history).

---

## 7. Quick troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| "Cannot reach the server" in the app | Frontend built with a stale/wrong API URL, or service down | Check `/health`; confirm `client/.env.development.local` isn't leaking into a production build (see git history for the incident on 2026-08-04) |
| App unreachable after laptop reboot | Service not set to auto-start, or a manual dev server is squatting on port 8000 | `Get-Service EmiratesCoAPI` should show `Running`; never run `uvicorn` manually on port 8000 |
| `dev.bat` fails with "... was unexpected at this time." | A cmd.exe parenthesis-parsing bug (fixed 2026-08-04) | Should not recur — if it does, check for literal `(` `)` characters inside `echo` lines within an `if (...)` block |
| Windows asks `emirates` for a password unexpectedly | Either auto-login isn't configured yet (§6), or the machine woke from sleep/lock (password-on-wake is disabled machine-wide, so this shouldn't happen anymore) | See §6 to finish the auto-login setup |
| Emergency Failover "push" fails immediately | Peer unreachable, or `FAILOVER_SHARED_SECRET` doesn't match on both machines | Check `FAILOVER_PEER_URL`/`FAILOVER_SHARED_SECRET` in both `.env` files, and confirm Tailscale is up (`tailscale status`) on both machines |
| Emergency Failover "receive" succeeded but the app looks wrong afterward | The restore replaced the DB as designed — check whether the source machine actually had the data you expected | Check `server\failover_state.json` for the event log, and `server\backups\pre-failover-safety_*.dump` for the pre-restore snapshot of what was there before (can be restored back manually with `pg_restore` if the push was a mistake) |

---

## 8. Emergency Failover (power-outage continuity)

Two machines — the main shop device (behind a UPS with limited runtime) and a battery-powered
standby laptop — each run their own full copy of this app and are joined on the same Tailscale
tailnet. A manager can push a live copy of one machine's database to the other and have it
restore there, so the business can keep running on whichever machine currently has power. The
same feature runs both directions: the manager clicks "Fail over to peer" on whichever machine
currently has the newer data, and operations move to the other one.

**How it works**: `POST /failover/push` on the source machine runs `pg_dump` locally and uploads
it to the peer's `POST /failover/receive-backup`, which validates the file, takes its own
safety backup first (`server\backups\pre-failover-safety_*.dump`), then runs `pg_restore
--clean --if-exists` to overwrite its database. This is destructive to the peer's current data
by design — only use it when certain the initiating machine has the data that should win.

**One-time setup on each machine** (`server\.env`, add if missing):
```
FAILOVER_PEER_URL=http://<peer-tailscale-ip-or-hostname>:8000
FAILOVER_SHARED_SECRET=<same long random string on BOTH machines>
MACHINE_NAME=<a human label, e.g. "Main Device" or "Laptop (Standby)">
PG_BIN_DIR=C:\Program Files\PostgreSQL\17\bin
```
Generate the shared secret once (`python -c "import secrets; print(secrets.token_urlsafe(32))"`)
and copy it by hand into both `.env` files — it is never committed to git.

**Deploying this feature to a machine that doesn't have it yet:**
```powershell
git pull
cd client && npm run build
nssm restart EmiratesCoAPI      # as Administrator
```
Both machines need this. The manager-only page lives at `/failover` in the app (nav: "Emergency
Failover", manager/CEO roles only).
