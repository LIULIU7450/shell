# SPDX-License-Identifier: Apache-2.0

"""Tests for :class:`CallDispatcher` and the default v1 registrations."""

# Future
from __future__ import annotations

# Standard
from typing import Any
import time

# Third Party
import pytest

# First Party
from lmcache.cli.commands.trace._dispatch import (
    CallDispatcher,
    ReplayContext,
    build_default_dispatcher,
)
from lmcache.v1.distributed.api import ObjectKey

_SM_PREFIX = "lmcache.v1.distributed.storage_manager.StorageManager"


class _FakeSM:
    """Minimal StorageManager stand-in for dispatcher tests.

    Records each call into ``self.calls`` so assertions can match
    forwarded arguments exactly.  For the context-manager entry, it
    returns a tiny object whose ``__enter__``/``__exit__`` push into
    ``self.events`` so the FIFO ordering can be verified.
    """

    def __init__(self, l1_usage_ratio: float = 0.0, grant: bool = True) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.events: list[str] = []
        self.fdp_hints: list[str | None] = []
        self._l1_usage_ratio = l1_usage_ratio
        self._grant = grant

    def reserve_write(self, **kw: Any) -> dict[Any, Any]:
        self.calls.append(("reserve_write", kw))
        # A real StorageManager returns the subset of keys it granted; returning
        # a short dict is how it signals "L1 could not allocate" without raising.
        if not self._grant:
            return {}
        return {k: object() for k in kw.get("keys") or []}

    def report_status(self) -> dict[str, Any]:
        return {"l1_manager": {"memory_usage_ratio": self._l1_usage_ratio}}

    def set_fdp_hints(
        self, request_id: str | None = None, user_id: str | None = None
    ) -> None:
        self.fdp_hints.append(request_id)

    def finish_write(self, **kw: Any) -> None:
        self.calls.append(("finish_write", kw))

    def submit_prefetch_task(self, **kw: Any) -> None:
        self.calls.append(("submit_prefetch_task", kw))

    def finish_read_prefetched(self, **kw: Any) -> None:
        self.calls.append(("finish_read_prefetched", kw))

    def read_prefetched_results(self, keys: list[ObjectKey]) -> "_FakeCM":
        return _FakeCM(self, keys)


class _FakeCM:
    def __init__(self, parent: _FakeSM, keys: list[ObjectKey]) -> None:
        self._parent = parent
        self._keys = keys

    def __enter__(self) -> None:
        self._parent.events.append(f"enter-{len(self._keys)}")

    def __exit__(self, *_exc: object) -> None:
        self._parent.events.append(f"exit-{len(self._keys)}")


def _key(i: int) -> ObjectKey:
    return ObjectKey(chunk_hash=bytes([i]), model_name="test", kv_rank=0)


class TestCallDispatcher:
    def test_register_and_has(self):
        d = CallDispatcher()
        assert not d.has("x")
        d.register("x", lambda c, a: None)
        assert d.has("x")

    def test_duplicate_registration_raises(self):
        d = CallDispatcher()
        d.register("x", lambda c, a: None)
        with pytest.raises(ValueError):
            d.register("x", lambda c, a: None)

    def test_dispatch_unknown_qualname_raises_keyerror(self):
        d = CallDispatcher()
        with pytest.raises(KeyError):
            d.dispatch("no.such.qualname", ReplayContext(sm=_FakeSM()), {})

    def test_registered_qualnames_returns_new_list(self):
        d = CallDispatcher()
        d.register("a", lambda c, a: None)
        qns = d.registered_qualnames()
        qns.append("b")
        assert "b" not in d.registered_qualnames()


class TestDefaultDispatcher:
    def test_registers_all_v1_qualnames(self):
        d = build_default_dispatcher()
        expected = {
            f"{_SM_PREFIX}.reserve_write",
            f"{_SM_PREFIX}.finish_write",
            f"{_SM_PREFIX}.submit_prefetch_task",
            f"{_SM_PREFIX}.finish_read_prefetched",
            f"{_SM_PREFIX}.read_prefetched_results.__enter__",
            f"{_SM_PREFIX}.read_prefetched_results.__exit__",
        }
        assert set(d.registered_qualnames()) == expected

    def test_simple_method_forwarded_with_kwargs(self):
        sm = _FakeSM()
        ctx = ReplayContext(sm=sm)
        d = build_default_dispatcher()
        d.dispatch(
            f"{_SM_PREFIX}.reserve_write",
            ctx,
            {"keys": [_key(1)], "layout_desc": "LAYOUT", "mode": "new"},
        )
        assert sm.calls == [
            (
                "reserve_write",
                {"keys": [_key(1)], "layout_desc": "LAYOUT", "mode": "new"},
            ),
        ]

    def test_reserve_write_counts_requested_and_granted(self):
        sm = _FakeSM()
        ctx = ReplayContext(sm=sm)
        d = build_default_dispatcher()
        d.dispatch(
            f"{_SM_PREFIX}.reserve_write",
            ctx,
            {"keys": [_key(1), _key(2)], "layout_desc": "LAYOUT", "mode": "new"},
        )
        assert (ctx.keys_requested, ctx.keys_granted) == (2, 2)
        assert ctx.reserve_waits == 0
        assert ctx.keys_skipped_resident == 0

    def test_refused_after_a_grant_is_a_cache_hit_without_waiting(self):
        """A key granted earlier and refused now is resident in L1: skip it at once."""
        sm = _FakeSM()
        ctx = ReplayContext(sm=sm)
        ctx.reserve_retry_seconds = 30.0
        d = build_default_dispatcher()
        args = {"keys": [_key(1)], "layout_desc": "LAYOUT", "mode": "new"}
        d.dispatch(f"{_SM_PREFIX}.reserve_write", ctx, dict(args))
        assert ctx.keys_granted == 1

        sm._grant = False  # now L1 refuses the same key
        started = time.monotonic()
        d.dispatch(f"{_SM_PREFIX}.reserve_write", ctx, dict(args))
        assert ctx.keys_skipped_resident == 1
        assert ctx.keys_unwritable == 0
        assert ctx.reserve_waits == 0
        assert time.monotonic() - started < 1.0

    def test_never_granted_key_is_not_a_cache_hit_even_with_room_in_l1(self):
        """Occupancy says nothing: a key never granted cannot be resident.

        The earlier heuristic called any refusal below 98% L1 usage a cache hit and
        reported fidelity 1.0 for writes that never happened.
        """
        sm = _FakeSM(l1_usage_ratio=0.1, grant=False)
        ctx = ReplayContext(sm=sm)
        ctx.reserve_retry_seconds = 0.2
        d = build_default_dispatcher()
        d.dispatch(
            f"{_SM_PREFIX}.reserve_write",
            ctx,
            {"keys": [_key(1)], "layout_desc": "LAYOUT", "mode": "new"},
        )
        assert ctx.keys_skipped_resident == 0
        assert ctx.keys_unwritable == 1
        assert ctx.reserve_timeouts == 1
        assert ctx.reserve_waits == 1

    def test_never_granted_key_granted_after_waiting(self):
        """Back-pressure: a capacity refusal that clears is retried, not dropped."""

        class _FreesUpSM(_FakeSM):
            def __init__(self) -> None:
                super().__init__(grant=False)
                self.attempts = 0

            def reserve_write(self, **kw):
                self.attempts += 1
                self._grant = self.attempts >= 3
                return super().reserve_write(**kw)

        sm = _FreesUpSM()
        ctx = ReplayContext(sm=sm)
        ctx.reserve_retry_seconds = 5.0
        d = build_default_dispatcher()
        d.dispatch(
            f"{_SM_PREFIX}.reserve_write",
            ctx,
            {"keys": [_key(1)], "layout_desc": "LAYOUT", "mode": "new"},
        )
        assert ctx.keys_granted == 1
        assert ctx.keys_unwritable == 0
        assert ctx.reserve_waits == 1
        assert _key(1) in ctx.granted_keys

    def test_fdp_hint_forwarded_on_reserve_and_finish(self):
        sm = _FakeSM()
        ctx = ReplayContext(sm=sm)
        d = build_default_dispatcher()
        keys = [_key(1)]
        d.dispatch(
            f"{_SM_PREFIX}.reserve_write",
            ctx,
            {"keys": keys, "layout_desc": "LAYOUT", "mode": "new"},
        )
        d.dispatch(f"{_SM_PREFIX}.finish_write", ctx, {"keys": keys})
        # Default mode derives the hint from the recorded session id, so both
        # calls carry the same value.
        assert sm.fdp_hints == [
            f"grp{keys[0].object_group_id}",
            f"grp{keys[0].object_group_id}",
        ]
        assert ("finish_write", {"keys": keys}) in sm.calls

    def test_fdp_hint_mode_cache_salt_and_none(self):
        keys = [_key(1)]
        sm = _FakeSM()
        ctx = ReplayContext(sm=sm)
        ctx.fdp_hint_mode = "cache_salt"
        d = build_default_dispatcher()
        d.dispatch(f"{_SM_PREFIX}.finish_write", ctx, {"keys": keys})
        assert sm.fdp_hints == ([keys[0].cache_salt] if keys[0].cache_salt else [])

        sm_none = _FakeSM()
        ctx_none = ReplayContext(sm=sm_none)
        ctx_none.fdp_hint_mode = "none"
        d.dispatch(f"{_SM_PREFIX}.finish_write", ctx_none, {"keys": keys})
        assert sm_none.fdp_hints == []

    def test_storage_manager_without_set_fdp_hints_still_replays(self):
        """Upstream builds have no set_fdp_hints; replay must not require it."""

        class _NoHintSM(_FakeSM):
            set_fdp_hints = None  # attribute present but not callable

        sm = _NoHintSM()
        del type(sm).set_fdp_hints
        ctx = ReplayContext(sm=sm)
        d = build_default_dispatcher()
        d.dispatch(
            f"{_SM_PREFIX}.reserve_write",
            ctx,
            {"keys": [_key(1)], "layout_desc": "LAYOUT", "mode": "new"},
        )
        assert ctx.keys_granted == 1

    def test_read_prefetched_enter_exit_fifo(self):
        """Two overlapping contexts with identical keys exit in FIFO order."""
        sm = _FakeSM()
        ctx = ReplayContext(sm=sm)
        d = build_default_dispatcher()

        keys = [_key(1), _key(2)]
        enter = f"{_SM_PREFIX}.read_prefetched_results.__enter__"
        exit_ = f"{_SM_PREFIX}.read_prefetched_results.__exit__"

        d.dispatch(enter, ctx, {"keys": keys})
        d.dispatch(enter, ctx, {"keys": keys})
        assert sm.events == ["enter-2", "enter-2"]
        # Both contexts share the same key tuple.
        assert tuple(keys) in ctx.open_read_contexts
        assert len(ctx.open_read_contexts[tuple(keys)]) == 2

        d.dispatch(exit_, ctx, {"keys": keys})
        assert sm.events == ["enter-2", "enter-2", "exit-2"]
        d.dispatch(exit_, ctx, {"keys": keys})
        assert sm.events == ["enter-2", "enter-2", "exit-2", "exit-2"]
        # Fully drained → dict cleaned up.
        assert ctx.open_read_contexts == {}

    def test_exit_without_matching_enter_is_warning_only(self, caplog):
        sm = _FakeSM()
        ctx = ReplayContext(sm=sm)
        d = build_default_dispatcher()

        with caplog.at_level("WARNING"):
            d.dispatch(
                f"{_SM_PREFIX}.read_prefetched_results.__exit__",
                ctx,
                {"keys": [_key(1)]},
            )
        # No crash, no effect on sm.
        assert sm.events == []
