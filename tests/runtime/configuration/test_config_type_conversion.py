"""
验证配置值类型转换、保存后重载及敏感值日志保护。
"""

from typing import Any

import pytest

from app.runtime.config import Settings, settings


def test_update_float_setting_accepts_json_integer(monkeypatch) -> None:
    """
    浮点配置应接受 JSON 整数并按浮点值持久化。
    """
    persisted: dict[str, Any] = {}

    def persist_setting(
        field_name: str,
        original_value: Any,
        converted_value: Any,
    ) -> tuple[bool, str]:
        """
        记录待持久化配置，避免测试写入真实配置文件。
        """
        persisted.update(
            field_name=field_name,
            original_value=original_value,
            converted_value=converted_value,
        )
        return True, ""

    monkeypatch.setattr(settings, "ENCODING_DETECTION_MIN_CONFIDENCE", 0.3)
    monkeypatch.setattr(
        type(settings),
        "update_env_config",
        staticmethod(persist_setting),
    )

    success, message = settings.update_setting("ENCODING_DETECTION_MIN_CONFIDENCE", 1)

    assert success is True
    assert message == ""
    assert settings.ENCODING_DETECTION_MIN_CONFIDENCE == 1.0
    assert isinstance(settings.ENCODING_DETECTION_MIN_CONFIDENCE, float)
    assert persisted == {
        "field_name": "ENCODING_DETECTION_MIN_CONFIDENCE",
        "original_value": 1,
        "converted_value": 1.0,
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 0.8), ("", 0.8), ("   ", 0.8), (0, 0.0), (1, 1.0), ("0.3", 0.3)],
)
def test_encoding_confidence_survives_save_and_reload(tmp_path, monkeypatch, value, expected) -> None:
    """
    清空编码阈值后恢复默认值，显式零和整数保存重载后保持浮点语义。
    """
    env_path = tmp_path / "app.env"
    env_path.write_text("ENCODING_DETECTION_MIN_CONFIDENCE='0.7'\n", encoding="utf-8")
    monkeypatch.delenv("ENCODING_DETECTION_MIN_CONFIDENCE", raising=False)
    monkeypatch.setattr("app.runtime.config.get_env_path", lambda: env_path)
    config = Settings(_env_file=env_path, CONFIG_DIR=str(tmp_path), API_TOKEN="0123456789abcdef")

    success, _message = config.update_setting("ENCODING_DETECTION_MIN_CONFIDENCE", value)

    assert success is True
    assert config.ENCODING_DETECTION_MIN_CONFIDENCE == expected
    reloaded = Settings(_env_file=env_path, CONFIG_DIR=str(tmp_path), API_TOKEN="0123456789abcdef")
    assert reloaded.ENCODING_DETECTION_MIN_CONFIDENCE == expected
    assert isinstance(config.ENCODING_DETECTION_MIN_CONFIDENCE, float)
    assert isinstance(reloaded.ENCODING_DETECTION_MIN_CONFIDENCE, float)


def test_short_api_token_update_does_not_log_token(monkeypatch) -> None:
    """
    短 API_TOKEN 自动替换时日志不得包含令牌原文。
    """
    config = Settings(API_TOKEN="0123456789abcdef")
    messages: list[str] = []
    monkeypatch.setattr(Settings, "update_env_config", lambda *_args: (True, ""))
    monkeypatch.setattr(
        "app.runtime.config.logger.warning",
        messages.append,
    )

    success, message = config.update_setting("API_TOKEN", "short-token")

    assert success is True
    assert message == ""
    assert config.API_TOKEN != "short-token"
    assert messages
    assert "short-token" not in messages[0]


def test_rust_accel_update_uses_field_policy(monkeypatch) -> None:
    """
    free-threaded 运行时的 Rust 加速约束由字段策略执行。
    """
    config = Settings(RUST_ACCEL=True)
    monkeypatch.setattr("app.runtime.config.is_free_threaded_runtime", lambda: True)

    success, message = config.update_setting("RUST_ACCEL", False)

    assert success is False
    assert message == "free-threaded 运行时必须启用 Rust 加速"
    assert config.RUST_ACCEL is True


@pytest.mark.parametrize("enabled", [False, True])
def test_music_site_access_setting_survives_save_and_reload(tmp_path, monkeypatch, enabled) -> None:
    """
    独立站点访问默认关闭，保存和重载后仍保持音乐业务关闭及用户选择。
    """
    env_path = tmp_path / "app.env"
    env_path.write_text("MUSIC_ENABLE=false\n", encoding="utf-8")
    monkeypatch.delenv("MUSIC_ENABLE", raising=False)
    monkeypatch.delenv("MUSIC_SITE_ACCESS_ENABLE", raising=False)
    monkeypatch.setattr("app.runtime.config.get_env_path", lambda: env_path)
    config = Settings(_env_file=env_path, CONFIG_DIR=str(tmp_path), API_TOKEN="0123456789abcdef")
    assert config.MUSIC_SITE_ACCESS_ENABLE is False

    success, _message = config.update_setting("MUSIC_SITE_ACCESS_ENABLE", enabled)

    assert success is not False
    assert config.MUSIC_SITE_ACCESS_ENABLE is enabled
    assert config.MUSIC_ENABLE is False
    reloaded = Settings(_env_file=env_path, CONFIG_DIR=str(tmp_path), API_TOKEN="0123456789abcdef")
    assert reloaded.MUSIC_SITE_ACCESS_ENABLE is enabled
    assert reloaded.MUSIC_ENABLE is False
