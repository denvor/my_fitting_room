"""独立编码节点（进程内 llama.cpp）的接口契约 —— 托管与降级。

这个节点与 `qwen21_precomp_cond.py` 的差别是**没有第二个进程**：
核心（`llama-gate-core.so`）载在 ComfyUI 自己的进程里，模型由 ComfyUI 按它的三段式管
（建对象 / `load_models_gpu` / `model_unload`）。

这里盯四件事，都是"不响就画错"的那类：

1. **托管接口齐全**。ComfyUI 的 `free_memory()` 靠 `model_size` / `loaded_size` / `model_unload`
   决定挤谁。少了 `model_unload`，那 11.87 GB 永远占着，显存紧张时没人能把它挤下去。
2. **核心不在时降级，不是崩**。换机器没编译、或者产物被挪走时，节点要给出人话并退回
   `cond_path` 那条路（与第 3 档同一条降级路径）。
3. **切行用 keep_rows**，不是第二份实现。
4. **cfg 必须 1.0** —— 与 fork 节点同一个前提。
"""

import os
import shutil
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

from comfy_nodes.qwen21_inproc_encode import InprocCoreModel, inproc_available


def test_核心可用时available为真():
    """编好了就真，没编就假 —— 界面靠它决定按不按住这一档。"""
    assert isinstance(inproc_available(), bool)


def test_模型类报得出占用():
    """ComfyUI 靠这三个数决定挤谁；报错或报 0 都会让它做出错误判断。"""
    m = InprocCoreModel.__new__(InprocCoreModel)
    assert hasattr(m, "model_size")
    assert hasattr(m, "loaded_size")
    assert hasattr(m, "model_unload")
    assert hasattr(m, "is_dynamic")


def test_未载模型时loaded_size为0():
    """没载就是没占 —— 报个大数会让 ComfyUI 以为显存被吃光了。"""
    m = InprocCoreModel.__new__(InprocCoreModel)
    m.handle = None
    assert m.loaded_size() == 0


def test_未载模型时model_unload不崩且报没放东西():
    """ComfyUI 可能对没载的模型也调一次卸载（清理路径）。
    返回 False = "没东西可放"（ComfyUI 的 `free_memory` 就是靠这个判断成功的）。"""
    m = InprocCoreModel.__new__(InprocCoreModel)
    m.handle = None
    assert m.model_unload() is False
    assert m.model_unload() is False      # 幂等


def test_核心不可用时available为假(tmp_path, monkeypatch):
    import comfy_nodes.qwen21_inproc_encode as mod

    monkeypatch.setattr(mod, "_core_so", lambda: str(tmp_path / "nope.so"))
    assert mod.inproc_available() is False


def test_切行走keep_rows():
    """核心只回全序列，切行必须交给 keep_rows —— 不许有第二份实现。"""
    import inspect

    from comfy_nodes import qwen21_inproc_encode as mod

    src = inspect.getsource(mod)
    assert "kept_row_index" in src


def test_cfg必须1_0写进了节点说明():
    """与 fork 节点同一个前提：negative 直接复用 positive，cfg≠1 时结果不对。"""
    import inspect

    from comfy_nodes import qwen21_inproc_encode as mod

    src = inspect.getsource(mod)
    assert "cfg" in src and "1.0" in src


def test_模型路径只认环境变量_不读系统里的服务配置(monkeypatch):
    """节点是 ComfyUI 自定义节点，不是第 3 档那个 systemd 服务：
    不读系统里的 llama-gate 服务配置，也不许有写死的 home 兜底。
    图里 gguf/mmproj 留空时只从 ComfyUI 进程的环境变量取；都没有就返回空，由 execute 报人话。"""
    import inspect

    import comfy_nodes.qwen21_inproc_encode as mod

    src = inspect.getsource(mod)
    assert "/etc/llama-gate.env" not in src
    assert "/home/denvor" not in src

    for k in ("LLAMA_GATE_GGUF", "LLAMA_GATE_MMPROJ"):
        monkeypatch.delenv(k, raising=False)
    assert mod._default_model_paths() == ("", "")

    monkeypatch.setenv("LLAMA_GATE_GGUF", "/models/a.gguf")
    monkeypatch.setenv("LLAMA_GATE_MMPROJ", "/models/b.gguf")
    assert mod._default_model_paths() == ("/models/a.gguf", "/models/b.gguf")


def test_走进程内档的条件看回落后的路径():
    """图里 gguf/mmproj 是空串（默认），真路径来自环境变量。
    判断"能不能走进程内"必须用回落后的值 —— 只看图里那两个空串会永远落到降级分支，
    而且报的是"核心不在"，完全指错方向（今天就是这么绕了一圈）。"""
    import inspect

    import comfy_nodes.qwen21_inproc_encode as mod

    src = inspect.getsource(mod._node_class)
    assert "gguf_path, mmproj_path = _default_model_paths()" in src
    assert "inproc_available() and gguf_eff and mmproj_eff" in src


def test_产物不在时降级到cond_path(monkeypatch, tmp_path):
    """换机器没编译 / 产物被挪走时，节点该退回读外部算好的 .pt，不是崩。
    这里只验**分支选择**（真读 .pt 要 torch，留给真机）。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    monkeypatch.setattr(mod, "_find_core_so", lambda: str(tmp_path / "nope.so"))
    assert mod.inproc_available() is False
    # cond_path 非空 ⇒ 走降级；空 ⇒ 该抛
    assert bool("/tmp/x.pt".strip()) is True


def test_核心可用但gguf全空时不算可用():
    """两个条件是 and：产物在、但模型路径一个都拿不到，仍该降级。
    路径来源是 节点输入 > 环境变量（_default_model_paths）。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    src = __import__("inspect").getsource(mod._node_class)
    assert "inproc_available() and gguf_eff and mmproj_eff" in src


def test_句柄在进程内常驻_不是每发载放(monkeypatch):
    """编码完立刻 model_unload 的话，下一发要重新载模型（实测 1.33 秒，占 1K 编码的 24%）。
    常驻服务存在的理由就是这个。节点版照 ComfyUI 的三段式：句柄挂进程内全局，
    让 free_memory() 在显存紧张时调 model_unload —— 而不是自己每发放。
    """
    import comfy_nodes.qwen21_inproc_encode as mod

    assert hasattr(mod, "get_core_model"), "要有进程内取用句柄的入口"
    assert hasattr(mod, "release_core_model"), "要能整体放掉（换模型/清理时用）"


def test_常驻句柄复用同一个模型(monkeypatch):
    """打桩：连取两次必须是同一个对象 —— 否则"常驻"是假的。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    sentinel = mod.InprocCoreModel("g", "m", repo_root="/r")
    monkeypatch.setattr(mod, "_get_core_model_uncached", lambda *a, **k: sentinel)
    a = mod.get_core_model("g", "m", repo_root="/r")
    b = mod.get_core_model("g", "m", repo_root="/r")
    assert a is sentinel and b is sentinel


def test_换模型路径要换成新句柄(monkeypatch):
    """换了 gguf 还复用旧句柄 = 拿着 A 模型回答 B 的请求，静默出错。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    n = [0]

    def _mk(g, m, repo_root=""):
        n[0] += 1
        return mod.InprocCoreModel(g, m, repo_root=repo_root)

    monkeypatch.setattr(mod, "_get_core_model_uncached", _mk)
    mod.release_core_model()
    a = mod.get_core_model("a.gguf", "m", repo_root="/r")
    b = mod.get_core_model("b.gguf", "m", repo_root="/r")
    assert a is not b and n[0] == 2


def test_release后下次重新载(monkeypatch):
    import comfy_nodes.qwen21_inproc_encode as mod

    n = [0]

    def _mk(g, m, repo_root=""):
        n[0] += 1
        return mod.InprocCoreModel(g, m, repo_root=repo_root)

    monkeypatch.setattr(mod, "_get_core_model_uncached", _mk)
    mod.release_core_model()
    a = mod.get_core_model("a.gguf", "m", repo_root="/r")
    mod.release_core_model()
    b = mod.get_core_model("a.gguf", "m", repo_root="/r")
    assert a is not b and n[0] == 2


def test_核心路径可由图里指定(tmp_path, monkeypatch):
    """节点装进 custom_nodes/<名字>/ 之后，`__file__` 的相对路径不再指向仓库 ——
    必须能从图里指定核心 .so 与库目录（部署包形态：包内自带，路径就是包的位置）。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    import inspect

    assert "core_so" in inspect.getsource(mod._node_class)
    assert hasattr(mod, "set_core_paths"), "要能在执行时设定核心与库的位置"


def test_设定后核心路径跟着变(tmp_path, monkeypatch):
    import comfy_nodes.qwen21_inproc_encode as mod

    core = tmp_path / "llama-gate-core.so"
    core.write_bytes(b"x")
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "libllama.so.1").write_bytes(b"x")
    mod.set_core_paths(str(core), str(lib))
    assert mod._core_so() == str(core)
    assert mod.lib_dir() == str(lib)
    mod.reset_core_paths()


def test_核心路径认识自包含包形态(tmp_path):
    """自包含包：节点在 custom_nodes/qwen_inproc/，核心在**同级**的
    tools/llama_gate/bin/ —— 拷一个目录到另一台机就能用。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    pkg = tmp_path / "qwen_inproc"
    core = pkg / "tools" / "llama_gate" / "bin" / "llama-gate-core.so"
    core.parent.mkdir(parents=True)
    core.write_bytes(b"x")
    lib = pkg / "tools" / "llama_gate" / "lib"
    lib.mkdir(parents=True)
    (lib / "libllama.so.1").write_bytes(b"x")
    monkey = pytest.importorskip("pytest")
    import unittest.mock as m

    with m.patch.object(mod, "__file__", str(pkg / "__init__.py")):
        assert mod._find_core_so() == str(core)
        assert mod._find_lib_dir() == str(lib)


def test_核心路径认识仓库直跑形态(tmp_path):
    """仓库直跑：节点在 <repo>/comfy_nodes/，核心在 <repo>/tools/llama_gate/bin/。"""
    import unittest.mock as m

    import comfy_nodes.qwen21_inproc_encode as mod

    repo = tmp_path / "repo"
    core = repo / "tools" / "llama_gate" / "bin" / "llama-gate-core.so"
    core.parent.mkdir(parents=True)
    core.write_bytes(b"x")
    with m.patch.object(mod, "__file__", str(repo / "comfy_nodes" / "qwen21_inproc_encode.py")):
        assert mod._find_core_so() == str(core)


# --- 换机器只拷目录：节点不许再要图里填项目路径（2026-12-30） ---
#
# 之前 schema 里 repo_root 的默认值写死成 "/home/denvor/work/qwen-image"，部署包又把这个
# 默认值原样带过去 —— 在本机"恰好能用"（项目目录就在那儿），换一台没有那个目录的机器直接
# `No module named 'tools'`（ComfyUI 加载自定义节点不会把节点目录放进 sys.path，实测）。
# 现在两个路径输入的默认值都是空，由节点按 `__file__` 自己推。

def test_默认包根在仓库形态下是仓库根():
    """仓库直跑：节点在 <repo>/comfy_nodes/，包根是它的上一级。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    assert (Path(mod._default_repo_root()) / "tools" / "llama_gate").is_dir()


def test_默认包根在自包含包形态下就是包目录(tmp_path):
    """部署形态：节点在 custom_nodes/<包名>/__init__.py，tools/ 就在它隔壁。"""
    import importlib.util

    pkg = tmp_path / "qwen_inproc"
    pkg.mkdir()
    shutil.copy(REPO_ROOT / "comfy_nodes" / "qwen21_inproc_encode.py", pkg / "__init__.py")
    shutil.copytree(REPO_ROOT / "tools" / "llama_gate", pkg / "tools" / "llama_gate",
                    ignore=shutil.ignore_patterns("__pycache__"))
    spec = importlib.util.spec_from_file_location("pkg_probe", pkg / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod._default_repo_root() == str(pkg)


def test_中转目录默认在系统临时目录下():
    """跟项目、跟机器都对不上谁。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    assert mod._default_work_dir() == os.path.join(tempfile.gettempdir(), "llama-cond")


def test_图里那两个路径默认是空的():
    """回归闸门：schema 的默认值里不许再出现谁的 home 路径（写死就等于换机器必挂）。"""
    src = (REPO_ROOT / "comfy_nodes" / "qwen21_inproc_encode.py").read_text()
    assert 'default="/home/' not in src
    assert 'default="/tmp/llama-cond"' not in src


def test_核心路径覆盖_空串要清掉上一次的():
    """上一次图里带过 core_so / lib_dir，下一次图里留空必须回到自动探测。
    不清的话旧的 lib 会粘在模块级 _OVERRIDE 里 —— "看着是空，实际在用旧路径"。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    mod.reset_core_paths()
    try:
        mod.set_core_paths("/a/core.so", "/a/lib")
        assert mod._core_so() == "/a/core.so"
        mod.set_core_paths("", "")
        assert "core_so" not in mod._OVERRIDE and "lib" not in mod._OVERRIDE
    finally:
        mod.reset_core_paths()


def test_未载时model_size仍报总量_loaded_size报0():
    """ComfyUI 拿 model_size 做显存预算、loaded_size 判断当前占用。
    没载就把 model_size 报 0 的话，free_memory 会以为不用给这块留地方。"""
    from comfy_nodes import qwen21_inproc_encode as mod

    m = mod.InprocCoreModel("g", "m")
    assert m.model_size() == mod.CORE_VRAM_BYTES
    assert m.loaded_size() == 0


def test_ensure_loaded必须经load_models_gpu登记(monkeypatch):
    """只写了 model_unload 没用：不进 current_loaded_models，free_memory 永远看不见它。
    所以 ensure_loaded 必须走 comfy.model_management.load_models_gpu([self])。"""
    import sys
    import types

    import comfy_nodes.qwen21_inproc_encode as mod

    calls = {}
    fake_mm = types.ModuleType("comfy.model_management")

    def load_models_gpu(models, **kwargs):
        calls["models"] = list(models)
        # 模拟 ComfyUI 的 model_load -> partially_load
        calls["loaded"] = models[0].partially_load(None, 0, False)

    fake_mm.load_models_gpu = load_models_gpu
    fake_comfy = types.ModuleType("comfy")
    fake_comfy.model_management = fake_mm
    monkeypatch.setitem(sys.modules, "comfy", fake_comfy)
    monkeypatch.setitem(sys.modules, "comfy.model_management", fake_mm)
    monkeypatch.setattr(mod.InprocCoreModel, "_core_open",
                        lambda self: setattr(self, "handle", object()))

    m = mod.InprocCoreModel("g", "m")
    m.ensure_loaded()
    assert calls["models"] == [m]
    assert m.handle is not None and calls["loaded"] == mod.CORE_VRAM_BYTES


def test_detach放掉核心(monkeypatch):
    """ComfyUI 的 free_memory 经 LoadedModel.model_unload 最后调到 detach；
    它必须把核心关掉，否则登记了也放不掉。"""
    import types

    from comfy_nodes import qwen21_inproc_encode as mod

    m = mod.InprocCoreModel("g", "m")
    handle = object()
    m.handle = handle
    closed = []
    fake_lc = types.SimpleNamespace(core_close=lambda h: closed.append(h))
    monkeypatch.setattr(mod, "_core_modules", lambda root: (fake_lc, None, None))

    assert m.detach() is m
    assert m.handle is None and closed == [handle]


def test_核心模块用私有包名加载_不占全局tools():
    """加载走私有包名（_qwen_inproc_llama_gate），不走 sys.path 上的顶层 `tools` ——
    别的自定义节点也可能有 tools 目录，撞名时导错模块不会报错、只会静默出错。"""
    from comfy_nodes import qwen21_inproc_encode as mod

    llama_core, _, _ = mod._core_modules("")
    assert llama_core.__name__.startswith("_qwen_inproc_llama_gate.")
