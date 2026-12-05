# CPE Ping Plotter (MikroTik)
Lists the CPEs/stations connected to each MikroTik AP (wireless registration table), finds their IPs
and pings each CPE by MAC address from the AP (`/ping aa:bb:..`, no IP needed; set `"mode": "ip"` for IP ping).
Worst stations are sorted first. Latest result is stored in `logs/latest.json` and shown on page open.

Setup: create a read-only API user on each AP:
`/user group add name=pingplot policy=read,api,test` then `/user add name=pingplot group=pingplot password=...`
On first start `sectors.json` is created from `sectors.example.json` (it is git-ignored; it holds the API password). Edit (RouterOS 6.43+; api 8728, or api-ssl 8729 with `"tls": true`).
Run `python3 server.py` → http://localhost:8080. Schedule with cron: `curl -X POST localhost:8080/api/run`.
No configuration is ever written to the AP or CPEs.

Sectors are managed from the **Sectors ▾** menu in the web UI: tick/untick which sectors are tested, remove them, or add a new one
by IP (the menu shows the MikroTik commands to copy first). Shared API credentials live under `credentials` in `sectors.json`.
