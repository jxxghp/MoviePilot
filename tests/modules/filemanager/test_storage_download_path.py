"""
验证下载路径与存储目录之间的映射。
"""

from pathlib import Path
from typing import Iterator, Union
from unittest.mock import PropertyMock, patch

import pytest

from app import schemas
from app.modules.filemanager.storages.alipan import AliPan
from app.modules.filemanager.storages.u115 import U115Pan

PAYLOAD = b"safe-download\n"


def _noop_progress(_percent: Union[int, float]) -> None:
    """
    忽略测试中的进度更新。
    """
    return None


class _FakeAliPanStream:
    """
    模拟阿里云盘下载流。
    """

    def __init__(self, payload: bytes) -> None:
        """
        保存用于验证阿里云盘下载路径及完整内容的固定字节。
        """
        self._payload = payload

    def raise_for_status(self) -> None:
        """
        模拟响应状态检查。
        """
        return None

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        """
        返回下载内容分块。
        """
        yield self._payload

    def __enter__(self) -> "_FakeAliPanStream":
        """
        进入上下文。
        """
        return self

    def __exit__(self, *args: object) -> None:
        """
        退出上下文。
        """
        return None


class _FakeU115Stream:
    """
    模拟 115 下载流。
    """

    def __init__(self, payload: bytes) -> None:
        """
        保存用于验证 115 下载路径及完整内容的固定字节。
        """
        self._payload = payload

    def raise_for_status(self) -> None:
        """
        模拟响应状态检查。
        """
        return None

    def iter_content(self, chunk_size: int) -> Iterator[bytes]:
        """
        返回下载内容分块。
        """
        yield self._payload

    def close(self) -> None:
        """
        模拟关闭响应流。
        """
        return None

    def __enter__(self) -> "_FakeU115Stream":
        """
        进入上下文。
        """
        return self

    def __exit__(self, *args: object) -> None:
        """
        退出上下文。
        """
        return None


class _FakeU115RequestUtils:
    """
    模拟 115 存储持有的统一 HTTP 请求边界。
    """

    def __init__(self, payload: bytes) -> None:
        """
        保存流响应内容及待核对的请求记录，不发起真实 HTTP 请求。
        """
        self._payload = payload
        self.requests: list[tuple[str, bool]] = []

    def get_stream(
        self,
        url: str,
        *,
        raise_exception: bool,
    ) -> _FakeU115Stream:
        """
        返回伪造的下载流。
        """
        self.requests.append((url, raise_exception))
        return _FakeU115Stream(self._payload)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("../proof.txt", "proof.txt"),
        ("..\\proof.txt", "proof.txt"),
        ("/tmp/proof.txt", "proof.txt"),
    ],
)
def test_build_download_path_strips_remote_directory_segments(
    tmp_path: Path, name: str, expected: str
) -> None:
    """
    本地下载路径应剥离远端文件名中的目录片段。
    """
    storage = object.__new__(AliPan)
    fileitem = schemas.FileItem(path=f"/remote/{expected}", name=name)

    local_path = storage._build_download_path(fileitem, tmp_path)

    assert local_path == tmp_path / expected
    assert local_path.resolve().relative_to(tmp_path.resolve()) == Path(expected)


@pytest.mark.parametrize("name", ["", ".", "..", "subdir/.."])
def test_build_download_path_rejects_unsafe_filename(
    tmp_path: Path, name: str
) -> None:
    """
    本地下载路径应拒绝无法安全落盘的文件名。
    """
    storage = object.__new__(AliPan)
    fileitem = schemas.FileItem(path="/remote/proof.txt", name=name)

    assert storage._build_download_path(fileitem, tmp_path) is None


def test_alipan_download_writes_sanitized_filename(tmp_path: Path) -> None:
    """
    阿里云盘下载应将路径穿越文件名写入目标目录内。
    """
    alipan = AliPan.__new__(AliPan)
    alipan.chunk_size = 8192
    fileitem = schemas.FileItem(
        storage="alipan",
        type="file",
        path="/remote/proof.txt",
        name="../proof.txt",
        size=len(PAYLOAD),
        fileid="file-id",
        drive_id="drive-id",
    )

    with (
        patch.object(
            alipan,
            "_request_api",
            return_value={"url": "https://example.invalid/proof.txt"},
        ),
        patch.object(AliPan, "access_token", new_callable=PropertyMock, return_value=None),
        patch(
            "app.modules.filemanager.storages.alipan.transfer_process",
            return_value=_noop_progress,
        ),
        patch(
            "app.modules.filemanager.storages.alipan.runtime_stop_state.consume_transfer_stop",
            return_value=False,
        ),
        patch("app.modules.filemanager.storages.alipan.RequestUtils") as request_utils,
    ):
        request_utils.return_value.get_stream.return_value = _FakeAliPanStream(PAYLOAD)
        result = alipan.download(fileitem, path=tmp_path)

    expected_path = tmp_path / "proof.txt"
    assert result == expected_path
    assert expected_path.read_bytes() == PAYLOAD
    assert not (tmp_path.parent / "proof.txt").exists()


def test_u115_download_writes_sanitized_filename(tmp_path: Path) -> None:
    """
    115 下载应将路径穿越文件名写入目标目录内。
    """
    u115 = U115Pan.__new__(U115Pan)
    u115.chunk_size = 8192
    request_utils = _FakeU115RequestUtils(PAYLOAD)
    u115._request_utils = request_utils
    detail = schemas.FileItem(size=len(PAYLOAD), pickcode="pick-code")
    fileitem = schemas.FileItem(
        storage="u115",
        type="file",
        path="/remote/proof.txt",
        name="../proof.txt",
        size=len(PAYLOAD),
    )

    with (
        patch.object(u115, "get_item", return_value=detail),
        patch.object(
            u115,
            "_request_api",
            return_value={"file-id": {"url": {"url": "https://example.invalid/proof.txt"}}},
        ),
        patch(
            "app.modules.filemanager.storages.u115.transfer_process",
            return_value=_noop_progress,
        ),
        patch(
            "app.modules.filemanager.storages.u115.runtime_stop_state.consume_transfer_stop",
            return_value=False,
        ),
    ):
        result = u115.download(fileitem, path=tmp_path)

    expected_path = tmp_path / "proof.txt"
    assert result == expected_path
    assert expected_path.read_bytes() == PAYLOAD
    assert not (tmp_path.parent / "proof.txt").exists()
    assert request_utils.requests == [
        ("https://example.invalid/proof.txt", True),
    ]
