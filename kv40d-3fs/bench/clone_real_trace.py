#!/usr/bin/env python3
"""Clone a real captured LMCache trace into N independent tenants.

The captured traces are faithful but each covers one GPU's working set (about 80-105 GiB of
distinct objects). One 7.68 TB drive needs a far larger live set before the FTL has to garbage
collect, so this rewrites every ObjectKey's chunk hash with a per-tenant suffix. Sharing and
reuse *within* a tenant are preserved exactly, byte for byte; different tenants become disjoint
object populations, which is what independent model servers sharing one drive actually look like.

Everything else in the trace - operation order, timing, layouts, object sizes, the store/lookup
mix, the real re-store churn - is passed through untouched.

Tenants are emitted back to back by default: all of tenant 0, then all of tenant 1. --interleave
round-robins them instead, which is what lets the replay hold several FDP reclaim units open at
once; see interleave() for why that changes what the device actually does.
"""
import argparse, hashlib, itertools, json, os, struct, sys, time
from collections import Counter

os.environ.setdefault("LMCACHE_DISABLE_BANNER", "1")
import torch  # noqa: E402
from lmcache.v1.distributed.api import ObjectKey, PrefetchRequestSpec  # noqa: E402
from lmcache.v1.mp_observability.trace.reader import TraceReader  # noqa: E402
from lmcache.v1.mp_observability.trace.codecs import decode_args, encode_args  # noqa: E402
from lmcache.v1.mp_observability.trace.format import (  # noqa: E402
    FORMAT_VERSION, MAGIC, TRACE_SCHEMA_VERSION, Header, Record,
    encode_header, encode_record,
)

LEN = struct.Struct(">I")


# Placeholder in --cache-salt-rotate for "this bucket carries no salt". A comma list cannot hold
# an empty entry, and an empty cache_salt is what makes the fs adapter write without a directive.
NO_SALT = "~"


def remap(obj, salt, cache, cache_salt=None):
    """Rewrite chunk hashes inside any argument value the codecs can carry.

    When cache_salt is given it replaces the key's cache_salt, which is what the
    raw_block L2 adapter buckets on for FDP placement (fdp_data_placement_policy
    cache_salt_prefix reads the text before the ':' separator). Captured traces
    carry no cache_salt, so without this every tenant lands in one bucket and one
    placement identifier, and FDP has nothing to separate.
    """
    if isinstance(obj, ObjectKey):
        h = cache.get(obj.chunk_hash)
        if h is None:
            h = hashlib.sha256(obj.chunk_hash + salt).digest()
            cache[obj.chunk_hash] = h
        if isinstance(cache_salt, str) and cache_salt.startswith("\0session:"):
            # One bucket per session. object_group_id is the recorder's session identity when the
            # server ran with --separate-object-groups; deriving the bucket from it keeps every
            # object of a session in one reclaim unit, which is what a per-session placement policy
            # means on the device.
            nbuckets = int(cache_salt.split(":", 1)[1])
            cache_salt = "b%03d:s%d" % (obj.object_group_id % nbuckets, obj.object_group_id)
        elif isinstance(cache_salt, (list, tuple)) and cache_salt:
            # Deterministic per-OBJECT bucket. cache_salt is part of ObjectKey identity, so a
            # reserve_write and its finish_write must resolve to the same salt or they become
            # different keys and the store never unlocks.
            cache_salt = cache_salt[h[0] % len(cache_salt)]
            if cache_salt == NO_SALT:
                cache_salt = ""         # unsalted: the fs adapter then issues no stream directive
        return ObjectKey(chunk_hash=h, model_name=obj.model_name, kv_rank=obj.kv_rank,
                         object_group_id=obj.object_group_id,
                         cache_salt=obj.cache_salt if cache_salt is None else cache_salt)
    if isinstance(obj, PrefetchRequestSpec):
        return PrefetchRequestSpec(
            keys=[remap(k, salt, cache, cache_salt) for k in obj.keys],
            group_layout_descs=obj.group_layout_descs,
            num_kv_readers=obj.num_kv_readers, policy=obj.policy,
            attn_desc=obj.attn_desc, mode=obj.mode)
    if isinstance(obj, list):
        return [remap(x, salt, cache, cache_salt) for x in obj]
    if isinstance(obj, tuple):
        return tuple(remap(x, salt, cache, cache_salt) for x in obj)
    if isinstance(obj, dict):
        return {k: remap(v, salt, cache, cache_salt) for k, v in obj.items()}
    return obj


def stream_sources(srcs):
    """One streaming pass over every source, yielding (qualname, encoded_args) pairs."""
    for src in srcs:
        r = TraceReader(src)
        try:
            for rec in r.records():
                yield rec.qualname, rec.args
        finally:
            r.close()


def source_factory(srcs, interleave):
    """Return a zero-argument callable that hands out a fresh pass over the sources.

    Sequential emission finishes one tenant before starting the next, so each tenant can just
    re-open the files and stream them, exactly as before - the sources stay on disk. Interleaving
    has all N tenants positioned in the same file at the same time, which a streaming reader
    cannot do, so there the sources are read once into one shared list that every tenant replays.
    What is held is the *encoded* args, byte for byte as they sit in the file; the decoded form is
    rebuilt per tenant on the fly, since remap() has to rewrite it per tenant anyway. That copy is
    the only unbounded-ish allocation here and it does not grow with --tenants: measured on
    rec197-chunk256.lct (52 MB, 4307 records) it costs about 240 MB of RSS, the same at 8 tenants
    as at 128, and it replaces 128 re-reads of the file.
    """
    if not interleave:
        return lambda: stream_sources(srcs)
    records = list(stream_sources(srcs))
    return lambda: iter(records)


def _identity(key, chunk_hash=None):
    """Identity of an ObjectKey for finish-budget accounting, ignoring cache_salt.

    cache_salt is rewritten uniformly by this tool, so it carries no information here; every
    other field distinguishes one reservation from another and must be part of the key.
    """
    return (chunk_hash if chunk_hash is not None else key.chunk_hash,
            key.model_name, key.kv_rank, key.object_group_id)


def tenant_stream(a, tenant, make_source, finish_budget, ctr):
    """Yield (qualname, encoded_args) for one tenant, in captured order.

    One generator per tenant, advanced a single record at a time, is what makes interleaving
    possible without buffering anything: the per-tenant state - the chunk-hash remap cache and
    the per-key reserve budget - lives in the generator frame, so a tenant's own ordering (a
    reserve_write before its matching finish_write) survives untouched no matter how the global
    order is woven. Counters that belong to the output file as a whole - records in, dropped
    reserves, reserved keys, distinct store objects - accumulate in the shared ctr dict as
    records are produced, which is what keeps --max-reserve-keys a cap on the whole file rather
    than a per-tenant one.
    """
    salt = ("|tenant%04d" % tenant).encode()
    cache_salt = None
    rotate = [x for x in a.cache_salt_rotate.split(",") if x] if a.cache_salt_rotate else []
    per_tenant = [x for x in a.cache_salt_per_tenant.split(",") if x] \
        if a.cache_salt_per_tenant else []
    if per_tenant:
        cache_salt = per_tenant[(tenant - a.tenant_offset) % len(per_tenant)]
    elif rotate:
        cache_salt = rotate             # remap() picks per object, keyed on the remapped hash
    elif a.cache_salt:
        cache_salt = a.cache_salt
    elif a.cache_salt_per_session > 0:
        cache_salt = "\0session:%d" % a.cache_salt_per_session
    elif a.cache_salt_buckets > 0:
        cache_salt = "b%03d:tenant%04d" % (tenant % a.cache_salt_buckets, tenant)
    cache = {}
    # Counter, not dict: a reserve_write whose key never receives a matching finish_write is
    # absent from the budget, and dict() raises KeyError on it. Real engine recordings do
    # contain abandoned reservations, so the default-0 behaviour is required here.
    budget = Counter(finish_budget) if finish_budget is not None else None
    # The budget bounds how MANY times a key may be reserved; it says nothing about ORDER. A
    # recording of "reserve K, reserve K, finish K, finish K" satisfies a budget of 2 and still
    # hands the replay two reservations for one key before either finishes, which fresh_kv
    # rejects outright ("Original reserve precedes its previous matching finish_write") and the
    # finishes that follow then have nothing to match. Carrying the outstanding set keeps the
    # emitted stream strictly reserve-then-finish per key, which is what the replay verifies.
    outstanding = set()
    for qualname, raw in make_source():
        ctr["n_in"] += 1
        try:
            args = decode_args(raw)
        except Exception:
            continue
        if a.drop_prefetch and qualname.endswith("submit_prefetch_task"):
            continue
        if a.writes_only and (qualname.endswith("read_prefetched_results.__enter__")
                              or qualname.endswith("read_prefetched_results.__exit__")
                              or qualname.endswith("finish_read_prefetched")):
            continue
        args = remap(args, salt, cache, cache_salt)
        if a.skip_l2_lookups and qualname.endswith("submit_prefetch_task"):
            args["skip_l2"] = True
        if qualname.endswith("reserve_write"):
            ks = args.get("keys") or []
            if finish_budget is not None:
                inv = {v: k for k, v in cache.items()}
                keep = []
                for k in ks:
                    orig = _identity(k, inv.get(k.chunk_hash, k.chunk_hash))
                    if budget[orig] > 0 and orig not in outstanding:
                        budget[orig] -= 1
                        outstanding.add(orig)
                        keep.append(k)
                if not keep:
                    ctr["n_dropped"] += 1
                    continue
                ctr["n_dropped_keys"] += len(ks) - len(keep)
                ks = keep
                args["keys"] = ks
            for k in ks:
                ctr["stores"].add(k.chunk_hash)
            ctr["n_reserved_keys"] += len(ks)
        elif qualname.endswith("finish_write") and finish_budget is not None:
            inv = {v: k for k, v in cache.items()}
            ks = args.get("keys") or []
            keep = []
            for k in ks:
                orig = _identity(k, inv.get(k.chunk_hash, k.chunk_hash))
                if orig in outstanding:
                    outstanding.discard(orig)
                    keep.append(k)
            if not keep:
                ctr["n_dropped_finishes"] += 1
                continue
            ctr["n_dropped_finish_keys"] += len(ks) - len(keep)
            args["keys"] = keep
        try:
            enc = encode_args(args)
        except Exception:
            continue
        yield qualname, enc


def interleave(streams):
    """Round-robin the per-tenant streams: tenant 0 record 0, tenant 1 record 0, ...

    Once FDP is enabled, writes to one placement identifier are serialised through one reclaim
    unit handle, and a write carrying no placement directive falls into the single default
    reclaim unit. Emitting tenant 0's whole trace and then tenant 1's means exactly one bucket -
    one placement identifier, one reclaim unit - is ever open, so registering all 127 identifiers
    buys nothing and the replay tops out at the single-unit rate (~976 MiB/s on this firmware).
    That rate never outruns the controller's background reclaim, so the free-block pool refills
    faster than it drains and the run measures WAF 1.0 no matter what the placement policy does.
    Round-robining the tenants keeps every cache_salt bucket in flight at the same time, which is
    the only way a captured trace reaches the many-unit write rate the synthetic fio arms hit and
    therefore the only regime where placement can be observed at all.

    A tenant whose record stream is exhausted simply drops out of the rotation; the remaining
    tenants keep cycling among themselves.
    """
    active = list(streams)
    while active:
        nxt = []
        for s in active:
            try:
                rec = next(s)
            except StopIteration:
                continue
            nxt.append(s)
            yield rec
        active = nxt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, nargs="+", help="real captured .lct files")
    ap.add_argument("--out", required=True, help="output .lct")
    ap.add_argument("--tenants", type=int, default=1)
    ap.add_argument("--tenant-offset", type=int, default=0)
    ap.add_argument("--interleave", action="store_true",
                    help="round-robin the emitted records across tenants instead of writing one "
                         "tenant's whole trace before starting the next. Per-tenant order is "
                         "untouched; only the global order changes. Sequential emission leaves "
                         "exactly one cache_salt bucket - one FDP placement identifier, one "
                         "reclaim unit - open at a time, which serialises the replay at the "
                         "single-unit write rate and never drains the drive's free-block pool, so "
                         "the run measures WAF 1.0 whatever the placement policy is. Interleaving "
                         "keeps every bucket in flight at once. See interleave().")
    ap.add_argument("--skip-l2-lookups", action="store_true",
                    help="replay has no consumer, so objects a lookup pulls from L2 stay pinned "
                         "in L1; set this to keep L1 bounded on long runs")
    ap.add_argument("--drop-unfinished-reserves", action="store_true",
                    help="drop reserve_write keys that never get a matching finish_write. The "
                         "real engine abandons about half its reservations and frees them via the "
                         "L1 write TTL; replay compresses hours into seconds so the TTL never "
                         "fires and they leak until L1 is exhausted. An abandoned reservation "
                         "produces no device write, so removing it leaves the device-visible "
                         "workload identical.")
    ap.add_argument("--writes-only", action="store_true",
                    help="keep reserve_write, finish_write and submit_prefetch_task; drop the "
                         "read_prefetched_results enter/exit and finish_read_prefetched trio. The "
                         "captured traces contain 676 read-context enters against 427 finish-reads, "
                         "so replaying them leaks read locks and pins objects in L1 until stores "
                         "stall. Reads take no device write, so write amplification is unaffected.")
    ap.add_argument("--max-reserve-keys", type=int, default=0,
                    help="stop emitting after this many reserved keys. Replay allocates a memory "
                         "object per reserve_write and nothing frees it, because the engine that "
                         "would consume and release it is absent. The captured traces re-store "
                         "each key about twenty times, so one uncapped segment asks for far more "
                         "memory than the L1 tier holds. Capping keeps each segment inside L1 "
                         "while preserving the real operation order up to the cap. The cap is on "
                         "the whole output file, not per tenant, in both emission orders.")
    ap.add_argument("--drop-prefetch", action="store_true",
                    help="also drop submit_prefetch_task. --writes-only keeps prefetch submissions "
                         "but drops the read_prefetched_results exit and finish_read_prefetched "
                         "that RELEASE the read locks those submissions take, so every prefetched "
                         "object stays read-locked in L1 until L1 is exhausted and the store "
                         "pipeline stalls with 'segment wrote nothing'. For a device-write "
                         "measurement the reads issue no device writes anyway, so dropping them "
                         "removes the leak without changing the write workload.")
    ap.add_argument("--time-step", type=float, default=0.0005,
                    help="synthetic monotonic spacing between emitted records, in seconds. "
                         "StorageReplayDriver paces dispatch to these timestamps with time.sleep "
                         "and never runs ahead, so this value is a hard dispatch ceiling: the "
                         "0.0005 default caps replay at 2000 records/s no matter how fast the "
                         "device is. These timestamps are synthetic anyway (the capture's real "
                         "timing is not preserved here), so lowering this removes an artificial "
                         "throttle rather than distorting a real one. Use 0 to dispatch as fast "
                         "as the storage path allows, which is what a device-bound measurement "
                         "needs.")
    ap.add_argument("--cache-salt-rotate", default="",
                    help="comma-separated cache_salt values rotated across emitted reserve_write "
                         "records within one file, e.g. 'M0:mix,M1:mix,M2:mix'. Where --cache-salt "
                         "makes a whole file one placement bucket (so a reclaim unit holds exactly "
                         "one lifetime class), this spreads the SAME records over several buckets "
                         "so every reclaim unit receives a mix. Running one file both ways gives "
                         "two arms with byte-identical workloads that differ only in whether "
                         "placement groups by lifetime - which is the comparison that isolates the "
                         "policy from the number of open reclaim units.")
    ap.add_argument("--cache-salt-per-tenant", default="",
                    help="comma-separated cache_salt values, one per tenant of this file: the "
                         "k-th tenant (counting from --tenant-offset) gets entry k mod len. Every "
                         "key a tenant writes carries its salt, so a placement that reads the "
                         "key's own salt (fs adapter fdp_hint_source=cache_salt) groups data by "
                         "owner. Takes precedence over every other salting option.")
    ap.add_argument("--cache-salt", default="",
                    help="literal cache_salt to stamp on every emitted ObjectKey, e.g. "
                         "'L1:sub'. The raw_block adapter's cache_salt_prefix policy buckets on "
                         "the text BEFORE the ':' and maps one bucket to one FDP placement "
                         "identifier, so this is how a cohort label becomes a reclaim unit. A "
                         "salt with no ':', or an empty salt, makes the adapter issue NO "
                         "placement directive at all - it registers identifiers and then never "
                         "uses them. Overrides --cache-salt-buckets.")
    ap.add_argument("--cache-salt-per-session", type=int, default=0,
                    help="derive the cache_salt bucket from the key's object_group_id, i.e. one "
                         "bucket per SESSION, spread over this many buckets. With "
                         "--separate-object-groups the recorder gives each session its own "
                         "object_group_id, so this is the only salting mode that reflects the "
                         "real session structure of the workload rather than an artificial tenant "
                         "or per-object split. cache_salt is part of ObjectKey identity, so every "
                         "key of a session lands in the same bucket and a reserve_write and its "
                         "finish_write always agree.")
    ap.add_argument("--cache-salt-buckets", type=int, default=0,
                    help="assign each tenant a cache_salt of the form '<bucket>:<tenant>' spread "
                         "over this many buckets. The raw_block L2 adapter's cache_salt_prefix "
                         "placement policy maps one bucket to one FDP placement identifier, so "
                         "this is what lets a captured trace exercise up to 128 reclaim unit "
                         "handles. 0 leaves the captured cache_salt untouched.")
    ap.add_argument("--summary", default="")
    a = ap.parse_args()

    # Sequential emission streams the sources per tenant as it always has; interleaving needs
    # all N tenants positioned in the same source at once, so there they are read in once and
    # shared. See source_factory().
    make_source = source_factory(a.src, a.interleave)

    # Count how many times each key is FINISHED. Every key is eventually finished, but the real
    # engine reserves each key about twice as often as it finishes it, and the surplus
    # reservations are reclaimed by the L1 write TTL, which cannot fire in compressed replay.
    # Budgeting reserves per key against finishes keeps outstanding reservations bounded while
    # leaving every device-visible write in place.
    finish_budget = None
    if a.drop_unfinished_reserves:
        from collections import Counter
        finish_budget = Counter()
        for qualname, raw in make_source():
            if qualname.endswith("finish_write"):
                try:
                    for k in decode_args(raw).get("keys") or []:
                        # Key the budget on the whole ObjectKey identity minus cache_salt (which
                        # this tool rewrites uniformly). chunk_hash ALONE is not an identity:
                        # several keys can share a hash at different kv_rank, so a per-hash budget
                        # lets one key's reserves consume another's finishes. The result is a key
                        # with more reserve_write than finish_write grants, whose write lock is
                        # then never released -- reserve_write answers KEY_NOT_WRITABLE forever
                        # and the replay drops it (measured: 4 such keys -> 586 dropped
                        # reservations, 0.35% of the v4 trace).
                        finish_budget[_identity(k)] += 1
                except Exception:
                    pass

    t0m, t0w = time.monotonic(), time.time()
    fh = open(a.out, "wb")
    b = encode_header(Header(magic=MAGIC, format_version=FORMAT_VERSION, level="storage",
                             trace_schema_version=TRACE_SCHEMA_VERSION, t_mono_start=t0m,
                             t_wall_start=t0w, sm_config_json="", sm_config_digest=""))
    fh.write(LEN.pack(len(b))); fh.write(b)
    n_out = 0
    t = 0.0
    capped = False
    ctr = {"n_rot": 0, "n_in": 0, "n_dropped": 0, "n_dropped_keys": 0, "n_reserved_keys": 0,
           "n_dropped_finishes": 0, "n_dropped_finish_keys": 0, "stores": set()}
    streams = [tenant_stream(a, tenant, make_source, finish_budget, ctr)
               for tenant in range(a.tenant_offset, a.tenant_offset + a.tenants)]
    # The timestamp ladder is stamped here, on the merged stream, so it stays monotonic across
    # the whole file in either order.
    for qualname, enc in (interleave(streams) if a.interleave
                          else itertools.chain.from_iterable(streams)):
        bb = encode_record(Record(t_mono=t, t_wall=t0w + t, qualname=qualname, args=enc))
        fh.write(LEN.pack(len(bb))); fh.write(bb)
        n_out += 1
        t += a.time_step
        if a.max_reserve_keys and ctr["n_reserved_keys"] >= a.max_reserve_keys:
            capped = True
            break
    fh.close()
    s = {"out": a.out, "src": a.src, "tenants": a.tenants, "tenant_offset": a.tenant_offset,
         "cache_salt_buckets": a.cache_salt_buckets,
        # Record the rotate list too. Without it the summary shows cache_salt "" for a trace
        # that is in fact salted per object, which reads as "no FDP bucket, no directive" and
        # is exactly backwards -- APP/MIX arms are built entirely with --cache-salt-rotate.
        "cache_salt_rotate": a.cache_salt_rotate, "cache_salt": a.cache_salt, "interleave": a.interleave,
         "records_in": ctr["n_in"], "records_out": n_out,
         "distinct_store_objects": len(ctr["stores"]), "bytes_on_disk": os.path.getsize(a.out),
         "skip_l2_lookups": a.skip_l2_lookups,
         "drop_unfinished_reserves": a.drop_unfinished_reserves,
         "finish_budget_keys": len(finish_budget) if finish_budget is not None else None,
         "reserve_records_dropped": ctr["n_dropped"],
         "reserve_keys_dropped": ctr["n_dropped_keys"],
         "finish_records_dropped": ctr["n_dropped_finishes"],
         "finish_keys_dropped": ctr["n_dropped_finish_keys"],
         "writes_only": a.writes_only, "drop_prefetch": a.drop_prefetch, "reserved_keys": ctr["n_reserved_keys"], "capped": capped}
    print(json.dumps(s))
    if a.summary:
        json.dump(s, open(a.summary, "w"), indent=1)


if __name__ == "__main__":
    main()
