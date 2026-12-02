"""两张出图的分级对比 —— 报"差多少"要说清是哪一级，别只丢个百分比吓人。

为什么分级：扩散出图"54% 像素不同"这种数永远吓人，但同 seed 换后端也能有 49~52%
（§12），跨机器 56.7%（§10），而人眼判定"基本没变化"。所以这里一次报四样：

  · 差异像素占比（>0、>2、>16 三档）—— 单看"有差异"没意义，量级才说明问题
  · 平均每像素差（0~255）与单像素最大差
  · PSNR（越高越像；38 那个数是 §23 判"可以接受"的那对）
  · 三通道均值（差得多时先怀疑偏色/坏图）

用法：
    python tools/imgdiff.py a.png b.png
    python tools/imgdiff.py a.png b.png --mask mask.png   # 只比掩膜里那塊（构图对比）

退出码 0 = 完全一致，1 = 有差异（哪怕一个像素）。**判"逐位相同"要按解码像素判**，
不比文件 sha —— ComfyUI 会在 PNG 的 tEXt 里嵌图 JSON（文件名、节点输入），
文件 sha 不同但像素相同是常态（§25.3 踩过）。
"""

import argparse
import sys

import numpy as np
from PIL import Image


def load_rgb(path: str) -> np.ndarray:
    """读成 RGB 的 uint8 数组。RGBA 按"alpha 叠白底"展开 —— 两边都要同一套展开，
    否则一张带 alpha 一张没有会凭空多出一片差异。"""
    im = Image.open(path)
    arr = np.asarray(im.convert("RGBA"), dtype=np.uint8)
    if arr.shape[-1] == 4:
        a = arr[:, :, 3:4].astype(np.float32) / 255.0
        rgb = arr[:, :, :3].astype(np.float32) * a + 255.0 * (1.0 - a)
        return np.clip(rgb, 0, 255).astype(np.uint8)
    return np.asarray(im.convert("RGB"), dtype=np.uint8)


def compare(a_path: str, b_path: str, mask_path: str | None = None) -> int:
    a = load_rgb(a_path)
    b = load_rgb(b_path)
    if a.shape != b.shape:
        print(f"尺寸不同：{a.shape} vs {b.shape} —— 这不是同一张图的比较，先对齐再说")
        return 2

    diff = np.abs(a.astype(np.int16) - b.astype(np.int64).clip(0, 255).astype(np.int16))
    d = diff.astype(np.float32)
    per_pixel = d.mean(axis=2)          # 每像素三通道平均差

    mask = None
    if mask_path:
        m = np.asarray(Image.open(mask_path).convert("L"), dtype=np.uint8)
        if m.shape != a.shape[:2]:
            print(f"掩膜尺寸 {m.shape} 与图 {a.shape[:2]} 不符")
            return 2
        mask = m > 127
        per_pixel = per_pixel[mask]
        d = d[mask]

    n = per_pixel.size
    if n == 0:
        print("比较区域是空的（掩膜全黑？）")
        return 2

    identical = int((per_pixel < 0.5).sum())
    print(f"尺寸：{a.shape[1]}×{a.shape[0]}   比较像素：{n}")
    print(f"逐位相同：{n - identical} / {n} 不同（{(n - identical) / n * 100:.3f}%）")
    for th in (2, 16):
        k = int((per_pixel > th).sum())
        print(f"  差 > {th:>2}：{k:>8} 像素（{k / n * 100:.3f}%）")
    print(f"平均每像素差：{per_pixel.mean():.4f}   单像素最大：{d.max():.0f}")
    mse = float((per_pixel ** 2).mean())
    psnr = 99.0 if mse < 1e-12 else float(10 * np.log10(255.0 ** 2 / mse))
    print(f"PSNR：{psnr:.2f} dB（38 左右是 §23 那对可以接受的量化；越高越像）")
    print(f"三通道均值：A {a.reshape(-1, 3).mean(axis=0).round(2)}  "
          f"B {b.reshape(-1, 3).mean(axis=0).round(2)}")
    return 0 if identical == n else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="两张出图的分级对比")
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--mask", help="只比掩膜里那块（白=比，黑=不比）")
    a = ap.parse_args()
    return compare(a.a, a.b, a.mask)


if __name__ == "__main__":
    sys.exit(main())
