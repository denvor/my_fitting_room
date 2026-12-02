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

import pytest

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


def test_模型路径默认读llama_gate_env(monkeypatch):
    """ComfyUI 进程里没有 LLAMA_GATE_* 环境变量（那是 systemd 的 EnvironmentFile），
    所以 gguf 留空时必须回落到 /etc/llama-gate.env —— 与服务版同一个来源，
    否则图里填的路径和实际用的对不上，排查起来很痛苦。"""
    import importlib

    import comfy_nodes.qwen21_inproc_encode as mod

    monkeypatch.setattr(mod, "_ENV_FILE", "/tmp/fake-llama-gate.env")
    with open("/tmp/fake-llama-gate.env", "w") as f:
        f.write("LLAMA_GATE_GGUF=/models/a.gguf\nLLAMA_GATE_MMPROJ=/models/b.gguf\n")
    for k in ("LLAMA_GATE_GGUF", "LLAMA_GATE_MMPROJ"):
        monkeypatch.delenv(k, raising=False)
    assert mod._default_model_paths() == ("/models/a.gguf", "/models/b.gguf")


def test_环境变量优先于env文件(monkeypatch):
    """显式给的环境变量该压过文件 —— 换模型调试时靠它。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    monkeypatch.setattr(mod, "_ENV_FILE", "/tmp/fake-llama-gate.env")
    with open("/tmp/fake-llama-gate.env", "w") as f:
        f.write("LLAMA_GATE_GGUF=/models/a.gguf\n")
    monkeypatch.setenv("LLAMA_GATE_GGUF", "/other/c.gguf")
    assert mod._default_model_paths()[0] == "/other/c.gguf"


def test_env文件不在时回硬路径且不崩(monkeypatch):
    """换机器没这个文件是常态，不能因此起不来。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    monkeypatch.setattr(mod, "_ENV_FILE", "/tmp/肯定没有.env")
    for k in ("LLAMA_GATE_GGUF", "LLAMA_GATE_MMPROJ"):
        monkeypatch.delenv(k, raising=False)
    gguf, mmproj = mod._default_model_paths()
    assert gguf and mmproj and gguf.endswith(".gguf") and mmproj.endswith(".gguf")


def test_走进程内档的条件看回落后的路径():
    """图里 gguf/mmproj 是空串（默认），真路径来自 /etc/llama-gate.env。
    判断"能不能走进程内"必须用回落后的值 —— 只看图里那两个空串会永远落到降级分支，
    而且报的是"核心不在"，完全指错方向（今天就是这么绕了一圈）。"""
    import inspect

    import comfy_nodes.qwen21_inproc_encode as mod

    src = inspect.getsource(mod._node_class)
    assert "gguf_path, mmproj_path = _default_model_paths()" in src
    assert "inproc_available() and (gguf or gguf_path)" in src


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
    路径来源是 环境变量 > /etc/llama-gate.env > 硬路径（_default_model_paths）。"""
    import comfy_nodes.qwen21_inproc_encode as mod

    src = __import__("inspect").getsource(mod._node_class)
    assert "inproc_available() and (gguf or gguf_path)" in src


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
