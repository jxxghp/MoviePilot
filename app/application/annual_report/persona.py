"""
年度报告两段组合式称号引擎（口味前缀 + 归一化强度竞赛最突出习惯）。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TypeVar

from app.schemas.annual_report import (
    AnnualReportEcosystem,
    AnnualReportNightGuard,
    AnnualReportOverview,
    AnnualReportShareItem,
    AnnualReportTaste,
)

_T = TypeVar("_T")

_TIB = 1024**4
# 整理样本过少时分类占比不具备代表性，跳过口味前缀。
_TASTE_MIN_TRANSFERS = 10

# 具有辨识度的内容/类型口味及占比门槛；「国产/华语/剧情」等普遍大类不参与竞争。
_CATEGORY_TASTE_RULES: tuple[tuple[str, float, tuple[str, ...]], ...] = (
    ("动漫", 0.45, ("动漫", "动画", "番", "動漫", "動畫", "anime", "animation")),
    ("纪录片", 0.30, ("纪录", "紀錄", "documentary")),
    ("综艺", 0.30, ("综艺", "綜藝", "真人秀", "脱口秀", "脫口秀", "variety", "reality")),
    ("科幻", 0.40, ("科幻", "sci-fi", "science fiction")),
    ("日韩", 0.45, ("日韩", "日韓", "日剧", "韩剧", "日劇", "韓劇")),
    ("欧美", 0.50, ("欧美", "歐美")),
)


def _strongest(candidates: Iterable[tuple[float, _T]]) -> tuple[float, _T] | None:
    """
    在候选列表中返回强度最高且 >= 1.0 的一项，强度相等时保留先出现项。

    :param candidates: ``(strength, payload)`` 候选迭代器
    :return: 胜出项或 None
    """
    best: tuple[float, _T] | None = None
    for strength, payload in candidates:
        if strength < 1.0:
            continue
        if best is None or strength > best[0]:
            best = (strength, payload)
    return best


def _format_tb(transfer_bytes: int) -> str:
    """
    将字节数格式化为保留 1 位小数的 TB 展示文本。

    :param transfer_bytes: 总字节数
    :return: TB 展示字符串
    """
    return f"{transfer_bytes / _TIB:.1f} TB"


def pick_taste_prefix(
    *,
    overview: AnnualReportOverview,
    top_categories: list[AnnualReportShareItem],
) -> str:
    """
    从二级分类占比与媒体结构中选出超出门槛倍数最高的口味前缀。

    :param overview: 年度自动化总览
    :param top_categories: 二级分类占比排行
    :return: 命中的口味前缀，无明显偏好时返回空串
    """
    if overview.transfers_succeeded < _TASTE_MIN_TRANSFERS:
        return ""

    candidates: list[tuple[float, str]] = []
    for taste_label, threshold, keywords in _CATEGORY_TASTE_RULES:
        matched_ratio = sum(
            item.ratio
            for item in top_categories
            if any(token in item.name.lower() for token in keywords)
        )
        if matched_ratio > 0:
            candidates.append((matched_ratio / threshold, taste_label))

    if overview.music_transfers >= 30 and overview.transfers_succeeded > 0:
        music_ratio = overview.music_transfers / overview.transfers_succeeded
        candidates.append((music_ratio / 0.35, "音乐"))

    winner = _strongest(candidates)
    if winner is not None:
        return winner[1]

    if overview.movies_transferred >= 20 and overview.movies_transferred >= overview.tv_transfers:
        return "电影"
    return ""


def _pick_standout_habit(
    *,
    overview: AnnualReportOverview,
    night_guard: AnnualReportNightGuard,
    taste: AnnualReportTaste,
    ecosystem: AnnualReportEcosystem,
) -> tuple[str, str]:
    """
    按 ``指标 ÷ 门槛`` 归一化强度选出最突出习惯；均未达标时才退回云盘、插件或日常兜底。

    :param overview: 年度总览
    :param night_guard: 深夜值守统计
    :param taste: 口味与存储流向
    :param ecosystem: 生态统计
    :return: ``(习惯后缀, 含真实数据的副标题)`` 二元组
    """
    ai_strength = max(
        ecosystem.agent.invocations_succeeded / 25.0,
        ecosystem.agent.sessions / 35.0,
    )
    ai_subtitle = (
        f"与 AI 助手完成 {ecosystem.agent.sessions} 次对话、代办 {ecosystem.agent.invocations_succeeded} 项操作，动口不动手。"
        if ecosystem.agent.invocations_succeeded > 0
        else f"与 AI 助手展开 {ecosystem.agent.sessions} 次对话，日常维护动口不动手。"
    )
    night_strength = (
        night_guard.night_ratio / 0.25 if night_guard.night_total >= 30 else 0.0
    )
    streak_strength = max(
        overview.active_days / 180.0,
        overview.longest_streak_days / 18.0,
    )
    streak_subtitle = (
        f"全年 {overview.active_days} 天稳步运转，最长连续 {overview.longest_streak_days} 天不间断入库。"
        if overview.longest_streak_days >= 2
        else f"全年 {overview.active_days} 天稳步运转，把自动化跑成了日常。"
    )

    habits: tuple[tuple[float, tuple[str, str]], ...] = (
        (
            overview.busiest_day_count / 60.0,
            (
                "爆量机长",
                f"最忙的一天一口气自动入库 {overview.busiest_day_count} 次，片库瞬间扩容。",
            ),
        ),
        (ai_strength, ("AI 掌柜", ai_subtitle)),
        (
            night_strength,
            (
                "午夜守夜人",
                f"凌晨完成 {night_guard.night_total} 次静默值守，你睡着时片库仍在扩航。",
            ),
        ),
        (
            overview.transfer_bytes / (10 * _TIB),
            (
                "大仓鼠",
                f"全年自动搬运 {_format_tb(overview.transfer_bytes)}，硬盘与片库都在高能运转。",
            ),
        ),
        (
            overview.tv_transfers / 600.0,
            (
                "长跑选手",
                f"全年自动整理 {overview.tv_transfers:,} 集剧集，追更变成零操心日常。",
            ),
        ),
        (
            overview.movies_transferred / 80.0,
            (
                "收藏家",
                f"全年归档 {overview.movies_transferred:,} 部电影，让客厅拥有了影院的温度。",
            ),
        ),
        (streak_strength, ("全勤领航员", streak_subtitle)),
    )

    winner = _strongest(habits)
    if winner is not None:
        return winner[1]

    cloud_ratio = sum(
        flow.ratio
        for flow in taste.storage_flows
        if flow.from_storage != "local" or flow.to_storage != "local"
    )
    if cloud_ratio >= 0.85 and overview.transfers_succeeded >= 50:
        return ("云端调度师", "跨存储流转自如，把云盘与媒体库织成一张顺滑网络。")
    if ecosystem.plugins_enabled >= 25:
        return (
            "插件炼金师",
            f"已启用 {ecosystem.plugins_enabled} 个社区插件，把自动化链路打磨成趁手形态。",
        )
    return ("全自动管家", "把繁琐的搜片、下载与整理交给规则，把时间留给观影本身。")


def derive_persona(
    *,
    overview: AnnualReportOverview,
    night_guard: AnnualReportNightGuard,
    taste: AnnualReportTaste,
    ecosystem: AnnualReportEcosystem,
) -> tuple[str, str]:
    """
    组合口味前缀与最突出习惯，生成高区分度的年度管家称号与动态数字副标题。

    :param overview: 年度总览
    :param night_guard: 深夜值守统计
    :param taste: 媒体口味与流向
    :param ecosystem: 生态统计
    :return: ``(称号, 副标题)`` 二元组
    """
    if overview.transfers_total == 0 and overview.downloads_total == 0:
        return ("片库启航者", "自动化轨道已经就位，静候新一年第一部作品入库。")

    taste_prefix = pick_taste_prefix(overview=overview, top_categories=taste.top_categories)
    habit_suffix, subtitle = _pick_standout_habit(
        overview=overview,
        night_guard=night_guard,
        taste=taste,
        ecosystem=ecosystem,
    )

    if not taste_prefix:
        if habit_suffix == "收藏家":
            return ("电影收藏家", subtitle)
        if habit_suffix == "大仓鼠":
            return ("片库大仓鼠", subtitle)
        return (habit_suffix, subtitle)

    separator = " " if habit_suffix.isascii() or habit_suffix.startswith("AI") else ""
    return (f"{taste_prefix}{separator}{habit_suffix}", subtitle)
