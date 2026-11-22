# bench

出图测速脚本。放这儿而不是 `/tmp`：`/tmp` 一重启就空，脚本和口径会一起丢（§26 那批就这么没的）。

## 用法

用 ComfyUI 的 venv 跑（它才有 torch / PIL）：

```bash
PY=/home/denvor/work/ComfyUI/.venv/bin/python

$PY bench/bench_comfy.py warmup 1k                    # 预热一发，丢掉
$PY bench/bench_comfy.py sample 720p -n 3             # 采样段
$PY bench/bench_comfy.py full 1k -n 3                 # 全量（端到端）
$PY bench/bench_comfy.py full 1k -n 3 --encoder llama --json bench/out/1k.json
```

- `--encoder posonly`（第 2 档，默认）/ `llama`（第 3 档）。**第 3 档只能在本机跑**：它走
  本机 llama-gate 的默认 socket `/run/llama-gate/gate.sock`。
- `--garments "a.jpg,b.jpg"` 换衣服图；默认 `garment (5).jpg` / `garment (7).jpg`（都是 1496×1496，
  §28.2 那批 1850 行的同尺寸图）。
- `--json` 把每发记录落盘；`bench/out/` 已 gitignore。
- `--force` 在 ComfyUI 忙时照跑（默认会拒绝，因为互相挤缓存）。

主图固定 `person (6).jpg`（1152×1536），尺寸从 `COMFY_INPUT` 实际读，换图改脚本顶上的
`PERSON` / `COMFY_INPUT`。

## 口径要点

- **每发是全量还是采样段，脚本自己判**：ComfyUI 的 history 里有 `execution_cached`，列出被缓存
  跳过、根本没跑的节点号；编码节点在其中就是采样段。不靠"记得丢第一发"——实测会漏：上一轮
  最后一发若用了同一张衣服图，这一轮发 1 就是缓存命中（480p 量到 7.64 秒 vs 全量 11.3 秒）。
- **主口径是服务端 `Prompt executed`**（ComfyUI 自己报的），客户端墙钟只作参考。每发打印起始
  时刻，事后 `grep "prompt executed" ~/.pm2/logs/comfyui-error.log` 按时间戳对得上发次。
- 跨版本/跨节对比**先核对输入图的行数**：`journalctl -u llama-gate` 每次请求都报
  「解完：… 全序列 N 行」。§27 那个"省 6 秒"就是拿 1571 行比 1850 行得来的（§28.2）。
- 衣服图越大采样越慢（§28.4）：1496×1496 的衣服图让 1K 采样段从 46 秒涨到 56 秒。
- 刚重启后第一发有冷启动惩罚，先 `warmup`。

完整记录见 `docs/comfyui-measurements.md`。
