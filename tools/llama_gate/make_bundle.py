"""打一个"拷贝即用"的部署包（第 4 档：进程内编码）。

为什么不能只拷节点：节点 import `tools/llama_gate/` 下的四个模块（靠 `repo_root`
进 sys.path 拿），核心 .so 又链 llama.cpp 的六个库。只拷节点那一个文件，
换台机器就是 `ModuleNotFoundError` / `cannot open shared object`，
而这些错往往只在 ComfyUI 的 stderr 里，用户看到的是"图坏了"。

包里有什么：

    <out>/
    ├── check.py                      自检（拷过去第一件事：python check.py）
    ├── README.md                     装法（三步）
    ├── custom_nodes/
    │   └── qwen21_inproc_encode.py   节点
    └── tools/llama_gate/
        ├── llama_core.py             核心的 Python 封装
        ├── keep_rows.py              切行规则
        ├── prompt_build.py           媒体标记拼接
        ├── gate_client.py            被 llama_core 借 check_rows 用
        ├── bin/llama-gate-core.so    核心
        └── lib/                      llama.cpp 的六个库（含符号链接）

用法：
    python tools/llama_gate/make_bundle.py /tmp/bundle
    python tools/llama_gate/make_bundle.py /tmp/bundle --root ~/work/llama/llama.cpp
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEFAULT_LLAMA_ROOT = Path(os.environ.get("LLAMA_ROOT", str(Path.home() / "work" / "llama" / "llama.cpp")))

# 节点 import 的模块（少一个换机器就 ModuleNotFoundError）
PY_MODULES = (
    "tools/llama_gate/llama_core.py",
    "tools/llama_gate/keep_rows.py",
    "tools/llama_gate/prompt_build.py",
    "tools/llama_gate/gate_client.py",
)

# 核心 .so 链的 llama.cpp 库。这六个只互相依赖（实测），所以全拷过来就自包含。
CORE_LIBS = (
    "libllama.so.1",
    "libmtmd.so.1",
    "libggml.so.1",
    "libggml-base.so.1",
    "libggml-cpu.so.1",
    "libggml-hip.so.1",
)

NODE = "comfy_nodes/qwen21_inproc_encode.py"


def _copy_with_links(src: Path, dst: Path) -> list[str]:
    """连符号链接一起拷（库是 libxxx.so.1 -> libxxx.so.1.0.0 这种形式）。

    只拷符号链接本身会让目标机上的链接指向不存在的文件；只拷实体会让
    加载器找不到 `libxxx.so.1` 这个名字。两个都要。
    """
    made: list[str] = []
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        linkto = os.readlink(src)
        os.symlink(linkto, dst)
        made.append(str(dst))
        # 实体也拷（如果还在）
        real = src.resolve()
        if real.exists() and real != src:
            made += _copy_with_links(real, (dst.parent / real.name))
        return made
    shutil.copy2(src, dst)
    made.append(str(dst))
    return made


def build(out: Path, llama_root: Path) -> Path:
    out = Path(out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    missing: list[str] = []

    # 布局：**整个包就是一个 custom_nodes 子目录**。
    # 用户把 `<out>` 整个拷成 `ComfyUI/custom_nodes/qwen_inproc`，节点自己用相对路径
    # 找到核心与库 —— 不依赖包外的任何位置，所以换机器只拷这一个目录。
    root = out / "qwen_inproc"
    root.mkdir(parents=True, exist_ok=True)

    # 1. 节点
    node_src = REPO / NODE
    if node_src.exists():
        shutil.copy2(node_src, root / "__init__.py")
    else:
        missing.append(str(node_src))

    # 2. Python 模块（节点靠 repo_root 进 sys.path 拿它们；repo_root 就是这个目录）
    for rel in PY_MODULES:
        p = REPO / rel
        if p.exists():
            _copy_with_links(p, root / rel)
        else:
            missing.append(str(p))

    # 3. 核心 .so
    bin_dir = REPO / "tools" / "llama_gate" / "bin"
    core = bin_dir / "llama-gate-core.so"
    if core.exists():
        _copy_with_links(core, root / "tools" / "llama_gate" / "bin" / core.name)
    else:
        missing.append(f"{core}（先跑 tools/llama_gate/build.sh）")

    # 4. llama.cpp 的库
    lib_dir = Path(llama_root) / "build" / "bin"
    out_lib = root / "tools" / "llama_gate" / "lib"
    out_lib.mkdir(parents=True, exist_ok=True)
    for name in CORE_LIBS:
        src = lib_dir / name
        if not src.exists():
            missing.append(f"{src}（llama_root 里没有，用 --root 指定）")
            continue
        _copy_with_links(src, out_lib / name)

    # 5. 自检 + 说明（都放在**包外**一层，用户先看再决定拷不拷）
    _write_check(out, root)
    _write_readme(out, root)

    if missing:
        print(f"打包完成，但缺这些（目标机上会起不来）：", file=sys.stderr)
        for m in missing:
            print(f"  · {m}", file=sys.stderr)
        return out
    print(f"打包完成：{out}")
    print(f"  节点目录  {root}  ← 整个拷成 ComfyUI/custom_nodes/qwen_inproc")
    print(f"  模块      {len(PY_MODULES)} 个")
    print(f"  核心      {root / 'tools' / 'llama_gate' / 'bin' / 'llama-gate-core.so'}")
    print(f"  库        {out_lib}（{len(CORE_LIBS)} 个）")
    print(f"拷过去先自检：python {out.name}/check.py")
    print(f"然后整个拷进去：cp -r {root.name} <ComfyUI>/custom_nodes/")
    return out

def _write_check(out: Path, root: Path) -> None:
    """自检 —— 放在包外一层，拷之前先跑：python check.py

    为什么要它：缺库时 ComfyUI 的报错往往只在自己 stderr 里，用户看到的是"图坏了"。
    """
    body = '''"""部署包自检 —— 拷进 ComfyUI 之前先跑这个：python check.py

四件事，任一不过都指出该补什么：
  1. llama.cpp 的六个库齐不齐（含符号链接指向的实体）
  2. 核心 .so 在不在
  3. 核心能不能被 ctypes 加载（库缺了会卡在这）
  4. 节点与它 import 的四个模块齐不齐

退出码 0 = 都过。
"""

import ctypes
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE / "qwen_inproc"                    # 这就是要拷进 custom_nodes 的那个目录
LIB = PKG / "tools" / "llama_gate" / "lib"
CORE = PKG / "tools" / "llama_gate" / "bin" / "llama-gate-core.so"

LIBS = (
    "libllama.so.1",
    "libmtmd.so.1",
    "libggml.so.1",
    "libggml-base.so.1",
    "libggml-cpu.so.1",
    "libggml-hip.so.1",
)

NODE_MODULES = ("llama_core.py", "keep_rows.py", "prompt_build.py", "gate_client.py")


def main() -> int:
    bad = []

    print("1) 库齐不齐")
    for name in LIBS:
        p = LIB / name
        if not p.exists():
            bad.append(f"缺库：{p}")
            print(f"   缺 {name}")
            continue
        if p.is_symlink() and not p.resolve().exists():
            bad.append(f"符号链接指向不存在的实体：{p} -> {os.readlink(p)}")
            print(f"   断链 {name}")
            continue
        print(f"   {name}  OK")

    print("2) 核心 .so 在不在")
    if not CORE.exists():
        bad.append(f"核心不在：{CORE}")
        print(f"   缺 {CORE}")
    else:
        print(f"   {CORE.name}  OK")

    print("3) 核心能不能加载（库缺了会卡在这）")
    if CORE.exists():
        try:
            ctypes.CDLL(str(CORE))
            print("   加载成功")
        except OSError as e:
            bad.append(f"核心加载失败：{e}")
            print(f"   加载失败：{e}")
            print("   ↑ 多半是库没拷全，或者 RUNPATH 指着原来那台机的绝对路径")

    print("4) 节点与它 import 的模块")
    node = PKG / "__init__.py"
    if not node.exists():
        bad.append(f"节点不在：{node}")
        print(f"   缺 {node}")
    else:
        print(f"   __init__.py  OK")
    for m in NODE_MODULES:
        p = PKG / "tools" / "llama_gate" / m
        if not p.exists():
            bad.append(f"缺模块：{p}")
            print(f"   缺 {m}")
        else:
            print(f"   {m}  OK")

    print()
    if bad:
        print(f"没通过，{len(bad)} 项：")
        for b in bad:
            print(f"  · {b}")
        print("重新打一次包：python tools/llama_gate/make_bundle.py <目录>")
        return 1
    print("都过了。下一步：")
    print(f"  cp -r {PKG.name} <ComfyUI>/custom_nodes/     # 整个拷进去")
    print("  pm2 restart comfyui")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
    (out / "check.py").write_text(body, encoding="utf-8")


def _write_readme(out: Path, root: Path) -> None:
    body = """# 第 4 档部署包（进程内编码节点）

**整个 `qwen_inproc/` 目录拷进 ComfyUI 的 `custom_nodes/` 就完事。**
自包含：节点、四个 Python 模块、核心 .so、llama.cpp 的六个库全在里头，
不依赖包外任何位置（不要求目标机有 llama.cpp 检出、不要求编过库）。

## 三步

```bash
python check.py                                  # 1. 自检（库齐不齐、核心能不能加载）
cp -r qwen_inproc <ComfyUI>/custom_nodes/        # 2. 整个拷进去
pm2 restart comfyui                              # 3. 重启
```

## 图里的路径输入：全部留空即可

节点按自己的位置（`custom_nodes/qwen_inproc/`）找 `tools/llama_gate`、核心 .so 与库；
中转目录用系统临时目录。要覆盖时（比如核心/库放到别处）才手填：

| 输入 | 填什么 |
|---|---|
| `repo_root` | `<ComfyUI>/custom_nodes/qwen_inproc` |
| `core_so` | `<ComfyUI>/custom_nodes/qwen_inproc/tools/llama_gate/bin/llama-gate-core.so` |
| `lib_dir` | `<ComfyUI>/custom_nodes/qwen_inproc/tools/llama_gate/lib` |

`gguf` / `mmproj` 在节点上填；留空时读 ComfyUI 进程的环境变量
`LLAMA_GATE_GGUF` / `LLAMA_GATE_MMPROJ`（启动前 export）。**不读系统里的
`/etc/llama-gate.env`** —— 那是第 3 档服务的配置文件，本节点与它解耦。

## 更新

把新的 `qwen_inproc/` 覆盖过去，清 pyc，重启：

```bash
rm -rf <ComfyUI>/custom_nodes/qwen_inproc
cp -r qwen_inproc <ComfyUI>/custom_nodes/
rm -f <ComfyUI>/custom_nodes/__pycache__/qwen_inproc*.pyc
pm2 restart comfyui
```

**pyc 必须清**：不清的话 ComfyUI 可能一直跑上一版（改过源码后症状是日志里的行号/路径是旧的）。

## 前提

- **架构相同**（本机是 gfx1151 / RDNA 3.5）。库是按这个架构编的，换架构要重编。
- **目标机装好 ROCm**：`libamdhip64` / `libhipblas` / `librocblas` 由 ROCm 提供，不在包里。
- ComfyUI 版本要认 `TextEncodeQwenImage21`（老版本没这颗核心节点）。

## 回退

```bash
rm -rf <ComfyUI>/custom_nodes/qwen_inproc
pm2 restart comfyui
```

默认来源仍是 `comfyui`（第 2 档），这一档要自己在设置页选。
"""
    (out / "README.md").write_text(body, encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="打第 4 档的拷贝即用部署包")
    ap.add_argument("out", help="输出目录（不存在就建，存在就清空重建）")
    ap.add_argument("--root", default=str(DEFAULT_LLAMA_ROOT),
                    help=f"llama.cpp 检出位置（默认 {DEFAULT_LLAMA_ROOT}）")
    a = ap.parse_args()
    build(Path(a.out), Path(a.root))
    return 0


if __name__ == "__main__":
    sys.exit(main())
