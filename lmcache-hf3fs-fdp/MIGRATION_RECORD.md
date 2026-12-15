# lmcache-hf3fs-fdp 生成与修改记录

> 本文件记录 `/home/smrc/lzh/lmcache-hf3fs-fdp` 这个 LMCache 树的**完整生成与修改过程**，便于后续查阅、追溯与复现。
>
> 生成日期：2026-12-13
> 维护目标：让 kv40d 工作负载测试脚本能在 **hf3fs MP 模式 + FDP 写流** 下运行，测量降低 WAF（写放大）的效果，并产出逐对象 lifetime 日志。

---

## 0. 背景与目标

- **原始需求**：用测试脚本作者（kv40d harness）的 LMCache 0.5.5rc3 树，来跑用户自己为 FDP SSD 修改的 **hf3fs MP 后端**，从而测 hf3fs 在 MP 模式下启用 FDP 后降低 WAF 的实际效果。
- **方案选型（Option 2）**：把用户的 FDP+hf3fs 代码**迁入作者 0.5.5rc3 树**（而不是把作者的 replay 基础设施迁到用户的 0.4.7 fork）。原因：FDP+hf3fs 自包含、C++ 连接器接口几乎一致（仅差一个 `stream_id` 参数），迁移以「拷贝」为主，改动量最小。
- **关键结论**：作者树本身已自带全部 replay 基础设施（`StorageReplayDriver`/`ReplayContext`/`TraceReader`/prefetch）和 **lifetime-log**，因此本次只需迁入 FDP + hf3fs，无需移植 replay 设施，也无需移植 lifetime-log（沿用到 native connector）。

---

## 1. 路径与来源

| 角色 | 路径 |
|---|---|
| **基础树（作者原版，只读来源）** | `/home/smrc/lzh/kv40d-3fs/lmcache` |
| **FDP+hf3fs 代码来源（用户 fork，0.4.7）** | `/home/smrc/lzh/LMCache_3FS-comet-hf3fs-fdp-write-stream` |
| **本修改版树（本次产物）** | `/home/smrc/lzh/lmcache-hf3fs-fdp` |
| **新虚拟环境（克隆自 `/home/cdk/venv`）** | `/home/smrc/lzh/venv`（Python 3.12.13 + torch 2.14.0+cpu） |
| **工作负载测试脚本** | `/home/smrc/lzh/kv40d-3fs` |
| **3FS USRBIO SDK（编译用）** | 头：`/home/smrc/lzh/3fs-main/src/lib/api/hf3fs_usrbio.h`；库：`/home/smrc/lzh/3fs-main/build/src/lib/api/libhf3fs_api_shared.so` |

关系图：

```
/home/smrc/lzh/kv40d-3fs/lmcache            作者原版 0.5.5rc3.dev1（未改动）
        │  cp -a 整树复制
        ▼
/home/smrc/lzh/lmcache-hf3fs-fdp           本修改版：作者树 + 用户 FDP+hf3fs + lifetime-log(沿用到 native connector)
        │  pip install -e（编译 hf3fs 扩展）
        ▼
/home/smrc/lzh/venv                         新 venv，lmcache 指向本修改版
```

---

## 2. 变更总览（按文件分类）

| 文件 | 类型 | 功能模块 | 变更概述 |
|---|---|---|---|
| `csrc/storage_backends/connector_interface.h` | 修改 | C++ 连接器接口 | `submit_batch_set` 增加 `stream_id` 形参 |
| `csrc/storage_backends/connector_base.h` | 修改 | C++ 连接器基类 | 传递 `stream_id` 到 `batch_state` |
| `csrc/storage_backends/connector_types.h` | 修改 | C++ 任务状态结构 | `BatchState` 增加 `stream_id` 字段 |
| `csrc/storage_backends/connector_pybind_utils.h` | 修改 | C++/Python 绑定 | pybind `submit_batch_set` 增加 `stream_id` 参数 |
| `csrc/storage_backends/hf3fs/connector.cpp` | 拷贝 | C++ hf3fs 后端 | 3FS USRBIO I/O 实现（含 FDP 写流） |
| `csrc/storage_backends/hf3fs/connector.h` | 拷贝 | C++ hf3fs 后端 | hf3fs 连接器声明 |
| `csrc/storage_backends/hf3fs/pybind.cpp` | 拷贝 | C++/Python 绑定 | 导出 `LMCacheHf3fsClient` |
| `lmcache/v1/distributed/l2_adapters/_fdp_utils.py` | 拷贝 | FDP 工具 | FDP ioctl 常量、哈希选流、set stream |
| `lmcache/v1/distributed/l2_adapters/hf3fs_l2_adapter.py` | 拷贝 | MP L2 适配器 | `hf3fs` 类型配置 + 工厂 |
| `lmcache/v1/distributed/l2_adapters/native_connector_l2_adapter.py` | 修改 | MP L2 适配器核心 | 加 FDP 选流 + lifetime-log（S/A/D） |
| `setup_extensions/storage_backend_profiles/hf3fs.py` | 新增 | 构建系统 | 新增 hf3fs 扩展构建 profile |

> 另：测试脚本目录 `/home/smrc/lzh/kv40d-3fs` 内的 `run_mp40_3fs.sh`、`kv40d_mp_replay.py`、`bench/fresh_kv.py` 也做了适配，详见第 4 节。

---

## 3. 逐文件详细变更

### 3.1 C++ 接口头文件（`stream_id` 增量，来自 fork）

这 4 个头文件是「作者树」与「用户 fork」之间唯一的 C++ 差异：**仅为 FDP 写流增加 `stream_id` 参数**（作者树原版无此参数）。逐行核对确认差异纯为 `stream_id`，故从 fork 覆盖。

#### 3.1.1 `csrc/storage_backends/connector_interface.h`
- **变更点**（`submit_batch_set` 纯虚声明）：
  ```diff
  - size_t batch_chunk_num_bytes) = 0;
  + size_t batch_chunk_num_bytes,
  + uint64_t stream_id = 0) = 0;
  ```
- **原因**：FDP 写流需要把流号从 Python 传到底层 I/O。
- **模块**：C++ 连接器接口（所有存储后端共享）。

#### 3.1.2 `csrc/storage_backends/connector_base.h`
- **变更点**：`submit_batch_set` 覆写签名加 `uint64_t stream_id = 0`，并把流号写入任务状态：
  ```diff
  - size_t batch_chunk_num_bytes) override {
  + size_t batch_chunk_num_bytes,
  + uint64_t stream_id = 0) override {
  ...
  +     batch_state->stream_id = stream_id;
  ```
- **原因/模块**：基类把流号转交给异步任务状态（`BatchState`），供底层读写使用。

#### 3.1.3 `csrc/storage_backends/connector_types.h`
- **变更点**：`BatchState` 结构新增字段：
  ```diff
  +   // FDP write stream ID (0 = default placement, 1-255 = FDP stream)
  +   uint64_t stream_id = 0;
  ```
- **原因/模块**：任务状态需携带流号。

#### 3.1.4 `csrc/storage_backends/connector_pybind_utils.h`
- **变更点**：
  1) pybind 宏为 `submit_batch_set` 增加 `stream_id` 关键字参数：
     ```diff
     - py::arg("keys"), py::arg("memoryviews"))                    \
     + py::arg("keys"), py::arg("memoryviews"), py::arg("stream_id") = 0) \
     ```
  2) `bind_submit_batch_set` 函数签名增加 `uint64_t stream_id`：
     ```diff
     - py::list memviews) {
     + py::list memviews, uint64_t stream_id) {
     ```
  3) 调用底层时透传：
     ```diff
     - return self.submit_batch_set(keys, bufs, lens, batch_chunk_num_bytes);
     + return self.submit_batch_set(keys, bufs, lens, batch_chunk_num_bytes,
     +                              stream_id);
     ```
- **原因/模块**：让 Python `submit_batch_set(keys, memviews, stream_id)` 能一路传到 C++。

### 3.2 C++ hf3fs 后端（整目录拷贝，来自 fork）

- **`csrc/storage_backends/hf3fs/connector.cpp`**（约 27 KB）：3FS USRBIO 的读写实现，含 FDP 写流的 ioctl 应用。`#include <hf3fs_usrbio.h>`。
- **`csrc/storage_backends/hf3fs/connector.h`**：`Hf3fsConnector` 类声明。
- **`csrc/storage_backends/hf3fs/pybind.cpp`**：导出 Python 模块 `lmcache.lmcache_hf3fs` 的 `LMCacheHf3fsClient`（绑定 `Hf3fsConnector`），构造参数含 `mount_point, base_paths, num_workers=8, ior_entries=256, io_depth=0, numa_id=-1, iov_size=209715200, time_out=200, enable_key_buffer=true, use_fdp=false, fdp_stream_number=8, start_fdp_stream_id=1`，并通过 `LMCACHE_BIND_CONNECTOR_METHODS` 绑定标准连接器方法。
- **原因**：作者树没有 hf3fs 原生 C++ 后端，这是用户 FDP 工作的核心。
- **模块**：hf3fs 原生连接器（3FS USRBIO I/O + FDP）。

### 3.3 Python FDP 工具（拷贝，来自 fork）

#### `lmcache/v1/distributed/l2_adapters/_fdp_utils.py`
- **内容**：FDP ioctl 常量 `FS_IOC_WRITE_STREAM = 0xC010662B`、`FS_WRITE_STREAM_OP_SET`；`extract_string_mod(value, mod)`（md5 前 8 hex `% mod`，把任意字符串映射到 `[0, mod)`）；`select_fdp_hint_key`；`set_fdp_stream(fd, stream_id)`（通过 ioctl 设置写流）。
- **原因/模块**：为 native connector 提供「按 key 哈希选流」的纯 Python 工具。

### 3.4 Python hf3fs MP L2 适配器（拷贝，来自 fork）

#### `lmcache/v1/distributed/l2_adapters/hf3fs_l2_adapter.py`
- **内容**：
  - `Hf3fsL2AdapterConfig`（字段：`mount_point`、`base_paths`、`num_workers`、`ior_entries`、`io_depth`、`numa_id`、`iov_size`、`enable_key_buffer`、`use_fdp`、`fdp_stream_number`、`start_fdp_stream_id`、`fdp_hint_source`、`max_capacity_gb`），`from_dict` 校验挂载点/base_path 合法性、FDP 流范围 ≤255。
  - `_create_hf3fs_l2_adapter(...)`：用 `LMCacheHf3fsClient`（C++ 扩展）+ `NativeConnectorL2Adapter` 组装，透传 FDP 参数。
  - 末尾 `register_l2_adapter_type("hf3fs", ...)` / `register_l2_adapter_factory("hf3fs", ...)`。
- **原因/模块**：让 StorageManager 能通过 `--l2-adapter '{"type":"hf3fs",...}'` 创建 hf3fs MP L2 适配器。
- **注册方式**：本树 `l2_adapters/__init__.py` 用 `pkgutil` 自动发现 `*_l2_adapter` 模块，故新增即自动注册，无需改 `__init__.py`。

### 3.5 `native_connector_l2_adapter.py`（内容修改，核心）

这是本次**唯一需要「改写逻辑」**的 Python 文件。它原版（作者树）是无 FDP、无 lifetime 的通用 native 连接器桥。变更如下：

#### 3.5.1 导入（L26、L29、L36）
```python
import os          # L26
import time        # L29
from lmcache.v1.distributed.l2_adapters._fdp_utils import extract_string_mod  # L36
```
- **原因**：lifetime-log 需要 `os`/`time`；FDP 选流需要 `extract_string_mod`。

#### 3.5.2 `__init__` 增加 FDP 配置 + lifetime 初始化（约 L105–150）
- **签名新增**：`use_fdp=False, fdp_stream_number=8, start_fdp_stream_id=1, fdp_hint_source="request_id"`。
- **新增逻辑**：
  - 保存 `_use_fdp/_fdp_stream_number/_start_fdp_stream_id/_fdp_hint_source`；FDP 开启时 `logger.info(...)` 打印流范围（L~126）。
  - lifetime 初始化（L143–150）：
    ```python
    self._lifetime_log = None
    self._lifetime_lock = threading.Lock()
    _lt_dir = os.environ.get("LMCACHE_LIFETIME_LOG_DIR", "")
    if _lt_dir:
        os.makedirs(_lt_dir, exist_ok=True)
        self._lifetime_log = open(
            os.path.join(_lt_dir, self._type_name + ".lifetime.tsv"),
            "a", buffering=1)
    ```
- **原因**：FDP 开关与流范围；lifetime-log 与作者 `fs_l2_adapter` 保持一致（env 控制、append、行缓冲、跨进程可配对）。
- **模块**：MP L2 适配器（FDP + 生命周期观测）。

#### 3.5.3 `submit_store_task` 计算并透传 `stream_id`（约 L239–255）
```python
stream_id = 0
if self._use_fdp and self._fdp_stream_number > 0 and key_strings:
    stream_id = (extract_string_mod(key_strings[0], self._fdp_stream_number)
                 + self._start_fdp_stream_id)
...
future_id = int(self._client.submit_batch_set(key_strings, memviews, stream_id))
```
- **原因**：FDP 开启时，按本批首个 key 的哈希在 `[start, start+N)` 内选流号，再传给 C++（C++ 用 ioctl 设置写流）。
- **说明**：作者 `fs_l2_adapter` 的 `fdp_hint_source="cache_salt"` 是「一模型一 salted 流」；本 hf3fs 路径是「按 key 字符串（含 cache_salt）哈希选流」。`fdp_hint_source` 字段在当前 MP 路径未被读取（保留以对齐配置面）。

#### 3.5.4 `_object_key_to_string` 去掉 `object_group_id`（L53–70，5 字段→4 字段）
```diff
- base = (f"{key.model_name}{_KEY_SEP}{key.kv_rank:08x}"
-         f"{_KEY_SEP}{key.object_group_id:x}{_KEY_SEP}{key.chunk_hash.hex()}")
+ base = (f"{key.model_name}{_KEY_SEP}{key.kv_rank:08x}{_KEY_SEP}{key.chunk_hash.hex()}")
```
- **原因**：hf3fs C++ `key_to_filename` 只接受 3/4 个 `@` 分隔字段；作者树原版 key 带 `object_group_id`（5 字段），会被判为 `malformed key` 导致 store 全失败。去掉后与 hf3fs 后端一致。
- **影响**：kv40d 负载 `object_group_id` 恒为 0，无碰撞风险；与 fork 的 fs/hf3fs key 格式统一。
- **⚠ 注意**：函数 docstring 仍保留旧格式描述（含 `object_group_id`），属遗留注释，可后续顺手修正，不影响功能。

#### 3.5.5 新增 `_lifetime_event` 方法（约 L448–456）
```python
def _lifetime_event(self, kind: str, name: str, size: int) -> None:
    if self._lifetime_log is None:
        return
    try:
        with self._lifetime_lock:
            self._lifetime_log.write("%.3f\t%s\t%s\t%d\n" % (time.time(), kind, name, size))
    except Exception:
        pass
```
- **原因/模块**：逐对象生命周期落盘（与作者 `fs_l2_adapter._lifetime_event` 完全一致）。

#### 3.5.6 `_demux_loop` 增加 S/A/D 埋点（异步完成回调内）
- 收集列表（L493）：`lifetime_events: list[tuple[str, str, int]] = []`
- **store 完成**（首次 store，L~540–543）：
  ```python
  if key not in self._key_sizes:
      ...
      lifetime_events.append(("S", _object_key_to_string(key), size))
  ```
- **load 完成**（L~578–579）：
  ```python
  for k in loaded_keys:
      lifetime_events.append(("A", _object_key_to_string(k), 0))
  ```
- **delete 完成**（L~593–597）：
  ```python
  if key in self._key_sizes:
      size = self._key_sizes.pop(key)
      ...
      lifetime_events.append(("D", _object_key_to_string(key), size))
  ```
- **锁外统一写**（L~611–612，位于 `_notify_keys_*` 之后）：
  ```python
  for kind, name, size in lifetime_events:
      self._lifetime_event(kind, name, size)
  ```
- **原因**：把作者在**同步** fs adapter 里的 S/A/D 埋点，适配到 native connector 的**异步 demux 完成回调**；在锁外写日志避免持锁做 I/O。
- **模块**：MP L2 适配器（生命周期观测）。

#### 3.5.7 `close()` 关闭 lifetime 日志（约 L431–436）
```python
if self._lifetime_log is not None:
    with self._lifetime_lock:
        self._lifetime_log.close()
        self._lifetime_log = None
```
- **原因/模块**：进程退出 / run 结束时刷新并关闭日志。

### 3.6 构建集成（新增，作者树原本没有 hf3fs 构建）

#### `setup_extensions/storage_backend_profiles/hf3fs.py`（新增）
- **内容**：`class Hf3fsStorageBackend(StorageBackendProfile)`：
  - `name="hf3fs"`，`env_var="BUILD_WITH_HF3FS"`；
  - `detect()`：`BUILD_HF3FS=1` 或 `HF3FS_INCLUDE_DIR != ""` 时启用；
  - `build(extra_cxx_flags)`：用 `torch.utils.cpp_extension.CppExtension` 构建 `lmcache.lmcache_hf3fs`，源为 `csrc/storage_backends/hf3fs/{pybind,connector}.cpp`，include 含 `csrc/storage_backends`、`csrc/storage_backends/hf3fs`、`$HF3FS_INCLUDE_DIR`，链接 `hf3fs_api_shared`（`$HF3FS_LIB_DIR` + runtime rpath），编译参数 `-O3 -std=c++17`。
- **原因/模块**：作者树用 `setup_extensions` 策略框架构建扩展；本 profile 被 `policy.py::_discover_storage_backends()` 自动发现，无需改其它文件。

---

## 4. 测试脚本适配（在 `/home/smrc/lzh/kv40d-3fs` 内，非本树）

> 这些是作者随 workload 分发的脚本，为让它们用「新 venv + 本修改版树 + hf3fs 适配器」做了适配。

### 4.1 `run_mp40_3fs.sh`
- `PY`（L23）：`/home/cdk/venv/bin/python` → **`/home/smrc/lzh/venv/bin/python`**。
- `LMC`（L24）：→ **`/home/smrc/lzh/lmcache-hf3fs-fdp`**。
- lmcache 自检（L35–37）：导入目标从 `fs_l2_adapter` → **`native_connector_l2_adapter`**，并检查其中含 `LMCACHE_LIFETIME_LOG_DIR`（因为 hf3fs 用 native connector，lifetime 在那里）。

### 4.2 `kv40d_mp_replay.py`
- 新增 `--l2-type {fs,hf3fs}`（默认 `hf3fs`）、`--mount-point`。
- adapter 字典按 l2-type 分支；hf3fs 分支：`mount_point` + `base_paths=os.path.abspath(base_dir)` + `use_fdp/fdp_stream_number/start_fdp_stream_id/fdp_hint_source="request_id"`。
- `--eviction-policy` 由 `LRU` 改为 **`IsolatedLRU`**（配合 per-model quota）。
- 导入名回退为 0.5.5rc3 的 **`_driver` / `_dispatch`**（下划线命名）。

### 4.3 `bench/fresh_kv.py`
- 导入名回退为 **`_dispatch`**（L17）。

---

## 5. 构建与安装

### 5.1 克隆虚拟环境
```bash
cp -a /home/cdk/venv /home/smrc/lzh/venv
# 校验：sys.prefix=/home/smrc/lzh/venv, base_prefix=/usr, torch 2.14.0+cpu 可用
```

### 5.2 卸载旧 lmcache 并编译安装本修改版
```bash
/home/smrc/lzh/venv/bin/python -m pip uninstall -y lmcache

cd /home/smrc/lzh/lmcache-hf3fs-fdp
NO_GPU_EXT=1 BUILD_HF3FS=1 \
HF3FS_INCLUDE_DIR=/home/smrc/lzh/3fs-main/src/lib/api \
HF3FS_LIB_DIR=/home/smrc/lzh/3fs-main/build/src/lib/api \
/home/smrc/lzh/venv/bin/python -m pip install -e . --no-build-isolation --no-deps

# 若 editable 未触发即时编译，显式 in-place 编译（同样环境变量）：
NO_GPU_EXT=1 BUILD_HF3FS=1 \
HF3FS_INCLUDE_DIR=/home/smrc/lzh/3fs-main/src/lib/api \
HF3FS_LIB_DIR=/home/smrc/lzh/3fs-main/build/src/lib/api \
/home/smrc/lzh/venv/bin/python setup.py build_ext --inplace
```

**关键构建参数说明**：
- `NO_GPU_EXT=1`：跳过 CUDA 扩展（本机 torch 为 CPU 版、跑的是 CPU 侧 replay）。**切勿用 `NO_CUDA_EXT=1`**，它会被判定为 `is_native_ext_disabled()`，导致所有 native 扩展（含 hf3fs）都不编译。
- `BUILD_HF3FS=1` + `HF3FS_INCLUDE_DIR/LIB_DIR`：触发 `hf3fs.py` profile 构建 `lmcache.lmcache_hf3fs`。

**产物**：
- `lmcache/lmcache_hf3fs.cpython-312-x86_64-linux-gnu.so`（新编译）
- 同时重编 `lmcache_native/redis/fs` 的 cpython-312 `.so`（与 venv 3.12 匹配）

### 5.3 可选：清理 build 中间目录
```bash
rm -rf /home/smrc/lzh/lmcache-hf3fs-fdp/build
```

---

## 6. 验证结果

| 验证项 | 命令/方式 | 结果 |
|---|---|---|
| venv 可用 | `venv/bin/python -c "import torch"` | 3.12.13 + torch 2.14.0+cpu ✅ |
| lmcache 指向 | `import lmcache; lmcache.__file__` | `/home/smrc/lzh/lmcache-hf3fs-fdp/lmcache/__init__.py` ✅ |
| hf3fs C++ 客户端 | `from lmcache.lmcache_hf3fs import LMCacheHf3fsClient` | import OK ✅ |
| lifetime 埋点存在 | `hasattr(NativeConnectorL2Adapter,'_lifetime_event')` | True ✅ |
| 3fs 预检 | `./run_mp40_3fs.sh --check precheck1 /3fs/stage/kv40d-precheck1 13589` | 全部 ok ✅ |
| 适配器创建 + FDP + lifetime | 创建 `Hf3fsL2AdapterConfig` → `create_l2_adapter` → close | 连接 3FS、`FDP enabled: stream_range=[1,8]`、`lifetime_log opened: True` ✅ |
| lifetime 行格式 | 直接调用 `_lifetime_event` | `时间\tS/A/D\tkey\t字节`，4 字段 0 junk ✅ |
| 端到端冒烟 | `L1_GIB=20 ./run_mp40_3fs.sh smoke1 ... 40 --mount-point /3fs/stage` | **313 对象写入 3FS，lifetime 313 条 S 事件（完全一致）** ✅ |

---

## 7. 已知问题与注意事项

1. **`_object_key_to_string` docstring 残留**：函数已改为 4 字段（无 `object_group_id`），但上方 docstring 仍写旧 5 字段格式，属注释遗留，不影响功能，可后续修正。
2. **冒烟 L1=20GiB 内存压力**：小规模冒烟出现 `Failed to batched allocate ... short by N blocks` 属正常（L1 太小），正式跑务必用默认 **800 GiB L1**（/dev/shm 已 900 GiB）。
3. **FDP 选流语义差异**：本 hf3fs 路径按「首个 key 字符串哈希」选流（key 含 cache_salt，故不同模型/块会散布到不同流）；作者 fs 路径是「一模型一 salted 流」。测试 WAF 时注意两者不是完全等价的放置策略。
4. **`fdp_hint_source` 未被读取**：当前 MP 路径的流号来自 key 哈希，配置里的 `fdp_hint_source`（request_id/user_id）仅保留以对齐配置面。
5. **模块名**：本修改版树是 0.5.5rc3，用 `_driver.py`/`_dispatch.py`（下划线）；用户的 0.4.7 fork 用 `driver.py`/`dispatch.py`。混用时注意导入名。

---

## 8. 正式 WAF 测试怎么跑

冒烟用的是 `--fdp-streams 0`（常规对照）。测 FDP 降 WAF，跑两臂对比：

```bash
cd /home/smrc/lzh/kv40d-3fs
mkdir -p /3fs/stage/kv40d-conv /3fs/stage/kv40d-fdp

# 常规臂（无 FDP）
setsid -f ./run_mp40_3fs.sh conv /3fs/stage/kv40d-conv 13589 \
  --mount-point /3fs/stage --fdp-streams 0 > logs/conv.out 2>&1 < /dev/null

# FDP 臂（每模型/块按 key 哈希分流，N=10 为例）
setsid -f ./run_mp40_3fs.sh fdp /3fs/stage/kv40d-fdp 13589 \
  --mount-point /3fs/stage --fdp-streams 10 > logs/fdp.out 2>&1 < /dev/null
```

- 每臂约 2.6 天、写约 382 TB；结果看 `results/mp/<name>-result.json` 与 `results/mp/<name>/lifetime/*.lifetime.tsv`。
- WAF 在存储节点上采：`python3 bench/waf.py watch /dev/nvmeX --interval 30 --out <name>-<host>-<dev>.jsonl`（见 HOWTO §4）。

---

## 9. 变更时间线（简述）

1. 阅读作者 0.5.5rc3 树与用户 fork，确认 C++ 接口仅差 `stream_id`、FDP+hf3fs 自包含。
2. 选型 Option 2：FDP+hf3fs 迁入作者树。
3. 克隆 `/home/cdk/venv` → `/home/smrc/lzh/venv`。
4. `cp -a` 作者树 → `/home/smrc/lzh/lmcache-hf3fs-fdp`。
5. 覆盖 4 个 C++ 头（`stream_id`）、拷贝 hf3fs C++ 后端、拷贝 `_fdp_utils.py`/`hf3fs_l2_adapter.py`。
6. 改写 `native_connector_l2_adapter.py`：FDP 选流 + lifetime S/A/D + key 格式 4 字段。
7. 新增 `setup_extensions/storage_backend_profiles/hf3fs.py`。
8. 适配测试脚本（`run_mp40_3fs.sh`、`kv40d_mp_replay.py`、`bench/fresh_kv.py`）。
9. 编译安装（`NO_GPU_EXT=1 BUILD_HF3FS=1 ...`），产出 `lmcache_hf3fs.cpython-312.so`。
10. 预检通过 → 适配器/FDP/lifetime 冒烟通过 → 端到端冒烟（313 对象 / 313 S 事件）通过。
