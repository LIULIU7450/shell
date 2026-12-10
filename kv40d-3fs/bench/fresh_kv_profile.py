"""Frozen WEKA follow-up novelty distribution used by the automatic transform.

The profile is a marginal per-request distribution. Sampling it per storage
completion is a declared synthetic mapping, not a reconstruction of requests.
"""
import bisect
import hashlib
import json
from pathlib import Path


class FreshProfile:
    def __init__(self, path=None):
        path = Path(path) if path else Path(__file__).with_name('weka_fresh_profile.json')
        raw = path.read_bytes()
        self.sha256 = hashlib.sha256(raw).hexdigest()
        self.data = json.loads(raw)
        self.tables = {}
        for size, pairs in self.data['histograms'].items():
            counts, cumulative, total = [], [], 0
            for count, frequency in pairs:
                total += frequency
                counts.append(count)
                cumulative.append(total)
            self.tables[int(size)] = counts, cumulative

    def mean(self, chunk_tokens):
        counts, cumulative = self.tables[chunk_tokens]
        previous = 0
        total = 0
        for count, end in zip(counts, cumulative):
            total += count * (end - previous)
            previous = end
        return total / cumulative[-1]

    def sample(self, chunk_tokens, seed, stream, pass_index, finish_index):
        counts, cumulative = self.tables[chunk_tokens]
        identity = ['weka-fresh-sample-v1', seed, stream, pass_index, finish_index]
        value = int.from_bytes(hashlib.sha256(json.dumps(identity).encode()).digest(), 'big')
        return counts[bisect.bisect_right(cumulative, value % cumulative[-1])]

    def chunk_tokens(self, layout):
        # The recorded source layout is [K/V, layers, tokens, flattened heads].
        # Refuse unknown layouts instead of inferring tokens from object byte size.
        if any(len(shape) != 4 or shape[0] != 2 for shape in layout.shapes):
            raise ValueError('Unsupported fresh KV layout; cannot infer chunk token count')
        sizes = {int(shape[2]) for shape in layout.shapes}
        if len(sizes) != 1:
            raise ValueError('Automatic fresh KV requires one recorded chunk size per object')
        size = sizes.pop()
        if size not in self.tables:
            raise ValueError(f'No validated WEKA fresh-chunk profile for {size} tokens')
        return size
