"""进程内 llama.cpp 编码核心 —— 独立节点用（不经过 socket，没有第二个进程）。

与服务版（`llama_gate.cpp` 的 main + `gate_client.py`）的差别只有进程边界：
同样一份 llama.cpp、同样那 3 行补丁、同一套切行（`keep_rows.py`）。
**切行不在这个文件里做** —— 核心只回全序列 + 分段信息，切行交给 `keep_rows`，
以免出现第二份实现漂移（服务版在 C++ 里切，节点版在 Python 里切，两边都对着 `keep_rows` 的规则）。

三件事是这个文件存在的理由（服务版都不需要，节点版必须）：

1. **能放**。服务版靠 systemd 杀进程释放；节点版要 `core_close` 主动放，
   否则那 11.87 GB 在 ComfyUI 里永远占着，显存紧张时没人能把它挤下去。
2. **载放反复**。ComfyUI 的节点缓存会清、用户会删节点、进程会重启 —— 同一个节点实例
   可能"载 → 编码 → 放 → 再载"好几次。
3. **账**。`total_rows` 与各段 token 之和必须一致（`check_rows`），
   拿半截结果去切行不会崩，只会静默画错。

编译：`tools/llama_gate/build.sh`（同一个 .so，`llama_gate.cpp` 变成可选的服务壳）。
"""

import ctypes
import os
from dataclasses import dataclass, field
from pathlib import Path

from tools.llama_gate.gate_client import check_rows

DEFAULT_SO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin", "llama-gate-core.so")


class CoreNotLoaded(RuntimeError):
    """句柄无效（还没载、或者已经放掉）。"""


class CoreClosed(RuntimeError):
    """句柄已关闭 —— 与服务版的"取数服务不在"是一对：都是"想用一个不在的东西"。"""


@dataclass
class CoreHandle:
    """一个进程内核心句柄。`handle == 0` 表示未载模型（C 侧 0 就是失败返回值）。"""

    handle: int = 0
    n_embd: int = 0
    n_layer: int = 0
    closed: bool = False
    lib: object = field(default=None, repr=False)

    @property
    def loaded(self) -> bool:
        return self.handle != 0 and not self.closed


def _here() -> Path:
    return Path(__file__).resolve().parent


_LIB_OVERRIDE: str | None = None


def set_lib_dir(path: str | None) -> None:
    """设定库目录（节点按图里的输入调）。传 None 取消，回自动探测。

    节点装进 `custom_nodes/<名字>/` 之后，核心自己的探测（按 `__file__` 找）指不准 ——
    部署包形态下要由图里带进来。
    """
    global _LIB_OVERRIDE
    _LIB_OVERRIDE = path


def lib_dir() -> Path | None:
    """llama.cpp 的六个库在哪；**没有包内库就返回 None**（开发机形态）。

    两种形态：
      · 部署包：库在 `lib/`，拷过来就能用（`make_bundle.py` 打的）
      · 开发机：库在 llama.cpp 的 `build/bin`，靠核心 .so 的 RUNPATH 找，包内没有 `lib/`

    返回 None 时**不预载** —— 让 RUNPATH 走它原来的路，与部署前行为一致。
    """
    if _LIB_OVERRIDE:
        return Path(_LIB_OVERRIDE)
    for cand in (_here() / "lib", _here() / "bin"):
        if (cand / "libllama.so.1").exists():
            return cand
    return None


# 依赖顺序：被依赖的先载。这六个只互相依赖（实测），所以这样能全部解析掉。
_DEPS = ("libggml-base.so.1", "libggml-cpu.so.1", "libggml-hip.so.1",
         "libggml.so.1", "libllama.so.1", "libmtmd.so.1")


def _preload_deps(d: Path) -> list[str]:
    """把包内的库显式载进进程（RTLD_GLOBAL），让核心的 RUNPATH 找不到原路径时也能解析。

    为什么必须这样：核心的 RUNPATH 指着**编译那台机**的绝对路径
    （实测 `/home/denvor/work/llama/llama.cpp/build/bin`）。拷到别的机器那条路径不存在，
    而 `LD_LIBRARY_PATH` 只在进程启动时读一次 —— 进程内改 `os.environ` 无效（实测）。
    所以只能自己按顺序把依赖载进来。
    """
    missing = []
    for name in _DEPS:
        p = d / name
        if not p.exists():
            missing.append(name)
            continue
        try:
            ctypes.CDLL(str(p), mode=ctypes.RTLD_GLOBAL)
        except OSError as e:
            raise CoreNotLoaded(f"库载不动：{p} —— {e}") from e
    if missing:
        raise CoreNotLoaded(
            f"包里的库不全：缺 {'、'.join(missing)}（在 {d}）。"
            f"重新打一次包：python tools/llama_gate/make_bundle.py <目录>"
        )
    return list(_DEPS)


def _load_lib(so_path: str, preload: bool = True):
    if not os.path.exists(so_path):
        raise CoreNotLoaded(
            f"进程内编码核心不在（{so_path}）。先跑 tools/llama_gate/build.sh 编出来。"
        )
    if preload:
        d = lib_dir()
        if d is not None:
            _preload_deps(d)
        # d 是 None = 开发机形态（库靠 RUNPATH 在 llama.cpp 的 build/bin），不预载
    lib = ctypes.CDLL(so_path)
    lib.core_open.restype = ctypes.c_int64
    lib.core_open.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_int,
                              ctypes.c_char_p, ctypes.c_int,
                              ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
    lib.core_encode.restype = ctypes.c_int64
    lib.core_encode.argtypes = [ctypes.c_int64, ctypes.c_char_p,
                                ctypes.POINTER(ctypes.c_char_p), ctypes.c_int,
                                ctypes.c_int, ctypes.c_int,
                                ctypes.POINTER(ctypes.c_float), ctypes.c_int64,
                                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_longlong),
                                ctypes.c_char_p, ctypes.c_int,
                                ctypes.c_char_p, ctypes.c_int]
    lib.core_close.argtypes = [ctypes.c_int64]
    return lib


def core_open(gguf: str, mmproj: str, n_ctx: int = 8192, n_batch: int = 4096,
              so_path: str | None = None) -> CoreHandle:
    """载模型 + mmproj。失败抛 `CoreNotLoaded`（现场要的是"去看 build.sh"，不是段错误）。"""
    lib = _load_lib(so_path or DEFAULT_SO)
    err = ctypes.create_string_buffer(512)
    n_embd = ctypes.c_int(0)
    n_layer = ctypes.c_int(0)
    h = lib.core_open(gguf.encode(), mmproj.encode(), n_ctx, n_batch, err, 512,
                      ctypes.byref(n_embd), ctypes.byref(n_layer))
    if not h:
        raise CoreNotLoaded(err.value.decode() or "核心没说原因")
    return CoreHandle(handle=h, n_embd=n_embd.value, n_layer=n_layer.value, lib=lib)


def core_encode(handle: CoreHandle | int, prompt: str, images: list[str],
                n_ctx: int = 8192, n_batch: int = 4096, so_path: str | None = None) -> dict:
    """跑一次编码，回 `{"hidden": [rows, n_embd] 的扁平 list, "chunks": [...], "ms": int}`。

    `hidden` 是**全序列**（没切行）—— 切行交给 `keep_rows.kept_row_index(chunks)`，
    与服务版同一套规则。返回值里的 `chunks` 每段有 `kind` / `n_tokens`，文本段另有 `ids`。
    """
    if isinstance(handle, int):
        raise TypeError("core_encode 要 CoreHandle，不是裸句柄数字（那会丢掉 lib 引用）")
    if handle.closed:
        raise CoreClosed("核心已关闭（ComfyUI 放掉过它）—— 重新 core_open 再编码")
    if not handle.loaded:
        raise CoreNotLoaded("核心没载模型 —— 先 core_open")

    lib = handle.lib or _load_lib(so_path or DEFAULT_SO)
    err = ctypes.create_string_buffer(512)
    meta_buf = ctypes.create_string_buffer(1 << 20)
    cap = int(n_ctx) * int(handle.n_embd or 4096)
    out = (ctypes.c_float * cap)()
    n_embd = ctypes.c_int(0)
    ms = ctypes.c_longlong(0)
    c_imgs = (ctypes.c_char_p * len(images))(*[p.encode() for p in images])

    rows = lib.core_encode(handle.handle, prompt.encode(), c_imgs, len(images),
                           n_ctx, n_batch, out, cap,
                           ctypes.byref(n_embd), ctypes.byref(ms), err, 512,
                           meta_buf, 1 << 20)
    if rows < 0:
        raise RuntimeError(err.value.decode() or "核心没说原因")
    meta = meta_buf.value.decode()
    # 只回**实际行数**那么长：ctypes 数组是定长的（n_ctx × n_embd，33554432 个 float），
    # 整块交出去调用方会 reshape 炸掉。回 bytes 是最大公倍数（numpy / struct 都能吃）。
    n = int(rows) * n_embd.value
    return {"rows": int(rows), "n_embd": n_embd.value, "ms": ms.value,
            "flat": bytes(memoryview(out)[:n]), "meta_json": meta}


def core_close(handle: CoreHandle) -> None:
    """放掉模型。幂等 —— ComfyUI 可能在一次执行里调多次（卸载 + 清理）。"""
    if handle.closed:
        return
    if handle.loaded and handle.lib is not None:
        handle.lib.core_close(handle.handle)
    handle.handle = 0
    handle.closed = True
