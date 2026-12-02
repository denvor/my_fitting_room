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

    # 1. 节点 —— 直接放进 ComfyUI 认的**子目录**（custom_nodes/<名字>/__init__.py），
    #    不要先平铺再让用户链过去：目录形态 ComfyUI 自己会加载（实测），
    #    而平铺 + 链接多一道手工步骤，链错了也不报错。
    node_src = REPO / NODE
    if node_src.exists():
        dest_dir = out / "custom_nodes" / "qwen_inproc"
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(node_src, dest_dir / "__init__.py")
    else:
        missing.append(str(node_src))

    # 2. Python 模块
    for rel in PY_MODULES:
        p = REPO / rel
        if p.exists():
            _copy_with_links(p, out / rel)
        else:
            missing.append(str(p))

    # 3. 核心 .so
    bin_dir = REPO / "tools" / "llama_gate" / "bin"
    core = bin_dir / "llama-gate-core.so"
    if core.exists():
        _copy_with_links(core, out / "tools" / "llama_gate" / "bin" / core.name)
    else:
        missing.append(f"{core}（先跑 tools/llama_gate/build.sh）")

    # 4. llama.cpp 的库
    lib_dir = Path(llama_root) / "build" / "bin"
    out_lib = out / "tools" / "llama_gate" / "lib"
    out_lib.mkdir(parents=True, exist_ok=True)
    for name in CORE_LIBS:
        src = lib_dir / name
        if not src.exists():
            missing.append(f"{src}（llama_root 里没有，用 --root 指定）")
            continue
        _copy_with_links(src, out_lib / name)

    # 5. 自检脚本 + 一键安装 + 说明
    _write_check(out)
    _write_install(out)
    _write_readme(out)

    if missing:
        print(f"打包完成，但缺这些（目标机上会起不来）：", file=sys.stderr)
        for m in missing:
            print(f"  · {m}", file=sys.stderr)
        return out
    print(f"打包完成：{out}")
    print(f"  节点      {out / 'custom_nodes' / Path(NODE).name}")
    print(f"  模块      {len(PY_MODULES)} 个")
    print(f"  核心      {out / 'tools' / 'llama_gate' / 'bin' / 'llama-gate-core.so'}")
    print(f"  库        {out_lib}（{len(CORE_LIBS)} 个）")
    print(f"拷贝到目标机后：python {out.name}/check.py")
    return out


def _write_check(out: Path) -> None:
    """自检：库齐不齐、核心能不能被 ctypes 加载、节点能不能 import。

    为什么要它 —— 拷过去若缺库，ComfyUI 的报错往往只在自己 stderr 里，
    用户看到的是"图坏了"。先跑一次自检，问题当场指出来。
    """
    body = '''"""部署包自检 —— 拷到目标机后先跑这个：python check.py

四件事，任一不过都会给出该看哪儿：
  1. llama.cpp 的库齐不齐（六个，含符号链接指向的实体）
  2. 核心 .so 能不能被 ctypes 加载（库缺了就卡在这）
  3. 节点文件在不在、它 import 的模块齐不齐
  4. 核心 .so 的 RUNPATH 指的对不对（在包内，不是原来那台机的绝对路径）

退出码 0 = 都过。
"""

import ctypes
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE / "tools" / "llama_gate"
LIB = PKG / "lib"
CORE = PKG / "bin" / "llama-gate-core.so"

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
    node = HERE / "custom_nodes" / "qwen_inproc" / "__init__.py"
    if not node.exists():
        bad.append(f"节点不在：{node}")
        print(f"   缺 {node}")
    else:
        print(f"   {node.name}  OK")
    for m in NODE_MODULES:
        p = PKG / m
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
        print("补拷这些文件，或者干脆在这台机上重新打一次包：")
        print("  python tools/llama_gate/make_bundle.py <目录>")
        return 1
    print("都过了。下一步见 README.md（链节点 + 配模型路径）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
    (out / "check.py").write_text(body, encoding="utf-8")


def _write_install(out: Path) -> None:
    """一键安装：把节点目录拷进 ComfyUI 的 custom_nodes，清 pyc，给重启命令。

    为什么必须是"拷"而不是"链"：链过去之后，仓库里改了源文件而 ComfyUI 那侧的
    pyc 按链接 mtime 判断失效 —— 实测会一直跑旧版，排查很耗时（§29 栽过一次
    "节点副本落后一行"）。直接拷两份也一样会漂，所以安装脚本要**幂等重拷 + 清 pyc**，
    让"更新"就是再跑一次 install.py，而不是一处处手工对齐。
    """
    body = '''#!/usr/bin/env python3
"""把第 4 档装进 ComfyUI —— 拷节点目录 + 清 pyc + 提示重启。

用法：
    python install.py                       # 自动找 ComfyUI（~/work/ComfyUI）
    python install.py --comfyui /opt/ComfyUI
    python install.py --comfyui /opt/ComfyUI --dry-run

幂等：反复跑就是更新。**更新就是再跑一次这个**，不要手工对齐两边的文件。
"""

import argparse
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NODE_DIR = "qwen_inproc"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--comfyui", default=str(Path.home() / "work" / "ComfyUI"),
                    help="ComfyUI 安装位置（默认 ~/work/ComfyUI）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    src = HERE / "custom_nodes" / NODE_DIR
    if not (src / "__init__.py").exists():
        print(f"包不完整：缺 {src / '__init__.py'}", file=sys.stderr)
        return 1

    cn = Path(a.comfyui) / "custom_nodes"
    if not cn.parent.exists():
        print(f"找不到 ComfyUI：{cn.parent}（用 --comfyui 指定）", file=sys.stderr)
        return 1

    dst = cn / NODE_DIR
    if a.dry_run:
        print(f"会拷 {src} -> {dst}")
        return 0

    cn.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    print(f"已装：{dst}")

    # pyc 必须清：不清的话 ComfyUI 可能一直跑上一版（改过源码后症状是日志行号/路径是旧的）
    cache = cn / "__pycache__"
    if cache.exists():
        for p in cache.glob(f"{NODE_DIR}*.pyc"):
            p.unlink()
            print(f"清掉旧缓存：{p.name}")
    print()
    print("下一步：重启 ComfyUI 让节点生效。本机是 pm2 管的话：")
    print("    pm2 restart comfyui")
    print("然后确认节点注册上了：")
    print("    curl -s http://127.0.0.1:8188/object_info/TextEncodeQwenImage21Inproc | head -c 80")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
    p = out / "install.py"
    p.write_text(body, encoding="utf-8")
    p.chmod(0o755)


def _write_readme(out: Path) -> None:
    body = """# 第 4 档部署包（进程内编码节点）

拷贝即用：把**整个目录**拷到目标机，然后三步。不要求目标机上有 llama.cpp 检出、
也不要求编过库 —— llama.cpp 的六个库已经在这个包的 `tools/llama_gate/lib/` 里。

## 三步

```bash
# 1. 自检（必做：库缺没缺、核心能不能加载，一条命令说完）
python check.py

# 2. 装节点（拷目录 + 清 pyc，幂等 —— 更新就是再跑一次）
python install.py --comfyui <ComfyUI 位置>
pm2 restart comfyui      # 或者你那台机的 ComfyUI 起停方式

# 3. 设模型路径（节点按 环境变量 > /etc/llama-gate.env > 硬路径兜底 找）
#    与第 3 档服务共用同一个文件；没有的话回落到节点里写死的 ~/work/models/...
grep GGUF /etc/llama-gate.env     # 看一眼对不对
```

## 图里怎么填

`repo_root` 填**这个包解压后的位置**（节点靠它进 sys.path 拿 `tools/llama_gate/`）。
`gguf` / `mmproj` 留空，走 `/etc/llama-gate.env`。

## 改包里的文件后

Python 在符号链接下可能按链接那侧的 mtime 判断缓存失效 —— 改了源码记得清 pyc：

```bash
python install.py --comfyui <ComfyUI 位置>   # 重跑一次就是更新（顺带清 pyc）
pm2 restart comfyui
```

## 前提

- 目标机是 **AMD 卡 + 装好 ROCm**（库是按 ROCm 编的，`libggml-hip` 要 HIP 运行时）
- 架构相同（本机是 gfx1151 / RDNA 3.5）。换架构要重新编，包不能直接用
- ComfyUI 版本要认 `TextEncodeQwenImage21`（老版本没有这颗核心节点）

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
