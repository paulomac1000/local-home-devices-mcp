# Changelog

## [2.1.0] - 2026-12-20

### Added
- **Durable operation state**: mutations record an intent in a durable ledger (`MCP_OPERATION_LEDGER_PATH`) keyed by canonical effect identity; unresolved effects stay replay-blocking across grant rotation, restart and cleanup until an operator with `operator:reconcile` authority reconciles them. Admission runs before the one-shot grant is consumed.
- **Forensic detail store**: bounded, confined failure records (`MCP_FORENSIC_ROOT`) readable only with `operator:diagnostics` authority; cleanup only touches forensic-owned files.
- **Canonical effect identity**: explicit per-capability effect projection with schema defaults; selector aliases of the same bound target share identity; `pilot_grant_token`, request ids, timeouts and preconditions never split identity.

### Changed
- A write-enabled non-mock runtime without `MCP_OPERATION_LEDGER_PATH` refuses to mutate (`OPERATION_STATE_UNAVAILABLE`).
- `docker-compose.yml` persists the ledger and forensic root on the data volume.
- Capability manifests (schema 2) validate nested blocks semantically and declare artifact publication/reconciliation for snapshot creation.

## [Unreleased]

### Fixed (release-tooling reconciliation)
- **Registry absence is authoritative (6.1)**: confirmed absence now requires the registry error to name the queried reference; generic credential-helper, endpoint-timeout and infrastructure failures classify as `REF_UNOBSERVABLE` and abort promotion instead of being misread as absence.
- **Stale release re-dispatch refuses (6.2)**: release tags must point at the main tip; re-dispatching an older release after a newer one fails with `RELEASE_TAG_STALE` before any promotion, preventing regression of the governed `latest` alias.
- **Credentials never in process arguments (6.3)**: the isolated Skopeo authfile builders receive credential material through the step environment instead of Python process arguments.
- **Quarantine contract documentation reconciled (6.4)**: README documents the fleet-sanctioned credential-scoped quarantine pattern (ghcr.io with a distinct `*-quarantine` namespace and separate credentials, or any host with a distinct namespace) replacing the superseded host-distinct-only wording.



Startup-config capability port plus pilot operation-set audit (MCP-01..05), operator-review safety hardening (phase-4 WP1), PR #18 review remediation, and the #25 cache-observation port.

### Added
- **Historical cache observation projection (#25/#24)**: `iot_list_devices` and `iot_find_device_by_name` no longer present cached `reachable`/`rssi` as live state. Records now carry `last_known_reachable`, `last_known_rssi`, `last_discovery_scan_at`, `cache_age_seconds`, `cache_freshness` (FRESH/STALE/UNKNOWN; malformed or future timestamps are never fresh), `current_reachability=UNKNOWN`, `current_probe_at=null` and `observation_source=discovery_cache`. No cache-only operation performs network I/O. Remaining #24 scope (bounded per-target fresh probe under #23 admission) stays tracked separately.
- **Read-only probe deadline semantics (#25)**: `iot_get_device_info` validates `timeout_seconds` (integer 1..10) before any I/O; OpenBK and Tasmota read-only status probes classify `requests` timeouts as `READ_PROBE_TIMEOUT` (never as a possibly completed mutation).

### Added
- **Persistent grant consumption ledger**: consumed pilot grants stay refused across MCP process/container restarts. The ledger (`MCP_PILOT_GRANT_LEDGER`, default `MCP_ARTIFACT_ROOT/pilot-grant-ledger.json`) stores only a non-secret grant fingerprint (binds hash; the bearer token is never persisted) plus consumed state, written atomically under an exclusive flock with 0600 permissions; an unavailable or corrupt ledger fails closed.
- **FlashVars durability semantics**: `iot_get_flashvars_channel` is documented and receipted as the firmware's currently reported value, not durable proof; durable persistence is proven only by a read after a verified restart.
- **`iot_get_startup_config` (READ, active by default)**: byte-exact OpenBK startup-command read via the `/startup_command` device page; the `/api/info` `startcmd` field is truncated at 255 characters and is deliberately not used. Also reports firmware identification, LittleFS autoexec.bat presence, ping-watchdog settings, and firmware-derived write limits.
- **`iot_get_flashvars_channel` (READ, active)**: currently reported channel value for CH200..CH207 (CH207 = FlashVars slot 7; the firmware's live `GetChannel` answer, not proof of a persisted FlashVars value) via `GET /cm?cmnd=GetChannel <ch>`; bounds follow the firmware's `MAX_RETAIN_CHANNELS 12` with LED-reserved slots 8..11 excluded (new_pins.h:963-965, hal_flashVars.h:8, hal_flashVars_bk7231.c:524,544-547, json_interface.c:985-991).
- **`iot_set_flashvars_channel` (WRITE, pilot-gated)**: persistence-testing write with pre-read optimistic concurrency (`EXPECTED_VALUE_MISMATCH`), the firmware's own post-write readback carried in the SetChannel reply, single request, no retry, no redirects, no restart; rollback is a second verified write.
- **`iot_pilot_restart` (WRITE, pilot-gated)**: bounded authorized restart (firmware delayed module reset, default 3 s, cmd_main.c:211-226); refuses on drifted/unreadable startup-command state so an ambiguous write can never authorize a reboot; receipt outcome `ACK_SCHEDULED` (success:false, verified:false); the reboot clears RAM-resident handlers and repeating events (cmd_eventHandlers.c:284, malloc-backed lists).
- **Typed bound pilot grants (MCP-04)**: `MCP_PILOT_MUTATION_GRANT` JSON binds each mutation to exact target id, device MAC, firmware build, operation, expected-before state, payload digest, expiry and an operation budget; token compared constant-time; stale identity/state/budget refused (`IDENTITY_MISMATCH`, `PolicyError`); explicitly not an atomic CAS. FlashVars binds use the integer expected-before value; startup binds use the SHA-256.
- **Canonical outcome vocabulary (MCP-03)**: `NO_CHANGE_VERIFIED`, `APPLIED_VERIFIED`, `REFUSED_NO_MUTATION`, `APPLIED_UNVERIFIED`, `MUTATION_OUTCOME_UNKNOWN`, `READBACK_MISMATCH` (+ restart-specific `ACK_SCHEDULED`). `success:true` is only returned for the two verified outcomes; lost-ack writes surface `MUTATION_OUTCOME_UNKNOWN`.
- **Authorized empty-command clear (MCP-02)**: `iot_set_startup_command(command="", allow_empty_clear=true)` restores the original empty startup command with the full expected-before hash gate, byte-exact readback and receipt (`restored_empty`), keeping rollback usable via the receipt's before-hash.
- **Encoded-request gate extended to FlashVars writes**; observation-artifact boundary tests pin the exact approved 504-byte Bedroom IR observation payload (validated end-to-end, SHA-256 pinned) plus 510 accepted and 511+512 rejected at the tokenizer boundary.

### Changed
- **Canonical pilot outcome normalization (live WP2 defect)**: `normalize_legacy_result` no longer converts structured pilot receipts (`success:false` with a recognized `outcome` — `ACK_SCHEDULED`, `REFUSED_NO_MUTATION`, `APPLIED_UNVERIFIED`, `MUTATION_OUTCOME_UNKNOWN`, `READBACK_MISMATCH`, plus the verified pair) into `LegacyToolFailure`. Live evidence: a restart that physically succeeded returned `LegacyToolFailure: legacy tool failed` and burned the grant. Canonical receipts now flow as structured results; `success:true` is reserved for the two verified outcomes; a success/outcome contradiction raises an internal contract error; plain legacy errors still fail.
- **Tolerant OpenBK identity read (live WP2 blocker)**: after a long startup command the device emits `/api/info` as invalid JSON (body truncated mid-`startcmd`), which broke identity checks and therefore rollback/restart. The identity read now tries JSON first and, only on a JSON parse failure, fetches the raw body and extracts exact quoted `mac`/`build` values with a strict anchored parser (substring/unquoted lookalikes are never accepted). Absent fields still fail closed (`IDENTITY_MISMATCH`); transport failures remain `IDENTITY_UNAVAILABLE`. Wired into `_verify_pilot_identity` and `iot_get_startup_config` so readback and rollback work after a long command; reads never mutate.
- **`pilot_grant_token` is part of the public tool schemas** for the three pilot mutations (optional argument, default empty): FastMCP validation no longer rejects calls carrying the token the policy gate requires; the token is consumed by the gate from the raw call arguments, never forwarded to device handlers, receipts, logs, or responses.
- **Operator-review hardening**: one grant authorizes exactly one operation (`max_operations != 1` rejected at parse); the pilot FlashVars write is bound to exactly CH207 (other channels refused even with a matching expected-before value) and its values are restricted to 0/1; grants must carry a non-empty expected-before bind and — for payload-carrying capabilities — a matching payload digest before any budget is consumed; the general FlashVars value envelope is the signed 16-bit range; the tokenizer boundary (510) is now separated from the HTTP form boundary (511), both accepting the exact 504-byte observation artifact.
- **`iot_set_startup_command` is now a verified write**: requires the SHA-256 of the currently stored command (optimistic concurrency, `EXPECTED_HASH_MISMATCH` on drift), fails closed without a parseable pre-read, validates firmware limits before I/O (511-character HTTP form boundary, 510-character tokenizer boundary, 127-byte backlog items, printable ASCII, no double quotes/control characters), sends exactly once (`max_retries=0`, no automatic retry), verifies by byte-exact read-back (length + SHA-256 + byte comparison), and emits an explicit mutation receipt. The device is never restarted. The previous unverified form write (silent truncation, blind overwrite) is gone.
- **Authorization model**: the capabilities are declared as canonical `schema_version: 1` manifests (the deployed fail-closed catalogue would otherwise force every legacy mutation inactive via `legacy_mutation`). The write carries the narrow scope `devices:pilot-startup-command:write` and is gated by typed pilot authorization (`MCP_PILOT_MUTATIONS_ENABLED` plus a bound `MCP_PILOT_MUTATION_GRANT`, optional `MCP_PILOT_MUTATION_TARGETS` target allowlist) instead of the global `ENABLE_WRITE_OPERATIONS` flag. Non-pilot capabilities keep the existing global-flag gating unchanged; everything defaults to read-only.
- **Firmware boundary constants corrected (MCP-01)**: all copy paths (`strcpy_safe`, `http_copyCarg`) stop at buffer-1 characters, so the effective HTTP-form boundary is **511 characters** (was 512), the operator-approved effective tokenizer boundary is **510 characters**, and config storage is 1567 (was 1568); each constant now cites the exact upstream source lines.
- **Redirect refusal (MCP-05)**: `_DeviceHttpSession.get_json/get_form` gained `allow_redirects` (default true); every mutating call passes False and a 3xx answer raises `REDIRECT_REFUSED` instead of silently becoming a repeated or cross-target write.
- **Pilot grant payload binding is per-capability**: the payload digest bind follows each capability's declared payload argument (startup command text, FlashVars integer value); a grant binding a payload for a capability without one is refused without consuming budget.
- **Pilot authorization now requires a configured grant whenever pilot mode is enabled (fail-closed)**; the earlier coarse `MCP_PILOT_MUTATION_TARGETS` allowlist remains as an additional control.
- **Camera ISAPI reads are target-bound (issue review FvUa, breaking)**: `hikvision_take_snapshot`, `hikvision_device_info`, `hikvision_get_event_config`, `hikvision_get_alarm_server` and `hikvision_get_motion_config` now require a stable `target_id` resolved and ACL-authorized by the gate. The operator must bind the configured camera endpoint to its stable target (`HIKVISION_CAMERA_TARGET_ID`); the public path refuses with `CAMERA_TARGET_UNBOUND` or `CAMERA_TARGET_MISMATCH` before any camera I/O, and the ISAPI client factory receives the revalidated bound address instead of re-reading the environment host.
- **MQTT state reads are target-bound (issue review 2YUH, breaking)**: `iot_mqtt_get_state(target_id, timeout_seconds)` now takes a stable authorized target ID instead of a free-form `topic_prefix`. The topic prefix comes exclusively from the operator-owned `MQTT_TARGET_TOPICS` JSON mapping (`target_id -> topic_prefix`, duplicate keys/topics rejected, parsed fail-closed); an unmapped target is refused with `TOPIC_UNMAPPED` before any broker I/O, and the gate resolves the target through the exact registry with the principal target ACL applied before the call. The no-message LAN device-lookup fallback on timeout was removed.
- **URL-credential sanitization**: connection/error messages and broker strings run through a shared URL-credential redactor so credential-bearing URLs never reach tool output.
- **OpenHASP secret-egress boundary (issue #26, P0)**: `openhasp_get_config` now returns an allowlisted, non-secret projection of the panel configuration (bounded gui/mqtt.name fields, section-presence flags, omitted-key names) instead of the raw `config.json`; `openhasp_download_file` refuses `config.json` (`SECRET_EGRESS_BLOCKED`) and redacts credential patterns from other file contents; the response sanitizer recognizes compact credential aliases (`pass`, `pwd`, `passwd`), case/separator/suffix variants and nested/list carriers; `_error_response*` sanitize messages, suggestions and URL credentials; and the canonical legacy-adapter boundary (`normalize_legacy_result`) re-redacts every model-visible payload and error as defense-in-depth. Synthetic-canary unit regressions cover success and failure paths, and a mutation test proves the projection blocks even with the recursive sanitizer disabled.

## [2.0.0] — 2026-08-09

### Breaking
- Removed legacy SSE and custom REST/JSON-RPC execution surfaces; supported transports are stdio and Streamable HTTP.
- Public legacy JSON-string success/error semantics are replaced by typed data and MCP tool errors.
- Target selection is exact and authorization-bound with no silent fallback; retry/timeout behavior is now fail-closed with explicit unknown outcomes. These semantic changes require a major version.

### Added
- Application-owned policy kernel with stable target authorization/revalidation, bounded concurrency, principal ACLs, governed artifacts, and dependency-aware readiness.
- Bounded HTTP connection admission, queue wait, ingress read, headers/body limits, Host/Origin checks, and bounded final response capture.
- Stable public error codes with `retryable` and `unknown_outcome` fields.
- Isolated-quarantine registry release flow that promotes only a smoke-tested registry digest in the protected publisher.

### Fixed
- Rate-limiter principal registry now has bounded cardinality and expiry cleanup.
- Public MCP calls use the invocation's immutable Settings for the legacy write guard and safety target wrappers rather than stale first-import/first-install server state.
- Release publishing no longer loads or executes candidate image bytes in the privileged job.
- Repository diagnostic validation is pinned to ai-skills revision `b54fc6b27ea80b36a70d5de73445970e17f55789`.

### Verification status
- Candidate-local quality, tests, exact wheel, and container CI must pass on the final 2.0.0 SHA after these changes.
- Previous real-device observations were made on an earlier candidate and are not acceptance evidence for the new SHA. Re-run `tests/real_system_todos.py` on the final deployed image.
- Provider-backed external acceptance and independent review remain required before claiming ai-skills adoption approval.

## [1.6.0] — 2026-06-07

### Added
- **Device Configuration Tools** (7 new tools) — set_flags, set_name, configure_mqtt, set_gpio, execute_command, start_ha_discovery, get_full_info
- `iot_set_flags` — set device configuration flags as a 64-bit bitfield (OpenBK via /cfg_generic, Tasmota via SetOption)
- `iot_set_name` — set device short and full name (OpenBK via /cfg_name)
- `iot_configure_mqtt` — configure MQTT broker, port, client, group, user, password (OpenBK via /cfg_mqtt_set)
- `iot_set_gpio` — configure GPIO pin roles and channels (OpenBK via /cfg_pins, write-guarded with warning)
- `iot_execute_command` — execute raw /cm?cmnd= commands with blocked-command allowlist (OpenBK and Tasmota)
- `iot_start_ha_discovery` — trigger Home Assistant MQTT discovery (OpenBK via /ha_discovery)
- `iot_get_full_info` — enhanced device info returning MAC, firmware version, flags, MQTT, WiFi from Status 0 JSON
- `tools/http_session.py` — generic IoT device HTTP client module with DeviceConnectionError, _DeviceHttpSession, _build_url dispatch
- 159 new unit tests, 15 integration tests (live + mocked), 98% coverage on new code
- `DEFAULT_HA_DISCOVERY_PREFIX` constant in tools/constants.py

### Changed
- `TOOLS_VERSION` bumped from 1.5.0 to 1.6.0
- Registered tool count increased from 51 to 58

### Documentation
- README tool table updated with 7 new Device Configuration tools
- AGENTS.md — no changes needed (patterns documented in existing config)

## [1.5.0] — 2026-06-06

### Added
- **Hikvision diagnostic tools** (7 new tools) — motion detection config (get/set), event trigger inspection, alarm server config, snapshot-to-file, composite ISAPI health check, cross-layer pipeline diagnosis
- `hikvision_get_motion_config` — fetch VMD motion detection configuration (enabled, sensitivity, grid map)
- `hikvision_set_motion_detection` — enable/disable VMD or adjust sensitivity via read-modify-write ISAPI (write-guarded)
- `hikvision_get_event_config` — list all ISAPI event triggers with notification details
- `hikvision_get_alarm_server` — fetch HTTP notification host (alarm server) configuration
- `hikvision_snapshot_to_file` — capture JPEG and save directly to specified file path (write-guarded)
- `hikvision_isapi_health` — composite health check aggregating container status, VMD events, and call events
- `hikvision_pipeline_diagnose` — full pipeline trace across container, ISAPI, events, MQTT triggers, and snapshot filesystem
- `HikvisionISAPIClient` extended with 5 new methods: `get_motion_config`, `set_motion_config`, `get_event_triggers`, `get_alarm_server`, `save_snapshot`
- `count_call_events()` Docker client function — counts doorbell ring events in container logs
- `CAMERA_GATE_SNAPSHOTS_DIR` constant for snapshot archive path (env-overridable)
- 33 new unit tests, 5 integration, 8 smoke, 3 E2E tests for Hikvision diagnostic tools
- **CI/CD Standard v2.0.1 compliance** — full commit SHA pinning (23/23 actions), `persist-credentials: false` on all checkouts (7/7), broken attest action fix (`actions/attest@v4` → `attest-build-provenance@v2`), `workflow_dispatch` support in auto-tag, filename-based `gh workflow run`, branch guard on publish trigger, editable install with `--break-system-packages`, hardcoded `expected_tools: 51`, `returntocorp/semgrep-action` with full SHA, `docker` in `package_ecosystems`, duplicate tag guard
- **MCP Server Standard v2.0.0 compliance** — Streamable HTTP `/mcp` endpoint (POST/GET/DELETE) on port 9102, session management with `Mcp-Session-Id`, Origin validation via `MCP_ALLOWED_ORIGINS`, transport selection via `MCP_TRANSPORT`, composable middleware pipeline (`AuthMiddleware` with timing-safe Bearer + API key, `RateLimitMiddleware` with sliding window, `LoggingMiddleware` with request_id), `TOOLS_VERSION` bump to 1.5.0, `_error_dict_extended()` dict-returning helper, `build_meta()` with `record_invocation()` side effect, 36 middleware + 61 transport unit tests (475 total, 84.5% coverage)

### Changed
- `hikvision_check_vmd` soft-deprecated — docstring updated to recommend `hikvision_isapi_health`
- `hikvision_snapshot_to_file` risk level corrected from READ to WRITE (writes to filesystem)
- `_hikvision_set_motion_detection` adds sensitivity bounds validation (0-100)
- `_hikvision_pipeline_diagnose` uses `CAMERA_GATE_SNAPSHOTS_DIR` constant instead of hardcoded path
- Test fixture IPs replaced with RFC 5737 documentation addresses (`192.0.2.1`)

All notable changes to this project.

## [1.4.0] — 2026-06-01

### Added
- **Tuya device support** (10 tools) — cloud API listing, local key retrieval, DPS read/write with local+cloud fallback, protocol version auto-detection, DPS verification against known specs, TCP port scanning, real-time DPS monitoring for diagnostics
- **OpenHASP panel support** (20 tools) — panel detection, full status (HTTP + Telnet), backlight diagnostics with recommendations, config/page download, file upload, OTA firmware update, Telnet control (raw TCP socket, NOT telnetlib), backlight set with idle override, runtime config via `config/gui`, health scoring (0-100), hardware diagnostic sequence
- **Hikvision DS-KV6113-WPE1(C) video doorbell support** (7 tools) — Docker container status and logs via Unix socket API, VMD event counting (ISAPI health canary), container restart, JPEG snapshot via ISAPI HTTP Digest Auth, electric gate control via XML RemoteControl, device metadata (model, firmware, serial)
- **Project renamed** from `tasmota-openbk-mcp` → `local-home-devices-mcp`
- **iot_tuya_monitor** — real-time DPS change monitoring for Tuya device diagnostics
- `describe_iot_capabilities` returns manifests for all 51 tools

### Changed
- `_detect_device_type()` extended with Tuya TCP probe (port 6668) and OpenHASP config.json probe
- `_probe_device_info()` auto-identifies Tuya devices by trying cached local keys
- `iot_get_device_info`, `iot_get_device_power`, `iot_set_power`, `iot_set_brightness`, `iot_restart_device`, `iot_get_wifi_config` dispatch to OpenHASP, Tuya, and Hikvision branches
- `iot_tuya_scan_ports` now scans full network range for Tuya devices
- Health endpoints expose `tool_count` alongside `tools`/`total`

### Fixed
- Server version bumped from 1.3.0 → 1.4.0
- Docker build installs `tinytuya` via optional `[tuya]` extras
- Tuya cloud API uses `dev.get("key")` not `dev.get("local_key")`
- Docker client uses Unix socket HTTP API (no Docker CLI dependency)
- All 51 tools have risk manifests and pass consistency matrix
- `tool_count` added to all health endpoints per MCP standard

### Documentation
- README, AGENTS.md, docs/README.md updated with Tuya, OpenHASP, and Hikvision sections
- `.env.example` updated with all new environment variables
- Tool counts updated across CI config (51 tools)

## [1.3.0] — 2026-05-17

### Added
- **Write Guard** — server-level authorization gate (`ENABLE_WRITE_OPERATIONS`) for write/destructive tools. All WRITE and DESTRUCTIVE tools return `WRITE_DISABLED` before any I/O unless explicitly enabled.
- **Manifest factories** — `_make_manifest()`, `_make_write_manifest()`, `_make_destructive_manifest()` enforce Risk Consistency Matrix compliance at construction time. No ad-hoc manifest dicts.
- **`describe_iot_capabilities` tool** — zero-I/O [READ] introspection tool exposing full tool catalog with manifests over MCP transport (closes SSE agent gap).
- **Response payload sanitization** — `sanitize_response_data()` redacts credential patterns at the `_success_response()` boundary. No tool can leak tokens/passwords.
- **Enriched health endpoint** — `/health` returns `tools` count and `tools_version` alongside health status.
- **L3 manifest fields** — `impact`, `privacy`, `reversible` on all 14 manifests.
- **`[tool.bandit]` section** in `pyproject.toml`.
- **`mypy`** added to dev dependencies.
- 22 new unit tests — write guard disabled paths, `iot_meta` introspection, `sanitize_response_data`, manifest factories, Risk Consistency Matrix.

### Changed
- **`iot_restart_device`** risk reclassified from `DANGEROUS` to `DESTRUCTIVE` (fixed command set, not arbitrary shell execution).
- **WRITE tool manifests** corrected: `idempotent: true`, `retryable: true` (were `false`).
- **`request_id`** in `_build_meta()` now reads from tool context (`get_request_id()`) instead of generating a fresh UUID — enables log↔response correlation.
- **`iot_get_device_info`** and **`iot_get_wifi_config`** manifest `privacy` set to `"metadata"`.
- **Smoke test** tool count updated from 13 to 14.

### Fixed
- Smoke test `test_tools_list_returns_13_tools` → `test_tools_list_returns_14_tools` (connectivity test).
- `available_names` capped at 50 entries to prevent oversized error responses.

## [1.2.0] — 2026-05-08

### Added
- `tools/constants.py` — single source of truth for all configuration defaults; eliminates duplicated IP/port values across 3 files
- `tests/fixtures.py` — mock data constants (`MOCK_TASMOTA_DEVICE`, `MOCK_OPENBK_DEVICE`, etc.)
- `tests/conftest.py` — environment loading only (no fixtures)
- `tests/unit/conftest.py` — unit test fixtures (`mock_mcp`, `mock_requests`, `mock_mqtt_client`)
- `tests/smoke/` — REST API smoke test suite (3 connectivity + 14 critical tools tests)
- `tests/integration/` — real MQTT/device integration test suite (20 tests, MCPWrapper pattern)
- `tests/e2e/` — full pipeline E2E test suite (6 REST API endpoint tests)
- `AGENTS.md` — comprehensive agent instructions aligned with ha-mcp-readonly standards
- `CHANGELOG.md` — this file
- `tools/validators.py` — centralized input validation module (`ValidationError`, `validate_power_state`, `validate_brightness`, `validate_ip_format`, `validate_cidr`)
- Dynamic risk prefix injection — `inject_tool_risk_prefix()` decorator injects `[READ]`/`[WRITE]`/`[DANGEROUS]` from `TOOL_MANIFESTS` into all 13 tool docstrings
- Log sanitization — `sanitize_log_line()` and `SanitizingFormatter` redact Bearer tokens, passwords, and IP addresses from log output
- CI smoke-test Docker job — starts container, curls health/tools endpoints, stops container
- Dynamic skip pattern for smoke/e2e tests — socket-based server detection instead of hardcoded `True`
- 70 new unit tests across all modules — 130 total, 100% line coverage

### Changed
- `server.py` — imports configuration from `tools/constants.py`, removed hardcoded defaults
- `tools/iot_mqtt.py` — imports `MQTT_BROKER`, `MQTT_PORT` from `tools/constants.py`
- `tools/iot_discovery.py` — imports `START_IP`, `END_IP`, `NETWORK_RANGE` from `tools/constants.py`
- `Dockerfile` — removed `COPY conftest.py` and `COPY tests/` (production image only)
- `LICENSE` — fixed Polish character (`Paweł` → `Pawel`)
- `README.md` — updated testing section with 4-tier hierarchy
- `docs/README.md` — updated project structure and test documentation
- Smoke/e2e conftest — replaced `skipif(True, ...)` with dynamic socket connection check

### Removed
- Root `conftest.py` — fixtures moved to `tests/unit/conftest.py`; env loading moved to `tests/conftest.py`
- `brief.md` — development planning document, no longer needed

### Fixed
- Missing `HEALTH_CHECK_PORT` and `LOG_LEVEL` in `.env.example`
- Missing CIDR validation for `network_range` parameter before nmap scan
- Duplicated IP/port defaults across `server.py`, `iot_mqtt.py`, `iot_discovery.py`
- Production Docker image containing development-only test files
- 0% coverage on MCP tool registration wrappers and exception handlers (now 100%)
- Smoke/e2e tests permanently skipped due to `skipif(True, ...)` (now dynamic)
- `iot_get_wifi_config` RSSI null handling for certain Tasmota firmware versions

### Coverage
| Suite | Coverage | Tests |
|-------|----------|-------|
| Unit | 100% (523/523 stmts) | 130 |
| Integration | 66% (345/523 stmts) | 20 |
| Smoke | 0% (external process) | 17 |
| E2E | 0% (external process) | 6 |

## [1.0.0] — initial release
- 13 MCP tools across 4 categories
- Docker support
- README/docs
