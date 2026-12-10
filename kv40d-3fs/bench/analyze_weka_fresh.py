#!/usr/bin/env python3
"""Measure input novelty in session-local WEKA request hashes, not SSD cache misses.

No eviction, admission, output-KV, or actual tokenizer information is inferred.
Full larger chunks are grouped from ordered 64-token blocks. The final partial
block/chunk is excluded from full-chunk counts using the recorded input length.
"""
import argparse
import csv
import gzip
import hashlib
import json
import math
from collections import Counter, defaultdict
from pathlib import Path


def stats(values):
    values = sorted(values)
    if not values:
        return {"n": 0}
    return dict(n=len(values), total=sum(values), mean=sum(values) / len(values),
                zero_fraction=values.count(0) / len(values),
                **{f"p{p}": values[max(0, math.ceil(len(values) * p / 100) - 1)]
                   for p in (50, 90, 95, 99)}, maximum=values[-1])


def fresh_profile(columns, source_sha256):
    return dict(schema='weka-followup-fresh-chunks-v1', source_sha256=source_sha256,
                population='76335 follow-ups in May 27 256k corpus; main and subagent streams combined',
                unit='first-seen full input chunks per model request, partial tail excluded',
                histograms={str(size): sorted(Counter(columns[f'fresh_full_chunks{size}']).items())
                            for size in (128, 256, 512)})


def requests(session):
    timeline = []
    main_index = 0
    for entry_index, entry in enumerate(session['requests']):
        if entry['type'] == 'subagent':
            for i, request in enumerate(entry['requests']):
                timeline.append((float(request['t']), f'sub-{entry_index}', i, 'sub', request))
        else:
            timeline.append((float(entry['t']), 'main', main_index, 'main', entry))
            main_index += 1
    return sorted(timeline, key=lambda row: (row[0], row[1], row[2]))


def analyze_session(session):
    if session['block_size'] != 64 or session['hash_id_scope'] != 'local':
        raise ValueError('Expected session-local 64-token hashes')
    seen_ids, seen_model_ids = set(), set()
    seen_chunks = {size: set() for size in (128, 256, 512)}
    previous = {}
    for timestamp, stream, index, cohort, request in requests(session):
        ids = request['hash_ids']
        n_in, model = request['in'], request['model']
        if len(ids) != math.ceil(n_in / 64):
            raise ValueError('Input length does not match block count')
        novel = [i for i, h in enumerate(ids) if h not in seen_ids]
        model_novel = [(model, h) for h in ids if (model, h) not in seen_model_ids]
        row = dict(session=session['id'], stream=stream, request_index=index,
                   cohort=cohort, cold_start=int(index == 0), t=timestamp,
                   input_tokens=n_in, output_tokens=request['out'], blocks64=len(ids),
                   fresh_blocks64=len(novel), fresh_model_blocks64=len(model_novel),
                   fresh_input_tokens=sum(min(64, n_in - i * 64) for i in novel))
        prev_model, prev_ids = previous.get(stream, (None, []))
        lcp = 0
        if prev_model == model:
            for left, right in zip(prev_ids, ids):
                if left != right:
                    break
                lcp += 1
        row['suffix_blocks64_vs_previous'] = len(ids) - lcp
        for size, seen in seen_chunks.items():
            width = size // 64
            # Prefix hashes already encode earlier context; grouping ordered blocks
            # preserves chunk identity across reused prefixes and changed tails.
            keys = [(model, tuple(ids[i:i + width]))
                    for i in range(0, (n_in // size) * width, width)]
            row[f'full_chunks{size}'] = len(keys)
            row[f'fresh_full_chunks{size}'] = sum(key not in seen for key in keys)
            seen.update(keys)
        seen_ids.update(ids)
        seen_model_ids.update((model, h) for h in ids)
        previous[stream] = model, ids
        yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dataset', type=Path)
    parser.add_argument('--outdir', type=Path, required=True)
    args = parser.parse_args()
    args.outdir.mkdir(parents=True, exist_ok=True)
    groups = defaultdict(lambda: defaultdict(list))
    sha = hashlib.sha256()
    sessions = 0
    with args.dataset.open('rb') as source, gzip.open(args.outdir / 'requests.csv.gz', 'wt') as output:
        writer = None
        for line in source:
            sha.update(line)
            session = json.loads(line)
            sessions += 1
            for row in analyze_session(session):
                if writer is None:
                    writer = csv.DictWriter(output, fieldnames=list(row))
                    writer.writeheader()
                writer.writerow(row)
                phase = 'cold' if row['cold_start'] else 'followup'
                for group in ('all', row['cohort'], phase, row['cohort'] + '_' + phase):
                    for key, value in row.items():
                        if key.startswith(('fresh_', 'full_', 'suffix_', 'input_', 'output_', 'blocks')):
                            groups[group][key].append(value)
    summary = dict(schema='weka-input-novelty-v1', dataset=str(args.dataset.resolve()),
                   sha256=sha.hexdigest(), sessions=sessions,
                   quantiles='nearest rank',
                   definitions=dict(
                       fresh_blocks64='First appearance of a session-local input block ID; includes partial trailing block.',
                       fresh_full_chunks='First appearance of model + ordered full-chunk block IDs within session; excludes partial tail.',
                       followup='All except first request of each main or subagent stream; context resets remain included.',
                       caveat='Input novelty proxy, not measured L1/L2 hit rate, cache admissions, NAND writes, or newly generated output tokens.'),
                   groups={group: {key: stats(values) for key, values in columns.items()}
                           for group, columns in groups.items()})
    refs = summary['groups']['all']['blocks64']['total']
    unique = summary['groups']['all']['fresh_blocks64']['total']
    summary['ideal_session_block_reuse_fraction'] = 1 - unique / refs
    (args.outdir / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    (args.outdir / 'novelty_profile.json').write_text(
        json.dumps(fresh_profile(groups['followup'], sha.hexdigest()), indent=2) + '\n')
    print(json.dumps({key: summary[key] for key in ('sessions', 'sha256', 'ideal_session_block_reuse_fraction')}))
    for group in ('all', 'followup', 'main_followup', 'sub_followup', 'cold'):
        print(group, json.dumps(summary['groups'][group]['fresh_blocks64']))


if __name__ == '__main__':
    main()
