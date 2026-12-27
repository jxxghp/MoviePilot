"""
历史提交后的通知与附加处理 owner。
"""

from datetime import datetime
from pathlib import Path
from typing import Optional, Union

from app.application.messaging.message import MessageTemplateHelper
from app.chain.download.contract import SiteSubtitleContentPending, _DownloadOwnerBase
from app.domain.context import (
    Context,
    MediaInfo,
    MusicInfo,
    TorrentInfo,
)
from app.domain.meta.metabase import MetaBase
from app.runtime.log import logger
from app.runtime.thread import ThreadHelper
from app.schemas.message import Message
from app.schemas.types import (
    ContentType,
    MessageType,
    NotificationChannel,
)


class DownloadProcessingOwner(_DownloadOwnerBase):
    """
    历史提交后的通知与附加处理 owner。
    """

    def _build_download_notification(
        self,
        *,
        media: MediaInfo | MusicInfo,
        meta: MetaBase,
        torrent: TorrentInfo,
        channel: NotificationChannel | None,
        source: str | None,
        userid: str | int | None,
        username: str | None,
        download_episodes: str | None,
    ) -> Optional[Message]:
        """
        提交前冻结下载通知，供即时路径与 durable 恢复共用。

        标题与正文完全由通知模板决定，不额外拼接订阅下载来源。
        """
        message = Message(
            channel=channel,
            source=source if channel else None,
            mtype=MessageType.Download,
            ctype=ContentType.DownloadAdded,
            image=media.get_message_image(),
            link=self.runtime_config.downloading_url,
            userid=userid,
            username=username,
        )
        season_actors = MessageTemplateHelper.resolve_season_actors(
            self,
            message,
            meta=meta,
            mediainfo=media,
        )
        if season_actors:
            return MessageTemplateHelper.render(
                message,
                MessageTemplateHelper.build_season_actors_facts(season_actors),
                meta=meta,
                mediainfo=media,
                torrentinfo=torrent,
                download_episodes=download_episodes,
                username=username,
                current_time=datetime.now(),
            )
        return MessageTemplateHelper.render(
            message=message,
            meta=meta,
            mediainfo=media,
            torrentinfo=torrent,
            download_episodes=download_episodes,
            username=username,
            current_time=datetime.now(),
        )

    def _submit_download_added_task(
            self,
            context: Context,
            download_dir: Path,
            torrent_content: Union[str, bytes],
            download_hash: Optional[str] = None,
            downloader: Optional[str] = None,
    ) -> None:
        """
        后台执行下载成功后的附加处理，并传递下载器身份以解析实际内容路径。

        TempPath 下载器在完成前会把内容放在临时目录，且完成后不会一并迁移外部写入的字幕；
        非持久后台回退路径不具备延后重试能力，遇到仍在临时目录的任务时直接跳过字幕写入。
        """

        def _run_download_added() -> None:
            """
            执行已成功提交下载的附加任务，并隔离后台错误。
            """
            try:
                self.download_added(
                    context=context,
                    download_dir=download_dir,
                    torrent_content=torrent_content,
                )
                self.download_site_subtitles(
                    context=context,
                    download_dir=download_dir,
                    torrent_content=torrent_content,
                    download_hash=download_hash,
                    downloader=downloader,
                )
            except SiteSubtitleContentPending as pending:
                logger.info(f"后台非持久任务暂不写入临时目录，跳过站点字幕：{pending}")
            except Exception as e:
                logger.error(f"执行下载成功后处理失败：{str(e)}")

        try:
            ThreadHelper().submit(_run_download_added)
        except Exception as err:
            logger.error(f"提交下载成功后处理后台任务失败：{str(err)}")
