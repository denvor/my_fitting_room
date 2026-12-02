"""进程内编码节点 —— 第四个来源（llama.cpp 出编码，**不经过常驻服务**）。

与第 3 档（`qwen21_precomp_cond.py`）的差别只有进程边界：编码核心
（`tools/llama_gate/bin/llama-gate-core.so`）载在 ComfyUI 自己的进程里，
模型由 ComfyUI 按它的三段式管（建对象 / `load_models_gpu` / `model_unload`）。
省掉的是 socket、systemd、`gate_client.py` 那一串；**编码本身的开销几乎没变**
（实测 5.63 秒 vs 服务 5.57 秒，差 60 毫秒 —— 那 60 毫秒就是跨进程传图）。

与第 3 档**完全共用**的东西：同一份 llama.cpp、同样那 3 行补丁、
同一套切行（`tools/llama_gate/keep_rows.py`）、同一套 resize 与 reference_latents。
所以两档出的图必须一致 —— 不一致就说明哪份实现漂了。

**cfg 必须等于 1.0**（negative 直接复用 positive），与 fork 节点、第 3 档同一个前提。

产物不在时降级到 `cond_path` 那条路（读外部算好的 .pt），不是崩 ——
换机器没编译、产物被挪走时，用户还能出图，只是用回老办法。

关于 import：torch / comfy_* / comfy_api 全在函数里 import。这个文件只在 ComfyUI 进程里加载，
而项目自己的 `.venv` 没有 torch —— 顶层 import 会让 pytest 导不进来，
于是"托管接口""降级判断"这类不依赖 GPU 的逻辑根本没法测（这个坑今天踩过）。
"""

import math
import os
import sys

def _core_candidates(here: str):
    """核心 .so 与库目录的可能位置，按部署形态排。

    两种形态（实测过）：
      · **自包含包**：节点在 `custom_nodes/qwen_inproc/`，核心与库就在它**同级**
        的 `tools/llama_gate/{bin,lib}/` —— 拷一个目录到另一台机就能用。
      · **仓库直跑**：节点在 `<repo>/comfy_nodes/`，核心在 `<repo>/tools/llama_gate/bin/`。
    """
    return (
        # 自包含包：__init__.py 就在包根
        (os.path.join(here, "tools", "llama_gate", "bin", "llama-gate-core.so"),
         os.path.join(here, "tools", "llama_gate", "lib")),
        # 仓库直跑：节点在 comfy_nodes/ 下，包在仓库根
        (os.path.join(here, "..", "tools", "llama_gate", "bin", "llama-gate-core.so"),
         os.path.join(here, "..", "tools", "llama_gate", "lib")),
    )


def _find_core_so():
    here = os.path.dirname(os.path.abspath(__file__))
    for core, _ in _core_candidates(here):
        core = os.path.normpath(core)
        # 先折叠 `..` 再判断：不折叠时 `os.path.exists` 会逐段解析，
        # 中间那一段不存在（如 comfy_nodes/..）就断链判 False（实测踩到）
        if os.path.exists(core):
            return core
    # 都不在：回第一条（自包含形态），让报错里指的是"该有却没有"的那个位置
    return os.path.normpath(_core_candidates(here)[0][0])


def _find_lib_dir() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    for _, lib in _core_candidates(here):
        lib = os.path.normpath(lib)      # 同 _find_core_so：先折叠再判断
        if os.path.isdir(lib):
            return lib
    return os.path.normpath(_core_candidates(here)[0][1])


# 进程内核心常驻时占的显存（实测 11.87 GB 峰值；报这个数给 ComfyUI 的账本用）。
CORE_VRAM_BYTES = 11_870_000_000


# 图里可以指定核心与库的位置。为什么必须能指定：节点装进 `custom_nodes/<名字>/` 之后，
# `__file__` 的相对路径指向的是 ComfyUI 目录，不是包的位置 —— 靠猜找不到。
# 部署包形态下路径就是包内那两个（`tools/llama_gate/bin/` 与 `tools/llama_gate/lib/`）。
_OVERRIDE: dict[str, str] = {}


def set_core_paths(core_so: str, lib_dir: str = "") -> None:
    """设定核心 .so 与库目录（节点每次执行时按图里的输入调）。"""
    _OVERRIDE["core_so"] = core_so
    if lib_dir:
        _OVERRIDE["lib"] = lib_dir


def reset_core_paths() -> None:
    _OVERRIDE.clear()


def _core_so():
    """核心 .so 在哪：图里指定 > 按 `__file__` 猜。"""
    if _OVERRIDE.get("core_so"):
        return _OVERRIDE["core_so"]
    return _find_core_so()


def lib_dir() -> str:
    """库目录：图里指定 > 按节点位置探（自包含包形态）> 核心模块自己探。"""
    if _OVERRIDE.get("lib"):
        return _OVERRIDE["lib"]
    d = _find_lib_dir()
    if os.path.isdir(d):
        return d
    from tools.llama_gate import llama_core

    got = llama_core.lib_dir()
    return str(got) if got is not None else ""


def inproc_available() -> bool:
    """产物在不在 —— 界面靠它决定按不按住这一档。"""
    return os.path.exists(_core_so())


def _core_modules(repo_root):
    """把 repo 里的核心模块请进本进程（与第 3 档同一个手法）。"""
    if repo_root not in sys.path:
        sys.path.append(repo_root)
    try:
        from tools.llama_gate import llama_core
        from tools.llama_gate.keep_rows import kept_row_index
        from tools.llama_gate.prompt_build import media_prompt
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"进程内编码模块导不进来（repo_root={repo_root}）：{e}") from e
    return llama_core, kept_row_index, media_prompt


_ENV_FILE = "/etc/llama-gate.env"
# 换机器时 /etc/llama-gate.env 不在的兜底（与服务版 llama-gate.env 里那份同一个值）。
_FALLBACK_GGUF = "/home/denvor/work/models/unsloth/Qwen3-VL-8B-Instruct-1M-UD-Q8_K_XL.gguf"
_FALLBACK_MMPROJ = "/home/denvor/work/models/unsloth/mmproj-Qwen3-VL-8B-BF16.gguf"


def _read_env_file(path=None):
    """读 systemd 那份 EnvironmentFile（`KEY=value` 逐行）。

    ComfyUI 进程里**没有** LLAMA_GATE_* —— 那是 systemd 给 llama-gate 服务设的。
    节点与服务必须是同一个模型来源，否则"图上填的路径"和"实际载的"对不上。
    """
    if path is None:
        path = _ENV_FILE
    out = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return out


def _default_model_paths():
    """gguf / mmproj：环境变量 > /etc/llama-gate.env > 硬路径兜底。"""
    env = _read_env_file()
    return (os.environ.get("LLAMA_GATE_GGUF") or env.get("LLAMA_GATE_GGUF") or _FALLBACK_GGUF,
            os.environ.get("LLAMA_GATE_MMPROJ") or env.get("LLAMA_GATE_MMPROJ") or _FALLBACK_MMPROJ)


# --- 进程内常驻句柄 ---
#
# 编码完**不**立刻放：重载一次要 1.33 秒，占 1K 编码（5.6 秒）的 24% —— 那是常驻服务存在的理由。
# 句柄挂在这儿，让 ComfyUI 的 `free_memory()` 在显存紧张时调 `model_unload` 来放
# （实测 torch 的 mem_get_info 看得见 ggml 的占用，所以账本对得上，§30.3）。
_CORE_CACHE: dict = {}


def _get_core_model_uncached(gguf: str, mmproj: str, repo_root: str = "") -> "InprocCoreModel":
    return InprocCoreModel(gguf, mmproj, repo_root=repo_root)


def get_core_model(gguf: str, mmproj: str, repo_root: str = "") -> "InprocCoreModel":
    """取进程内那一份核心模型（同路径复用，换路径换新的）。"""
    key = (gguf, mmproj, repo_root)
    m = _CORE_CACHE.get(key)
    if m is None or m.handle is None:
        # 句柄被 free_memory 放掉过（handle is None）就重新载 —— 与首次路径同一套
        m = _get_core_model_uncached(gguf, mmproj, repo_root)
        _CORE_CACHE[key] = m
    return m


def release_core_model() -> None:
    """整体放掉（换模型、清理时用）。平时不用调 —— ComfyUI 会通过 model_unload 管。"""
    for m in _CORE_CACHE.values():
        m.model_unload()
    _CORE_CACHE.clear()


def _load_cond_pt(cond_path):
    """降级路径：读外部算好的 .pt，回 `(hidden, image_slots)`。与第 3 档同一条路。"""
    import torch

    blob = torch.load(cond_path, map_location="cpu", weights_only=False)
    return blob["hidden"], blob["image_slots"]


class InprocCoreModel:
    """给 ComfyUI 托管的模型对象 —— 照 `comfy_extras/nodes_lt_upsampler.py` 那个模板。

    ComfyUI 的 `free_memory()` 靠 `model_size` / `loaded_size` / `model_unload` 决定挤谁。
    少了 `model_unload`，那 11.87 GB 在 ComfyUI 里永远占着 —— 显存紧张时没人能把它挤下去。
    `loaded_size()` 报**真实占用**（载了才报大数），没载时报 0，
    否则 ComfyUI 会以为显存被吃光而拒绝加载别的模型。
    """

    def __init__(self, gguf, mmproj, n_ctx=8192, n_batch=4096, repo_root=""):
        self.gguf = gguf
        self.mmproj = mmproj
        self.n_ctx = n_ctx
        self.n_batch = n_batch
        self.repo_root = repo_root
        self.handle = None

    # --- ComfyUI 托管接口 ---
    def model_size(self):
        return CORE_VRAM_BYTES if self.handle is not None else 0

    def loaded_size(self):
        return CORE_VRAM_BYTES if self.handle is not None else 0

    def is_dynamic(self):
        """不是动态模型：不走 ComfyUI 的按需上下 GPU，我们自己管载放。"""
        return False

    def model_unload(self, memory_to_free=None, unpatch_weights=True):
        """放掉核心。幂等 —— ComfyUI 可能对没载的模型也调一次（清理路径）。"""
        del memory_to_free, unpatch_weights
        if self.handle is None:
            return False
        try:
            from tools.llama_gate import llama_core

            llama_core.core_close(self.handle)
        finally:
            self.handle = None
        return True

    def load_device(self):
        import comfy.model_management

        return comfy.model_management.get_torch_device()

    # --- 编码 ---
    def ensure_loaded(self):
        if self.handle is not None:
            return
        from tools.llama_gate import llama_core

        # 图里指定了库目录就设进核心（部署包形态：库在包内 lib/，核心自己的探测指不准）
        lib = lib_dir()
        if lib:
            llama_core.set_lib_dir(lib)
        self.handle = llama_core.core_open(self.gguf, self.mmproj, self.n_ctx, self.n_batch,
                                           so_path=_core_so())

    def encode(self, prompt, image_paths):
        """跑一次编码并切行，回 `(hidden[1,N,n_embd], image_slots)`。

        切行走 `keep_rows.kept_row_index`（核心只回全序列）—— 不许有第二份实现。
        """
        import json

        import numpy as np
        import torch

        self.ensure_loaded()
        from tools.llama_gate import llama_core

        _, kept_row_index, _ = _core_modules(self.repo_root)
        out = llama_core.core_encode(self.handle, prompt, image_paths, self.n_ctx, self.n_batch)
        meta = json.loads(out["meta_json"])
        idx, slots = kept_row_index(meta["chunks"])
        if len(idx) == meta["total_rows"]:
            raise ValueError(f"一行都没丢掉（{meta['total_rows']} 行全留）—— 分段或标记算错了，"
                             f"别把这条序列喂给 DiT")
        # ctypes 数组是**定长**的（n_ctx × n_embd），核心只填了前 total_rows×n_embd 个。
        # 直接 reshape 整块缓冲会炸（33554432 → 2865×4096），必须先切到实际行数。
        rows, n_embd = meta["total_rows"], meta["n_embd"]
        flat = np.frombuffer(out["flat"], dtype=np.float32)[: rows * n_embd]
        hidden = torch.from_numpy(flat.reshape(rows, n_embd)[idx].copy())
        return hidden.unsqueeze(0), list(slots)


def _resize_and_encode_pixels(images, resolution, vae):
    """参考图的 resize + VAE 编码 —— 与 qwen21_posonly_encode.py:75-99 逐字相同。

    单独抽出来是为了能测（要 torch，所以测试里跳过）；留在节点里会让整个文件不可测。
    """
    import comfy.utils

    ref_latents = []
    images_vl = []
    latent_w = latent_h = resolution or 1024
    images = images or {}
    for name in sorted(images, key=lambda n: int(n.rsplit("_", 1)[-1])):
        image = images[name]
        if image is None:
            continue
        samples = image[:1].movedim(-1, 1)
        if resolution > 0:
            ratio = samples.shape[3] / samples.shape[2]
            width = round(math.sqrt(resolution * resolution * ratio) / 32) * 32
            height = round(math.sqrt(resolution * resolution / ratio) / 32) * 32
        else:
            width, height = round(samples.shape[3] / 32) * 32, round(samples.shape[2] / 32) * 32
        width, height = max(32, width), max(32, height)
        if (width, height) == (samples.shape[3], samples.shape[2]):
            s = image[:1]
        else:
            s = comfy.utils.common_upscale(samples, width, height, "lanczos", "disabled").movedim(1, -1)
        if not ref_latents:
            latent_w, latent_h = width, height
        rgb = s[:, :, :, :3]
        if s.shape[-1] > 3:
            # 视觉塔看的是"alpha 叠在白底上"，VAE 保留四通道（fork 节点同款）
            rgb = rgb * s[:, :, :, 3:] + (1.0 - s[:, :, :, 3:])
        images_vl.append(rgb)
        if vae is not None:
            ref_latents.append(vae.encode(s))
    return images_vl, ref_latents, (latent_w, latent_h)


def _images_to_pngs(images_vl, work_dir):
    """把张量落成 8 位 PNG（核心按文件路径读图；PNG 无损，比 jpg 少一层变量）。"""
    import numpy as np
    import torch
    from PIL import Image

    os.makedirs(work_dir, exist_ok=True)
    paths = []
    for i, x in enumerate(images_vl):
        arr = (x[0].clamp(0, 1) * 255).round().to(torch.uint8).cpu().numpy()
        p = os.path.join(work_dir, f"inproc{i + 1}.png")
        Image.fromarray(arr, "RGB").save(p)
        paths.append(p)
    return paths


def _build_conditioning(hidden, slots, cond_dtype, ref_latents, latent_wh):
    """组装 ComfyUI 的 CONDITIONING + 空 LATENT。"""
    import torch

    import comfy.model_management
    import node_helpers

    hidden = hidden.to(getattr(torch, cond_dtype))
    extra = {"pooled_output": None, "image_slots": list(slots)}
    positive = [[hidden, extra]]
    if len(ref_latents) > 0:
        positive = node_helpers.conditioning_set_values(
            positive, {"reference_latents": ref_latents}, append=True)
    latent_w, latent_h = latent_wh
    latent = torch.zeros([1, 64, latent_h // 16, latent_w // 16],
                         device=comfy.model_management.intermediate_device())
    return positive, {"samples": latent}


def _schema():
    from comfy_api.latest import io

    return io.Schema(
        node_id="TextEncodeQwenImage21Inproc",
        display_name="Text Encode Qwen Image 2.1 (in-process llama.cpp)",
        category="model/conditioning/qwen image",
        is_experimental=True,
        inputs=[
            io.String.Input("gguf", advanced=True, default="",
                            tooltip="Qwen3-VL 的 gguf 路径；空 = 读环境变量 LLAMA_GATE_GGUF。"),
            io.String.Input("mmproj", advanced=True, default="",
                            tooltip="mmproj 路径；空 = 读环境变量 LLAMA_GATE_MMPROJ。"),
            io.String.Input("repo_root", advanced=True, default="/home/denvor/work/qwen-image",
                            tooltip="核心模块的出处，换机器改这一处。"),
            io.String.Input("work_dir", advanced=True, default="/tmp/llama-cond",
                            tooltip="中转 PNG 落这儿（核心按文件路径读图）。"),
            io.String.Input("cond_path", advanced=True, default="",
                            tooltip="降级用：产物不在时改读这个外部算好的 .pt。"),
            io.String.Input("prompt", multiline=True, dynamic_prompts=True,
                            tooltip="送去编码的那句原文；也是缓存键，换一句就得重跑。"),
            io.String.Input("negative_prompt", multiline=True, dynamic_prompts=True,
                            tooltip="本节点不编码它，只为与 fork 节点同形而保留（cfg 必须 1.0）。"),
            io.Vae.Input("vae", optional=True),
            io.String.Input("core_so", advanced=True, default="",
                            tooltip="核心 .so 的路径；空 = 按节点位置猜（本机仓库里那样）。"
                                    "部署包装在 custom_nodes/<名字>/ 下时填包内那个。"),
            io.String.Input("lib_dir", advanced=True, default="",
                            tooltip="llama.cpp 六个库所在的目录；空 = 自动探测。部署包填包内 lib/。"),
            io.Int.Input("resolution", default=0, min=0, max=4096, step=32,
                         tooltip="与 TextEncodeQwenImage21PosOnly 同一个意思：参考图按 32 取整缩到这个像素预算，0 = 各自原尺寸。"),
            io.Combo.Input("cond_dtype", options=["float32", "bfloat16"], default="float32", advanced=True),
            io.Autogrow.Input(
                "images",
                template=io.Autogrow.TemplateNames(
                    io.Image.Input("image"),
                    names=[f"image_{i}" for i in range(1, 17)],
                    min=0,
                ),
                tooltip="与 fork 节点同一份：文本编码器与 VAE 用同一个缩放，好让每个 vision slot 盖住 2x2 latent。",
            ),
        ],
        outputs=[
            io.Conditioning.Output(display_name="positive"),
            io.Conditioning.Output(display_name="negative (= positive, cfg must be 1)"),
            io.Latent.Output(display_name="latent"),
        ],
    )


def _node_class():
    """节点类在函数里定义 —— 只为让 pytest 能不加载 comfy_api 就测上面的纯逻辑。"""
    from comfy_api.latest import io

    class TextEncodeQwenImage21Inproc(io.ComfyNode):
        @classmethod
        def define_schema(cls):
            return _schema()

        @classmethod
        def execute(cls, gguf, mmproj, repo_root, work_dir, cond_path, prompt, negative_prompt,
                    core_so="", lib_dir="", vae=None, resolution=0, cond_dtype="float32",
                    images: io.Autogrow.Type = None) -> io.NodeOutput:
            del negative_prompt  # cfg=1 时负向本来就不进采样器
            # 图里指定了核心/库就用它（部署包形态）；没指定则回自动探测（本机仓库形态）
            set_core_paths(core_so.strip(), lib_dir.strip())
            images_vl, ref_latents, latent_wh = _resize_and_encode_pixels(images, resolution, vae)

            used = "inproc"
            # gguf/mmproj 留空时从 /etc/llama-gate.env 回落（ComfyUI 进程里没有 LLAMA_GATE_*），
            # 所以判断"能不能走进程内"要看回落后的值，不是图里那两个空串。
            gguf_path, mmproj_path = _default_model_paths()
            if inproc_available() and (gguf or gguf_path):
                _, _, media_prompt = _core_modules(repo_root)
                from comfy.text_encoders.qwen_image21 import T2I_TEMPLATE

                paths = _images_to_pngs(images_vl, work_dir)
                # 句柄常驻：重载一次 1.33 秒（占 1K 编码的 24%），所以不每发放 ——
                # 让 ComfyUI 的 free_memory() 在显存紧张时通过 model_unload 来放。
                model = get_core_model(gguf or gguf_path, mmproj or mmproj_path, repo_root)
                hidden, slots = model.encode(media_prompt(T2I_TEMPLATE, prompt, len(paths)), paths)
            elif cond_path.strip():
                used = "cond_path"
                hidden, slots = _load_cond_pt(cond_path)
            else:
                raise RuntimeError(
                    f"进程内编码核心不在（{_core_so()}），也没填 cond_path。"
                    f"跑 tools/llama_gate/build.sh 编出来，或者填 cond_path 走外部算好的那条路。"
                )

            positive, latent = _build_conditioning(hidden, slots, cond_dtype, ref_latents, latent_wh)
            return io.NodeOutput(positive, positive, latent)

    return TextEncodeQwenImage21Inproc


def _extension_class():
    from comfy_api.latest import ComfyExtension

    class Qwen21InprocExtension(ComfyExtension):
        async def get_node_list(self):
            return [_node_class()]

    return Qwen21InprocExtension


async def comfy_entrypoint():
    return _extension_class()()
