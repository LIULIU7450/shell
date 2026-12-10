# kv40d on 3FS: replay 40 days of production agent traffic

Written 2026-12-07. Host: 210 (`/home/cdk/kv40d-3fs`). Master copy: `.64:/home/cdk/ext-data/kv40d-3fs`.

This is the workload of the paper's Q5 (Section 5.8), packaged so that the L2 tier can be a
directory on 3FS instead of XFS on one drive.

## 1. What the workload is

- **Source.** WEKA kvlab capture `replay-40d-oct14-337a03810637`, public (https://github.com/weka/kvlab,
  Apache-2.0). It covers 5 Sep to 14 Oct 2026: 3,190 sessions, 370,658 requests, ten models. It holds
  block hashes and token counts only, no text.
- **Conversion** (`tools/kvlab_to_lct.py`):
  - one LMCache storage-level trace (.lct) per model;
  - 256-token chunks keyed by prefix;
  - every model uses Qwen3-8B KV geometry (144 KiB/token, 36 MiB per chunk);
  - models under 0.5% of volume are merged into `other`.
  - Converted traces: `/opt/datasets/kv40d/kv40d-d40-mp` (160 GB). `traces/kv40d-d40-mp` is a symlink to it.
- **Replay** (`kv40d_mp_replay.py`):
  - one LMCache MP server;
  - each model is a tenant with its own cache_salt and quota (one eviction domain, IsolatedLRU);
  - L1 is 800 GiB in /dev/shm;
  - the L2 region is split in proportion to each model's new KV (`--quota volume`);
  - all ten traces run on one shared trace clock, with their recorded lookups;
  - the run ends when the trace ends.
- **What the XFS pair measured** (paper Q5, 15.36 TB PM1763, region 13,589 GiB):
  - 382 TB of host writes;
  - conventional WAF 1.21 cumulative, 1.57 over the final fifth;
  - one stream per model: 1.05 and 1.11;
  - excess media writes 82.0 vs 19.6 TB;
  - about 2.6 days per arm.

## 2. Layout on 210

| path | what |
|---|---|
| `run_mp40_3fs.sh` | the runner; `--check` first |
| `kv40d_mp_replay.py` | replay driver (the 2026-12-07 fixed harness, plus `--region-gib`, `--odirect`) |
| `check_run.py` | checks a finished run (`--no-drive` on 3FS) |
| `lmcache/` | LMCache 0.5.5 MP tree of the paper's arms, fs adapter with the lifetime log (`LMCACHE_LIFETIME_LOG_DIR`) |
| `bench/` | harness helpers (`waf.py` for the storage nodes, `fresh_kv.py`) |
| `traces/kv40d-d40-mp` | symlink to `/opt/datasets/kv40d/kv40d-d40-mp` |
| `tools/` | `kvlab_to_lct.py` (converter, `--check`), `kv40d_lifetime_sim.py` (offline cache model), `CONVERTER_DESIGN.md` |
| `results/mp/<name>/`, `logs/` | created by a run |

Python is `/home/cdk/venv/bin/python`. The runner sets `PYTHONPATH` itself; set it to `lmcache/`
for anything else, or Python may import another LMCache.

## 3. Run

The script never creates, writes or deletes anything on 3FS. You choose the directory.

```bash
cd /home/cdk/kv40d-3fs
mkdir /3fs/<your area>/kv40d-run1                    # new, empty, on the 3FS mount
./run_mp40_3fs.sh --check run1 /3fs/<your area>/kv40d-run1 13589     # writes nothing
setsid -f ./run_mp40_3fs.sh run1 /3fs/<your area>/kv40d-run1 13589 > logs/run1.out 2>&1 < /dev/null
tail -f logs/run1.log                                # progress every 30 s
touch results/mp/run1/STOP                           # optional early stop (drains, writes result.json)
```

**Arguments:** `<name> <base_dir> <region_gib>`, followed by any `kv40d_mp_replay.py` options.

**Region size.**
- 3FS's `statvfs` reports the whole cluster, so the region must be given.
- 13,589 GiB reproduces the XFS pair's quotas.
- Eviction only starts once the region is full. A region much larger than 13,589 GiB writes 382 TB with less turnover. A smaller one turns over sooner.

**`--check` verifies:**
- traces (10 .lct files);
- lmcache imports and has the lifetime log;
- the base dir is on `fuse.hf3fs`, exists and is empty;
- the region fits in 3FS free space;
- /dev/shm and memory can hold L1;
- no other replay is running;
- the name is unused;
- at least 30 GiB is free locally.

**O_DIRECT.** The adapter opens files with O_DIRECT. If the 3FS FUSE mount refuses it, the first
stores fail in `logs/<name>.log`. Rerun with `--odirect off` appended. Record which one you used;
it changes what the client page cache absorbs.

**No placement on 3FS.** Do not pass `--fdp-streams`. The adapter sets streams with
`FS_IOC_WRITE_STREAM`, which a FUSE mount does not implement. Placement on 3FS would have to be
carried by 3FS itself to its storage targets, and that is not in this code. A 3FS run is
therefore the conventional arm of this workload on 3FS.

## 4. What to collect on the storage nodes

The replay host has no drive (`--ctrl none`). `<name>-curve.tsv` therefore carries elapsed time and
trace hour, but no WAF. Collect the drive side on every storage target that holds the run's chunks:

```bash
# on each storage node, one per target drive, started before the replay and stopped after it
python3 bench/waf.py watch /dev/nvmeX --interval 30 --out kv40d-run1-$(hostname)-nvmeX.jsonl
```

`bench/waf.py` reads the counters below through the `fdp-bench` helper:
- SMART Data Units Written (host bytes);
- OCP C0h Physical Media Units Written (NAND bytes).

WAF = dNAND / dHost between two snapshots. It is per drive and covers *everything* the drive
wrote in that interval. On shared 3FS targets it includes other users' writes and 3FS's own
replication and chunk-engine traffic: note what else ran.

**Aligning time.** `run.log` prints `t0 epoch` (wall time of curve elapsed 0). The storage-node
snapshots carry wall time, so host-side progress maps onto the drive curves.

**Latency.**
- Run `io_latency.bt` on the storage nodes with `BPFTRACE_MAX_MAP_KEYS=2097152`, as
  `/root/fdp-sustained/scripts/loggers.sh` does.
- With bpftrace's default 4,096 keys, the first MP40 pair timed only 4.6-8.9% of write commands.
- On the 7.0.0-rc2 FDP kernel, filter dmesg's per-write "write with stream" line. It filled an OS disk once.

## 5. What a run leaves (host side)

| file | content |
|---|---|
| `results/mp/<name>-curve.tsv` | every 30 s: elapsed, trace hour (drive columns empty with `--ctrl none`) |
| `results/mp/<name>-models.tsv` | every 30 s, per model: keys requested/granted, L2 bytes, quota, trace hour |
| `results/mp/<name>-result.json` | stop reason, recorded-read counters, stores, per-model totals |
| `results/mp/<name>/lifetime/*.lifetime.tsv` | per object: S store / A L2 load / D delete, wall time, file, bytes (~60 M lines, ~9 GB) |
| `results/mp/<name>/run.log`, `env.txt`, `check_run.txt` | log with t0 epoch; environment and checksums; completeness check |

The lifetime log gives real per-object lifetimes, which the paper's XFS pair had to model
(`tools/kv40d_lifetime_sim.py`). Per-object lifetime in host GiB written is
`workload/lifetime/lifetime_core.py` in the paper's source data, applied to these files.

## 6. Cleaning up

The run's objects stay in `<base_dir>` (up to the region size) until you delete them. The script
does not delete them.

## 7. Rebuilding the traces (optional)

```bash
# capture from https://github.com/weka/kvlab (replay-40d-oct14-337a03810637), then:
tar -xzOf <layer>.tgz replay.jsonl | PYTHONPATH=lmcache /home/cdk/venv/bin/python -I tools/kvlab_to_lct.py \
    --out <dir> --chunk 256 --merge-below 0.5 --salt-per-model
PYTHONPATH=lmcache /home/cdk/venv/bin/python -I tools/kvlab_to_lct.py --check --out <dir>
```

`convert.json` in the trace directory records the parameters of the shipped conversion.

## 8. Validation done on 2026-12-07

- **`--check` refusals:**
  - `/3fs/stage` was refused as not empty; the script only listed it.
  - An ext4 path was refused as not 3FS.
- **Functional smoke** (`notes/smoke-20261207-*`):
  - Run on 210's local ext4, not 3FS: L1 20 GiB, region 40 GiB, `--odirect off`, stopped with STOP after 150 s.
  - Results: models.tsv 6 rows x 10 models; t0 epoch present; lifetime log S 2,658 = objects stored, A 489, D 2,071; check_run OK (the manual stop is a WARN).
  - During the drain, opus_5 ended with "557 original KV reservations could not be admitted". This is expected with a 20 GiB L1: the real runs use 800 GiB.
  - At 40 GiB the per-model quotas are tiny, and models.tsv showed L2 bytes above quota between eviction passes. Judge eviction at full scale only.
- **Not yet run on 3FS.** The first 3FS run is the first test of O_DIRECT on the FUSE mount (section 3).
