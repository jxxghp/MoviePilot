"""
订阅识别调用所需的媒体身份投影。
"""

from typing import Any, Optional

from app.application.subscription.contract import SubscriptionIdentity, SubscriptionQueryPort, SubscriptionSnapshot
from app.application.subscription.lookup import SubscriptionIdentityLookup
from app.chain.media import MediaChain
from app.chain.subscribe.context import _SubscribeCreateContext
from app.domain.context import MediaInfo
from app.schemas.media import resolve_media_identity
from app.schemas.types import MediaType


def _parse_four_digit_year(value: object) -> Optional[int]:
    """
    提取四位数字年份，无法解析时返回 None。
    """
    text = str(value or "").strip()[:4]
    return int(text) if len(text) == 4 and text.isdigit() else None


def infer_tv_season_by_year(mediainfo: MediaInfo, year: object) -> Optional[int]:
    """
    在电视剧未显式指定季号时，按目标年份从各季首播年份中推断唯一匹配的正季号。

    优先要求精确年份唯一命中；无精确命中时再允许正负一年唯一命中，避免跨年排播误判。

    :param mediainfo: 已识别的电视剧媒体信息
    :param year: 订阅请求或原来源声明的目标年份
    :return: 唯一匹配的正季号；无法唯一确定时返回 None
    """
    target_year = _parse_four_digit_year(year)
    season_years = getattr(mediainfo, "season_years", None)
    if (
        target_year is None
        or getattr(mediainfo, "type", None) != MediaType.TV
        or not isinstance(season_years, dict)
    ):
        return None
    season_pairs = [
        (season, parsed)
        for season, raw_year in season_years.items()
        if isinstance(season, int) and season > 0 and (parsed := _parse_four_digit_year(raw_year)) is not None
    ]
    exact = [season for season, season_year in season_pairs if season_year == target_year]
    if len(exact) == 1:
        return exact[0]
    if not exact:
        near = [season for season, season_year in season_pairs if abs(season_year - target_year) <= 1]
        if len(near) == 1:
            return near[0]
    return None


def resolve_converted_tmdb_target(
    *,
    source_year: object,
    requested_season: Optional[int],
    projected_season: object,
    converted: MediaInfo,
) -> tuple[bool, Optional[int]]:
    """
    校验跨来源转 TMDB 后的年份与季号一致性，并在季号缺失时按年份解析目标季。

    当原来源为续集独立条目（例如豆瓣 2026 年续作）而 TMDB 目标仅有早年前作季时，
    拒绝静默替换成早年第一季，防止命中媒体库旧作而直接误判订阅完成。

    :param source_year: 原来源媒体或订阅声明的发行年份
    :param requested_season: 调用方或既有订阅已指定的季号，None 表示未指定
    :param projected_season: 跨来源投影附带的 TMDB 季号，可为空
    :param converted: 转换后识别得到的 TMDB 媒体信息
    :return: ``(是否接受本次 TMDB 转换, 解析后的目标季号)`` 二元组
    """
    converted_type = getattr(converted, "type", None)
    target_season = requested_season
    if target_season is None and converted_type == MediaType.TV and isinstance(projected_season, int) and projected_season > 0:
        target_season = projected_season

    source_y = _parse_four_digit_year(source_year)
    if source_y is None:
        return True, target_season

    converted_year = getattr(converted, "year", None)
    if converted_type == MediaType.MOVIE:
        converted_y = _parse_four_digit_year(converted_year)
        if converted_y is not None and abs(source_y - converted_y) > 1:
            return False, requested_season
        return True, None

    if converted_type != MediaType.TV:
        return True, target_season

    season_years = getattr(converted, "season_years", None)
    season_years_map = season_years if isinstance(season_years, dict) else {}
    if target_season is None:
        inferred_season = infer_tv_season_by_year(converted, source_year)
        if inferred_season is not None:
            return True, inferred_season
        known_years = {
            parsed
            for raw_year in (converted_year, *season_years_map.values())
            if (parsed := _parse_four_digit_year(raw_year)) is not None
        }
        if known_years and not any(abs(year - source_y) <= 1 for year in known_years):
            return False, requested_season
        return True, None

    target_season_year = _parse_four_digit_year(season_years_map.get(target_season))
    if target_season_year is not None and abs(target_season_year - source_y) > 1:
        return False, requested_season
    return True, target_season


def create_subscription_identity(context: _SubscribeCreateContext) -> SubscriptionIdentity:
    """
    从最终识别结果提取创建查重身份，保持用户选择的季和剧集组。
    """
    source, media_id = resolve_media_identity(media=context.mediainfo)
    if source is None or media_id is None or context.mediainfo is None:
        raise ValueError("订阅创建缺少完整媒体身份")
    return SubscriptionIdentity(
        media_source=source, media_id=media_id,
        type=context.mediainfo.type.value if context.mediainfo.type else None,
        season=context.season, episode_group=context.mediainfo.episode_group,
    )


def find_existing_subscription(
    context: _SubscribeCreateContext, repository: SubscriptionQueryPort,
) -> SubscriptionSnapshot | None:
    """
    在持久化前同步确认同用户的跨来源订阅，音乐和显式空用户沿用原查重规则。
    """
    if context.mediainfo is None or context.mediainfo.type == MediaType.MUSIC or context.username == "":
        return None
    media = MediaChain()
    lookup = SubscriptionIdentityLookup(media.convert_media_identity, media.async_convert_media_identity)
    records = repository.list()
    owner = context.options.get("owner_identity")
    if owner:
        records = [record for record in records if record.owner_identity == owner]
    matches = lookup.find(create_subscription_identity(context), records, None if owner else context.username)
    return matches[0] if matches else None


async def async_find_existing_subscription(
    context: _SubscribeCreateContext, repository: SubscriptionQueryPort,
) -> SubscriptionSnapshot | None:
    """
    在异步和批量创建入口复用完整身份查重，不改写旧订阅的配置与进度。
    """
    if context.mediainfo is None or context.mediainfo.type == MediaType.MUSIC or context.username == "":
        return None
    media = MediaChain()
    lookup = SubscriptionIdentityLookup(media.convert_media_identity, media.async_convert_media_identity)
    records = await repository.async_list()
    owner = context.options.get("owner_identity")
    if owner:
        records = [record for record in records if record.owner_identity == owner]
    matches = await lookup.async_find(create_subscription_identity(context), records, None if owner else context.username)
    return matches[0] if matches else None


def media_recognize_kwargs(mediainfo: MediaInfo) -> dict[str, Any]:
    """
    从统一媒体信息构造规范识别身份参数。
    """
    media_source, media_id = resolve_media_identity(media=mediainfo)
    return {
        "media_source": media_source,
        "media_id": media_id,
    }


def subscribe_recognize_kwargs(subscribe: SubscriptionSnapshot) -> dict[str, Any]:
    """
    从订阅快照构造规范识别身份参数。
    """
    media_source, media_id = resolve_media_identity(media=subscribe)
    return {
        "media_source": media_source,
        "media_id": media_id,
    }
