"""部署包（拷贝即用）的契约。

目标：把**一个目录**拷到另一台同架构的 AMD 机器的 `ComfyUI/custom_nodes/` 下，
第 4 档就能用 —— 不依赖那台机上有没有 llama.cpp 检出、有没有编过库。

包必须自包含，缺一样都是"拷过去起不来"：

1. **节点 + 四个 Python 模块**。节点不是一个文件 —— 它还 import `tools/llama_gate/`
   下的 `llama_core` / `keep_rows` / `prompt_build` / `gate_client`（靠 `repo_root`
   进 sys.path 拿）。只拷节点那一个字，换机器就是 `ModuleNotFoundError`。
2. **核心 .so + llama.cpp 的六个库**。核心链 `libllama/libmtmd/libggml*`，
   那六个库又只互相依赖（实测过），所以全拷进来就自包含。
   **不拷的话换台机就得重编 llama.cpp**（几十分钟 + 要打补丁）。
3. **一个能自检的脚本**（放在包外一层，拷之前跑）。缺库时 ComfyUI 的报错
   只在自己 stderr 里，用户看到的是"图坏了" —— 先自检当场指出。

缺任何一样的失败法都不响（`cannot open shared object` / `ModuleNotFoundError`），
所以这里逐条钉住。
"""

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BUNDLE_TOOL = REPO / "tools" / "llama_gate" / "make_bundle.py"


def _bundle(tmp_path: str) -> Path:
    root = Path(tmp_path) / "bundle"
    r = subprocess.run([sys.executable, str(BUNDLE_TOOL), str(root)],
                       capture_output=True, text=True, cwd=str(REPO))
    assert r.returncode == 0, r.stderr[-800:]
    return root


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


def test_布局是一个custom_nodes子目录(tmp_path):
    """整个包就是 `qwen_inproc/`，拷进 custom_nodes 就完事。
    所以**不该**在包根平铺节点，也不该把 tools/ 放在子目录外。"""
    root = _bundle(str(tmp_path))
    pkg = root / "qwen_inproc"
    assert (pkg / "__init__.py").exists(), "节点该是 qwen_inproc/__init__.py"
    assert not (root / "qwen21_inproc_encode.py").exists(), "不该平铺在包根"
    assert (pkg / "tools" / "llama_gate").is_dir(), "模块要在这个目录里"


def test_模块齐_核心在_库齐(tmp_path):
    root = _bundle(str(tmp_path))
    pkg = root / "qwen_inproc"
    for rel in ("llama_core.py", "keep_rows.py", "prompt_build.py", "gate_client.py"):
        assert (pkg / "tools" / "llama_gate" / rel).exists(), f"少了 {rel}"
    assert (pkg / "tools" / "llama_gate" / "bin" / "llama-gate-core.so").exists()
    libs = list((pkg / "tools" / "llama_gate" / "lib").glob("lib*.so*"))
    assert libs, "一个库都没拷进来"


def test_自检脚本在包外_且库齐时成功(tmp_path):
    root = _bundle(str(tmp_path))
    chk = root / "check.py"
    assert chk.exists(), "自检脚本要在包外一层（拷之前先跑）"
    r = subprocess.run([sys.executable, str(chk)], capture_output=True, text=True, cwd=str(root))
    assert r.returncode == 0, f"库齐却自检失败：{r.stdout[-500:]}{r.stderr[-300:]}"


def test_自检脚本库被删就失败(tmp_path):
    """自检的意义是"拷过去先跑一次"，所以它得能在库缺失时给出非 0 退出码。"""
    root = _bundle(str(tmp_path))
    for p in (root / "qwen_inproc" / "tools" / "llama_gate" / "lib").glob("lib*.so*"):
        p.unlink()
    r = subprocess.run([sys.executable, str(root / "check.py")],
                       capture_output=True, text=True, cwd=str(root))
    assert r.returncode != 0, f"库删光了自检还报成功：{r.stdout[-300:]}"


def test_自检脚本核心被删也失败(tmp_path):
    root = _bundle(str(tmp_path))
    core = root / "qwen_inproc" / "tools" / "llama_gate" / "bin" / "llama-gate-core.so"
    core.unlink()
    r = subprocess.run([sys.executable, str(root / "check.py")],
                       capture_output=True, text=True, cwd=str(root))
    assert r.returncode != 0, "核心删了自检还报成功"


def test_核心加载前会把包内lib加进搜索路径():
    """RUNPATH 指着原机器的绝对路径（/home/denvor/work/llama/llama.cpp/build/bin），
    拷到别的机器那条路径不存在。实测：把原库挪走，不设路径就加载失败，
    设上包内 lib/ 就成功 —— 所以核心要在加载前自己把 lib/ 指进去。
    """
    import inspect

    from tools.llama_gate import llama_core

    src = inspect.getsource(llama_core)
    assert "RTLD_GLOBAL" in src, "要显式预载依赖（RUNPATH 指着编译机的绝对路径）"


def test_核心能报出lib目录位置():
    from tools.llama_gate import llama_core

    assert hasattr(llama_core, "lib_dir"), "要能告诉调用方库在哪（自检与报错都要用）"


def test_库目录可以由图里指定():
    """节点装在 custom_nodes 子目录里，核心自己的探测指不准 —— 要能从图里带进来。"""
    import inspect

    from tools.llama_gate import llama_core

    assert hasattr(llama_core, "set_lib_dir")
    assert "so_path" in inspect.signature(llama_core.core_open).parameters
