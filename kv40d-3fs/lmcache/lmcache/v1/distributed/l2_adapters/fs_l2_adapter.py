# SPDX-License-Identifier: Apache-2.0
"""
File-system based L2 adapter using aiofiles for async I/O.

Stores KV cache objects as raw tensor bytes on disk (no metadata
header).  Each ObjectKey maps to a separate ``.data`` file whose
name encodes all key fields so it can be reversed on startup.
"""

# Future
from __future__ import annotations

# Standard
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Union
import asyncio
import os
import re
import threading
import time

if TYPE_CHECKING:
    # First Party
    from lmcache.v1.distributed.internal_api import (
        L1MemoryDesc,
    )
    from lmcache.v1.memory_management import MemoryObj

# Third Party
import aiofiles
import aiofiles.os

# First Party
from lmcache.lmcache_native import Bitmap
from lmcache.logging import init_logger
from lmcache.v1.distributed.api import MemoryLayoutDesc, ObjectKey
from lmcache.v1.distributed.internal_api import L2AdapterListener, L2StoreResult
from lmcache.v1.distributed.l2_adapters._fdp_utils import (
    extract_string_mod,
    select_fdp_hint_key,
    set_fdp_stream,
)
from lmcache.v1.distributed.l2_adapters.base import (
    L2AdapterInterface,
    L2TaskId,
)
from lmcache.v1.distributed.l2_adapters.config import (
    L2AdapterConfigBase,
    register_l2_adapter_type,
)
from lmcache.v1.distributed.l2_adapters.factory import (
    register_l2_adapter_factory,
)
from lmcache.v1.platform import create_event_notifier

logger = init_logger(__name__)

_KEY_SEP = "@"
# ``@`` in both ``model_name`` and ``cache_salt`` is rejected by
# ObjectKey.__post_init__, so splitting on ``@`` is unambiguous.
# Kept in sync with native_connector_l2_adapter.py and
# csrc/storage_backends/fs/connector.cpp.
_PATH_SLASH_REPLACEMENT = "-SEP-"

_BUCKET_SALT_RE = re.compile(r"^b(\d+)_(\d+)(?::|$)")


def _bucket_offset_from_salt(salt: str) -> Optional[int]:
    """Return the bucket index encoded in ``b<app>_<bucket>[:...]``.

    The benchmark harness names each cache_salt after the bucket it stands
    for, so the index is a stable offset into the instance's stream range.
    Any other salt shape yields ``None`` and the caller falls back to
    round-robin.
    """
    m = _BUCKET_SALT_RE.match(salt)
    return int(m.group(2)) if m else None

_FILE_EXT = ".data"


def _readinto_full(
    f,  # typing: IO[bytes]
    buf: Union[bytearray, memoryview, bytes],
) -> int:
    """Loop readinto() until *buf* is full or EOF.

    A single ``readinto()`` may return fewer bytes than
    *len(buf)* even when more data is available.  This
    helper keeps reading until the buffer is completely
    filled or the file reaches EOF.

    Returns:
        Total number of bytes read.
    """
    mv = memoryview(buf) if not isinstance(buf, memoryview) else buf
    total = 0
    while total < len(mv):
        n = f.readinto(mv[total:])
        if n is None or n == 0:
            break
        total += n
    return total


async def _async_readinto_full(
    f,  # aiofiles async file handle
    buf: Union[bytearray, memoryview, bytes],
) -> int:
    """Async version of :func:`_readinto_full`."""
    mv = memoryview(buf) if not isinstance(buf, memoryview) else buf
    total = 0
    while total < len(mv):
        n = await f.readinto(mv[total:])
        if n is None or n == 0:
            break
        total += n
    return total


def _object_key_to_filename(key: ObjectKey) -> str:
    """Build a reversible, filesystem-safe filename.

    Unsalted::

        <safe_model>@0x<kv_rank_hex>@<object_group_id_hex>@<chunk_hash_hex>.data

    Salted (trailing ``cache_salt``)::

        <safe_model>@0x<kv_rank_hex>@<object_group_id_hex>@<chunk_hash_hex>@<cache_salt>.data

    ``kv_rank`` is written in ``0x`` prefixed hex so each byte
    of the bitmap ``(ws<<24)|(rank<<16)|(local_ws<<8)|local``
    is directly readable. ``object_group_id`` is written in plain hex.
    """
    safe_model = key.model_name.replace("/", _PATH_SLASH_REPLACEMENT)
    base = (
        f"{safe_model}{_KEY_SEP}{key.kv_rank:#010x}"
        f"{_KEY_SEP}{key.object_group_id:x}{_KEY_SEP}{key.chunk_hash.hex()}"
    )
    if key.cache_salt:
        return f"{base}{_KEY_SEP}{key.cache_salt}{_FILE_EXT}"
    return f"{base}{_FILE_EXT}"


def _filename_to_object_key(
    filename: str,
) -> Optional[ObjectKey]:
    """Reverse ``_object_key_to_filename``.

    Accepts both the 4-field unsalted shape and the 5-field salted
    shape (trailing ``cache_salt``). Returns ``None`` for anything
    else. Since ``model_name`` is guaranteed not to contain ``@``,
    plain ``split`` suffices — no marker, no rsplit.
    """
    if not filename.endswith(_FILE_EXT):
        return None
    stem = filename[: -len(_FILE_EXT)]
    parts = stem.split(_KEY_SEP)
    if len(parts) == 4:
        safe_model, kv_rank_str, object_group_str, chunk_hash_hex = parts
        cache_salt = ""
    elif len(parts) == 5:
        safe_model, kv_rank_str, object_group_str, chunk_hash_hex, cache_salt = parts
    else:
        return None

    model_name = safe_model.replace(_PATH_SLASH_REPLACEMENT, "/")
    try:
        chunk_hash = bytes.fromhex(chunk_hash_hex)
        kv_rank = int(kv_rank_str, 16)
        object_group_id = int(object_group_str, 16)
        # ObjectKey.__post_init__ raises ValueError when the decoded
        # model_name / cache_salt violate the forbidden-char or length
        # invariants (e.g. a stray file from another tool on disk).
        # The contract here is to return None for anything unparsable,
        # so keep the constructor inside the try block.
        return ObjectKey(
            chunk_hash=chunk_hash,
            model_name=model_name,
            kv_rank=kv_rank,
            object_group_id=object_group_id,
            cache_salt=cache_salt,
        )
    except ValueError:
        return None


class FSL2AdapterConfig(L2AdapterConfigBase):
    """
    Config for the filesystem-backed L2 adapter.

    Fields:
    - base_path: directory for storing KV cache files.
    - relative_tmp_dir: optional relative sub-dir for
      temp files (same as fs_connector_relative_tmp_dir).
    - read_ahead_size: optional readahead trigger for reads.
    - use_odirect: bypass the OS page cache via O_DIRECT.
    - use_fdp: enable FDP (Flexible Data Placement) streams via the
      user-space ``FS_IOC_WRITE_STREAM`` ioctl.  Defaults to ``False``.
    - fdp_stream_number: number of FDP streams this instance uses.
      Stream ids are in the range
      ``[start_fdp_stream_id, start_fdp_stream_id + fdp_stream_number - 1]``.
      Defaults to 8.
    - start_fdp_stream_id: starting FDP stream id for this instance.
      Lets multiple LMCache instances target disjoint FDP streams on
      the same device.  Defaults to 1.
    - fdp_hint_source: which identifier is hashed to pick a stream.
      One of ``"cache_salt"`` (default; uses ``ObjectKey.cache_salt``),
      ``"request_id"`` or ``"user_id"``.  Mirrors v0.4.4
      ``LocalDiskBackend.fdp_hint_source``.
    - recover_existing_files: on startup, adopt KV files already under
      ``base_path`` into byte accounting and eviction (default ``True``).
      Without it a restarted adapter treats every existing file as
      invisible: stores skip them because the file exists, eviction never
      picks them because no listener was told about them, and usage
      accounting starts at zero -- so they sit on disk forever and the
      adapter can grow past its capacity by exactly that much.
    - max_capacity_gb: maximum L2 capacity in GB.  ``0`` (default)
      means unbounded: ``supports_global_eviction()`` then returns
      ``False`` and the L2 eviction controller skips this adapter
      entirely, so nothing on disk is ever reclaimed and the cache
      grows without bound.  Set it to bound the adapter and let the
      controller evict (an ``"eviction"`` block is still required to
      pick the policy and watermarks).
    """

    def __init__(
        self,
        base_path: str,
        relative_tmp_dir: Optional[str] = None,
        read_ahead_size: Optional[int] = None,
        use_odirect: bool = False,
        use_fdp: bool = False,
        fdp_stream_number: int = 8,
        start_fdp_stream_id: int = 1,
        fdp_hint_source: str = "cache_salt",
        max_capacity_gb: float = 0,
        recover_existing_files: bool = True,
    ):
        """Initialize FSL2AdapterConfig.

        Args:
            base_path: Directory for storing KV cache files.
            relative_tmp_dir: Relative sub-dir under
                base_path for temp files during writes.
            read_ahead_size: If set, trigger filesystem
                readahead by issuing a small initial read
                of this many bytes before reading the rest.
            use_odirect: If True, bypass the OS page cache
                using O_DIRECT for both reads and writes.
                Requires buffer sizes aligned to the
                filesystem block size.
            use_fdp: If True, enable FDP (Flexible Data
                Placement) streams via ``FS_IOC_WRITE_STREAM`` ioctl.
            fdp_stream_number: Number of FDP streams this
                instance uses.  Must be > 0 when ``use_fdp`` is True.
            start_fdp_stream_id: Starting FDP stream id for
                this instance.  Must be >= 1.
            fdp_hint_source: Hint source mode for stream
                selection.  One of ``"cache_salt"``,
                ``"request_id"`` or ``"user_id"``.
            max_capacity_gb: Maximum L2 capacity in GB.  ``0``
                (default) leaves the adapter unbounded and
                excluded from global L2 eviction.
        """
        self.base_path = base_path
        self.relative_tmp_dir = relative_tmp_dir
        self.read_ahead_size = read_ahead_size
        self.use_odirect = use_odirect
        self.use_fdp = use_fdp
        self.fdp_stream_number = fdp_stream_number
        self.start_fdp_stream_id = start_fdp_stream_id
        self.fdp_hint_source = fdp_hint_source
        self.max_capacity_gb = float(max_capacity_gb)
        self.recover_existing_files = bool(recover_existing_files)

    @classmethod
    def from_dict(cls, d: dict) -> "FSL2AdapterConfig":
        base_path = d.get("base_path")
        if not isinstance(base_path, str) or not base_path:
            raise ValueError("base_path must be a non-empty string")
        relative_tmp_dir = d.get("relative_tmp_dir", None)
        if relative_tmp_dir is not None:
            if not isinstance(relative_tmp_dir, str):
                raise ValueError("relative_tmp_dir must be a string")
        read_ahead_size = d.get("read_ahead_size", None)
        if read_ahead_size is not None:
            if not isinstance(read_ahead_size, int) or read_ahead_size <= 0:
                raise ValueError("read_ahead_size must be a positive integer")
        use_odirect = d.get("use_odirect", False)
        if not isinstance(use_odirect, bool):
            raise ValueError("use_odirect must be a bool")

        # ---- FDP fields ----
        use_fdp = d.get("use_fdp", False)
        if not isinstance(use_fdp, bool):
            raise ValueError("use_fdp must be a bool")

        fdp_stream_number = d.get("fdp_stream_number", 8)
        if not isinstance(fdp_stream_number, int) or fdp_stream_number < 0:
            raise ValueError(
                "fdp_stream_number must be a non-negative integer"
            )

        start_fdp_stream_id = d.get("start_fdp_stream_id", 1)
        if (
            not isinstance(start_fdp_stream_id, int)
            or start_fdp_stream_id < 1
        ):
            raise ValueError(
                "start_fdp_stream_id must be a positive integer (>= 1)"
            )

        fdp_hint_source = d.get("fdp_hint_source", "cache_salt")
        if fdp_hint_source not in ("cache_salt", "request_id", "user_id"):
            raise ValueError(
                "fdp_hint_source must be one of "
                "'cache_salt', 'request_id', 'user_id'; "
                f"got {fdp_hint_source!r}"
            )

        max_capacity_gb = d.get("max_capacity_gb", 0)
        if not isinstance(max_capacity_gb, (int, float)) or isinstance(
            max_capacity_gb, bool
        ):
            raise ValueError("max_capacity_gb must be a number")
        if max_capacity_gb < 0:
            raise ValueError("max_capacity_gb must be non-negative")

        recover_existing_files = d.get("recover_existing_files", True)
        if not isinstance(recover_existing_files, bool):
            raise ValueError("recover_existing_files must be a bool")

        return cls(
            base_path=base_path,
            relative_tmp_dir=relative_tmp_dir,
            read_ahead_size=read_ahead_size,
            use_odirect=use_odirect,
            use_fdp=use_fdp,
            fdp_stream_number=fdp_stream_number,
            start_fdp_stream_id=start_fdp_stream_id,
            fdp_hint_source=fdp_hint_source,
            max_capacity_gb=float(max_capacity_gb),
            recover_existing_files=recover_existing_files,
        )

    @classmethod
    def help(cls) -> str:
        return (
            "FS L2 adapter config fields:\n"
            "- base_path (str): directory for KV cache "
            "files (required)\n"
            "- relative_tmp_dir (str): relative sub-dir "
            "for temp files (optional, same as "
            "fs_connector_relative_tmp_dir)\n"
            "- read_ahead_size (int): trigger fs "
            "readahead by reading this many bytes first "
            "(optional)\n"
            "- use_odirect (bool): bypass page cache "
            "via O_DIRECT (optional, default false)\n"
            "- use_fdp (bool): enable FDP (Flexible Data "
            "Placement) streams via FS_IOC_WRITE_STREAM "
            "ioctl (optional, default false)\n"
            "- fdp_stream_number (int): number of FDP "
            "streams this instance uses (optional, "
            "default 8, must be >= 0)\n"
            "- start_fdp_stream_id (int): starting FDP "
            "stream id for this instance (optional, "
            "default 1, must be >= 1)\n"
            "- fdp_hint_source (str): identifier hashed "
            "to pick a stream; one of 'cache_salt' "
            "(default), 'request_id', 'user_id'\n"
            "- recover_existing_files (bool): adopt files already "
            "on disk into accounting and eviction at startup "
            "(default true)\n"
            "- max_capacity_gb (float): max L2 capacity in "
            "GB; 0 (default) = unbounded and excluded from "
            "global L2 eviction\n"
        )


class FSL2Adapter(L2AdapterInterface):
    """
    File-system backed L2 adapter with async I/O via *aiofiles*.

    Each file stores **only** the raw tensor bytes (no metadata
    header), which gives maximum I/O throughput.  The file name
    itself encodes the full ``ObjectKey`` so it is reversible.

    Thread safety is ensured via a lock for shared bookkeeping
    and an asyncio event loop running on a dedicated daemon
    thread.
    """

    _DELETE_CONCURRENCY = 64

    def __init__(self, config: FSL2AdapterConfig):
        # A positive capacity is what makes ``supports_global_eviction()`` true;
        # with the default 0 the L2 eviction controller skips this adapter and
        # nothing on disk is ever reclaimed.
        super().__init__(
            max_capacity_bytes=int(
                getattr(config, "max_capacity_gb", 0) * (1024**3)
            )
        )
        self._config = config
        base = config.base_path
        self._base_path = Path(base)
        self._base_path.mkdir(parents=True, exist_ok=True)
        self._lifetime_log = None
        self._lifetime_lock = threading.Lock()
        _lt_dir = os.environ.get("LMCACHE_LIFETIME_LOG_DIR", "")
        if _lt_dir:
            # Object lifetime instrumentation (2026-11-25): one line per store commit (S),
            # successful load (A) and delete (D): wall time, event, file name, bytes.
            # Appends across generations so an object stored in one process and evicted
            # by a later one is still paired by file name.
            os.makedirs(_lt_dir, exist_ok=True)
            self._lifetime_log = open(
                os.path.join(_lt_dir, self._base_path.name + ".lifetime.tsv"),
                "a",
                buffering=1,
            )

        # Temp-file strategy aligned with FSConnector:
        # if relative_tmp_dir is set, write to a sub-dir;
        # otherwise fall back to a .tmp suffix.
        self._relative_tmp_dir: Optional[Path] = None
        if config.relative_tmp_dir is not None:
            self._relative_tmp_dir = Path(config.relative_tmp_dir)
            if (
                self._relative_tmp_dir.is_absolute()
                or ".." in self._relative_tmp_dir.parts
            ):
                raise ValueError("Invalid relative_tmp_dir: " + config.relative_tmp_dir)
            (self._base_path / self._relative_tmp_dir).mkdir(
                parents=False, exist_ok=True
            )

        # I/O tuning options aligned with FSConnector
        self._read_ahead_size = config.read_ahead_size
        self._use_odirect = config.use_odirect
        self._os_disk_bs = 0
        if self._use_odirect:
            stat = os.statvfs(self._base_path)
            self._os_disk_bs = stat.f_bsize

        self._store_efd = create_event_notifier()
        self._lookup_efd = create_event_notifier()
        self._load_efd = create_event_notifier()

        # Files a previous process left behind. Adopted into byte accounting now
        # and handed to each listener as it registers (see register_listener),
        # which is how the eviction policy learns they exist.
        self._recovered_keys: list[ObjectKey] = []
        self._recovered_sizes: list[int] = []
        # Byte size each on-disk key was accounted with, and keys a store task is
        # currently writing. Together they make accounting idempotent: a key is
        # added once when its file first appears and subtracted once when it is
        # removed. Without them, two store tasks for the same key -- routine when a
        # trace re-finishes a hot key while its previous store is still in flight --
        # both passed the "file exists?" check, both wrote the same temp path, and
        # both added the size: disk held one file, accounting held two. On a
        # rewrite-heavy app that drift reached 10% within seconds, which pushes
        # usage over the watermark with no real data to reclaim.
        self._accounted_sizes: dict[ObjectKey, int] = {}
        self._storing_keys: set[ObjectKey] = set()
        self._accounting_lock = threading.Lock()
        if getattr(config, "recover_existing_files", True):
            self._recover_existing_files()

        # Task bookkeeping
        self._next_task_id: L2TaskId = 0
        self._completed_store_tasks: dict[L2TaskId, L2StoreResult] = {}
        self._completed_lookup_tasks: dict[L2TaskId, Bitmap] = {}
        self._completed_load_tasks: dict[L2TaskId, Bitmap] = {}
        self._lock = threading.Lock()

        # Background asyncio event loop
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._run_event_loop, daemon=True)
        self._loop_thread.start()

        # =============================================================
        # FDP (Flexible Data Placement) initialization
        # =============================================================
        # The stream-id range is taken verbatim from config
        # (``[start_fdp_stream_id, start_fdp_stream_id +
        # fdp_stream_number - 1]``); no device-level probing or
        # clamping is performed.  If the underlying filesystem does
        # not support ``FS_IOC_WRITE_STREAM``, per-write ioctl
        # failures are swallowed by ``set_fdp_stream`` and the write
        # falls back to the default stream — data correctness is
        # never affected.
        self._use_fdp: bool = False
        self._fdp_stream_number: int = 0
        self._start_fdp_stream_id: int = 0
        self._fdp_hint_source: str = config.fdp_hint_source

        # Direct cache_salt → stream_id mapping (used when
        # ``fdp_hint_source == "cache_salt"``).  A new cache_salt is
        # assigned the next stream id in round-robin order within
        # ``[start, start + number - 1]``; a repeat cache_salt reuses
        # its previously assigned stream id.  This avoids hash
        # collisions that can leave some streams under-utilised with
        # low-cardinality salt sets.  The mapping lives in the
        # single-threaded async store loop, so no lock is needed.
        self._fdp_salt_to_stream: dict[str, int] = {}
        self._fdp_next_stream_offset: int = 0

        if config.use_fdp:
            if config.fdp_stream_number <= 0:
                logger.info(
                    "FSL2Adapter FDP disabled (fdp_stream_number=%d)",
                    config.fdp_stream_number,
                )
            else:
                self._use_fdp = True
                self._fdp_stream_number = config.fdp_stream_number
                self._start_fdp_stream_id = config.start_fdp_stream_id
                logger.info(
                    "FSL2Adapter FDP enabled: stream range "
                    "[%d, %d], hint_source=%s, base_path=%s",
                    self._start_fdp_stream_id,
                    self._start_fdp_stream_id
                    + self._fdp_stream_number
                    - 1,
                    self._fdp_hint_source,
                    self._base_path,
                )

        logger.info(
            "Initialized FSL2Adapter with base_path=%s, "
            "relative_tmp_dir=%s, "
            "read_ahead_size=%s, use_odirect=%s, use_fdp=%s",
            self._base_path,
            self._relative_tmp_dir,
            self._read_ahead_size,
            self._use_odirect,
            self._use_fdp,
        )

    # ------------------------------------------------------------------
    # Event Fd Interface
    # ------------------------------------------------------------------

    def get_store_event_fd(self) -> int:
        return self._store_efd.fileno()

    def get_lookup_and_lock_event_fd(self) -> int:
        return self._lookup_efd.fileno()

    def get_load_event_fd(self) -> int:
        return self._load_efd.fileno()

    # ------------------------------------------------------------------
    # Store Interface
    # ------------------------------------------------------------------

    def submit_store_task(
        self,
        keys: list[ObjectKey],
        objects: list[MemoryObj],
        *,
        request_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> L2TaskId:
        """Submit a non-blocking L2 store task.

        Args:
            keys: Object keys to persist.
            objects: Memory objects containing payloads for ``keys``.
            request_id: Optional per-request id forwarded to the FDP
                write path.  Used when ``fdp_hint_source`` is
                ``"request_id"`` or as a fallback for ``"user_id"``.
            user_id: Optional raw user id string forwarded to the
                FDP write path.  Used when ``fdp_hint_source`` is
                ``"user_id"``.

        Returns:
            Task ID that can be observed through
            ``pop_completed_store_tasks``.
        """
        with self._lock:
            task_id = self._get_next_task_id()

        asyncio.run_coroutine_threadsafe(
            self._execute_store(
                keys, objects, task_id,
                request_id=request_id,
                user_id=user_id,
            ),
            self._loop,
        )
        return task_id

    def pop_completed_store_tasks(
        self,
    ) -> dict[L2TaskId, L2StoreResult]:
        """Pop all completed store tasks.

        Returns:
            dict[L2TaskId, L2StoreResult]: a dictionary mapping the task
            id to an ``L2StoreResult`` that encodes both the success flag
            and the bytes actually transferred.
        """
        with self._lock:
            completed = self._completed_store_tasks
            self._completed_store_tasks = {}
        return completed

    # ------------------------------------------------------------------
    # Lookup and Lock Interface
    # ------------------------------------------------------------------

    def submit_lookup_and_lock_task(
        self, keys: list[ObjectKey], group_layout_descs: dict[int, MemoryLayoutDesc]
    ) -> L2TaskId:
        with self._lock:
            task_id = self._get_next_task_id()

        asyncio.run_coroutine_threadsafe(
            self._execute_lookup(keys, task_id),
            self._loop,
        )
        return task_id

    def query_lookup_and_lock_result(self, task_id: L2TaskId) -> Bitmap | None:
        with self._lock:
            return self._completed_lookup_tasks.pop(task_id, None)

    def submit_unlock(self, keys: list[ObjectKey]) -> None:
        # No-op: the FS adapter tracks no per-key locks — a delete
        # racing the lookup→load window degrades the load to a miss.
        pass

    # ------------------------------------------------------------------
    # Load Interface
    # ------------------------------------------------------------------

    def submit_load_task(
        self,
        keys: list[ObjectKey],
        objects: list[MemoryObj],
    ) -> L2TaskId:
        with self._lock:
            task_id = self._get_next_task_id()

        asyncio.run_coroutine_threadsafe(
            self._execute_load(keys, objects, task_id),
            self._loop,
        )
        return task_id

    def query_load_result(self, task_id: L2TaskId) -> Bitmap | None:
        with self._lock:
            return self._completed_load_tasks.pop(task_id, None)

    # ------------------------------------------------------------------
    # Status Interface
    # ------------------------------------------------------------------

    def _recover_existing_files(self) -> None:
        """Adopt KV files already under ``base_path`` and remove stale temp files.

        Runs once, in the constructor, before any store can start -- so every
        temp file found here is the remains of a write that a previous process
        never finished, and is safe to delete. Final files are parsed back into
        ``ObjectKey`` from their names; anything that does not parse is left
        alone, since it was not written by this adapter.

        Recovered keys are ordered oldest-first by mtime, so a listener seeded
        with them (an LRU policy in particular) evicts the coldest data first,
        which is the order a live adapter would have produced.
        """
        started = time.monotonic()
        stale_tmp = 0
        if self._relative_tmp_dir is not None:
            tmp_dir = self._base_path / self._relative_tmp_dir
            try:
                with os.scandir(tmp_dir) as it:
                    for entry in it:
                        if entry.is_file(follow_symlinks=False):
                            try:
                                os.unlink(entry.path)
                                stale_tmp += 1
                            except OSError:
                                pass
            except FileNotFoundError:
                pass

        found: list[tuple[float, ObjectKey, int]] = []
        with os.scandir(self._base_path) as it:
            for entry in it:
                if not entry.is_file(follow_symlinks=False):
                    continue
                if self._relative_tmp_dir is None and entry.name.endswith(".tmp"):
                    try:
                        os.unlink(entry.path)
                        stale_tmp += 1
                    except OSError:
                        pass
                    continue
                key = _filename_to_object_key(entry.name)
                if key is None:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                found.append((st.st_mtime, key, st.st_size))

        found.sort(key=lambda item: item[0])
        self._recovered_keys = [k for _, k, _ in found]
        self._recovered_sizes = [n for _, _, n in found]
        self._accounted_sizes.update(zip(self._recovered_keys, self._recovered_sizes))

        # Byte accounting only. _notify_keys_stored would also publish a store
        # event per key and call listeners, of which there are none yet; the
        # listeners are seeded in register_listener instead.
        if found:
            with self._usage_lock:
                for key, size in zip(self._recovered_keys, self._recovered_sizes):
                    self._total_bytes_used += size
                    self._bytes_by_cache_salt[key.cache_salt] = (
                        self._bytes_by_cache_salt.get(key.cache_salt, 0) + size
                    )

        if found or stale_tmp:
            logger.info(
                "FSL2Adapter recovered %d existing files (%.1f GiB) under %s and "
                "removed %d stale temp files in %.1fs",
                len(found),
                sum(self._recovered_sizes) / (1024**3),
                self._base_path,
                stale_tmp,
                time.monotonic() - started,
            )
            if self._max_capacity_bytes > 0 and (
                self._total_bytes_used > self._max_capacity_bytes
            ):
                logger.warning(
                    "FSL2Adapter at %s starts at %.1f%% of its capacity; eviction "
                    "will reclaim down to the watermark",
                    self._base_path,
                    100.0 * self._total_bytes_used / self._max_capacity_bytes,
                )

    def register_listener(self, listener: L2AdapterListener) -> None:
        """Register a listener and seed it with the files recovered at startup.

        Mirrors ``RawBlockL2Adapter.register_listener``: without the seed, an
        eviction policy registered after construction knows nothing about data
        a previous process stored, and can never select it.
        """
        super().register_listener(listener)
        if not self._recovered_keys:
            return
        batch = 4096
        try:
            for i in range(0, len(self._recovered_keys), batch):
                listener.on_l2_keys_stored(
                    self._recovered_keys[i : i + batch],
                    self._recovered_sizes[i : i + batch],
                )
        except Exception as e:
            logger.warning("FSL2Adapter listener recovery bootstrap failed: %s", e)

    def report_status(self) -> dict:
        """Return a status dict for the FS L2 adapter.

        Includes the byte usage the base class tracks, so a caller polling
        ``StorageManager.report_status()`` can see how full L2 is and whether
        eviction is engaged -- without it there is no way to tell a run that is
        recycling files from one that is still filling virgin space, which is
        exactly the distinction a write-amplification measurement depends on.
        ``usage_fraction`` is -1.0 when no ``max_capacity_gb`` was configured,
        i.e. when this adapter is excluded from global L2 eviction.
        """
        usage = self.get_usage()
        return {
            "is_healthy": self._loop_thread.is_alive(),
            "type": "FSL2Adapter",
            "base_path": str(self._base_path),
            "use_odirect": self._use_odirect,
            "event_loop_alive": self._loop_thread.is_alive(),
            "use_fdp": self._use_fdp,
            "fdp_stream_number": self._fdp_stream_number,
            "start_fdp_stream_id": self._start_fdp_stream_id,
            "total_bytes_used": usage.total_bytes_used,
            "total_capacity_bytes": usage.total_capacity_bytes,
            "usage_fraction": usage.usage_fraction,
            "recovered_files_count": len(self._recovered_keys),
        }

    # ------------------------------------------------------------------
    # Eviction Interface
    # ------------------------------------------------------------------

    def delete(self, keys: list[ObjectKey]) -> None:
        """Delete each key's backing file and notify listeners.

        Args:
            keys: The object keys to delete.

        Note:
            No per-key locks: a delete racing a load turns that load
            into a miss; racing a store of the same key may leave the
            key re-stored.
        """
        if not keys:
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._execute_delete(keys),
                self._loop,
            )
            deleted_keys, deleted_sizes = fut.result(timeout=30.0)
        except Exception as e:
            logger.warning("FSL2Adapter delete failed: %s", e)
            return
        if deleted_keys:
            self._notify_keys_deleted(deleted_keys, deleted_sizes)

    # ``get_usage()`` is inherited from ``L2AdapterInterface``. The base
    # class maintains byte totals via ``_notify_keys_stored`` /
    # ``_notify_keys_deleted``. With ``max_capacity_gb`` unset (0) the adapter
    # declares no capacity, so ``supports_global_eviction`` returns ``False``,
    # ``usage_fraction == -1.0``, and the eviction controller treats this as
    # "no eviction signal" and skips the adapter entirely — the cache then
    # grows without bound. Set ``max_capacity_gb`` (plus an ``"eviction"``
    # block) to bound it.

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def close(self) -> None:
        if self._lifetime_log is not None:
            with self._lifetime_lock:
                self._lifetime_log.close()
                self._lifetime_log = None

        async def _stop_tasks():
            tasks = [
                t
                for t in asyncio.all_tasks(self._loop)
                if t is not asyncio.current_task()
            ]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        if self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(_stop_tasks(), self._loop)
            try:
                fut.result(timeout=5)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)

        self._loop_thread.join()
        self._loop.close()

        self._store_efd.close()
        self._lookup_efd.close()
        self._load_efd.close()
        logger.info("FSL2Adapter closed")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _run_event_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _get_next_task_id(self) -> L2TaskId:
        tid = self._next_task_id
        self._next_task_id += 1
        return tid

    def _key_to_path(self, key: ObjectKey) -> Path:
        return self._base_path / _object_key_to_filename(key)

    async def _key_exists_on_disk(
        self,
        key: ObjectKey,
    ) -> bool:
        """Check whether the file for *key* exists on disk.

        Uses ``aiofiles.os.path.exists`` so the check is
        non-blocking and always reflects the real FS state,
        which is critical for multi-node shared-FS setups.
        """
        path = self._key_to_path(key)
        return await aiofiles.os.path.exists(path)

    def _key_to_file_and_tmp_path(self, key: ObjectKey) -> tuple[Path, Path]:
        """Return ``(final_path, tmp_path)``.

        When ``relative_tmp_dir`` is configured, the temp file
        is placed under that sub-directory (same behaviour as
        ``FSConnector._get_file_and_tmp_path``).  Otherwise a
        ``.tmp`` suffix is used.
        """
        fname = _object_key_to_filename(key)
        final = self._base_path / fname
        if self._relative_tmp_dir is not None:
            tmp = self._base_path / self._relative_tmp_dir / fname
        else:
            tmp = final.with_suffix(".tmp")
        return final, tmp

    # ---- O_DIRECT helpers -----------------------------------------------

    def _read_with_odirect(
        self,
        file_path: Path,
        dst_buf: Union[bytearray, memoryview, bytes],
    ) -> int:
        """Synchronous O_DIRECT read into *dst_buf*.

        Returns the number of bytes actually read.
        Runs in an executor (not on the event loop).
        """
        fd = -1
        size = len(dst_buf)
        try:
            aligned = self._os_disk_bs > 0 and size % self._os_disk_bs == 0
            if not aligned:
                logger.warning(
                    "Cannot use O_DIRECT for %s, size is not aligned.",
                    file_path,
                )
                with open(file_path, "rb") as f:
                    return _readinto_full(f, dst_buf)

            fd = os.open(
                str(file_path),
                os.O_RDONLY | getattr(os, "O_DIRECT", 0),
            )
            with os.fdopen(fd, "rb", buffering=0) as fdo:
                fd = -1  # now managed by fdopen
                return _readinto_full(fdo, dst_buf)
        except Exception:
            logger.exception("Failed to O_DIRECT read %s", file_path)
            return 0
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _write_with_odirect(self, file_path: Path, buf: bytes) -> None:
        """Synchronous O_DIRECT write of *buf*.

        Runs in an executor (not on the event loop).
        """
        fd = -1
        try:
            fd = os.open(
                str(file_path),
                os.O_CREAT
                | os.O_WRONLY
                | os.O_TRUNC
                | getattr(os, "O_DIRECT", 0),
                0o644,
            )
            os.write(fd, buf)
        except Exception:
            logger.exception("Failed to O_DIRECT write %s", file_path)
            raise
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    # ---- FDP helpers ----------------------------------------------------
    # The following helpers mirror v0.4.4 ``LocalDiskBackend.write_file_fdp``
    # (see lmcache-add-fdp/lmcache/v1/storage_backend/local_disk_backend.py:1139).
    # They are kept synchronous because ``fcntl.ioctl`` is a blocking
    # syscall; the caller is expected to dispatch them through
    # ``self._loop.run_in_executor`` so the asyncio event loop is not
    # stalled.

    def _compute_fdp_stream_id(
        self,
        key: ObjectKey,
        request_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> int:
        """Compute the FDP stream id for a single key.

        For ``cache_salt`` mode the mapping is **direct** (not hashed):
        each distinct ``cache_salt`` is assigned the next stream id in
        round-robin order within ``[start, start + number - 1]``, and
        the same salt always reuses its assigned stream id.  This
        guarantees one cache_salt → one stream id with no collisions.

        For ``request_id`` / ``user_id`` modes the hint key is hashed
        (MD5 mod ``fdp_stream_number``) to map into the stream range.

        Args:
            key: The ObjectKey being stored (provides ``cache_salt``).
            request_id: Optional per-request id (used in
                ``request_id`` mode).
            user_id: Optional raw user id (used in ``user_id`` mode).

        Returns:
            A 1-based FDP stream id, or ``0`` when FDP is disabled /
            no hint key is available (caller should fall back to a
            normal write).
        """
        if not self._use_fdp or self._fdp_stream_number <= 0:
            return 0

        # ---- cache_salt mode: direct mapping (no hash) ----
        if self._fdp_hint_source == "cache_salt":
            salt = key.cache_salt
            if not salt:
                return 0
            stream_id = self._fdp_salt_to_stream.get(salt)
            if stream_id is not None:
                return stream_id
            # A salt that names its own bucket index pins the stream: the
            # index is the offset into this instance's range, so the same
            # bucket lands on the same stream in every process. Round-robin
            # alone is first-seen order, which a restart reshuffles -- the
            # bucket then writes into a stream still holding another
            # bucket's data and the reclaim units mix lifetimes again.
            offset = _bucket_offset_from_salt(salt)
            if offset is None or offset >= self._fdp_stream_number:
                offset = self._fdp_next_stream_offset % self._fdp_stream_number
                self._fdp_next_stream_offset += 1
            stream_id = self._start_fdp_stream_id + offset
            self._fdp_salt_to_stream[salt] = stream_id
            logger.info(
                "FSL2Adapter FDP: assigned cache_salt=%s -> "
                "stream_id=%d (mapping size=%d)",
                salt,
                stream_id,
                len(self._fdp_salt_to_stream),
            )
            return stream_id

        # ---- request_id / user_id mode: hash-based mapping ----
        _, hint_key = select_fdp_hint_key(
            self._fdp_hint_source,
            cache_salt=key.cache_salt,
            request_id=request_id,
            user_id=user_id,
        )
        if hint_key is None:
            return 0

        end_stream_id = (
            self._start_fdp_stream_id + self._fdp_stream_number - 1
        )
        stream_id = (
            self._start_fdp_stream_id
            + extract_string_mod(hint_key, self._fdp_stream_number)
        )
        stream_id = min(stream_id, end_stream_id)

        logger.debug(
            "FSL2Adapter FDP hint selected: hint_source=%s "
            "cache_salt=%s request_id=%s user_id=%s hint_key=%s "
            "stream_id=%d start_fdp_stream_id=%d fdp_stream_number=%d "
            "path=%s",
            self._fdp_hint_source,
            key.cache_salt,
            request_id,
            user_id,
            hint_key,
            stream_id,
            self._start_fdp_stream_id,
            self._fdp_stream_number,
            self._key_to_path(key),
        )
        return stream_id

    def _write_with_fdp(
        self,
        file_path: Path,
        buf: bytes,
        stream_id: int,
    ) -> bool:
        """Write *buf* to *file_path* using FDP stream *stream_id*.

        Combines O_DIRECT (when enabled and aligned) with an
        ``FS_IOC_WRITE_STREAM`` ``SET`` ioctl to associate the write
        with the requested FDP stream.  Mirrors v0.4.4
        ``LocalDiskBackend.write_file_fdp``.

        Args:
            file_path: Destination path (typically the ``.tmp`` path).
            buf: Bytes to write.
            stream_id: 1-based FDP stream id (``0`` = default stream,
                no FDP).

        Returns:
            True on success, False on failure (caller should fall
            back to a normal write).
        """
        size = len(buf)
        aligned = self._os_disk_bs > 0 and size % self._os_disk_bs == 0
        use_odirect = self._use_odirect and aligned

        if use_odirect:
            # O_DIRECT + FDP path: low-level fd + ioctl + write +
            # fsync.  Mirrors the O_DIRECT branch of
            # ``LocalDiskBackend.write_file_fdp``.
            fd = -1
            try:
                fd = os.open(
                    str(file_path),
                    os.O_CREAT
                    | os.O_WRONLY
                    | os.O_TRUNC
                    | getattr(os, "O_DIRECT", 0),
                    0o644,
                )
                # Set FDP stream if requested; ignore failures here
                # (will fall back to default stream for this write).
                if stream_id > 0:
                    set_fdp_stream(fd, stream_id)
                os.write(fd, buf)
                os.fsync(fd)
                return True
            except Exception:
                logger.exception(
                    "FSL2Adapter O_DIRECT+FDP write failed for %s",
                    file_path,
                )
                return False
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        # Normal path: Python open + ioctl + write + flush + fsync.
        try:
            with open(file_path, "wb") as f:
                fd = f.fileno()
                if stream_id > 0:
                    set_fdp_stream(fd, stream_id)
                f.write(buf)
                f.flush()
                os.fsync(fd)
            return True
        except Exception:
            logger.exception(
                "FSL2Adapter FDP write failed for %s", file_path
            )
            return False

    # ---- store ----------------------------------------------------------

    async def _write_key_to_tmp(
        self,
        key: ObjectKey,
        buf: memoryview,
        tmp_path: Path,
        request_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> bool:
        """Write *buf* to *tmp_path* for a single key.

        Dispatches to the FDP write path when ``use_fdp`` is enabled
        and a non-zero stream id is computed; otherwise uses the
        original O_DIRECT / aiofiles write path verbatim.  The two
        strategies are mutually exclusive per key and never share
        partial state: if the FDP attempt fails, any partially
        written tmp file is removed before the original path reopens
        it, so stale bytes from the FDP attempt cannot leak into the
        final object.

        Args:
            key: ObjectKey being stored (provides ``cache_salt`` for
                the FDP hint).
            buf: Payload bytes to write.
            tmp_path: Destination temp path; renamed to the final
                path by the caller on success.
            request_id: Optional per-request id forwarded to the FDP
                hint source.
            user_id: Optional raw user id forwarded to the FDP hint
                source.

        Returns:
            ``True`` if the write was performed via the FDP path,
            ``False`` if via the original path.  Used only for debug
            logging; the caller should treat any non-raising return
            as success.

        Raises:
            Exception: If the original (fallback) write fails.  FDP
                only failures are swallowed and trigger a fallback.
        """
        # ---- FDP path (preferred when enabled) ----
        if self._use_fdp:
            stream_id = self._compute_fdp_stream_id(
                key,
                request_id=request_id,
                user_id=user_id,
            )
            if stream_id > 0:
                try:
                    wrote_ok = await self._loop.run_in_executor(
                        None,
                        self._write_with_fdp,
                        tmp_path,
                        buf,
                        stream_id,
                    )
                except Exception:
                    wrote_ok = False
                    logger.exception(
                        "FSL2Adapter FDP executor raised for %s",
                        tmp_path,
                    )
                if wrote_ok:
                    return True

                # FDP failed — remove any partial file before the
                # fallback reopens the path, so stale bytes from the
                # FDP attempt cannot leak into the final object.
                logger.warning(
                    "FSL2Adapter FDP write failed for %s; "
                    "falling back to non-FDP write",
                    tmp_path,
                )
                try:
                    os.unlink(tmp_path)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning(
                        "Could not clean up partial FDP file %s",
                        tmp_path,
                    )

        # ---- Original path (O_DIRECT / aiofiles) ----
        size = len(buf)
        do_odirect = self._use_odirect
        if do_odirect:
            aligned = (
                self._os_disk_bs > 0 and size % self._os_disk_bs == 0
            )
            if not aligned:
                logger.warning(
                    "Cannot use O_DIRECT for writing size %d, "
                    "not aligned to block size %d.",
                    size,
                    self._os_disk_bs,
                )
                do_odirect = False

        if do_odirect:
            await self._loop.run_in_executor(
                None,
                self._write_with_odirect,
                tmp_path,
                buf,
            )
        else:
            async with aiofiles.open(tmp_path, "wb") as f:
                await f.write(buf)
        return False

    async def _execute_store(
        self,
        keys: list[ObjectKey],
        objects: list[MemoryObj],
        task_id: L2TaskId,
        request_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> None:
        success = True
        bytes_written = 0
        stored_keys: list[ObjectKey] = []
        stored_sizes: list[int] = []
        try:
            for key, obj in zip(keys, objects, strict=True):
                file_path, tmp_path = self._key_to_file_and_tmp_path(key)

                # Claim the key before touching disk, so a concurrent store task for
                # the same key cannot also pass the existence check and write the
                # same temp path.
                with self._accounting_lock:
                    if key in self._storing_keys or key in self._accounted_sizes:
                        continue
                    self._storing_keys.add(key)
                claimed = True

                try:
                    # Skip if already stored on disk (e.g. written by a process whose
                    # files were not recovered). Inside the try so the claim is
                    # released whatever happens.
                    if await aiofiles.os.path.exists(file_path):
                        continue
                    buf = obj.byte_array
                    size = len(buf)
                    used_fdp = await self._write_key_to_tmp(
                        key,
                        buf,
                        tmp_path,
                        request_id=request_id,
                        user_id=user_id,
                    )
                    await aiofiles.os.replace(tmp_path, file_path)
                    self._lifetime_event("S", file_path.name, size)
                    bytes_written += size
                    with self._accounting_lock:
                        self._storing_keys.discard(key)
                        first_time = key not in self._accounted_sizes
                        if first_time:
                            self._accounted_sizes[key] = size
                    claimed = False
                    if first_time:
                        stored_keys.append(key)
                        stored_sizes.append(size)
                    logger.debug(
                        "FSL2Adapter stored key %s (%d bytes, fdp=%s)",
                        file_path.name,
                        size,
                        used_fdp,
                    )
                except Exception:
                    logger.exception(
                        "FSL2Adapter failed to store %s",
                        file_path,
                    )
                    if await aiofiles.os.path.exists(tmp_path):
                        await aiofiles.os.unlink(tmp_path)
                    success = False
                finally:
                    if claimed:
                        with self._accounting_lock:
                            self._storing_keys.discard(key)
        except Exception:
            logger.exception(
                "FSL2Adapter store task %s failed",
                task_id,
            )
            success = False

        if stored_keys:
            self._notify_keys_stored(stored_keys, stored_sizes)

        with self._lock:
            self._completed_store_tasks[task_id] = L2StoreResult(success, bytes_written)
        self._store_efd.notify()

    # ---- lookup ---------------------------------------------------------

    async def _execute_lookup(
        self,
        keys: list[ObjectKey],
        task_id: L2TaskId,
    ) -> None:
        bitmap = Bitmap(len(keys))
        for i, key in enumerate(keys):
            if not await self._key_exists_on_disk(key):
                continue
            bitmap.set(i)

        with self._lock:
            self._completed_lookup_tasks[task_id] = bitmap
        self._lookup_efd.notify()

    # ---- load -----------------------------------------------------------

    async def _execute_load(
        self,
        keys: list[ObjectKey],
        objects: list[MemoryObj],
        task_id: L2TaskId,
    ) -> None:
        bitmap = Bitmap(len(keys))
        for i, key in enumerate(keys):
            file_path = self._key_to_path(key)
            try:
                dst_buf = objects[i].byte_array
                expected = len(dst_buf)
                num_read: Optional[int] = None

                # O_DIRECT path (sync, via executor)
                if self._use_odirect:
                    num_read = await self._loop.run_in_executor(
                        None,
                        self._read_with_odirect,
                        file_path,
                        dst_buf,
                    )
                    if num_read != expected:
                        logger.warning(
                            "Incomplete O_DIRECT read for %s: expected %d, got %d",
                            file_path.name,
                            expected,
                            num_read or 0,
                        )
                    else:
                        bitmap.set(i)
                        logger.debug(
                            "FSL2Adapter loaded key %s (%d bytes, O_DIRECT)",
                            file_path.name,
                            num_read,
                        )
                    continue

                # Standard async path with optional
                # read-ahead
                expected = len(dst_buf)
                async with aiofiles.open(file_path, "rb") as f:
                    if self._read_ahead_size is None:
                        num_read = await _async_readinto_full(f, dst_buf)
                    else:
                        if not isinstance(dst_buf, memoryview):
                            dst_buf = memoryview(dst_buf)
                        # Trigger readahead with a
                        # small initial read
                        ra = self._read_ahead_size
                        n_head = await _async_readinto_full(f, dst_buf[:ra])
                        if n_head == ra:
                            n_tail = await _async_readinto_full(f, dst_buf[ra:])
                            num_read = n_head + n_tail
                        else:
                            num_read = n_head

                    if num_read != expected:
                        logger.warning(
                            "Incomplete read for %s: expected %d, got %d",
                            file_path.name,
                            expected,
                            num_read,
                        )
                        continue

                    bitmap.set(i)
                    logger.debug(
                        "FSL2Adapter loaded key %s (%d bytes)",
                        file_path.name,
                        num_read,
                    )
            except FileNotFoundError:
                continue
            except Exception:
                logger.exception(
                    "FSL2Adapter failed to load %s",
                    file_path,
                )
                continue

        loaded_keys = [keys[i] for i in bitmap.get_indices_list()]
        for k in loaded_keys:
            self._lifetime_event("A", self._key_to_path(k).name, 0)
        if loaded_keys:
            self._notify_keys_accessed(loaded_keys)

        with self._lock:
            self._completed_load_tasks[task_id] = bitmap
        self._load_efd.notify()

    def _lifetime_event(self, kind: str, name: str, size: int) -> None:
        """Append one lifetime event; a no-op unless LMCACHE_LIFETIME_LOG_DIR is set."""
        if self._lifetime_log is None:
            return
        try:
            with self._lifetime_lock:
                self._lifetime_log.write("%.3f\t%s\t%s\t%d\n" % (time.time(), kind, name, size))
        except Exception:
            pass

    # ---- delete ---------------------------------------------------------

    async def _execute_delete(
        self, keys: list[ObjectKey]
    ) -> tuple[list[ObjectKey], list[int]]:
        """Unlink each key's file concurrently; return removed keys + sizes."""
        sem = asyncio.Semaphore(self._DELETE_CONCURRENCY)

        async def _delete_one(key: ObjectKey) -> tuple[ObjectKey, int] | None:
            file_path = self._key_to_path(key)
            async with sem:
                try:
                    size = (await aiofiles.os.stat(file_path)).st_size
                    await aiofiles.os.unlink(file_path)
                    self._lifetime_event("D", file_path.name, size)
                except FileNotFoundError:
                    return None
                except Exception:
                    logger.exception(
                        "FSL2Adapter failed to delete %s",
                        file_path,
                    )
                    return None
            return key, size

        results = await asyncio.gather(*(_delete_one(k) for k in keys))

        deleted_keys: list[ObjectKey] = []
        deleted_sizes: list[int] = []
        with self._accounting_lock:
            for res in results:
                if res is not None:
                    key, _disk_size = res
                    # Subtract the size this key was accounted with -- not the size
                    # found on disk -- so every add has exactly one matching subtract.
                    # A file this adapter never accounted subtracts nothing.
                    deleted_keys.append(key)
                    deleted_sizes.append(self._accounted_sizes.pop(key, 0))
        return deleted_keys, deleted_sizes


# Self-register config type and adapter factory
register_l2_adapter_type("fs", FSL2AdapterConfig)


def _create_fs_adapter(
    config: L2AdapterConfigBase,
    l1_memory_desc: "Optional[L1MemoryDesc]" = None,
) -> L2AdapterInterface:
    """Create an FSL2Adapter from config."""
    return FSL2Adapter(config)  # type: ignore[arg-type]


register_l2_adapter_factory("fs", _create_fs_adapter)
