"""部署包（拷贝即用）的契约。

目标：把一个目录拷到另一台同架构的 AMD 机器上，ComfyUI 里就能用第 4 档，
**不依赖那台机上有没有 llama.cpp 检出、有没有编过库**。

要做到这个，包里必须含三样东西，缺一样都是"拷过去起不来"：

1. **节点 + Python 模块**。节点不是一个文件 —— 它还 import `tools/llama_gate/`
   下的 `llama_core` / `keep_rows` / `prompt_build` / `gate_client`（节点靠 `repo_root`
   进 sys.path 拿它们）。只拷节点那一个文件，换机器就 `ModuleNotFoundError`。
2. **核心 .so + llama.cpp 的六个库**。核心链 `libllama/libmtmd/libggml*`，
   那六个库又只互相依赖（实测过），所以全拷过来、用 RUNPATH 指到包内即可。
   **不拷的话换台机就得重编 llama.cpp**（几十分钟 + 要打补丁）。
3. **一个能自检的脚本**。拷过去第一件事是验"库齐不齐、能不能加载"，
   而不是等用户出图时才发现图坏了。

缺任何一样的失败法都不响（`cannot open shared object` / `ModuleNotFoundError`
可能根本不在节点日志里，只在 ComfyUI 的 stderr），所以这里逐条钉住。
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BUNDLE_TOOL = REPO / "tools" / "llama_gate" / "make_bundle.py"


def test_打包工具存在():
    assert BUNDLE_TOOL.exists(), "tools/llama_gate/make_bundle.py 不在"


def test_节点声明的模块清单与实际import一致():
    """节点实际 import 的模块都要在包清单里 —— 漏一个换机器就 ModuleNotFoundError。"""
    from tools.llama_gate.make_bundle import PY_MODULES

    assert "tools/llama_gate/llama_core.py" in PY_MODULES
    assert "tools/llama_gate/keep_rows.py" in PY_MODULES
    assert "tools/llama_gate/prompt_build.py" in PY_MODULES
    assert "tools/llama_gate/gate_client.py" in PY_MODULES


def test_库清单含核心依赖的六个():
    from tools.llama_gate.make_bundle import CORE_LIBS

    for name in ("libllama", "libmtmd", "libggml", "libggml-base", "libggml-cpu", "libggml-hip"):
        assert any(name in x for x in CORE_LIBS), f"少了 {name}"


def test_打包产物含节点与全部模块(tmp_path):
    r = subprocess.run([sys.executable, str(BUNDLE_TOOL), str(tmp_path / "bundle")],
                       capture_output=True, text=True, cwd=str(REPO))
    assert r.returncode == 0, r.stderr[-800:]
    root = tmp_path / "bundle"
    assert (root / "custom_nodes" / "qwen_inproc" / "__init__.py").exists()
    for rel in ("llama_core.py", "keep_rows.py", "prompt_build.py", "gate_client.py"):
        assert (root / "tools" / "llama_gate" / rel).exists(), f"少了 {rel}"


def test_打包产物含核心so与库_且能自检(tmp_path):
    r = subprocess.run([sys.executable, str(BUNDLE_TOOL), str(tmp_path / "bundle")],
                       capture_output=True, text=True, cwd=str(REPO))
    assert r.returncode == 0, r.stderr[-800:]
    root = tmp_path / "bundle"
    assert (root / "tools" / "llama_gate" / "bin" / "llama-gate-core.so").exists()
    assert (root / "tools" / "llama_gate" / "lib").exists(), "库要拷进包内 lib/"
    libs = list((root / "tools" / "llama_gate" / "lib").glob("lib*.so*"))
    assert libs, "一个库都没拷进来"
    assert (root / "check.py").exists(), "要有自检脚本"


def test_自检脚本能查出不存在的库(tmp_path):
    """自检的意义是"拷过去先跑一次"，所以它得能在库缺失时给出非 0 退出码。"""
    r = subprocess.run([sys.executable, str(BUNDLE_TOOL), str(tmp_path / "bundle")],
                       capture_output=True, text=True, cwd=str(REPO))
    assert r.returncode == 0, r.stderr[-800:]
    root = tmp_path / "bundle"
    # 把库挪走，自检该失败
    for p in (root / "tools" / "llama_gate" / "lib").glob("lib*.so*"):
        p.unlink()
    chk = subprocess.run([sys.executable, str(root / "check.py")],
                         capture_output=True, text=True, cwd=str(root))
    assert chk.returncode != 0, f"库删光了自检还报成功：{chk.stdout[-300:]}"


def test_自检脚本库齐时成功(tmp_path):
    r = subprocess.run([sys.executable, str(BUNDLE_TOOL), str(tmp_path / "bundle")],
                       capture_output=True, text=True, cwd=str(REPO))
    assert r.returncode == 0, r.stderr[-800:]
    root = tmp_path / "bundle"
    chk = subprocess.run([sys.executable, str(root / "check.py")],
                         capture_output=True, text=True, cwd=str(root))
    assert chk.returncode == 0, f"库齐却自检失败：{chk.stdout[-500:]}{chk.stderr[-300:]}"


def test_核心加载前会把包内lib加进搜索路径():
    """RUNPATH 指着原机器的绝对路径（/home/denvor/work/llama/llama.cpp/build/bin），
    拷到别的机器那条路径不存在。实测：把原库挪走，不设 LD_LIBRARY_PATH 就加载失败，
    设上包内 lib/ 就成功 —— 所以节点/核心必须在加载前自己把 lib/ 指进去。
    """
    import inspect

    from tools.llama_gate import llama_core

    src = inspect.getsource(llama_core)
    assert "lib_dir" in src, "核心没有自己指库路径的逻辑"
    assert "RTLD_GLOBAL" in src, "要显式预载依赖（RUNPATH 指着编译机的绝对路径）"


def test_核心能报出lib目录位置():
    from tools.llama_gate import llama_core

    assert hasattr(llama_core, "lib_dir"), "要能告诉调用方库在哪（自检与报错都要用）"
    d = llama_core.lib_dir()
    # 部署包：指到 lib/（拷贝即用）；开发机：返回 None（库靠 RUNPATH），不预载。
    if d is not None:
        assert d.name == "lib", f"该报包内形态的 lib/，实际 {d}"
        assert (d / "libllama.so.1").exists(), f"报了 {d} 但里面没库"


def test_节点放子目录_不是平铺(tmp_path):
    """ComfyUI 按 custom_nodes/<名字>/__init__.py 加载（目录形态实测可用）。
    平铺成单文件再让用户链过去是多一道手工步骤，链错了还不报错。"""
    r = subprocess.run([sys.executable, str(BUNDLE_TOOL), str(tmp_path / "bundle")],
                       capture_output=True, text=True, cwd=str(REPO))
    assert r.returncode == 0, r.stderr[-500:]
    root = tmp_path / "bundle"
    assert (root / "custom_nodes" / "qwen_inproc" / "__init__.py").exists()
    assert not (root / "custom_nodes" / "qwen21_inproc_encode.py").exists(), "不该平铺"


def test_有一键安装脚本且幂等(tmp_path):
    """更新就是再跑一次 install.py —— 手工对齐两份文件一定会漂（§29 栽过）。"""
    root = tmp_path / "bundle"
    r = subprocess.run([sys.executable, str(BUNDLE_TOOL), str(root)],
                       capture_output=True, text=True, cwd=str(REPO))
    assert r.returncode == 0, r.stderr[-500:]
    inst = root / "install.py"
    assert inst.exists() and os.access(inst, os.X_OK)

    fake_comfy = tmp_path / "ComfyUI"
    (fake_comfy / "custom_nodes").mkdir(parents=True)
    run1 = subprocess.run([sys.executable, str(inst), "--comfyui", str(fake_comfy)],
                          capture_output=True, text=True, cwd=str(root))
    assert run1.returncode == 0, run1.stderr[-300:]
    d = fake_comfy / "custom_nodes" / "qwen_inproc" / "__init__.py"
    assert d.exists(), f"节点没装进去：{run1.stdout[-300:]}"
    # 幂等：再跑一次还成功，且没报错
    run2 = subprocess.run([sys.executable, str(inst), "--comfyui", str(fake_comfy)],
                          capture_output=True, text=True, cwd=str(root))
    assert run2.returncode == 0, run2.stderr[-300:]
    assert d.exists()


def test_安装脚本会清pyc(tmp_path):
    """不清 pyc 的话 ComfyUI 可能一直跑上一版 —— 改过源码后症状是日志行号/路径是旧的。"""
    root = tmp_path / "bundle"
    r = subprocess.run([sys.executable, str(BUNDLE_TOOL), str(root)],
                       capture_output=True, text=True, cwd=str(REPO))
    assert r.returncode == 0
    fake = tmp_path / "ComfyUI"
    cache = fake / "custom_nodes" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "qwen_inproc.cpython-313.pyc").write_bytes(b"old")
    run = subprocess.run([sys.executable, str(root / "install.py"), "--comfyui", str(fake)],
                         capture_output=True, text=True, cwd=str(root))
    assert run.returncode == 0, run.stderr[-300:]
    assert not (cache / "qwen_inproc.cpython-313.pyc").exists(), "旧 pyc 没清掉"
