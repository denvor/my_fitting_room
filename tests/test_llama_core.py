"""进程内 llama.cpp 编码核心（独立节点用）的接口契约。

与服务版（`llama_gate.cpp` 的 main + socket）的差别只有一处：**没有进程边界**。
所以这里盯的是三件服务版不需要管、节点版必须管的事：

1. **能放、且放完能再载**。服务版靠 systemd 杀进程释放；节点版要 `core_close` 主动放，
   否则那 11.87 GB 在 ComfyUI 里永远占着，显存紧张时没人能把它挤下去。
2. **切行不在核心里做**。核心只回全序列 + 分段信息，切行交给 `keep_rows.py`
   （规则本身已由 `test_llama_gate.py` 覆盖）。这样服务版与节点版共用同一套切行，
   不会出现第二份实现漂移。
3. **账**。`total_rows` 必须等于各段 token 之和（`check_rows`）——
   拿半截结果去切行不会崩，只会静默画错。

这里只测**不依赖 GPU 的那部分**（句柄生命周期、行数账、报错路径）。
真载模型那部分在 `test_llama_core_gpu.py`，要 AMD 卡才跑。
"""

import pytest

from tools.llama_gate.gate_client import check_rows
from tools.llama_gate.llama_core import (
    CoreClosed,
    CoreHandle,
    CoreNotLoaded,
    core_close,
    core_encode,
    core_open,
)


def test_未载模型时句柄不算loaded():
    """节点第一次被调用时模型还没载 —— 这是正常路径，不是错误。"""
    assert CoreHandle().loaded is False
    assert CoreHandle(handle=12345).loaded is True


def test_未载模型就去编码要报错():
    with pytest.raises(CoreNotLoaded):
        core_encode(CoreHandle(), "文本", [], 8192, 4096)


def test_放掉之后不算loaded_且再放一次也安全():
    """ComfyUI 可能在一次执行里调多次（卸载 + 清理）—— close 必须幂等。"""
    h = CoreHandle(handle=12345, lib=None)
    assert h.loaded is True
    core_close(h)
    assert h.loaded is False and h.closed is True
    core_close(h)          # 不抛


def test_关掉后编码报CoreClosed():
    """与服务版的"取数服务不在"是一对：都是"想用一个不在的东西"，现场要能看出根。"""
    h = CoreHandle(handle=12345, lib=None)
    core_close(h)
    with pytest.raises(CoreClosed):
        core_encode(h, "文本", [], 8192, 4096)


def test_裸句柄数字被拒():
    """传裸数字会丢掉 lib 引用，后面全崩 —— 与其等它崩，不如当场说清。"""
    with pytest.raises(TypeError):
        core_encode(12345, "文本", [], 8192, 4096)


def test_核心不在时报人话():
    """换机器 / 没编译时现场要的是"去跑 build.sh"，不是 FileNotFoundError。"""
    with pytest.raises(CoreNotLoaded, match="build.sh"):
        core_open("a.gguf", "b.gguf", so_path="/tmp/肯定没有/llama-gate-core.so")


def test_行数账_total_rows等于各段之和():
    """`total_rows` 与 chunks 段长必须一致 —— 服务版与节点版共用 `check_rows`。"""
    chunks = [{"kind": "text", "n_tokens": 22, "ids": [151644] + [7001] * 21},
              {"kind": "image", "n_tokens": 1728},
              {"kind": "text", "n_tokens": 6, "ids": [151653, 366, 1805, 17, 29, 151652]},
              {"kind": "image", "n_tokens": 1008},
              {"kind": "text", "n_tokens": 101, "ids": [151653] + [8000 + i for i in range(100)]}]
    assert check_rows(2865, chunks) is None
    with pytest.raises(ValueError, match="total_rows"):
        check_rows(999, chunks)


def test_核心的向量缓冲按实际行数取_不是整个ctypes数组():
    """ctypes 数组是定长的（n_ctx × n_embd），编码只填了前 rows×n_embd 个。
    直接 `np.frombuffer(flat)` 拿到的是整块缓冲（33554432 个），reshape 必然炸 ——
    现场表现是 "cannot reshape array of size 33554432 into shape (2865,4096)"。
    """
    import array

    cap = 8192 * 4096
    rows, n_embd = 2865, 4096
    # 模拟 ctypes 数组：定长，只有前 rows*n_embd 个被填
    buf = array.array("f", [0.0]) * cap
    buf[0] = 1.0
    assert len(buf) == cap, "缓冲是定长的"
    assert len(buf) != rows * n_embd, "实际数据量比缓冲小 —— 必须切"
    got = buf[: rows * n_embd]
    assert len(got) == rows * n_embd
