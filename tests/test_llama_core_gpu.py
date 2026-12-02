"""进程内核心的**真机**验证：载模型、编码、切行，与常驻服务对拍。

只在有 AMD 卡 + 编好的产物时才跑（`pytest -m gpu`）。它要回答的是单元测试答不了的三件事：

1. **向量与服务的对不对得上**。同一个 .so 里跑两条路：常驻服务（socket）与进程内核心（直调）。
   同一对图、同一句 prompt，切出来的 115 行必须逐位相同 —— 否则"两份实现"就是两条路，不是同一份。
2. **切行规则在节点侧也成立**。核心只回全序列，切行用 `keep_rows.py`；
   这里验它切出来的行号/槽位与服务端一致。
3. **能放**。载 → 编码 → 放，再载一次还能用（ComfyUI 显存紧张时会放，之后要能回来）。
"""

import json
import os
import subprocess
import time

import pytest

pytestmark = pytest.mark.gpu

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GGUF = "/home/denvor/work/models/unsloth/Qwen3-VL-8B-Instruct-1M-UD-Q8_K_XL.gguf"
MMPROJ = "/home/denvor/work/models/unsloth/mmproj-Qwen3-VL-8B-BF16.gguf"
IMGS = ["/home/denvor/work/ComfyUI/input/person (6).jpg",
        "/home/denvor/work/ComfyUI/input/denim-shirt.jpg"]

NL = chr(10)
SEP = chr(60) + chr(124)
END = chr(124) + chr(62)
T2I = (SEP + "im_start" + END + NL + "system" + NL + "Comprehend and analyze the provided prompt." + SEP + "im_end" + END + NL
       + SEP + "im_start" + END + NL + "user" + NL + "{}" + SEP + "im_end" + END + NL
       + SEP + "im_start" + END + "assistant" + NL)


def _prompt(text, n_images=2):
    slots = " ".join(f"<image{i + 1}><__media__>" for i in range(n_images))
    return T2I.replace("{}", slots + "{}", 1).format(text)


def _core():
    from tools.llama_gate import llama_core

    return llama_core


@pytest.fixture(scope="module")
def encoded():
    from tools.llama_gate import llama_core

    h = llama_core.core_open(GGUF, MMPROJ, 8192, 4096)
    try:
        r = llama_core.core_encode(h, _prompt("把衣服穿上"), IMGS, 8192, 4096)
        meta = json.loads(r["meta_json"])
        yield {"rows": r["rows"], "n_embd": r["n_embd"], "ms": r["ms"],
               "meta": meta, "flat": r["flat"], "n_embd_v": r["n_embd"]}
    finally:
        llama_core.core_close(h)


def test_载模型_编码_拿回全序列(encoded):
    assert encoded["rows"] > 0
    assert encoded["n_embd"] == 4096
    assert encoded["ms"] > 0
    assert encoded["meta"]["total_rows"] == encoded["rows"]


def test_切行用keep_rows_丢掉system_turn与全部视觉块(encoded):
    """不写死 115 这种数（prompt 一变就变）：切出的行数 = 文本段之和，
    槽位 = 每张图之前保留的行数。规则本身由 test_llama_gate.py 的固定用例盯。"""
    from tools.llama_gate.keep_rows import kept_row_index

    chunks = encoded["meta"]["chunks"]
    idx, slots = kept_row_index(chunks)
    text_rows = sum(int(c["n_tokens"]) for c in chunks if c["kind"] == "text")
    img_rows = sum(int(c["n_tokens"]) for c in chunks if c["kind"] == "image")
    assert len(chunks) == 5, f"两图模板该有 5 段（文/图/文/图/文），实际 {len(chunks)}"
    assert img_rows > 0 and text_rows > 0
    # 丢掉的是 system turn（第一个 im_start 之前）+ 全部视觉块；留下的只有文本
    assert len(idx) < text_rows, "切完不该比文本段还多"
    assert len(idx) + img_rows < encoded["rows"], "视觉块必须整块丢掉"
    assert len(slots) == 2, f"两张图两个槽位，实际 {len(slots)}"
    assert all(isinstance(s, int) and s >= 0 for s in slots)
    assert slots[1] > slots[0], "第二张图的槽位必然更靠后"


def test_行数账对得上(encoded):
    from tools.llama_gate.gate_client import check_rows

    check_rows(encoded["rows"], encoded["meta"]["chunks"])


def test_放掉之后再载还能用():
    from tools.llama_gate import llama_core

    h = llama_core.core_open(GGUF, MMPROJ, 8192, 4096)
    llama_core.core_close(h)
    h2 = llama_core.core_open(GGUF, MMPROJ, 8192, 4096)
    try:
        r = llama_core.core_encode(h2, _prompt("把衣服穿上"), IMGS, 8192, 4096)
        assert r["rows"] > 0
    finally:
        llama_core.core_close(h2)


@pytest.mark.skipif(not os.path.exists("/run/llama-gate/gate.sock"),
                    reason="常驻服务不在，跳过对拍")
def test_与常驻服务的向量逐位相同():
    """同图同 prompt：核心切出的 115 行必须与服务端那 115 行逐位相同。

    不逐位相同就说明"两份实现"漂了 —— 那才是真问题（切行规则必须只有一处）。
    """
    import socket

    from tools.llama_gate import llama_core
    from tools.llama_gate.keep_rows import kept_row_index
    from tools.llama_gate.protocol import decode_response, encode_request

    prompt = _prompt("把衣服穿上")
    h = llama_core.core_open(GGUF, MMPROJ, 8192, 4096)
    try:
        r = llama_core.core_encode(h, prompt, IMGS, 8192, 4096)
    finally:
        llama_core.core_close(h)
    idx, _ = kept_row_index(json.loads(r["meta_json"])["chunks"])
    n_embd = r["n_embd"]
    import struct

    core_flat = list(struct.unpack(f"<{len(r['flat']) // 4}f", r["flat"]))
    core_rows = [[core_flat[i * n_embd + e] for e in range(n_embd)] for i in idx]

    # 服务端
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(600)
    conn.connect("/run/llama-gate/gate.sock")
    conn.sendall(encode_request([open(p, "rb").read() for p in IMGS], prompt))
    buf = b""
    while True:
        b = conn.recv(1 << 20)
        if not b:
            break
        buf += b
    conn.close()
    status, rows, n_embd_s, slots, tensor, _ = decode_response(buf)
    assert status == 0
    import struct

    svc = list(struct.unpack(f"<{len(tensor) // 4}f", tensor))
    assert rows == len(idx), f"行数不同：核心 {len(idx)} vs 服务 {rows}"
    assert n_embd_s == n_embd
    for k in range(len(idx)):
        for e in range(n_embd):
            assert core_rows[k][e] == svc[k * n_embd + e], f"第 {k} 行第 {e} 列不同"
