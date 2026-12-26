# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `tempest_get_stations` and `tempest_get_station_details` accept `refresh`,
  bypassing the memory and disk caches. `station_not_found` and station-scoped
  `auth_forbidden` repairs now call `tempest_get_stations` with
  `refresh: true`, so a cached list cannot hand back the rejected station.
- Observation results carry `observation_available` (false when `obs` is
  empty).
- `tempest_get_forecast` accepts `hours=0` / `days=0` to skip a series.
- New error code `unknown_tool`: a call to an unregistered tool name now
  returns the structured error envelope with a repair to
  `tempest_get_capabilities` instead of FastMCP's plain text.

- `tools/list`, `resources/list`, `resources/templates/list` and
  `resources/read` results carry a SEP-2549 cache freshness hint on
  2026-07-28 and later (`ttlMs=3600000`, `cacheScope="public"`), replacing the
  "do not reuse" default (#122). None of these change while the server runs;
  tool-call results stay uncacheable. The hint is described in the
  instructions and in the capability contract's `caching` section, so the
  capability fingerprint changes.

- Reading an unknown resource URI returns the error envelope in JSON-RPC
  `error.data` (new code `resource_not_found`, JSON-RPC `-32602`) with a
  `repair` to `tempest_get_capabilities`, instead of FastMCP's bare message.
  On this carrier the code and message are spelled `machine_code` and
  `human_message`. The requested URI is not echoed, since it is
  caller-supplied text.
- Server display metadata for client pickers: `description`, `website_url`
  and an icon.

### Changed

- **Breaking:** `hours` and `days` on `tempest_get_forecast` are validated
  strictly, like `station_id`: `true`, `"3"` and `3.0` are rejected instead of
  being coerced (`true` used to mean 1 hour and `false` to drop the series).
  Such a value gets no `repair`; `details.allowed` gives the bounds.
- **Breaking:** every error carries `retry_after_ms`. It was omitted when
  `temporary` was false; it is now always present and `null` unless the error
  is temporary with a known delay.
- **Breaking:** forecast values are no longer passed through the
  `weatherflow4py` decoder before validation, which had altered them:
  - `current_conditions.precip_accum_local_day` and
    `precip_accum_local_yesterday` keep their fractions (1.9 was reported
    as 1).
  - `current_conditions.uv` is a float and keeps its fraction, like the
    hourly forecast's and the observation's `uv` (it was an integer).
  - Lightning counts and distance WeatherFlow did not report are omitted
    (null with `detailed=true`) instead of `0`, so a present `0` is a
    measured zero.
  - `current_conditions.lightning_strike_count` and `precip_accum_last_1hr`
    are populated; the decoder dropped them, so they were always null.
  - `precip_type` is WeatherFlow's own string. It is no longer rewritten
    (`mixed_winter_precip` became `sleet`; an absent or unrecognized value
    became `none`).
  - An unrecognized `conditions`, `icon` or wind-direction string no longer
    fails the whole forecast with `upstream_invalid_response`.
  - The forecast's `units.units_direction` is validated like the other
    units, so an unrecognized value reports `upstream_invalid_response`; the
    decoder dropped the field.
- **Breaking:** a station item with no `device_id` reports `null` instead of
  `-1`. Station data cached on disk before this change keeps the old `-1`
  until it expires (`WEATHERFLOW_DISK_CACHE_TTL`) or is fetched with
  `refresh=true`.
- The server advertises only what it serves. `prompts`, `logging` and the
  MCP Apps UI extension are no longer advertised, and `tools.listChanged`,
  `resources.listChanged` and `resources.subscribe` are `false`; FastMCP
  advertised all of them by default although this server uses none. The
  advertisement is built from an allowlist (tools and resources), so a
  capability or extension a later FastMCP adds is not advertised either. The
  capability summary's `protocol.advertised_capabilities` states this.
- Instructions are shorter (about 3,800 characters, from 5,800) so the whole
  text fits Claude Code's 4,096-character default. The cache directory and
  size, the list cache hint, and the protocol paragraph moved to the
  capability summary; the caching rule is now a directive about when to pass
  `refresh=true`.
- `tools/list` is about 1.1 KB smaller: nullable scalar fields in output
  schemas use `{"type": [T, "null"]}` instead of an `anyOf` union,
  `default: null` annotations are dropped, and each tool's error list is
  compressed.
- `tempest_get_observation` lists every kind of field that needs
  `detailed=true`, not only the derived metrics.
- `fingerprint_covers` states what the fingerprint does not hash (the
  capability advertisement and display metadata). The fingerprint value
  changes with this release.
- Tools share one HTTP session for the life of the server, so back-to-back
  calls reuse a connection.
- Requires FastMCP 4.2.11 or later. `weatherflow4py` and `marshmallow` are no
  longer dependencies; `aiohttp` is now a direct one.
- **Breaking:** `invalid_argument` repairs no longer silently drop an
  unusable optional value (which applied its default — e.g. a bad `refresh`
  became `refresh=false`). Such errors carry no `repair`; `details.allowed`
  gives the published type and bounds of every rejected argument, including
  an out-of-range one that would otherwise have been clamped. Clamped values
  are disclosed in `details.repair_changes`, which is present only alongside
  a `repair`.
- **Breaking:** `station_id` is validated strictly: `true`, `"1"` and `1.0`
  are rejected instead of being coerced.
- **Breaking:** forecast `truncated` now also flags an upstream shortfall
  against the default depth (6 hourly / 2 daily) when an axis is omitted.
- Station details keep `device_id` on each capability so it can be joined to
  its device. Output schemas no longer advertise fields every response
  strips (`created_epoch`, `share_with_*`, `icon`, `outdoor_keys`, ...),
  shrinking `tools/list`.
- Station data is never served older than `WEATHERFLOW_DISK_CACHE_TTL`,
  whichever cache layer holds it (previously a memory entry could outlive it).
- `StationCapability.device_id` is optional, so a capability without one no
  longer fails validation.
- `tempest_get_observation` documents which pressure fields need
  `detailed=true`.

### Fixed

- A cache entry expiring between the server's membership check and its read
  no longer fails the call with `internal_error`; each lookup reads the cache
  once.
- A response containing a number JSON cannot represent (an overflowing
  literal such as `1e400`, `NaN`, `Infinity`) reports
  `upstream_invalid_response`. It used to be cached and then fail every call
  with `internal_error` until the entry expired.
- Upstream responses are validated before they are returned or cached. An
  HTTP 200 body whose `status.status_code` is non-zero or malformed (#161),
  an observation or station-details response for a different station than
  requested (#159), and an observation carrying a `units` key other than
  metric/SI (#160) now return `upstream_invalid_response`. A failed
  `refresh=true` fetch leaves the existing cache entry in place. Cached
  station details for the wrong station, and a cached station list with a
  failure status, are refetched.
- Observations no longer report `0` for a reading the station did not send.
  The upstream decoder filled missing precipitation and lightning counters
  with zero; observations are now validated from the raw payload, and an
  unreported reading is omitted from its entry in both summary and detailed
  modes, while a measured `0` is kept (#147). The observation output schema
  marks every measurement except `timestamp` optional and non-nullable; only
  the `lightning_strike_last_epoch`/`lightning_strike_last_at` timestamps stay
  nullable (null in detailed mode when no strike is recorded). Fractional
  values for integer readings (and `timestamp`) are still truncated, as before;
  an epoch too large to render as a date reports `upstream_invalid_response`.
- A missing sensor reading (e.g. `brightness`, or wind during a low-battery
  shutdown) no longer fails `tempest_get_observation` with `internal_error`;
  the remaining measurements are returned, and `wind_direction_cardinal` is
  omitted when `wind_direction` is (#148).
- Malformed upstream responses no longer write decoder diagnostics to stdout,
  which corrupted the MCP stdio stream. The server now performs the HTTP
  request itself instead of using weatherflow4py's client, which printed them.
  Upstream payloads that fail decoding or model validation (including bad
  scalar or enum values, and a non-array `stations` field, which was previously
  reported as `station_not_found`) report `upstream_invalid_response` instead
  of `internal_error` (#149).
- A successful fetch is returned even if its cache entry is evicted or expires
  before the response is built. Previously a concurrent request or a zero
  `WEATHERFLOW_CACHE_TTL` turned it into `KeyError`/`internal_error`.
  `WEATHERFLOW_CACHE_TTL=0` now disables the in-memory cache; a negative value
  logs a warning and uses the default (#150).
- The server starts when the station disk cache directory cannot be created
  (or `WEATHERFLOW_DISK_CACHE_TTL` is invalid), logging one warning and running
  with the in-memory cache only (#151).

### Removed

- Advisory client log notifications (`ctx.info`: fetch started, cache hits)
  are no longer sent; SEP-2577 deprecates MCP client logging. The same events
  are logged at DEBUG to the server's stderr logger. Clients on 2025-11-25 and
  earlier lose these messages; nothing in the tool contract depended on them.
  Progress notifications (`ctx.report_progress`) are unchanged (#122).

## [0.12.0] - 2026-09-27

Agent-friendliness review 3 (2026-09-27) findings F1–F7. F8 (drop per-tool
Scope blocks) is not adopted: the station-scope line in every tool description
is a deliberate, tested contract. F9 (`through_local_hour`) is declined: hourly
entries already carry `local_day`/`local_hour`.

### Added

- Forecast results carry RFC3339 UTC twins of their epoch times:
  `day_start_at`, `sunrise_at`, `sunset_at` on daily entries, `starts_at` on
  hourly entries, and `observed_at` and `lightning_strike_last_at` on
  `current_conditions` (F2).
- Forecast results echo `station_id` (F1).
- Observation entries carry `wind_direction_cardinal` (16-point compass), in
  both summary and detailed modes (F5).
- The `tempest` Claude Code / Codex plugin now lives in this repository
  (`.claude-plugin/`, `.codex-plugin/`, `.mcp.json`, `skills/`), moved from
  `briandconnelly-plugins`, so the `weather-report` and `estimate-cloudiness`
  skills change together with the server they describe.
  `tests/test_plugin.py` keeps the plugin versions and the `.mcp.json` pin in
  step with `pyproject.toml` and fails if a skill names a tool the server does
  not expose. The skills' tests now run in the main suite.
- Each skill has an `agents/openai.yaml` with its display name, short
  description, and suggested prompt for Codex and the ChatGPT desktop app.
  The MCP server comes from the plugin, so no tool dependencies are declared.
- Skill updates for this release: `retrieved_at` instead of `_meta` for
  freshness (F3); `detailed=true` on observations whenever a secondary metric
  is needed, and a correction that forecast `detailed` adds no derived metrics
  (F4); `station_items` for sensor inventory (F6); fetch `station_units` from
  the observation for forecast-only answers (F1); use the new forecast `*_at`
  times and observation `wind_direction_cardinal`.

### Changed

- The forecast description, `units` description, instructions, and
  capabilities now say the forecast has no `station_units` and point to
  `tempest_get_observation` for the owner's preferred units (F1).
- Freshness guidance leads with `retrieved_at` and notes that some clients do
  not show `_meta` to the model (F3).
- `tempest_get_observation` recommends `detailed=true` whenever an answer needs
  a secondary metric (e.g. delta-T for spray safety), not only when the user
  names it; the `detailed` parameter now lists WBGT and delta-T (F4).
- Station descriptions and instructions say `station_items` from
  `tempest_get_stations` usually answers "what can my station measure";
  `tempest_get_station_details` adds each sensor's environment (F6).
- `timezone_offset_minutes` is described as the offset at fetch time; use the
  IANA `timezone` for calculations (F7).
- Forecast `station_id` is required in the published output schema.
- Skills ask the user to choose among multiple stations instead of guessing
  the "most recently active" one; `estimate-cloudiness`'s script rejects
  non-positive `--pressure`.
- CI lints and format-checks `skills/`.

## [0.11.0] - 2026-09-27

Fixes a critical units mislabel in `tempest_get_observation`; see Fixed.

Breaking for clients: read `repair.tool`/`repair.arguments` instead of
`next.tool`, and read `details.unknown_argument` (and
`details.unknown_arguments`) instead of `field` for unknown arguments.

Agent-friendliness review 1 findings F1–F3 and F7. Both F1/F2 defects were prose
or a toggle promising behavior the code did not deliver. Note that no
fingerprint scheme could have caught them: the incorrect station description
shipped in `c76b0ad`, before the fingerprint existed in `d602c1e`, so there was
never a correct prior state for a change detector to compare against. A
fingerprint detects change, not incorrectness. F7 below widens fingerprint
coverage for a different and narrower reason — so that *later* changes to
selection guidance invalidate a cached surface.

### Security

- **Argument-validation errors no longer reflect the rejected value.** FastMCP 4
  wraps Pydantic argument errors in its own `ValidationError`, which the
  contract middleware did not catch, so a malformed call (unknown argument,
  wrong type, out-of-range `station_id`) returned raw Pydantic text with no
  `code` — including the offending input, e.g. a token passed as an unknown
  argument. Only observable on FastMCP 4; the middleware now unwraps the
  FastMCP error and returns the structured `invalid_argument` envelope as
  before.

### Added

- Observation entries carry `observed_at` and `lightning_strike_last_at`
  (RFC3339 UTC) beside the raw epoch fields, so agents need not do epoch
  arithmetic to answer "when" or "how long ago".
- `retrieved_at` (RFC3339 UTC fetch time) in the structured result of every
  fetching tool, where agents can see it (previously only in `_meta`).
- `refresh` argument on `tempest_get_observation` and `tempest_get_forecast`
  to bypass the cache when the user needs the latest reading.

### Changed

- **Error envelope: `next` is replaced by a callable `repair` object
  (breaking, pre-1.0).** `repair` is `{next_step, tool, arguments}`: call
  `tool` with `arguments` exactly. `invalid_argument` errors now carry a repair
  that preserves every still-valid argument, typed per the tool's input schema
  (a lax-accepted `"1"` is returned as `1`), with the minimal correction (e.g.
  `hours: 100` → `48`), fixing every reported argument error in one retry; no
  `repair` is emitted when a required argument could not be preserved.
  Bad or missing `station_id` routes to `tempest_get_stations`. Unknown
  arguments are reported as `details.unknown_argument` (and all of them, when
  several, as `details.unknown_arguments`) instead of `field`, which now always
  names a published parameter, and their values are never reflected. An
  unknown argument's name is echoed only when it is shaped like a parameter
  name (lowercase snake_case); otherwise it is reported as `"[redacted]"`.
  `details.error_count` is present when more than one argument error was
  reported. The value-echo policy is disclosed in `error_channel`.

- Output schemas no longer carry `examples` keywords (validation-neutral,
  smaller `tools/list`); a test now pins the serialized `tools/list` size so
  catalog growth is a deliberate decision.

- **FastMCP 4 / MCP Python SDK v2.** Requires `fastmcp>=4.0.5,<5`, `mcp>=2.2,<3`,
  and `mcp-types>=2.2,<3` (the latter two now declared directly, since the
  server imports them), and `pydantic>=2.12` (FastMCP 4's floor). The server now
  answers both the sessionless `2026-07-28` protocol and the handshake-era
  revisions from one process; tool behavior and results are unchanged on both,
  and the suite runs the tool surface against each era.

- **Capability fingerprint contract version 2.** The fingerprint now hashes the
  complete wire record of every tool (name, title, description, input schema,
  output schema, annotations, `_meta`) exactly as `tools/list` returns it, plus
  the complete record of every resource as `resources/list` returns it, plus a
  new protocol contract. Version 1 enumerated fields by hand and omitted two
  agent-visible surfaces entirely: tool descriptions — the primary input to
  tool selection — and every resource record, so renaming or re-describing
  `tempest://capabilities` moved nothing.

  The prior rationale for excluding descriptions (avoiding fingerprint churn on
  prose polish) mistook the fingerprint doing its job for a cost: a client
  caching the surface must be told when the document it selects tools from
  changes. Hashing whole records instead of a field list also means fields the
  MCP types gain later are covered without anyone remembering to extend the
  hash.

  **This is a one-time cache invalidation for fingerprint-caching clients.**
  Read the new `fingerprint_contract_version` (published in
  `tempest://capabilities`, `tempest_get_capabilities`, and every result's
  `_meta`) to distinguish "the surface changed" from "the surface is now
  measured differently". The old fingerprint is deliberately not published in
  parallel, since that would let a client reuse stale descriptions.

- **Declared protocol target.** `_CAPABILITY_CONTRACT` gains a `protocol`
  object distinguishing the authored/tested target (`2026-07-28`) from the full
  set of revisions the server accepts (`2024-11-05` through `2026-07-28`),
  which is read from the SDK rather than hardcoded so it cannot claim revisions
  the server would reject. `2025-11-25`, the newest handshake-era revision, is
  tested alongside the target. The revision negotiated for a connection is
  authoritative: via `server/discover` on sessionless revisions, or
  `InitializeResult.protocolVersion` on handshake-era ones.

- Server `instructions` reordered so negative scope, binding rules (station_id
  discovery, units, repair, refresh) and the pointer to the full contract sit
  inside Claude Code's default 2,048-character prefix, with a pinned final
  line (`END OF TEMPEST INSTRUCTIONS`) that an agent can check its copy against.

### Fixed

- **Observation values were labeled with the wrong units (critical).**
  `tempest_get_observation` returns metric/SI values, but the instructions,
  tool description, and README told agents to read them with `station_units`,
  which is only the owner's display preference, so an imperial-preference
  station's 12.5 °C read as 12.5 °F. Observation results now carry a `units`
  object describing the values; `station_units` is documented as preference
  only. The forecast description no longer claims station-configured units:
  read its `units` object.

- **README rewritten for MCP users.** The Python examples, which were also
  broken (they indexed the `CallToolResult` from `client.call_tool` like a
  dict), are replaced by example questions mapped to the tool an assistant
  uses. The README now states what the server does not do, lists all five
  tools with their arguments, explains how to read units, times, and errors,
  and points contributors to AGENTS.md.

- **`python -OO` no longer serves a catalog agents cannot select from.** Tool
  descriptions come from docstrings, which `-OO` discards, so an optimized run
  previously started normally and served all five tools with no description at
  all — and reported a different fingerprint for identical code. The server now
  refuses to start in that state rather than degrading silently. The missing
  descriptions are deliberately not normalized away before hashing: absent
  descriptions are a genuinely different agent-visible surface, and hiding the
  difference would make the cache identity dishonest.

- `tempest_get_stations` no longer claims to return sensor capabilities. The
  upstream `GET /stations` endpoint omits `capabilities` entirely (verified at
  the API boundary); only `GET /stations/{id}` returns it. Four agent-visible
  surfaces asserted otherwise — the server `instructions`, the capability
  contract, the tool description, and `manifest.json` — and the instructions
  actively steered agents away from the one tool that answers "what can my
  station measure". `tempest_get_station_details` is now documented as the
  sole source of `capabilities`, and as otherwise redundant with the matching
  `tempest_get_stations` entry (the two payloads are identical on every other
  field). The station-list *schema* no longer advertises `capabilities`
  either, and the response omits the key rather than emitting
  `capabilities: null` — a null read as "this station reports no sensors",
  and an output schema offering the field would have kept steering agents to
  the wrong tool no matter what the prose said. `WeatherStation` keeps the
  field, since `StationResponse` subclasses it and
  `tempest_get_station_details` genuinely returns it; the omission is scoped
  to the list schema, which also drops the now-orphaned `StationCapability`
  definition (`tempest_get_stations` shrinks by 555 bytes on `tools/list`).
- `tempest_get_forecast`'s `detailed` flag now changes field density only,
  never entry count. Previously `detailed=True` with `hours`/`days` omitted
  returned every available entry: 6 → 230 hourly and 2 → 10 daily on a live
  station, a 76 KB response (~19k tokens) reported as `truncated: false`, with
  hourly entry field count unchanged at 16. It also returned more hourly
  entries than the `hours` maximum of 48 published in the tool's own input
  schema. Entry counts now come from `hours`/`days` alone (default 6/2 in both
  modes), so the schema's `<=48`/`<=10` bounds cap every response. The same
  call now returns 3.4 KB.
- Removed a contradiction inside `tempest_get_forecast`'s published input
  schema, where `detailed` was documented as "controls density only" while
  `hours` and `days` were documented as returning "all available in detailed
  mode".

- Native serverInfo.version now reports the package version instead of FastMCP's.

## [0.10.0] - 2026-07-02

Security hardening from the agent-friendliness review (two-model panel,
Claude + Codex). PR implemented with Claude and reviewed by Codex.

### Security

- `invalid_argument` errors no longer reflect untrusted input values back to
  the caller, closing a secret-leak path where an agent passing a credential
  as an unknown argument (e.g. `{"api_token": "sk-..."}`) would have it echoed
  into model context, transcripts, or client logs (#57). Unknown-field
  (`extra_forbidden`) values and any string input are dropped (all tool inputs
  are numeric/bool, so a string is never legitimate); only numeric/bool values
  with genuine repair signal (e.g. `station_id=-5`) are still reflected. As
  defense-in-depth, error values on sensitively-named fields are redacted.
- Disk cache directory and files are now created with owner-only permissions
  (`0700`/`0600`) and written atomically (temp file + `os.replace`), so cached
  station coordinates and Wi-Fi SSIDs are not readable by other local users on
  a multi-user host. Pre-existing loose permissions are migrated in place on
  startup (#61).

### Changed

- Tool annotations: `openWorldHint` is now `true` on the four WeatherFlow-backed
  tools (`tempest_get_stations`, `tempest_get_station_details`,
  `tempest_get_observation`, `tempest_get_forecast`), which reach an external
  service and return externally mutable data. It stays `false` on the static
  `tempest_get_capabilities`. This corrects the prior blanket `false`, which
  conflated a closed entity set with a closed interaction boundary (#58).
- The capability fingerprint now hashes each tool's `annotations`
  (`readOnlyHint`/`openWorldHint`/`title`), so a future annotation flip is
  visible to a cached client; previously only names, schemas, error codes,
  instructions, and the capability contract were covered. The
  `fingerprint_covers` text and the server-instructions wording were tightened
  to match what is actually hashed — tool descriptions/docstrings remain
  deliberately excluded (#60). This changes the fingerprint value once.
- Slimmed the `tools/list` discovery surface every client pays on connect:
  pruned output-schema field descriptions in `models.py` that only echoed
  their field name (units, timestamp semantics, None/omission semantics,
  and disambiguating descriptions were kept), and replaced the repeated
  8-9 line `Errors:` block in each tool's docstring with the
  selection-critical codes plus a pointer to `tempest_get_capabilities` /
  `tempest://capabilities` for the full catalog. Serialized `tools/list`
  size drops from 37,406 to 29,958 bytes (~20%) for the current 5 tools.
  Changes the fingerprint value once (output schemas are hashed); tool
  docstrings are not, so the `Errors:` edit alone would not have (#77).
- Error results now carry the structured envelope in `structuredContent`
  (in addition to the existing compact-JSON `content[0].text` mirror, kept
  for older clients), instead of text-only. The pinned FastMCP version
  (3.4.2) added a native `ToolResult.is_error` field that round-trips
  through `CallToolResult` with both `isError` and `structuredContent`
  set; errors are now returned from `_dispatch` and the argument-validation
  middleware instead of raised as `ToolError`, so clients that treat
  structured content as authoritative no longer need to special-case error
  parsing. `_CAPABILITY_CONTRACT["error_channel"]` documents both carriers.
  Changes the fingerprint value once (#78).

### Fixed

- `tempest_get_capabilities`'s documented error contract now lists
  `invalid_argument`, which it can return when an unknown argument is passed
  (the middleware maps the resulting validation failure to `invalid_argument`);
  the docstring previously listed only `internal_error`. Documentation-only
  fix — no behavior or fingerprint change.
- `_CAPABILITY_CONTRACT["fingerprint_covers"]`, the server instructions, and
  `_compute_fingerprint()`'s docstring now explain *why* tool-level
  descriptions/docstrings are excluded from the capability fingerprint (so
  selection-prose polish doesn't churn cached surfaces) and make explicit
  that input-schema parameter descriptions ARE hashed. Documentation-only;
  changes the fingerprint value once (#79).
- `retry_after_ms` is now always present (as an integer or `null`) on error
  payloads where `temporary` is `true`, instead of being omitted when no
  delay was known. Previously agents had to branch on key presence to tell
  "no known delay" apart from "field not applicable"; now the key is
  reliably present whenever a retry is meaningful. Non-temporary errors
  continue to omit the key. Additive change; updates the `error_channel`
  capability-contract text and changes the fingerprint value once (#80).

## [0.9.0] - 2026-06-09

Agent-friendliness remediations from an MCP contract audit of the 0.8.0
surface (no Critical/Major findings; this addresses the remaining Minor/Nit
items). Plan reviewed with Codex; PR reviewed by Codex and GitHub Copilot.

### Breaking

- Tool-result `_meta` is now namespaced: the flat `cache`, `fingerprint`, and
  `ts_retrieved` keys moved under `_meta["net.bconnelly.tempest/fetch"]`.
  MCP reserves unprefixed `_meta` names for the protocol; there is no
  deprecation shim.
- `tempest_get_forecast` honors explicit `hours`/`days` as given in both
  modes; the 6 hourly / 2 daily summary caps apply only when an axis is
  omitted. Explicit requests beyond 6/2 in summary mode now return what was
  asked for instead of clipping. `detailed` is purely a field-density toggle,
  and `truncation_hint` is a factual upstream-shortfall note (there is no
  repair — the missing entries do not exist upstream).
- `fastmcp` dependency narrowed from `>=3.1` to `>=3.4,<4`: the fingerprint
  now reads FastMCP's tool registry, so an unbounded range could let a
  future major break import.

### Added

- `tempest_get_capabilities` tool mirroring the `tempest://capabilities`
  resource, for clients that surface MCP resources poorly. Requires no API
  token and makes no upstream call; its output schema is deliberately
  permissive (`additionalProperties: true`) so additive summary fields are
  never breaking.

### Changed

- The capability fingerprint now covers tool input schemas, derived from the
  live FastMCP registry exactly as clients see them (dialect-stamped). The
  "input-schema changes are reflected only via a version bump" carve-out is
  gone from `fingerprint_covers`. A guard test compares the registry read
  against public `list_tools()` so a FastMCP upgrade fails loudly.
- Tool annotations: `openWorldHint` is now `false` on every tool (one fixed
  upstream, closed entity set — network I/O alone is not open-world);
  `idempotentHint` is dropped (the MCP spec scopes it to non-read-only
  tools).
- Capability prose and instructions now state cache scope per tool and name
  the namespaced `_meta` key.

### Fixed

- The local prek `ty` gate had started failing on `main` (TTLCache generic
  inference); the two module caches now carry explicit type parameters.

## [0.8.0] - 2026-06-06

Agent-friendliness hardening from a contract audit (no Critical/Major findings;
these address the Minor/Nit items and one latent resource bug).

### Breaking

- `tempest_get_forecast`: `hours` and `days` now default to `None` instead of
  `12`/`5`. Omitting them yields the default depth (6 hourly / 2 daily in
  summary mode; all available entries in detailed mode). A plain call is no
  longer reported as `truncated`. `truncated` is now true only when fewer
  entries are returned than you **explicitly** requested; `requested_hours` /
  `requested_days` are emitted only when you pass them; `returned_hours` /
  `returned_days` are always present. `truncation_hint` appears only when a
  summary cap clipped an explicit request.

### Fixed

- Upstream WeatherFlow calls now run with an explicit 15s total timeout and a
  session the server owns and closes, fixing an aiohttp `ClientSession` leak on
  every uncached call (weatherflow4py never closed its own session). Timeouts
  and transport failures map to the retryable `upstream_unavailable` error.
- Progress and log notifications (`ctx.report_progress` / `ctx.info`) are now
  best-effort: a notification send failure can no longer turn a successful
  fetch into an `internal_error`.

### Added

- `error_channel` and `latency` fields in `tempest://capabilities`, documenting
  the JSON error envelope (branch on `code`, not `message`) and the per-call
  timeout behavior.

### Changed

- The capability fingerprint now covers the full `tempest://capabilities`
  contract (scope, tool purposes, error channel, latency), so a change to that
  prose moves the fingerprint a cached client can diff against.

### Removed

- Unreachable `/health` HTTP route (the server runs over stdio only).

## [0.7.0] - 2026-05-20

### Breaking

- All four tools are now published under `tempest_`-prefixed wire names:
  `tempest_get_stations`, `tempest_get_station_details`,
  `tempest_get_observation`, `tempest_get_forecast`. Clients must update
  any hardcoded tool-call names; the old unprefixed names are gone.

### Added

- `invalid_argument` structured error code for malformed tool arguments,
  raised by a contract middleware before the tool body runs. Clients receive
  the same flat JSON payload as all other errors, with `field` and `value`
  populated where applicable.
- `tempest://capabilities` discovery resource: a machine-readable summary of
  available tools, error codes, surface fingerprint, and server version.
  Agents can fetch this once to orient themselves without loading individual
  tool schemas.
- Surface fingerprint derived from the installed package version, exposed in
  the capabilities resource and in every tool result's `_meta.fingerprint`.
  Agents can detect server upgrades by comparing fingerprints across calls.
- Native `_meta` block on every tool result carrying `cache` state,
  `ts_retrieved` (RFC 3339 UTC timestamp of the underlying data fetch), and
  `fingerprint`. Clients that ignore `_meta` are unaffected.
- JSON Schema `$schema` dialect URI declared on all tool input and output
  schemas (`https://json-schema.org/draft/2020-12/schema`).

### Changed

- Concise (default) observation and forecast responses now omit null-valued
  optional fields to save tokens. Pass `detailed=True` to restore full
  fidelity with all fields present regardless of value.

## [0.6.0] - 2026-05-09

### Added

- Structured truncation fields on `ForecastResponse`: `truncated`,
  `requested_hours`, `requested_days`, `returned_hours`, `returned_days`,
  `truncation_hint`. Agents detect clipping without parsing prose; honest
  under both summary-cap and upstream-shortfall paths.
- Each tool docstring lists its structured `code` values, with per-tool
  subsets matching the call paths in `rest.py` (`get_stations` correctly
  excludes `station_not_found`).
- `SERVER SURFACE: mcp-server-tempest@<version>` line in the
  `instructions` block — a lightweight capability fingerprint per §9 of
  the agent-friendliness checklist. Read from package metadata at import
  time so it stays in sync with `pyproject.toml`.

### Changed

- Server `name` tightened from `"WeatherFlow Tempest API Server"` to
  `"WeatherFlow Tempest"` (drops the generic suffix).
- All published tool `outputSchema` definitions set
  `additionalProperties: false` recursively. Runtime ingest models stay
  permissive (`extra="ignore"`), so upstream WeatherFlow additions are
  silently dropped on parse rather than raising. Strict-mode clients
  should treat this as a tightening of the already-stable contract.
- Compressed agent-facing context for token efficiency: `instructions`
  block (NOTES, AMBIENT STATE, SERVER SURFACE), `get_stations` /
  `get_station_details` / `get_forecast` docstrings, and `hours` /
  `days` / `detailed` field descriptions. All required content
  (env-var names, cache path, transport, fingerprint format, error
  codes) preserved.
- Auth-code remediations in tool docstrings split per code
  (`auth_missing` / `auth_invalid` / `auth_forbidden`) instead of one
  inaccurate shared hint. `internal_error` bullets carry the actual
  issues URL.

## [0.5.0] - 2026-05-03

### Breaking

- All tool errors now return a structured JSON payload as the `ToolError`
  message (i.e. in `content[0].text` on the wire). The payload is a flat
  top-level object with stable fields:
  - `code` (string enum): one of `auth_missing`, `auth_invalid`,
    `auth_forbidden`, `station_not_found`, `rate_limited`,
    `upstream_unavailable`, `upstream_invalid_response`, `internal_error`.
  - `message` (string): human-readable summary; may change between versions.
  - `temporary` (bool): `true` for `rate_limited` and `upstream_unavailable`.
  - `request_id` (string): 16-hex-char per-call correlation id.
  - Optional: `hint`, `field`, `value`, `next` (e.g. `{"tool": "get_stations"}`),
    `retry_after_ms`, `details`.

  Clients parsing the previous prose `"Request failed: ..."` form must update
  to `JSON.parse(error.text)`. Clients MUST treat unknown top-level keys and
  unknown `code` values as opaque to remain forward-compatible.
- Removed the `mask_error_details=True` server config option (was a no-op
  because every tool already wrapped exceptions into a `FastMCPError`
  subclass, which the framework's masking explicitly skips).

### Added

- Distinct credential failure modes: `auth_missing` (env var unset),
  `auth_invalid` (upstream 401), `auth_forbidden` (upstream 403). Previously
  collapsed into one prose message.
- `request_id` is logged with every error and echoed in `internal_error`'s
  `hint` so users can correlate failures with server logs.

### Changed

- Server `instructions` now declares the ambient-state surface (cache env
  vars, disk cache path) and names the transport (stdio). Adds AMBIENT
  STATE, SETUP, and TRANSPORT sections; the previous trailing "Setup:"
  line is replaced by the new SETUP section. Closes audit F4 and F7.
- README: documented `WEATHERFLOW_DISK_CACHE_TTL` and the disk cache
  directory; added Caching & data freshness and Transport subsections.

## [0.4.0] - 2026-05-02

### Breaking

- Renamed tool `get_station_id` to `get_station_details`. Update any client
  code or prompts that called the old name.
- Removed `use_cache` parameter from `get_stations`, `get_station_details`,
  `get_observation`, and `get_forecast`. Caching follows
  `WEATHERFLOW_CACHE_TTL` only.
- Removed `clear_cache` tool. Restart the server or wait for the TTL to
  evict entries.
- Removed `weather://tempest/...` resources. Use the equivalent tools
  (`get_stations`, `get_station_details`, `get_observation`,
  `get_forecast`).

### Changed

- Rewrote the server `instructions` block and per-tool descriptions for
  clearer agent discovery and tool selection. Behavior is unchanged.

## [0.3.1] - 2026-03-28

### Added

- Station cache pre-warming: on startup, the server loads station data from
  disk cache into the in-memory TTL cache, eliminating cold-start latency for
  the first tool call.
- `detailed` parameter on `get_forecast` and `get_observation` tools
  (default: `false`). Summary mode returns condensed responses to reduce LLM
  context usage; detailed mode returns the full response.
- `hours` and `days` parameters on `get_forecast` to control forecast depth
  (defaults: 12 hourly, 5 daily). In summary mode, these are capped at 6 and
  2 respectively.
- Typed `output_schema` on all tools via `_relaxed_schema()`, which generates
  JSON schemas from Pydantic models with only excluded fields marked optional.
  Clients see full field names, types, and descriptions while filtered
  responses pass FastMCP output validation.

### Changed

- Tools now return filtered dicts (via `model_dump(exclude=...)`) instead of
  full Pydantic model instances. Low-value fields are excluded to reduce
  response size:
  - **All tools**: icon identifiers (`icon`, `precip_icon`)
  - **Station tools**: internal IDs (`station_item_id`, `location_id`,
    `location_item_id`), share flags (`share_with_wf`, `share_with_wu`),
    capability metadata (`device_id`, `agl`, `show_precip_final`), timestamps
    (`created_epoch`, `last_modified_epoch`)
  - **Observation tools**: `outdoor_keys` always excluded; summary mode also
    drops derived fields (`heat_index`, `wind_chill`, `wet_bulb_temperature`,
    `delta_t`, `air_density`, `brightness`, and others)
  - **Forecast tools**: summary mode drops `latitude`, `longitude`,
    `timezone_offset_minutes`
- Resource functions remain unchanged (return full Pydantic models).
- Tool docstrings shortened for conciseness.
- `use_cache` parameter now has a Python-level default value on all tools.

## [0.3.0] - 2026-03-28

### Added

- Persistent disk cache for station metadata using JSON files, surviving server
  restarts. Station lookups now use a 3-tier strategy: in-memory TTL cache, disk
  cache (24h default TTL), then API. Forecasts and observations remain
  in-memory only.
- Disk cache is scoped per API token (via SHA-256 hash) to isolate data between
  accounts.
- `WEATHERFLOW_DISK_CACHE_TTL` environment variable to configure disk cache TTL
  (default: 86400 seconds / 24 hours).
- `platformdirs` dependency for OS-appropriate cache directory resolution.
- `AIR` and `SKY` variants to the `DeviceType` enum, matching the full set of
  WeatherFlow device types.
- Disk cache key sanitization to prevent path traversal.
- Validation for `WEATHERFLOW_CACHE_TTL` and `WEATHERFLOW_CACHE_SIZE` environment
  variables with warning and fallback to defaults on invalid values.
- Tests for disk cache, disk cache integration, exception passthrough, env var
  validation, and empty API response handling.

### Changed

- `clear_cache` tool now clears both in-memory and disk caches.
- `_get_api_token` is now synchronous (was unnecessarily async).
- Tools now re-raise `ToolError` directly instead of re-wrapping it, preserving
  the original error message.
- Exception chaining (`from e`) added throughout for better tracebacks.
- Disk cache serialization uses `model_dump(mode="json")` for safe handling of
  non-JSON-native types.
- Type annotations modernized to use `list[]` and `X | None` syntax (Python
  3.13+).

### Fixed

- `api_get_station_id` no longer crashes with `IndexError` on empty API
  responses; raises `ValueError` with a descriptive message instead.
- Module docstring referenced incorrect entry point (`python -m weatherflow_mcp`).

## [0.2.0] - 2026-03-28

### Added

- `__version__` attribute via `importlib.metadata`.
- Tool tags, progress reporting, lifespan hook, and health check endpoint
  using FastMCP 3.x features.
- `mask_error_details` and `on_duplicate="error"` server configuration.
- Dev dependencies: pytest, pytest-asyncio, pytest-cov, ruff.
- 61 tests across models, REST client, and server.
- GitHub Actions CI workflow (lint + test).
- Claude Code GitHub Actions workflows.

### Changed

- Upgraded `fastmcp` from 2.x to 3.1+.
- Fixed `idempotentHint` on read-only tools (was `False`, now `True`).
- Fixed resource return types and docstring errors.

### Fixed

- `TTLCache` `TypeError` when cache environment variables are set as strings
  (#1).
- README placeholder URL (`yourusername` -> `briandconnelly`).
- Removed unused imports and non-existent resource URI from instructions.

## [0.1.0] - 2025-07-22

### Added

- Initial release.
- MCP server for WeatherFlow Tempest weather station data.
- Tools: `get_stations`, `get_station_id`, `get_forecast`, `get_observation`,
  `clear_cache`.
- Resources for stations, forecasts, and observations.
- In-memory TTL cache with configurable size and TTL.
- Pydantic models for all API responses.
- Tool annotations and resource URIs.
- README and LICENSE.
