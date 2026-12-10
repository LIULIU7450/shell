# kvlab 40d → Tether replay: design (2026-12-01)

Goal: replace (or complement) the 15 short benchmark recordings with real production agent traffic
(WEKA kvlab, 40-day capture) and replay it through LMCache onto the FDP drives, as one LMCache MP
server with several vLLM front ends. Not yet in the paper.

## Decisions taken (with the user, 2026-12-01)

| topic | decision | why |
|---|---|---|
| trace | kvlab `replay-40d-oct14-337a03810637` (`/home/cdk/ext-data/kvlab-40d/layer.tgz`, sha256 9f9476958fe8...) | hashes are stable across requests in 40d; in 160d the early months (May-) change message hashes between requests, so prefix reuse cannot be recovered there (use 160d only for provider-side counts) |
| KV size | ONE size for every model: Qwen3-8B, bf16, 147,456 B/token (256-token chunk = 36 MiB) | Claude KV sizes are unknown; per-tier guesses (haiku/sonnet/opus) have no basis. A uniform size k is equivalent to a choice of cache capacity in tokens, so sensitivity = rerun with another uniform size (e.g. 504 KiB/token), never per-model guesses |
| memory tiers | NO GPU prefix-cache stage; the LMCache L1 (host DRAM) stands for the whole memory tier | simpler, one assumption (L1 size). L1 hits cost no data copy in the replay (lock/unlock only) |
| deployment | ONE LMCache MP server (one StorageManager, one fs L2 adapter, one L1) fed by all models' traffic, merged in time order | this is how MP mode is deployed: one server, several vLLM engines in front |
| tenant / stream unit | the MODEL. Not sub-agents, not sessions | vLLM/LMCache do not know a request is a sub-agent; sub-agents are hundreds per model and their kinds are not recoverable from hashes; per-session salts break cross-session prefix sharing and give no lifetime separation |
| how the model is carried | each model pool is a TENANT: `cache_salt` = `<model>:<fixed suffix>` (one salt per model; 40d is one organisation, so the suffix is constant) | cache_salt is vLLM's tenant-isolation field; upstream raw_block places by the salt prefix before ':' (cache_salt_prefix policy), so `<placement group>:<tenant>` is the upstream convention. Models never share KV, so a per-model salt loses no reuse. The fs adapter maps salts to streams with its own `b<app>_<bucket>` form: either align it to the ':' prefix rule (few lines, changes Table 1) or let the converter emit the fs form |
| capacity per model | MAIN: per-model quotas (upstream `QuotaManager` per salt + `IsolatedLRU`), i.e. an operator's cache budget per model pool. Run 2-3 quota policies: volume-proportional, equal, floor + proportional. BASELINE: no quotas, one global LRU | quotas give each model its own turnover rate; conv mixes those rates in one reclaim unit, per-model streams separate them (same mechanism as the paper's per-app regions). Under a global LRU or proportional quotas all models age alike and the FDP gain is expected to be small; under equal quotas opus-5 (30% of writes) turns over fast and small models barely evict. Showing several policies avoids "picked the policy that wins": the claim becomes "the more the operator's quotas differ from traffic shares, the larger the FDP gain". Pick the drive runs from an offline estimate first |
| streams | one stream per model salt. 10 models: raw 15 / XFS 14 / Lustre (metadata on default handle) 15 -> 10 used; Lustre with ZFS metadata on 1-8 -> 8 (merge fable-5, haiku-5-5, opus-4-7 = 1.4%) | no meaningful split inside a model without client cooperation; hashing a model over several streams gives no lifetime separation and opens more reclaim units |
| synthetic objects | none | 40d has ~391-420 TB of new KV (at 144 KiB/token), more than one 240,000 GiB arm |

## Models in 40d (new-KV share at one KV size)

opus-5 30.1%, fable-5-1 21.8%, opus-5-5 21.7%, sonnet-5 12.8%, haiku-4-5 7.7%, opus-4-8 2.3%,
sonnet-5-5 2.3%, fable-5 0.7%, haiku-5-5 0.6%, opus-4-7 0.03%
(`/home/cdk/ext-data/kvlab-40d/by_model_role.csv`; per role: main 74%, sub-agent 26%).

## Converter (to write: `/home/cdk/ext-data/tools/kvlab_to_lct.py`)

1. Stream `replay.jsonl` (header line, one session per line, index line last). Collect every
   request of every instance with (ts, model, prompt blocks = system blocks, tools, messages with
   hash and tokens). Sort all requests by ts (sessions interleave as in production).
2. Chunking: tokens flow through the blocks in order; a chunk closes every 256 tokens; chunk key =
   blake2b(prev key, block hash, index in block), seeded per model. The trailing partial chunk is
   not stored (LMCache default). This keeps prefix reuse at chunk granularity.
3. Per request emit, as LMCache MP storage-level records (same schema as the existing .lct
   recordings, written with `lmcache.v1.mp_observability.trace.format.encode_record` like
   `bench/clone_real_trace.py`):
   - `submit_prefetch_task` with all prompt chunks (PREFIX trim: the cache serves the longest
     found run),
   - `reserve_write` + `finish_write` for all prompt chunks. LMCache grants only absent keys, so
     hits are skipped and a chunk evicted earlier is stored again after its miss (recompute).
   ObjectKey: model_name = the model, cache_salt = `b<m>_0` (m = model index; the fs adapter's
   bucket-salt form pins the stream to start + 0 of that salt's range), object_group_id = 0.
4. Timing: no sleeping; records in ts order, replayed as fast as the harness goes. Lifetimes are
   then measured in data written in between (what FDP sees), not wall time.
5. `--check`: per-model new chunks x 256 x 147,456 B must match by_model_role.csv (hash method)
   within a few %, and the provider's cache_creation_tokens within ~10%.
6. Output size: ~358 M chunk lookups over 40 d. The replay loads a trace into memory (52 MB trace
   ~ 240 MB RSS), so split the output into time segments (e.g. one per day) and replay them as
   consecutive generations of ONE instance (state must carry over: same base_path, recover existing
   files on, which the adapter already supports).

## Harness changes (small)

- One replay instance (not one per app), fed the segments in order; FDP_FRESH_KV off.
- Main runs: `eviction_policy: IsolatedLRU` and a quota for every model salt via the
  StorageManager's QuotaManager (`set_quota(salt, bytes)`). An unregistered salt has limit 0 and
  is wiped entirely: register all of them before the first store. Baseline: global `LRU`, no quotas.
- Before any drive run: offline estimate (cache simulation of 40d -> per-chunk write and evict
  times -> simple FTL model with the PM1763 geometry, 15.36 TB, RU 40.2 GiB, greedy GC) of conv vs
  per-model streams for each quota policy; validate the model on the 15-app arms' measured WAF.
- Adapter config: `use_fdp`, `fdp_hint_source: cache_salt`, one stream per salt (bucket salts make
  the mapping deterministic); conventional arm = same with use_fdp false.
- Throughput: the replay main thread spent 54% generating synthetic payloads + SHA-256 and 20%
  verifying read-backs (`result.json` of C-LUS arms); both disappear here. Still ONE process feeds
  everything: measure in the smoke whether it can drive the drive; if not, the next step is a
  real MP server process with several client processes (much larger change).

## Open items

1. L1 size: client 210 has 1 TiB DRAM, 207 has 2 TiB. `kvlab_tiers.py` gives LMCache lookups,
   L1 hits and an upper bound of drive reads per L1 size (row gpu_GB_per_model = 0).
2. Optional extra split inside large models by chunk position (system/tools prefix vs recent
   turns) - engine-known, needs a lifetime-by-position check on 40d first.
3. Data licence: the kvlab README gives none for the captures (code is Apache-2.0). Check before
   the paper uses it.

## Validation order

converter `--check` -> L1-size table -> 2,000 GiB smoke (one instance, quotas, streams per
model visible in io_latency.txt) -> conv + FDP pair at 240,000 GiB.

## Analyses already done (files)

| what | file |
|---|---|
| 40d / 160d corpus statistics (hash-chain new KV, lifetimes, live peak; 160d hash part invalid) | `kvlab-40d/stats.json`, `kvlab-160d/stats.json`, tool `tools/kvlab_stats.py` |
| per model x role volume and reuse span | `kvlab-40d/by_model_role.csv`, `tools/kvlab_by_group.py` |
| sub-agents per model, kinds, concurrency | `tools/kvlab_subagents.py` (output in the session log) |
| reuse span of our 15 recordings (0.1-2.8 min long; spans mostly < 1 s) | `our15_reuse_span.csv`, `tools/lct_reuse_span*.py` |
| memory-tier traffic per GPU/L1 size and KV size | `kvlab-40d/tiers.csv`, `tools/kvlab_tiers.py` |

Lifetime here = reuse span: first use of a chunk to its last reuse (policy independent). The
paper's Table 4 'Life' is residency on the SSD (store to eviction) and must not be compared 1:1.

## Status 2026-12-01

- Converter written: `tools/kvlab_to_lct.py` (`--hours`, `--start`, `--chunk`, `--check`).
- BUG FOUND AND FIXED: the capture's per-block token counts jitter between requests for the same
  block hash (69,017 of 73,587 repeated hashes in the first 400 sessions). Chunk boundaries then
  shift and prefix reuse vanishes (55% new chunks vs the provider's 3.2%). The converter now fixes
  each hash's token count at its first occurrence: 2.6% new on the same sample.
- First 24 h converted: `kvlab-40d/lct-day1/` (2.9 GB, 6 models present: opus-5, fable-5-1,
  sonnet-5, haiku-4-5, opus-4-8, fable-5; 7.82 M chunk lookups, 0.23 M new chunks = 3.0%,
  8.1 TB new KV); `--check` OK for all six.
- Decided with the user: EQUAL per-model quotas (main); run as one harness instance per model
  (equivalent under isolated quotas; only L1 is split per model). Functional check on 215's
  PM1753 (non-FDP use is fine for development); final runs on PM1763 (raw, XFS, Lustre).
- Harness gap: the replay repeats one trace in passes; 40d needs consecutive day segments.

## Host baseline (user, 2026-12-01)

All stacks are sized to 215/217 (1,003 GiB RAM): LMCache L1 = 800 GB total on every host
(also on 207, which has 2 TiB, so the stacks compare under the same memory), /dev/shm raised to
900G (LMCache's L1 is a POSIX shm segment, /dev/shm/lmcache_l1_pool_<pid>; the default tmpfs
limit is half of RAM = 502G, and an L1 larger than that makes O_DIRECT writes from L1 fail with
EFAULT "Bad address" once L1 fills - seen in KV40D_SMOKE5, 19,535 errors on the 151 GiB
instance). `mount -o remount,size=900G /dev/shm` is not persistent across reboots.
Consequence: one MP server with one shared 800 GB L1 (per-model instances would need ~1 TB of
L1 for the 10 models, each sized to its largest prompt, up to 137 GB at 144 KiB/token).
