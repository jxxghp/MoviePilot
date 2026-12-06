"""
存储目录与存储选项查询接口测试。
"""

from unittest.mock import patch

from app.api.endpoints.storage import directory_settings, storage_options
from app.schemas.system import StorageConf, TransferDirectoryConf


def test_directory_settings_projects_complete_selection_contract() -> None:
    """
    目录设置查询应返回分类引用和所有路径分层开关。
    """
    directory = TransferDirectoryConf(
        name="日番库",
        download_type_folder=True,
        download_category_folder=True,
        library_path="/library/anime",
        library_storage="local",
        library_type_folder=True,
        library_category_folder=True,
        media_type="电视剧",
        media_category_id="tv.anime.jp",
        media_category="动漫/日番",
    )

    with patch(
        "app.api.endpoints.storage.DirectoryHelper.get_dirs",
        return_value=[directory],
    ):
        response = directory_settings(_=object())

    assert response.success is True
    assert response.data[0]["media_category_id"] == "tv.anime.jp"
    assert response.data[0]["media_category"] == "动漫/日番"
    assert response.data[0]["download_type_folder"] is True
    assert response.data[0]["download_category_folder"] is True
    assert response.data[0]["library_type_folder"] is True
    assert response.data[0]["library_category_folder"] is True


def test_storage_options_excludes_connection_configuration() -> None:
    """
    存储选项只能投影显示名称和类型，不得返回连接配置。
    """
    storages = [
        StorageConf(id="local", type="local", name="本地", config={"path": "/secret"}),
        StorageConf(id="storage-rclone-a", type="rclone", name="网盘", config={"password": "secret"}),
    ]

    with patch(
        "app.api.endpoints.storage.StorageHelper.get_storagies",
        return_value=storages,
    ):
        response = storage_options(_=object())

    assert [item.model_dump() for item in response] == [
        {"id": "local", "name": "本地", "type": "local"},
        {"id": "storage-rclone-a", "name": "网盘", "type": "rclone"},
    ]


def test_transfer_directory_round_trip_keeps_stable_reference_snapshot() -> None:
    """
    SystemConfig JSON 往返不得丢失目录分类 ID 或路径快照。
    """
    payload = {
        "name": "现场音乐",
        "media_type": "music",
        "media_category_id": "music.live",
        "media_category": "音乐/现场",
    }

    restored = TransferDirectoryConf.model_validate(payload)

    assert restored.model_dump()["media_category_id"] == "music.live"
    assert restored.model_dump()["media_category"] == "音乐/现场"


def test_instance_metadata_schema_rejects_credentials() -> None:
    """
    卡片保存模型拒绝连接配置字段，避免客户端意外发送过期凭据。
    """
    import pytest
    from pydantic import ValidationError

    from app.schemas.storage import StorageInstanceSettings

    with pytest.raises(ValidationError):
        StorageInstanceSettings(id="storage-a", type="smb", name="家庭", config={"password": "stale"})


def test_instance_save_is_admin_only_and_returns_safe_options() -> None:
    """
    管理员保存元数据后回读安全摘要，不向响应带入存储连接配置。
    """
    import asyncio
    import inspect
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.api.dependencies.auth import get_current_active_superuser
    from app.api.endpoints.storage import save_storage_instances
    from app.schemas.storage import StorageInstanceSettings
    from app.schemas.types import SystemConfigKey

    item = StorageInstanceSettings(id="storage-a", type="smb", name="家庭")
    config = SimpleNamespace(async_set=AsyncMock(return_value=True))
    assert inspect.signature(save_storage_instances).parameters["_"].default.dependency is get_current_active_superuser
    with (
        patch("app.api.endpoints.storage.get_configured_system_config", return_value=config),
        patch("app.api.endpoints.storage.StorageHelper.get_storagies", return_value=[
            StorageConf(**item.model_dump(), config={"password": "secret"}),
        ]),
    ):
        response = asyncio.run(save_storage_instances([item], _=object()))
    config.async_set.assert_awaited_once_with(SystemConfigKey.Storages, [item.model_dump()])
    assert response.success
    assert [option.model_dump() for option in response.data] == [item.model_dump()]
    assert "secret" not in response.model_dump_json()


def test_instance_save_validation_failure_returns_422() -> None:
    """
    重复 ID 或改变类型等业务校验错误明确返回给客户端，不误报保存成功。
    """
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import pytest
    from fastapi import HTTPException

    from app.api.endpoints.storage import save_storage_instances
    from app.schemas.storage import StorageInstanceSettings

    config = SimpleNamespace(async_set=AsyncMock(side_effect=ValueError("存储实例 ID 不能重复")))
    with patch("app.api.endpoints.storage.get_configured_system_config", return_value=config):
        with pytest.raises(HTTPException) as error:
            asyncio.run(save_storage_instances([StorageInstanceSettings(id="a", type="smb", name="家庭")], _=object()))
    assert error.value.status_code == 422


def test_catalog_includes_configured_plugin_types_once_without_credentials() -> None:
    """
    已登记的自定义插件类型可以继续新增实例，同类型仅投影一项提供方元数据。
    """
    from app.api.endpoints.storage import storage_catalog

    with patch("app.api.endpoints.storage.StorageHelper.get_storagies", return_value=[
        StorageConf(id="storage-a", type="plugin-drive", name="账号甲", config={"token": "secret"}),
        StorageConf(id="storage-b", type="plugin-drive", name="账号乙", config={"token": "secret"}),
    ]):
        options = storage_catalog(_=object())
    matching = [item for item in options if item.type == "plugin-drive"]
    assert len(matching) == 1
    assert matching[0].name == "plugin-drive"
    assert matching[0].remote is True
    assert "secret" not in matching[0].model_dump_json()
