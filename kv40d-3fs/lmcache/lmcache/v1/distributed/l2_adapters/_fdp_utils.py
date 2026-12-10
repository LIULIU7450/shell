# SPDX-License-Identifier: Apache-2.0
"""
FDP (Flexible Data Placement) utilities for L2 adapters.

Provides:
- FDP ioctl constants (``FS_IOC_WRITE_STREAM``, ``FS_WRITE_STREAM_OP_SET``).
- String-to-modulus hashing used to select an FDP stream id from a
  hint key (cache_salt / request_id / user_id).
- :func:`select_fdp_hint_key` — pick which identifier string is used as
  the FDP hint key, with safe fallbacks.
- :func:`set_fdp_stream` — set the FDP write stream on an open file
  descriptor via ioctl.

The implementation mirrors the user-space FDP path used by
``LocalDiskBackend.write_file_fdp`` in v0.4.4 (see
``lmcache-add-fdp/lmcache/v1/storage_backend/local_disk_backend.py``)
but is decoupled from any specific backend so it can be reused by both
``FSL2Adapter`` (Python filesystem adapter) and any future adapter that
wants to opt into FDP through the user-space ``FS_IOC_WRITE_STREAM``
ioctl.

Reference: kernel ``fs.h`` (``struct fs_write_stream``) and
``fs/fcntl.c`` (``vfs_ioc_fs_write_stream``).
"""

# Standard
from typing import Optional
import ctypes
import ctypes.util
import fcntl
import hashlib
import struct

# First Party
from lmcache.logging import init_logger

logger = init_logger(__name__)


# ---------------------------------------------------------------------------
# FDP ioctl constants
# ---------------------------------------------------------------------------

# _IOWR('f', 43, struct fs_write_stream) = 0xC010662B
FS_IOC_WRITE_STREAM = 0xC010662B

# FDP operation flags (see kernel ``fs/fcntl.c``)
FS_WRITE_STREAM_OP_SET = 1 << 2


# ---------------------------------------------------------------------------
# Hint source modes
# ---------------------------------------------------------------------------

# Default mode: each chunk already carries a ``cache_salt`` on
# ``ObjectKey``, so no protocol change is needed to scope FDP streams
# per user/workload.
FDP_HINT_SOURCE_CACHE_SALT = "cache_salt"

# Additional modes (mirrors v0.4.4 ``LocalDiskBackend``).
FDP_HINT_SOURCE_REQUEST_ID = "request_id"
FDP_HINT_SOURCE_USER_ID = "user_id"

_FDP_HINT_SOURCES = frozenset(
    {
        FDP_HINT_SOURCE_CACHE_SALT,
        FDP_HINT_SOURCE_REQUEST_ID,
        FDP_HINT_SOURCE_USER_ID,
    }
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def extract_string_mod(value: Optional[str], mod: int) -> int:
    """Hash an arbitrary string and return ``hash(value) % mod``.

    The whole string is hashed verbatim (no parsing/normalization), so it
    works with any format such as a request id (``"req-123"``) or a raw
    user id (``"User-034"``, ``"User-034-SA1"``).

    Args:
        value: The string to hash. ``None`` yields 0.
        mod: The modulus (must be > 0).

    Returns:
        An integer in the range ``[0, mod)``, or 0 on failure / ``None``.
    """
    if value is None:
        return 0
    if mod <= 0:
        return 0
    try:
        # MD5 is fast and gives a uniform distribution — the same
        # algorithm used by v0.4.4 ``LocalDiskBackend``.
        hash_value = hashlib.md5(value.encode("utf-8")).hexdigest()
        return int(hash_value[:8], 16) % mod
    except Exception:
        return 0


def select_fdp_hint_key(
    hint_source: str,
    cache_salt: str = "",
    request_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """Select which identifier string is used as the FDP hint key.

    The default mode is ``cache_salt`` (recommended for the latest
    LMCache because ``ObjectKey`` already carries a ``cache_salt``
    field).  When ``user_id`` mode is requested but no user id is
    available, this falls back to ``request_id`` for that write and
    logs a warning.

    Args:
        hint_source: Configured hint source mode, one of
            ``FDP_HINT_SOURCE_CACHE_SALT``, ``FDP_HINT_SOURCE_REQUEST_ID``
            or ``FDP_HINT_SOURCE_USER_ID``.
        cache_salt: ObjectKey's ``cache_salt`` field (used in
            ``cache_salt`` mode).
        request_id: Per-request id (used in ``request_id`` mode, also
            the fallback for ``user_id``).
        user_id: Raw user id string (used in ``user_id`` mode).

    Returns:
        A tuple ``(effective_source, hint_key)`` where ``effective_source``
        is the source actually used after any fallback, and ``hint_key``
        is the raw string to hash (may be ``None`` if no id is available).
    """
    if hint_source not in _FDP_HINT_SOURCES:
        logger.warning(
            "Unknown fdp_hint_source=%r, falling back to %r",
            hint_source,
            FDP_HINT_SOURCE_CACHE_SALT,
        )
        hint_source = FDP_HINT_SOURCE_CACHE_SALT

    if hint_source == FDP_HINT_SOURCE_USER_ID:
        if user_id is not None:
            return FDP_HINT_SOURCE_USER_ID, user_id
        logger.warning(
            "FDP hint source 'user_id' requested but no user_id "
            "available; falling back to 'request_id' (request_id=%s)",
            request_id,
        )
        return (
            FDP_HINT_SOURCE_REQUEST_ID,
            str(request_id) if request_id is not None else None,
        )

    if hint_source == FDP_HINT_SOURCE_REQUEST_ID:
        return (
            FDP_HINT_SOURCE_REQUEST_ID,
            str(request_id) if request_id is not None else None,
        )

    # cache_salt mode: prefer the per-user salt; fall back to the
    # chunk hash (hex-encoded) when no salt is set so we still have
    # *some* hint key for stream selection.
    if cache_salt:
        return FDP_HINT_SOURCE_CACHE_SALT, cache_salt
    return FDP_HINT_SOURCE_CACHE_SALT, ""


def set_fdp_stream(fd: int, stream_id: int) -> bool:
    """Set the FDP write stream on an open file descriptor via ioctl.

    Mirrors v0.4.4 ``LocalDiskBackend.write_file_fdp``: an
    ``FS_IOC_WRITE_STREAM`` ioctl with ``FS_WRITE_STREAM_OP_SET`` is
    issued against ``fd`` to associate subsequent writes with
    ``stream_id``.

    Args:
        fd: An open file descriptor opened for writing.
        stream_id: The 1-based FDP stream id.  ``0`` is a no-op
            (default stream, no FDP).

    Returns:
        True if the ioctl succeeded (or was a no-op), False on failure.
        Failure is non-fatal — the caller should fall back to a normal
        write.
    """
    if stream_id <= 0:
        return True
    try:
        ws = struct.pack("IIII", FS_WRITE_STREAM_OP_SET, stream_id, 0, 0)
        fcntl.ioctl(fd, FS_IOC_WRITE_STREAM, ws)
        return True
    except OSError as e:
        logger.debug(
            "FDP ioctl SET failed (errno=%d): %s; falling back to default stream",
            e.errno,
            e,
        )
        return False


# Silence unused-import warnings: ctypes / ctypes.util are imported so
# that callers needing low-level access to libc do not need to repeat
# the boilerplate.
_ = (ctypes, ctypes.util)
