# SPDX-License-Identifier: Apache-2.0
"""hf3fs (3FS native) L2 storage backend profile.

Builds the ``lmcache.lmcache_hf3fs`` extension when the 3FS USRBIO SDK is
available.  Enabled via ``BUILD_HF3FS=1`` or auto-detected through
``HF3FS_INCLUDE_DIR``.
"""

# Standard
from typing import TYPE_CHECKING
from pathlib import Path
import os

if TYPE_CHECKING:
    # Third Party
    from setuptools.extension import Extension

# First Party
from setup_extensions.storage_backend_profiles import StorageBackendProfile

ROOT_DIR = Path(__file__).parent.parent.parent


class Hf3fsStorageBackend(StorageBackendProfile):
    """Native 3FS (hf3fs) L2 storage backend with FDP write-stream support."""

    name = "hf3fs"
    env_var = "BUILD_WITH_HF3FS"

    def detect(self) -> bool:
        """Detect the 3FS USRBIO SDK via env vars."""
        env = os.environ.get("BUILD_HF3FS")
        if env is not None:
            return env == "1"
        return os.environ.get("HF3FS_INCLUDE_DIR", "") != ""

    def build(self, extra_cxx_flags: list[str]) -> list["Extension"]:
        """Build the hf3fs CppExtension."""
        # Third Party
        from torch.utils import cpp_extension

        hf3fs_include = os.environ.get("HF3FS_INCLUDE_DIR", "")
        hf3fs_lib = os.environ.get("HF3FS_LIB_DIR", "")
        include_dirs = [
            str(ROOT_DIR / "csrc/storage_backends"),
            str(ROOT_DIR / "csrc/storage_backends/hf3fs"),
        ]
        if hf3fs_include:
            include_dirs.extend(hf3fs_include.split(";"))
        library_dirs: list[str] = []
        if hf3fs_lib:
            library_dirs.extend(hf3fs_lib.split(";"))
        return [
            cpp_extension.CppExtension(
                "lmcache.lmcache_hf3fs",
                sources=[
                    str(ROOT_DIR / "csrc/storage_backends/hf3fs/pybind.cpp"),
                    str(ROOT_DIR / "csrc/storage_backends/hf3fs/connector.cpp"),
                ],
                include_dirs=include_dirs,
                library_dirs=library_dirs,
                libraries=["hf3fs_api_shared"],
                runtime_library_dirs=library_dirs,
                extra_compile_args={
                    "cxx": extra_cxx_flags + ["-O3", "-std=c++17"],
                },
            ),
        ]
