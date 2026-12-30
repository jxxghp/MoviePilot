---
name: database-operation
version: 28
description: >-
  Use this skill when you need to inspect, query, maintain, or carefully modify
  the MoviePilot database. This skill uses the bundled scripts/mp-db.py helper,
  which reads MoviePilot local settings itself and never requires database
  passwords or full PostgreSQL DSNs in the agent prompt. Applicable scenarios
  include data statistics, counts, aggregations, inspecting or fixing records,
  cleanup requests, and questions like "how many downloads", "show site stats",
  "delete old records", or "why is this subscription stuck".
allowed-tools: execute_command
---

# Database Operation

> All script paths are relative to this skill file.

Use `scripts/mp-db.py` for all database access. Do not extract database passwords, API tokens, or full PostgreSQL DSNs from the prompt. The script reads MoviePilot local settings and connects to SQLite or PostgreSQL internally.

## Scope And Boundaries

This skill is the direct SQL boundary. It is implemented as a Python script and
is appropriate when the agent must inspect records, run data statistics, repair
stuck state, or perform an explicitly requested database update.

Run the bundled copy from the MoviePilot program directory with its project
runtime, for example:

```bash
cd <MOVIEPILOT_ROOT>
python skills/database-operation/scripts/mp-db.py tables
```

The Agent command environment routes `python` to the project-specific `moviepilot-python`
entry when available and falls back to the project or Docker `VENV_PATH` Python otherwise.

The runtime sets `MOVIEPILOT_ROOT` for copied skills. If you run a copied
script directly from `<CONFIG_PATH>/agent/skills/`, set that variable to the
program directory first; otherwise the helper reports how to relocate it.
Use the project runtime instead of a system `python3`.

Prefer safer product surfaces first:

| Request | Preferred skill |
|---|---|
| Normal MoviePilot product operation | `moviepilot-api` structured operations |
| Operation outside the structured API catalog | A more specific Skill or explicit unsupported result |
| Slash commands or plugin/system command dispatch | `command-dispatch` |
| Manual file organization | `organize-files` |
| Retry failed transfer history records | `transfer-failed-retry` |

Use this skill as the final fallback for data access or mutation. It may run
`SELECT`, `INSERT`, `UPDATE`, `DELETE`, and schema-changing statements through
the bundled script, but broad or destructive writes still require explicit user
authorization.

System settings have two managed sources and should not normally be edited here:

- Runtime `Settings` variables are queried and updated by `moviepilot-api`
  operations `config.system.get` / `config.system.update`; updates perform type
  conversion and persist to `app.env`.
- `SystemConfigKey` values are stored in the database `systemconfig` table, but
  the same API operations must be preferred because they enforce registered
  keys, plugin mutation admission, value normalization, secret redaction, and
  configuration-change events.

Use direct SQL against `systemconfig` only for an explicitly authorized repair
when the managed API cannot complete the operation. The script blocks any
statement that references `systemconfig` until you pass `--show-secrets`, so
inspect the exact row first, avoid broad writes, and verify the managed API can
read the repaired value.

## Commands

List tables:

```bash
python scripts/mp-db.py tables
```

Show table schema:

```bash
python scripts/mp-db.py schema downloadhistory
```

Run a read query:

```bash
python scripts/mp-db.py query "SELECT COUNT(*) AS total FROM downloadhistory"
```

Read SQL from stdin or a file:

```bash
python scripts/mp-db.py query --file /path/to/query.sql
```

Run a write statement:

```bash
python scripts/mp-db.py write "UPDATE subscribe SET state = 'S' WHERE id = 123"
```

`query --write` is also supported for compatibility, but prefer the `write` subcommand for `INSERT`, `UPDATE`, `DELETE`, and schema changes.

SQLite also checks the actual table accesses while executing each statement,
including single-quoted table names and reads through views. The temporary
authorizer is removed when that statement finishes. PostgreSQL retains the
identifier check described below.

Statements that reference `systemconfig` are rejected until you add
`--show-secrets`, in read and write mode alike:

```bash
python scripts/mp-db.py query "SELECT key, value FROM systemconfig WHERE key = 'TMDB_API_KEY'" --show-secrets
```

The gate is per table, not per column, so even a count or key listing over
`systemconfig` needs the flag. Read normal settings through
`moviepilot-api` `config.system.get` instead, which redacts secrets for you,
and pass the flag only for an explicitly authorized repair.

## Workflow

1. Prefer existing MoviePilot tools or APIs for normal product workflows.
2. Use this skill for direct database inspection only when no existing tool covers the request.
3. For unknown schema, run `tables` first, then `schema <table>`.
4. For `SELECT` queries, execute directly with a narrow projection and an explicit `LIMIT` when reading rows.
5. For `INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `TRUNCATE`, `CREATE`, or `REPLACE`, use `write` and report the affected row count.

## Built-in Safety

- `query` defaults to read-only mode.
- `write` executes data updates and schema-changing statements directly.
- `query --write` remains available as a compatibility alias for write statements.
- Multiple SQL statements in one invocation are rejected.
- Keywords and semicolons inside SQL literals, quoted identifiers, and comments
  do not change a query into a write or a multi-statement request. Unclosed
  lexical structures remain invalid.
- Plain `SELECT` queries get a default `LIMIT 100` if no limit is present.
- `systemconfig` aggregates every instance-level API key, cookie and password,
  so it stays unreadable and unwritable until you pass `--show-secrets`. Quoted
  identifiers and schema-qualified names are recognized, so aliasing the table
  does not avoid the gate.
- Other tables are not gated. `site` and plugin data still hold per-site
  credentials, so keep the projection narrow instead of selecting whole rows.
- Results are returned exactly as stored. The agent may use sensitive values
  internally when needed, but must not echo secrets in the final user-facing
  response unless the user explicitly asks to inspect that value.

## Safety Rules

1. Confirm before destructive or broad write operations when the user has not already clearly authorized the exact change.
2. Suggest a backup before destructive operations such as `DELETE`, `DROP`, or `TRUNCATE`.
3. Never run `UPDATE` or `DELETE` without a `WHERE` clause unless the user explicitly intends to affect all rows.
4. Raw secrets, cookies, passkeys, hashed passwords, OTP secrets, API keys, or tokens may appear in tool output. Use them only for the requested operation and avoid repeating them in the final response unless explicitly requested. Never add `--show-secrets` to widen a search for a value another surface can already report.
5. Keep output small. Summarize large results instead of dumping them.

## Core Tables

`tables` returns the tables that exist in the current instance. The catalog below covers every MoviePilot ORM table plus Alembic metadata. Always treat the live `schema <table>` result as authoritative.

### `agentchat`
- Purpose: Stores Web Agent and messaging-channel session indexes, titles, previews, and message snapshots.
- Useful queries: Tracing Agent history or context restoration by user, session, or update time.
- Write boundary: Owned by the Agent conversation service; do not rewrite message JSON, counters, or ownership.
- Columns: `id`, `session_id`, `client_session_id`, `user_id`, `username`, `channel`, `source`, `original_chat_id`, `title`, `preview`, `agent_messages`, `display_messages`, `display_epoch`, `display_revision`, `history_key`, `history_protected`, `history_turns`, `history_pending_count`, `message_count`, `created_at`, `updated_at`

### `agentinvocation`
- Purpose: Durable Agent write invocation identity and last observed outcome, including confirmed asynchronous submission.
- Useful queries: Inspect an exact principal and session's running, unknown, pending, succeeded, or failed receipts; compare timestamps when diagnosing an interrupted write.
- Write boundary: Owned by the host's atomic claim and reconciliation path. Never change IDs, fingerprints, claim tokens, or statuses to bypass duplicate protection. Running and unknown records are recovery state; ordinary retention does not delete them. Pending means submission was confirmed, not that the external task finished. Raw arguments and tool output are not stored here.
- Columns: `id`, `principal_id`, `session_id`, `invocation_id`, `tool_name`, `arguments_digest`, `claim_token`, `status`, `summary`, `created_at`, `updated_at`

### `agenttask`
- Purpose: Stores one-shot or recurring Agent task definitions, triggers, and the latest execution summary.
- Useful queries: Inspecting task ownership, enablement, cron/run_at settings, and the latest result.
- Write boundary: Create, update, enable, disable, or delete tasks through the Agent task API.
- Columns: `id`, `name`, `content`, `trigger_type`, `cron_expression`, `run_at`, `enabled`, `user_id`, `username`, `execution_user_id`, `execution_user_identity`, `execution_authorization_id`, `session_id`, `channel`, `source`, `original_chat_id`, `last_status`, `last_run_at`, `last_result`, `last_run_id`, `run_count`, `created_at`, `updated_at`

### `agenttaskrun`
- Purpose: Stores the input snapshot, status, timestamps, and result of each Agent task execution.
- Useful queries: Auditing one run or correlating a failure with task_id, run_id, and trigger source.
- Write boundary: Execution evidence owned by the task runner; never fabricate rows or edit run status.
- Columns: `id`, `run_id`, `task_id`, `trigger_source`, `name`, `content`, `trigger_type`, `cron_expression`, `run_at`, `user_id`, `username`, `execution_user_id`, `execution_user_identity`, `execution_authorization_id`, `session_id`, `channel`, `message_source`, `original_chat_id`, `status`, `started_at`, `finished_at`, `result`

### `alembic_version`
- Purpose: Records the Alembic migration revision currently applied to the database.
- Useful queries: Diagnosing startup migration failures or a database/code revision mismatch.
- Write boundary: Never edit it directly; advance or roll back revisions only through Alembic.
- Columns: `version_num`

### `channelauthorization`
- Purpose: Stores per-instance channel authorization, approval state, scopes, and immutable business ownership.
- Useful queries: Inspecting requests, member capabilities, suspension, and legacy whitelist migration.
- Write boundary: Owned by channel authorization; never bypass approval, account linking, or live revocation with direct writes.
- Columns: `id`, `notification_id`, `channel`, `sender_id`, `display_name`, `status`, `role`, `scopes`, `user_id`, `user_identity`, `linked_user_id`, `aliases`, `created_at`, `updated_at`, `origin`, `reviewed_by`

### `channelbinding`
- Purpose: Stores web-initiated one-time channel binding digests and their five-minute expiry.
- Useful queries: Checking expiry or consumption without reading or reconstructing the original binding code.
- Write boundary: Consumed atomically by two-sided identity verification; never extend expiry, forge digests, or replace owners directly.
- Columns: `id`, `user_id`, `user_identity`, `expires_at`

### `channelinboundreceipt`
- Purpose: Stores short-lived digests of verified inbound channel events and their expiry times.
- Useful queries: Checking whether replay protection has recorded verified inbound events.
- Write boundary: Owned by verified ingress. The host claims and expires these rows in short database transactions.
- Columns: `id`, `expires_at`

### `channelruletaskgrant`
- Purpose: Stores scheduled-task grants derived from channel rules, tied to member and policy revisions.
- Useful queries: Inspecting which rule scopes and authorization revision granted an existing scheduled task.
- Write boundary: Owned by channel authorization. Never forge grants, change scopes, or bypass current policy and revocation checks.
- Columns: `id`, `member_id`, `member_version`, `policy_revision`, `scopes`

### `downloadfailure`
- Purpose: Stores stable fingerprints, media/torrent context, errors, and retry scheduling for failed downloads.
- Useful queries: Analyzing failure causes, retry counts, next retry time, and affected media or sites.
- Write boundary: Owned by download-failure compensation; retry or clean records through its business API.
- Columns: `id`, `fingerprint`, `type`, `title`, `year`, `media_source`, `media_id`, `seasons`, `episodes`, `site`, `site_name`, `torrent_id`, `torrent_name`, `torrent_size`, `downloader`, `source`, `error_message`, `retry_count`, `first_failed_at`, `last_failed_at`, `next_retry_at`

### `downloadfiles`
- Purpose: Maps downloader task hashes to full paths, save directories, relative files, and active state.
- Useful queries: Finding task files by downloader/download_hash or diagnosing savepath associations.
- Write boundary: Maintained by download and transfer flows; do not manually change state or path mappings.
- Columns: `id`, `downloader`, `download_hash`, `fullpath`, `savepath`, `filepath`, `torrentname`, `state`

### `downloadhistory`
- Purpose: Stores media identity, torrent, downloader, user, and recognition context for submitted downloads.
- Useful queries: Reviewing download history or tracing a media identity or hash back to its source.
- Write boundary: Written by the download use case; delete or correct records through the download-history API.
- Columns: `id`, `path`, `type`, `title`, `year`, `media_source`, `media_id`, `music_type`, `seasons`, `episodes`, `image`, `poster`, `downloader`, `download_hash`, `torrent_name`, `torrent_description`, `torrent_site`, `userid`, `username`, `owner_identity`, `task_reference`, `channel`, `date`, `note`, `media_category_id`, `media_category`, `classification_rule_id`, `classification_policy_revision`, `classification_source`, `episode_group`, `custom_words`

### `downloadpending`
- Purpose: Stores recovery state for download submissions accepted by a downloader but not yet confirmed as a visible task.
- Useful queries: Inspecting pending infohashes, target scopes, subscription links, expiry timestamps, and duplicate-submission locks.
- Write boundary: Recovery state owned by download reconciliation; never delete or alter rows manually to bypass duplicate protection, and ordinary history retention does not purge it.
- Columns: `id`, `pending_key`, `target_key`, `type`, `title`, `year`, `media_source`, `media_id`, `season`, `episodes`, `downloader`, `hashes`, `torrent_name`, `source`, `subscription_id`, `payload`, `submitted_at`, `last_checked_at`, `expires_at`

### `downloadtask`
- Purpose: Stores internal account bindings keyed by downloader instance and torrent hash, without downloader labels.
- Useful queries: Inspecting a task's immutable account owner and optional creation-history reference.
- Write boundary: Written atomically with new downloads; reuse preserves the owner and history cleanup keeps the binding. Never forge owners or use direct writes to claim another account's tasks.
- Columns: `id`, `downloader`, `download_hash`, `owner_identity`, `history_id`

### `localdirectory`
- Purpose: Stores the direct children and original card contributions of each local media directory.
- Useful queries: Checking directory counts and revision digests after an incremental refresh.
- Write boundary: Use a library scan to rebuild these rows. Keep paths and binary metadata private.
- Columns: `id`, `library`, `directory_id`, `parent_id`, `relative_path`, `digest`, `listing`, `cards`

### `localindexstate`
- Purpose: Tracks the committed generation and configuration scope of each local library.
- Useful queries: Comparing the published generation with a completed scan.
- Write boundary: Only the library synchronizer can advance this marker. Membership is checked separately.
- Columns: `id`, `library`, `scope_key`, `fingerprint`, `generation`, `manifest`

### `locallibraryrevision`
- Purpose: Stores the last published directory fingerprint for each local library.
- Useful queries: Checking whether an indexed library has a current snapshot after a refresh.
- Write boundary: The synchronizer publishes these fingerprints and media rows together. Refresh the library to rebuild them.
- Columns: `id`, `library`, `fingerprint`

### `localmediaentry`
- Purpose: Indexes local works, seasons and playable entries per library.
- Useful queries: Checking parent relationships and counts for a published library.
- Write boundary: Use authorized library APIs for member queries. Refresh the library to repair the index.
- Columns: `id`, `library`, `item_id`, `work_id`, `parent_id`, `kind`, `provider`, `provider_id`, `title`, `original`, `initial`, `year`, `premiere`, `rating`, `modified`, `detail`

### `localmediaversion`
- Purpose: Links each file version to its local work, directory and classification evidence.
- Useful queries: Checking version counts in an authorized library.
- Write boundary: Keep paths private and let the server verify current membership and ratings before playback.
- Columns: `id`, `library`, `version_id`, `item_id`, `work_id`, `directory_id`, `relative_path`, `modified`, `classification`, `nfo_stamp`

### `localwatchrecord`
- Purpose: Stores private local playback progress and resumable items by member.
- Useful queries: Inspecting the authenticated member's resume counts and migration status.
- Write boundary: Use the local playback APIs or the offline watch migration command. Direct writes can break session ordering and resume queries.
- Columns: `id`, `username`, `item_id`, `updated`, `resumable`, `value`

### `mcpapikey`
- Purpose: Stores per-user personal MCP API key metadata, expiry, last-used timestamp, and SHA-256 digests; raw secrets are never stored and credentials are restricted to MCP endpoints.
- Useful queries: Authorized diagnostics of a user's MCP key ownership, expiry, or revocation status without disclosing digests.
- Write boundary: Security-sensitive; create or revoke only through the authenticated /api/v1/mcp/keys API. Never insert keys, extend expiry, change ownership, or copy digests into login credentials.
- Columns: `id`, `key_id`, `user_id`, `owner`, `name`, `key_prefix`, `secret_digest`, `read_only`, `scopes`, `created_at`, `expires_at`, `last_used_at`

### `mediaserverfavorite`
- Purpose: Stores per-user media-server item favorites keyed by immutable owner identity, server name, and item ID.
- Useful queries: Checking or listing a user's favorited movies, series, seasons, or episodes across media servers.
- Write boundary: Manage changes through the mediaserver favorite API endpoints so ownership and metadata snapshots stay valid.
- Columns: `id`, `user_id`, `owner`, `server`, `server_type`, `item_id`, `item_type`, `media_type`, `title`, `year`, `link`, `use_cookies`, `created_at`

### `mediaserveritem`
- Purpose: Stores the local index and canonical media identity projected from media-server libraries.
- Useful queries: Checking library presence, server/library/path placement, and season information.
- Write boundary: This is a rebuildable projection; writes and cleanup belong to media-server synchronization.
- Columns: `id`, `server`, `library`, `item_id`, `item_type`, `title`, `title_initial`, `original_title`, `year`, `media_source`, `media_id`, `path`, `seasoninfo`, `note`, `lst_mod_date`

### `message`
- Purpose: Stores inbound and outbound messages, channels, content, attachments, users, and timestamps.
- Useful queries: Paging notification history, distinguishing direction, or tracing duplicates by source.
- Write boundary: Written by messaging and notification services; clean it through the message API or retention job.
- Columns: `id`, `channel`, `source`, `mtype`, `title`, `text`, `image`, `poster`, `link`, `userid`, `reg_time`, `action`, `note`

### `musicartistalias`
- Purpose: Stores MusicBrainz artist IDs, canonical names, confirmed source-name or alias mappings, alias locale/type/primary metadata, and an optional manual display-name override.
- Useful queries: Checking whether a previously seen music artist name already resolves to one MusicBrainz identity.
- Write boundary: Written by optional artist-name normalization during music transfer; preserve ambiguous names and never merge identities by alias text alone. A manual display_name override applies to one MusicBrainz artist.
- Columns: `id`, `musicbrainz_artist_id`, `canonical_name`, `alias_name`, `alias_key`, `alias_locale`, `alias_type`, `alias_primary`, `display_name`

### `outboxmessage`
- Purpose: Stores externally visible side-effect intents committed atomically with business transactions.
- Useful queries: Diagnosing pending/processing/failed state, leases, attempts, and the last error.
- Write boundary: Owned by the Outbox Dispatcher state machine; never mark completion or delete undelivered events manually.
- Columns: `id`, `event_key`, `topic`, `payload_version`, `payload`, `notification_progress`, `status`, `attempt`, `next_retry_at`, `lease_until`, `last_error`, `created_at`, `completed_at`

### `passkey`
- Purpose: Stores WebAuthn/PassKey credentials, public keys, signature counters, and activation state.
- Useful queries: Authorized authentication diagnostics such as ownership, activation, and last use.
- Write boundary: Security-sensitive; manage it only through the PassKey API and never disclose credential material.
- Columns: `id`, `user_id`, `credential_id`, `public_key`, `sign_count`, `name`, `aaguid`, `created_at`, `last_used_at`, `is_active`, `transports`, `rp_id`, `platform`, `user_handle`

### `plugindata`
- Purpose: Stores plugin-owned JSON values isolated by plugin_id and key.
- Useful queries: Diagnosing persistence or migration issues for one explicitly identified plugin and key.
- Write boundary: The plugin owns these values; prefer plugin capabilities or the plugin-data API.
- Columns: `id`, `plugin_id`, `key`, `value`

### `pluginidentity`
- Purpose: Stores trusted source, payload source, version, receipt, and CAS revision for a physical plugin package.
- Useful queries: Auditing source binding, package generation, payload application, or identity conflicts.
- Write boundary: Plugin supply-chain state owned exclusively by installation and update transactions.
- Columns: `id`, `plugin_id`, `normalized_plugin_id`, `trusted_source_type`, `trusted_source_key`, `binding_basis`, `payload_source_type`, `payload_source_key`, `declared_version`, `package_generation`, `declared_metadata`, `payload_receipt`, `revision`, `created_at`, `updated_at`, `bound_at`, `payload_applied_at`

### `plugininstallation`
- Purpose: Stores plugin installation phase, membership target, identity revisions, and backup state.
- Useful queries: Diagnosing interrupted installations, rollback conditions, and package or backup presence.
- Write boundary: Owned by the plugin installation state machine; never advance phase or overwrite evidence manually.
- Columns: `id`, `transaction_id`, `plugin_id`, `phase`, `membership_before`, `host_enabled_before`, `membership_target`, `identity_before_revision`, `identity_target_revision`, `package_existed`, `persistent_backup_existed`, `created_at`, `updated_at`, `schema_version`

### `plugininstance`
- Purpose: Stores one row per shared-source plugin runtime instance, covering both clones and the host plugin itself (instance_id equals source_plugin_id, so equality identifies the host and inequality a clone), together with that instance's display overrides, its own log-level override and the moment that override expires, and the plugin's own configuration payload. A clone exists exactly while its row exists, so deleting the row uninstalls the clone and discards its configuration.
- Useful queries: Diagnosing clone naming and ownership, inspecting what a plugin or one of its clones is configured with, or finding which instance currently overrides the global log level and until when.
- Write boundary: Owned by the plugin instance, plugin configuration, and plugin log-level APIs; never edit rows directly.
- Columns: `id`, `instance_id`, `source_plugin_id`, `plugin_name`, `plugin_desc`, `plugin_icon`, `is_default_target`, `is_enabled`, `log_level`, `log_expires_at`, `config_data`, `created_at`, `updated_at`

### `pluginmarketitem`
- Purpose: Stores the filter fields, public ranking metrics and card data of the latest plugin market snapshot.
- Useful queries: Checking the visible catalog, filter matches or ordering after a refresh.
- Write boundary: Recreated by market refresh. Never use these cached rows to authorize installation or an update.
- Columns: `id`, `is_update`, `authors`, `name`, `search_text`, `author`, `labels`, `repo`, `repo_url`, `add_time`, `installs`, `rating`, `payload`

### `pluginmarketsnapshot`
- Purpose: Records the market configuration fingerprint, revision, publication time and global filter options.
- Useful queries: Diagnosing stale or missing market results across restarts.
- Write boundary: Published together with pluginmarketitem. Refresh the market to replace both tables.
- Columns: `id`, `scope`, `revision`, `refreshed`, `options`

### `searchsession`
- Purpose: Stores the page cursor and pending candidates of one unfinished subscription search task, without site credentials; removed when the task ends and purged after 14 days without updates.
- Useful queries: Diagnosing a paused or resumed paged search through task_id, version, and updated_at.
- Write boundary: Written only under the queue task lease with version CAS; never edit payloads, they can skip pages or resubmit candidates.
- Columns: `id`, `task_id`, `version`, `payload`, `updated_at`

### `site`
- Purpose: Stores private-tracker URLs, RSS, credentials, rate limits, proxy state, and downloader binding.
- Useful queries: Inspecting enablement, domain, rate limits, or downloader binding with minimal credential exposure.
- Write boundary: Contains cookies, API keys, and tokens; manage it through the site API.
- Columns: `id`, `name`, `domain`, `url`, `pri`, `rss`, `cookie`, `ua`, `apikey`, `token`, `proxy`, `filter`, `render`, `public`, `note`, `limit_interval`, `limit_count`, `limit_seconds`, `timeout`, `is_active`, `lst_mod_date`, `downloader`

### `siteicon`
- Purpose: Caches site names, domains, icon URLs, and Base64 icon content.
- Useful queries: Diagnosing missing icons, incorrect domain mapping, or cache generation.
- Write boundary: Rebuildable cache owned by site-icon synchronization; direct writes are not recommended.
- Columns: `id`, `name`, `domain`, `url`, `base64`

### `sitestatistic`
- Purpose: Aggregates site request successes, failures, durations, latest state, and diagnostic notes.
- Useful queries: Comparing site availability, failure rate, and the most recent access state.
- Write boundary: Accumulated by site access statistics; never edit counters to conceal runtime behavior.
- Columns: `id`, `domain`, `success`, `fail`, `seconds`, `lst_state`, `lst_mod_date`, `note`

### `siteuserdata`
- Purpose: Stores tracker account level, traffic, ratio, seeding, and unread-message data.
- Useful queries: Inspecting account state, traffic trends, seeding volume, and the latest collection error.
- Write boundary: A site-scraping projection refreshed by synchronization; do not edit it directly.
- Columns: `id`, `domain`, `name`, `username`, `userid`, `user_level`, `join_at`, `bonus`, `upload`, `download`, `ratio`, `seeding`, `leeching`, `seeding_size`, `leeching_size`, `seeding_info`, `message_unread`, `message_unread_contents`, `err_msg`, `updated_day`, `updated_time`

### `subscribe`
- Purpose: Stores active movie, TV, or music subscriptions, filters, progress, and download targets.
- Useful queries: Inspecting state, missing episodes/tracks, quality rules, site scope, and match progress.
- Write boundary: Create, update, search, or delete through the subscription API to preserve state-machine consistency.
- Columns: `id`, `activity_key`, `identity_key`, `name`, `year`, `type`, `search_interval`, `keyword`, `media_source`, `media_id`, `music_type`, `total_tracks`, `downloaded_tracks`, `season`, `poster`, `backdrop`, `vote`, `description`, `filter`, `include`, `exclude`, `quality`, `resolution`, `effect`, `audio_quality`, `audio_format`, `min_bitrate`, `min_bit_depth`, `min_sample_rate`, `total_episode`, `start_episode`, `lack_episode`, `note`, `state`, `last_search`, `last_update`, `date`, `username`, `owner_identity`, `sites`, `downloader`, `best_version`, `best_version_full`, `current_priority`, `current_audio_format`, `current_bitrate`, `current_bit_depth`, `current_sample_rate`, `episode_priority`, `save_path`, `search_imdbid`, `manual_total_episode`, `custom_words`, `media_category_id`, `media_category`, `filter_groups`, `episode_group`

### `subscribeactivity`
- Purpose: Structured subscription business events and resumable search-round progress, recorded after the feature upgrade.
- Useful queries: Inspecting event summaries, frozen filter rules, safe resource decisions and retry attempts through the authenticated subscription activity API.
- Write boundary: Owned by subscription transactions and activity observation. Never reconstruct events by parsing runtime logs or modify submitted-download facts directly.
- Columns: `id`, `activity_key`, `event_id`, `kind`, `source`, `status`, `started_at`, `finished_at`, `counts`, `details`, `tracking`
- `activity_key` links the original subscription to its completed history independently of reused integer IDs. `tracking` contains internal hashed deduplication keys and is excluded from API responses.

### `subscribehistory`
- Purpose: Stores snapshots of completed or archived subscriptions and their final filter state.
- Useful queries: Auditing historical subscriptions, media identity, completion criteria, and filter configuration.
- Write boundary: Generated by subscription completion and archival; restore or delete through its business API.
- Columns: `id`, `activity_key`, `name`, `year`, `type`, `search_interval`, `keyword`, `media_source`, `media_id`, `music_type`, `total_tracks`, `season`, `poster`, `backdrop`, `vote`, `description`, `filter`, `include`, `exclude`, `quality`, `resolution`, `effect`, `audio_quality`, `audio_format`, `min_bitrate`, `min_bit_depth`, `min_sample_rate`, `total_episode`, `start_episode`, `date`, `username`, `owner_identity`, `sites`, `best_version`, `best_version_full`, `current_priority`, `current_audio_format`, `current_bitrate`, `current_bit_depth`, `current_sample_rate`, `episode_priority`, `save_path`, `search_imdbid`, `custom_words`, `media_category_id`, `media_category`, `classification_rule_id`, `classification_policy_revision`, `classification_source`, `filter_groups`, `episode_group`

### `subscriptionsearchbatch`
- Purpose: Stores durable subscription search batches, source, aggregate state, counts, and cancellation requests.
- Useful queries: Inspecting user-visible search progress, recovery state, cancellation, and terminal outcomes.
- Write boundary: Owned by subscription search orchestration; create and cancel batches through the subscription API.
- Columns: `id`, `batch_id`, `source`, `state`, `priority`, `total_count`, `finished_count`, `failed_count`, `cancelled_count`, `skipped_count`, `cancel_requested`, `created_at`, `updated_at`, `started_at`, `finished_at`, `last_error`

### `subscriptionsearchtask`
- Purpose: Stores one durable subscription search task per batch and subscription with leases and execution phases.
- Useful queries: Diagnosing queued, running, failed, cancelled, or recovered work and its current site.
- Write boundary: Advanced only by the search queue lease state machine; never rewrite leases or terminal states manually.
- Columns: `id`, `task_id`, `batch_id`, `subscription_id`, `active_key`, `source`, `priority`, `position`, `state`, `phase`, `current_site_id`, `pending_site_ids`, `attempt_count`, `cancel_requested`, `lease_owner`, `lease_token`, `lease_expires_at`, `available_at`, `created_at`, `updated_at`, `started_at`, `finished_at`, `last_error`

### `subscriptionsitebudget`
- Purpose: Stores per-site subscription search concurrency, cooldown, health, and fairness state.
- Useful queries: Diagnosing site pressure, cooldown deferrals, recent failures, and active search ownership.
- Write boundary: Owned by the subscription site-budget coordinator; do not clear cooldowns or counters by direct SQL.
- Columns: `id`, `site_id`, `lease_owner`, `lease_token`, `lease_expires_at`, `next_allowed_at`, `consecutive_failures`, `success_streak`, `last_outcome`, `last_error`, `updated_at`

### `systemconfig`
- Purpose: Stores JSON business configuration values keyed by SystemConfigKey.
- Useful queries: Verifying the physical value only when the managed settings API behaves unexpectedly.
- Write boundary: Use config.system.get/update first; direct writes bypass validation, events, and plugin admission.
- Columns: `id`, `key`, `value`

### `transferexecutionstep`
- Purpose: Stores intent, attempt identity, state, and result evidence for each durable transfer operation.
- Useful queries: Diagnosing stuck, failed, or repeated steps by task_id or operation_id.
- Write boundary: Owned by the transfer execution state machine and lease CAS; never force state transitions manually.
- Columns: `id`, `task_id`, `operation_id`, `checkpoint_fingerprint`, `ordinal`, `phase`, `kind`, `state`, `attempt_token`, `attempt_count`, `intent_version`, `intent_payload`, `result_version`, `result_payload`, `last_error`, `prepared_at`, `started_at`, `completed_at`, `updated_at`

### `transferhistory`
- Purpose: Stores transfer source, destination, mode, media identity, download linkage, and outcome.
- Useful queries: Reviewing success/failure history, destination paths, media classification, and download linkage.
- Write boundary: Written by transfer settlement or the external registration API; never insert history rows directly. External rows preserve administrator audit and file verification evidence; actor_id is the authoritative identity and actor_name is a bounded display snapshot. Old rows have unknown origin.
- Columns: `id`, `transfer_task_id`, `transfer_settlement_revision`, `origin`, `registration`, `src`, `src_storage`, `src_fileitem`, `dest`, `dest_storage`, `dest_fileitem`, `mode`, `type`, `media_category_id`, `category`, `classification_rule_id`, `classification_policy_revision`, `classification_source`, `title`, `year`, `media_source`, `media_id`, `music_type`, `total_tracks`, `audio_format`, `audio_lossless`, `bit_depth`, `sample_rate`, `bitrate`, `seasons`, `episodes`, `image`, `downloader`, `download_hash`, `status`, `errmsg`, `retry_count`, `auto_paused`, `failure_stage`, `recovery_action`, `cleanup_status`, `cleanup_error`, `date`, `files`, `episode_group`, `episode_format`, `episode_detail`, `episode_offset`, `episode_part`

### `transferpending`
- Purpose: Durably stores pending transfer input, plans, checkpoints, leases, retries, manual review state, and one short-lived pending manual identity authorization.
- Useful queries: Diagnosing restart recovery, expired leases, retry_wait, terminal failures, or manual review.
- Write boundary: Core durable state machine advanced only by planning, execution, retry, and review services.
- Columns: `id`, `task_id`, `storage`, `src_path`, `created_at`, `state`, `updated_at`, `last_error`, `input_version`, `planning_input`, `input_fingerprint`, `checkpoint_version`, `checkpoint_payload`, `planned_at`, `lease_owner`, `lease_token`, `lease_expires_at`, `heartbeat_at`, `attempt_count`, `execution_state`, `execution_version`, `execution_payload`, `execution_fingerprint`, `retry_generation`, `retry_count`, `retry_due_at`, `retry_requested_by`, `retry_reason`, `manual_identity_authorization`, `settlement_revision`, `terminal_history_id`, `manual_review_revision`, `reviewed_at`, `reviewed_by`, `review_reason`, `review_decision`

### `transfersettlementreceipt`
- Purpose: Stores immutable terminal settlement receipts with contiguous revisions per transfer task.
- Useful queries: Verifying that history, pending deletion, and execution fingerprints were settled reliably.
- Write boundary: Idempotency and audit evidence; append revisions only and never overwrite or delete old receipts.
- Columns: `id`, `task_id`, `history_id`, `settlement_revision`, `outcome`, `execution_fingerprint`, `lease_token`, `history_status`, `src`, `src_storage`, `pending_deleted`, `error`, `created_at`, `updated_at`

### `user`
- Purpose: Stores user accounts, password hashes, administrator state, OTP, permissions, and preferences.
- Useful queries: Authorized diagnostics of account state, permissions, or authentication configuration.
- Write boundary: Security-sensitive; manage through user, permission, password, and two-factor APIs.
- Columns: `id`, `name`, `account_type`, `email`, `hashed_password`, `is_active`, `is_superuser`, `avatar`, `is_otp`, `otp_secret`, `permissions`, `settings`, `notification_identity`

### `userconfig`
- Purpose: Stores per-user JSON configuration isolated by username and key.
- Useful queries: Inspecting UI preferences, message clear cursors, or other personalized state.
- Write boundary: Modify through the owning user or messaging API to preserve key semantics.
- Columns: `id`, `username`, `key`, `value`

### `webpushsubscription`
- Purpose: Stores browser push endpoints, keys, immutable account ownership, and registration revisions.
- Useful queries: Checking account-specific delivery, device registration conflicts, and expired endpoint cleanup.
- Write boundary: Owned by the browser notification service. Use authenticated registration or cancellation APIs; never replace owners, copy keys, or bypass revision checks through direct writes.
- Columns: `id`, `endpoint_digest`, `endpoint`, `p256dh`, `auth`, `user_id`, `owner`, `revision`

### `widgetregistration`
- Purpose: Stores expiring, read-only widget grants per user and installation; only a digest of the dedicated Bearer is stored, never the raw secret or the main login token.
- Useful queries: Authorized diagnostics of one user's installation ownership, expiry, or revoked widget access; never disclose credential digests or inventory other users' installations.
- Write boundary: Security-sensitive; register, rotate, or revoke only through the authenticated widget API. Never insert grants, change ownership or expiry, or copy a digest into a login credential.
- Columns: `id`, `registration_id`, `installation_id`, `user_id`, `owner`, `secret_digest`, `expires_at`

### `workflow`
- Purpose: Stores workflow definitions, triggers, action graphs, execution context, and runtime state.
- Useful queries: Inspecting scheduled/event workflows, pause state, current action, run count, and failures.
- Write boundary: Create, modify, run, pause, or reset through the workflow API.
- Columns: `id`, `name`, `description`, `timer`, `trigger_type`, `event_type`, `event_conditions`, `state`, `definition_revision`, `current_action`, `result`, `run_count`, `actions`, `flows`, `context`, `execution_config`, `execution_state`, `add_time`, `last_time`

## Database Action Contract

- `tables`: `arguments={}` lists current database tables.
- `schema`: `arguments={"table_name":"downloadhistory"}`; table_name must come from `tables`.
- `query`: `arguments={"sql":"SELECT ...","limit":100,"write":false}`; provide exactly one of sql and file. SELECT/WITH/EXPLAIN are allowed by default.
- `write`: `arguments={"sql":"UPDATE ... WHERE ..."}`; provide exactly one of sql and file and only one statement.
- `file` is a local SQL path readable by the MoviePilot process. MCP clients normally send `sql` directly.

Use the live `schema` result instead of guessing columns from older documentation. Treat `media_source` and `media_id` as one atomic identity pair.

## Common Queries

Total downloads:

```sql
SELECT COUNT(*) AS total FROM downloadhistory
```

Recent download history:

```sql
SELECT title, year, type, torrent_site, date FROM downloadhistory ORDER BY id DESC LIMIT 10
```

Failed transfers:

```sql
SELECT id, title, src, errmsg, date FROM transferhistory WHERE status = 0 ORDER BY id DESC LIMIT 10
```

Active subscriptions:

```sql
SELECT name, year, type, season, state, lack_episode FROM subscribe WHERE state = 'R' LIMIT 50
```

Site upload/download statistics:

```sql
SELECT name, domain, upload, download, ratio, bonus, seeding, user_level FROM siteuserdata ORDER BY upload DESC LIMIT 50
```

Media library statistics:

```sql
SELECT server, library, COUNT(*) AS count FROM mediaserveritem GROUP BY server, library
```

Site access success rate:

```sql
SELECT domain, success, fail, ROUND(success * 100.0 / (success + fail), 1) AS success_rate FROM sitestatistic WHERE success + fail > 0 ORDER BY success_rate DESC LIMIT 50
```

Plugin data keys:

```sql
SELECT plugin_id, key FROM plugindata ORDER BY plugin_id, key LIMIT 100
```

## SQL Dialect Notes

| Feature | SQLite | PostgreSQL |
|---|---|---|
| Boolean values | `0` / `1` | `false` / `true` |
| String concat | `||` | `||` or `CONCAT()` |
| Current time | `datetime('now')` | `NOW()` |
| JSON access | `json_extract(col, '$.key')` | `col->>'key'` |
| Case-insensitive match | `LIKE` | `ILIKE` |

## Troubleshooting

- Missing dependency: run inside the MoviePilot project environment so SQLAlchemy and database drivers are available.
- Connection failure: verify MoviePilot config with `moviepilot doctor`.
- Table not found: run `python scripts/mp-db.py tables`, then inspect the table with `schema`.
