"""同一 seed、同一对图，两个编码档各出一张，然后图差分级对比。

为什么必须同 seed：扩散采样对 seed 极敏感，不同 seed 的两张图差异是"另一张图"级别，
比出来的数说明不了任何事。同 seed 同图时，两档的差异**只可能来自编码**。

用法（要 ComfyUI 的 venv，它才有 torch / PIL）：
    python tools/compare_encoders.py --seed 12345 --garment "denim-shirt.jpg" \
            --a llama --b inproc --size 1k
"""

import argparse
import json
import sys
import time
import urllib.request

URL = "http://127.0.0.1:8188"
REPO = "/home/denvor/work/qwen-image"


def http(path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(URL + path, data=data,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read())


def out_image(entry):
    """图在 `outputs` 里（每个节点一份），不在 status.messages —— 后者只有执行事件流。"""
    for out in (entry.get("outputs") or {}).values():
        for img in (out.get("images") or []):
            return img["filename"]
    return None


def run(seed, garment, encoder, size):
    sys.path.insert(0, REPO)
    from tryon.comfy_api import build_graph, comfy_resolution

    width, height = 1152, 1536
    res = comfy_resolution(width, height, size)
    graph = build_graph("person (6).jpg", [garment], "Make the person wear the garment, keep the face and pose.",
                        res, seed, f"cmp-{encoder}", encoder=encoder,
                        llama_repo_root=REPO, llama_work_dir="/tmp/llama-cond")
    pid = http("/prompt", {"prompt": graph})["prompt_id"]
    t0 = time.time()
    while True:
        entry = http(f"/history/{pid}").get(pid, {})
        if (entry.get("status") or {}).get("completed"):
            break
        if time.time() - t0 > 900:
            raise RuntimeError("超时")
        time.sleep(0.5)
    name = out_image(entry)
    if not name:
        raise RuntimeError(f"没拿到图：{json.dumps(entry, ensure_ascii=False)[:300]}")
    return name, time.time() - t0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--garment", default="denim-shirt.jpg")
    ap.add_argument("--size", default="1k")
    ap.add_argument("--a", default="llama", choices=["posonly", "llama", "inproc"])
    ap.add_argument("--b", default="inproc", choices=["posonly", "llama", "inproc"])
    args = ap.parse_args()

    if args.a == args.b:
        raise SystemExit("a 和 b 是同一条档，没什么可比的")

    a_name, a_t = run(args.seed, args.garment, args.a, args.size)
    b_name, b_t = run(args.seed, args.garment, args.b, args.size)
    print(f"{args.a}: {a_name}  {a_t:.2f}s")
    print(f"{args.b}: {b_name}  {b_t:.2f}s")

    import subprocess

    r = subprocess.run([sys.executable, f"{REPO}/tools/imgdiff.py",
                        f"/home/denvor/work/ComfyUI/output/{a_name}",
                        f"/home/denvor/work/ComfyUI/output/{b_name}"],
                       capture_output=True, text=True)
    print(r.stdout)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
