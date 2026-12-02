# 部署第 4 档（进程内编码节点）

第 4 档把 llama.cpp 的编码核心载进 ComfyUI 进程，**不需要常驻服务**。
与第 3 档（llama-gate 服务）的关系见 `docs/comfyui-measurements.md` §30 —— 那里记着实测：
两档出图逐位相同，第 4 档 1K 慢约 1.5 秒但少一个受管进程。

两档**可以共存**：同一份 llama.cpp、同一份 gguf，`build.sh` 一次出两个产物。

## 一、构建

前提：一台有 AMD 卡的机器，ROCm 装好，llama.cpp 检出在 `~/work/llama/llama.cpp`
（换位置用 `LLAMA_ROOT=...` 指定）。

```bash
cd /home/denvor/work/qwen-image
tools/llama_gate/build.sh
```

脚本做四件事（**幂等**，可以反复跑）：

1. 给 `~/work/llama/llama.cpp/src/models/qwen3vl.cpp` 打补丁
   （`tools/llama_gate/qwen3vl-prenorm.patch`，**3 行**）。补丁没进 llama.cpp 的 git，
   一次 `git checkout` 就没了，而编译产物还在 —— 脚本每次跑都检查，打不上就报错退出。
2. 需要时编 llama.cpp 库（ROCm，`build.sh` 内部，可能要几十分钟）。
   库已存在且比源码新就跳过。
3. 编 `bin/llama-gate`（服务，第 3 档用）。
4. 编 `bin/llama-gate-core.so`（进程内核心，**第 4 档用**）。

参数：

| 参数 | 什么时候用 |
|---|---|
| （无） | 标准：补丁 + 按需编库 + 编两个产物 |
| `--skip-lib` | 库已编好，只重编产物（库比源码旧会被拒绝，防止链到旧库） |
| `--rebuild-lib` | **换 ROCm 版本 / 换 llama.cpp 版本之后**强制重编库 |

**产物不自包含**：RUNPATH 指向 `$LLAMA_ROOT/build/bin`，那儿的
`libllama` / `libmtmd` / `libggml*` 被删或挪走，节点会报"核心导不进来"。

## 二、部署节点

节点是**符号链接**进 ComfyUI 的 `custom_nodes/`，不是复制 ——
复制会漂移（§29 已经因为节点副本落后过一次，表现是 `ValueError: too many values to unpack`）：

```bash
ln -sfn /home/denvor/work/qwen-image/comfy_nodes/qwen21_inproc_encode.py \
           /home/denvor/work/ComfyUI/custom_nodes/qwen21_inproc_encode.py
pm2 restart comfyui
```

**改仓库里的源文件后必须清 pyc**：符号链接下 Python 会按链接那侧的 mtime 判断缓存失效，
改了源文件 ComfyUI 可能一直跑旧版（症状：日志里的行号/路径是旧的）。

```bash
rm -f /home/denvor/work/ComfyUI/custom_nodes/__pycache__/qwen21_inproc*.pyc
pm2 restart comfyui
```

## 三、模型路径

节点按 `环境变量` → `/etc/llama-gate.env` → 硬路径兜底 的顺序取 gguf / mmproj：

```bash
# 与第 3 档服务同一个文件（systemd 的 EnvironmentFile）
sudo cp tools/llama_gate/llama-gate.env /etc/llama-gate.env
sudo chmod 644 /etc/llama-gate.env
```

ComfyUI 进程里**没有** `LLAMA_GATE_*` 环境变量（那是 systemd 给服务设的），
所以实际生效的是 `/etc/llama-gate.env`。文件不在则回落到脚本里的硬路径
（`~/work/models/unsloth/...`）—— 换机器必须改这两处之一。

## 四、验证

```bash
# 1. 节点注册上了
curl -s http://127.0.0.1:8188/object_info/TextEncodeQwenImage21Inproc | head -c 100

# 2. 应用认这一档（返回里要有 comfyui_inproc 与 inproc_ready）
curl -s http://127.0.0.1:8000/api/settings      # 要登录，浏览器里看更直接

# 3. 设置页里选「本机 ComfyUI · llama.cpp 编码（进程内）」，副标会写核心在不在
# 4. 真跑一发
bench/bench_comfy.py full 1k -n 1 --encoder inproc
```

已验证：`valid_sources` 四个、`inproc_ready=True`、切到 `comfyui_inproc` 存得进去。

产物不在时的行为：**降级**读 `cond_path`（与第 3 档同一条路），报人话 ——
`进程内编码核心不在（…），也没填 cond_path。跑 tools/llama_gate/build.sh 编出来…`。
不是崩，也不会静默用错的东西。

## 五、换机器清单

按顺序检查，缺哪一项的表现写在后面：

| 项 | 怎么确认 | 缺了会怎样 |
|---|---|---|
| ROCm 装好 | `rocm-smi` 有输出 | 编不了库 |
| llama.cpp 检出 | `ls ~/work/llama/llama.cpp/build.sh` | `build.sh` 报错退出 |
| 编过（有产物） | `ls tools/llama_gate/bin/llama-gate-core.so` | 节点报"核心不在" |
| 库在 RUNPATH 上 | `ldd tools/llama_gate/bin/llama-gate-core.so \| grep libllama` 指向存在的路径 | 加载时报 `cannot open shared object` |
| 模型文件在 | `ls <gguf 路径>` | 核心报"模型载不动" |
| `/etc/llama-gate.env` 路径对 | `grep GGUF /etc/llama-gate.env` | 回落到硬路径，多半不对 |
| 节点已链进 custom_nodes | `ls -l ComfyUI/custom_nodes/qwen21_inproc_encode.py` | 图里发的那颗节点 ComfyUI 不认识 |
| pyc 已清（改过源码后） | 见第二节 | 跑旧版，排查很耗时 |

## 六、回退

第 4 档**没有改默认来源**（仍是 `comfyui` = 第 2 档），所以"回退"就是不选它：

```bash
rm /home/denvor/work/ComfyUI/custom_nodes/qwen21_inproc_encode.py
pm2 restart comfyui
```

应用侧把来源选回 `comfyui` 即可，不需要重编任何东西。
