# SPDX-License-Identifier: Apache-2.0

"""Dispatcher mapping recorded ``qualname`` strings to live callables.

The recorder writes one :class:`~lmcache.v1.mp_observability.trace.format.Record`
per decorated call, tagged by the function's fully-qualified name.
The dispatcher translates those strings back into concrete calls on a
live :class:`~lmcache.v1.distributed.storage_manager.StorageManager`.

Adding support for a new traced operation is a two-line change: put
``@enable_tracing`` on the function, then register a handler here with
a matching ``qualname``.  No per-op schemas, no new event types.
"""

# Future
from __future__ import annotations

# Standard
from collections import deque
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Callable
import time

# First Party
from lmcache.logging import init_logger
from lmcache.v1.distributed.api import ObjectKey
from lmcache.v1.distributed.storage_manager import StorageManager

logger = init_logger(__name__)

#: Fully-qualified name of the ``StorageManager`` class.  Used to
#: build the qualnames of all its traced methods.  Kept as a constant
#: so tests and dispatcher registrations stay in lock-step if the class
#: is ever renamed or moved.
_SM_PREFIX = "lmcache.v1.distributed.storage_manager.StorageManager"


@dataclass
class ReplayContext:
    """State carried across dispatcher invocations during one replay.

    The driver creates exactly one ``ReplayContext`` per trace file,
    hands it to every dispatched handler, and closes the StorageManager
    when replay finishes.

    Attributes:
        sm: The live StorageManager that receives replayed calls.
        open_read_contexts: FIFO queue of
            ``read_prefetched_results`` contexts entered but not yet
            exited.  Matching ``__enter__``/``__exit__`` records are
            popped in the order they were entered for the same
            ``keys`` tuple.  A dict-of-deques keyed on
            ``tuple(keys)`` supports interleaved contexts across
            different key sets.
    """

    sm: StorageManager
    open_read_contexts: dict[tuple[ObjectKey, ...], deque[AbstractContextManager]] = (
        field(default_factory=dict)
    )
    #: Keys the trace asked to reserve, and keys the StorageManager actually granted.
    #: ``reserve_write`` returns a SHORT dict when L1 cannot allocate -- it does not
    #: raise, and ``StorageManager`` swallows the OUT_OF_MEMORY internally -- so a
    #: replay whose L1 is too small for the trace's working set silently reproduces
    #: only part of the recording while still reporting ``records_failed=0``.
    #: Counting both sides is the only way the caller can tell a faithful replay from
    #: a truncated one.
    keys_requested: int = 0
    keys_granted: int = 0
    #: Back-pressure accounting for ``reserve_write`` retries.  A replay driven at
    #: ``--time-step 0`` issues reservations orders of magnitude faster than the L2
    #: device can absorb them, so L1 fills and the shortfall is rate mismatch, not a
    #: capacity verdict.  Waiting for the eviction loop to free space reproduces the
    #: recording instead of dropping it; these count how much waiting that took.
    reserve_waits: int = 0
    reserve_wait_seconds: float = 0.0
    reserve_timeouts: int = 0
    #: Keys abandoned for lack of L1 capacity.  THIS is fidelity damage: the trace
    #: asked for a write and the replay could not perform it.
    keys_unwritable: int = 0
    #: Keys refused while L1 still had free space.  Every reserve_write in these
    #: recordings uses mode="new", and l1_manager.reserve_write answers
    #: KEY_NOT_WRITABLE for a mode="new" reservation of a key that is ALREADY
    #: RESIDENT in L1.  That is a cache hit, not a failure -- the production engine
    #: skips the same store for the same reason -- so these must NOT be counted
    #: against fidelity.
    keys_skipped_resident: int = 0
    #: Keys ``reserve_write`` has granted at least once during this replay.  Only
    #: these can be resident in L1, so only these may be counted as cache hits
    #: when a later reservation of the same key is refused.  A key that was never
    #: granted cannot already be in L1 -- its refusal is a capacity failure.
    granted_keys: set = field(default_factory=set)
    #: Seconds to keep retrying one short ``reserve_write`` before giving up and
    #: letting the shortfall show in ``keys_granted``.  0 disables back-pressure
    #: (drop-on-OOM).
    reserve_retry_seconds: float = 60.0
    #: Which identifier is handed to ``StorageManager.set_fdp_hints`` before each
    #: store, for L2 adapters whose FDP stream selection is driven by the engine's
    #: request/user id rather than by the ObjectKey (e.g. ``FSL2Adapter``, whose
    #: ``fdp_hint_source`` is ``"request_id"`` / ``"user_id"``).
    #:
    #: In production the hint arrives with the STORE request
    #: (``lmcache_driven_transfer`` -> ``set_fdp_hints``).  A trace replay calls
    #: ``StorageManager`` directly and therefore bypasses that path entirely, which
    #: leaves ``request_id=None`` and makes ``_compute_fdp_stream_id`` return 0 --
    #: every write lands on the default stream and the FDP arm becomes identical to
    #: the conventional one.  Deriving the hint from the replayed keys restores it.
    #:
    #: - ``"object_group_id"`` (default): one hint per recorded session, the closest
    #:   analogue of a per-request id that survives in the trace.
    #: - ``"cache_salt"``: use the key's cache_salt, i.e. the tenant/bucket that
    #:   ``clone_real_trace.py --cache-salt-rotate`` stamped on the objects.
    #: - ``"none"``: never call ``set_fdp_hints``.
    fdp_hint_mode: str = "object_group_id"


#: Type of a dispatcher handler: takes a :class:`ReplayContext` and an
#: already-decoded ``args`` dict (keys = parameter names, values =
#: native Python values restored by
#: :mod:`lmcache.v1.mp_observability.trace.codecs`).  Handlers return
#: nothing; any return value from the live call is discarded.
Handler = Callable[[ReplayContext, dict[str, Any]], None]


class CallDispatcher:
    """Registry mapping recorded qualnames to replay handlers.

    Handlers are plain callables — no per-op subclass hierarchy.  The
    default factory :func:`build_default_dispatcher` populates the
    registry with every v1 ``StorageManager`` operation.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def register(self, qualname: str, handler: Handler) -> None:
        """Register a handler for *qualname*.

        Args:
            qualname: Fully-qualified call-site name exactly matching
                the ``qualname`` field written by the recorder.
            handler: Callable invoked on each matching record.

        Raises:
            ValueError: If a handler is already registered for
                *qualname*.
        """
        if qualname in self._handlers:
            raise ValueError(f"handler already registered for {qualname!r}")
        self._handlers[qualname] = handler

    def has(self, qualname: str) -> bool:
        """Return ``True`` if a handler is registered for *qualname*."""
        return qualname in self._handlers

    def registered_qualnames(self) -> list[str]:
        """Return the list of currently registered qualnames.

        Returns:
            A new list of qualname strings, suitable for inspection or
            assertion in tests.
        """
        return list(self._handlers)

    def dispatch(
        self,
        qualname: str,
        context: ReplayContext,
        args: dict[str, Any],
    ) -> None:
        """Invoke the handler for *qualname*.

        Args:
            qualname: The recorded qualname.
            context: Replay context passed through to the handler.
            args: Decoded argument dict for the call.

        Raises:
            KeyError: If no handler is registered for *qualname*.  The
                driver catches this and logs a warning so unknown
                qualnames (e.g. from a future trace level) do not stop
                replay.
        """
        handler = self._handlers.get(qualname)
        if handler is None:
            raise KeyError(qualname)
        handler(context, args)


# ---------------------------------------------------------------------------
# Default handlers for v1 StorageManager operations
# ---------------------------------------------------------------------------


def _fdp_hint_key(ctx: ReplayContext, keys: list[ObjectKey]) -> str | None:
    """Derive the FDP hint string for a batch of keys, per ``fdp_hint_mode``."""
    if ctx.fdp_hint_mode == "none" or not keys:
        return None
    key = keys[0]
    if ctx.fdp_hint_mode == "cache_salt":
        return key.cache_salt or None
    return f"grp{key.object_group_id}"


def _apply_fdp_hint(ctx: ReplayContext, keys: list[ObjectKey]) -> None:
    """Forward an FDP hint to the StorageManager, if this build supports one.

    No-op on a StorageManager without ``set_fdp_hints`` (upstream builds), so the
    same replay driver works against both.
    """
    setter = getattr(ctx.sm, "set_fdp_hints", None)
    if setter is None:
        return
    hint = _fdp_hint_key(ctx, keys)
    if hint is None:
        return
    try:
        setter(request_id=hint)
    except Exception:
        logger.warning("replay: set_fdp_hints failed", exc_info=True)


def _replay_reserve_write(ctx: ReplayContext, args: dict[str, Any]) -> None:
    """Replay one ``reserve_write`` record, with accounting and back-pressure.

    The result is NOT discarded: ``reserve_write`` returns a short dict when L1
    cannot allocate, without raising, so the counts are recorded on the context and
    a shortfall becomes visible to the caller.

    A refused key is one of two things, and ``StorageManager.reserve_write`` does not
    say which (it discards ``L1Error`` and returns only the granted dict):

    * **a cache hit** -- with mode="new", a key already present in L1 is refused;
      the production engine skips the same store for the same reason, so this is
      faithful and costs no waiting;
    * **a capacity failure** -- L1 could not allocate; waiting for the eviction loop
      can fix it, giving up loses a write the recording made.

    They are told apart by history, not by L1 occupancy: a key can only be present
    in L1 if this replay granted it before.  An earlier version inferred "cache hit"
    whenever L1 was below 98% full, which is wrong -- allocation fails well below
    that while reservations and in-flight L2 stores pin memory -- and it silently
    classified never-stored keys as hits: one app stored 139 of its 464 objects and
    still reported fidelity 1.0.
    """
    method = ctx.sm.reserve_write
    requested = list(args.get("keys") or [])
    ctx.keys_requested += len(requested)
    _apply_fdp_hint(ctx, requested)

    granted = dict(method(**args) or {})
    missing = [k for k in requested if k not in granted]

    # Previously granted keys that are refused now are cache hits: skip them at once.
    hits = [k for k in missing if k in ctx.granted_keys]
    if hits:
        ctx.keys_skipped_resident += len(hits)
        missing = [k for k in missing if k not in ctx.granted_keys]

    if missing and ctx.reserve_retry_seconds > 0:
        # Never-granted keys: L1 could not allocate them.  Wait for eviction to
        # free space; this is the back-pressure that keeps a compressed replay from
        # outrunning the device.
        t0 = time.monotonic()
        deadline = t0 + ctx.reserve_retry_seconds
        ctx.reserve_waits += 1
        retry_args = dict(args)
        while missing and time.monotonic() < deadline:
            time.sleep(0.05)
            retry_args["keys"] = missing
            more = method(**retry_args) or {}
            if more:
                granted.update(more)
                missing = [k for k in missing if k not in granted]
        ctx.reserve_wait_seconds += time.monotonic() - t0

    if missing:
        ctx.keys_unwritable += len(missing)
        if ctx.reserve_retry_seconds > 0:
            ctx.reserve_timeouts += 1
            logger.warning(
                "replay: giving up on %d of %d never-stored keys after %.0fs; L1 could "
                "not allocate them (raise --l1-size-gb or --reserve-retry-secs to keep "
                "fidelity at 1.0)",
                len(missing),
                len(requested),
                ctx.reserve_retry_seconds,
            )

    ctx.granted_keys.update(granted)
    ctx.keys_granted += len(granted)


def _replay_finish_write(ctx: ReplayContext, args: dict[str, Any]) -> None:
    """Replay one ``finish_write`` record.

    The hint is re-applied here because ``finish_write`` is what actually triggers
    the async L1->L2 push (StoreListener -> StoreController -> submit_store_task),
    so this is the closest point to the store submission that the trace gives us.
    """
    _apply_fdp_hint(ctx, list(args.get("keys") or []))
    ctx.sm.finish_write(**args)


def _call_sm_method(method_name: str) -> Handler:
    """Build a handler that forwards a record to ``sm.<method_name>``.

    The returned callable invokes ``getattr(ctx.sm, method_name)(**args)``
    and discards the result.  Used for every "plain" traced method on
    StorageManager — ``submit_prefetch_task``, ``finish_read_prefetched``.
    ``reserve_write`` and ``finish_write`` have dedicated handlers.

    Args:
        method_name: Attribute name on the live StorageManager.

    Returns:
        A :data:`Handler` closure.
    """

    def _handler(ctx: ReplayContext, args: dict[str, Any]) -> None:
        method = getattr(ctx.sm, method_name)
        method(**args)

    _handler.__name__ = f"_call_sm_{method_name}"
    return _handler


def _enter_read_prefetched(ctx: ReplayContext, args: dict[str, Any]) -> None:
    """Handle a ``read_prefetched_results.__enter__`` record.

    Enters the live context manager and stashes it under
    ``tuple(keys)``.  The matching ``__exit__`` handler pops the top
    entry for that key tuple, preserving FIFO order when multiple
    contexts are simultaneously open for identical key lists.

    Args:
        ctx: Active replay context.
        args: Decoded record arguments.  Must contain ``"keys"``.
    """
    keys = args["keys"]
    cm = ctx.sm.read_prefetched_results(keys)
    cm.__enter__()
    key_tuple = tuple(keys)
    ctx.open_read_contexts.setdefault(key_tuple, deque()).append(cm)


def _exit_read_prefetched(ctx: ReplayContext, args: dict[str, Any]) -> None:
    """Handle a ``read_prefetched_results.__exit__`` record.

    Pops and exits the oldest context opened for ``tuple(keys)``.  If
    no matching open context exists — typically because the trace was
    truncated between the enter and exit events — logs a warning and
    continues so replay does not abort.

    Args:
        ctx: Active replay context.
        args: Decoded record arguments.  Must contain ``"keys"``.
    """
    keys = args["keys"]
    key_tuple = tuple(keys)
    pending = ctx.open_read_contexts.get(key_tuple)
    if not pending:
        logger.warning(
            "trace replay: read_prefetched_results.__exit__ with no "
            "matching __enter__ (keys=%d); ignoring",
            len(keys),
        )
        return
    cm = pending.popleft()
    if not pending:
        del ctx.open_read_contexts[key_tuple]
    # Pass a clean exit — replay does not reproduce caller-side
    # exceptions.  The context manager's ``finally`` block runs
    # regardless, so read locks are released.
    cm.__exit__(None, None, None)


def build_default_dispatcher() -> CallDispatcher:
    """Return a :class:`CallDispatcher` populated with v1 handlers.

    Covers every qualname the storage-level recorder emits:

    * ``StorageManager.reserve_write``
    * ``StorageManager.finish_write``
    * ``StorageManager.submit_prefetch_task``
    * ``StorageManager.finish_read_prefetched``
    * ``StorageManager.read_prefetched_results.__enter__``
    * ``StorageManager.read_prefetched_results.__exit__``

    Returns:
        A ready-to-use dispatcher.  Callers may further register
        additional handlers on it for future trace levels.
    """
    dispatcher = CallDispatcher()
    # reserve_write and finish_write get dedicated handlers: the first records
    # grant/shortfall counts and applies back-pressure, and both forward the FDP
    # hint that the MP store path would normally supply.
    dispatcher.register(f"{_SM_PREFIX}.reserve_write", _replay_reserve_write)
    dispatcher.register(f"{_SM_PREFIX}.finish_write", _replay_finish_write)
    for method_name in (
        "submit_prefetch_task",
        "finish_read_prefetched",
    ):
        dispatcher.register(
            f"{_SM_PREFIX}.{method_name}",
            _call_sm_method(method_name),
        )
    dispatcher.register(
        f"{_SM_PREFIX}.read_prefetched_results.__enter__",
        _enter_read_prefetched,
    )
    dispatcher.register(
        f"{_SM_PREFIX}.read_prefetched_results.__exit__",
        _exit_read_prefetched,
    )
    return dispatcher
