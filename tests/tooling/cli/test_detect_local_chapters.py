"""
用合成灰度帧验证本地重复片段识别、版本修订和配置写入边界。
"""

import json
import random
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.adapters.system import locallibrary as files
from app.application import localrefresh
from app.modules.localmedia import library
from scripts import detect_local_chapters as tool


def _frames(seed, length):
    """
    生成可重放的动态测试帧，不访问真实视频。

    :param seed: 画面序列标识
    :param length: 采样秒数
    :return: 每秒一帧的灰度字节
    """
    return random.Random(seed).randbytes(length * 128)


def _video(number):
    """
    每集前置剧情与彩蛋长度不同，片头片尾的内容相同。

    :param number: 集号
    :return: 240 秒合成视频
    """
    cold = 5 + number
    extra = 8 + number
    return (_frames(number, cold) + _frames(100, 28) + _frames(number + 30, 240 - cold - extra - 52)
            + _frames(200, 24) + _frames(number + 60, extra))


@pytest.fixture
def home(tmp_path, monkeypatch):
    """
    使用真实目录索引，仅模拟配置、探测器和解码器。

    :param tmp_path: 隔离目录
    :param monkeypatch: 替换外部边界
    :yields: 每次独立的目录和合成数据
    """
    # 离线脚本在独立进程运行，不允许测试进程遗留的宿主扫描队列接管临时目录。
    monkeypatch.setattr(localrefresh, "_queue", None)
    root = tmp_path / "media"
    root.mkdir()
    (tmp_path / "media-libraries.json").write_text(json.dumps([
        {"id": "family", "name": "家庭库", "users": [2], "root": str(root)}]))
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(tool, "get_runtime_setting", lambda _: tmp_path)
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: tmp_path)
    monkeypatch.setattr(files, "_probe", lambda *_: {"format": {"duration": "240"}})
    streams = {}
    for number in range(1, 4):
        path = root / f"测试剧.S01E0{number}.mkv"
        path.write_bytes(b"placeholder")
        streams[path] = _video(number)

    def decode(command, **options):
        """
        核验每次采样的输入协议和输出边界，按时间返回测试帧。

        :param command: 参数列表
        :param options: 子进程约束
        :return: 对应采样窗口
        """
        assert command[0] == "ffmpeg" and command[-1] == "pipe:1"
        assert command[command.index("-protocol_whitelist") + 1] == "file"
        assert options["timeout"] == 180 and options["stdin"] == subprocess.DEVNULL
        path = Path(command[command.index("-i") + 1])
        start = int(command[command.index("-ss") + 1])
        length = int(command[command.index("-frames:v") + 1])
        return SimpleNamespace(stdout=streams[path][start * 128:(start + length) * 128])

    monkeypatch.setattr(tool.subprocess, "run", decode)
    yield SimpleNamespace(root=root, output=tmp_path / "media-chapters", streams=streams,
                          args=["--user-id", "2", "--library", "family"])
    library._index.cache_clear()
    files.scan.cache_clear()
    files._nfo.cache_clear()


def test_preview_and_atomic_publish(home, capsys):
    """
    预览不写文件。正式发布按源标识保存，跳过区间避让前情与彩蛋。

    :param home: 合成媒体目录
    :param capsys: 捕获预览
    """
    assert tool.main(home.args) == 0
    preview = capsys.readouterr().out
    assert not home.output.exists() and str(home.root) not in preview
    assert len(preview.splitlines()) == 3
    assert tool.main([*home.args, "--write"]) == 0
    assert len(list(home.output.iterdir())) == 3
    for number, path in enumerate(home.streams, 1):
        source = files.identity("family", path.name)
        target = home.output / (source + ".json")
        stat = path.stat()
        assert target.stat().st_mode & 0o077 == 0
        assert json.loads(target.read_bytes()) == {
            "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
            "intro": [(5 + number) * 1000, (32 + number) * 1000],
            "credits": [(208 - number) * 1000, (231 - number) * 1000],
        }


@pytest.mark.parametrize("scenario", ["static", "black", "unique", "duplicate", "short", "multiple"])
def test_missing_or_ambiguous_evidence_is_skipped(home, scenario):
    """
    静帧、黑场、无重复、整集相同、过短和多处重复都不能成为跳过依据。

    :param home: 合成媒体目录
    :param scenario: 拒绝产生结果的情况
    """
    for number, path in enumerate(home.streams, 1):
        streams = {
            "static": _frames(55, 1) * 240,
            "black": bytes(128 * 240),
            "unique": _frames(number, 240),
            "duplicate": _frames(42, 240),
            "short": _frames(99, 18) + _frames(number, 222),
            "multiple": _frames(90, 23) + _frames(number, 8) + _frames(91, 23) + _frames(number, 186),
        }
        home.streams[path] = streams[scenario]
    assert tool.main([*home.args, "--write"]) == 0
    assert not home.output.exists()


def test_versions_and_seasons_do_not_cast_extra_votes(home):
    """
    同集多版本和跨季重复都不增加当前季的独立样本数。

    :param home: 合成媒体目录
    """
    third = list(home.streams)[-1]
    third.unlink()
    for name in ("测试剧.S01E01.1080p.mkv", "测试剧.S02E01.mkv", "测试剧.S00E02.mkv"):
        path = home.root / name
        path.write_bytes(b"fixture")
        home.streams[path] = _video(4)
    assert tool.main([*home.args, "--write"]) == 0
    assert not home.output.exists()


def test_single_region_and_stale_sample(home):
    """
    只命中片头时不推测片尾。写入前变更的原画不沿用旧结果。

    :param home: 合成媒体目录
    """
    samples = []
    for number, path in enumerate(home.streams, 1):
        home.streams[path] = home.streams[path][:180 * 128] + _frames(number, 60)
        samples.append(tool._sample(home.root, str(number), files.identity("family", path.name), path))
    samples[0].path.write_bytes(b"replacement")
    assert tool._process(samples, home.root, home.output) == 2
    for target in home.output.iterdir():
        assert set(json.loads(target.read_bytes())) == {"size", "mtime_ns", "intro"}


def test_visibility_and_output_boundaries(home):
    """
    拒绝未授权成员、链接输出和目录穿越，不读取媒体目录内伪造的控制文件。

    :param home: 合成媒体目录
    """
    assert tool.main(["--user-id", "3", "--library", "family", "--write"]) == 2
    assert not home.output.exists()
    home.output.symlink_to(home.root)
    assert tool.main([*home.args, "--write"]) == 2
    assert not list(home.root.glob("*.json"))
    with pytest.raises(ValueError):
        tool._publish(home.root, "../invalid", {})
    home.output.unlink()
    home.output.mkdir()
    path = next(iter(home.streams))
    source = files.identity("family", path.name)
    (home.output / (source + ".json")).symlink_to(path)
    with pytest.raises(ValueError):
        tool._publish(home.output, source, {})
    assert path.read_bytes() == b"placeholder"


def test_decode_failure_is_not_a_match(home, monkeypatch):
    """
    解码失败或截断时不产生零填充假阳性。

    :param home: 合成媒体目录
    :param monkeypatch: 模拟解码器意外退出
    """
    monkeypatch.setattr(tool.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(stdout=b""))
    assert tool.main([*home.args, "--write"]) == 0
    assert not home.output.exists()
