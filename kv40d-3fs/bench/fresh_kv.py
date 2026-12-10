#!/usr/bin/env python3
"""Automatic synthetic KV evolution: preserve recorded keys, append and reuse KV.

This models storage traffic from new content; it does not generate prompt tokens or
run an LLM. A frozen WEKA profile supplies novel-chunk counts per synthetic group.
Every new object is looked up at each of the next two safe completion groups.
Read identities and placement buckets match writes. All additions/readbacks wait
until original write reservations finish, avoiding L1/slot burst deadlocks.
"""
import hashlib
import heapq
import json
import threading
import time
from collections import deque

from lmcache.cli.commands.trace._dispatch import CallDispatcher, build_default_dispatcher
from lmcache.v1.distributed.api import ObjectKey
from lmcache.v1.distributed.internal_api import L2AdapterListener
from lmcache.v1.mp_observability.trace.codecs import decode_args, encode_args
from lmcache.v1.mp_observability.trace.format import Record
from replay_safety import payload_bytes
from fresh_kv_profile import FreshProfile
from fresh_kv_reads import (ReadAfterWriteError, cleanup_pending_read,
                            probe_l1_residency, read_and_verify)

SCHEMA = 'fresh-kv-v1'
PREFIX = 'bench.fresh_kv'
MARKER = b'FRESHKV1'
LIFECYCLE_SCHEMA = 'fresh-kv-auto-reuse-v2'


def identity(key):
    # Placement salts deliberately excluded: changing the placement policy must
    # not change the logical additional content offered by a paired run.
    return [key.chunk_hash.hex(), key.model_name, key.kv_rank, key.object_group_id]


def fresh_key(template, seed, stream, pass_index, finish_index, ordinal):
    recipe = [SCHEMA, seed, stream, pass_index, finish_index, ordinal, identity(template)]
    digest = hashlib.sha256(json.dumps(recipe, separators=(',', ':')).encode()).digest()
    return ObjectKey(chunk_hash=MARKER + digest[:24], model_name=template.model_name,
                     kv_rank=template.kv_rank, object_group_id=template.object_group_id,
                     cache_salt=template.cache_salt)


def fill_payload(memory_obj, key):
    """Fill the full payload with deterministic nontrivial pseudorandom bytes.

    SHAKE blocks are independently domain-separated, not a repeated small pattern.
    Payload generation CPU time is reported separately from storage completion.
    """
    view = memoryview(memory_obj.byte_array).cast('B')
    for offset in range(0, len(view), 1 << 20):
        size = min(1 << 20, len(view) - offset)
        source = b'fresh-kv-payload-v1' + key.chunk_hash + offset.to_bytes(8, 'big')
        view[offset:offset + size] = hashlib.shake_256(source).digest(size)


class FreshStats(L2AdapterListener):
    """Track fresh admissions separately from confirmed L2 store notifications."""
    def __init__(self, stopped=None, read_timeout=60, tolerate_store_failures=False):
        self.lock = threading.Lock()
        # LMCache drops a store it cannot place (raw_block: no free slot before the next 1 Hz
        # eviction pass) and carries on; a real server simply misses on that key later. With
        # tolerate_store_failures the harness does the same: the dropped key is counted, its
        # scheduled verification reads are skipped, and the run continues.
        self.tolerate_store_failures = tolerate_store_failures
        self.dropped = set()
        self.pending = {}
        self.pending_since = {}
        self.granted = {}
        self.original_pending = {}
        self.original_granted = set()
        self.original_decisions = {}
        self.original_known = set()
        self.store_tasks = {}
        self.expected = {}
        self.pending_reads = []
        self.stopped = stopped or threading.Event()
        self.read_timeout = read_timeout
        self.audit = None
        self.protected_policy = None
        self.values = dict(attempted_objects=0, l1_admitted_objects=0,
                           l1_admitted_payload_bytes=0, finished_objects=0,
                           l2_stored_objects=0, l2_stored_payload_bytes=0,
                           l2_deleted_objects=0, payload_generation_seconds=0.0,
                           allocation_wait_seconds=0.0, failed_objects=0,
                           read_attempted_objects=0, read_completed_objects=0,
                           read_l1_hits=0, read_l2_hits=0, read_misses=0,
                           read_payload_bytes=0, read_seconds=0.0,
                           read_verification_seconds=0.0, read_store_wait_seconds=0.0,
                           read_failed_objects=0, read_cancelled_objects=0,
                           eviction_skips_pending_l2=0,
                           original_l1_admitted_objects=0, original_finished_objects=0,
                           original_resident_hits=0, original_l2_completed_objects=0,
                           original_l2_newly_stored_objects=0,
                           original_l2_completed_payload_bytes=0,
                           original_l2_failed_objects=0, l2_failed_tasks=0,
                           l2_dropped_objects=0, read_skipped_dropped=0)

    def protect_pending_from_eviction(self, sm):
        """Keep admitted L1 writes until their asynchronous L2 admission completes.

        The current engine unlocks finish_write before its store worker acquires
        a read lock. Ordinary LRU can otherwise discard a fresh key in that gap.
        This owner-local harness hook adds a pending-store eligibility condition;
        it does not alter LRU ordering, L2 eviction, or completed-key retention.
        There is no public SM setter for this filter, so validate this narrow
        internal integration and fail visibly if the engine contract changes.
        """
        controller = getattr(sm, '_eviction_controller', None)
        policy = getattr(controller, '_eviction_policy', None)
        original = getattr(policy, 'get_eviction_actions', None)
        if not callable(original):
            raise RuntimeError('Cannot install pending-store L1 protection: unsupported eviction interface')
        if self.protected_policy is not None:
            if self.protected_policy is not policy:
                raise RuntimeError('FreshStats cannot protect two different storage owners')
            return
        adapters = list(sm.l2_adapters())
        if len(adapters) != 1:
            raise RuntimeError('Pending-store accounting requires exactly one L2 adapter')
        _, adapter = adapters[0]
        submit = getattr(adapter, 'submit_store_task', None)
        pop = getattr(adapter, 'pop_completed_store_tasks', None)
        if not callable(submit) or not callable(pop):
            raise RuntimeError('Unsupported L2 store completion interface')

        def submit_store(keys, objects, **kwargs):
            # kwargs: the FDP hint (request_id / user_id) this LMCache's store controller
            # forwards to FDP-capable adapters; pass it through untouched.
            task_keys = tuple(keys)
            try:
                task_id = submit(keys, objects, **kwargs)
            except Exception:
                self._complete_store(task_keys, False)
                raise
            # The owner StoreController submits and consumes results on one
            # thread. Workers may finish now, but this map is populated before
            # that controller calls pop_completed_store_tasks.
            with self.lock:
                self.store_tasks[task_id] = task_keys
            return task_id

        def pop_stores():
            completed = pop()
            for task_id, result in completed.items():
                with self.lock:
                    keys = self.store_tasks.pop(task_id, None)
                if keys is None or not callable(getattr(result, 'is_successful', None)):
                    self.stopped.set()
                    with self.lock:
                        self.values['l2_failed_tasks'] += 1
                    raise RuntimeError('Unrecognized L2 store completion; accounting is invalid')
                self._complete_store(keys, result.is_successful())
            return completed

        def actions(expected_ratio, key_eligible_filter=None, cache_salt=None):
            def eligible(key):
                # Test each candidate while the real policy selects victims.
                # A once-per-call snapshot could miss a concurrently finished key.
                with self.lock:
                    if key in self.pending or key in self.original_pending:
                        self.values['eviction_skips_pending_l2'] += 1
                        return False
                # Never call engine methods while holding the accounting lock.
                return key_eligible_filter is None or key_eligible_filter(key)
            return original(expected_ratio, key_eligible_filter=eligible, cache_salt=cache_salt)

        adapter.submit_store_task = submit_store
        adapter.pop_completed_store_tasks = pop_stores
        policy.get_eviction_actions = actions
        self.protected_policy = policy

    def _complete_store(self, keys, success):
        with self.lock:
            if not success:
                self.values['l2_failed_tasks'] += 1
                if not self.tolerate_store_failures:
                    self.stopped.set()
            for key in keys:
                size = self.original_pending.pop(key, None)
                if size is not None:
                    if success:
                        self.values['original_l2_completed_objects'] += 1
                        self.values['original_l2_completed_payload_bytes'] += size
                    else:
                        self.values['original_l2_failed_objects'] += 1
                if not success and key in self.pending:
                    self.pending.pop(key)
                    self.pending_since.pop(key, None)
                    if self.tolerate_store_failures:
                        self.values['l2_dropped_objects'] += 1
                        self.dropped.add(key)
                    else:
                        self.values['failed_objects'] += 1

    def pending_l2_count(self):
        with self.lock:
            return len(self.pending) + len(self.original_pending)

    def snapshot(self):
        with self.lock:
            return dict(self.values, pending_l2_objects=len(self.pending),
                        original_pending_l2_objects=len(self.original_pending),
                        original_unfinished_write_reservations=len(self.original_granted),
                        original_l2_deduplicated_objects=max(0,
                            self.values['original_l2_completed_objects'] -
                            self.values['original_l2_newly_stored_objects']),
                        pending_read_handles=len(self.pending_reads),
                        objects_awaiting_reuse=len(self.expected),
                        unfinished_write_reservations=len(self.granted),
                        l2_completion_ratio=(self.values['l2_stored_objects'] /
                                             self.values['l1_admitted_objects']
                                             if self.values['l1_admitted_objects'] else None),
                        l1_pending_eviction_protection=self.protected_policy is not None,
                        pending_l2_examples=[dict(key_hash=key.chunk_hash.hex(), cache_salt=key.cache_salt,
                                                  payload_bytes=size,
                                                  age_seconds=time.monotonic() - self.pending_since[key])
                                             for key, size in list(self.pending.items())[:5]])

    def on_l2_keys_stored(self, keys, sizes):
        # Raw adapter reports slot bytes in sizes (the fs adapter reports file bytes). Use the
        # admitted payload size instead, keeping metadata/padding out of the logical denominator.
        with self.lock:
            for key in keys:
                # Notifications can race after completed-task publication.
                # Count these independently; dedup is a final-drain difference.
                if key in self.original_known:
                    self.values['original_l2_newly_stored_objects'] += 1
                size = self.pending.pop(key, None)
                if size is not None:
                    self.pending_since.pop(key, None)
                    self.values['l2_stored_objects'] += 1
                    self.values['l2_stored_payload_bytes'] += size

    def on_l2_keys_accessed(self, keys):
        pass

    def on_l2_keys_deleted(self, keys):
        with self.lock:
            self.values['l2_deleted_objects'] += sum(k.chunk_hash.startswith(MARKER) for k in keys)

    def reserve_original(self, ctx, args):
        """Retry real shortfalls; only verified readable L1 keys are cache hits."""
        if self.protected_policy is None:
            raise RuntimeError('Install pending-store protection before replaying writes')
        requested = list(args.get('keys') or [])
        if len(set(requested)) != len(requested):
            raise RuntimeError('Original reservation contains duplicate object identities')
        ctx.keys_requested += len(requested)
        with self.lock:
            if any(key in self.original_granted for key in requested):
                ctx.keys_unwritable += len(requested)
                raise RuntimeError('Original reserve precedes its previous matching finish_write')
        missing = requested
        started = time.monotonic()
        deadline = started + ctx.reserve_retry_seconds
        waiting = False
        size = payload_bytes(args['layout_desc'])
        try:
            while missing:
                # Original mode=update may replace a previously finished key.
                # Wait for its earlier L2 task before starting a new generation.
                with self.lock:
                    available = [key for key in missing if key not in self.original_pending
                                 or args.get('mode', 'new') == 'new']
                granted = ctx.sm.reserve_write(**dict(args, keys=available)) if available else {}
                if set(granted) - set(available):
                    raise RuntimeError('StorageManager granted an unrequested original key')
                with self.lock:
                    for key in granted:
                        self.original_pending[key] = size
                        self.original_granted.add(key)
                        self.original_known.add(key)
                        self.original_decisions.setdefault(key, deque()).append(True)
                    self.values['original_l1_admitted_objects'] += len(granted)
                ctx.keys_granted += len(granted)
                missing = [key for key in missing if key not in granted]
                resident = (probe_l1_residency(ctx.sm, missing, args['layout_desc'])
                            if missing and args.get('mode', 'new') == 'new' else set())
                with self.lock:
                    for key in resident:
                        self.original_decisions.setdefault(key, deque()).append(False)
                    self.values['original_resident_hits'] += len(resident)
                ctx.keys_skipped_resident += len(resident)
                missing = [key for key in missing if key not in resident]
                if not missing:
                    break
                # Cooperative stop suppresses later records, not this already
                # offered reservation. Finish it with the same bounded retry
                # contract as a fresh admission, then its matching finish runs.
                if time.monotonic() >= deadline:
                    ctx.reserve_timeouts += 1
                    ctx.keys_unwritable += len(missing)
                    raise RuntimeError(f'{len(missing)} original KV reservations could not be admitted '
                                       'and were not readable L1 cache hits')
                if not waiting:
                    ctx.reserve_waits += 1
                    waiting = True
                time.sleep(min(.05, max(0, deadline - time.monotonic())))
        except ReadAfterWriteError as exc:
            if exc.pending is not None:
                self.pending_reads.append(exc.pending)
            raise
        finally:
            if waiting:
                ctx.reserve_wait_seconds += time.monotonic() - started

    def finish_original(self, ctx, args):
        requested = list(args.get('keys') or [])
        with self.lock:
            unmatched = [key for key in requested if not self.original_decisions.get(key)]
            finish = [key for key in requested if self.original_decisions.get(key)
                      and self.original_decisions[key][0]]
        # Even an invalid partially matched trace must release reservations it
        # actually acquired. Do not invoke finish_write for verified cache hits.
        if finish:
            ctx.sm.finish_write(**dict(args, keys=finish))
        with self.lock:
            for key in requested:
                decisions = self.original_decisions.get(key)
                if decisions:
                    if decisions.popleft():
                        self.original_granted.remove(key)
                        self.values['original_finished_objects'] += 1
                    if not decisions:
                        self.original_decisions.pop(key)
        if unmatched:
            raise RuntimeError(f'{len(unmatched)} original finish_write keys have no matched reservation')

    def reserve(self, ctx, args):
        keys = args['keys']
        if len(keys) != 1:
            raise ValueError('Fresh KV reservations must contain one object')
        key = keys[0]
        ctx.keys_requested += 1
        with self.lock:
            self.values['attempted_objects'] += 1
        started = time.monotonic()
        deadline = started + ctx.reserve_retry_seconds
        while True:
            granted = ctx.sm.reserve_write(**args)
            if key in granted:
                break
            if time.monotonic() >= deadline:
                ctx.reserve_timeouts += 1
                with self.lock:
                    self.values['failed_objects'] += 1
                self.stopped.set()
                raise RuntimeError('Fresh KV reservation failed; this is not an expected cache hit')
            time.sleep(.05)
        waited = time.monotonic() - started
        ctx.keys_granted += 1
        obj = granted[key]
        begun = time.monotonic()
        try:
            fill_payload(obj, key)
            checksum = hashlib.sha256(memoryview(obj.byte_array).cast('B')).hexdigest()
        except Exception:
            # Explicitly release this failed reservation without handing corrupt data to L2.
            ctx.sm.delete_l1_keys([key], force=True)
            with self.lock:
                self.values['failed_objects'] += 1
            self.stopped.set()
            raise
        with self.lock:
            size = payload_bytes(args['layout_desc'])
            self.pending[key] = size
            self.pending_since[key] = time.monotonic()
            self.granted[key] = size
            self.expected[key] = checksum
            self.values['l1_admitted_objects'] += 1
            self.values['l1_admitted_payload_bytes'] += size
            self.values['allocation_wait_seconds'] += waited
            self.values['payload_generation_seconds'] += time.monotonic() - begun

    def finish(self, ctx, args):
        key = args['keys'][0]
        with self.lock:
            if key not in self.granted:
                raise RuntimeError('Cannot finish a failed fresh KV reservation')
        ctx.sm.finish_write(**args)
        with self.lock:
            del self.granted[key]
            self.values['finished_objects'] += 1

    def read(self, ctx, args):
        key = args['key']
        with self.lock:
            if key in self.dropped:
                # LMCache dropped this store; there is nothing in L2 to verify.
                self.values['read_skipped_dropped'] += 1
                if args['last_read']:
                    self.dropped.discard(key)
                    self.expected.pop(key, None)
                return
            self.values['read_attempted_objects'] += 1
        started = time.monotonic()
        try:
            # A delayed lookup must not race an unfinished async L2 store. This
            # waits on the key's completion notification, not a timing guess.
            while True:
                with self.lock:
                    waiting = key in self.pending
                if not waiting:
                    break
                if time.monotonic() - started >= self.read_timeout:
                    raise RuntimeError(f'Fresh write {key.chunk_hash.hex()} did not reach L2 before '
                                       f'its dependent read within {self.read_timeout}s; '
                                       f'pending={self.pending_l2_count()}')
                time.sleep(.01)
            with self.lock:
                self.values['read_store_wait_seconds'] += time.monotonic() - started
                expected = self.expected[key]
            result = read_and_verify(ctx.sm, key, args['layout_desc'], expected, self.read_timeout)
            if self.audit is not None:
                self.audit.write(json.dumps(dict(schema=LIFECYCLE_SCHEMA, event='read_result',
                                                key_hash=key.chunk_hash.hex(), cache_salt=key.cache_salt,
                                                success=True, **result)) + '\n')
            with self.lock:
                self.values['read_completed_objects'] += 1
                for field in ('l1_hits', 'l2_hits', 'misses', 'payload_bytes', 'seconds', 'verification_seconds'):
                    source = field if field in ('l1_hits', 'l2_hits', 'misses', 'verification_seconds') else 'read_' + field
                    self.values['read_' + field] += result[source]
                if args['last_read']:
                    self.expected.pop(key)
        except Exception as exc:
            self.stopped.set()
            with self.lock:
                self.values['read_failed_objects'] += 1
                if isinstance(exc, ReadAfterWriteError) and exc.pending is not None:
                    self.pending_reads.append(exc.pending)
            # Driver counts handler errors and normally continues; prevent more
            # admissions after a failed dependency or unresolved prefetch.
            if self.audit is not None:
                self.audit.write(json.dumps(dict(schema=LIFECYCLE_SCHEMA, event='read_result',
                                                key_hash=key.chunk_hash.hex(), success=False,
                                                error=f'{type(exc).__name__}: {exc}')) + '\n')
            raise

    def cleanup_reads(self, sm, timeout):
        deadline = time.monotonic() + timeout
        remaining = []
        for pending in self.pending_reads:
            if not cleanup_pending_read(sm, pending, max(0, deadline - time.monotonic())):
                remaining.append(pending)
        self.pending_reads = remaining
        return not remaining


def _hint_applier():
    """The replay's FDP hint hook (object_group_id mode) when this LMCache has one.

    The fresh-KV dispatcher replaces the default reserve/finish handlers, which is where the
    patched replay feeds StorageManager.set_fdp_hints. Keep feeding it, so an object_group_id
    arm still places by its hint; tenant/mix arms place from each key's cache_salt instead and
    the replay context then carries fdp_hint_mode="none".
    """
    try:
        from lmcache.cli.commands.trace._dispatch import _apply_fdp_hint
        return _apply_fdp_hint
    except ImportError:
        return None


def make_dispatcher(fresh_stats):
    dispatcher = CallDispatcher()
    apply_hint = _hint_applier()
    baseline = build_default_dispatcher()
    def checked(handler):
        def call(ctx, args):
            try:
                return handler(ctx, args)
            except Exception:
                fresh_stats.stopped.set()
                raise
        return call
    for name in baseline.registered_qualnames():
        if name.endswith('.submit_prefetch_task'):
            # 2026-11-24: recorded lookups replay as real reads (recorded_reads.py). Only traces
            # built with fdp_workload.py --replay-reads still contain them.
            from recorded_reads import make_handler as _rec_lookup
            handler = _rec_lookup(fresh_stats)
        elif name.endswith('.reserve_write'):
            handler = fresh_stats.reserve_original
        elif name.endswith('.finish_write'):
            def handler(ctx, args):
                if apply_hint is not None:
                    apply_hint(ctx, list(args.get('keys') or []))
                return fresh_stats.finish_original(ctx, args)
        else:
            def handler(ctx, args, name=name):
                baseline.dispatch(name, ctx, args)
        dispatcher.register(name, checked(handler))
    dispatcher.register(PREFIX + '.reserve_write', checked(fresh_stats.reserve))
    def finish_fresh(ctx, args):
        if apply_hint is not None:
            apply_hint(ctx, list(args.get('keys') or []))
        return fresh_stats.finish(ctx, args)
    dispatcher.register(PREFIX + '.finish_write', checked(finish_fresh))
    dispatcher.register(PREFIX + '.read', fresh_stats.read)
    return dispatcher


class FreshReuseSchedule:
    """Bounded delayed references, retained across passes with one persistent owner."""
    def __init__(self):
        self.epoch = 0
        self.sequence = 0
        self.queue = []

    def add(self, key, layout):
        if len(self.queue) + 2 > 100000:
            raise RuntimeError('Fresh read schedule exceeded 100000 outstanding references')
        for distance in (1, 2):
            self.sequence += 1
            heapq.heappush(self.queue, (self.epoch + distance, self.sequence, key, layout, distance == 2))

    def due(self, stopped, flush=False):
        while self.queue and not stopped.is_set() and (flush or self.queue[0][0] <= self.epoch):
            yield heapq.heappop(self.queue)


class FreshKVReader:
    """Append automatically sampled fresh objects and causally ordered later reads."""
    def __init__(self, reader, seed, stream, pass_index, stopped, manifest=None,
                 profile=None, schedule=None, final_segment=True):
        if pass_index < 0:
            raise ValueError('pass_index must be nonnegative')
        self.reader, self.header = reader, reader.header
        self.seed, self.stream = seed, stream
        self.pass_index, self.stopped, self.manifest = pass_index, stopped, manifest
        self.profile = profile or FreshProfile()
        self.schedule = schedule or FreshReuseSchedule()
        self.final_segment = final_segment
        self.digest = hashlib.sha256()
        self.scheduled = self.emitted = self.emitted_reads = 0
        self.emitted_payload_bytes = 0

    def close(self):
        self.reader.close()

    def audit(self, values):
        logical = dict(values)
        logical.pop('cache_salt', None)
        self.digest.update(json.dumps(logical, sort_keys=True).encode() + b'\n')
        if self.manifest is not None:
            self.manifest.write(json.dumps(values) + '\n')

    def reads(self, record, flush=False):
        for due, sequence, key, layout, last_read in self.schedule.due(self.stopped, flush):
            self.audit(dict(schema=LIFECYCLE_SCHEMA, event='read', stream=self.stream,
                            seed=self.seed, pass_index=self.pass_index, due_group=due,
                            issued_group=self.schedule.epoch, final_tail=flush,
                            sequence=sequence, key_hash=key.chunk_hash.hex(),
                            cache_salt=key.cache_salt, last_read=last_read))
            self.emitted_reads += 1
            yield Record(t_mono=record.t_mono, t_wall=record.t_wall,
                         qualname=PREFIX + '.read',
                         args=encode_args(dict(key=key, layout_desc=layout, last_read=last_read)))

    def records(self):
        pending = {}
        additions = deque()
        last_record = None
        for index, record in enumerate(self.reader.records()):
            last_record = record
            method = record.qualname.rsplit('.', 1)[-1]
            if method == 'reserve_write':
                args = decode_args(record.args)
                for key in args.get('keys') or []:
                    pending[key] = args['layout_desc']
            yield record
            if method != 'finish_write':
                continue
            keys = decode_args(record.args).get('keys') or []
            matched = [(key, pending.pop(key)) for key in keys if key in pending]
            if matched:
                selection = hashlib.sha256(f'{self.seed}:{self.stream}:{self.pass_index}:{index}'.encode()).digest()
                template, layout = matched[int.from_bytes(selection[:8], 'big') % len(matched)]
                chunk_tokens = self.profile.chunk_tokens(layout)
                count = self.profile.sample(chunk_tokens, self.seed, self.stream, self.pass_index, index)
                additions.append((index, template, layout, count, chunk_tokens))
                self.scheduled += count
            if pending or self.stopped.is_set():
                continue
            while additions and not self.stopped.is_set():
                finish_index, template, layout, count, chunk_tokens = additions.popleft()
                self.schedule.epoch += 1
                yield from self.reads(record)
                for ordinal in range(count):
                    if self.stopped.is_set():
                        break
                    key = fresh_key(template, self.seed, self.stream, self.pass_index, finish_index, ordinal)
                    reserve = Record(t_mono=record.t_mono, t_wall=record.t_wall,
                                     qualname=PREFIX + '.reserve_write',
                                     args=encode_args(dict(keys=[key], layout_desc=layout, mode='new')))
                    finish = Record(t_mono=record.t_mono, t_wall=record.t_wall,
                                    qualname=PREFIX + '.finish_write', args=encode_args(dict(keys=[key])))
                    self.audit(dict(schema=LIFECYCLE_SCHEMA, event='write', stream=self.stream,
                                    seed=self.seed, pass_index=self.pass_index,
                                    finish_record=finish_index, group=self.schedule.epoch,
                                    ordinal=ordinal, source_key=identity(template),
                                    key_hash=key.chunk_hash.hex(), cache_salt=key.cache_salt,
                                    payload_bytes=payload_bytes(layout), chunk_tokens=chunk_tokens,
                                    sampled_chunks=count, profile_sha256=self.profile.sha256))
                    self.emitted += 1
                    self.emitted_payload_bytes += payload_bytes(layout)
                    yield reserve
                    yield finish  # Finish already-issued writes even during cooperative stop.
                    self.schedule.add(key, layout)
        if pending and not self.stopped.is_set():
            raise RuntimeError('Trace ends with unfinished original reservations; cannot safely evolve KV')
        if self.final_segment and last_record is not None and not self.stopped.is_set():
            # End-of-queue references are separately labeled: there is no claim
            # that more original model turns occurred during this final drain.
            yield from self.reads(last_record, flush=True)

    def summary(self):
        return dict(schema=LIFECYCLE_SCHEMA, automatic=True, seed=self.seed,
                    stream=self.stream, pass_index=self.pass_index,
                    profile_sha256=self.profile.sha256,
                    mapping='WEKA follow-up marginal counts sampled per matched storage completion',
                    read_group_distances=[1, 2], scheduled_objects=self.scheduled,
                    emitted_objects=self.emitted, emitted_reads=self.emitted_reads,
                    outstanding_scheduled_reads=len(self.schedule.queue),
                    emitted_payload_bytes=self.emitted_payload_bytes,
                    logical_stream_sha256=self.digest.hexdigest())
