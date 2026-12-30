# 部署第 4 档（进程内编码节点）

第 4 档把 llama.cpp 的编码核心载进 ComfyUI 进程，**不需要常驻服务**。
与第 3 档（llama-gate 服务）的关系见 `docs/comfyui-measurements.md` §30——
两档出图逐位相同，第 4 档 1K 慢约 1.5 秒但少一个受管进程。

**目标形态：打一个包，拷到另一台机器就能用**（同架构 AMD 卡 + 装好 ROCm）。
不要求目标机上有 llama.cpp 检出、不要求编过库。

## 一、在构建机上打包

```bash
cd /home/denvor/work/qwen-image
tools/llama_gate/build.sh          # 先编出核心（首次，几十分钟）
python tools/llama_gate/make_bundle.py /tmp/inproc-bundle
```

包约 **91 MB**。**整个 `qwen_inproc/` 目录拷进 ComfyUI 的 `custom_nodes/` 就完事**：

```
inproc-bundle/
├── check.py                      自检（拷之前先跑）
├── README.md                     装法
└── qwen_inproc/                  ← 整个拷成 ComfyUI/custom_nodes/qwen_inproc
    ├── __init__.py               节点
    └── tools/llama_gate/
        ├── llama_core.py         核心的 Python 封装
        ├── keep_rows.py          切行规则
        ├── prompt_build.py       媒体标记拼接
        ├── gate_client.py        被 llama_core 借 check_rows 用
        ├── bin/llama-gate-core.so 核心
        └── lib/                  llama.cpp 的六个库（含符号链接）
```

**为什么必须这么多东西**：节点不是一个文件 —— 它还 import `tools/llama_gate/` 下四个模块
（按自己的位置找到包根后加进 sys.path 拿），核心 .so 又链 llama.cpp 的六个库。
只拷节点那一个字，换台机器就是 `ModuleNotFoundError` / `cannot open shared object`，
而这些错往往只在 ComfyUI 的 stderr 里，用户看到的是"图坏了"。

## 二、构建机上的前提

| 前提 | 怎么确认 | 缺了会怎样 |
|---|---|---|
| ROCm 装好 | `rocm-smi` 有输出 | 编不了库 |
| llama.cpp 检出在 `~/work/llama/llama.cpp` | `ls ~/work/llama/llama.cpp/build.sh` | `build.sh` 报错退出（换位置用 `LLAMA_ROOT=...`） |
| C++ 工具链 | `g++ --version`、`cmake --version` | 编不了 |

`build.sh` 做四件事：打补丁（`qwen3vl-prenorm.patch`，3 行，**幂等**）→ 按需编库（ROCm）
→ 编服务 → 编核心。补丁没进 llama.cpp 的 git，一次 `git checkout` 就没了，
而编译产物还在——脚本每次跑都检查，打不上就退出。

**换 ROCm / 换 llama.cpp 版本后要 `--rebuild-lib`**，否则链的是旧库。

## 三、拷到目标机，三步

```bash
scp -r /tmp/inproc-bundle 目标机:/opt/
# 目标机上：
cd /opt/inproc-bundle
python check.py                                     # 1. 自检：库齐不齐、核心能不能加载
cp -r qwen_inproc /opt/ComfyUI/custom_nodes/        # 2. 整个拷进 custom_nodes
rm -f /opt/ComfyUI/custom_nodes/__pycache__/qwen_inproc*.pyc
pm2 restart comfyui
# 3. 填模型路径：节点上填 gguf / mmproj，或在启动 ComfyUI 前 export
#    LLAMA_GATE_GGUF=...  LLAMA_GATE_MMPROJ=...
```

**就一个目录**：`custom_nodes/qwen_inproc/` 里含节点、四个模块、核心、六个库。
不依赖包外任何位置（模型 gguf / mmproj 除外 —— 它们在节点输入或环境变量里给）。

图里的 `repo_root` / `core_so` / `lib_dir` **留空即可** —— 节点按自己的位置
（`custom_nodes/qwen_inproc/`）自动找到同级 `tools/llama_gate/{bin,lib}/`。
要手填的话三项都指 `/opt/ComfyUI/custom_nodes/qwen_inproc` 下的对应位置。

`gguf` / `mmproj`：图里没填时读 ComfyUI 进程的环境变量 `LLAMA_GATE_GGUF` /
`LLAMA_GATE_MMPROJ`（启动前 export）；都没有就报错，要人填。
**不读 `/etc/llama-gate.env`** —— 那是第 3 档常驻服务的 systemd 配置，
节点与它解耦，装第 4 档不需要建任何系统级文件。

**应用与 ComfyUI 异机时**：核心 .so 在 ComfyUI 那台，应用这台看不到它的文件。
在应用的 `.env` 加 `TRYON_INPROC_REMOTE=1`（与第 3 档的 `TRYON_LLAMA_REMOTE=1` 同理），
设置页才肯让保存第 4 档；不设的话会一直报"核心不在"。
节点本体的 `gguf` / `mmproj` 仍按上面那条走（节点所在机器）。

已真机验过：从 `custom_nodes/qwen_inproc/` 执行、用它自己目录里的核心与库出图成功
（12.64 秒，含载模型）。

## 四、自检脚本查什么

`check.py` 四件事，任一不过都给非 0 退出码：

1. 六个库齐不齐（含符号链接指向的实体）
2. 核心 .so 在不在
3. 核心**能不能被 ctypes 加载**（库缺了会卡在这）
4. 节点与它 import 的四个模块齐不齐

为什么要有它：缺库时 ComfyUI 的报错只在自己 stderr 里。先跑一次自检，问题当场指出来。

## 五、两条硬约束（拷之前要知道）

1. **架构要相同**。库是按 gfx1151（RDNA 3.5）编的，换架构（比如 RDNA 4）必须在那台机
   重跑 `build.sh`，包不能直接用。
2. **目标机要有 ROCm**。`libggml-hip.so` 要 HIP 运行时（`libamdhip64` / `libhipblas` /
   `librocblas`，这些由 ROCm 提供，不在包里）。

包内那六个库只互相依赖（实测），所以是自包含的。核心 .so 的 RUNPATH 仍指着构建机的
绝对路径，但节点在加载前会**显式预载包内 `lib/` 里的依赖**（`LD_LIBRARY_PATH` 在进程内
改无效——glibc 只在进程启动时读一次，实测过），所以 RUNPATH 失效不影响。

## 六、更新

重新打包，然后**整个目录覆盖**过去（别只拷 `__init__.py` —— 库和模块也一起更新）：

```bash
rm -rf <ComfyUI>/custom_nodes/qwen_inproc
cp -r qwen_inproc <ComfyUI>/custom_nodes/
rm -f <ComfyUI>/custom_nodes/__pycache__/qwen_inproc*.pyc
pm2 restart comfyui
```

**pyc 必须清**：不清的话 ComfyUI 可能一直跑上一版（改过源码后症状是日志里的行号/路径是旧的）。

## 七、回退

第 4 档**没有改默认来源**（仍是 `comfyui` = 第 2 档），所以"回退"就是不选它：

```bash
rm -rf <ComfyUI>/custom_nodes/qwen_inproc
pm2 restart comfyui
```

应用侧把来源选回 `comfyui` 即可，不需要重编任何东西。

## 八、验证过什么

- 打包 → 自检 → 挪走构建机的全部六个库 → **只用包内 `lib/` 把模型载起来**（n_embd=4096）。
  这是"拷贝即用"的硬证据。
- 第 4 档与第 3 档出图**逐位相同**（480p 0/307200、1K 0/1769472 像素不同，单像素最大 0）。
- 427 passed；gpu 标记的 5 条真机用例另过。
