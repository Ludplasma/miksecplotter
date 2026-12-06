#!/usr/bin/env python3
"""Read-only CPE ping plotter for MikroTik AP sectors.

For each AP (sector) it reads the wireless registration table via the
RouterOS API to find connected CPEs/stations, resolves their IPs (ARP/DHCP),
then runs the AP's own /ping against each CPE (default 500 pings). Nothing
is configured on the AP or stations. The latest result is stored in logs/
and shown in the web UI.

API user needs policies: read, api, test (nothing else).
"""
import json, os, re, statistics, sys, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from routeros import Api, TrapError

ROOT = Path(__file__).parent
CONFIG = Path(os.environ.get("CONFIG", ROOT / "sectors.json"))
LOGDIR = ROOT / "logs"
LATEST = LOGDIR / "latest.json"
LOGDIR.mkdir(exist_ok=True)
if not CONFIG.exists():
    CONFIG.write_text((ROOT / "sectors.example.json").read_text())

state = {"running": False, "done": 0, "total": 0, "started": None}
lock = threading.Lock()

REG_PATHS = ["/interface/wireless/registration-table",
             "/interface/wifi/registration-table",
             "/interface/wifiwave2/registration-table"]


def parse_ms(v):
    """RouterOS time: '3ms', '1ms234us', '250us', '00:00:00.003'."""
    if ":" in v:
        h, m, s = v.split(":")
        return round((int(h) * 3600 + int(m) * 60 + float(s)) * 1000, 3)
    total = 0.0
    for num, unit in re.findall(r"([\d.]+)(ms|us|s)", v):
        total += float(num) * {"s": 1000, "ms": 1, "us": 0.001}[unit]
    return round(total, 3)


def norm_mac(m): return m.upper()


def discover(api):
    regs, err = [], None
    for p in REG_PATHS:
        try:
            regs = api.query(p)
            break
        except TrapError as e:
            err = e
    else:
        raise RuntimeError(f"no registration table found ({err})")
    ip_by_mac = {}
    for path, key in (("/ip/dhcp-server/lease", "active-address"),
                      ("/ip/arp", "address")):
        try:
            for r in api.query(path):
                mac = r.get("mac-address") or r.get("active-mac-address")
                ip = r.get(key) or r.get("address")
                if mac and ip:
                    ip_by_mac[norm_mac(mac)] = ip
        except TrapError:
            pass
    cpes = []
    for r in regs:
        mac = norm_mac(r.get("mac-address", ""))
        if not mac: continue
        ip = r.get("last-ip") or ip_by_mac.get(mac)
        cpes.append({
            "mac": mac, "ip": ip,
            "name": r.get("comment") or r.get("radio-name") or mac,
            "interface": r.get("interface"),
            "signal": r.get("signal-strength") or r.get("signal"),
            "tx_rate": r.get("tx-rate"), "rx_rate": r.get("rx-rate"),
            "tx_ccq": r.get("tx-ccq"), "uptime": r.get("uptime"),
        })
    return cpes


def ping_all(api, cpes, count, interval, size, mode):
    """Run /ping for all CPEs concurrently over one API connection (tags).

    mode "mac": layer-2 MAC ping from the AP (no IP needed). RouterOS sends
    count/2 requests and reports each reply twice, so we ask for 2*count and
    de-duplicate by seq. mode "ip": normal ICMP to the CPE's IP.
    """
    targets = {}
    for i, c in enumerate(cpes):
        c["samples"], c["_seen"] = [], {}
        c["target"] = c["mac"] if mode == "mac" else c["ip"]
        if c["target"]:
            targets[str(i)] = c
            n = count * 2 if mode == "mac" else count
            api.write(["/ping", "=address=" + c["target"], f"=count={n}",
                       f"=interval={interval}", f"=size={size}", f".tag={i}"])
    pending = set(targets)
    while pending:
        t, a = api.read_sentence()
        tag = a.get(".tag")
        if tag not in targets:
            if t == "!fatal": raise ConnectionError("fatal")
            continue
        c = targets[tag]
        if t == "!re":
            try: seq = int(a["seq"])
            except (KeyError, ValueError): continue
            if seq in c["_seen"] or not 0 <= seq < count: continue
            c["_seen"][seq] = parse_ms(a["time"]) if "time" in a else None
            with lock: state["done"] += 1
        elif t in ("!done", "!trap"):
            if t == "!trap": c["error"] = a.get("message")
            pending.discard(tag)
    for c in targets.values():
        c["samples"] = [c["_seen"].get(i) for i in range(count)]
    for c in cpes: c.pop("_seen", None)


def stats(c, count, th):
    got = [x for x in c["samples"] if x is not None]
    if not c.get("target") or "error" in c and not got:
        c.update(status="nodata", loss=None, min=None, avg=None, max=None, jitter=None)
        return
    loss = round(100 * (count - len(got)) / count, 1)
    avg = round(statistics.fmean(got), 2) if got else None
    jit = round(statistics.pstdev(got), 2) if len(got) > 1 else 0
    st = "ok"
    if not got or loss >= th["bad_loss"] or avg >= th["bad_avg"] or jit >= th["bad_jitter"]:
        st = "bad"
    elif loss >= th["warn_loss"] or avg >= th["warn_avg"] or jit >= th["warn_jitter"]:
        st = "warn"
    c.update(status=st, loss=loss, avg=avg, jitter=jit,
             min=min(got) if got else None, max=max(got) if got else None)


def creds(s, cfg):
    d = cfg.get("credentials", {})
    return s.get("user", d.get("user", "pingplot")), s.get("password", d.get("password", ""))


def run_sector(s, cfg):
    out = {"name": s["name"], "host": s["host"], "cpes": [], "error": None}
    api = None
    try:
        api = Api(s["host"], s.get("port", 8729 if s.get("tls") else 8728),
                  s.get("tls", False))
        api.login(*creds(s, cfg))
        cpes = discover(api)
        with lock: state["total"] += cfg["count"] * sum(1 for c in cpes if cfg["mode"] == "mac" or c["ip"])
        out["cpes"] = cpes
        ping_all(api, cpes, cfg["count"], cfg["interval"], cfg["size"], cfg["mode"])
        for c in cpes: stats(c, cfg["count"], cfg["thresholds"])
        rank = {"bad": 0, "warn": 1, "nodata": 2, "ok": 3}
        cpes.sort(key=lambda c: (rank[c["status"]], -(c["loss"] or 0), -(c["avg"] or 0)))
    except Exception as e:
        traceback.print_exc()
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        if api: api.close()
    return out


def run_all():
    try:
        cfg = json.loads(CONFIG.read_text())
        cfg.setdefault("count", 500); cfg.setdefault("interval", "0.5s")
        cfg.setdefault("size", 64); cfg.setdefault("mode", "mac")
        cfg["thresholds"] = {"warn_loss": 1, "bad_loss": 5, "warn_avg": 20, "bad_avg": 50,
                             "warn_jitter": 10, "bad_jitter": 30, **cfg.get("thresholds", {})}
        if isinstance(cfg["interval"], (int, float)): cfg["interval"] = f"{cfg['interval']}s"
        with lock:
            state.update(done=0, total=0, started=time.time())
        sectors = [s for s in cfg["sectors"] if s.get("enabled", True)]
        with ThreadPoolExecutor(max(1, len(sectors))) as ex:
            results = list(ex.map(lambda s: run_sector(s, cfg), sectors))
        out = {"time": time.time(), "count": cfg["count"], "results": results}
        tmp = LATEST.with_suffix(".tmp")
        tmp.write_text(json.dumps(out))
        tmp.replace(LATEST)
        (LOGDIR / time.strftime("%Y%m%d-%H%M%S.json")).write_text(json.dumps(out))
    except Exception:
        traceback.print_exc()
    finally:
        with lock: state["running"] = False


def start_run():
    with lock:
        if state["running"]: return False
        state["running"] = True
    threading.Thread(target=run_all, daemon=True).start()
    return True


HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.\-]{0,251}[A-Za-z0-9])?$")


def load_cfg(): return json.loads(CONFIG.read_text())


def save_cfg(cfg):
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    tmp.replace(CONFIG)


def public_cfg(cfg):
    d = cfg.get("credentials", {})
    return {"user": d.get("user", "pingplot"), "password": d.get("password", ""),
            "sectors": [{"name": s["name"], "host": s["host"],
                         "enabled": s.get("enabled", True)} for s in cfg["sectors"]]}


def check_login(s, cfg):
    api = None
    try:
        api = Api(s["host"], s.get("port", 8729 if s.get("tls") else 8728),
                  s.get("tls", False), timeout=4)
        api.login(*creds(s, cfg))
        return None
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    finally:
        if api: api.close()


cfg_lock = threading.Lock()


def sectors_api(path, body):
    with cfg_lock:
        cfg = load_cfg()
        host = str(body.get("host", "")).strip()
        if path == "password":
            pw = str(body.get("password", ""))
            if not pw or not re.fullmatch(r"[A-Za-z0-9!@#%^&*_+=.,:;~-]{4,64}", pw):
                return 400, {"error": "Password must be 4-64 chars, no spaces or quotes"}
            cfg.setdefault("credentials", {"user": "pingplot"})["password"] = pw
            save_cfg(cfg)
            return 200, public_cfg(cfg)
        if path == "add":
            if not HOST_RE.match(host):
                return 400, {"error": "Invalid IP / hostname"}
            if any(s["host"] == host for s in cfg["sectors"]):
                return 400, {"error": "Sector already exists"}
            s = {"name": (body.get("name") or "").strip() or f"Sector {host}",
                 "host": host, "enabled": True}
            cfg["sectors"].append(s)
            save_cfg(cfg)
            return 200, {"warning": check_login(s, cfg), **public_cfg(cfg)}
        if path == "delete":
            cfg["sectors"] = [s for s in cfg["sectors"] if s["host"] != host]
        elif path == "enable":
            for s in cfg["sectors"]:
                if s["host"] == host: s["enabled"] = bool(body.get("enabled"))
        else:
            return 404, {"error": "not found"}
        save_cfg(cfg)
        return 200, public_cfg(cfg)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)): body = json.dumps(body)
        body = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self.send(200, (ROOT / "static/index.html").read_bytes(), "text/html")
        elif self.path == "/api/latest":
            self.send(200, LATEST.read_text() if LATEST.exists() else {"results": []})
        elif self.path == "/api/sectors":
            with cfg_lock: self.send(200, public_cfg(load_cfg()))
        elif self.path == "/api/status":
            with lock: self.send(200, dict(state))
        else:
            self.send(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/api/run": self.send(200, {"started": start_run()})
        elif self.path.startswith("/api/sectors/"):
            try:
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self.send(400, {"error": "bad json"})
            code, out = sectors_api(self.path.rsplit("/", 1)[1], body)
            self.send(code, out)
        else: self.send(404, {"error": "not found"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    if "--run-now" in sys.argv: start_run()
    print(f"http://0.0.0.0:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
