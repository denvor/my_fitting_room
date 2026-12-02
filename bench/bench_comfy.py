#!/usr/bin/env python3
"""本机 ComfyUI 出图测速：直连 8188，只计时，可选校验出图尺寸。

放这儿而不是 /tmp：/tmp 一重启就空，脚本和口径会一起丢（§26 那批就这么没的）。

口径（与 docs/comfyui-measurements.md §26/§28 对齐）：

- **每发是全量还是采样段，由脚本自己判**，不靠"记得丢掉第一发"这种人工纪律。
  ComfyUI 的 history 里有 `execution_cached` 消息，列出**被缓存跳过、根本没跑**的节点号；
  编码节点号在其中 = 采样段，不在 = 全量。这条纪律实测会漏：上一轮最后一发若用了同一张衣服图，
  这一轮发 1 就是缓存命中（480p 量到 7.64 秒 vs 全量 11.3 秒，差 32%）。
- 主口径是**服务端 `Prompt executed`**（ComfyUI 自己报的），客户端墙钟只作参考。每发都打印
  起始时刻，事后按时间戳 grep `~/.pm2/logs/comfyui-error.log` 就能对上发次。
- 主图固定 `person (6).jpg`（1152×1536）；衣服图按模式换，默认两张 1496×1496。
- 机器刚重启后第一发有冷启动惩罚（模型/内核没热），先 `warmup` 一发丢掉。
- 第 3 档（llama）走本机 llama-gate 的默认 socket `/run/llama-gate/gate.sock`，**只能在本机跑**。
- 开跑前先看 `/queue`：远端应用或别的会话在跑会互相挤缓存（§26.3）。`--force` 可绕过。

用法（在 ComfyUI 的 .venv 里跑，它才有 torch / PIL）：

    PY=/home/denvor/work/ComfyUI/.venv/bin/python
    $PY bench/bench_comfy.py warmup 1k
    $PY bench/bench_comfy.py sample 720p -n 3
    $PY bench/bench_comfy.py full 1k -n 3 --encoder llama --json bench/out/1k.json
"""

import argparse
import json
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tryon.comfy_api import build_graph, comfy_resolution  # noqa: E402
from tryon.prompt import prompt_for  # noqa: E402

URL = "http://127.0.0.1:8188"
COMFY_INPUT = Path("/home/denvor/work/ComfyUI/input")
PERSON = "person (6).jpg"
# 默认 §0 口径那张（896×1152）：1K 档是 2865 行，正是 §28.3 表里 1K 基准（60.5 秒）用的输入。
# 别顺手换成 1496×1496 的 garment (5)/(7) —— 那是 4066 行（§28.4 记的 77 秒口径），
# 拿它去比 60.5 会凭空多出 28%，11-22 就是这么栽过一次。
DEFAULT_GARMENTS = ["denim-shirt.jpg"]
# 大衣服图口径，要复现 §28.4 那组（1K 77 秒）时才用：
BIG_GARMENTS = ["garment (5).jpg", "garment (7).jpg"]
WORK_DIR = str(REPO_ROOT / "data" / "llama-gate")
HTTP_TIMEOUT = 30
RUN_TIMEOUT = 900

# 图里节点号是按"人像 + 参考图张数"平移的：单参考图时 slots=2，模型链从 3 开始，
# 依次 unet/cache/clip/vae/enc/samp/dec/save —— 所以编码节点恒为 slots+5（见 build_graph）。
SLOTS = 2
ENC_NODE = str(SLOTS + 5)


def http(path, payload=None, timeout=HTTP_TIMEOUT):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        URL + path, data=data,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def queue_busy():
    """远端应用或别的会话正在用 ComfyUI —— 一块儿跑会互相挤缓存（§26.3 第 2 条）。"""
    q = http("/queue")
    return bool(q.get("queue_running") or q.get("queue_pending"))


def person_size():
    """resolution 是像素预算不是宽高（§6.4），所以得拿**实际**尺寸去算，写死会在换图时静默算错。"""
    from PIL import Image

    with Image.open(COMFY_INPUT / PERSON) as im:
        return im.size


def cached_nodes(entry):
    """这一发里被缓存跳过、根本没跑的节点号。"""
    out = set()
    for msg in (entry.get("status") or {}).get("messages") or []:
        if isinstance(msg, list) and msg and msg[0] == "execution_cached":
            out |= {str(x) for x in (msg[1] or {}).get("nodes") or []}
    return out


def out_image(entry):
    for node_out in (entry.get("outputs") or {}).values():
        for img in (node_out.get("images") or []):
            return img
    return None


def run(garment, size, prompt, encoder, check_image):
    width, height = person_size()
    res = comfy_resolution(width, height, size)
    seed = random.randrange(1, 2**62)
    graph = build_graph(PERSON, [garment], prompt, res, seed, "bench",
                        encoder=encoder, llama_repo_root=str(REPO_ROOT), llama_work_dir=WORK_DIR)
    t0 = time.time()
    stamp = time.strftime("%H:%M:%S")
    pid = str(http("/prompt", {"prompt": graph}).get("prompt_id") or "")
    if not pid:
        raise RuntimeError("入队没返回 prompt_id")

    while True:
        entry = http(f"/history/{pid}").get(pid, {})
        st = entry.get("status") or {}
        if st.get("completed"):
            break
        if time.time() - t0 > RUN_TIMEOUT:
            raise RuntimeError(f"超时（{RUN_TIMEOUT} 秒）")
        time.sleep(0.5)
    wall = time.time() - t0

    if (st.get("status_str") or "") == "error":
        raise RuntimeError(f"服务端报错：{json.dumps(entry, ensure_ascii=False)[:400]}")

    kind = "sample" if ENC_NODE in cached_nodes(entry) else "full"
    got = None
    if check_image:
        img = out_image(entry)
        if img:
            q = urllib.parse.urlencode(
                {"filename": img["filename"], "subfolder": img.get("subfolder", ""), "type": img.get("type", "output")}
            )
            raw = urllib.request.urlopen(f"{URL}/view?{q}", timeout=HTTP_TIMEOUT).read()
            from PIL import Image
            from io import BytesIO

            with Image.open(BytesIO(raw)) as im:
                got = list(im.size)
    return {"garment": garment, "seed": seed, "res": res, "kind": kind, "wall": wall,
            "stamp": stamp, "image": got}


def report(runs, mode, size, encoder):
    fulls = [r for r in runs if r["kind"] == "full"]
    samps = [r for r in runs if r["kind"] == "sample"]
    for r in runs:
        mark = "采样" if r["kind"] == "sample" else "全量"
        img = f"  出图 {r['image'][0]}×{r['image'][1]}" if r["image"] else ""
        print(f"  {r['stamp']}  {r['garment']:<18} seed={r['seed']:<20} {r['wall']:6.2f}s  [{mark}] res={r['res']}{img}")
    if fulls:
        xs = [r["wall"] for r in fulls]
        print(f"全量 {size}: 均值 {sum(xs) / len(xs):.2f}s  {len(xs)} 发  {' / '.join(f'{x:.2f}' for x in xs)}")
    if samps:
        xs = [r["wall"] for r in samps]
        print(f"采样段 {size}: 均值 {sum(xs) / len(xs):.2f}s  {len(xs)} 发  {' / '.join(f'{x:.2f}' for x in xs)}")
    if mode == "full" and not fulls:
        print("没有一发是全量 —— 全是缓存命中，这组数不能当端到端用")
    if mode == "sample" and not samps:
        print("没有一发是采样段 —— 缓存没命中过，这组数就是端到端")


def main():
    ap = argparse.ArgumentParser(description="本机 ComfyUI 出图测速")
    ap.add_argument("mode", choices=["warmup", "sample", "full"])
    ap.add_argument("size", choices=["480p", "720p", "1k", "2k"])
    ap.add_argument("-n", type=int, default=3, help="发数（warmup 用不上）")
    ap.add_argument("--encoder", choices=["posonly", "llama", "inproc"], default="posonly")
    ap.add_argument("--garments", help="逗号分隔的衣服图，默认 §0 口径那张 denim-shirt")
    ap.add_argument("--json", dest="json_path", help="把每发记录写到这个 json")
    ap.add_argument("--no-check-image", action="store_true", help="不下载出图校验尺寸")
    ap.add_argument("--force", action="store_true", help="ComfyUI 忙也照跑")
    a = ap.parse_args()

    if a.mode != "warmup":
        if a.n < 1:
            raise SystemExit("-n 至少 1")
        if queue_busy() and not a.force:
            raise SystemExit("ComfyUI 正忙（远端或别的会话在跑）—— 会互相挤缓存，先等它闲下来，或加 --force")

    garments = [g.strip() for g in a.garments.split(",")] if a.garments else list(DEFAULT_GARMENTS)
    if a.mode == "full" and len(garments) < 2:
        # ComfyUI 只留最近一个 prompt 的编码产物，同一张图连着跑必然全命中 —— 那不是"全量"
        print(f"警告：只给了 {len(garments)} 张衣服图，{a.n} 发会全部命中缓存，量到的不是端到端。"
              f"跑 full 至少给两张：--garments \"denim-shirt.jpg,garment (2).jpg\"")
    if a.mode == "full" and a.n > len(garments):
        print(f"警告：{a.n} 发只有 {len(garments)} 张图，会重复用图")

    prompt = prompt_for("single")
    print(f"# {a.mode} {a.size} x{a.n}  encoder={a.encoder}  person={PERSON}  衣服图 {garments}")
    print("# 本档的行数（视觉塔 token）看 journalctl -u llama-gate 的「解完：… 全序列 N 行」——"
          "跨节对比先核对它，1K 差 42% 行数能凭空造出 28% 的变慢")

    if a.mode == "warmup":
        r = run(garments[0], a.size, prompt, a.encoder, not a.no_check_image)
        mark = "采样" if r["kind"] == "sample" else "全量"
        print(f"预热 {r['wall']:.2f}s  [{mark}] res={r['res']}")
        return

    runs = []
    for i in range(a.n):
        # 采样段的前提是"同图同 prompt 只换 seed"（编码节点的输入不含 seed，才会被缓存跳过）；
        # 全量才需要每发换一张图把缓存顶掉。两者用同一套换图逻辑的话，sample 永远命中不了。
        g = garments[0] if a.mode == "sample" else garments[i % len(garments)]
        r = run(g, a.size, prompt, a.encoder, not a.no_check_image)
        runs.append(r)
        mark = "采样" if r["kind"] == "sample" else "全量"
        print(f"  发 {i + 1}: {r['wall']:.2f}s  [{mark}]")

    print()
    report(runs, a.mode, a.size, a.encoder)

    if a.json_path:
        p = Path(a.json_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(
            {"mode": a.mode, "size": a.size, "encoder": a.encoder, "person": PERSON,
             "garments": garments, "started": time.strftime("%Y-%m-%d %H:%M:%S"), "runs": runs},
            ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"写了 {p}")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        raise SystemExit(f"ComfyUI 回了 HTTP {e.code}：{e.read()[:300]!r}")
