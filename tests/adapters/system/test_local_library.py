"""
本地媒体探测和兼容分片的进程边界。使用固定探测结果，不依赖宿主安装 FFmpeg。
"""

import asyncio
import json
import os
import subprocess
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from threading import BoundedSemaphore, Event
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from app.adapters.system import locallibrary as files


@pytest.fixture
def video(tmp_path, monkeypatch):
    """
    隔离探测与片段索引缓存，仅模拟外部进程返回。

    :param tmp_path: 独立媒体目录
    :param monkeypatch: 代替探测器和转码器
    :return: 临时文件和外部命令桩
    """
    path = tmp_path / "电影 2026.mkv"
    path.write_bytes(b"fixture")
    runner = Mock()
    monkeypatch.setattr(files.subprocess, "run", runner)
    monkeypatch.setattr(files, "conversion_capabilities", lambda: frozenset(
        {"libx264", "scale", "format", "aac", "zscale", "tonemap"}))
    yield path, runner
    files.boundaries.cache_clear()
    files._probe.cache_clear()


def test_probe_profiles_and_revision(video):
    """
    改写源文件后重新识别轨道，兼容档按照视频范围和首音轨变化。

    :param video: 临时电影和探测命令
    """
    path, runner = video
    info = {
        "format": {"duration": "57.125", "bit_rate": "2000000"},
        "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "h264", "color_transfer": "bt709"},
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "tags": {"language": "zho"}},
            {"index": 2, "codec_type": "subtitle", "codec_name": "ass", "disposition": {"forced": 1}},
            {"index": 3, "codec_type": "attachment"},
        ],
        "chapters": [{"start_time": "2.500", "tags": {"title": "正片"}}],
    }
    runner.return_value.stdout = json.dumps(info).encode()
    original = files.source(path, "v")
    assert original.duration_ms == 57125
    assert len(original.streams) == 3
    assert original.streams[-1].is_forced
    assert original.chapters[0].start_ms == 2500
    assert [profile.id for profile in files.compatible(original)] == ["v_remux", "v_auto", "v_720"]
    assert files.source(path, "v") == original
    runner.assert_called_once()
    args = runner.call_args.args[0]
    assert args[args.index("-protocol_whitelist") + 1] == "file"
    assert args[-1] == str(path)
    assert runner.call_args.kwargs["timeout"] == 12
    info["streams"][1]["codec_name"] = "truehd"
    runner.return_value.stdout = json.dumps(info).encode()
    path.write_bytes(b"new")
    assert [row.id for row in files.compatible(files.source(path, "v"))] == ["v_aac", "v_auto", "v_720"]
    assert runner.call_count == 2
    original.streams[0].video_range = "PQ"
    assert [row.id for row in files.compatible(original)] == ["v_auto", "v_720"]


def test_direct_play_survives_probe_failure(video):
    """
    探测超时或原盘文件保留原画，不提供缺少时长的转换档。

    :param video: 临时媒体文件和外部命令
    """
    path, runner = video
    runner.side_effect = subprocess.TimeoutExpired("ffprobe", 12)
    original = files.source(path, "v")
    assert original.id == "v" and original.size == 7 and not files.compatible(original)
    disc = path.rename(path.with_suffix(".iso"))
    assert files.source(disc, "disc").container == "iso"
    runner.assert_called_once()


def test_keyframe_boundaries_and_partial_tail(video):
    """
    复制视频只能使用关键帧，兼容重编码使用固定时长，超长 GOP 直接报告不可用。

    :param video: 临时文件和关键帧探测命令
    """
    path, runner = video
    runner.return_value.stdout = b"0.000,SEI\n\n3.0\n6.36\n12.72\n13.99\n"
    points = files.boundaries(path, 1, 14000, True)
    assert points == (0.0, 6.36, 12.72, 14.0)
    text = files.playlist("stream?itemid=test", points).decode()
    assert "#EXT-X-TARGETDURATION:7" in text
    assert "#EXTINF:1.280000," in text and text.count("&segment=") == 3
    assert files.boundaries(path, 1, 14000, False) == (0, 6, 12, 14)
    runner.assert_called_once()
    with pytest.raises(ValueError, match="关键帧间隔"):
        files.boundaries(path, 2, 60000, True)


@pytest.mark.parametrize(
    ("duration", "points"),
    [
        (12, (0, 0.012)),
        (6000, (0, 6)),
        (6001, (0, 6.001)),
        (12040, (0, 6, 12.04)),
        (12041, (0, 6, 12, 12.041)),
        (18000, (0, 6, 12, 18)),
    ],
)
def test_transcode_preserves_short_tail(duration: int, points: tuple[float, ...]) -> None:
    """
    兼容转码保留完整时长，避免将极短尾音单独交给转码器，同时保留短视频的起点。

    :param duration: 媒体毫秒数
    :param points: 预期的分片秒数边界
    """
    assert files.segment_times(duration) == points


def test_transcode_playlist_merges_audio_padding() -> None:
    """
    二十分钟视频末尾多出的十二毫秒仍在最后一片，清单不再要求额外解码一个无画面的分片。
    """
    points = files.segment_times(1200012)
    assert points[-2:] == (1194, 1200.012)
    text = files.playlist("stream?itemid=test", points).decode()
    assert text.count("#EXTINF:") == 200
    assert text.endswith("#EXTINF:6.012000,\nstream?itemid=test&segment=199.ts\n#EXT-X-ENDLIST\n")


@pytest.mark.parametrize("mode", ["preview", "remux", "aac", "720"])
def test_render_limits_and_timeline(video, mode):
    """
    预览只输出单帧，转换保留相同起点且按模式限制编码范围。

    :param video: 媒体文件和模拟输出
    :param mode: 预览、换封装、只转音频或降到 720p
    """
    path, runner = video
    runner.return_value.stdout = b"data"
    assert files.render(path, 6.36, mode, True, 1.28) == b"data"
    args = runner.call_args.args[0]
    assert runner.call_args.kwargs["timeout"] == 45 and args[-1] == "pipe:1"
    assert args[args.index("-fs") + 1] == "33554432"
    assert args[args.index("-ss") + 1] == "6.36"
    if mode == "preview":
        assert args[args.index("-frames:v") + 1] == "1" and "mjpeg" in args
        return
    assert args[args.index("-output_ts_offset") + 1] == "6.36"
    assert args[args.index("-avoid_negative_ts") + 1] == "disabled"
    assert args[args.index("-t") + 1] == "1.28"
    assert args[args.index("-c:a") + 1] == ("copy" if mode == "remux" else "aac")
    assert args[args.index("-c:v") + 1] == ("libx264" if mode == "720" else "copy")
    assert ("tonemap=" in " ".join(args)) == (mode == "720")


def test_concurrent_render_shares_output_without_blocking_probe(video, monkeypatch):
    """
    同版本同片只执行一次命令，探测名额独立，文件原地替换后重新生成。
    """
    path, runner = video
    entered, waiting, release = Event(), Event(), Event()
    monkeypatch.setattr(files, "_rendered_media", files._RenderedMedia())

    class ObservedFuture(Future):
        """
        通知测试第二个请求已加入第一个渲染任务。
        """

        def result(self, timeout=None):
            """
            按原超时等待，并让测试线程能确定何时放行转码器。
            """
            waiting.set()
            return super().result(timeout)

    def process(command, **_options):
        """
        挂起渲染命令，同时允许探测命令返回。
        """
        if command[0] == "ffprobe":
            return Mock(stdout=b"{}")
        entered.set()
        assert release.wait(5)
        return Mock(stdout=path.read_bytes())

    runner.side_effect = process
    monkeypatch.setattr(files, "Future", ObservedFuture)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(files.render, path, 0, "720")
        try:
            assert entered.wait(5)
            second = executor.submit(files.render, path, 0, "720")
            assert waiting.wait(5)
            assert files._probe(path, 1, 7) == {}
        finally:
            release.set()
        assert first.result(5) == second.result(5) == b"fixture"
    assert runner.call_count == 2
    assert files.render(path, 0, "720") == b"fixture"
    path.write_bytes(b"new fixture")
    assert files.render(path, 0, "720") == b"new fixture"
    assert runner.call_count == 3


def test_cancelled_render_does_not_erase_replacement() -> None:
    """
    最后一人断开后立即重试同一分片，旧任务晚退出也不能清空新任务或写入半片。
    """
    cache = files._RenderedMedia()
    first: Future[None] = Future()
    second: Future[None] = Future()
    entered, retrying, release, finish = Event(), Event(), Event(), Event()

    def original(_job: files.MediaRender) -> bytes:
        """
        模拟断连之后仍返回部分数据的旧进程。

        :param _job: 旧的转码任务
        :return: 不可复用的部分数据
        """
        entered.set()
        assert release.wait(5)
        return b"partial"

    def replacement(_job: files.MediaRender) -> bytes:
        """
        将重试任务保留到旧进程已退出。

        :param _job: 重试的转码任务
        :return: 可供回看复用的完整结果
        """
        retrying.set()
        assert finish.wait(5)
        return b"complete"

    with ThreadPoolExecutor(2) as workers:
        try:
            old = workers.submit(cache.segment, (1,), original, first)
            assert entered.wait(5)
            first.set_result(None)
            new = workers.submit(cache.segment, (1,), replacement, second)
            assert retrying.wait(5)
            release.set()
            with pytest.raises(InterruptedError):
                old.result(timeout=5)
            assert (1,) in cache._running and not cache._cache
        finally:
            release.set()
            finish.set()
        assert new.result(timeout=5) == b"complete"
    second.set_result(None)
    assert cache.run((1,), lambda: b"unexpected") == b"complete"
    assert not cache._running


@pytest.mark.parametrize("leave_first", [True, False])
def test_render_cancellation_preserves_other_clients(leave_first: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    两个用户只启动一次编码，先后任意一人离开都不影响另一个人。

    :param leave_first: 是否由最先发起请求的成员离开
    :param monkeypatch: 观察请求确实已加入当前任务
    """
    first: Future[None] = Future()
    second: Future[None] = Future()
    cache = files._RenderedMedia()
    entered, joined, release = Event(), Event(), Event()
    original = files.MediaRender.join

    def join(job: files.MediaRender, signal: Future[None] | None) -> bool:
        """
        只在第二个请求已登记后发出通知。

        :param job: 仍在生成的任务
        :param signal: 第二人的断开信号
        :return: 实际的加入结果
        """
        result = original(job, signal)
        if result:
            joined.set()
        return result

    def build(job: files.MediaRender) -> bytes:
        """
        保持输出到其中一人离开并确认没有误杀。

        :param job: 两个请求共用的任务
        :return: 唯一一次生成的完整数据
        """
        entered.set()
        assert release.wait(5)
        job.check()
        return b"segment"

    monkeypatch.setattr(files.MediaRender, "join", join)
    unused = Mock(return_value=b"unexpected")
    with ThreadPoolExecutor(2) as workers:
        try:
            leader = workers.submit(cache.segment, (1,), build, first)
            assert entered.wait(5)
            follower = workers.submit(cache.segment, (1,), unused, second)
            assert joined.wait(5)
            if leave_first:
                first.set_result(None)
            else:
                second.set_result(None)
                with pytest.raises(InterruptedError):
                    follower.result(timeout=2)
        finally:
            release.set()
        assert leader.result(timeout=5) == b"segment"
        if leave_first:
            assert follower.result(timeout=5) == b"segment"
    unused.assert_not_called()


@pytest.mark.parametrize("failure", ["before", "launch", "running", "timeout", "exit"])
def test_render_process_cleanup(failure: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    在启动前、启动中、读取中断连或遇到超时和非零退出时，回收进程且不返回残片。

    :param failure: 失败的阶段或原因
    :param monkeypatch: 将子进程替换为可触发回调的对象
    """
    signal: Future[None] = Future()
    job = files.MediaRender(signal)
    process = Mock(returncode=1 if failure == "exit" else 0)
    manager = Mock()
    manager.__enter__ = Mock(return_value=process)
    manager.__exit__ = Mock(return_value=False)

    def launch(*_args, **_kwargs):
        """
        在进程句柄交给任务前模拟断开。

        :param _args: 发给子进程的命令
        :param _kwargs: 进程输出和工作目录选项
        :return: 具有上下文退出检查的子进程
        """
        if failure == "launch":
            signal.set_result(None)
        return manager

    def read(timeout: float) -> tuple[bytes, None]:
        """
        在读取过程中模拟超时或断开。

        :param timeout: 透传的原有转码超时
        :return: 不应交付的部分输出
        """
        assert timeout == 45
        if failure == "timeout":
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        if failure == "running":
            signal.set_result(None)
            process.kill.assert_called_once()
        return b"partial", None

    monkeypatch.setattr(subprocess, "Popen", launch)
    process.communicate.side_effect = read
    if failure == "before":
        signal.set_result(None)
    expected = {"timeout": subprocess.TimeoutExpired, "exit": subprocess.CalledProcessError}
    with pytest.raises(expected.get(failure, InterruptedError)):
        job.run(["ffmpeg"], None, 45)
    if failure == "before":
        manager.__enter__.assert_not_called()
    else:
        manager.__exit__.assert_called_once()
        if failure != "exit":
            assert process.kill.called
    if failure in {"before", "launch"}:
        process.communicate.assert_not_called()


def test_render_cache_releases_idle_entries_in_expiry_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    先命中的旧条目仍按生成时间过期，回看不续期，最后一项释放后停止唤醒。

    :param monkeypatch: 控制单调时间并捕获主循环投递
    """
    clock = Mock(return_value=1.0)
    loop = Mock()
    monkeypatch.setattr(files, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(files, "main_loop_registry", SimpleNamespace(current=loop))
    cache = files._RenderedMedia()
    build = Mock(side_effect=[b"first", b"next", b"new"])
    member: ContextVar[str | None] = ContextVar("member", default=None)
    token = member.set("viewer")
    try:
        assert cache.run((1,), build) == b"first"
    finally:
        member.reset(token)
    queued = loop.call_soon_threadsafe.call_args
    assert queued.kwargs["context"].run(member.get) is None
    queued.args[0](*queued.args[1:])
    assert loop.call_later.call_args.args[0] == 20
    clock.return_value = 5.0
    assert cache.run((2,), build) == b"next"
    assert cache.run((1,), build) == b"first"
    assert cache._bytes == 9 and loop.call_soon_threadsafe.call_count == 1
    clock.return_value = 21.0
    _, tick, owner = loop.call_later.call_args.args
    tick(owner)
    assert list(cache._cache) == [(2,)] and cache._bytes == 4
    assert loop.call_later.call_args.args[0] == 4
    clock.return_value = 25.0
    tick(owner)
    assert not cache._cache and cache._bytes == 0 and loop.call_later.call_count == 2
    assert cache.run((1,), build) == b"new" and loop.call_soon_threadsafe.call_count == 2


def test_render_cache_loop_replacement_and_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    未启动、投递瞬间关闭和重启均不影响取流，过时的回调不干扰新循环。

    :param monkeypatch: 模拟宿主主循环的变更
    """
    clock = Mock(return_value=1.0)
    registry = SimpleNamespace(current=None)
    monkeypatch.setattr(files, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(files, "main_loop_registry", registry)
    cache = files._RenderedMedia(byte_limit=4)
    assert cache.run((0,), lambda: b"init") == b"init"
    clock.return_value = 22.0
    first = registry.current = Mock()
    first.call_soon_threadsafe.side_effect = RuntimeError("loop closed")
    assert cache.run((0,), lambda: b"a") == b"a" and cache._bytes == 1
    first.call_soon_threadsafe.side_effect = None
    assert cache.run((1,), lambda: b"b") == b"b"
    assert first.call_soon_threadsafe.call_count == 2
    second = registry.current = Mock()
    assert cache.run((2,), lambda: b"c") == b"c"
    clock.return_value = 43.0
    for loop, expected in ((first, 3), (second, 0)):
        callback, owner = loop.call_soon_threadsafe.call_args.args
        callback(owner)
        assert cache._bytes == expected
        loop.call_later.assert_not_called()


@pytest.mark.asyncio
async def test_render_cache_expires_without_new_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    通过真实工作线程投递到事件循环，无需下一次请求即可收回媒体数据。

    :param monkeypatch: 隔离宿主登记并缩短测试中的存活时间
    """
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(files, "main_loop_registry", SimpleNamespace(current=loop))
    monkeypatch.setattr(files, "_RENDER_TTL", 0.025)
    cache = files._RenderedMedia()
    result = await asyncio.to_thread(cache.run, (1,), lambda: b"media")
    async with asyncio.timeout(3):
        while cache._bytes:
            await asyncio.sleep(0.01)
    assert not cache._cache and not cache._running and result == b"media"


def test_render_queue_timeout_and_byte_limit(video, monkeypatch):
    """
    饱和时不创建进程，替换失效数据时保持累计字节数限制。
    """
    path, runner = video
    cache = files._RenderedMedia()
    monkeypatch.setattr(files, "_rendered_media", cache)
    monkeypatch.setattr(files, "_PROCESS_WAIT", 0)
    monkeypatch.setattr(files, "_RENDER_BYTES", 5)
    slots = BoundedSemaphore(1)
    monkeypatch.setattr(files, "_RENDER_SLOTS", slots)
    with slots, pytest.raises(TimeoutError):
        files.render(path, 0, "720")
    runner.assert_not_called()
    runner.return_value.stdout = b"part"
    for position in (0, 6, 0):
        assert files.render(path, position, "720") == b"part"
    assert runner.call_count == 3 and cache._bytes == 4


def test_ffmpeg_build_features_control_hdr_profiles(tmp_path, monkeypatch):
    """
    最小 FFmpeg 无法色调映射时隐藏 HDR 档位，替换程序后重新校验可用滤镜。

    :param tmp_path: 独立程序目录
    :param monkeypatch: 模拟两种不同的服务器构建
    """
    binary = tmp_path / "ffmpeg"
    binary.touch()
    runner = Mock()
    monkeypatch.setattr(files.subprocess, "run", runner)
    monkeypatch.setattr(files.shutil, "which", lambda _: str(binary))
    runner.return_value.stdout = b" V....D libx264\n A....D aac\n .. format\n .. scale\n .S tonemap\n"
    video = files.MediaServerMediaStream(type="video", codec="hevc", video_range="PQ")
    source = files.MediaServerMediaSource(id="fixture", duration_ms=12000, streams=[video])
    try:
        assert files.compatible(source) == []
        video.video_range = "SDR"
        assert [item.id for item in files.compatible(source)] == ["fixture_auto", "fixture_720"]
        assert runner.call_count == 3
        video.video_range = "HLG"
        runner.return_value.stdout += b" .S zscale\n"
        newer = binary.stat().st_mtime_ns + 2000000000

        os.utime(binary, ns=(newer, newer))
        assert [item.id for item in files.compatible(source)] == ["fixture_auto", "fixture_720"]
        monkeypatch.setattr(files.shutil, "which", lambda _: None)
        assert not files.compatible(source)
    finally:
        files._ffmpeg_capabilities.cache_clear()


def test_hdr_transfer_from_first_decoded_frames(video):
    """
    容器未标明传递特性时对高位深片源按帧补探，失败仍保留原始轨道。

    :param video: 高位深视频和命令桩
    """
    path, runner = video
    stream = {"codec_type": "video", "pix_fmt": "yuv420p10le", "color_space": "bt2020nc"}
    metadata = Mock(stdout=json.dumps({"streams": [stream]}).encode())
    runner.side_effect = [metadata, Mock(stdout=b'{"frames":[{"color_transfer":"smpte2084"}]}'),
                          metadata, subprocess.TimeoutExpired("ffprobe", 6)]
    assert files.source(path, "v").streams[0].video_range == "PQ"
    assert "%+#12" in runner.call_args.args[0]
    path.write_bytes(b"updated version")
    fallback = files.source(path, "v")
    assert fallback.streams[0].type == "video" and fallback.streams[0].video_range is None


def test_subtitle_render_uses_fixed_filter_path(video, monkeypatch):
    """
    字幕文件名不能流入滤镜表达式，分片合成按完整时间轴处理并及时回收临时文件。

    :param video: 测试路径和外部命令
    :param monkeypatch: 可用渲染器
    """
    path, runner = video
    monkeypatch.setattr(files, "conversion_capabilities", lambda: {"setpts", "ass", "overlay"})
    track = path.with_name("标题,[]'12.zh.srt")
    track.write_bytes(b"text")
    original = files.MediaServerMediaSource(id="v", streams=[
        files.MediaServerMediaStream(type="video", index=0),
        files.MediaServerMediaStream(type="subtitle", index=1, codec="ass"),
        files.MediaServerMediaStream(type="subtitle", index=2, codec="hdmv_pgs_subtitle"),
        files.MediaServerMediaStream(type="subtitle", index=3, codec="unknown"),
    ])
    external, embedded, bitmap = files.burn_tracks(path, original, [track])
    assert external.profile != embedded.profile
    assert bitmap.bitmap and not embedded.bitmap
    runner.side_effect = [Mock(stdout=b"Dialogue: 0"), Mock(stdout=b"ts"),
                          Mock(stdout=b"Dialogue: 1"), Mock(stdout=b"ts"), Mock(stdout=b"ts")]
    try:
        for burn in (external, external, embedded, bitmap):
            assert files.render(path, 6, "720", burn=burn) == b"ts"
        assert runner.call_count == 5
        external_cmd, command, embedded_cmd, _, overlay = runner.call_args_list
        assert "srt" in external_cmd.args[0] and "0:1" in embedded_cmd.args[0]
        assert track.name not in str(command.args[0])
        assert "setpts=PTS+6/TB,ass=captions.ass,setpts=PTS-6/TB" in " ".join(command.args[0])
        assert not (path.parent / command.kwargs["cwd"]).exists()
        assert "[0:2]overlay" in " ".join(overlay.args[0])
        assert "1150k" in files._video_options("480", False, 0, None)
        runner.side_effect = [Mock(stdout=b"")]
        with pytest.raises(ValueError, match="字幕"):
            files._captions(track, None, 0, 4)
    finally:
        files._captions.cache_clear()


def test_detected_chapter_bounds_and_precedence(video, monkeypatch):
    """
    片头片尾标记必须对应同一文件，不跨越既有章节或替换片源自己的片头提示。

    :param video: 模拟剧集版本
    :param monkeypatch: 使用测试目录的检测结果
    """
    path, _ = video
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: path.parent)
    root = path.parent / "media-chapters"
    root.mkdir()
    identity = files.identity("version")
    record = root / (identity + ".json")
    stamp = {"size": path.stat().st_size, "mtime_ns": path.stat().st_mtime_ns}
    record.write_text(json.dumps({**stamp, "intro": [1000, 12000], "credits": [85000, 99000]}))
    source = files.MediaServerMediaSource(id=identity, duration_ms=100000)
    files.apply_detected_chapters(path, source)
    assert [(row.start_ms, row.title) for row in source.chapters] == [
        (1000, "片头"), (12000, "正片"), (85000, "片尾"), (99000, "片尾结束")]
    source.chapters = [files.MediaServerChapter(start_ms=500, title="OP"),
                       files.MediaServerChapter(start_ms=90000, title="彩蛋")]
    files.apply_detected_chapters(path, source)
    assert len(source.chapters) == 2
    source.chapters = []
    record.write_text(json.dumps({**stamp, "intro": [0, 60000], "credits": [-1, 95000]}))
    files.apply_detected_chapters(path, source)
    assert not source.chapters
    assert files._window([0, True], 100000, True) is None
    assert files._window(None, 100000, False) is None
    record.write_text(json.dumps({**stamp, "intro": [1000, 12000]}))
    path.write_bytes(b"replacement")
    files.apply_detected_chapters(path, source)
    assert not source.chapters
    record.write_text("{")
    assert not files._chapter_record(identity, path)
    assert not files._chapter_record("bad", path)


def test_smb_input_wakes_idle_reader(video, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    没有后续定位请求时，由结束信号唤醒回环读者并释放句柄，不依赖短超时轮询。

    :param video: 测试文件路径与隔离命令桩
    :param monkeypatch: 绑定测试共享并观察真实等待结果
    """
    from io import BytesIO
    from select import select
    from threading import Event

    from app.adapters.system import mediainput, readonlystorage
    from app.schemas.file import FileItem
    from app.schemas.system import StorageConf

    path, _ = video
    handle = BytesIO(b"test")
    item = FileItem(storage="nas", path=str(path), name=path.name, size=4, type="file")
    reader = SimpleNamespace(get_file_item_strict=lambda *_: item, open_file_stream=lambda _: (handle, 4))
    monkeypatch.setattr(readonlystorage, "_accounts", lambda: [StorageConf(id="nas", type="smb")])
    monkeypatch.setattr(readonlystorage, "_reader", lambda: reader)
    waiting = Event()
    signals = []

    def observe(inputs, outputs, errors):
        """
        不额外连接监听端口，仅为测试失败设置截止时间。
        """
        waiting.set()
        ready = select(inputs, outputs, errors, 3)
        signals.extend(ready[0])
        return ready

    monkeypatch.setattr(mediainput, "select", SimpleNamespace(select=observe))
    directory = readonlystorage.StorageDirectory("nas", "smb", path.parent)
    with mediainput.smb_input(directory, path):
        assert waiting.wait(3)
    assert handle.closed and len(signals) == 1 and signals[0].fileno() == -1


def test_smb_input_seek_interrupts_slow_receiver(video, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    旧请求只消费一个字节后停止读取，新的片尾定位仍须完成且不能预读整份文件。

    :param video: 测试文件路径与隔离命令桩
    :param monkeypatch: 注入只读共享流
    """
    from contextlib import closing
    from http.client import HTTPConnection
    from io import BytesIO
    from socket import SO_RCVBUF, SOL_SOCKET
    from urllib.parse import urlsplit

    from app.adapters.system import readonlystorage
    from app.adapters.system.mediainput import smb_input
    from app.schemas.file import FileItem
    from app.schemas.system import StorageConf

    path, _ = video
    size = 8 * 1024 * 1024
    handle = BytesIO(b"A" * (size - 3) + b"end")
    positions = []

    def seek(offset):
        """
        记录新请求定位前的读取位置，不用固定休眠推测背压。
        """
        positions.append(handle.tell())
        return handle.seek(offset)

    stream = SimpleNamespace(read=handle.read, seek=seek, close=handle.close)
    item = FileItem(storage="nas", path=str(path), name=path.name, size=size, type="file")
    reader = SimpleNamespace(get_file_item_strict=lambda *_: item, open_file_stream=lambda _: (stream, size))
    monkeypatch.setattr(readonlystorage, "_accounts", lambda: [StorageConf(id="nas", type="smb")])
    monkeypatch.setattr(readonlystorage, "_reader", lambda: reader)
    directory = readonlystorage.StorageDirectory("nas", "smb", path.parent)
    with smb_input(directory, path) as url:
        target = urlsplit(url)
        with closing(HTTPConnection(target.hostname, target.port, timeout=3)) as slow:
            slow.connect()
            slow.sock.setsockopt(SOL_SOCKET, SO_RCVBUF, 16 * 1024)
            slow.request("GET", target.path)
            with slow.getresponse() as first:
                assert first.status == 200 and first.read(1) == b"A"
                with closing(HTTPConnection(target.hostname, target.port, timeout=3)) as jump:
                    jump.request("GET", target.path, headers={"Range": f"bytes={size-3}-"})
                    with jump.getresponse() as last:
                        assert last.status == 206 and last.read() == b"end"
    assert positions[0] == 0 and 0 < positions[1] < size and handle.closed


@pytest.mark.parametrize("support", ["native", "missing", "rejected", "disabled"])
def test_linux_input_limits_unsent_bytes(monkeypatch: pytest.MonkeyPatch, support: str) -> None:
    """
    Linux 优先限制未发送的字节。选项缺失或系统拒绝时不再把总发送缓冲压到 16 KiB。

    :param monkeypatch: 隔离平台选项，不修改系统套接字
    :param support: 正常支持、缺少选项、只拒绝首选项或拒绝所有调整
    """
    import socket

    from app.adapters.system import mediainput

    options = SimpleNamespace(IPPROTO_TCP=socket.IPPROTO_TCP, SOL_SOCKET=socket.SOL_SOCKET, SO_SNDBUF=socket.SO_SNDBUF)
    if support != "missing":
        options.TCP_NOTSENT_LOWAT = 25
    monkeypatch.setattr(mediainput, "_LINUX_INPUT", True)
    monkeypatch.setattr(mediainput, "socket", options)
    connection = Mock(spec=socket.socket)
    if support in ("rejected", "disabled"):
        connection.setsockopt.side_effect = [OSError(), OSError() if support == "disabled" else None]
    mediainput._limit_read_ahead(connection)
    expected = [] if support == "missing" else [call(socket.IPPROTO_TCP, 25, 16 * 1024)]
    if support != "native":
        expected.append(call(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024))
    assert connection.setsockopt.call_args_list == expected


@pytest.mark.parametrize("can_tune", [True, False])
def test_smb_input_seeks_and_closes(video, monkeypatch: pytest.MonkeyPatch, can_tune: bool) -> None:
    """
    只通过临时回环地址访问已确认的共享文件，验证跳转、片尾、错误路径及异常退出清理。

    :param video: 与共享文件同名的宿主文件和命令桩
    :param monkeypatch: 隔离存储实例与共享句柄
    :param can_tune: 操作系统是否允许调整回环发送缓冲
    """
    from http.client import HTTPConnection
    from io import BytesIO
    from socket import SO_SNDBUF, SOL_SOCKET, socket
    from urllib.parse import urlsplit

    from app.adapters.system import mediainput, readonlystorage
    from app.adapters.system.mediainput import smb_input
    from app.schemas.file import FileItem
    from app.schemas.system import StorageConf

    path, runner = video
    options = []
    original = socket.setsockopt

    def configure(connection, level, option, value, *args):
        """
        模拟系统不支持调整发送缓冲，同时保留真实回环连接和其他套接字选项。
        """
        if level == SOL_SOCKET and option == SO_SNDBUF:
            options.append(value)
            if not can_tune:
                raise OSError("系统保留默认发送缓冲")
        return original(connection, level, option, value, *args)

    # 验证非 Linux 平台仍使用原缓冲大小，拒绝调整也不影响回环路径和字节范围校验。
    monkeypatch.setattr(mediainput, "_LINUX_INPUT", False)
    monkeypatch.setattr(socket, "setsockopt", configure)
    handle = BytesIO(b"0123456789")
    directory = readonlystorage.StorageDirectory("nas", "smb", path.parent)
    item = FileItem(storage="nas", path=str(path), name=path.name, size=10, type="file")
    reader = SimpleNamespace(get_file_item_strict=lambda *_: item, open_file_stream=lambda _: (handle, 10))
    monkeypatch.setattr(readonlystorage, "_accounts", lambda: [StorageConf(id="nas", type="smb")])
    monkeypatch.setattr(readonlystorage, "_reader", lambda: reader)
    with pytest.raises(ValueError, match="退出"), smb_input(directory, path) as url:
        target = urlsplit(url)
        assert target.hostname == "127.0.0.1" and path.name not in url
        client = HTTPConnection(target.hostname, target.port, timeout=2)
        client.request("GET", "/other")
        assert client.getresponse().status == 404
        for header, status, expected in [("bytes=7-", 206, b"789"), ("bytes=1-2", 206, b"12"), ("bytes=10-", 416, None)]:
            client.request("GET", target.path, headers={"Range": header})
            response = client.getresponse()
            assert response.status == status
            if expected:
                assert response.read() == expected
        client.close()
        raise ValueError("退出")
    assert options == [16 * 1024, 16 * 1024]
    assert handle.closed
    runner.side_effect = subprocess.TimeoutExpired("ffmpeg", 45)
    with pytest.raises(subprocess.TimeoutExpired):
        files.render(path, 60, "720", remote=directory)
    command = runner.call_args.args[0]
    assert str(path) not in command and command[command.index("-protocol_whitelist") + 1] == "http,tcp"


def test_card_poster_dimensions_and_revision(tmp_path, monkeypatch):
    """
    大海报请求仅在版本不变时复用，文件改写、旧客户端、软链接和小图片保持原取流逻辑。

    :param tmp_path: 隔离的本地分库
    :param monkeypatch: 统计解码次数
    """
    from io import BytesIO

    from PIL import Image

    root = tmp_path.resolve()
    monkeypatch.setattr(files.artwork_cache, "get_runtime_setting", lambda _: root)
    folder = files.LocalFolder(id="test", name="海报", root=root)
    source = root / "poster.jpg"
    image = Image.effect_noise((1400, 2100), 45).convert("RGB")
    image.save(source, quality=90)
    resize = Mock(wraps=files._resize_poster)
    monkeypatch.setattr(files, "_resize_poster", resize)
    result = files.poster_image(folder, source, 768)
    assert result and len(result) < source.stat().st_size
    assert Image.open(BytesIO(result)).size == (768, 1152)
    assert files.poster_image(folder, source, 768) == result and resize.call_count == 1
    image.save(source, quality=87)
    assert files.poster_image(folder, source, 768) != result and resize.call_count == 2
    link = root / "link.jpg"
    link.symlink_to(source)
    assert files.poster_image(folder, link, 768) is None
    assert files.poster_image(folder, source, 22) is None
    source.write_bytes(b"small")
    assert files.poster_image(folder, source, 768) is None


def test_smb_render_rechecks_identity_and_revision(video, monkeypatch):
    """
    相同共享分片可共享，并重新核对实例、版本、范围和可读性，转码过程中变更不得写入缓存。

    :param video: 视频路径和隔离命令桩
    :param monkeypatch: 模拟按次查询的存储和转换器
    """
    from app.adapters.system import readonlystorage
    from app.schemas.file import FileItem
    from app.schemas.system import StorageConf

    path, _ = video
    account = StorageConf(id="nas", type="smb", config={"share": "A"})
    directory = readonlystorage.StorageDirectory("nas", "smb", path.parent)
    item = FileItem(storage="nas", type="file", name=path.name, path=str(path), size=900,
                    modify_time_ns=50, change_time_ns=10)
    reader = Mock()
    reader.get_file_item_strict.return_value = item
    monkeypatch.setattr(readonlystorage, "_accounts", lambda: [account])
    monkeypatch.setattr(readonlystorage, "_reader", lambda: reader)
    monkeypatch.setattr(files, "_rendered_media", files._RenderedMedia())
    process = Mock(return_value=b"content")
    monkeypatch.setattr(files, "_render_process", process)
    for _ in range(2):
        assert files.render(path, 0, "720", remote=directory) == b"content"
    assert process.call_count == 1
    files.render(path, 0, "480", remote=directory)
    files.render(path, 6, "720", remote=directory)
    item.change_time_ns = 11
    files.render(path, 0, "720", remote=directory)
    account.config = {"share": "B"}
    files.render(path, 0, "720", remote=directory)
    assert process.call_count == 5
    reader.get_file_item_strict.return_value = None
    with pytest.raises(OSError):
        files.render(path, 0, "720", remote=directory)
    reader.get_file_item_strict.side_effect = [item, item.model_copy(update={"size": 1000}), item, item]
    with pytest.raises(OSError, match="共享文件已变化"):
        files.render(path, 12, "720", remote=directory)
    files.render(path, 12, "720", remote=directory)
    assert process.call_count == 7


def test_warm_artwork_after_directory_commit(tmp_path, monkeypatch):
    """
    在已落盘的清单上预热，重启后只读磁盘缩略图，损坏、配置变化和停止都可安全处理。

    :param tmp_path: 隔离的配置及图片目录
    :param monkeypatch: 注入缓存根路径和解码计数器
    """
    from io import BytesIO

    from PIL import Image

    root = tmp_path.resolve() / "media"
    root.mkdir()
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: tmp_path)
    monkeypatch.setattr(files.artwork_cache, "get_runtime_setting", lambda _: tmp_path)
    folder = files.LocalFolder(id="warm", name="电影", root=root)
    config = tmp_path / "media-libraries.json"
    config.write_text(json.dumps([dict(id="warm", name="电影", root=str(root))]))
    revision, _ = files._read_settings(config)
    path = root / "Film-poster.jpg"
    Image.effect_noise((1400, 2100), 45).convert("RGB").save(path, quality=95)
    tree = files._DirectoryTree(root)
    tree.refresh(calibrate=True)
    manifest = tree.checkpoint()
    assert files.warm_artwork(folder, manifest, revision, lambda: True) == 0
    assert files.warm_artwork(folder, manifest, "outdated", lambda: False) == 0
    with monkeypatch.context() as patch:
        patch.setattr(files.shutil, "which", lambda _: None)
        opened = Mock(wraps=Image.open)
        patch.setattr(Image, "open", opened)
        assert files.warm_artwork(folder, manifest, revision, lambda: False) == 3
        assert files.warm_artwork(folder, manifest, revision, lambda: False) == 0
        opened.assert_called_once()
    resize = Mock(wraps=files._resize_poster)
    monkeypatch.setattr(files, "_resize_poster", resize)
    for width in (512, 768, 1280):
        result = files.poster_image(folder, path, width)
        assert Image.open(BytesIO(result)).width == width
    resize.assert_not_called()
    monkeypatch.setattr(files, "_artwork_cache", files._RenderedMedia())
    for cached in (tmp_path / "cache/local-artwork").rglob("*.thumb"):
        cached.write_bytes(b"broken")
    assert files.poster_image(folder, path, 768)
    resize.assert_called_once()


def test_artwork_cache_budget(tmp_path, monkeypatch):
    """
    预热不驱逐现有图片，前台新图在分区预算内置换旧图。

    :param tmp_path: 独立缓存分区
    :param monkeypatch: 缩小分区限额并隔离预热状态
    """
    cache = files.artwork_cache
    monkeypatch.setattr(cache, "_DEFERRED", OrderedDict())
    monkeypatch.setattr(cache, "_BUCKET_BYTES", 100)
    old, new = tmp_path / "old.thumb", tmp_path / "new.thumb"
    assert cache.save(old, b"a" * 40, warm=True)
    assert not cache.save(new, b"b" * 40, warm=True)
    assert cache.deferred(new)
    assert cache.read(old) == b"a" * 40
    assert cache.save(new, b"b" * 40, warm=False)
    assert not old.exists() and cache.read(new) == b"b" * 40
    assert not cache.deferred(new)


def test_large_artwork_only_uses_available_space(tmp_path, monkeypatch):
    """
    大档缩略图有空间时才落盘。空间不足时即使前台访问也不驱逐其他卡片。

    :param tmp_path: 独立缓存分区
    :param monkeypatch: 限制可用空间
    """
    cache = files.artwork_cache
    data = b"a" * (2 * 1024 * 1024 + 1)
    monkeypatch.setattr(cache, "_BUCKET_BYTES", len(data) + 32)
    old, new = tmp_path / "old.thumb", tmp_path / "new.thumb"
    assert cache.save(old, b"b", warm=True)
    assert not cache.save(new, data, warm=False)
    assert cache.read(old) == b"b"
    old.unlink()
    assert cache.save(new, data, warm=True)
    assert cache.read(new) == data
    with new.open("ab") as handle:
        handle.truncate(5 * 1024 * 1024 + 33)
    assert cache.read(new) is None


def test_full_bucket_skips_repeated_source_reads(tmp_path, monkeypatch):
    """
    同一图片版本放不下时下一轮不读原图。源版本更新或分区清空后会重新预热。

    :param tmp_path: 本地媒体和缓存根目录
    :param monkeypatch: 隔离容量提示并记录原图打开次数
    """
    cache = files.artwork_cache
    monkeypatch.setattr(cache, "_DEFERRED", OrderedDict())
    monkeypatch.setattr(cache, "_BUCKET_BYTES", 100)
    monkeypatch.setattr(files, "get_runtime_setting", lambda _: tmp_path)
    monkeypatch.setattr(cache, "get_runtime_setting", lambda _: tmp_path)
    root = tmp_path.resolve() / "media"
    root.mkdir()
    folder = files.LocalFolder(id="warm", name="电影", root=root)
    config = tmp_path / "media-libraries.json"
    config.write_text(json.dumps([dict(id="warm", name="电影", root=str(root))]))
    revision, _ = files._read_settings(config)
    path = root / "Film-poster.jpg"
    path.write_bytes(b"\xff\xd8\xff" + bytes(150000))
    tree = files._DirectoryTree(root)
    tree.refresh(calibrate=True)
    manifest = tree.checkpoint()
    for width in (512, 768, 1280):
        target = cache.location(files._poster_key(folder, path, files._stamp(path.stat())), width)
        assert cache.save(target.with_name("old.thumb"), b"a" * 60, warm=True)
    source = Mock(wraps=files._poster_source)
    monkeypatch.setattr(files, "_poster_source", source)
    monkeypatch.setattr(files, "_poster_variants", Mock(return_value={768: b"small"}))
    assert files.warm_artwork(folder, manifest, revision, lambda: False) == 0
    assert files.warm_artwork(folder, manifest, revision, lambda: False) == 0
    source.assert_called_once()
    assert set(files._missing_artwork("changed", (512, 768, 1280), set())) == {512, 768, 1280}
    for old in (tmp_path / "cache/local-artwork").rglob("old.thumb"):
        old.unlink()
    assert files.warm_artwork(folder, manifest, revision, lambda: False) == 1
    assert source.call_count == 2


def test_poster_variants_release_each_bitmap(monkeypatch):
    """
    各档位由同一张原图直接生成。确认生成下一档前释放上一个位图，并在编码失败时同样释放。

    :param monkeypatch: 记录 Pillow 真实缩放及释放顺序
    """
    from io import BytesIO

    from PIL import Image

    source = BytesIO()
    Image.effect_noise((1400, 2100), 40).convert("RGB").save(source, format="JPEG", quality=95)
    data = source.getvalue()
    monkeypatch.setattr(files.shutil, "which", lambda _: None)
    original = Image.Image.resize
    sizes = []
    buffers = []

    def resize(image, size, *args, **kwargs):
        """
        包装真实缩放并保留对象引用，验证像素已在下一次分配前显式释放。
        """
        if buffers:
            with pytest.raises(ValueError, match="closed"):
                buffers[-1].getpixel((0, 0))
        frame = original(image, size, *args, **kwargs)
        sizes.append((image.size, size))
        buffers.append(frame)
        return frame

    monkeypatch.setattr(Image.Image, "resize", resize)
    variants = files._poster_variants(data, (768, 512, 1280), lambda: False)
    assert sizes == [((1400, 2100), (width, width * 3 // 2)) for width in (1280, 768, 512)]
    assert set(variants) == {512, 768, 1280}
    with pytest.raises(ValueError, match="closed"):
        buffers[-1].getpixel((0, 0))
    monkeypatch.setattr(Image.Image, "save", Mock(side_effect=OSError("encode")))
    assert files._poster_variants(data, (768,), lambda: False) == {}
    with pytest.raises(ValueError, match="closed"):
        buffers[-1].getpixel((0, 0))


@pytest.mark.parametrize("size,quality", [((1536, 2305), 94), ((2401, 3599), 97)])
def test_poster_vips_uses_only_pipes(monkeypatch, size, quality):
    """
    普通和大幅 JPEG 都由 libvips 逐档处理，同一份压缩数据走管道，宿主不解码像素。

    :param monkeypatch: 注入输出并禁止宿主展开位图
    :param size: 用于验证奇数边长舍入的原图宽高
    :param quality: 对应的 JPEG 质量
    """
    from io import BytesIO

    from PIL import Image, JpegImagePlugin

    source = BytesIO()
    Image.effect_noise(size, 40).convert("RGB").save(source, format="JPEG", quality=90)
    data = source.getvalue()
    outputs = {}
    for width in (1280, 768, 512):
        image = BytesIO()
        Image.new("RGB", (width, round(width * size[1] / size[0]))).save(image, format="JPEG")
        outputs[width] = image.getvalue()
    monkeypatch.setattr(files.shutil, "which", lambda binary: "/tools/vips" if binary == "vips" else None)
    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "load", Mock(side_effect=AssertionError("宿主只读文件头")))
    monkeypatch.setattr(Image.Image, "resize", Mock(side_effect=AssertionError("宿主不缩放")))

    def command(argv, **kwargs):
        """
        校验每档从原图直接缩放，按原始宽高计算两个轴的比例。
        """
        assert argv[:3] == ["/tools/vips", "resize", "stdin[access=sequential,fail-on=error]"]
        assert argv[3] == f".jpg[Q={quality},strip,optimize-coding,subsample-mode=off]"
        width = round(float(argv[4]) * size[0])
        assert float(argv[argv.index("--vscale") + 1]) == round(width * size[1] / size[0]) / size[1]
        assert "--vips-concurrency=1" in argv and kwargs["env"]["VIPS_BLOCK_UNTRUSTED"] == "1"
        assert kwargs["input"] is data and kwargs["stdout"] == subprocess.PIPE
        assert kwargs["check"] and 0 < kwargs["timeout"] <= 4
        return subprocess.CompletedProcess(argv, 0, stdout=outputs[width])

    process = Mock(side_effect=command)
    monkeypatch.setattr(files.subprocess, "run", process)
    assert files._poster_variants(data, (768, 999, 512, 1280, 512), lambda: False) == outputs
    assert process.call_count == 3
    assert files._poster_variants(data, (512,), lambda: True) == {}
    assert process.call_count == 3
    assert files._poster_variants(data, (768, 512), lambda: process.call_count > 3) == {}
    assert process.call_count == 4


@pytest.mark.parametrize("failure", ["missing", "timeout", "invalid", "wrong-size", "icc", "error"])
def test_poster_command_failure_preserves_image(monkeypatch, failure):
    """
    缺少命令、超时、输出损坏或丢失色彩配置时保留兼容缩放行为。

    :param monkeypatch: 模拟命令及输出
    :param failure: 不能接纳命令结果的原因
    """
    from io import BytesIO

    from PIL import Image

    source = BytesIO()
    Image.effect_noise((800, 1200), 40).convert("RGB").save(
        source, format="JPEG", quality=92, icc_profile=b"test-profile" if failure == "icc" else None,
    )
    data = source.getvalue()
    monkeypatch.setattr(files.shutil, "which", lambda _: None)
    expected = files._resize_poster(data, 512)
    assert expected != data
    if failure != "missing":
        monkeypatch.setattr(files.shutil, "which", lambda _: "/tools/vips")

    def failed_command(argv, **kwargs):
        """
        验证非零退出码、尺寸不符、色彩配置丢失、截断和超时。
        """
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if failure == "error":
            raise subprocess.CalledProcessError(1, argv)
        if failure == "icc":
            assert "keep=icc" in argv[3]
        output = BytesIO()
        Image.new("RGB", (512, 768) if failure == "icc" else (1, 1)).save(output, format="JPEG")
        content = output.getvalue()
        return subprocess.CompletedProcess(argv, 0, stdout=content[:-2] if failure == "invalid" else content)

    process = Mock(side_effect=failed_command)
    monkeypatch.setattr(files.subprocess, "run", process)
    assert files._resize_poster(data, 512) == expected
    assert process.call_count == (0 if failure == "missing" else 1)


def test_fmp4_direct_stream_probe_playlist_and_render(video, monkeypatch):
    """
    探测高位深编码档位与帧率，按默认音轨生成 fMP4 原画直通清单、初始化头与媒体片段。

    :param video: 临时媒体文件与命令桩
    :param monkeypatch: 启用 mp4 复用器能力并隔离渲染缓存
    """
    import struct

    path, runner = video
    monkeypatch.setattr(files, "_rendered_media", files._RenderedMedia())
    monkeypatch.setattr(files, "conversion_capabilities", lambda: frozenset(
        {"libx264", "scale", "format", "aac", "zscale", "tonemap", "mp4"}))
    info = {
        "format": {"duration": "15.015", "bit_rate": "38000000"},
        "streams": [
            {
                "index": 0, "codec_type": "video", "codec_name": "hevc",
                "profile": "Main 10", "pix_fmt": "yuv420p10le", "avg_frame_rate": "24000/1001",
                "width": 3840, "height": 2160, "color_transfer": "smpte2084",
            },
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "disposition": {"default": 0}},
            {"index": 2, "codec_type": "audio", "codec_name": "eac3", "disposition": {"default": 1}},
        ],
    }
    runner.return_value.stdout = json.dumps(info).encode()
    original = files.source(path, "uhd")
    video_track = original.streams[0]
    assert (video_track.profile, video_track.bit_depth, video_track.frame_rate, video_track.video_range) == (
        "Main 10", 10, 23.976, "PQ"
    )
    profiles = files.compatible(original)
    assert [row.id for row in profiles] == ["uhd_fmp4", "uhd_auto", "uhd_720"]
    assert profiles[0].name == "原画直通 (fMP4) · AAC 音频" and profiles[0].streams == []

    # 切换默认音轨为 AAC 时保留原音轨直通，同时验证 12-bit / 8-bit 与异常帧率分支。
    original.streams[1].is_default = True
    original.streams[2].is_default = False
    assert files.compatible(original)[0].name == "原画直通 (fMP4) · 保留音画"
    assert files._parse_bit_depth({"bits_per_raw_sample": "12"}) == 12
    assert files._parse_bit_depth({"pix_fmt": "yuv420p"}) == 8
    assert files._parse_frame_rate("0/0") is None and files._parse_frame_rate("59.94") == 59.94

    # 数据包头扫描优先采用关键帧 DTS，跳过非关键帧并兼容 23.976fps B 帧重排偏移。
    runner.return_value.stdout = (
        b"0.000000,N/A,K__\n0.083000,0.042000,___\n6.006000,5.839000,K__\n"
        b"11.970000,11.887000,___\n12.012000,11.845000,K__\n"
    )
    points = files.boundaries(path, 9, 15015, True)
    assert points == (0.0, 5.839, 11.845, 15.015)
    manifest = files.fmp4_playlist("stream?itemid=1&media_source_id=uhd_fmp4", points).decode()
    assert "#EXT-X-VERSION:7" in manifest
    assert '#EXT-X-MAP:URI="stream?itemid=1&media_source_id=uhd_fmp4&segment=init.mp4"' in manifest
    assert "stream?itemid=1&media_source_id=uhd_fmp4&segment=0.m4s" in manifest
    assert "stream?itemid=1&media_source_id=uhd_fmp4&segment=2.m4s" in manifest

    def box(box_type: bytes, payload: bytes, large: bool = False) -> bytes:
        """
        构造标准或 64 位扩展长度的 ISO-BMFF 顶层盒子。
        """
        if large:
            return struct.pack(">I4sQ", 1, box_type, 16 + len(payload)) + payload
        return struct.pack(">I4s", 8 + len(payload), box_type) + payload

    raw_mp4 = box(b"ftyp", b"isom") + box(b"moov", b"init") + box(b"moof", b"frag") + box(b"mdat", b"video", True) + box(b"mfra", b"idx")
    runner.return_value.stdout = raw_mp4

    init_bytes = files.render(path, 0.0, "fmp4_init", length=0.1, video_codec="hevc", copy_audio=False, audio_index=2)
    assert init_bytes == box(b"ftyp", b"isom") + box(b"moov", b"init")
    init_cmd = runner.call_args.args[0]
    assert "-tag:v" in init_cmd and init_cmd[init_cmd.index("-tag:v") + 1] == "hvc1"
    assert init_cmd[init_cmd.index("-c:a") + 1] == "aac" and "0:2" in init_cmd

    seg_bytes = files.render(path, 5.839, "fmp4", length=6.006, video_codec="av1", copy_audio=True, audio_index=1)
    assert seg_bytes == box(b"moof", b"frag") + box(b"mdat", b"video", True)
    seg_cmd = runner.call_args.args[0]
    assert "-tag:v" not in seg_cmd
    assert seg_cmd[seg_cmd.index("-c:v") + 1] == "copy"
    assert seg_cmd[seg_cmd.index("-c:a") + 1] == "copy" and "0:1" in seg_cmd
    assert "+frag_discont" in seg_cmd[seg_cmd.index("-movflags") + 1]
    assert seg_cmd[seg_cmd.index("-fs") + 1] == str(files._DIRECT_RENDER_BYTES)

    with pytest.raises(ValueError, match="分段 MP4"):
        files._split_fmp4_boxes(b"\x00\x00\x00\x20ftyp")
