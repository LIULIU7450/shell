#!/usr/bin/env python3
"""Check that a kv40d MP40 run recorded everything the paper needs (written 2026-12-07).

    check_run.py <outdir> <name> [--no-drive]   e.g. check_run.py results/mp MP40_XFS_conv_vq2
    --no-drive: the drives are on other hosts (3FS, Lustre); skip latency, bytes and smart.

Prints one PASS/WARN/FAIL line per item and exits 1 on any FAIL. Items:
  result     <name>-result.json exists, stop_reason done/volume, drained
  curve      <name>-curve.tsv: rows, no gap longer than 3 periods, host GiB matches result.json
  models     <name>-models.tsv: one row per model per curve row (the per-model series)
  t0         run.log carries the curve's start epoch (maps wall-clock logs to host GiB)
  latency    <name>/io_latency.txt: timed write commands (@w_n) over issued (@w_cmds), overall and
             per minute; no 'Map full' in logger_errors.log. The first MP40 pair timed 4.6-8.9%.
  bytes      bytes issued per stream (@w_blocks) against the drive's host writes
  smart      <name>/raw_<name>.jsonl present, median sample interval about 2 s
  lifetime   <name>/lifetime/*.lifetime.tsv: S lines against the run's newly stored L2 objects,
             D lines present, every line parses
"""
import glob, json, os, re, statistics, sys

NODRIVE = "--no-drive" in sys.argv   # drive on other hosts (3FS, Lustre): latency/bytes/smart there
argv = [x for x in sys.argv[1:] if x != "--no-drive"]
out_dir, name = argv[0], argv[1]
run = os.path.join(out_dir, name)
bad = []


def say(level, item, msg):
    print("%-4s %-9s %s" % (level, item, msg))
    if level == "FAIL":
        bad.append(item)


def need(path, item):
    if not os.path.exists(path):
        say("FAIL", item, "missing " + path)
        return False
    return True


res = {}
p = os.path.join(out_dir, name + "-result.json")
if need(p, "result"):
    res = json.load(open(p))
    ok = res.get("stop_reason") in ("done", "volume") and res.get("drained")
    # a STOP file ends a run early on purpose: drained output is complete, but partial
    lvl = "PASS" if ok else ("WARN" if res.get("stop_reason") == "manual" and res.get("drained") else "FAIL")
    say(lvl, "result", "stop_reason=%s drained=%s host_GiB=%s WAF=%s" % (
        res.get("stop_reason"), res.get("drained"), res.get("host_GiB"), res.get("device_WAF")))

nrows = 0
p = os.path.join(out_dir, name + "-curve.tsv")
if need(p, "curve"):
    rows = [l.rstrip("\n").split("\t") for l in open(p)][1:]
    nrows = len(rows)
    el = [float(r[0]) for r in rows]
    gaps = [b - a for a, b in zip(el, el[1:])]
    per = statistics.median(gaps) if gaps else 0
    big = [g for g in gaps if g > 3 * per]
    host = float(rows[-1][2]) if rows else 0
    match = res.get("host_GiB") and abs(host / res["host_GiB"] - 1) < 0.02
    say("PASS" if rows and not big and match else "WARN", "curve",
        "%d rows, period %.0f s, %d gaps > 3 periods, last host %.0f GiB" % (nrows, per, len(big), host))

p = os.path.join(out_dir, name + "-models.tsv")
if need(p, "models"):
    m = [l.split("\t") for l in open(p)][1:]
    nmod = len({r[2] for r in m})
    say("PASS" if nmod and len(m) >= nmod * nrows else "FAIL", "models",
        "%d rows for %d models (curve rows %d)" % (len(m), nmod, nrows))

p = os.path.join(run, "run.log")
if need(p, "t0"):
    say("PASS" if "t0 epoch" in open(p, errors="replace").read() else "FAIL", "t0", "curve start epoch in run.log")

p = os.path.join(run, "io_latency.txt")
if NODRIVE:
    say("SKIP", "latency", "--no-drive: collect on the storage nodes (HOWTO)")
elif need(p, "latency"):
    tot, timed, blocks = [], [], 0
    for line in open(p, errors="replace"):
        if line.startswith("=== "):
            tot.append(0); timed.append(0)
        elif line.startswith("@w_cmds[") and tot:
            tot[-1] += int(line.split(": ")[1])
        elif line.startswith("@w_n:") and timed:
            timed[-1] += int(line.split()[1])
        elif line.startswith("@w_blocks["):
            blocks += int(line.split(": ")[1])
    cov = sum(timed) / max(1, sum(tot))
    mins = [n / t for t, n in zip(tot, timed) if t > 10000]
    low = sum(1 for c in mins if c < 0.9)
    err = os.path.join(run, "logger_errors.log")
    full = sum(1 for l in open(err, errors="replace") if "Map full" in l) if os.path.exists(err) else -1
    say("PASS" if cov >= 0.95 and full == 0 else "FAIL", "latency",
        "timed %.1f%% of write commands; %d of %d busy minutes below 90%%; 'Map full' lines %d" % (
            100 * cov, low, len(mins), full))
    if res.get("host_GiB"):
        r = blocks * 4096 / 2**30 / res["host_GiB"]
        say("PASS" if abs(r - 1) < 0.02 else "WARN", "bytes",
            "bytes issued per stream sum to %.3f x the drive's host writes" % r)

p = os.path.join(run, "raw_%s.jsonl" % name)
if NODRIVE:
    say("SKIP", "smart", "--no-drive: waf.py watch on each storage node (HOWTO)")
elif need(p, "smart"):
    ts = []
    with open(p, errors="replace") as f:
        for i, line in enumerate(f):
            if i > 2000:
                break
            mt = re.search(r'"t_wall"\s*:\s*([0-9.]+)', line)
            if mt:
                ts.append(float(mt.group(1)))
    iv = statistics.median([b - a for a, b in zip(ts, ts[1:])]) if len(ts) > 2 else float("nan")
    say("PASS" if iv == iv and iv <= 5 else "WARN", "smart", "%.1f MB, median interval %.1f s" % (
        os.path.getsize(p) / 1e6, iv))

files = glob.glob(os.path.join(run, "lifetime", "*.lifetime.tsv"))
if not files:
    say("FAIL", "lifetime", "no lifetime log in %s/lifetime (LMCACHE_LIFETIME_LOG_DIR unset?)" % run)
else:
    n = {"S": 0, "A": 0, "D": 0}
    junk = 0
    for fp in files:
        with open(fp, errors="replace") as f:
            for line in f:
                parts = line.split("\t")
                if len(parts) == 4 and parts[1] in n:
                    n[parts[1]] += 1
                else:
                    junk += 1
    want = (res.get("store") or {}).get("original_l2_newly_stored_objects")
    ok = n["S"] > 0 and junk == 0 and (not want or abs(n["S"] / want - 1) < 0.01)
    # a run shorter than one region (13,589 GiB) never evicts: no D lines is then expected
    evicts = (res.get("host_GiB") or 0) > 14000
    level = "PASS" if ok and (n["D"] > 0 or not evicts) else "FAIL"
    if level == "PASS" and n["D"] == 0:
        level = "WARN"
    say(level, "lifetime", "S %d (run stored %s new L2 objects), A %d, D %d, bad lines %d" % (
        n["S"], want, n["A"], n["D"], junk))

print("check_run:", "OK" if not bad else "FAILED: " + ", ".join(bad))
sys.exit(1 if bad else 0)
