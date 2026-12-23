"""
验证 OCR 请求地址和图像输入的转换。
"""

import base64
from unittest.mock import call, patch

from app.adapters.external.ocr import OcrHelper


class _FakeResponse:
    """
    测试用响应对象，模拟 requests.Response 的最小行为。
    """

    def __init__(self, content: bytes = b"", payload: dict = None):
        """
        初始化响应内容与 JSON 载荷。
        """
        self.content = content
        self.payload = payload or {}

    def json(self) -> dict:
        """
        返回测试预设 JSON 内容。
        """
        return self.payload

    def __bool__(self) -> bool:
        """
        模拟 requests.Response 在成功状态下为真。
        """
        return True

def test_ocr_helper_extracts_data_url_as_raw_image_without_downloading_image():
    """
    data:image 地址应解码为原始字节并提交给 OCR 二进制接口。
    """
    image_b64 = base64.b64encode(b"captcha-image").decode()
    image_url = f"data:image/png;base64,{image_b64}"

    with patch("app.adapters.external.ocr.RequestUtils") as request_utils:
        request_utils.return_value.post_res.return_value = _FakeResponse(
            payload={"result": "a8k2"}
        )

        result = OcrHelper().get_captcha_text(image_url=image_url)

    assert result == "a8k2"
    request_utils.return_value.get_res.assert_not_called()
    request_utils.return_value.post_res.assert_called_once()
    assert request_utils.return_value.post_res.call_args.kwargs["data"] == b"captcha-image"


def test_ocr_helper_accepts_injected_runtime_base_url():
    """
    OCR 地址支持由组合根显式注入，并统一补齐接口路径。
    """
    helper = OcrHelper(ocr_base_url="https://ocr.example.test/")

    assert helper._ocr_b64_url == "https://ocr.example.test/captcha/base64"
    assert helper._ocr_image_url == "https://ocr.example.test/captcha/image"


def test_ocr_helper_normalizes_data_url_base64_padding():
    """
    data:image 地址缺少 padding 时应补齐后提交给 OCR 服务。
    """
    image_url = "data:image/jpeg;base64,YWJjZA"

    with patch("app.adapters.external.ocr.RequestUtils") as request_utils:
        request_utils.return_value.post_res.return_value = _FakeResponse(
            payload={"result": "z9k2"}
        )

        result = OcrHelper().get_captcha_text(image_url=image_url)

    assert result == "z9k2"
    request_utils.return_value.get_res.assert_not_called()
    assert request_utils.return_value.post_res.call_args.kwargs["data"] == b"abcd"


def test_ocr_helper_downloads_http_image_and_posts_raw_bytes():
    """
    HTTP 图片地址应由 Agent 端下载后以原始字节提交给 OCR。
    """
    image_url = "https://example.com/captcha.png"

    with patch("app.adapters.external.ocr.RequestUtils") as request_utils:
        request_utils.return_value.get_res.return_value = _FakeResponse(
            content=b"captcha-image"
        )
        request_utils.return_value.post_res.return_value = _FakeResponse(
            payload={"result": "z9k2"}
        )

        result = OcrHelper().get_captcha_text(
            image_url=image_url,
            cookie="sid=abc",
            ua="MoviePilotTest/1.0",
        )

    assert result == "z9k2"
    assert request_utils.call_args_list == [
        call(ua="MoviePilotTest/1.0", cookies="sid=abc"),
        call(content_type="application/octet-stream"),
    ]
    request_utils.return_value.get_res.assert_called_once_with(image_url)
    request_utils.return_value.post_res.assert_called_once_with(
        url="https://movie-pilot.org/captcha/image",
        data=b"captcha-image",
    )


def test_ocr_helper_accepts_raw_image_data_without_base64_encoding():
    """
    直接图片字节应使用二进制 OCR 接口。
    """
    with patch("app.adapters.external.ocr.RequestUtils") as request_utils:
        request_utils.return_value.post_res.return_value = _FakeResponse(
            payload={"result": "z9k2"}
        )

        result = OcrHelper().get_captcha_text(image_data=b"captcha-image")

    assert result == "z9k2"
    assert request_utils.return_value.post_res.call_args.kwargs["data"] == b"captcha-image"
    assert "json" not in request_utils.return_value.post_res.call_args.kwargs


def test_ocr_helper_prefers_raw_image_data_when_both_sources_are_given():
    """
    同时提供地址和原始图片时应避免二次下载并保持原始字节优先。
    """
    with patch("app.adapters.external.ocr.RequestUtils") as request_utils:
        request_utils.return_value.post_res.return_value = _FakeResponse(
            payload={"result": "z9k2"}
        )

        result = OcrHelper().get_captcha_text(
            image_url="https://example.com/captcha.png",
            image_data=b"captcha-image",
        )

    assert result == "z9k2"
    request_utils.return_value.get_res.assert_not_called()
    assert request_utils.return_value.post_res.call_args.kwargs["data"] == b"captcha-image"
