#!/usr/bin/env python3
"""Prometheus exporter for live NVMe write-amplification counters.

Serves the counters that `bench/waf.py` reads, sampled on a background thread, so Grafana can
show device WAF and free-block movement **as an arm runs** instead of after the fact.

Host bytes use SMART `data_units_written` x 512000. Media bytes use the validated
OCP C0h Physical Media Units Written counter, which includes user and metadata media
writes. These are distinct counter domains; raw snapshots remain the authoritative
source for lossless accounting. FDP log 0x22 counters are supplementary diagnostics.

Why a windowed WAF gauge: a ratio of two cumulative counters is dominated by everything the drive
has ever written, so it barely moves during an arm. The dashboard needs d(NAND)/d(host) over a
trailing window. The window must be long enough to span several reclaim units -- at ~1.5 GiB/s and
a 1.037 GiB reclaim unit, 30 s covers ~43 of them.

The arm label comes from a plain text file the runner overwrites (--arm-file), so a capture can be
attributed to the arm that produced it without this process knowing anything about the harness.

Reading counters issues no writes to the device.

  nvme_exporter.py --ctrl /dev/nvme3 --port 9105 --interval 2 --window 30

Taken from the 217 lab tree and run here against THIS directory's waf.py, whose FDP-enabled check
falls back to Get Features 0x1d (nvme-cli 2.8 has no `nvme fdp feature`) and whose OCP parser
accepts both nvme-cli print formats. Started and stopped by fdp_grafana/monitor.sh.
"""
import argparse
import json
import math
import os
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import waf  # noqa: E402

STATE_LOCK = threading.Lock()
STATE = {}
MAX_SAMPLE_AGE = 10.0
NAN = float("nan")


def sample(ctrl):
    """Read one validated snapshot; preserve integers until Prometheus serialization."""
    s = waf.snapshot(ctrl)
    host, nand, src = waf.counter_pair(s)
    if any(type(s.get(key)) not in (int, float) or not math.isfinite(s[key])
           for key in ("t_wall", "t_mono")):
        raise ValueError("Missing/nonfinite sample timestamp")
    ocp, smart, fdp = s.get("ocp", {}), s.get("smart", {}), s.get("fdp_stats", {})
    return {
        "t": s["t_wall"], "t_mono": s["t_mono"], "snapshot": s,
        "host_bytes": host, "nand_bytes": nand, "source": src,
        "free_blocks_pct": ocp.get("percent_free_blocks", NAN),
        "erase_max": ocp.get("erase_max", NAN), "erase_min": ocp.get("erase_min", NAN),
        "pmur": ocp.get("pmur", NAN), "duw": smart.get("data_units_written", NAN),
        "temp_k": smart.get("temperature_k", NAN), "pct_used": smart.get("percentage_used", NAN),
        "hbmw": fdp.get("hbmw", NAN), "mbmw": fdp.get("mbmw", NAN),
        "mbe": fdp.get("mbe", NAN),
        "fdp_enabled": (float(s["fdp_feature"]["enabled"])
                        if s.get("fdp_feature", {}).get("enabled") is not None else NAN),
    }


def read_arm(path):
    if not path:
        return ""
    try:
        with open(path) as f:
            return f.read().strip()[:120]
    except OSError:
        return ""


def sample_identity(cur):
    s = cur["snapshot"]
    return (s.get("ctrl"), s.get("counter_scope"),
            json.dumps(s.get("identity"), sort_keys=True), cur["source"])


def poll_once(ctrl, history, window, arm_file):
    """Publish one controller independently; failures invalidate gauges and history."""
    arm = read_arm(arm_file)
    try:
        cur = sample(ctrl)
        if read_arm(arm_file) != arm:
            raise ValueError("Arm label changed during counter collection")
        cur.update(arm=arm, collection_success=1.0, window_valid=0.0,
                   last_attempt_timestamp=time.time(), error=None)
        for key in ("waf_window", "host_mibps", "nand_mibps", "gc_mibps",
                    "mbmw_vs_pmuw", "hbmw_vs_duw", "window_s"):
            cur[key] = NAN
        reset_reason = None
        if history:
            previous = history[-1]
            if previous["arm"] != arm:
                reset_reason = "arm changed"
            elif sample_identity(previous) != sample_identity(cur):
                reset_reason = "counter identity/source changed"
            else:
                try:
                    waf.delta(previous["snapshot"], cur["snapshot"])
                except ValueError as exc:
                    reset_reason = str(exc)
            if reset_reason:
                history.clear()
        cur["history_reset"] = reset_reason
        history.append(cur)
        while len(history) > 2 and cur["t_mono"] - history[0]["t_mono"] > window:
            history.popleft()
        if len(history) > 1:
            old = history[0]
            change = waf.delta(old["snapshot"], cur["snapshot"])
            dh, dn = change["host_bytes"], change["nand_bytes"]
            dt = cur["t_mono"] - old["t_mono"]
            cur["window_s"] = dt
            cur["host_mibps"] = dh / dt / (1 << 20)
            cur["nand_mibps"] = dn / dt / (1 << 20)
            cur["gc_mibps"] = max(0.0, cur["nand_mibps"] - cur["host_mibps"])
            # A small/idle denominator is unavailable, never a measured WAF of zero.
            if dh > (64 << 20):
                cur["waf_window"], cur["window_valid"] = dn / dh, 1.0
            dhb, dmb = cur["hbmw"] - old["hbmw"], cur["mbmw"] - old["mbmw"]
            cur["mbmw_vs_pmuw"] = dmb / dn if dn > 0 and dmb >= 0 else NAN
            cur["hbmw_vs_duw"] = dhb / dh if dh > 0 and dhb >= 0 else NAN
        with STATE_LOCK:
            STATE[ctrl] = cur
    except Exception as exc:  # One failed controller must not stop the others.
        history.clear()
        with STATE_LOCK:
            previous = STATE.get(ctrl, {})
            STATE[ctrl] = dict(arm=read_arm(arm_file), t=previous.get("t", 0.0),
                               last_attempt_timestamp=time.time(), collection_success=0.0,
                               window_valid=0.0, error=str(exc))
        sys.stderr.write("sample %s failed: %r\n" % (ctrl, exc))


def poller(ctrls, interval, window, arm_file=""):
    hist = {c: deque() for c in ctrls}
    while True:
        for c in ctrls:
            poll_once(c, hist[c], window, arm_file)
        time.sleep(interval)


METRICS = [
    ("fdp_host_bytes_total", "counter", "Host bytes written (SMART data_units_written x 512000)", "host_bytes"),
    ("fdp_nand_bytes_total", "counter", "NAND bytes written (OCP C0h physical media units written)", "nand_bytes"),
    ("fdp_nand_bytes_read_total", "counter", "NAND bytes read (OCP C0h physical media units read)", "pmur"),
    ("fdp_free_blocks_percent", "gauge", "OCP percent_free_blocks; vendor free-block indicator, not valid-LBA occupancy", "free_blocks_pct"),
    ("fdp_erase_count_max", "gauge", "OCP maximum block erase count", "erase_max"),
    ("fdp_erase_count_min", "gauge", "OCP minimum block erase count", "erase_min"),
    ("fdp_percentage_used", "gauge", "SMART percentage_used endurance estimate", "pct_used"),
    ("fdp_temperature_kelvin", "gauge", "SMART composite temperature", "temp_k"),
    ("fdp_waf_window", "gauge", "Device write amplification over the trailing window (OCP PMUW / SMART DUW)", "waf_window"),
    ("fdp_host_write_mibps", "gauge", "Host write rate over the trailing window", "host_mibps"),
    ("fdp_nand_write_mibps", "gauge", "NAND write rate over the trailing window", "nand_mibps"),
    ("fdp_gc_write_mibps", "gauge", "Nonnegative NAND minus host write rate; excess writes are not solely attributable to GC", "gc_mibps"),
    ("fdp_window_seconds", "gauge", "Length of the trailing window the rates are computed over", "window_s"),
    ("fdp_log22_hbmw_bytes_total", "counter", "FDP log 0x22 host bytes with metadata written", "hbmw"),
    ("fdp_log22_mbmw_bytes_total", "counter", "Supplementary FDP log 0x22 media bytes; firmware semantics require validation", "mbmw"),
    ("fdp_log22_mbmw_over_pmuw", "gauge", "FDP MBMW delta / OCP PMUW delta; diagnostic comparison, not independent counter validation", "mbmw_vs_pmuw"),
    ("fdp_log22_hbmw_over_duw", "gauge", "FDP HBMW delta / SMART host-write delta; scopes and metadata accounting may differ", "hbmw_vs_duw"),
    ("fdp_enabled", "gauge", "FDP feature enabled on the controller", "fdp_enabled"),
]


def metric_value(value):
    value = float(value) if value is not None else NAN
    if math.isnan(value):
        return "NaN"
    return repr(value)


def render(arm_file=None):
    # Labels belong to the measurement, not the arm active at scrape time.
    with STATE_LOCK:
        snap = dict(STATE)
    now = time.time()
    out = []
    for name, kind, helptext, key in METRICS:
        out.append("# HELP %s %s" % (name, helptext))
        out.append("# TYPE %s %s" % (name, kind))
        for ctrl, cur in sorted(snap.items()):
            valid = cur.get("collection_success") == 1.0 and now - cur["t"] <= MAX_SAMPLE_AGE
            labels = 'device=%s,arm=%s' % (json.dumps(os.path.basename(ctrl)),
                                          json.dumps(cur.get("arm", "")))
            out.append('%s{%s} %s' % (name, labels, metric_value(cur.get(key, NAN) if valid else NAN)))
    health = [
        ("last_sample_timestamp_seconds", "Unix time of the newest successful sample", lambda c: c.get("t", 0.0)),
        ("sample_age_seconds", "Age of newest successful device sample", lambda c: max(0.0, now-c.get("t", 0.0))),
        ("collection_success", "One only when latest collection succeeded and remains fresh",
         lambda c: float(c.get("collection_success") == 1.0 and now-c.get("t", 0.0) <= MAX_SAMPLE_AGE)),
        ("window_valid", "One only for a fresh valid WAF window with sufficient host writes",
         lambda c: float(c.get("collection_success") == 1.0 and c.get("window_valid") == 1.0
                         and now-c.get("t", 0.0) <= MAX_SAMPLE_AGE)),
    ]
    for suffix, description, value in health:
        name = "fdp_exporter_" + suffix
        out.extend(["# HELP %s %s" % (name, description), "# TYPE %s gauge" % name])
        for ctrl, cur in sorted(snap.items()):
            labels = 'device=%s,arm=%s' % (json.dumps(os.path.basename(ctrl)), json.dumps(cur.get("arm", "")))
            out.append('%s{%s} %s' % (name, labels, metric_value(value(cur))))
    return "\n".join(out) + "\n"


def make_handler(arm_file):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/metrics"):
                body = render(arm_file).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/state"):
                with STATE_LOCK:
                    body = json.dumps(STATE, indent=1).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *a):
            pass
    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ctrl", nargs="+", required=True,
                    help="controller(s) to sample, e.g. /dev/nvme3 (never nvme0)")
    ap.add_argument("--port", type=int, default=9105)
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--window", type=float, default=30.0,
                    help="trailing window for the rate and WAF gauges, in seconds")
    ap.add_argument("--arm-file", default="",
                    help="text file whose contents become the arm= label on every series")
    a = ap.parse_args()
    if not math.isfinite(a.interval) or not math.isfinite(a.window) or a.interval <= 0 or a.window <= 0:
        ap.error("interval and window must be finite and positive")
    global MAX_SAMPLE_AGE
    MAX_SAMPLE_AGE = max(10.0, 3 * a.interval)
    for c in a.ctrl:
        if not c.startswith("/dev/nvme") or c.startswith("/dev/nvme0"):
            raise SystemExit("refusing to poll %s: only the dedicated test controllers" % c)
    threading.Thread(target=poller, args=(a.ctrl, a.interval, a.window, a.arm_file), daemon=True).start()
    deadline = time.time() + 30
    while time.time() < deadline:
        with STATE_LOCK:
            if STATE:
                break
        time.sleep(0.5)
    srv = ThreadingHTTPServer(("0.0.0.0", a.port), make_handler(a.arm_file))
    sys.stderr.write("nvme exporter on :%d for %s (interval %.1fs window %.0fs)\n"
                     % (a.port, ",".join(a.ctrl), a.interval, a.window))
    srv.serve_forever()


if __name__ == "__main__":
    main()
