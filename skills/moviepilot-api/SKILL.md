---
name: moviepilot-api
version: 94
description: >-
  Use this skill for MoviePilot product operations such as media search, torrent
  search, downloads, subscriptions, library checks, sites, storage, workflows,
  schedulers, plugins, filter rules, and system settings. It authorizes the
  structured moviepilot_api gateway only; it does not authorize arbitrary HTTP,
  legacy Agent tools, MCP compatibility commands, authentication headers, or API
  tokens.
allowed-tools: moviepilot_api
allowed-api-operations: >-
  media.search media.person.search media.person.credits media.recognize media.scrape
  media.episode_schedule media.detail subscription.add subscription.update subscription.search
  subscription.list subscription.shares subscription.popular subscription.history
  subscription.delete download.add download.artist_collection download.tasks.active
  download.clients download.paths download.history.list download.history.delete
  transfer.history.delete site.update site.list site.userdata site.test site.cookie.update
  recommendation.list library.exists library.latest storage.settings storage.list transfer.history
  transfer.history.register transfer.file scheduler.list scheduler.run workflow.list workflow.run
  plugin.installed plugin.market plugin.capabilities plugin.config.get plugin.config.update
  plugin.source.options plugin.source.install plugin.source.change plugin.reload plugin.install
  plugin.uninstall slash.list config.identifiers.get config.identifiers.update search.torrents
  search.results filter.builtin filter.custom filter.groups filter.custom.add filter.custom.update
  filter.custom.delete filter.group.add filter.group.update filter.group.delete plugin.data
  config.system.list config.system.describe config.system.get config.system.update slash.run
  filter.draft filter.draft.check filter.draft.save music.recognize music.explore music.album.get
  music.album.related music.artist.get music.artist.albums music.artist.related music.cache.get
  music.cache.delete music.cache.clear system.versions system.update.status system.update.check
  system.update.download system.restart system.update.install system.upgrade.dev
  dashboard.media.statistics dashboard.storage dashboard.processes dashboard.system
  dashboard.downloader scheduler.progress dashboard.transfer.statistics dashboard.cpu
  dashboard.memory dashboard.network media.sources media.recognize_file media.cache.get
  media.cache.delete media.cache.clear media.classification.fields media.classification.policy.get
  media.classification.policy.validate media.classification.policy.preview
  media.classification.policy.impact media.classification.policy.history
  media.classification.policy.update media.classification.policy.rollback media.episode_groups
  media.episode_group.seasons media.seasons search.title search.recommend subtitle.search.title
  subtitle.search.media site.add site.delete site.auth.options site.authenticate
  site.cookiecloud.sync site.cookie.set site.reset site.priorities.update site.userdata.refresh
  site.userdata.latest site.category site.resource site.searchable site.rss site.statistics
  site.statistic site.mapping site.supporting subscription.get subscription.find
  subscription.delete_by_media subscription.status.update subscription.reset
  subscription.search_all subscription.refresh subscription.metadata.refresh
  subscription.history.delete subscription.user.list subscription.files
  subscription.execution.list subscription.execution.get subscription.execution.cancel
  subscription.share subscription.share.delete subscription.fork subscription.follow.list
  subscription.follow.add subscription.follow.delete subscription.share.statistics storage.manage
  storage.mkdir storage.rename storage.delete transfer.queue transfer.queue.delete transfer.name
  transfer.target_path transfer.manual_history transfer.episode_format.recommend
  transfer.manual_reviews transfer.manual_review transfer.manual_review.resolve
  transfer.history.redo transfer.history.redo_batch transfer.history.replan transfer.history.clear
  workflow.create workflow.get workflow.update workflow.delete workflow.actions
  workflow.event_types workflow.plugin.actions workflow.start workflow.pause workflow.reset
  workflow.shares workflow.share workflow.share.delete workflow.fork torrent.cache.get
  torrent.cache.delete torrent.cache.clear torrent.cache.refresh torrent.cache.reidentify
  database.backups.list database.backups.create database.backups.verify database.backups.delete
  filter.test system.network.targets system.network.test system.module.list system.module.catalog
  system.module.settings system.module.test plugin.market.sync_wiki plugin.runtime.status
  plugin.history plugin.releases plugin.ratings plugin.rating plugin.rating.submit
  plugin.statistics plugin.reset plugin.clone.restorable plugin.clone config.user.get
  config.public.get system.usage.statistics plugin.folders.get plugin.folders.update
  plugin.folder.create plugin.folder.update plugin.folder.delete plugin.folder.plugins.update
  plugin.folder.plugin.assign plugin.folder.plugin.remove plugin.loglevel.get plugin.loglevel.set
  plugin.loglevel.clear plugin.default_target.set plugin.default_target.clear
  plugin.instance.set_enabled plugin.instance.purge
---

# MoviePilot API

`subscription.popular` and `subscription.shares` apply the instance's
`TMDB_IMAGE_DOMAIN` to TMDB posters and backdrops while preserving image sizes
and paths. Other providers keep their original URLs. Use the returned image URLs directly.

For artwork preferences, read `ScrapingArtwork` with `config.system.get` first.
A registered setting can have a null initial value. Use `config.system.update`
with its `expected_revision` and preserve other preferences. The `sources` object
accepts `themoviedb` or `fanart` for movie and TV poster, backdrop and logo keys
and `season_poster`. Omitted keys use module order. A missing candidate falls
back to other active modules. Read capabilities from `definition.value_schema.properties`.
For `names`, send only arrays of the allowed stems
for each key. Nonempty arrays specify every output name in order and override
`SCRAP_IMAGE_ALIAS`. Use `["source"]` alone where supported for one provider name.
`video` expands to the video stem and `video-*` adds a suffix. Omitted names
follow the alias setting. The optional `season_locations` object accepts
`season_poster`, `season_banner`, `season_thumb`, and `season_backdrop`, each with
a nonempty array of `season`, `root`, or both. Explicit locations override
`SCRAP_SEASON_IMAGE_TO_ROOT` for that type. Omitted locations preserve its global
default. Season names allow fixed stems only, with no `source`. Root names use
`season01-` or `season-specials-`; root posters always use `poster`, while local
posters may use `poster`, `folder`, and `cover`. Both locations share selected
`thumb`/`landscape`, `backdrop`/`fanart`, or `banner` names. Missing-only writes
check each selected directory and name independently. The optional `preferences` object filters
existing movie and series candidates with `poster_resolution` (`default` or `high`),
`backdrop_resolution` (`default`, `1080p` or `4k`) and `textless_backdrop` (boolean,
default false). A shallow merge replaces each submitted object.
Built-in season providers supply posters, banners, and thumbnails. Use
`season_backdrop` when an extension supplies season `backdrop` or `fanart` images.
Omitted names preserve one source-named root copy; explicit arrays generate
each selected name in both locations. The UI's default-settings choice deletes
the corresponding names key.
Use `ScrapingSwitchs` for write policies. A unified thumbnail policy must compare
and update both `thumb` and `landscape` keys independently, including when
their legacy values differ. Reload after a revision conflict.

When `config.system.update` changes `NotificationTemplates`, pass the `revision`
returned by the read as `expected_revision`. The value remains one mapping of
template keys to objects allowing only string fields `title`, `text`, and
`rich_message`. Keys are the four scenes, `pluginMessage` for all plugin
notifications, and `pluginMessage:<PluginId>` for one source plugin. A plugin
override is merged field by field over `pluginMessage`; overrides without fields
are dropped and the mapping holds at most 128 keys. Plugin templates apply only
to notifications sent with a notice type and read the `notice` variable.
`GET /system/notification/template/plugin/types` lists plugins that declare
notice types, whether each has an override, and `orphans` whose plugin is not
loaded or declares no notice types (such an override may still apply). Custom rich text always uses restricted Telegram Rich HTML;
inherited business Markdown retains its internal format. No format discriminator
is accepted or returned in public template configuration, defaults, preview, or test.
Other channels use ordinary text. HTML variables are autoescaped by default.
Use `safe` only on trusted markup, never on external titles, descriptions or links.
The final HTML must still pass tag, attribute, HTTP(S) URL and structure checks.
Omit a field to inherit its system default; an empty string
explicitly clears it. Keep a nonempty title or plain-text source, which may be
inherited from the default; rich text alone cannot replace both ordinary fields.
Reject `null`, Python source, and unknown fields. Read the
complete mapping and preserve other scenes; reread after a conflict instead of
overwriting another administrator's changes. Preview and test are administrator
browser REST routes without gateway operations; this skill does not authorize
arbitrary HTTP calls to them.

`torrent.cache.reidentify` releases that resource's automatic download-failure
cooldown and invalid-link marker only after recognition and cache persistence
succeed. It does not submit a download or bypass site limits or duplicate-task
protection. Retry with `subscription.search` or an explicit download afterward;
if cleanup fails, inspect the returned error before claiming retry is available.
Smart subscription search ends a target's deep fallback when all collected
eligible candidates are cooling, while retaining missing episodes. Read the
terminal execution state, submitted count, and `error` summary for the reason and
earliest retry time; do not interpret a completed search as a completed download.

When a plugin mutation is busy or its outcome is unknown, inspect `plugin.runtime.status`
before retrying. `active_operation` identifies the running plugin, operation, hook, and
elapsed time. A caller timeout or cancellation does not stop the hook and must never
trigger automatic replay of the same mutation.

`plugin.config.update` replaces the complete configuration. Preserve every field
not intentionally removed. The gateway rejects an empty object or redacted
credential placeholders such as `***`; do not guess their original values. If the
available configuration contains placeholders, use the plugin configuration UI.

For a historical invalid plugin instance ID reported in logs, `plugin.instance.purge`
accepts the exact ID with only `config: true` (all other scope flags false). It deletes
only an empty disabled host record: no saved configuration, display overrides, default
target, or log overrides. A saved empty configuration object still protects the record.
This recovery path never stops plugins or deletes plugin data, databases, or files.
Records with settings, clones, missing records, and mixed scopes are rejected.

Unhandled exceptions outside the durable transfer step ledger stop automatic
replay and create an `unhandled_execution_review` diagnostic. Repair or disable
the failing plugin and inspect the files before resolving it as `not_applied`;
roll back untracked effects first when needed. This diagnostic rejects `applied`
and does not replace the evidence for any recorded file operations.

For relevant prior conversations or previous tool evidence, use the host-provided
`session_search` tool when available. Discover a session, then read its anchored
messages; past results are context, not proof of current state or permission to
repeat a write. Stable preferences use `search_memory`; its former `activity`
category no longer exists. Neither tool is an API operation or an external MCP tool.

Use `moviepilot_api` for normal MoviePilot business operations. The tool accepts
only `operation_id`, `path_params`, `query`, and `body`. The host chooses the
fixed HTTP method and path, creates the current user's authentication token,
applies authorization and confirmation policy, and returns the API response.

`slash.run` confirms that a command was triggered, not that execution finished.
Channel receipts use the host-verified sender; calls without a channel use the
existing administrator notification route and may have no delivery target.

The notification template editor's administrator REST endpoint
`GET /system/notification/template/{template_type}/context` returns
`source_label` for the scenario's fixed source and
`default_record: {id, label, media_type?}` when a record is available, together with
`configuration: {value, revision}` to initialize the full configuration and its
revision in one request. An unconfigured `value` is `null`. Saving preserves the
other scenarios and submits that revision; no separate settings query is needed.
Record keys are strings. The backend selects the latest record by business time
and then descending primary key. Completed subscriptions include movies, TV, and
music. Transfer contexts include successful records only. Default selection returns
the first record in this order. The options query filters by media type and literal
keyword, groups by media identity, and paginates each group's latest record.
Omitted media type includes all types. Keywords match titles and download torrent
names; wildcards and file paths are not searched. Default records and options share
`{id, label, media_type?}`. Options return `items`, `page`, `count`, and the matching group `total`.
The scenario alone determines the source; options queries and responses do not include
`source_id`, and preview/test `context` accepts only `record_id` and public `overrides`.
When no record exists, the request succeeds without `default_record`; nonempty
public `context.overrides` can still provide a standalone preview. Description
and preview requests do not send notifications. Test sends require an explicit
call to `/system/notification/template/test`.
Rich HTML previews return `message.format: rich`, validated nonempty `html`,
and readable `fallback_text`. Plain views use the title and text. Empty HTML markup falls back to the plain view.
Use the actual source field without guessing content or executing protocol chunks.
Diagnostics identify only `title`, `text`, or `rich_message`.
HTML supports headings, code blocks, nested lists and read-only checkboxes, quotations,
spoilers, HTTP(S) image blocks, and details/summary under the documented restricted
attribute and structure matrix. Inline images remain ordered in `message.html`;
no image is copied to `message.image`. Image-only plain fallback retains the URL.
Anchor fallback includes its URL without duplicating URL labels. Tables with
row-spanning cells stay in one chunk and are rejected if they cannot fit safely.
Other tables split only between complete rows; oversized rows are rejected.
Dynamic image URLs and list numbers are checked after rendering. Semantic containers
that cannot be split safely return a `rich_message` diagnostic; ordered list chunks
preserve numbering and each media node appears once. Preview `poster/backdrop`
variables use recognized artwork with recorded images as fallback.
Recorded media source and ID remain available in the `__mediainfo__` snapshot.
Save, preview and test validate independent HTML sections separately. If a shared
structure exceeds 128 static paths, complete tags and attributes are still checked
and remaining structure is checked on the rendered output. Repeated conditions within the
same variable scope keep consistent choices. Rendered macro and capture output
is checked in its actual insertion context.
Rich HTML previews omit the ordinary system image. A final `message.format: plain`
returns the ordinary branch's `image` when available, including an empty rich
source falling back to plain. Treat `encoded_chunks` as protocol diagnostics,
never trusted DOM. HTML failures identify the `rich_message` field. A diagnostic
can include a 1-based line and Unicode character column in the original template.
Errors found only after rendering or transforming HTML identify the field alone.
Unknown or partially delivered Telegram requests are not
resent as plain text; confirmed format rejection permits one readable fallback.
Immediate fallback sends the complete text in one `sendMessage` request without
an ordinary image or splitting; text over the 4096-character limit still fails.
Tracked/outbox fallback is available only for a single rich chunk whose plain
text fits that limit.
Preview responses include `variable_values`, a safe JSON snapshot after merging
`context.overrides`, preserving Jinja root names, nested objects, arrays, and nulls.
The catalog prioritizes overrides and omits whole business roots that exceed its
budget. Provider data is pruned separately using the remaining space. Missing keys
may still be available when rendering an individual field with its own budget.
An oversized unused season cannot block preview. Referencing an oversized season
fails that field and prevents sending. Template errors also include this
snapshot when context construction succeeded, with `message: null`; unvalidated
draft text is never returned as rendered content. Preview/test nullable response
fields remain JSON null. The description endpoint omits the snapshot; hovering
does not require a backend request.
The description endpoint returns `variables: []`. Preview and test responses
build that catalog from actual safe context paths, without examples, descriptions
or type labels. Missing and null-valued paths are omitted; zero, false, empty
strings and empty arrays remain available. Read current values from
`variable_values` rather than maintaining a separate field description table.
Catalog paths use integer subscripts for season keys and quoted subscripts for
special keys such as `__mediainfo__.raw_data["artist-credit"]` or dictionary
method names. Top-level keys that cannot be referenced directly remain in
`variable_values` only. Context values cannot override `range`, `namespace`, `dict`, `cycler`, `joiner` or `lipsum`.
String methods, `%` formatting, `.format()` and `format_map()` are available within the field budget.
Use `attr` to read public fields. Each field gets independent display data. List and dictionary edits
only affect that field, leaving the original record and preview directory intact.
Use `{% do rows.append(item) %}` to suppress the return value. Inside a loop, `continue` skips
one item and `break` ends the innermost loop. Skipped iterations still use the field budget.
The V3 migration validates `title` and `text` independently and skips all other fields.
Export any original text you need before upgrading. The migration does not archive skipped fields.
Preview corrected fields against a real record before saving. Already migrated databases do not rerun the conversion.
Live notifications, previews and tests accept custom top-level display names.
Supply only values intended for recipients. Nested dictionaries omit private keys
but do not filter credential names. Pass business objects directly so their type
exclusions apply, including inside lists. When available, media objects expose
`tmdb_info`, `douban_info`, `bangumi_info` and `anilist_info`. Music tracks, albums
and artists expose `raw_data`. History and caches may lack these fields. Check
for a value before using it. Provider data uses the remaining budget after regular
fields, with scalar fields considered before child containers in each object.
Deep or cyclic branches, oversized strings, unsupported values, private keys,
keys longer than 256 characters, recognized credentials and URLs containing credentials are
omitted. Arrays can be partial, so their length may differ from the source total.
An array stops at the first string that exceeds the remaining text budget.
Transfer objects expose file paths, URIs and file lists. File items omit `pickcode`,
`url` and `thumbnail`, including in child entries.
Preview and test overrides accept bounded scalars or scalar lists. Keys such as
`userid` and `channel` affect only rendered text. Use `detail_link`
or `__mediainfo__.detail_link` for the primary media page when available.
`media_source` and `media_id` identify that source. Use available `tmdbid`,
`doubanid`, `imdbid`, `bangumiid` or `anilistid` to build other links.
Subscription and download previews and tests expose `username` for display only.
Delivery never inherits the selected record's routing identity. Subscription `__meta__`
uses the saved title and season. Use `overview` for the synopsis and `msgstr` only
for completion. Download `current_time` uses the history timestamp. `download_episodes`
may include the resource's episode range when no explicit selection was recorded.
Download `season_episode` keeps the parsed resource range when available. Otherwise
recorded selections preserve gaps such as `S01E01、E03`. Transfer
`season_episode` uses the delivery format (e.g. `S01 E01-E03`) for the selected
record. Preview and test sends fill gaps with the same torrent and transfer model
values used for new objects. Zero seeders, no Hit&Run requirement, zero files or
`0.0B` may be sample defaults. Override them to test other values.
Preview and test enrich only the selected record by media source, ID and type.
Recognition uses the existing cache and may query the provider on a miss for
`category`, `vote_average`, `actors` and other metadata. A failed lookup falls
back to recorded data. Active subscription categories follow the current policy.
Completed subscriptions, downloads and transfers prefer their saved effective
classification. Missing or empty file item paths and storage IDs fall back to
separate history fields. Manual overrides take precedence. Opening the editor,
listing options, using only overrides and restoring saved music snapshots skip lookup.
TV transfer previews and tests use the TMDB ID, season (including zero) and episode
group to populate `__episodes_info__`, `total_episodes`, `episode_title` and
`episode_date` when available. Use `__transferinfo__.fileitem.extension` when
recorded. System images prefer the recognized backdrop, then the recognized poster,
then recorded artwork. Template poster and backdrop variables fall back independently.
`effect` describes the actual resource. Notifications, previews and tests omit
the subscription object and its effect filter.
Download notifications expose `torrent_page_url` and `__torrentinfo__.page_url`
as supplied by the site. Guard links with `{% if torrent_page_url %}`.
Download history does not store the torrent page. Supply `torrent_page_url`
when previewing or testing a template that needs it.
Media and torrent detail links preserve query parameters and fragments. Keep
credentials out of these addresses. Preview link overrides update both the
root variable and its corresponding object attribute. Torrent objects omit
`site_cookie`, `enclosure` and `search_resource_id`.

The gateway connects directly to the local backend listener using `HOST` and
`PORT`, bypassing environment proxies. `APP_DOMAIN` is for public URLs such as
Passkey origins and is not the gateway base URL. Keep it configured even when
the public reverse proxy is unreachable from inside the container.

`subscription.add`, `subscription.update`, and `subscription.delete` require
authorization for the action and scope and use the channel member identity verified by the host,
including for channel administrators. Creation belongs to that user; ordinary
users may update or delete only their own subscriptions. A channel member needs
current approval from a MoviePilot administrator; account binding is optional
and must not substitute an administrator identity.

`subscription.list` uses the current user identity and subscription ownership filtering.
The separate global subscription integration endpoint requires a valid API_TOKEN
and administrator identity. It is outside this skill's allowed operations and must
never be used to bypass user scope.

For QQ, either `qq_userid` or `qq_openid` may match the current channel ID; for
Feishu, either `feishu_userid` or `feishu_openid` may match. A single matching
field is sufficient, but the match must identify exactly one active MoviePilot
user across all candidate fields. Do not copy an openid into the userid field
as a workaround or bypass an ambiguous binding.

For `subscription.update`, omit settings that should stay unchanged. Send JSON
`null` to clear a supported optional setting; see [Subscription APIs](api/subscription.md)
for the exact fields and the form empty-string compatibility rule.

Music downloads keep an existing media category and otherwise use the Chinese
music label as the downloader category, without changing library or metadata categories.
qBittorrent still follows MoviePilot's configured automatic-management toggle:
when enabled, its category rules control the save location; when disabled,
MoviePilot omits the category and explicitly disables automatic management so
the requested `save_path` applies. Existing tasks are not reclassified or moved.

This file is intentionally kept as the routing and execution guide. Detailed
operation contracts live in the linked category files under `api/`; load only
the one category file needed for the selected operation. The REST-only subscription
activity routes and optional per-resource priority checks are documented in
`api/subscription.md`. Do not load every category file by default.

Never provide a URL, method, authentication header, API key, or access token.
Never fall back to a retired tool name or `moviepilot tool` MCP command. If an
operation is not listed in this skill, do not simulate it through arbitrary HTTP;
use a more specific skill or explain that the structured operation is unavailable.

For `storage.list`, use `keyword` with a whole-name glob such as `*title*` or
`S01E??.mkv`. Matching is case-insensitive within the current directory and
precedes pagination. The file manager's `case_sensitive` option is unavailable
on the Agent route.

For SMB organization, keep the source `FileItem.storage` and share-relative
`path` together. Downloader task paths mapped to SMB retain the `smb:` prefix;
never interpret them as local filesystem paths. Same-storage SMB copy, move,
and hard-link operations execute on the server and fail without downloading
and re-uploading the media when the server cannot perform them. This does not
change separate content-processing operations such as embedded music tags.
With `shares: ["video", "downloads"]`, paths start with the share name, such as
`/downloads/Movie.mkv` and `/video/Movie.mkv`. Legacy `share` keeps share-relative
paths. Cross-share moves copy on the server before deleting the source and are
not atomic; cross-share hard links are unsupported. Update saved directory and
downloader mappings when switching path modes.

## Overall Workflow

Conversions from other video sources to TMDB reuse cached community mappings
before matching names and share successful results. Browsing only looks up known
mappings to add a TheMovieDb link and preserves the original source identity.
`GET /api/v1/media/mapping` and `POST /api/v1/media/mapping/match` (an explicit
user click that runs the subscription conversion when no mapping is known) are
frontend helpers, without Agent operations; continue using `media.detail` and do
not construct extra HTTP requests.

1. Select the exact `operation_id` from the category index below.
2. Call `read_skill` again with `name="moviepilot-api"` and
   `file="api/<category>.md"` to load the complete standalone category
   contract. Do not use `read_file` for Skill documents.
3. The selected category file already includes the shared body Models needed to
   construct its calls; do not load a second Models document.
4. Build one gateway call with only declared fields. Preserve source-native
   identifiers and use the documented pagination fields. Pass object and array
   bodies as native JSON values, and pass null only when the selected operation
   allows it. The only string body is the literal `"dev"` for `system.upgrade.dev`.
   If a model JSON-encodes the whole body, every gateway entrypoint restores one
   layer of object, array, or null before validation and dispatch. Nested string
   values stay unchanged, and the selected operation's contract still applies.
   Never flatten operation fields next to `operation_id`: put each in its declared
   `path_params`, `query`, or `body` container. Do not copy pagination or filters
   from another operation. An `invalid_input` response names the failing field
   and includes `input_contract`; correct that field and all required fields
   before retrying. Invalid input is rejected before the API request is sent.
5. For a side effect, check authorization for the action, target, and scope.
   Reuse the user's explicit request or earlier authorization without asking
   again; ask only for missing material choices or expanded scope. Honor any
   confirmation required by the host, then execute the gateway call once.
6. Inspect `success`, `execution_outcome`, errors, empty results, and collection
   metadata before reporting or taking a dependent action. Never report a failure as success.
7. Verify writes with the category's read-back operation when the contract
   requires it; do not repeat a write whose outcome is `unknown`.

### Call Shape Examples

Replace example IDs with the exact identifiers returned by earlier calls. These
are separate operation contracts, not interchangeable parameter templates.

```json
{"operation_id":"media.detail","path_params":{"media_id":"27205"},"query":{"media_source":"tmdb","type_name":"\u7535\u5f71"}}
{"operation_id":"subscription.execution.list","query":{"limit":10}}
{"operation_id":"site.rss","query":{"page":1,"count":20}}
```

`media.detail` requires both the source-native ID and its source/type. Recent
subscription executions use `limit`, not `page` or `count`. `site.rss` lists
RSS-enabled sites; it does not accept a `site_id` filter.

For TV series, `media.detail` returns IMDb episode IDs as `tt` strings and TMDB
episode IDs as integers in `data.season_info[].episodes[].id`. A missing ID is
`null`. Use `episode_number` for the episode's position within its season.

`media.detail` and `transfer.file` accept `movie`, `tv`, or `music` in
`type_name`; `subscription.add` accepts the same values in `type`. The
corresponding Chinese labels remain supported.

## API Category Index

Each category file contains the complete operation contracts for its namespace.
Use the category contracts and frontmatter allowlist as the operation source of truth.

| Category | Detail file | Operation namespace | Use for |
| --- | --- | --- | --- |
| Configuration | [api/config.md](api/config.md) | `config.*` | identifiers, public/user settings, system setting discovery and updates |
| Dashboard | [api/dashboard.md](api/dashboard.md) | `dashboard.*` | media, storage, process, system, downloader, CPU, memory, network, and transfer summaries |
| Database | [api/database.md](api/database.md) | `database.backups.*` | administrator backup lifecycle |
| Download | [api/download.md](api/download.md) | `download.*` | download submission, clients, paths, active tasks, and history |
| Filter | [api/filter.md](api/filter.md) | `filter.*` | built-in/custom rules, groups, and testing |
| Library | [api/library.md](api/library.md) | `library.*` | existence and latest-media checks |
| Media | [api/media.md](api/media.md) | `media.*` | media search/detail, recognition, scraping, schedules, sources, people, seasons, and classification |
| Music | [api/music.md](api/music.md) | `music.*` | recognition, global and per-task CUE policy, exploration, albums, artists, text normalization, edition precedence, and cache administration |
| Plugin | [api/plugin.md](api/plugin.md) | `plugin.*` | plugin market, install/runtime, configuration, source, folders, ratings, releases, and statistics |
| Recommendation | [api/recommendation.md](api/recommendation.md) | `recommendation.*` | recommendation listings |
| Scheduler | [api/scheduler.md](api/scheduler.md) | `scheduler.*` | scheduler listing, progress, and execution |
| Search | [api/search.md](api/search.md) | `search.*` | title, torrent, result, and recommendation search |
| Site | [api/site.md](api/site.md) | `site.*` | site discovery, authentication, cookies, user data, resources, RSS, priorities, and statistics |
| Slash | [api/slash.md](api/slash.md) | `slash.*` | slash-command discovery and execution |
| Storage | [api/storage.md](api/storage.md) | `storage.*` | storage settings, browsing, directories, rename, and delete |
| Subscription | [api/subscription.md](api/subscription.md) | `subscription.*` | subscription CRUD, search/refresh, history, files, sharing, following, and status |
| Subtitle | [api/subtitle.md](api/subtitle.md) | `subtitle.search.*` | subtitle title and media search |
| System | [api/system.md](api/system.md) | `system.*` | versions, update, restart, modules, network, and usage |
| Torrent cache | [api/torrent.md](api/torrent.md) | `torrent.cache.*` | torrent-cache inspection, refresh, re-identification, and deletion |
| Transfer | [api/transfer.md](api/transfer.md) | `transfer.*` | transfer queue/history, file, naming, manual review, retry, and target path |
| Workflow | [api/workflow.md](api/workflow.md) | `workflow.*` | workflow definitions, actions, execution, sharing, and lifecycle |

Each category file is a standalone contract: it contains the operation details
and the shared request/response body Models needed by that category. If an
operation is added or moved, update its category file, this index, the
frontmatter allowlist, and the matching gateway contract together.

## API Surface Scope

Browser device registration at `POST /api/v1/message/webpush/subscribe` and `/unsubscribe`
is a web-login REST contract, not an additional operation in this skill. The server supplies
immutable active-account ownership; browsers provide the endpoint and complete keys. An
explicit logout cancels the local subscription and requests owner-scoped removal. Account
switches create a new endpoint, and stale browser tabs must not reclaim another account's
registration. Legacy ownerless records are excluded from personal and management delivery.
See `docs/webpush.md`; this guidance does not authorize raw HTTP outside the structured gateway.

System widget endpoints under `/api/v1/widget/*` are outside this skill and the Agent tool catalog.
Context, registration, and owner revocation use the existing main login. Snapshot reads and self
revocation use a separate, expiring, read-only Bearer; never use it as an ordinary API/MCP login
credential, or enable, rotate, or export widget grants on a user's behalf. Reading context must not
issue or rotate credentials. See `docs/widgets.md` for the protocol and user scope. System extensions
must not hold the main login token.

`GET /api/v1/plugin/history/{plugin_id}?force=false` reads one installed plugin (or instance)
from its bound repository without aggregating the market; unknown plugins return 404
and unbound plugins retain their local snapshot. Use `force=true` only
when a fresh index is needed; `/plugin/history/{plugin_id}` retains its default refresh.
Failed/missing indexes retry after five minutes; transport failures remain failures
for installation admission. Documentation queries read only the selected configured repository.

Plugin metadata may include `plugin_readme`, an optional HTTP(S) documentation link.
The UI resolves missing links through the admin REST endpoint
`GET /api/v1/plugin/readme/{plugin_id}?repo_url=...`, which returns `url` or null
without installing the plugin. This endpoint does not add an Agent operation.

The administrator UI uses GET /api/v1/plugin/market/page for paged display.
It returns items, total, revision, stale, refreshing and first-page options.
When an expired snapshot exists, it returns the persisted page immediately with
`refreshing=true` and refreshes in the background; clients may pass `wait=true`
to wait for the in-flight refresh and silently reload the new revision. Restart
at page one when the revision changes. Keep using plugin.market for the existing
MCP operation.

For installed plugins with a bound source, `plugin.market` only lists an update
when that repository has a newer version. A higher version in another repository
does not trigger `has_update`. Use `plugin.source.options` to inspect alternative
sources; switching sources still requires an explicit source change. Installed
plugins without a bound source retain market candidates for source selection.

Operations declare an identity scope: `public` reads external public metadata without account binding or approval; `bound_user` uses the host-verified channel authorization (Web uses its authenticated user ID); `admin` requires current administrator authority. Channel members do not need web-login accounts. Read-only does not mean public. Nicknames never establish identity. Personal subscriptions and downloads retain owner checks. See `docs/channel-authorization.md` for approval, migration, and account linking.

When identity resolution fails, relay the actual gateway remediation. Channel users send `/apply` and a MoviePilot web administrator approves through the authorization dialog opened from User Management. Existing web accounts may generate a one-time binding code in their profile and complete linking in their own bot private chat. Never substitute nicknames, group IDs, bot IDs, or an administrator account; do not diagnose authorization failure as a network error. Web users need no channel binding. Public operations remain available without approval.

This Skill is the complete callable MoviePilot business API surface for the
Agent. Every operation in `allowed-api-operations` has one exact parameter
contract in a category file and one matching MCP `tools/list` branch in the
default `full` schema mode. Clients explicitly sending
`X-MCP-Schema-Mode: compact` receive a best-effort projection for oversized
schemas; exact operation contracts remain available here and through
`GET /api/v1/mcp/tools/moviepilot_api/schema`. There is
no hidden fallback to an arbitrary REST route.

MoviePilot's underlying OpenAPI document is larger because it also serves the
web UI, authentication, account lifecycle, binary and streaming responses,
callbacks, compatibility endpoints, and GitHub recognition/presentation routes.
Those routes are deliberately not copied into this Skill. A non-listed route
must be one of the following before the Agent may use its capability:

- represented by one stable aggregate operation in this Skill;
- owned by `downloader-operation`, `mediaserver-operation`, or another domain
  Skill with its own exact action contract;
- reserved for host transport, identity, UI, streaming, binary, or diagnostic
  behavior and therefore unavailable as an Agent business action; or
- explicitly unapproved until a role, effect, confirmation, recovery, result,
  and English parameter contract is added.

The Web image proxy's `maxWidth` and `quality` parameters remain within this
binary UI transport boundary and add no Agent business operation. See the
[image proxy contract](../../docs/mcp-api.md) for URL validation and caching rules.

The maintained route-by-route inventory is the fixed registry in
`app/agent/policy/api.py`. The drift test fails when OpenAPI changes without an
explicit ownership decision.

The management recovery route `POST /api/v1/history/transfer/{history_id}/discard-corrupt`
is reserved for direct authenticated management clients and is not a callable
Agent operation. It clears corrupt task state while retaining the history record.

## Calling Contract

REST calls use the current account permissions for each operation, including streamed
searches. A 403 means the account lacks permission. Stop the operation and report the
missing permission. Site selection may return only the ID, name and enabled state.
Only superusers can read saved site credentials or change the origin of an existing
site. Omit unchanged credentials from site updates.

For failed histories with neither a destination path nor a destination snapshot,
`transfer.history.delete` reports requested destination cleanup as `already_missing`
and continues deleting the history. Source files are processed only with `deletesrc=true`.
Durable failures still require terminal-state and settlement-revision checks; never
delete task rows or settlement receipts directly.

MCP operation and field descriptions are written in Chinese; operation IDs, field names,
enum values, and request shapes retain their exact documented spelling. The compact schema
rewrites descriptions that refer to omitted branches; use the full schema for precise inputs.

Setting a subscription to state `S` stops queued and running automatic searches at safe
boundaries, including new-subscription and site-retry tasks. An explicit subscription search
can still search and download once while paused; cancel its execution batch to stop that run.
Pausing or cancelling does not remove tasks already submitted to the downloader.

Call the gateway with this shape:

```json
{
  "operation_id": "media.search",
  "path_params": {},
  "query": {"title": "The Wandering Earth", "type": "media"},
  "body": {}
}
```

### Common read and download contracts

`search.recommend` with `check_only=true` reads current status without loading search results.
Disabled recommendations return `disabled` immediately. `force=true` takes precedence over
the read-only flag and loads candidates to start a new task.
The browser endpoints `/media/status` and `/subscribe/calendar` are outside the Agent
operation catalog. Do not invent gateway calls for them. Card status uses only local
library records, visible subscriptions and locally cached mappings. A missing card match
does not rule out a cross-source match in an explicit subscription lookup.

The browser's optional `blocks` query on `/subscribe/page` and `poster_width` on
local `/mediaserver/chapter-image` URLs do not add Agent operations or change their
authorization. Use the declared fields of the selected operation.

Select the operation for the task first, then send only fields declared by that operation. Common verification contracts are:

| operation_id | `path_params` | `query` |
| --- | --- | --- |
| `subscription.find` | `media_id` | `media_source`; optional `season`, `music_type` |
| `subscription.list` | none | optional `page`, `count` |
| `download.tasks.active` | none | optional `page`, `count`, `name` |
| `site.list` | none | optional `page`, `count`, `name`, `status=all\|active\|inactive` |

For music searches, use `site.searchable` with `media_type=music` to find eligible sites.
Use `config.system.*` with `MusicIndexerSites` for the default site ID list. An empty
list selects all eligible sites. Nonempty search `sites` override the default for
one request. Music subscriptions use `MusicRssSites` independently. Empty selects all eligible music
sites. Individual subscriptions can narrow that set. Keep `IndexerSites` and `RssSites` independent.

`site.category` returns category entries without search settings. Category `id`
values may be integers or text; numeric strings retain the integer response.
Join selected IDs with commas for `site.resource`'s `query.cat`, preserving text IDs.

Subscription execution logs are browser resource endpoints:
`GET /api/v1/subscribe/{subscription_id}/logs` (SSE, or text with `length=-1`)
and `/logs/download` (ZIP). They require the existing resource Cookie and enforce
subscription ownership; they are not JSON gateway or MCP tools. Do not pass a
logfile path or try to call them through `call_api`. Read subscription status
through the supported subscription operations; completion of a search task does
not prove completion of the subscription.

The `download.add` body must contain `torrent_in` (at least `title` and `enclosure`) plus sibling `media_source` and `media_id`; do not put a magnet URI in `url`, or move media identity and filters into `query`. When a write returns `unknown`, never retry it; verify the actual state with a supported read operation first.

Preserve the candidate's `site` ID and download URL. For direct HTTP(S) torrents,
`site_cookie` may be omitted: the backend fills a missing Cookie and User-Agent
from the configured site only when the download URL matches its scheme, host,
and port. Without a site ID, this requires exactly one matching configured site.
Explicit credentials and proxy selection are preserved. Magnet and two-step
token exchange downloads retain their existing credential rules.

- Put route placeholders such as `subscribe_id`, `hashString`, `plugin_id`,
  `workflow_id`, `media_id`, `storage`, `rule_id`, and `name` in `path_params`.
- Put GET filters and control values in `query`. The gateway also accepts GET
  values in `body`, but use `query` consistently except for the protected secret
  flow below.
- Put POST, PUT, and PATCH request models in `body`.
- Preserve the exact source-native `media_source` + `media_id` returned by a
  search or detail response. For music, also preserve
  `music_type=recording|album|artist`; an artist is browse-only.
- Treat `success=false`, HTTP error data, empty results, and validation errors as
  real outcomes. Do not claim success without checking the response.
- `media.scrape` reports rejected media and failed NFO writes as business failures,
  including failures within a directory. For music albums, report its `message`:
  track titles, artists and numbers are retained by default; the music tag
  overwrite policy only updates reliably aligned tracks. An aligned count does
  not prove every tag changed. For concurrent custom-filter changes, re-read
  the rules and confirm the intended change before retrying a conflict.
- For `filter.draft.check`, list final group names in execution order in the optional
  `check_groups` field to simulate combined filtering. The resulting `warnings` are
  advisory. Submit only the draft and its revision to `filter.draft.save`. Both
  operations may report `rule_pattern_shadowed` when an earlier tier covers all
  matches of a later custom pattern, or `rule_logic_shadowed` when one or more
  earlier tiers cover every logical branch of a later tier.
- Respect an explicit `execution_outcome`: `pending` is accepted but unfinished,
  `unknown` means a write may have happened, and `replayed` means this call did
  not execute; `previous_status` describes the earlier receipt. Do not repeat an
  unknown write or change defaults merely to evade duplicate protection. In the built-in Agent,
  use `get_tool_execution` with the returned invocation ID; the host can reconcile
  supported non-sensitive setting replacements through a read-only check.
- When a built-in Agent preview contains `result_id` and `next_offset`, use
  `read_tool_result` for the next page instead of repeating the operation. These
  receipt and result tools are internal to the Agent, not external MCP tools.

## Agent Task And Conversation State

- For `agent_task` updates, `enabled=null` preserves the current enabled state. Renaming a paused task does not resume its schedule.
- `agent_task` pins both the execution account and channel authorization at creation. Channel members need the schedule capability, not a web-login account. Background APIs, tools, and subagents recheck that same identity and live authority. Recreate unconfirmed legacy channel tasks in the original conversation; never substitute a same-name account or fall back to the superuser.
- Traditional message sessions are scoped by channel, configured source, and user ID. A stop, clear, status query, or confirmation targets the current source's session.
- Background WebAgent completion appends the current turn to display history. Unprotected v1 complete snapshots keep their existing replacement contract; protected histories reject a versionless replacement with HTTP 428, and ordinary write conflicts return 409.
- V1 complete snapshot replacement retains hidden choice receipts so delayed snapshots cannot restore a selected card to pending; ordinary messages retain replacement behavior.
- Query `GET /api/v1/message/agent/history-capabilities` first. When the response advertises `history_versions: [2]`, use `X-MoviePilot-Agent-History: 2` and check the response header. Prepare new sessions before sending. Read existing sessions by canonical ID. Bind each input to its own `client_turn_id` and the current `expected_display_epoch`. Keep pending input until the same epoch's snapshot contains its committed receipt at or beyond the commit revision. Never retry execution automatically or overwrite the display during recovery. These REST routes add no gateway operations. See [the history contract](../../docs/mcp-api.md#webagent-%E7%89%88%E6%9C%AC%E5%8E%86%E5%8F%B2).
- Superusers can open other channels' and accounts' history as read-only display snapshots. Receipt recovery and versioned writes require the session owner's identity.
- Traditional WebAgent buttons only translate the callback into a follow-up message. The unversioned response includes `traditional=true` and `already_selected=false`. The v2 translation omits the claim flag and history receipt. Neither proves command execution.
- WebAgent choice callbacks save the first selection before replying. Replaying the same v2 callback turn always returns `already_selected=true` for feedback only. When a user explicitly checks execution, submit the original option with a fresh callback turn. A claimed selection returns `true` and must not launch another message. An unclaimed selection can retry the original value. Idle waiting workers do not count toward `is_processing`.
- WebAgent temporary attachments are scoped to their creating account. The same instance can reopen its registered references after a process restart. Ownership, the six-hour lifetime, and temporary file cleanup still apply. A missing or unauthorized download returns HTTP 404 while the history message remains readable.
- File creation with `overwrite=false` rejects a concurrent creator. Versioned edits reject a peer's intervening write; reread the file and use its current SHA before retrying.
- Market skill installation preserves an explicitly selected GitHub branch. If that branch is unavailable, treat installation as failed instead of silently switching branches.

## Subscription Identity And Workflow Recovery

- Preserve media type, source, media ID, season, episode group, and music entity type when finding or creating a subscription. Movies and TV series with the same numeric ID are distinct targets. Keep the episode group in source-based lookup.
- Concurrent creation for the same user and identity returns the existing subscription ID. An update to an existing target identity cancels that update; reread both subscriptions before deciding the next step.
- Changing the work, season, episode group, or music entity resets the previous target's download and upgrade progress. Missing episodes restart from the new total; clearing the episode group also changes the target.
- Servarr duplicate series additions return the real existing subscription ID. If a cancelled search loses its executor, lease expiry settles the cancellation and permits a new search.
- Workflow recovery retries failed nodes and nodes skipped because of failed dependencies while retaining successful node results. Editing a paused workflow keeps its timer disabled; Cron uses the host scheduler timezone.
- Workflow updates require `expected_definition_revision` from the latest `workflow.get`. A stale version returns `409`; reread and reconcile the draft before retrying. Updates only replace submitted definition fields and preserve omitted definition and runtime state.

## Testing A Saved Filter Group

For `filter.test`, send `trace=true` in `query` to inspect a saved group through the same
`filter_torrents` call used for subscription matching. Read `data.matched` and `data.priority`
for the result. Each entry in `data.levels` reports the expression, status, reason, and rule
IDs evaluated by Rust or Python during that call. Older Rust extensions, independent
plugin results, or changes to the inputs by plugins can leave `data.levels` empty or absent.
With `trace=true`, a plugin match without a priority returns `matched=true` and `priority=null`.
The test can succeed with no match. An inapplicable group skips every level. The test
resource uses the supplied title and subtitle with default values for other torrent fields.

## Collection Counts And Pagination

- Search SSE `manual_paging=true` is a Web-only page-by-page mode and adds no Agent
  operations; keep using the documented `search.*` operations. Web streams search
  sites concurrently and emit `append` previews before the final filtered page;
  only the completed result carries source state for advancing page numbers.
- Recent `search.results` snapshots belong to the authenticated user; search again after
  upgrading to populate them. Optional Web `done.diagnostics` uses `scope=page` for the current
  page. Skipped rule groups do not increase the resource rejection count.
- Page diagnostics `rule_id_invalid`, `rule_id_missing`, and `rule_syntax_invalid`
  describe configuration errors in selected applicable rule groups, not ordinary
  resource mismatches. Optional `warnings.rule_ids` preserves complete IDs and
  surrounding whitespace. Use rule APIs to rename IDs and references together;
  do not edit the database. Upgrade migration handles unambiguous legacy IDs;
  confirm ambiguous references manually instead of relaxing parsing or skipping rules.
- For list inspection, explicitly send the operation's documented pagination
  fields instead of requesting an unbounded legacy result. For optional legacy
  pagination, start with `query={"page":1,"count":20}`.
- For a count or summary request when the operation documents an exact total,
  send `query={"page":1,"count":1}` and read `collection.total_count`. This is
  the authoritative count after the endpoint's authorization scope and filters.
- A large item list or `tool_result_truncated=true` does not make the total
  unavailable. The gateway places `collection` before `data`, so its exact
  metadata remains visible in the bounded preview. Never query the MoviePilot
  database merely to recover a total already declared by the API contract.
- Use `database-operation` only for administrator diagnostics or aggregations
  that the business API cannot express. Do not use it as a fallback for an API
  list count. If an operation explicitly omits `collection.total_count`, do not
  infer a total from one page; continue its native pagination or state that the
  upstream total is unavailable.

## Cross-Skill Routing

For library browsing and season lists, `unplayed_count` only counts episodes already
in the library and unwatched by the queried user within that series or season.
Missing or unsupported counts remain unknown; never substitute `child_count`,
library membership, or playback progress, or infer that the user has watched everything.

Use `downloader-operation` for downloader instances, task inspection, and native
task control. Use `mediaserver-operation` for libraries, items, playback
sessions, scans, refreshes, and other native media-server capabilities.
Never bypass the gateway with an arbitrary URL.

For three or more read-only calls with paging or aggregation, load [Python aggregation](code-execution.md) and use `execute_code` when available.

## Reusable learning

When available, use `skills_list` and `skill_view` to read personal skills, and `skill_manage` only within the authorized authoring/review scope;
they never grant API operation scopes. Load the public domain skill with `read_skill` as usual.
Use `memory(target="user")` for cross-task preferences and `memory(target="memory")` for stable
environment facts. Procedures belong in the relevant skill, not duplicated in both stores.
A background proposal to replace/remove memory needs the user's explicit `/memory approve ID`;
never infer that confirmation from a tool result or a prior conversation.


### Download submission provenance

New records returned by `download.history.list` may include `note.subscription_download`:
`submission_type` (`initial` or `upgrade`), `best_version_full`, and the initial and upgraded episode lists.
Filling missing episodes remains an initial download even when quality upgrades are enabled.
A pack containing both missing and previously downloaded episodes counts as an upgrade and retains both lists.
Do not infer provenance from current subscription settings when an older history record has no marker.

Manual watched-state changes in the native App use REST `POST /api/v1/mediaserver/played`
with `server`, `item_id`, and boolean `played`. This requires the current user's valid
Emby/Jellyfin/Plex binding and never falls back to an administrator. A successful
unmark returns `success=true,data=false`; refresh authoritative item and parent
counts afterward. This REST route does not add a gateway or provider action.
