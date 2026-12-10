#!/usr/bin/env python3
"""Convert a kvlab replay (replay-v5 jsonl, read from stdin) into LMCache storage-level traces
(.lct), one per model, plus a trace_manifest.yaml, for the Tether replay harness.

    tar -xzOf layer.tgz replay.jsonl | PYTHONPATH=<lmcache> python3 -I kvlab_to_lct.py \
        --out <dir> [--from 2026-09-05T00:00:00] [--hours 24] [--chunk 256] [--merge-below 0.5]
    PYTHONPATH=<lmcache> python3 -I kvlab_to_lct.py --check --out <dir>

Model of the cache traffic (see /home/cdk/ext-data/CONVERTER_DESIGN.md):
- A request's prompt = system blocks, tools, messages, in order. Tokens flow through the blocks;
  a chunk closes every --chunk tokens; its key chains (previous key, block hash, index), seeded
  per model, so prefix reuse is kept at chunk granularity. The trailing partial chunk is not
  cached (LMCache default).
- Per request, in time order: submit_prefetch_task(all prompt chunks), reserve_write(all prompt
  chunks, mode "new"), finish_write(same keys). LMCache grants only absent keys, so hits are not
  rewritten and a chunk that was evicted is stored again after its miss (recompute).
- KV layout = Qwen3-8B bf16 for every model: [2, 36, chunk, 1024] (147,456 B/token).
- ObjectKey: model_name "Qwen/Qwen3-8B" (the KV geometry), cache_salt "" (the harness assigns
  per-instance salts), object_group_id 0. Each output file is one instance of the harness.
"""
import argparse, collections, datetime as dt, hashlib, json, os, struct, sys

QN = "lmcache.v1.distributed.storage_manager.StorageManager."
BPT = 147456
KV_RANK = 16777472


def ts(s):
    s = s.rstrip("Z"); b, _, f = s.partition(".")
    return dt.datetime.strptime(b, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp() \
        + (float("0." + f[:6]) if f else 0.0)


def safe(m):
    return "".join(c if c.isalnum() else "_" for c in m)


def load(a):
    t0 = ts(a.start) if a.start else None
    reqs = []
    for line in sys.stdin:
        if line.startswith('{"_schema":"replay-index'):
            break
        o = json.loads(line)
        if "_schema" in o:
            continue
        for inst in o["instances"]:
            for r in inst["requests"]:
                t = ts(r["ts"])
                if t0 is None:
                    t0 = t
                if t < t0 or (a.hours and t >= t0 + a.hours * 3600):
                    continue
                blocks = [(b["hash"], b.get("tokens", 0)) for b in r.get("system_blocks") or []]
                tl = r.get("tools")
                if tl:
                    blocks.append((tl["hash"], tl.get("tokens", 0)))
                blocks += [(x["hash"], x.get("tokens", 0)) for x in r.get("messages") or []]
                reqs.append((t, r.get("model", "?"), o["session_id"], blocks))
    reqs.sort(key=lambda x: x[0])
    return reqs, t0


CANON = {}   # block hash -> token count first seen. The capture's per-block token counts are
             # estimates that jitter between requests for the same hash (94% of repeated hashes
             # in 40d); the jitter shifts every later chunk boundary and breaks prefix reuse
             # (55% new chunks instead of the provider's 3.2%). Fixed counts give 2.6%.


def chunks(model, blocks, C):
    key = hashlib.blake2b(model.encode(), digest_size=32).digest()
    out, carry = [], 0
    for h, tk in blocks:
        tk = CANON.setdefault(h, tk)
        tot = carry + tk
        n = tot // C
        hb = h.encode()
        for i in range(n):
            key = hashlib.blake2b(key + hb + i.to_bytes(4, "little"), digest_size=32).digest()
            out.append(key)
        carry = tot - n * C
    return out


def convert(a):
    from lmcache.v1.distributed.api import ObjectKey
    from lmcache.v1.distributed.api import MemoryLayoutDesc
    from lmcache.v1.mp_observability.trace import format as F
    from lmcache.v1.mp_observability.trace.codecs import encode_args
    import torch
    reqs, t0 = load(a)
    if not reqs:
        raise SystemExit("no requests in the window")
    # per-model volume (new chunks) decides which models stay separate
    seen = set(); vol = collections.Counter(); per_model = collections.defaultdict(list)
    for t, m, sid, blocks in reqs:
        ks = chunks(m, blocks, a.chunk)
        per_model[m].append((t, sid, ks))
        for k in ks:
            if k not in seen:
                seen.add(k); vol[m] += 1
    tot = sum(vol.values())
    keep = [m for m, v in vol.most_common() if 100.0 * v / tot >= a.merge_below]
    group = {m: (m if m in keep else "other") for m in per_model}
    layout = MemoryLayoutDesc(shapes=[torch.Size([2, 36, a.chunk, 1024])], dtypes=[torch.bfloat16])
    obj_bytes = 2 * 36 * a.chunk * 1024 * 2
    os.makedirs(os.path.join(a.out, "traces"), exist_ok=True)
    files, stats = {}, collections.defaultdict(collections.Counter)
    names = {}
    for g in sorted(set(group.values()), key=lambda g: -sum(vol[m] for m in per_model if group[m] == g)):
        names[g] = "kv40d_%s_chunk%d" % (safe(g.replace("claude-", "")), a.chunk)
        f = open(os.path.join(a.out, "traces", names[g] + ".lct"), "wb")
        h = F.Header(magic=F.MAGIC, format_version=F.FORMAT_VERSION, level="storage",
                     trace_schema_version=F.TRACE_SCHEMA_VERSION, t_mono_start=0.0,
                     t_wall_start=t0, sm_config_json="", sm_config_digest="")
        fr = F.encode_header(h); f.write(struct.pack(">I", len(fr)) + fr)
        files[g] = f
    # MP mode (one LMCache server): each model pool is a tenant. cache_salt "b0_<i>:<model>":
    # the fs adapter pins bucket i to stream start+i, raw_block groups by the prefix before
    # ":", and the L2 QuotaManager/IsolatedLRU key quotas on the whole salt.
    salt = {g: ("b0_%d:%s" % (i, names[g][len("kv40d_"):]) if a.salt_per_model else "")
            for i, g in enumerate(names)}
    merged = sorted(((t, group[m], sid, ks) for m, lst in per_model.items() for t, sid, ks in lst),
                    key=lambda x: x[0])
    stored = collections.defaultdict(set)
    for n, (t, g, sid, ks) in enumerate(merged):
        if not ks:
            continue
        keys = [ObjectKey(chunk_hash=k, model_name="Qwen/Qwen3-8B", kv_rank=KV_RANK,
                          object_group_id=0, cache_salt=salt[g]) for k in ks]
        f = files[g]; st = stats[g]
        for qn, args in (("submit_prefetch_task", dict(keys=keys, layout_desc=layout, extra_count=0,
                                                         external_request_id="kv40d-%d" % n)),
                         ("reserve_write", dict(keys=keys, layout_desc=layout, mode="new")),
                         ("finish_write", dict(keys=keys))):
            r = F.Record(t_mono=t - t0, t_wall=t, qualname=QN + qn, args=encode_args(args))
            fr = F.encode_record(r); f.write(struct.pack(">I", len(fr)) + fr)
            st[qn] += 1
        new = sum(1 for k in ks if k not in stored[g]); stored[g].update(ks)
        st["requests"] += 1; st["keys"] += len(ks); st["new_chunks"] += new; st["sessions_" + sid] = 1
    for f in files.values():
        f.close()
    # manifest in the shape fdp_workload.py reads
    lines = ["traces:"]
    summary = {}
    for g, nm in names.items():
        st = stats[g]
        ses = sum(1 for k in st if k.startswith("sessions_"))
        lines += ["- trace_id: %s" % nm,
                  "  trace_path: traces/%s.lct" % nm,
                  "  storage_class: model_%s" % safe(g),
                  "  model:", "    model_id: Qwen/Qwen3-8B", "    source_model: %s" % g,
                  "  lmcache:", "    chunk_size: %d" % a.chunk,
                  "  trace_stats:",
                  "    total_records: %d" % (3 * st["requests"]),
                  "    reserve_write_count: %d" % st["reserve_write"],
                  "    finish_write_count: %d" % st["finish_write"],
                  "    submit_prefetch_count: %d" % st["submit_prefetch_task"],
                  "    estimated_store_bytes: %d" % (st["new_chunks"] * obj_bytes),
                  "    estimated_unique_keys: %d" % st["new_chunks"],
                  "    estimated_max_object_bytes: %d" % obj_bytes,
                  "    warnings: []"]
        summary[nm] = dict(source_model=g, cache_salt=salt[g], sessions=ses, requests=st["requests"],
                           lookup_keys=st["keys"], new_chunks=st["new_chunks"],
                           new_GiB=round(st["new_chunks"] * obj_bytes / 2**30, 1))
    open(os.path.join(a.out, "trace_manifest.yaml"), "w").write("\n".join(lines) + "\n")
    meta = dict(source="kvlab replay-40d-oct14-337a03810637", window_start=t0, hours=a.hours,
                chunk=a.chunk, bytes_per_token=BPT, merge_below_pct=a.merge_below,
                merged_into_other=sorted(m for m in per_model if group[m] == "other"), traces=summary)
    json.dump(meta, open(os.path.join(a.out, "convert.json"), "w"), indent=1)
    print(json.dumps(meta, indent=1))


def check(a):
    """Re-read every .lct and recompute what convert.json claims."""
    from lmcache.v1.mp_observability.trace.reader import TraceReader
    from lmcache.v1.mp_observability.trace.codecs import decode_args
    meta = json.load(open(os.path.join(a.out, "convert.json")))
    bad = 0
    for nm, s in meta["traces"].items():
        r = TraceReader(os.path.join(a.out, "traces", nm + ".lct"))
        c = collections.Counter(); seen = set(); new = 0; order_ok = True; last = -1.0
        pending = None
        for rec in r.records():
            q = rec.qualname.rsplit(".", 1)[-1]; c[q] += 1
            if rec.t_mono < last: order_ok = False
            last = rec.t_mono
            if q == "reserve_write":
                ks = [k.chunk_hash for k in decode_args(rec.args)["keys"]]
                new += sum(1 for k in ks if k not in seen); seen.update(ks); pending = ks
            elif q == "finish_write":
                ks = [k.chunk_hash for k in decode_args(rec.args)["keys"]]
                if ks != pending: order_ok = False
                pending = None
        r.close()
        ok = (c["submit_prefetch_task"] == c["reserve_write"] == c["finish_write"] == s["requests"]
              and new == s["new_chunks"] and order_ok)
        bad += not ok
        print("%-40s %s requests=%d new_chunks=%d (%s) time-ordered+paired=%s"
              % (nm, "OK " if ok else "BAD", c["reserve_write"], new, s["new_chunks"], order_ok))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--start", default="", help="window start, UTC ISO (default: first request)")
    ap.add_argument("--hours", type=float, default=0.0, help="window length (0 = all)")
    ap.add_argument("--chunk", type=int, default=256)
    ap.add_argument("--merge-below", type=float, default=0.5,
                    help="models below this %% of new chunks in the window go into 'other'")
    ap.add_argument("--salt-per-model", action="store_true",
                    help="MP mode: cache_salt b0_<i>:<model> on every key (see design doc)")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    check(a) if a.check else convert(a)
