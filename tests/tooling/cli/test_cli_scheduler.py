"""
Lite CLI 的调度 REST 调用、错误提示及已退役工具命令合同。
"""

import json
from collections.abc import Iterator
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner

from app.cli import cli


@pytest.fixture
def http_request() -> Iterator[Mock]:
    """
    只替换本地 HTTP 边界，保留 API 响应处理和终端输出。
    """
    with (
        patch("app.cli._backend_runtime", return_value={}),
        patch("app.cli._runtime_api_token", return_value="cli-test-token"),
        patch("app.cli._http_request") as request,
    ):
        yield request


def _http_response(data: object) -> dict:
    """
    构造现有 REST 接口的标准响应信封。
    """
    payload = {"success": True, "message": "", "data": data}
    return {"status": 200, "json": payload, "text": json.dumps(payload)}


def test_scheduler_list_uses_existing_rest_endpoint(http_request: Mock) -> None:
    """
    调度清单直接读取受 API_TOKEN 保护的已有业务端点，并保留终端列格式。
    """
    http_request.return_value = _http_response([
        {"id": "job-1", "status": "waiting", "next_run": None, "name": "测试任务"},
    ])

    result = CliRunner().invoke(cli, ["scheduler", "list"])

    assert result.exit_code == 0, result.output
    assert result.output == "job-1\twaiting\tNone\t测试任务\n"
    http_request.assert_called_once_with(
        "GET", "/api/v1/dashboard/schedule2",
        headers={"X-API-KEY": "cli-test-token"}, timeout=30.0, runtime={},
    )


def test_scheduler_run_uses_existing_rest_endpoint(http_request: Mock) -> None:
    """
    执行命令使用接口既有 jobid 查询字段，凭据只放在请求头中。
    """
    http_request.return_value = _http_response(None)

    result = CliRunner().invoke(cli, ["scheduler", "run", "job-1"])

    assert result.exit_code == 0, result.output
    assert result.output == "调度任务调用成功（无返回内容）\n"
    http_request.assert_called_once_with(
        "GET", "/api/v1/system/runscheduler2", params={"jobid": "job-1"},
        headers={"X-API-KEY": "cli-test-token"}, timeout=30.0, runtime={},
    )


@pytest.mark.parametrize("command", [["scheduler", "list"], ["scheduler", "run", "job-1"]])
@pytest.mark.parametrize("status, payload, expected", [
    (200, {"success": False, "message": "任务不可用", "data": None}, "任务不可用"),
    (401, {"success": False, "message": "认证失败", "data": None}, "认证失败"),
    (500, {"detail": "服务异常"}, "服务异常"),
    (502, None, "响应格式错误"),
    (200, {"data": []}, "HTTP 200"),
])
def test_scheduler_reports_http_and_business_failures(
    http_request: Mock, command: list[str], status: int, payload: object, expected: str,
) -> None:
    """
    HTTP、认证、业务和损坏信封均返回失败，且不输出整个响应正文。
    """
    http_request.return_value = {"status": status, "json": payload, "text": "large response" * 40000}

    result = CliRunner().invoke(cli, command)

    assert result.exit_code == 1
    assert expected in result.output
    assert "large response" not in result.output
    assert len(result.output) < 200
    http_request.assert_called_once()


@pytest.mark.parametrize("data", [None, {}, "invalid", [None], ["invalid"]])
def test_scheduler_list_rejects_invalid_data(http_request: Mock, data: object) -> None:
    """
    错误类型的数据不能被渲染成成功清单或暴露内部异常。
    """
    http_request.return_value = _http_response(data)

    result = CliRunner().invoke(cli, ["scheduler", "list"])

    assert result.exit_code == 1
    assert "不是任务列表" in result.output


def test_scheduler_list_accepts_empty_list(http_request: Mock) -> None:
    """
    暂时没有调度任务时仍正常退出，不编造内容。
    """
    http_request.return_value = _http_response([])

    result = CliRunner().invoke(cli, ["scheduler", "list"])

    assert result.exit_code == 0
    assert result.output == ""


@pytest.mark.parametrize("command", [["scheduler", "list"], ["scheduler", "run", "job-1"]])
def test_scheduler_requires_local_api_token(http_request: Mock, command: list[str]) -> None:
    """
    未配置 API_TOKEN 时不发送未授权请求。
    """
    with patch("app.cli._runtime_api_token", return_value=""):
        result = CliRunner().invoke(cli, command)

    assert result.exit_code == 1
    assert "API_TOKEN" in result.output
    http_request.assert_not_called()


@pytest.mark.parametrize("command", [
    ["tool", "list"], ["tool", "show", "moviepilot_api"], ["tool", "run", "moviepilot_api"],
])
def test_retired_tool_commands_do_not_send_requests(http_request: Mock, command: list[str]) -> None:
    """
    已退役工具命令从 CLI 目录移除，旧调用明确失败且不触发网络。
    """
    result = CliRunner().invoke(cli, command)

    assert result.exit_code == 2
    assert "No such command 'tool'" in result.output
    http_request.assert_not_called()
