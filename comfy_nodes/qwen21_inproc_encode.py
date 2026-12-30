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

import importlib
import math
import os
import sys
import types
import uuid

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


def _repo_root_candidates(here: str):
    """核心模块（`tools/llama_gate`）可能所在的包根，与 `_core_candidates` 同一套形态判断。"""
    return (here, os.path.normpath(os.path.join(here, "..")))


def _default_repo_root() -> str:
    """自动找 `tools/llama_gate` 的包根：自包含包 = 节点所在目录，仓库直跑 = 上一级。

    这是"节点拷进 ComfyUI 就完事"的关键一步：`_core_modules` 要能 `import tools.llama_gate`，
    而 ComfyUI 加载自定义节点时**不会**把节点目录放进 `sys.path`（实测：指错位置直接报
    `No module named 'tools'`）。所以包根必须自己按 `__file__` 推出来，不能靠图里填项目路径 ——
    否则换一台没有那个项目目录的机器，节点就废了。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for root in _repo_root_candidates(here):
        if os.path.isdir(os.path.join(root, "tools", "llama_gate")):
            return root
    return _repo_root_candidates(here)[0]


def _default_work_dir() -> str:
    """中转 PNG 的落点（空值时）：系统临时目录，跟项目、跟机器都对不上谁。"""
    import tempfile

    return os.path.join(tempfile.gettempdir(), "llama-cond")


# 进程内核心常驻时占的显存（实测 11.87 GB 峰值；报这个数给 ComfyUI 的账本用）。
CORE_VRAM_BYTES = 11_870_000_000


# 图里可以指定核心与库的位置。为什么必须能指定：节点装进 `custom_nodes/<名字>/` 之后，
# `__file__` 的相对路径指向的是 ComfyUI 目录，不是包的位置 —— 靠猜找不到。
# 部署包形态下路径就是包内那两个（`tools/llama_gate/bin/` 与 `tools/llama_gate/lib/`）。
_OVERRIDE: dict[str, str] = {}


def set_core_paths(core_so: str, lib_dir: str = "") -> None:
    """设定核心 .so 与库目录（节点每次执行时按图里的输入调）。

    空串 = 清掉上一次的覆盖，回到按 `__file__` 自动探测 ——
    不清的话上一次图里带的 lib_dir 会粘住，下一次留空反而还在用旧路径。
    """
    if core_so:
        _OVERRIDE["core_so"] = core_so
    else:
        _OVERRIDE.pop("core_so", None)
    if lib_dir:
        _OVERRIDE["lib"] = lib_dir
    else:
        _OVERRIDE.pop("lib", None)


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
    try:
        got = _core_modules("")[0].lib_dir()
    except Exception:  # noqa: BLE001
        return ""
    return str(got) if got is not None else ""


def inproc_available() -> bool:
    """产物在不在 —— 界面靠它决定按不按住这一档。"""
    return os.path.exists(_core_so())


def _core_modules(repo_root):
    """把核心模块请进本进程。

    `repo_root` 留空 = 按节点位置自动找（见 `_default_repo_root`）。
    加载时用一个私有包名（`_qwen_inproc_llama_gate`）而不是全局顶层 `tools`：
    别的自定义节点也可能有 `tools` 目录，走 `sys.path` 的话会互相撞名。
    """
    root = (repo_root or "").strip() or _default_repo_root()
    base = os.path.join(root, "tools", "llama_gate")
    pkg_name = "_qwen_inproc_llama_gate"
    existing = sys.modules.get(pkg_name)
    want = [base]
    if existing is None or list(getattr(existing, "__path__", [])) != want:
        for name in [n for n in sys.modules if n == pkg_name or n.startswith(pkg_name + ".")]:
            del sys.modules[name]
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = want
        pkg.__package__ = pkg_name
        sys.modules[pkg_name] = pkg
    try:
        llama_core = importlib.import_module(pkg_name + ".llama_core")
        keep_rows = importlib.import_module(pkg_name + ".keep_rows")
        prompt_build = importlib.import_module(pkg_name + ".prompt_build")
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"进程内编码模块导不进来（repo_root={root}）：{e}") from e
    return llama_core, keep_rows.kept_row_index, prompt_build.media_prompt


def _default_model_paths():
    """gguf / mmproj 的缺省来源：ComfyUI 进程自己的环境变量（启动前 export）。

    不读系统里那份服务配置（那是第 3 档常驻服务的 systemd 文件，不是本节点的安装前提），
    更不写死任何人的 home 路径（换台机就是错的）。图里填了就用图里的；
    没填才看环境变量；都没有就返回空串，由 execute 报人话要人填。
    """
    return (os.environ.get("LLAMA_GATE_GGUF", ""),
            os.environ.get("LLAMA_GATE_MMPROJ", ""))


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
    """给 ComfyUI 托管的模型对象（鸭子类型，够 ModelPatcher 那套接口用）。

    **必须经 `comfy.model_management.load_models_gpu([model])` 登记** —— 只有进了
    `current_loaded_models`，`free_memory()` 在显存紧张时才会调它的 `model_unload`/`detach`。
    没登记的话，接口写得再全也是摆设：那 11.87 GB 只有进程退出才释放。
    """

    # LoadedModel 读 `model.parent` 判断要不要挂父模型终结器；我们不是克隆出来的。
    parent = None

    def __init__(self, gguf, mmproj, n_ctx=8192, n_batch=4096, repo_root=""):
        self.gguf = gguf
        self.mmproj = mmproj
        self.n_ctx = n_ctx
        self.n_batch = n_batch
        self.repo_root = repo_root
        self.handle = None
        self.clone_base_uuid = uuid.uuid4()

    # --- ComfyUI 托管接口 ---
    def model_size(self):
        """模型**总量**（不随载放变）。ComfyUI 靠它预算显存，未载时也要报真实大小。"""
        return CORE_VRAM_BYTES

    def loaded_size(self):
        """当前占着多少 —— 载了才报大数，没载报 0，否则 ComfyUI 会以为显存被吃光。"""
        return CORE_VRAM_BYTES if self.handle is not None else 0

    @property
    def load_device(self):
        import comfy.model_management

        return comfy.model_management.get_torch_device()

    @property
    def offload_device(self):
        import torch

        return torch.device("cpu")

    @property
    def model(self):
        """LoadedModel 用 `model.model` 拿真实模型（做 weakref/日志/相等比较），指回自己。"""
        return self

    def is_dynamic(self):
        """不是动态模型：不走 ComfyUI 的按需上下 GPU。"""
        return False

    def is_clone(self, other):
        return False

    def current_loaded_device(self):
        return self.load_device if self.handle is not None else self.offload_device

    def model_patches_models(self):
        return []

    def model_dtype(self):
        return None

    def model_patches_to(self, device):
        return None

    def lowvram_patch_counter(self):
        return 0

    def loaded_ram_size(self):
        return 0

    def model_unload(self, memory_to_free=None, unpatch_weights=True):
        """放掉核心。幂等 —— ComfyUI 可能对没载的模型也调一次（清理路径）。

        返回 True = 确实是这一次放掉的（LoadedModel.model_unload 靠这个判断成没成）。
        """
        del memory_to_free, unpatch_weights
        if self.handle is None:
            return False
        try:
            llama_core = _core_modules(self.repo_root)[0]
            llama_core.core_close(self.handle)
        finally:
            self.handle = None
        return True

    def detach(self, unpatch_all=True):
        """ComfyUI 的 `free_memory()` 真正调的是这个（经 LoadedModel.model_unload）。"""
        del unpatch_all
        self.model_unload()
        return self

    def partially_load(self, device_to, extra_memory=0, force_patch_weights=False):
        """ComfyUI 的模型加载三段式走到这里：载核心，回"这次载了多少字节"。"""
        del device_to, extra_memory, force_patch_weights
        self._core_open()
        return self.loaded_size()

    def partially_unload(self, device_to, memory_to_free=0, force_patch_weights=False):
        """切不动（ggml 那一整块是一次载的）：回 0，让 LoadedModel 走整块 detach。"""
        del device_to, memory_to_free, force_patch_weights
        return 0

    # --- 编码 ---
    def _core_open(self):
        """真正把核心载进进程（只在 ComfyUI 的 load_models_gpu 路径里被调）。"""
        llama_core = _core_modules(self.repo_root)[0]

        # 图里指定了库目录就设进核心（部署包形态：库在包内 lib/，核心自己的探测指不准）
        lib = lib_dir()
        if lib:
            llama_core.set_lib_dir(lib)
        self.handle = llama_core.core_open(self.gguf, self.mmproj, self.n_ctx, self.n_batch,
                                           so_path=_core_so())

    def ensure_loaded(self):
        if self.handle is not None:
            return
        import comfy.model_management

        # 必须走它登记：进 current_loaded_models 后 free_memory() 才认得我们、才会调 detach。
        comfy.model_management.load_models_gpu([self])
        if self.handle is None:       # load_models_gpu 认为已载、没调 partially_load 的边角
            self._core_open()

    def encode(self, prompt, image_paths):
        """跑一次编码并切行，回 `(hidden[1,N,n_embd], image_slots)`。

        切行走 `keep_rows.kept_row_index`（核心只回全序列）—— 不许有第二份实现。
        """
        import json

        import numpy as np
        import torch

        self.ensure_loaded()
        llama_core, kept_row_index, _ = _core_modules(self.repo_root)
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
    """把张量落成 8 位 PNG（核心按文件路径读图；PNG 无损，比 jpg 少一层变量）。

    每次落在一个新建的唯一子目录里（并发不撞名），用完由调用方删掉那个子目录。
    """
    import tempfile

    import torch
    from PIL import Image

    os.makedirs(work_dir, exist_ok=True)
    run_dir = tempfile.mkdtemp(prefix="run-", dir=work_dir)
    paths = []
    for i, x in enumerate(images_vl):
        arr = (x[0].clamp(0, 1) * 255).round().to(torch.uint8).cpu().numpy()
        p = os.path.join(run_dir, f"inproc{i + 1}.png")
        Image.fromarray(arr, "RGB").save(p)
        paths.append(p)
    return paths, run_dir


def _cleanup_run_dir(run_dir):
    """删掉这一发的中转目录；核心已经读完了，留着只会在 /tmp 长垃圾。"""
    import shutil

    shutil.rmtree(run_dir, ignore_errors=True)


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
                            tooltip="Qwen3-VL 的 gguf 路径。空 = 读 ComfyUI 进程的环境变量"
                                    " LLAMA_GATE_GGUF（启动前 export）；都没有就报错，要人填。"),
            io.String.Input("mmproj", advanced=True, default="",
                            tooltip="mmproj 路径。空 = 读 ComfyUI 进程的环境变量 LLAMA_GATE_MMPROJ。"),
            io.String.Input("repo_root", advanced=True, default="",
                            tooltip="核心模块（tools/llama_gate）的包根；空 = 按节点位置自动找"
                                    "（自包含包 = 节点所在目录，仓库直跑 = comfy_nodes 的上一级）。"
                                    "装进 ComfyUI 后不需要填任何项目路径。"),
            io.String.Input("work_dir", advanced=True, default="",
                            tooltip="中转 PNG 落这儿（核心按文件路径读图）；"
                                    "空 = 系统临时目录下的 llama-cond。"),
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
            # 同样两条：图里没填就自动定，图里不必带任何项目路径（换机器只拷目录）
            root = (repo_root or "").strip() or _default_repo_root()
            work = (work_dir or "").strip() or _default_work_dir()
            images_vl, ref_latents, latent_wh = _resize_and_encode_pixels(images, resolution, vae)

            # 图里 gguf/mmproj 留空时看 ComfyUI 进程的环境变量；
            # 所以判断"能不能走进程内"要看回落后的值，不是图里那两个空串。
            gguf_path, mmproj_path = _default_model_paths()
            gguf_eff = (gguf or "").strip() or gguf_path
            mmproj_eff = (mmproj or "").strip() or mmproj_path
            if inproc_available() and gguf_eff and mmproj_eff:
                _, _, media_prompt = _core_modules(root)
                from comfy.text_encoders.qwen_image21 import T2I_TEMPLATE

                paths, run_dir = _images_to_pngs(images_vl, work)
                try:
                    # 句柄常驻：重载一次 1.33 秒（占 1K 编码的 24%），所以不每发放 ——
                    # 让 ComfyUI 的 free_memory() 在显存紧张时通过 model_unload 来放。
                    model = get_core_model(gguf_eff, mmproj_eff, root)
                    hidden, slots = model.encode(media_prompt(T2I_TEMPLATE, prompt, len(paths)), paths)
                finally:
                    _cleanup_run_dir(run_dir)
            elif cond_path.strip():
                hidden, slots = _load_cond_pt(cond_path)
            else:
                if not inproc_available():
                    raise RuntimeError(
                        f"进程内编码核心不在（{_core_so()}），也没填 cond_path。"
                        f"跑 tools/llama_gate/build.sh 编出来，或者填 cond_path 走外部算好的那条路。"
                    )
                missing = " / ".join(n for n, v in (("gguf", gguf_eff), ("mmproj", mmproj_eff)) if not v)
                raise RuntimeError(
                    f"{missing} 没配置：在节点上填 gguf 与 mmproj，"
                    f"或在启动 ComfyUI 前设置环境变量 LLAMA_GATE_GGUF / LLAMA_GATE_MMPROJ。"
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
