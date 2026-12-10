#!/usr/bin/env python3
"""Causal, verified reads through the public MP StorageManager interface.

The caller schedules these only after finish_write and any required write-completion
barrier. Reads preserve normal cache placement: this module never evicts an L1
object to manufacture an SSD read. A genuine cache miss is a valid result.
"""
import hashlib
import time
from dataclasses import dataclass

from lmcache.v1.distributed.api import PrefetchRequestSpec, TrimPolicy


@dataclass
class PendingRead:
    """One outstanding single-key lookup whose retained locks need releasing."""

    key: object
    handle: object
    found: object = None
    consumed: bool = False
    released: bool = False
    release_failed: bool = False
    keys: tuple = ()


class ReadAfterWriteError(RuntimeError):
    """Fatal read failure, with an optional handle requiring completion cleanup."""

    def __init__(self, message, *, pending=None, metrics=None):
        super().__init__(message)
        self.pending = pending
        self.metrics = metrics or {}


class ReadAfterWriteTimeout(ReadAfterWriteError):
    """Completion is still pending; stop issuing work and drain this handle."""


class ReadVerificationError(ReadAfterWriteError):
    """The retrieved bytes did not match the successful write's digest."""


def cleanup_pending_read(sm, pending, timeout):
    """Wait for an outstanding read and release its retained locks exactly once.

    Return False when the timeout expires without completion. The caller must
    retain ``pending`` and retry during its bounded shutdown drain, then close the
    StorageManager if it still cannot complete. There is no public cancellation
    API, and releasing keys before their L2 load finishes could leave a later
    acquired read lock behind. A failed unlock is not retried: its effect would
    be ambiguous, so the caller must shut down this StorageManager.
    """
    if pending is None or pending.released:
        return True
    if pending.release_failed:
        raise ReadAfterWriteError(
            'Read unlock failed; close StorageManager instead of retrying an ambiguous unlock',
            pending=pending)
    if not pending.consumed:
        if not sm.wait_prefetch_status(pending.handle, timeout=max(0.0, timeout)):
            return False
        found = sm.query_prefetch_status(pending.handle)
        if found is None:
            raise ReadAfterWriteError(
                'Prefetch signalled completion but its result was unavailable', pending=pending)
        pending.found = found
        pending.consumed = True
    keys = pending.found.gather(list(pending.keys) if pending.keys else [pending.key])
    if keys:
        try:
            sm.finish_read_prefetched(keys)
        except Exception:
            pending.release_failed = True
            raise
    pending.released = True
    return True


def probe_l1_residency(sm, keys, layout):
    """Prove readable L1 hits without scheduling L2 loads or retaining locks.

    A short reserve result alone cannot distinguish a hit, write lock, or OOM.
    The public skip_l2 prefetch path supplies that distinction for mode=new.
    """
    keys = list(keys)
    if not keys:
        return set()
    spec = PrefetchRequestSpec(
        keys=keys, group_layout_descs={group: layout for group in
                                     {0, *(key.object_group_id for key in keys)}},
        policy=TrimPolicy.SPARSE)
    pending = None
    try:
        handle = sm.submit_prefetch_task(spec, skip_l2=True)
        pending = PendingRead(keys[0], handle, keys=tuple(keys))
        if not sm.wait_prefetch_status(handle, timeout=0):
            raise ReadAfterWriteError('L1-only residency probe did not complete synchronously')
        pending.found = sm.query_prefetch_status(handle)
        if pending.found is None:
            raise ReadAfterWriteError('L1-only residency probe has no completion result')
        pending.consumed = True
        indices = pending.found.get_indices_list()
        if any(index < 0 or index >= len(keys) for index in indices):
            raise ReadAfterWriteError('L1-only residency probe returned an invalid bitmap')
        resident = set(pending.found.gather(keys))
        cleanup_pending_read(sm, pending, 0)
        return resident
    except Exception as exc:
        if pending is not None and pending.consumed and not pending.released:
            try:
                cleanup_pending_read(sm, pending, 0)
            except Exception as cleanup_exc:
                raise ReadAfterWriteError(
                    f'L1 residency probe failed ({exc}); cleanup failed ({cleanup_exc})',
                    pending=pending) from exc
        raise ReadAfterWriteError(
            f'L1 residency probe failed: {exc}',
            pending=pending if pending is not None and not pending.released else None) from exc


def read_and_verify(sm, key, layout, expected_sha256, timeout):
    """Retrieve one previously finished write and verify its complete payload.

    Return L1 hits, L2 hits, misses, retrieved payload bytes, SHA256 verification
    seconds, and total read seconds (including verification). ``expected_sha256``
    is the hexadecimal digest of the exact byte_array filled at admission.

    Normal hits and verification failures release their read locks before return
    or raise. A timeout raises ReadAfterWriteTimeout with a PendingRead: the caller
    must stop dependent work, run cleanup_pending_read during its final drain,
    and close the StorageManager if the operation cannot finish. A timeout is
    never counted as a cache miss. Prefetch results are consumed only once.
    """
    if timeout < 0:
        raise ValueError('read timeout must be nonnegative')
    if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
            or any(ch not in '0123456789abcdefABCDEF' for ch in expected_sha256)):
        raise ValueError('expected_sha256 must be a hexadecimal SHA256 digest')
    expected_sha256 = expected_sha256.lower()
    started = time.monotonic()
    metrics = dict(l1_hits=0, l2_hits=0, misses=0, read_payload_bytes=0,
                   verification_seconds=0.0, read_seconds=0.0)
    # The default attention descriptor requires group 0 even when the selected
    # object's actual layout has a nonzero group id. SPARSE avoids prefix/rank
    # folding for this single independently selected storage object.
    spec = PrefetchRequestSpec(
        keys=[key], group_layout_descs={0: layout, key.object_group_id: layout},
        policy=TrimPolicy.SPARSE)
    pending = None
    try:
        handle = sm.submit_prefetch_task(spec)
        pending = PendingRead(key, handle)
        if not sm.wait_prefetch_status(handle, timeout=timeout):
            raise ReadAfterWriteTimeout(
                'Read-after-write prefetch timed out; retain its handle for shutdown drain',
                pending=pending, metrics=metrics)
        found = sm.query_prefetch_status(handle)
        if found is None:
            raise ReadAfterWriteError(
                'Prefetch signalled completion but its result was unavailable',
                pending=pending, metrics=metrics)
        pending.found = found
        pending.consumed = True
        indices = found.get_indices_list()
        if any(index != 0 for index in indices):
            raise ReadAfterWriteError('Single-key prefetch returned an invalid result bitmap',
                                      pending=pending, metrics=metrics)
        if not indices:
            pending.released = True  # No retained keys means no read locks.
            metrics['misses'] = 1
            return metrics
        metrics['l1_hits'] = len(handle.l1_found_indices)
        metrics['l2_hits'] = 1 - metrics['l1_hits']
        body_error = None
        yielded_none = False
        try:
            with sm.read_prefetched_results([key]) as objects:
                yielded_none = objects is None
                try:
                    if objects is None or len(objects) != 1:
                        raise ReadAfterWriteError(
                            'Completed prefetch did not expose its read-locked object', metrics=metrics)
                    view = memoryview(objects[0].byte_array).cast('B')
                    verify_started = time.monotonic()
                    actual_sha256 = hashlib.sha256(view).hexdigest()
                    metrics['verification_seconds'] = time.monotonic() - verify_started
                    metrics['read_payload_bytes'] = len(view)
                    if actual_sha256 != expected_sha256:
                        raise ReadVerificationError(
                            f'Read-after-write payload mismatch: expected {expected_sha256}, '
                            f'received {actual_sha256}', metrics=metrics)
                except Exception as exc:
                    # Keep the context body successful so unlock has one owner.
                    # Otherwise __exit__ failures are indistinguishable from a
                    # body exception for which the engine auto-released locks.
                    body_error = exc
        except Exception:
            if yielded_none:
                # None triggers engine-side automatic cleanup. An exit failure
                # leaves its effect ambiguous; never issue a second unlock.
                pending.release_failed = True
            raise
        if yielded_none:
            pending.released = True  # Engine auto-released its successful subset.
        # Successful context exit deliberately leaves the reservation held for
        # the caller; release it explicitly after all payload access is complete.
        cleanup_pending_read(sm, pending, 0)
        if body_error is not None:
            raise body_error
        return metrics
    except Exception as exc:
        if pending is not None and pending.consumed and not pending.released:
            try:
                cleanup_pending_read(sm, pending, 0)
            except Exception as cleanup_exc:
                raise ReadAfterWriteError(
                    f'Read-after-write failed ({exc}); lock cleanup also failed ({cleanup_exc})',
                    pending=pending, metrics=metrics) from exc
        if isinstance(exc, ReadAfterWriteError):
            exc.pending = pending if pending is not None and not pending.released else None
            exc.metrics = metrics
            raise
        raise ReadAfterWriteError(
            f'Read-after-write API failure: {exc}',
            pending=pending if pending is not None and not pending.released else None,
            metrics=metrics) from exc
    finally:
        metrics['read_seconds'] = time.monotonic() - started
