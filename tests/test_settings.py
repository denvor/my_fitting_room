from pathlib import Path

import pytest

from tryon.settings import SettingsError, derive_endpoint, load_settings


def test_derive_endpoint_strips_compatible_mode():
    assert derive_endpoint("https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1") == (
        "https://token-plan.maas.qianwenaiapi.com/api/v1/services/aigc/multimodal-generation/generation")


def test_derive_endpoint_without_suffix_uses_host_only():
    assert derive_endpoint("https://token-plan.maas.qianwenaiapi.com/") == (
        "https://token-plan.maas.qianwenaiapi.com/api/v1/services/aigc/multimodal-generation/generation")


def test_missing_env_file_reports_readable_error(tmp_path):
    with pytest.raises(SettingsError, match="找不到"):
        load_settings(tmp_path / "nope" / ".env")


def test_quoted_values_are_unwrapped(tmp_path):
    p = tmp_path / ".env"
    p.write_text(
        'OPENAI_URL="https://x/compatible-mode/v1"\nAPI_KEY=\'sk-abc\'\nMODEL="qwen-image-3.0-pro"\n',
        encoding="utf-8",
    )
    s = load_settings(p)
    assert s.api_key == "sk-abc" and s.model == "qwen-image-3.0-pro"
    assert s.endpoint == "https://x/api/v1/services/aigc/multimodal-generation/generation"


def test_load_settings_reads_real_env_file():
    s = load_settings(Path(__file__).resolve().parents[1] / ".env")
    assert s.model == "qwen-image-3.0-pro" and s.api_key and s.endpoint.startswith("https://")


def test_default_env_path_is_resolved_outside_the_cwd(tmp_path, monkeypatch):
    """站在任何目录里启动，都应该找到项目根的那份 .env。"""
    if not (Path(__file__).resolve().parents[1] / ".env").exists():
        pytest.skip("本机没有 .env，默认路径检查跳过")
    monkeypatch.chdir(tmp_path)
    s = load_settings()
    assert s.endpoint.startswith("https://") and s.model


def test_load_settings_missing_key_raises(tmp_path):
    p = tmp_path / ".env"
    p.write_text("OPENAI_URL=https://x/compatible-mode/v1\nMODEL=m\n", encoding="utf-8")
    with pytest.raises(SettingsError, match="API_KEY"):
        load_settings(p)


def test_source_and_comfy_url_default_when_env_says_nothing(tmp_path):
    """两个键都是可选项：缺省走不花钱的本地 + 内置地址，不能报缺配置。"""
    p = tmp_path / ".env"
    p.write_text("OPENAI_URL=https://x/compatible-mode/v1\nAPI_KEY=k\nMODEL=m\n", encoding="utf-8")
    s = load_settings(p)
    assert s.source == "comfyui" and s.comfy_url == "http://127.0.0.1:8188"


def test_comfy_url_and_source_read_from_env(tmp_path):
    p = tmp_path / ".env"
    p.write_text(
        "OPENAI_URL=https://x/compatible-mode/v1\nAPI_KEY=k\nMODEL=m\n"
        "COMFY_URL=http://10.0.0.9:8188\nTRYON_SOURCE=comfyui\n",
        encoding="utf-8",
    )
    s = load_settings(p)
    assert (s.source, s.comfy_url) == ("comfyui", "http://10.0.0.9:8188")


def test_illegal_tryon_source_in_env_falls_back_to_default(tmp_path):
    """可选增强项写错了不该拦住启动，按默认来源走。"""
    p = tmp_path / ".env"
    p.write_text(
        "OPENAI_URL=https://x/compatible-mode/v1\nAPI_KEY=k\nMODEL=m\nTRYON_SOURCE=gps\n",
        encoding="utf-8",
    )
    assert load_settings(p).source == "comfyui"


def _env(tmp_path, extra: str) -> str:
    p = tmp_path / ".env"
    p.write_text(f"OPENAI_URL=https://x/compatible-mode/v1\nAPI_KEY=k\nMODEL=m\n{extra}", encoding="utf-8")
    return str(p)


def test_password_and_cookie_secure_read_from_env(tmp_path):
    s = load_settings(_env(tmp_path, 'TRYON_PASSWORD="feiting-2026"\nTRYON_COOKIE_SECURE=1\n'))
    assert s.password == "feiting-2026" and s.cookie_secure is True


def test_no_password_in_env_means_auth_off(tmp_path):
    """口令缺省时网关不启用（dev_run 靠这条在局域网里免登录）；公网入口另有 demand_password 拦。"""
    s = load_settings(_env(tmp_path, ""))
    assert s.password == "" and s.cookie_secure is False


@pytest.mark.parametrize("raw,expected", [("1", True), ("true", True), ("YES", True), ("0", False), ("", False)])
def test_cookie_secure_accepts_plain_words(tmp_path, raw, expected):
    assert load_settings(_env(tmp_path, f"TRYON_COOKIE_SECURE={raw}\n")).cookie_secure is expected


def test_第四档就绪看核心so在不在_不看socket(tmp_path):
    """第 4 档的依赖是 `tools/llama_gate/bin/llama-gate-core.so`（在 ComfyUI 那台机上），
    与第 3 档的 socket 是两回事。用 monkeypatch 掉探测函数，避免依赖开发机上的实际产物。"""
    from tryon import settings as S

    fake = S.Settings(endpoint="https://example.test/generation", api_key="k", model="m")
    orig = S.core_so_path
    try:
        S.core_so_path = lambda: "/nonexistent/llama-gate-core.so"
        assert fake.inproc_ready is False
        import pathlib

        p = tmp_path / "llama-gate-core.so"
        p.write_bytes(b"x")
        S.core_so_path = lambda: str(p)
        assert fake.inproc_ready is True
    finally:
        S.core_so_path = orig


def test_第四档异机信配置_不看应用本机的核心文件(tmp_path, monkeypatch):
    """应用与 ComfyUI 异机时，核心 .so 在 ComfyUI 那台，应用这台看不到文件。
    这时设 TRYON_INPROC_REMOTE=1 就信配置（与第 3 档的 TRYON_LLAMA_REMOTE 一个道理），
    否则设置页永远报"核心不在"，第 4 档根本选不了。"""
    from tryon import settings as S

    p = tmp_path / ".env"
    p.write_text(
        "OPENAI_URL=https://x/compatible-mode/v1\nAPI_KEY=k\nMODEL=m\nTRYON_INPROC_REMOTE=1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(S, "core_so_path", lambda: "/nonexistent/core.so")
    s = load_settings(p)
    assert s.inproc_remote is True and s.inproc_ready is True


def test_第四档没设异机时仍探核心文件(tmp_path, monkeypatch):
    from tryon import settings as S

    p = tmp_path / ".env"
    p.write_text("OPENAI_URL=https://x/compatible-mode/v1\nAPI_KEY=k\nMODEL=m\n", encoding="utf-8")
    monkeypatch.setattr(S, "core_so_path", lambda: "/nonexistent/core.so")
    s = load_settings(p)
    assert s.inproc_remote is False and s.inproc_ready is False
