"""
代码管理的通知场景默认文字模板，与用户定制分开维护。
"""

# 默认模板作为字段来源，成功路径不会预先渲染整份默认消息。
_MEDIA_TITLE = "{{ title_year }}{% if track_number %} #{{ track_number }}{% endif %}"
_MUSIC_DETAILS = (
    '{% if type == "音乐" and artist %}\n艺术家：{{ artist }}{% endif %}'
    '{% if type == "音乐" and album %}\n专辑：{{ album }}{% endif %}'
    '{% if type == "音乐" and audio_specs %}\n音质：{{ audio_specs }}{% endif %}'
)
DEFAULT_TEMPLATES: dict[str, dict[str, str]] = {
    "organizeSuccess": {
        "title": _MEDIA_TITLE + "{% if season_episode %} {{ season_episode }}{% endif %} 已入库",
        "text": (
            "{% if version_details %}"
            "类型：{{ type }}{% if category %} {{ category }}{% endif %}\n"
            "质量：\n"
            "{% for version in version_details %}{{ version.term }} · {{ version.size }}\n{% endfor %}"
            "共 {{ file_count }} 个文件"
            "{% if err_msg %}，以下文件处理失败：{{ err_msg }}{% endif %}"
            "{% else %}"
            "类型：{{ type }}{% if category %}，类别：{{ category }}{% endif %}"
            + _MUSIC_DETAILS
            + "{% if resource_term %}，质量：{{ resource_term }}{% endif %}"
            "{% if file_count is defined %}，共{{ file_count }}个文件{% endif %}"
            "{% if total_size %}，大小：{{ total_size }}{% endif %}"
            "{% if err_msg %}，以下文件处理失败：{{ err_msg }}{% endif %}"
            "{% endif %}"
        ),
    },
    "downloadAdded": {
        "title": _MEDIA_TITLE + "{% if download_episodes %} {{ season_fmt }} {{ download_episodes }}"
        "{% else %}{{ season_episode }}{% endif %} 开始下载",
        "text": (
            "{% if site_name %}站点：{{ site_name }}{% endif %}" + _MUSIC_DETAILS
            + "{% if resource_term %}\n质量：{{ resource_term }}{% endif %}"
            "{% if size %}\n大小：{{ size }}{% endif %}"
            "{% if torrent_title %}\n种子：{{ torrent_title }}{% endif %}"
            "{% if pubdate %}\n发布时间：{{ pubdate }}{% endif %}"
            "{% if freedate %}\n免费时间：{{ freedate }}{% endif %}"
            "{% if seeders %}\n做种数：{{ seeders }}{% endif %}"
            "{% if volume_factor %}\n促销：{{ volume_factor }}{% endif %}"
            "{% if hit_and_run %}\nHit&Run：{{ hit_and_run }}{% endif %}"
            "{% if labels %}\n标签：{{ labels }}{% endif %}"
            "{% if description %}\n描述：{{ description }}{% endif %}"
        ),
    },
    "subscribeAdded": {
        "title": "{{ title_year }}{% if season_fmt %} {{ season_fmt }}{% endif %} 已添加订阅",
    },
    "subscribeComplete": {
        "title": "{{ title_year }}{% if season_fmt %} {{ season_fmt }}{% endif %} 已完成{{ msgstr }}",
        "text": "{% if vote_average %}评分：{{ vote_average }}{% endif %}"
        "{% if username %}，来自用户：{{ username }}{% endif %}"
        "{% if actors %}\n演员：{{ actors }}{% endif %}"
        "{% if overview %}\n简介：{{ overview }}{% endif %}",
    },
    # 插件通知未配置模板时原样发送，默认来源只用于保存校验、预览和覆盖继承。
    "pluginMessage": {
        "title": "{{ notice.title }}",
        "text": "{{ notice.text }}",
    },
}
