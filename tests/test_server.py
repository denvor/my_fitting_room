import contextlib
import json
import socket
import threading
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from tryon.comfy_api import CheckResult, ComfyUnavailable
from tryon.image_prep import OUT_MAX_AREA
from tryon.qwen_api import ApiError, Generation, ResultFetchFailed, ResultMissing
from tryon.quota import Quota, QuotaUnavailable
from tryon.records import RECORD_ID_RE, new_record_id
from tryon.server import STATIC_DIR, create_app
from tryon.prefs import Prefs
from tryon.settings import Settings

SETTINGS = Settings(endpoint="https://example.test/generation", api_key="test-key", model="qwen-image-3.0-pro")


def img_bytes(width: int, height: int, color, fmt: str = "JPEG") -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format=fmt)
    return buf.getvalue()


PERSON = img_bytes(896, 1152, (10, 20, 30))
GARMENT = img_bytes(896, 1152, (200, 210, 220))
RESULT_PNG = img_bytes(896, 1152, (250, 120, 40), fmt="PNG")

USAGE = {
    "output_width": 896,
    "output_height": 1152,
    "input_image_count": 2,
    "input_image_type": "qima_input_1k",
    "output_image_count": 1,
    "output_image_type": "qima_output_1k",
}


def ok_generation(settings, person, refs, prompt, timeout=300) -> Generation:
    return Generation(
        image=RESULT_PNG, width=896, height=1152, usage=USAGE, request_id="r-1", rewrite_status="success"
    )


def fake_quota() -> Quota:
    return Quota(total=25500, used=10756.767, times_1k=254, remaining_days=13)


def fields(person=PERSON, garment=GARMENT, garment2=None, mode=None):
    data = {}
    if person is not None:
        data["person"] = (BytesIO(person), "p.jpg")
    if garment is not None:
        data["garment"] = (BytesIO(garment), "g.jpg")
    if garment2 is not None:
        data["garment2"] = (BytesIO(garment2), "g2.jpg")
    if mode is not None:
        data["mode"] = (None, mode)
    return data


COMFY_URL = "http://127.0.0.1:8188"


def llama_settings(root, *, sock: str = "", remote: bool = False) -> Settings:
    """把第 3 档的两条部署路径指到 tmp：不让测试结果跟着开发者自己装没装服务变。

    `sock` 是取数服务的 socket 路径（空 = 用默认的 /run/llama-gate/gate.sock）。
    remote=True 表示"ComfyUI 在远端"——服务在那一台，应用连的是自己的机器，连不到。
    """
    from dataclasses import replace

    return replace(Settings(endpoint="https://example.test/generation", api_key="k", model="m"),
                   llama_repo_root=str(root), llama_work_dir=str(root / "gate-work"),
                   llama_gate_sock=sock, llama_remote=remote)


@contextlib.contextmanager
def gate_socket(root):
    """起一个真的 Unix socket 当"服务在"——llama_ready 探测的就是"能不能连上"，不是文件在不在。"""
    path = Path(root) / "gate.sock"
    path.parent.mkdir(parents=True, exist_ok=True)
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(str(path))
    srv.listen(1)
    try:
        yield str(path)
    finally:
        srv.close()


def ok_comfy_generation(comfy_url, person, refs, prompt, timeout=300, size="1k", **_ignored) -> Generation:
    return Generation(
        image=RESULT_PNG, width=896, height=1152,
        usage={"input_image_count": 1 + len(refs), "resolution": 0},
        request_id="pid-9", rewrite_status="", source="comfyui",
    )


def boom_comfy(comfy_url, person, refs, prompt, timeout=300, size="1k", **_ignored):
    """没注入本地 fn 时不许静默走通，逼测试自己说清用的是哪条来源。"""
    raise ComfyUnavailable(comfy_url, "测试没有注入 comfy_generate_fn")


def write_prefs(root, source="comfyui", comfy_url=COMFY_URL, size=None):
    data = {"source": source, "comfy_url": comfy_url}
    if size:
        data["size"] = size
    (root.parent / "settings.json").write_text(json.dumps(data), encoding="utf-8")


class Counter:
    """包装任一 fn，记下被调了几次（两条来源签名不同，所以用 *args）。"""

    def __init__(self, fn):
        self.fn, self.calls = fn, 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        return self.fn(*args, **kwargs)


def ok_check(comfy_url, source="comfyui") -> CheckResult:
    return CheckResult(True, ())


@pytest.fixture
def make(tmp_path):
    def _make(generate_fn=ok_generation, quota_fn=fake_quota, comfy_fn=None, check_fn=None, saved_prefs="api",
              size=None, settings=None):
        root = tmp_path / "records"
        # 默认来源现在是不花钱的那条，所以走 API 的用例要显式存过 api；
        # saved_prefs=None 才是"从没存过"的初始状态
        if saved_prefs:
            write_prefs(root, source=saved_prefs, size=size)
        app = create_app(
            settings or SETTINGS, generate_fn=generate_fn, root=root, quota_fn=quota_fn,
            comfy_generate_fn=comfy_fn or boom_comfy, comfy_check_fn=check_fn or ok_check,
            prefs_file=root.parent / "settings.json",
        )
        app.testing = True
        return app.test_client(), root

    return _make


@pytest.fixture
def client(make):
    c, _root = make()
    return c


def test_tryon_happy_path_writes_record(make):
    client, root = make()
    r = client.post("/api/tryon", data=fields())
    body = r.get_json()

    assert r.status_code == 200 and body["ok"] is True
    assert body["record"]["files"]["result"].startswith("files/")
    assert body["elapsed_s"] >= 0
    assert RECORD_ID_RE.fullmatch(body["record"]["id"])

    saved = json.loads((root / body["record"]["id"] / "meta.json").read_text(encoding="utf-8"))
    assert saved["request_id"] == "r-1"
    # 记的是真正落盘那张的尺寸：默认 1K，跟人相自身一致
    dw, dh = (int(x) for x in saved["size"].split("*"))
    assert saved["band"] == "1k" and dw % 8 == 0 and dh % 8 == 0 and dw * dh <= OUT_MAX_AREA
    assert "图像1" in saved["prompt"]
    assert (root / body["record"]["id"] / "result.png").read_bytes() == RESULT_PNG


def test_record_size_is_what_the_api_returned_not_what_we_asked(make):
    """2026-10-31 实测：请求 size=496*616，接口回传 output_width/height = 896×1152。

    它往下不出小图，所以记录里写"我们请求的那个数"会有时候是假的 —— 一律以回传为准。
    """
    client, root = make(size="2k")
    body = client.post("/api/tryon", data=fields()).get_json()

    saved = json.loads((root / body["record"]["id"] / "meta.json").read_text(encoding="utf-8"))
    assert saved["band"] == "2k", "档位仍然是我们请求的那一档，这个字段不该跟着变"
    assert saved["size"] == "896*1152", "记的必须是接口/ComfyUI 真回的那张，不是我们想要的那张"
    assert body["record"]["meta"]["size"] == saved["size"]


def test_tryon_bad_image_reports_stage_image_not_500(client):
    r = client.post("/api/tryon", data=fields(person=b"junk"))
    assert r.status_code == 400 and r.get_json()["stage"] == "image"
    assert "JPG/PNG" in r.get_json()["message"]


def test_tryon_missing_file_reports_image_stage(client):
    r = client.post("/api/tryon", data=fields(garment=None))
    assert r.status_code == 400 and r.get_json()["stage"] == "image"


def test_tryon_oversized_body_returns_json_not_html(make):
    client, _root = make()
    r = client.post("/api/tryon", data=fields(person=b"0" * (26 * 1024 * 1024)))
    assert r.status_code in (400, 413) and r.get_json()["stage"] == "image"


def test_busy_second_request_is_409(make):
    entered, release = threading.Event(), threading.Event()

    def slow_generate(settings, person, refs, prompt, timeout=300):
        entered.set()
        release.wait(timeout=5)
        return ok_generation(settings, person, refs, prompt)

    client, _root = make(generate_fn=slow_generate)
    results = []
    first = threading.Thread(target=lambda: results.append(client.post("/api/tryon", data=fields())))
    first.start()
    assert entered.wait(timeout=5)

    second = client.post("/api/tryon", data=fields())
    assert second.status_code == 409 and second.get_json()["stage"] == "busy"

    release.set()
    first.join(timeout=5)
    assert results[0].status_code == 200


def test_lock_released_after_failure(make):
    def boom(settings, person, refs, prompt, timeout=300):
        raise ApiError(code="Throttling", message="限流", request_id="r-8")

    client, _root = make(generate_fn=boom)
    assert client.post("/api/tryon", data=fields()).status_code == 502
    # 上一次失败后锁必须还回来，否则第三次请求会被当成"还在跑"
    assert client.post("/api/tryon", data=fields()).status_code == 502


def test_api_error_passes_through_code_and_request_id(make):
    def fail(settings, person, refs, prompt, timeout=300):
        raise ApiError(code="InvalidParameter", message="参数不对", request_id="r-9")

    client, root = make(generate_fn=fail)
    r = client.post("/api/tryon", data=fields())
    body = r.get_json()

    assert r.status_code == 502
    assert body["stage"] == "api" and body["code"] == "InvalidParameter" and body["request_id"] == "r-9"
    assert body["message"] == "参数不对"
    assert (list(root.iterdir()) if root.exists() else []) == []  # 失败的生成不进图库


def test_missing_result_image_reports_api_stage(make):
    def no_image(settings, person, refs, prompt, timeout=300):
        raise ResultMissing(request_id="r-10")

    client, _root = make(generate_fn=no_image)
    r = client.post("/api/tryon", data=fields())
    assert r.status_code == 502 and r.get_json()["stage"] == "api"


def test_result_fetch_failure_reports_url(make):
    def fetch_failed(settings, person, refs, prompt, timeout=300):
        raise ResultFetchFailed(url="https://oss.test/a.png", reason="连接被重置")

    client, _root = make(generate_fn=fetch_failed)
    r = client.post("/api/tryon", data=fields())
    body = r.get_json()

    assert r.status_code == 502 and body["stage"] == "result"
    assert body["result_url"] == "https://oss.test/a.png"
    assert "已经花掉一次生成额度" in body["message"]


def test_unexpected_error_is_reported_not_raised(make):
    def crash(settings, person, refs, prompt, timeout=300):
        raise OSError("网卡掉了")

    client, _root = make(generate_fn=crash)
    r = client.post("/api/tryon", data=fields())
    assert r.status_code == 502 and "网卡掉了" in r.get_json()["message"]


def test_records_list_and_delete(make):
    client, root = make()
    rid = client.post("/api/tryon", data=fields()).get_json()["record"]["id"]

    listed = client.get("/api/records").get_json()
    assert [r["id"] for r in listed["records"]] == [rid]
    assert listed["records"][0]["files"]["thumb"] == f"files/{rid}/thumb.jpg"

    assert client.delete(f"/api/records/{rid}").status_code == 200
    assert client.get("/api/records").get_json()["records"] == []
    assert not (root / rid).exists()


def test_delete_unknown_record_is_404(make):
    client, _root = make()
    assert client.delete(f"/api/records/{new_record_id()}").status_code == 404


def test_files_route_serves_record_image(make):
    client, _root = make()
    rid = client.post("/api/tryon", data=fields()).get_json()["record"]["id"]
    r = client.get(f"/files/{rid}/result.png")
    assert r.status_code == 200 and r.data == RESULT_PNG


def test_files_route_rejects_unknown_name(make):
    client, _root = make()
    rid = client.post("/api/tryon", data=fields()).get_json()["record"]["id"]
    assert client.get(f"/files/{rid}/meta.json").status_code in (400, 404)


def test_files_route_rejects_traversal(make):
    client, _root = make()
    assert client.get("/files/..%2f..%2f.env/person.jpg").status_code in (400, 404)
    assert client.get("/files/not-an-id/person.jpg").status_code in (400, 404)


def test_index_page_is_served(client):
    r = client.get("/")
    assert r.status_code == 200
    page = r.get_json() if r.is_json else r.get_data(as_text=True)
    assert "你的照片" in page and "衣服照片" in page
    assert "<script" in page and "static/app.js" in page


def test_static_assets_are_served(client):
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200


def test_files_route_works_with_relative_root(tmp_path, monkeypatch):
    """线上 root 是相对路径 data/records，不先转绝对路径会拼到 Flask 的 root_path（tryon/ 包目录）上。"""
    monkeypatch.chdir(tmp_path)
    # 这个用例只关心相对 root。默认来源是 comfyui，所以既要把偏好钉成 api，
    # 也要注入一个"敢走本地就当场报错"的 comfy fn —— 否则它会连上开发者的真 ComfyUI
    (tmp_path / "settings.json").write_text(
        json.dumps({"source": "api", "comfy_url": COMFY_URL}), encoding="utf-8"
    )
    app = create_app(
        SETTINGS, generate_fn=ok_generation, root="records", comfy_generate_fn=boom_comfy
    )
    app.testing = True
    client = app.test_client()
    rid = client.post("/api/tryon", data=fields()).get_json()["record"]["id"]
    assert (tmp_path / "records" / rid / "result.png").is_file()
    assert client.get(f"/files/{rid}/result.png").status_code == 200


def test_record_save_failure_degrades_to_readable_error(make, tmp_path, monkeypatch):
    """图已经生成（额度已花），落盘失败时不能吐 500 HTML：前端会把"连不上本机服务"糊上去。"""
    from tryon import server

    def boom(root, rid, person, refs, result, meta):
        raise OSError("设备上没有空间")

    monkeypatch.setattr(server, "save_record", boom)
    client, root = make()
    r = client.post("/api/tryon", data=fields())
    body = r.get_json()

    assert body is not None, "响应必须是 JSON，不能是 500 HTML 页"
    assert r.status_code == 502 and body["ok"] is False and body["stage"] == "result"
    assert "设备上没有空间" in body["message"]
    assert (list(root.iterdir()) if root.exists() else []) == []


def test_jpeg_result_is_served_with_real_name(make):
    """结果图换成 JPEG 字节时，落盘名与 /files 白名单要一起跟上。"""
    from tryon.qwen_api import Generation as G

    def gen_jpeg(settings, person, refs, prompt, timeout=300):
        return G(image=img_bytes(896, 1152, (5, 6, 7), fmt="JPEG"), width=896, height=1152,
                 usage=USAGE, request_id="r-j", rewrite_status="success")

    client, root = make(generate_fn=gen_jpeg)
    rec = client.post("/api/tryon", data=fields()).get_json()["record"]
    url = rec["files"]["result"]

    assert url.endswith("/result.jpg")
    r = client.get(url)
    assert r.status_code == 200 and r.headers["Content-Type"].startswith("image/jpeg")


def test_quota_endpoint_reports_how_many_1k_left(make):
    client, _ = make(quota_fn=fake_quota)
    body = client.get("/api/quota").get_json()

    assert body["ok"] is True and body["quota"]["times_1k"] == 254
    assert body["quota"]["remaining_days"] == 13


def test_quota_endpoint_degrades_when_cli_is_unusable(make):
    """查不到额度只能少一行信息，不能把页面带崩。"""
    def boom():
        raise QuotaUnavailable("本机没有 qianwen 命令")

    client, _ = make(quota_fn=boom)
    r = client.get("/api/quota")
    body = r.get_json()

    assert r.status_code == 200 and body["ok"] is False
    assert "qianwen" in body["message"]


def test_read_timeout_tells_the_user_credits_may_be_gone(make):
    """接口不回包的超时是最贵的失败：钱可能花了，图没拿到。"""
    def hang(settings, person, garment, timeout=600):
        raise TimeoutError("The read operation timed out")

    client, _ = make(generate_fn=hang)
    body = client.post("/api/tryon", data=fields()).get_json()

    assert body["ok"] is False and body["stage"] == "api"
    assert "read operation timed out" in body["message"]
    # 数字跟着所选档位走：默认 1K 是 58
    assert "58 credit" in body["message"]


# --- 来源分派（Task 5）---


def test_comfyui_source_calls_local_and_never_api(make):
    api_calls, comfy_calls = Counter(ok_generation), Counter(ok_comfy_generation)
    client, root = make(generate_fn=api_calls, comfy_fn=comfy_calls)
    write_prefs(root)

    body = client.post("/api/tryon", data=fields()).get_json()

    assert body["ok"] is True and api_calls.calls == 0 and comfy_calls.calls == 1
    assert body["record"]["meta"]["source"] == "comfyui"


def test_local_failure_never_falls_back_to_api(make):
    """Review Focus 第 3 条：静默换模型是在质量线上挖坑。"""
    api_calls = Counter(ok_generation)

    def boom(comfy_url, person, garment, timeout=300, size="1k"):
        raise ComfyUnavailable(comfy_url)

    client, root = make(generate_fn=api_calls, comfy_fn=boom)
    write_prefs(root)
    r = client.post("/api/tryon", data=fields())

    assert r.status_code == 502 and r.get_json()["stage"] == "comfy"
    assert api_calls.calls == 0


def test_local_failure_message_names_the_address(make):
    def boom(comfy_url, person, garment, timeout=300, size="1k"):
        raise ComfyUnavailable(comfy_url)

    client, root = make(comfy_fn=boom)
    write_prefs(root, comfy_url="http://10.0.0.9:8188")

    assert "http://10.0.0.9:8188" in client.post("/api/tryon", data=fields()).get_json()["message"]


def test_corrupt_prefs_file_still_serves_and_keeps_default_source(make):
    """Review Focus 第 4 条：设置文件坏了一半也不能把生成请求带崩。

    坏文件回落到默认 comfyui，所以这条同时证明"读坏"不会静默去花 58 credit。
    """
    client, root = make(comfy_fn=ok_comfy_generation)
    (root.parent / "settings.json").write_text('{"source": "com', encoding="utf-8")

    body = client.post("/api/tryon", data=fields()).get_json()

    assert body["ok"] is True and body["record"]["meta"]["source"] == "comfyui"


def test_source_is_visible_in_the_record_list(make):
    """一个月后要能分清哪张是本地出的（§4 反目标第 3 条）。"""
    client, root = make(comfy_fn=ok_comfy_generation)
    write_prefs(root)
    client.post("/api/tryon", data=fields())

    assert client.get("/api/records").get_json()["records"][0]["meta"]["source"] == "comfyui"


def test_local_and_api_share_one_task_lock(make):
    entered, release = threading.Event(), threading.Event()

    def slow_comfy(comfy_url, person, garment, timeout=300, size="1k"):
        entered.set()
        release.wait(timeout=5)
        return ok_comfy_generation(comfy_url, person, garment)

    client, root = make(comfy_fn=slow_comfy)
    write_prefs(root)
    results = []
    first = threading.Thread(target=lambda: results.append(client.post("/api/tryon", data=fields())))
    first.start()
    assert entered.wait(timeout=5)

    second = client.post("/api/tryon", data=fields())
    release.set()
    first.join(timeout=5)

    assert second.status_code == 409 and second.get_json()["stage"] == "busy"


def test_quota_endpoint_skips_cli_for_local_source(make):
    def never():
        raise AssertionError("本地来源不该去查 qianwen")

    client, root = make(quota_fn=never)
    write_prefs(root)

    body = client.get("/api/quota").get_json()

    assert body["ok"] is True and body["source"] == "comfyui" and body["quota"] is None


def test_quota_endpoint_reports_api_when_saved_as_api(make):
    """默认已是 comfyui；存过 api 之后才回去查额度。"""
    client, _root = make()
    client.post("/api/settings", json={"source": "api", "comfy_url": COMFY_URL})

    body = client.get("/api/quota").get_json()

    assert body["source"] == "api" and body["quota"]["times_1k"] == 254


def test_unexpected_local_error_does_not_claim_credit_loss(make):
    """兜底文案说"可能已经扣掉 58 credit"在本地路径上是假的，会白吓好人。"""

    def crash(comfy_url, person, garment, timeout=300, size="1k"):
        raise RuntimeError("显存炸了")

    client, root = make(comfy_fn=crash)
    write_prefs(root)
    body = client.post("/api/tryon", data=fields()).get_json()

    assert body["stage"] == "comfy" and "58 credit" not in body["message"] and "不花额度" in body["message"]


# --- 设置接口（Task 6）---


def test_settings_endpoint_returns_defaults(make, tmp_path):
    client, _ = make(saved_prefs=None, settings=llama_settings(tmp_path, sock="/nonexistent/gate.sock"))
    body = client.get("/api/settings").get_json()

    assert body["ok"] is True and body["source"] == "comfyui"
    assert body["comfy_url"] == body["default_comfy_url"] == "http://127.0.0.1:8188"
    assert body["valid_sources"] == ["api", "comfyui", "comfyui_llama", "comfyui_inproc"]
    assert body["llama_ready"] is False  # 取数服务不在：第 3 档的状态由服务端报，不让页面猜


def test_服务在时llama_ready是True(make, tmp_path):
    with gate_socket(tmp_path) as sock:
        client, _ = make(saved_prefs=None, settings=llama_settings(tmp_path, sock=sock))
        assert client.get("/api/settings").get_json()["llama_ready"] is True


def test_第三档在服务跑起来的机器上可选可存(make, tmp_path):
    with gate_socket(tmp_path) as sock:
        client, _ = make(settings=llama_settings(tmp_path, sock=sock), saved_prefs=None)

        body = client.get("/api/settings").get_json()
        assert body["valid_sources"] == ["api", "comfyui", "comfyui_llama", "comfyui_inproc"] and body["llama_ready"] is True
        r = client.post("/api/settings", json={"source": "comfyui_llama", "comfy_url": COMFY_URL})
        assert r.status_code == 200 and r.get_json()["source"] == "comfyui_llama"


def test_服务不在时第三档要说清去装服务而不是让人点了才炸(make, tmp_path):
    """第 3 档依赖一个常驻服务（systemd 管）。没起时把选项照放出来，
    用户切过去只会拿到"ComfyUI 报错"那种看不出根因的话。"""
    client, _ = make(settings=llama_settings(tmp_path, sock="/nonexistent/gate.sock"), saved_prefs=None)

    assert client.get("/api/settings").get_json()["llama_ready"] is False
    r = client.post("/api/settings", json={"source": "comfyui_llama", "comfy_url": COMFY_URL})
    assert r.status_code == 400 and "systemctl" in r.get_json()["message"]


def test_异机时第三档信配置不连本地服务(make, tmp_path):
    """应用与 ComfyUI 异机时，服务在 ComfyUI 那台，应用连的是自己的机器、连不到。
    这时只能信配置让第 3 档可选；真缺的话由节点在 ComfyUI 那台报"取数服务不在"。"""
    client, _ = make(saved_prefs=None,
                      settings=llama_settings(tmp_path, sock="/nonexistent/gate.sock", remote=True))

    body = client.get("/api/settings").get_json()
    assert body["llama_ready"] is True
    r = client.post("/api/settings", json={"source": "comfyui_llama", "comfy_url": COMFY_URL})
    assert r.status_code == 200 and r.get_json()["source"] == "comfyui_llama"


def test_第三档把编码节点与两个路径递下去(make, tmp_path):
    seen = {}

    def comfy_fn(comfy_url, person, refs, prompt, timeout=300, size="1k", **kwargs):
        seen.update(kwargs, url=comfy_url)
        return ok_comfy_generation(comfy_url, person, refs, prompt, size=size)

    with gate_socket(tmp_path / "x") as sock:
        s = llama_settings(tmp_path / "x", sock=sock)
        client, root = make(comfy_fn=comfy_fn, settings=s, saved_prefs="comfyui_llama")
        assert client.post("/api/tryon", data=fields()).status_code == 200
        assert seen["encoder"] == "llama"
        assert seen["llama_repo_root"] == s.llama_repo_root and seen["llama_work_dir"] == s.llama_work_dir


def test_第四档把编码节点递下去(make, tmp_path):
    """界面上选第 4 档，必须真的把 encoder="inproc" 递到图里 —— 之前这里漏了，
    选第 4 档实际跑的还是第 2 档（且日志/记录里看不出来）。
    第 4 档不传 llama_repo_root / work_dir：路径由节点按自己的位置自动找，
    传了反而是把应用那台机器上的项目路径塞进图里。"""
    seen = {}

    def comfy_fn(comfy_url, person, refs, prompt, timeout=300, size="1k", **kwargs):
        seen.update(kwargs, url=comfy_url)
        return ok_comfy_generation(comfy_url, person, refs, prompt, size=size)

    client, _root = make(comfy_fn=comfy_fn, saved_prefs="comfyui_inproc")
    assert client.post("/api/tryon", data=fields()).status_code == 200
    assert seen["encoder"] == "inproc"
    assert "llama_repo_root" not in seen and "llama_work_dir" not in seen


def test_第三档也不查额度并且记在记录里(make, tmp_path):
    """第 3 档烧的是本机 GPU，跟第 2 档一样不花 credit：去查接口额度会多一次 CLI 调用，还会让人以为在花钱。"""
    quota_calls = Counter(fake_quota)
    with gate_socket(tmp_path) as sock:
        client, root = make(comfy_fn=ok_comfy_generation, quota_fn=quota_calls,
                            settings=llama_settings(tmp_path, sock=sock), saved_prefs="comfyui_llama")

        body = client.get("/api/quota").get_json()
        assert body["source"] == "comfyui_llama" and body["quota"] is None and quota_calls.calls == 0
        client.post("/api/tryon", data=fields())
        assert client.get("/api/records").get_json()["records"][0]["meta"]["source"] == "comfyui_llama"


def test_第三档在_comfyui_掉线时同样当众切回_api(tmp_path):
    """`/api/comfy/fallback` 原来写的是 `source != "comfyui"`：漏了第三档的话，
    llama 档的人在 ComfyUI 没起时不会收到切换提示，而是一等按下按钮才撞墙。"""
    from tryon.prefs import save_prefs

    root = tmp_path / "records"
    prefs_file = root.parent / "settings.json"
    save_prefs(prefs_file, Prefs("comfyui_llama", COMFY_URL))
    with gate_socket(tmp_path) as sock:
        app = create_app(
            llama_settings(tmp_path, sock=sock), generate_fn=ok_generation, root=root, quota_fn=fake_quota,
            comfy_generate_fn=boom_comfy, comfy_check_fn=ok_check,
            comfy_health_fn=lambda url: False, prefs_file=prefs_file,
        )
        app.testing = True

        body = app.test_client().post("/api/comfy/fallback", json={}).get_json()
        assert body["switched"] is True and body["source"] == "api"


def test_posted_source_takes_effect_without_restart(make):
    """设置页改完立刻生效：来源是每个请求现读的。"""
    api_calls, comfy_calls = Counter(ok_generation), Counter(ok_comfy_generation)
    client, _ = make(generate_fn=api_calls, comfy_fn=comfy_calls)

    assert client.post("/api/settings", json={"source": "comfyui", "comfy_url": COMFY_URL}).status_code == 200
    client.post("/api/tryon", data=fields())

    assert comfy_calls.calls == 1 and api_calls.calls == 0


def test_invalid_source_is_rejected_with_a_readable_message(make):
    client, _ = make()

    r = client.post("/api/settings", json={"source": "gps", "comfy_url": COMFY_URL})
    body = r.get_json()

    assert r.status_code == 400 and body["stage"] == "settings" and "api" in body["message"]


@pytest.mark.parametrize("bad", ["localhost:8188", "http://a b", "ftp://x", ""])
def test_comfy_url_must_be_a_plain_http_address(make, bad):
    """缺协议是这里最容易犯的错，报错要直接给出该长什么样。"""
    client, _ = make()

    r = client.post("/api/settings", json={"source": "comfyui", "comfy_url": bad})

    assert r.status_code == 400 and "http://" in r.get_json()["message"]


def test_save_failure_reports_without_traceback(make, monkeypatch):
    def boom(file, prefs):
        raise OSError("设备上没有空间")

    monkeypatch.setattr("tryon.server.save_prefs", boom)
    client, _ = make()

    r = client.post("/api/settings", json={"source": "comfyui", "comfy_url": COMFY_URL})
    body = r.get_json()

    assert r.status_code == 500 and body is not None and "设备上没有空间" in body["message"]
    assert "Traceback" not in body["message"]


def test_check_endpoint_returns_problems_and_is_always_200(make):
    client, _ = make(check_fn=lambda url, source="comfyui": CheckResult(False, ("连不上 http://x",)))

    r = client.post("/api/settings/check", json={"comfy_url": "http://x"})
    body = r.get_json()

    assert r.status_code == 200 and body["ok"] is False and "连不上" in body["problems"][0]


def test_check_endpoint_falls_back_to_stored_url(make):
    seen = []

    def spy(url, source="comfyui"):
        seen.append((url, source))
        return CheckResult(True, ())

    client, _ = make(check_fn=spy)
    client.post("/api/settings", json={"source": "comfyui", "comfy_url": "http://stored:8188"})

    client.post("/api/settings/check", json={})

    assert seen == [("http://stored:8188", "comfyui")]  # 查的是当前那一条该装的节点


def test_settings_page_and_js_use_relative_urls():
    """§6.7 那条静态扫描：设置页自己的 fetch 也不能带前导斜杠。"""
    html = (STATIC_DIR / "settings.html").read_text(encoding="utf-8")
    js = (STATIC_DIR / "settings.js").read_text(encoding="utf-8")

    assert 'fetch("api/settings' in js
    assert '"/api/' not in js and "'/api/" not in js and '"/settings' not in js
    assert 'src="static/settings.js"' in html
    assert '"/static/' not in html and '"/settings' not in html


def test_index_page_links_to_settings_without_leading_slash(make):
    client, _ = make()

    assert 'href="settings"' in client.get("/").get_data(as_text=True)


def test_settings_page_is_served_with_relative_asset_refs(make):
    """§6.7：页面里出现带前导斜杠的站内引用，本机好、/mfr 上直接 404。"""
    client, _ = make()

    r = client.get("/settings")
    page = r.get_data(as_text=True)

    assert r.status_code == 200 and "设置" in page
    assert 'href="static/style.css"' in page
    assert '"/static/' not in page and '"/api/' not in page and '"/settings' not in page


def test_settings_save_control_and_back_link_share_the_two_edges(make):
    """保存不能只躺在文末：这一页的坏法是"改完往上走，点返回，白改"（2026-11-01 真踩到）。
    所以来源档位改成一改就存，而顶栏（返回 + 存没存）和贴在屏幕下沿的保存条得都在。"""
    page = make()[0].get("/settings").get_data(as_text=True)
    assert 'class="topbar"' in page and 'href="."' in page
    assert page.index('class="topbar"') < page.index("<header>")
    bar = page.index('class="savebar"')
    assert 'id="save"' in page[bar:] and 'id="save-state"' in page[bar:] and 'id="sb-now"' in page[bar:]


# --- 终审修复：.env 的默认值要真的接上（README 承诺过）---


def env_app(tmp_path, **over):
    settings = Settings(endpoint="e", api_key="k", model="m", **over)
    app = create_app(
        settings, generate_fn=ok_generation, root=tmp_path / "records", quota_fn=fake_quota,
        comfy_generate_fn=ok_comfy_generation, prefs_file=tmp_path / "settings.json",
    )
    app.testing = True
    return app.test_client()


def test_env_defaults_apply_when_nothing_is_saved(tmp_path):
    """.env 写了 TRYON_SOURCE/COMFY_URL 而设置页从没存过：这两个值必须生效。"""
    client = env_app(tmp_path, source="comfyui", comfy_url="http://from-env:8188")

    body = client.get("/api/settings").get_json()

    assert body["source"] == "comfyui" and body["comfy_url"] == "http://from-env:8188"


def test_env_default_source_sends_generation_to_comfyui(tmp_path):
    """光读着对还不算：分派也得按 .env 的默认来源走。"""
    client = env_app(tmp_path, source="comfyui", comfy_url="http://from-env:8188")

    meta = client.post("/api/tryon", data=fields()).get_json()["record"]["meta"]

    assert meta["source"] == "comfyui"


def test_saved_settings_still_win_over_env(tmp_path):
    """页面里存的值优先于 .env（README 与 §5 都是这么承诺的）。"""
    client = env_app(tmp_path, source="comfyui", comfy_url="http://from-env:8188")
    client.post("/api/settings", json={"source": "api", "comfy_url": "http://saved:8188"})

    body = client.get("/api/settings").get_json()

    assert body["source"] == "api" and body["comfy_url"] == "http://saved:8188"


def test_quota_header_reports_env_source_without_a_file(tmp_path):
    """.env 把来源定成本地时，主页不该去查 qianwen。"""

    def never():
        raise AssertionError("本地来源不该查额度")

    settings = Settings(endpoint="e", api_key="k", model="m", source="comfyui")
    app = create_app(
        settings, generate_fn=ok_generation, root=tmp_path / "records", quota_fn=never,
        comfy_generate_fn=ok_comfy_generation, prefs_file=tmp_path / "settings.json",
    )
    app.testing = True

    assert app.test_client().get("/api/quota").get_json()["source"] == "comfyui"


def test_第四档可选可存而且不查额度(make, tmp_path):
    """第 4 档（进程内编码）不经常驻服务，所以不依赖 llama_ready ——
    但要能选、能存、不花额度（与第 3 档同为本地来源）。"""
    quota_calls = Counter(fake_quota)
    client, _ = make(quota_fn=quota_calls,
                     settings=llama_settings(tmp_path, sock="/nonexistent/gate.sock"),
                     saved_prefs=None)
    body = client.get("/api/settings").get_json()
    assert "comfyui_inproc" in body["valid_sources"]
    r = client.post("/api/settings", json={"source": "comfyui_inproc", "comfy_url": COMFY_URL})
    assert r.status_code == 200 and r.get_json()["source"] == "comfyui_inproc"
    q = client.get("/api/quota").get_json()
    assert q["source"] == "comfyui_inproc" and q["quota"] is None and quota_calls.calls == 0


def test_第四档不在时不受llama_ready限制(make, tmp_path):
    """第 4 档不看 socket，看的是核心 .so 在不在（节点自己判）。
    服务不在时设置页不该把这一档按住 —— 那会让服务挂了和节点编没编两件事混成一团。"""
    client, _ = make(settings=llama_settings(tmp_path, sock="/nonexistent/gate.sock"),
                     saved_prefs="comfyui_inproc")
    body = client.get("/api/settings").get_json()
    assert body["source"] == "comfyui_inproc" and body["llama_ready"] is False


def test_设置接口报第四档就绪状态(make, tmp_path, monkeypatch):
    """第 4 档的就绪是核心 .so 在不在，与第 3 档的 socket 是两件事 ——
    页面要能分别说清服务没起和产物没编，否则排查时两件事混成一团。"""
    from tryon import settings as S

    monkeypatch.setattr(S, "core_so_path", lambda: "/nonexistent/core.so")
    client, _ = make(settings=llama_settings(tmp_path, sock="/nonexistent/gate.sock"))
    body = client.get("/api/settings").get_json()
    assert body["inproc_ready"] is False


def test_第四档产物不在时保存要说人话(make, tmp_path, monkeypatch):
    from tryon import settings as S

    monkeypatch.setattr(S, "core_so_path", lambda: "/nonexistent/core.so")
    client, _ = make(settings=llama_settings(tmp_path, sock="/nonexistent/gate.sock"))
    r = client.post("/api/settings", json={"source": "comfyui_inproc", "comfy_url": COMFY_URL})
    assert r.status_code == 400
    assert "build.sh" in r.get_json()["message"]


def test_设置页有第四档选项且认inproc_ready():
    """界面不接这一档，节点编好了也没人选得到。
    JS 侧按 inproc_ready 显示状态；但**不按住**它 —— 编没编由保存时报错说清，
    与第 3 档不同（那个是服务状态，切过去就跑不了）。"""
    root = Path(__file__).resolve().parent.parent / "static"
    html = (root / "settings.html").read_text()
    js = (root / "settings.js").read_text()
    assert 'value="comfyui_inproc"' in html
    assert "inproc_ready" in js
    assert "inproc_ready" in (root / "settings.html").read_text() or "inproc" in js


def test_第四档异机时保存不探应用本机的核心(make, monkeypatch):
    """生产上应用与 ComfyUI 异机：应用这台没有 llama-gate-core.so。
    设了 TRYON_INPROC_REMOTE 后，设置页保存第 4 档不能被"核心不在"拦住。"""
    from tryon import settings as S

    monkeypatch.setattr(S, "core_so_path", lambda: "/nonexistent/core.so")
    s = Settings(endpoint="https://example.test/generation", api_key="k", model="m",
                 comfy_url=COMFY_URL, inproc_remote=True)
    client, _ = make(settings=s)
    r = client.post("/api/settings", json={"source": "comfyui_inproc", "comfy_url": COMFY_URL})
    assert r.status_code == 200 and r.get_json()["source"] == "comfyui_inproc"


def test_首页与设置页脚本把第四档算作本地来源():
    """第 4 档也是本机来源：不进前端的 LOCAL_SOURCES，页眉会显示"额度查不到"、
    确认框会说"要扣额度"（2026-12-30 生产 Playwright 走查撞到的）。"""
    root = Path(__file__).resolve().parent.parent / "static"
    js = (root / "app.js").read_text()
    sjs = (root / "settings.js").read_text()
    assert 'const LOCAL_SOURCES = ["comfyui", "comfyui_llama", "comfyui_inproc"]' in js
    assert '"comfyui_inproc-720p"' in js and "comfyui_inproc:" in js
    assert 'comfyui_inproc: "本机 · llama.cpp 编码（进程内）"' in sjs
    assert 's === "comfyui_inproc"' in sjs
