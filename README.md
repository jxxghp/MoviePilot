# MoviePilot Lite

简体中文 | [English](README_EN.md)

![GitHub Repo stars](https://img.shields.io/github/stars/jxxghp/MoviePilot?style=for-the-badge)
![GitHub forks](https://img.shields.io/github/forks/jxxghp/MoviePilot?style=for-the-badge)
![GitHub contributors](https://img.shields.io/github/contributors/jxxghp/MoviePilot?style=for-the-badge)
![GitHub repo size](https://img.shields.io/github/repo-size/jxxghp/MoviePilot?style=for-the-badge)
![GitHub issues](https://img.shields.io/github/issues/jxxghp/MoviePilot?style=for-the-badge)
![Docker Pulls Lite](https://img.shields.io/docker/pulls/jxxghp/moviepilot-lite?style=for-the-badge)

基于 [NAStool](https://github.com/NAStool/nas-tools) 部分代码重新设计，聚焦自动化核心需求，减少问题同时更易于扩展和维护。

# 仅用于学习交流使用，请勿在任何国内平台宣传该项目！

发布频道：https://t.me/moviepilot_channel

## 主要特性

- 聚焦影视自动化的核心流程：订阅、搜索、下载、整理、刮削、媒体库刷新与消息通知。
- 前后端分离，后端基于 FastAPI，前端基于 Vue 3，部署和扩展边界更清晰。
- 支持下载器、媒体服务器、元数据源、消息渠道、插件和工作流等能力组合。
- 更完整的功能介绍、截图和使用入口见官网：https://movie-pilot.org

## 安装使用

使用 `jxxghp/moviepilot-lite:latest` 或 `ghcr.io/jxxghp/moviepilot-lite:latest`，支持 Linux amd64 和 arm64。首次部署请使用独立的配置目录和数据库。参见 [安装指引](https://wiki.movie-pilot.org/zh/install)。

保留电影、剧集、音乐、A–Z/# 索引、社区勋章、工作流、插件、本地、SMB、115、阿里云盘、OpenList 和 AList。移除 Agent、LLM、MCP、内置浏览器、FFmpeg、Rclone、玻璃主题与 3D Logo。插件可按需安装，额外依赖不计入出厂镜像。

站点自动签到等插件仍可使用普通 HTTP 请求。Lite 兼容插件的浏览器接口导入，但不提供浏览器仿真；必须渲染网页的操作不可用。

Web 升级先下载 `lite-v…` 后端和配套的 `dist-lite.zip`，确认重启后再替换。Dev 更新跟踪 `lite`。系统包随镜像更新，需拉取新镜像并重建容器。

- PostgreSQL 部署说明：[docs/postgresql-setup.md](docs/postgresql-setup.md)

也可以使用本地 CLI 以源码模式安装和管理 MoviePilot：

```shell
curl -fsSL https://raw.githubusercontent.com/jxxghp/MoviePilot/lite/scripts/bootstrap-local.sh | bash
```

安装完成后使用 `moviepilot` 命令完成初始化、启动、停止、更新和配置查看。完整命令见 [docs/cli.md](docs/cli.md)。

## 参与开发

开发前请先阅读仓库规则和本地环境说明，保持变更聚焦，通过测试后再提交 PR。常用入口：

- 文档规则入口：[docs/rules/README.md](docs/rules/README.md)
- 开发环境与本地源码运行：[docs/development-setup.md](docs/development-setup.md)
- 测试说明：[docs/testing.md](docs/testing.md)
- 存储实例、API/插件兼容与迁移回退：[docs/storage-instances.md](docs/storage-instances.md)
- 站点 API 接入需求：[docs/site-api-integration.md](docs/site-api-integration.md)，面向站点开发者，包含接口能力、认证、字段与联调验收要求。
- 新站点适配采集与 Feature Request 提交：[MoviePilot-Site-Collector](https://github.com/jxxghp/MoviePilot-Site-Collector/blob/main/docs/site-adapter-capture.md)
- 站点采集器下载：[独立 Release](https://github.com/jxxghp/MoviePilot-Site-Collector/releases/latest)，仅在采集器变化时递增版本并发布。
- REST API 文档：https://api.movie-pilot.org
- 插件开发说明：https://wiki.movie-pilot.org/zh/plugindev

## 相关项目

- [MoviePilot-Frontend](https://github.com/jxxghp/MoviePilot-Frontend)
- [MoviePilot-Resources](https://github.com/jxxghp/MoviePilot-Resources)
- [MoviePilot-Plugins](https://github.com/jxxghp/MoviePilot-Plugins)
- [MoviePilot-Server](https://github.com/jxxghp/MoviePilot-Server)
- [MoviePilot-Rust](https://github.com/jxxghp/MoviePilot-Rust)
- [MoviePilot-Wiki](https://github.com/jxxghp/MoviePilot-Wiki)
- [MoviePilot-App](https://github.com/jxxghp/MoviePilot-App)

## 免责申明

- 本软件仅供学习交流使用，任何人不得将本软件用于商业用途，任何人不得将本软件用于违法犯罪活动，软件对用户行为不知情，一切责任由使用者承担。
- 本软件代码开源，基于开源代码进行修改，人为去除相关限制导致软件被分发、传播并造成责任事件的，需由代码修改发布者承担全部责任，不建议对用户认证机制进行规避或修改并公开发布。
- 本项目不接受捐赠，没有在任何地方发布捐赠信息页面，软件本身不收费也不提供任何收费相关服务，请仔细辨别避免误导。

## 贡献者

<a href="https://github.com/jxxghp/MoviePilot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=jxxghp/MoviePilot" />
</a>
