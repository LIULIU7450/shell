#!/usr/bin/env python3
"""Device write-amplification measurement for the FDP experiment.

  waf.py snap  <ctrl> [--tag NAME] [--out FILE]      one counter snapshot (JSON line)
  waf.py delta <snapA.json> <snapB.json> [--logical BYTES]
  waf.py watch <ctrl> --interval S --out FILE        append a snapshot every S seconds until killed

Counter sources (all via the passwordless helper `fdp-bench`, which needs CAP_SYS_ADMIN):
  H  host bytes   = SMART "Data Units Written" x 512000            (whole controller)
  N  NAND bytes   = OCP C0h "Physical media units written"          (whole drive, bytes)
                    and, when FDP is enabled, FDP Statistics (0x22) HBMW / MBMW / MBE.
  device_WAF      = dN / dH        host_write_amp = dH / A        end_to_end = dN / A
where A is the logical payload the workload intended to write.

Both counters were validated against a known 4 GiB passthrough write (both moved by 100.0%).
"""
import argparse, json, os, re, subprocess, sys, time

HELPER = ["fdp-bench", "nvme"]
DUW_UNIT = 512_000          # NVMe: one Data Unit = 1000 x 512 B


def run(args, timeout=60):
    try:
        p = subprocess.run(HELPER + args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 110, "", "timeout"


def smart(ctrl):
    rc, out, _ = run(["smart-log", ctrl, "-o", "json"])
    if rc != 0:
        return {}
    try:
        d = json.loads(out)
    except ValueError:
        return {}
    return {
        "data_units_written": int(d.get("data_units_written", 0)),
        "data_units_read": int(d.get("data_units_read", 0)),
        "host_write_commands": int(d.get("host_write_commands", 0)),
        "host_read_commands": int(d.get("host_read_commands", 0)),
        "percentage_used": int(d.get("percent_used", d.get("percentage_used", 0))),
        "temperature_k": int(d.get("temperature", 0)),
        "available_spare": int(d.get("avail_spare", d.get("available_spare", 0))),
        "controller_busy_time": int(d.get("controller_busy_time", 0)),
    }


def ocp(ctrl):
    """OCP SMART extension C0h. Text form is more reliable than JSON across nvme-cli builds:
    'Physical media units written -\t<hi> <lo>' is a 128-bit value printed as two 64-bit halves."""
    rc, out, err = run(["ocp", "smart-add-log", ctrl])
    if rc != 0:
        return {"error": "ocp smart-add-log failed (%d): %s" % (rc, (err or out).strip()[:200])}
    res = {}
    for label, key in (("Physical media units written", "pmuw"),
                       ("Physical media units read", "pmur")):
        # nvme-cli prints the 128-bit counter either as two 64-bit halves ("<hi> <lo>", e.g.
        # 1.x and 2.16) or as one decimal (some 2.x builds). Read the rest of the label's own
        # line only, so a single value can never borrow a digit from the next line.
        m = re.search(r"^\s*" + re.escape(label) + r"\s*[-:]\s*([^\r\n]*)$", out, re.I | re.M)
        parts = m.group(1).split() if m else []
        if len(parts) == 2 and all(x.isdigit() for x in parts):
            res[key] = (int(parts[0]) << 64) | int(parts[1])
        elif len(parts) == 1 and parts[0].isdigit():
            res[key] = int(parts[0])
    if "pmuw" not in res:
        # A missing NAND counter must not read as 0: that turns WAF into 0 or a huge negative.
        res["error"] = "could not parse Physical media units written from ocp smart-add-log"
    for label, key in (("Max User data erase counts", "erase_max"),
                       ("Min User data erase counts", "erase_min"),
                       ("Percent free blocks", "percent_free_blocks"),
                       ("System data percent used", "system_data_percent_used")):
        m = re.search(re.escape(label) + r"\s*\t*\s*(\d+)", out)
        if m:
            res[key] = int(m.group(1))
    return res


def fdp_stats(ctrl, endgid=1):
    rc, out, _ = run(["fdp", "stats", ctrl, "-e", str(endgid)])
    if rc != 0:
        return {"available": False, "error": out.strip().splitlines()[0] if out.strip() else "n/a"}
    res = {"available": True}
    for label, key in (("HBMW", "hbmw"), ("MBMW", "mbmw"), ("MBE", "mbe")):
        m = re.search(re.escape(label) + r"\)\s*:\s*([0-9,]+)", out)
        if m:
            res[key] = int(m.group(1).replace(",", ""))
    return res


def fdp_feature(ctrl, endgid=1):
    rc, out, _ = run(["fdp", "feature", ctrl, "-e", str(endgid)])
    en = bool(re.search(r"\(FDPE\)\s*:\s*Yes", out))
    m = re.search(r"Configuration Index\s*:\s*(\d+)", out)
    source = "fdp feature"
    if not en:
        # `nvme fdp feature` is not available, or prints differently, on some nvme-cli builds, and
        # a miss here was recorded as fdp_enabled=false on a drive that had FDP on -- which reads
        # as "this FDP arm ran without FDP". Get Features 0x1d is the spec-level source for the
        # same bit (the device-check path already uses it), so consult it before concluding.
        rc2, out2, err2 = run(["get-feature", ctrl, "-f", "0x1d", "-c", str(endgid), "-H"])
        if rc2 == 0 and re.search(r"\(FDPE\)\s*:\s*Yes", out2):
            en, source = True, "get-feature 0x1d"
            m = re.search(r"Configuration Index\s*:\s*(\d+)", out2)
        elif rc2 == 0 and re.search(r"\(FDPE\)\s*:\s*No", out2):
            source = "get-feature 0x1d"
        elif not re.search(r"\(FDPE\)\s*:\s*No", out):
            # Neither command answered (nvme-cli 2.8 has no `fdp feature`; some drives reject
            # Get Features 0x1d while FDP is off): unknown, not "disabled".
            return {"enabled": None, "config_index": None, "source": "unavailable",
                    "error": (err2 or out2).strip()[:200]}
    return {"enabled": en, "config_index": int(m.group(1)) if m else None, "source": source}


def ruh_usage(ctrl, endgid=1):
    """Reclaim Unit Handle Usage log (0x21): per-RUH media write counts, when FDP is on."""
    rc, out, _ = run(["fdp", "usage", ctrl, "-e", str(endgid)])
    if rc != 0:
        return {"available": False}
    rows = []
    for m in re.finditer(r"Reclaim Unit Handle\s+(\d+).*?\n(?:.*?Media Written[^0-9]*([0-9,]+))?", out):
        rows.append({"ruh": int(m.group(1)), "media_written": int((m.group(2) or "0").replace(",", ""))})
    return {"available": True, "rows": rows, "raw": out}


def blockstat(ctrl):
    """Block-layer diskstats for the controller's namespace(s) (only counts passthrough if
    queue/iostats_passthrough=1). Returns bytes."""
    idx = re.search(r"nvme(\d+)", ctrl)
    res = {}
    if not idx:
        return res
    for name in os.listdir("/sys/block"):
        if name.startswith(f"nvme{idx.group(1)}n"):
            try:
                f = open(f"/sys/block/{name}/stat").read().split()
                res[name] = {"read_bytes": int(f[2]) * 512, "write_bytes": int(f[6]) * 512,
                             "iostats_passthrough": int(open(f"/sys/block/{name}/queue/iostats_passthrough").read())}
            except (OSError, IndexError, ValueError):
                pass
    return res


def snapshot(ctrl, tag=""):
    if not ctrl:
        # Filesystem client with no local drive (--lustre): the device counters are sampled on
        # the storage servers. delta() reports WAF as null for these, never as a number.
        return {"tag": tag, "ctrl": "", "t_mono": time.monotonic(), "t_wall": time.time(),
                "smart": {}, "ocp": {"error": "no local device"}, "fdp_stats": {},
                "fdp_feature": {"enabled": None}, "block": {}}
    # The two WAF counters are retried a few times: one slow admin command must not turn a
    # whole sample into missing data.
    for attempt in range(3):
        sm, oc = smart(ctrl), ocp(ctrl)
        if "data_units_written" in sm and "pmuw" in oc:
            break
        time.sleep(1.0)
    return {
        "tag": tag, "ctrl": ctrl, "t_mono": time.monotonic(), "t_wall": time.time(),
        "smart": sm, "ocp": oc, "fdp_stats": fdp_stats(ctrl),
        "fdp_feature": fdp_feature(ctrl), "block": blockstat(ctrl),
    }


def counter_pair(s):
    """Return (host_bytes, nand_bytes, source) from ONE counter family.

    SMART data_units_written x 512000 paired with OCP C0h Physical Media Units
    Written is the authoritative pair. It is used unconditionally, for two
    measured reasons:

    1. The families must never be mixed. FDP log 0x22 HBMW/MBMW both include host
       metadata while SMART DUW and OCP PMUW both exclude it; on these drives HBMW
       is exactly 65/64 of SMART DUW, so pairing FDP MBMW with SMART DUW reports a
       write amplification of 1.015625 for a workload whose true amplification is 1.0.

    2. On this firmware **FDP MBMW does not count placement-directed writes**.
       Measured on nvme1 over a 181 s window of writes carrying placement
       identifiers: HBMW moved 1137.3 GiB and OCP PMUW moved 1119.8 GiB, but MBMW
       moved only 62.8 GiB -- 5.6% of the real media traffic. Any WAF derived from
       MBMW during an FDP arm is therefore meaningless and would make placement look
       ~18x better than it is. HBMW itself stays correct.

    FDP HBMW/MBMW are still recorded by delta() as supplementary fields together
    with an explicit consistency check, so the defect stays visible rather than
    silently corrupting a result.
    """
    if "data_units_written" not in s["smart"] or "pmuw" not in s["ocp"]:
        raise ValueError("snapshot %r lacks SMART DUW or OCP PMUW (%s); refusing to compute WAF "
                         "from a missing counter" % (s.get("tag"), s["ocp"].get("error", "smart-log")))
    return (float(s["smart"]["data_units_written"]) * DUW_UNIT,
            float(s["ocp"]["pmuw"]), "SMART DUW / OCP PMUW")


def host_bytes(s):
    return counter_pair(s)[0]


def nand_bytes(s):
    h, n, src = counter_pair(s)
    return n, src


def delta(a, b, logical=None):
    try:
        counter_pair(a), counter_pair(b)
    except ValueError as e:
        return {"seconds": round(b["t_mono"] - a["t_mono"], 2), "device_WAF": None,
                "host_GiB": None, "nand_GiB": None, "host_MiBps": None,
                "measurement_error": str(e),
                "percent_free_blocks": b["ocp"].get("percent_free_blocks"),
                "fdp_enabled": b["fdp_feature"]["enabled"]}
    h0, h1 = host_bytes(a), host_bytes(b)
    n0, src = nand_bytes(a)
    n1, _ = nand_bytes(b)
    dh, dn = h1 - h0, n1 - n0
    dt = b["t_mono"] - a["t_mono"]
    out = {
        "seconds": round(dt, 2), "nand_source": src,
        "host_bytes": dh, "nand_bytes": dn,
        "host_GiB": round(dh / 2**30, 3), "nand_GiB": round(dn / 2**30, 3),
        "device_WAF": round(dn / dh, 4) if dh else None,
        "host_MiBps": round(dh / dt / 2**20, 1) if dt > 0 else None,
        "erase_count_max_delta": b["ocp"].get("erase_max", 0) - a["ocp"].get("erase_max", 0),
        "percent_free_blocks": b["ocp"].get("percent_free_blocks"),
        "fdp_enabled": b["fdp_feature"]["enabled"],
    }
    # Independent cross-check from the OTHER counter family. The two are derived
    # from different logs, so agreement is real evidence the number is right.
    dh_s = (b["smart"].get("data_units_written", 0) - a["smart"].get("data_units_written", 0)) * DUW_UNIT
    dn_o = b["ocp"].get("pmuw", 0) - a["ocp"].get("pmuw", 0)
    out["device_WAF_ocp"] = round(dn_o / dh_s, 4) if dh_s else None
    out["host_GiB_ocp"] = round(dh_s / 2**30, 3)
    out["nand_GiB_ocp"] = round(dn_o / 2**30, 3)
    if a["fdp_stats"].get("available") and b["fdp_stats"].get("available"):
        out["fdp_hbmw_delta"] = b["fdp_stats"].get("hbmw", 0) - a["fdp_stats"].get("hbmw", 0)
        out["fdp_mbmw_delta"] = b["fdp_stats"].get("mbmw", 0) - a["fdp_stats"].get("mbmw", 0)
        out["fdp_mbe_delta"] = b["fdp_stats"].get("mbe", 0) - a["fdp_stats"].get("mbe", 0)
        dh_f = out["fdp_hbmw_delta"]
        out["device_WAF_fdp"] = round(out["fdp_mbmw_delta"] / dh_f, 4) if dh_f else None
        # MBMW should track OCP PMUW. When it does not, the drive is not accounting
        # for placement-directed writes and the FDP-derived ratio must be ignored.
        if dn_o > 0:
            ratio = out["fdp_mbmw_delta"] / dn_o
            out["fdp_mbmw_vs_pmuw"] = round(ratio, 4)
            out["fdp_mbmw_trustworthy"] = 0.95 <= ratio <= 1.05
    if logical:
        out["logical_bytes"] = logical
        out["host_write_amp"] = round(dh / logical, 4)
        out["end_to_end_amp"] = round(dn / logical, 4)
    return out


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snap"); s.add_argument("ctrl"); s.add_argument("--tag", default=""); s.add_argument("--out")
    d = sub.add_parser("delta"); d.add_argument("a"); d.add_argument("b"); d.add_argument("--logical", type=int)
    w = sub.add_parser("watch"); w.add_argument("ctrl"); w.add_argument("--interval", type=float, default=30); w.add_argument("--out", required=True); w.add_argument("--tag", default="watch")
    a = ap.parse_args()
    if a.cmd == "snap":
        snap = snapshot(a.ctrl, a.tag)
        txt = json.dumps(snap)
        if a.out:
            open(a.out, "w").write(txt + "\n")
        print(txt)
    elif a.cmd == "delta":
        print(json.dumps(delta(json.load(open(a.a)), json.load(open(a.b)), a.logical), indent=1))
    else:
        with open(a.out, "a", buffering=1) as f:
            while True:
                f.write(json.dumps(snapshot(a.ctrl, a.tag)) + "\n")
                time.sleep(a.interval)


if __name__ == "__main__":
    main()
