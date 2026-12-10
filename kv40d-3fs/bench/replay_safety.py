#!/usr/bin/env python3
"""Cooperative stop and conservative raw-slot admission for storage trace replay."""
import math
import time


def payload_bytes(layout):
    if layout is None:
        raise ValueError('reserve_write lacks a recorded memory layout')
    return sum(math.prod(shape) * dtype.itemsize
               for shape, dtype in zip(layout.shapes, layout.dtypes, strict=True))


def aligned_slot(payload, header=4096, align=4096):
    return header + ((payload + align - 1) // align) * align


def raw_state(sm):
    status = sm.report_status()
    for adapter in status.get('l2_adapters', []):
        core = adapter.get('core', {})
        if 'max_slots' in core:
            return core
    raise RuntimeError('Raw adapter slot accounting is unavailable')


def free_slots(state):
    return int(state['max_slots']) - int(state['next_slot']) + int(state['free_slot_count'])


class SafeReader:
    """Stop between completed write groups; reserve slot headroom before issuing stores.

    Conservatively charges every reservation, including eventual L1 hits. This can slow
    replay, but never silently drops writes to make a saturated region appear successful.
    No engine/library files are changed. The drain callback waits for MP completion.
    """
    def __init__(self, reader, sm, spec, stopped, drain, decode, timeout=60):
        self.reader, self.sm, self.spec = reader, sm, spec
        self.stopped, self.drain, self.decode = stopped, drain, decode
        self.timeout = timeout
        self.header = reader.header
        self.wait_seconds = 0.0
        self.open_keys = set()
        self.charged = 0
        self.admission_burst = 1
        if spec.get('type') == 'raw_block':
            for name in ('replay_peak_reserved_keys', 'replay_max_admission_burst_keys'):
                value = spec.get(name, 1)
                if type(value) is not int or value < 1:
                    raise ValueError(f'{name} must be a positive integer')
                self.admission_burst = max(self.admission_burst, value)
        self.budget = free_slots(raw_state(sm)) if spec.get('type') == 'raw_block' else 0

    def close(self):
        self.reader.close()

    def records(self):
        for record in self.reader.records():
            if self.stopped.is_set() and not self.open_keys:
                return
            method = record.qualname.rsplit('.', 1)[-1]
            if method in ('reserve_write', 'finish_write'):
                args = self.decode(record.args)
                keys = set(args.get('keys') or [])
                if method == 'reserve_write':
                    if self.spec.get('type') == 'raw_block':
                        size = aligned_slot(payload_bytes(args.get('layout_desc')),
                                            self.spec.get('header_bytes', 4096),
                                            self.spec.get('block_align', 4096))
                        if size > self.spec['slot_bytes']:
                            raise RuntimeError(f'Object needs slot_bytes >= {size}, configured '
                                               f'{self.spec["slot_bytes"]}; rebuild configs')
                        if self.admit(len(keys)) is False:
                            return  # Stopped while waiting; no new reservation was dispatched.
                    self.open_keys.update(keys)
                yield record
                if method == 'finish_write':
                    self.open_keys.difference_update(keys)
            else:
                yield record
        if self.open_keys:
            raise RuntimeError('Trace ended with unfinished write reservations; replay is incomplete')

    def admit(self, count):
        # A connected write group can admit more keys than its peak outstanding
        # reservations: reserve A, reserve B, finish B, reserve C, finish A/C.
        # Reserve headroom for its *total* admissions before opening the group;
        # draining while A remains write-locked would deadlock. Completed groups
        # keep their charges until drain confirms every async L2 handoff, so free
        # slots cannot be counted twice while stores are still pending.
        demand = max(count, self.admission_burst) if not self.open_keys else count
        if demand <= self.budget - self.charged:
            self.charged += count
            return True
        if self.open_keys:
            raise RuntimeError('Region cannot hold concurrent unfinished reservations; '
                               'increase the region or reduce tenants (not slot_bytes)')
        started = time.monotonic()
        if self.stopped.is_set():
            return False
        if not self.drain():
            raise RuntimeError('MP queue failed to drain while waiting for raw slots')
        deadline = time.monotonic() + self.timeout
        while True:
            if self.stopped.is_set():
                self.wait_seconds += time.monotonic() - started
                return False
            state = raw_state(self.sm)
            available = free_slots(state)
            if available >= demand:
                self.budget, self.charged = available, count
                self.wait_seconds += time.monotonic() - started
                return True
            eviction = self.spec.get('eviction', {})
            used = state['max_slots'] - available
            if (not eviction or
                used / state['max_slots'] < eviction.get('trigger_watermark', .8)):
                raise RuntimeError('Insufficient raw slots below the eviction threshold; '
                                   'lower trigger_watermark or enlarge this region')
            if time.monotonic() >= deadline:
                raise RuntimeError('L2 eviction did not reclaim raw slots within timeout')
            time.sleep(.05)
