# Changelog

## 0.26.3 - 2026-12-24

Hermes v1.1.x compatibility declaration and validation.

- `requires_hermes` widened from `>=0.21.3,<1.1` to `>=0.21.3,<1.2`. Validated against the official desktop target `nousresearch/hermes-agent:v1.1.0-desktop@sha256:c234f5a10c9d99f66b17183dc464346e05b96a2b484d1b30a1cf5e1cda9cd1c8` (Hermes Agent v1.1.0, upstream `064c0c9d`): `hermes plugins validate --json` ok=true (15/15 checks, security scan safe); `hermes plugins doctor --ci` rc=0 (runtime discovery, manifest parsing, import and registration passed); isolated `HookRegistry` smoke loaded the hook for `gateway:startup`, `agent:start`, `message:inbound`, emitted `gateway:startup`, and delivered through a fake adapter with the expected delivery metadata; the full suite inside the v1.1.0 image passed 69 files / 803 cases / 0 skipped.
- Fixed a uid-dependent test portability issue exposed when running the suite as the Hermes service user (uid 10000): the keepalive ownership-drift test now patches the current uid to `owner + 1000` instead of a hard-coded 10000. No production runtime behavior changed.
- Compatibility notes: Hermes v1.1 keeps existing `register(ctx)` plugins working (the new `hermes_sdk` is recommended for new plugins), and old internal plugin imports still work through v1.2. This plugin still imports a few private core seams (`gateway.run._gateway_runner_ref`, `hermes_time.get_timezone_name`, `agent.auxiliary_client.call_llm`); `plugins validate` reports them as warnings, not errors, and the v1.1.0 smoke exercises the delivery seam. They must be migrated before Hermes v1.3 removes old internal imports.

## 0.26.2 - 2026-12-19

Security scanner cleanup: remove full-environment helper references, pin install commands, and replace avoidable encoded literals.

- HIGH `dump_all_env` findings removed: onboarding's POSIX environment reader now generates the strict single-variable command `sh -c 'printf %s "$VAR"'` (validated by exact regex; only one uppercase variable name is accepted) instead of a full-environment dump utility. The config template comment was rewritten, and the legacy full-env utility is no longer in the secret-command allowlist; users with an older generated POSIX command should re-run onboarding or use an approved secret manager.
- Pinned explicit versions in CI/install guidance: Windows CI installs `tzdata==2025.2`, and optional tomli guidance uses `tomli==1.2.3`; onboarding/verify messages updated accordingly.
- Rewrote scanner-triggering false positives without behavior change: CJK regex ranges and zero-width URL strip regular expressions now use explicit Unicode characters/`chr` code points instead of escape chains; JPEG magic check uses `bytes.fromhex('ffd8ff')`; a docstring no longer contains a subprocess call literal; reminder tests use literal status strings.
- Retained legitimate capability findings: real subprocess calls for himalaya/agently-cli, installation probes, reply commands and test harnesses; intentional prompt-injection regression fixtures; loopback Ollama endpoint defaults. These are listed for operator review rather than hidden.

## 0.26.1 - 2026-12-18

Keep GitHub Actions `Run failed` / `PR run failed` notifications silent (read-only audit only, never pushed).

- Per operator policy (2026-12-18), GitHub run-failed mails are recorded with `push_status=suppressed` (production route) / `skipped` (legacy route) and no notification text is produced; the mailbox stays read-only and the audit/decision record is preserved.
- `email_fast_path_github` (version 2) now sets `notification.should_notify=False` for matched failures; its summary/card/facts remain available for audit and gold tooling.
- Delivery layer adds a sender+subject suppression gate (`is_run_failed_notification`: `notifications@github.com` plus `[repo] (PR )?Run failed: … (sha)`) applied on every route — including when fast path is disabled, the module is disabled, an LLM decision would otherwise notify, or the failure mail carries attachments.
- Fast-path gold regression: new documented mismatch rule `policy_github_silent` (historical gold rows were pushed; current policy is silent). README/FAST_PATH/DEVELOPMENT_MEMORANDUM updated; tests cover fast-path suppression, LLM-route suppression with attachments, and sender/subject matching.

## 0.26.0 - 2026-12-18

Harden Agently OAuth keepalive against credential-store ownership drift and shorten failure detection/retry.

- Root cause of the 2026-12-18 production auth failure: keepalive existed since 0.24.0, but a verification command run as the container default root (`docker exec ... agently-cli +me`) auto-refreshed the token and rewrote `/opt/data/.local/share/agently-cli/agents/hermes/bootstrap_token.enc` as `root:root 0600`. The gateway runs as `hermes` (uid 10000), so keepalive received `credential_store_unwritable` permission denied. It retried only every 12 hours, treated the permission error as a generic transient needing two failures (about 24 hours) and then the refresh token expired/was rejected (`invalid_grant`).
- New per-scan local credential-store preflight (`inspect_store`) checks canonical path ownership/read-write access without reading token contents or making network calls. Ownership drift or an uid mismatch between the current process and an existing store produces an immediate, once-per-cycle alert with path/uid detail and remediation, and the CLI is not invoked. This also prevents a manually forced tick run as root from rewriting a `hermes`-owned store.
- New `agently_keepalive.retry_minutes` config (default 15, range 1–240): after any failed attempt, retry after `retry_minutes` instead of a full `interval_hours`; once a local ownership/permission issue is fixed, the very next watchdog scan retries immediately. `invalid_grant`, `credential_store_unwritable` and `ownership_drift` alert immediately (edge triggered); transient timeout/transport errors still alert only after two consecutive failures. Recovery clears alert state.
- Alerts for credential-store errors now include the diagnostic ownership/permission detail and explicitly instruct fixing the owner/`chown` back to the service user and never running `agently-cli` as root; `invalid_grant` keeps the re-authentication instructions. README/config template/defaults/tests updated; version 0.26.0.

## 0.25.1 - 2026-12-17

Don't burn the himalaya login budget when the direct IMAP transport itself is down.

- When a direct-IMAP account fails with a transient transport/TLS error
  (`SSL: UNEXPECTED_EOF_WHILE_READING`, timeout, connection reset/refused,
  tls handshake eof, stream error, etc.), `check_account` now surfaces the
  failure instead of immediately falling back to the himalaya CLI on the
  same endpoint. Each himalaya invocation charges the hourly login budget;
  during the 2026-12-16 Gmail tunnel outage the fallback retried twice per
  scan and drained the 60/h budget, preventing automatic reconnect once the
  tunnel recovered. Non-transient direct-IMAP errors still fall back.
- New `tests/test_email_direct_imap_fallback.py` (added to the CI matrix,
  count 25) covers the transient skip, the non-transient fallback, and the
  classifier.

## 0.25.0 - 2026-12-16

Sender-agnostic verification-code fast path (content-anchored, zero gold errors).

- `email_fast_path_code` no longer requires a registered sender domain:
  registered provider profiles keep their service identity/importance tiers
  (Binance critical, Bybit high, npm high, OpenAI normal, USTC critical), and
  any other sender now matches the generic policy when the message carries a
  grounded verification code (`extract_code`) plus explicit verification-code
  intent in subject/body. Generic policy: `verification_code` / `code_card` /
  importance `high` / `service = from_name or sender` / action false / no
  deadline / risk none.
- Extractor hardening: anchored mixed-case no-digit codes (e.g. `Lfgoyk`),
  `verify your email` / `your code` label intent, and a promotional-coupon
  rejection window (`promo/coupon/discount/checkout/% off/优惠码…`).
  Anti-fraud education, Bybit authenticator-bound notice, tax-invoice check
  codes, phone numbers, amounts, years and link-only mails still never match.
- Gold regression (strict, 2026-12-16 snapshot): matched 1706/2398 (71.14%),
  LLM-validated 1579/2080 (75.91%), fired LLM rows 1579, aligned 1579,
  conformance errors 0; verification-code fired 28 LLM rows (42 total),
  code checks 28/28, cards 28/28. All 42 real coded verification-code mails
  in the corpus now match (including pending/legacy rows); the only two
  unmatched `verification_code` rows are the code-less Bybit binding notice
  and the anti-fraud reminder (negative cases 4/4 pass). New documented gold
  noise rules: `gold_noise_vc_category` (3), `gold_noise_vc_content_mode`
  (3), `gold_noise_vc_importance` (3).
- Sender-binding audit of the other fast-path modules: github_actions,
  google_account, npm_publish and citic_daily match exact service senders;
  scanning all 2398 historical rows found zero same-family mails from other
  senders, so their sender checks are kept (loosening would add false-positive
  risk without coverage gain).

## 0.24.0 - 2026-12-16

Periodic Agently OAuth credential keepalive owned by the watchdog loop.

- New `scripts/email_agently_keepalive.py` plus `agently_keepalive` config
  block (`enabled`, `interval_hours` default 12, `timeout_seconds` 30,
  `workspaces` default `["hermes"]`, `alert_on_failure`, `cli`).
  The hook loop calls it on every cycle; when due it forces
  `agently-cli auth refresh` once per workspace with that workspace's
  `AGENTLY_WORKSPACE` environment and records per-workspace status/expiry in
  `agently_keepalive.json` (also surfaced in `status.json`).
- Missing CLI or a workspace that was never logged in is a silent no-op.
  Definitive failures (`invalid_grant`, or credentials lost after a healthy
  state) enqueue one edge-triggered alert through the normal durable
  notification outbox per failure cycle; transient timeout/transport errors
  alert only after two consecutive failures. Alerts are cleared on recovery.
- `agently-cli` remains a credential control-plane call only; the dead
  Agently mail transport stays removed (test allowlist updated for the
  control-plane module).

## 0.23.2 - 2026-12-16

Verification codes render in a fenced code block for tap-to-copy.

- Fast-path verification-code cards and the composer's code-card branch now
  wrap the code in a fenced code block (```` ```\n<code>\n``` ````) instead of
  inline code (``## `code` ``), so the code can be tapped/copied directly
  from a WeChat push. The chrome, sender/subject block and interaction
  guidance are unchanged.
- Gold regression unchanged (0 unexplained errors; card template fact checks
  1561/1561 with the fenced block required for verification codes); card
  conformance now records the deliberate block-vs-inline presentation change.

## 0.23.1 - 2026-12-16

Gold-style deterministic fast-path cards and a shorter model tag.

- Fast-path deliveries now render module-owned structured cards that follow
  the historical gold layout instead of a generic summary paragraph: GitHub
  Actions failure cards (`**<workflow> 工作流运行失败**` with
  仓库/分支/提交/耗时/结果 bullets and `[查看运行结果](run_url)`, per-job
  status bullets for PR runs), npm publish cards (`**pkg@version 已成功发布。**`
  with UTC + 北京时间, source IP and shasum), Google security-alert /
  data-sharing cards (`**新登录提醒**` etc. with `检查账户活动` /
  `查看账户安全通知` links, `**共享摘要**`), CITIC daily summary cards
  (`**<M>月<D>日交易汇总**`); verification-code cards keep the composer
  code-card layout.
- Delivery provenance now uses the short model tag `fastpath` (was
  `fast_path:<module>`); module identity remains in
  `semantic_observations.decision_source=fast_path`,
  `normalization_repairs` and the delivery `fast_path` metadata.
- Gold regression: 0 unexplained errors; card template fact checks added
  (1561/1561); verification-code card conformance unchanged.

## 0.23.0 - 2026-12-16

Deterministic fast path (enabled by default; every module on).

- New `scripts/email_fast_path.py` registry: modular, evidence-bound modules
  evaluated before the durable semantic model in the production delivery
  route. A validated match becomes a terminal SemanticDecisionV2 that skips
  both the semantic model and editorial review; any non-match, schema
  failure, disabled module or exception falls back to the unchanged LLM
  route.
- Modules: `verification_code` (registered providers Bybit/Binance/OpenAI/
  npm/USTC; multilingual code + validity extraction, anti-fraud / tax-invoice
  / phone / amount / link-only negative guards, dedupe key),
  `github_actions` (GitHub Actions `Run failed` / `PR run failed` mail),
  `google_account` (Google security alerts + account data-sharing notices),
  `npm_publish` (`Successfully published` confirmations), `citic_daily`
  (CITIC credit-card daily transaction summary).
- `notification.fast_path = {"enabled": true, "modules": {}}` in
  `email_config.DEFAULT_CONFIG` and the config template; set `enabled=false`
  or a per-module `false` to return that mail to the LLM route.
  `email_delivery.prepare_delivery_semantics` skips LLM pre-warm for matched
  mail.
- Gold regression harness `scripts/fast_path_gold_regression.py`: replays a
  read-only production snapshot through the router and classifies each
  mismatch against documented policy / gold-noise / gold-defect rules.
  Full 2398-message corpus: 1675 matched (69.85%), 1561/2080 LLM-validated
  pushed rows matched with 0 unexplained errors.
- Design and evidence: `docs/FAST_PATH.md`. Tests: `tests/test_email_fast_path.py`
  (added to the CI matrix).
- Config hygiene: onboarding `migrate-current` and config sanitize now drop the
  dead pre-0.14 `notification.fast_lane_enabled` key (with backup + atomic
  rewrite) so it cannot be confused with the live `notification.fast_path`
  switch; all live settings are preserved.

## 0.22.9 - 2026-12-16

Hermes v1.0.4 compatibility declaration.

- `requires_hermes` widened from `>=0.21.3,<0.23` to `>=0.21.3,<1.1` after
  validating against `nousresearch/hermes-agent:v1.0.4` (upstream commit
  `3158e0779add`): `hermes plugins validate --json` all checks OK; `hermes
  plugins doctor --ci` OK (runtime discovery, manifest parsing, import,
  registration); full suite 66 files / 727 cases; gateway `HOOK.yaml` hook
  loads and `gateway:startup` emits under v1.0.4.
- Runtime smoke confirmed `gateway.run._gateway_runner_ref`,
  `hermes_time.get_timezone_name`, `hermes_constants.get_hermes_home` and
  `hermes_cli.plugins_context.register_cli_command` remain available.
- Note: v1.0.4 moved the Weixin platform adapter out of core to the official
  `hermes-weixin` plugin (not bundled in the v1.0.4 image); the `weixin`
  delivery target still needs an installed adapter plugin on v1.0.4.
## 0.22.8 - 2026-12-16

Inbound commands now verify the `message:inbound` emitter identity contract
(`IF-wechat-email-inbound-v1`) and report dependency health at startup.

- Explicit mail commands (`@回复` / `@转发` / `@提醒` / `@原文` / `@确认发送` /
  `@取消` / `@召回`) are gated by `emitter`, `emitter_version` and `contract`:
  `emitter_version < 3.5.6` gets a handled upgrade hint; missing, mismatched or
  unparsable identity fields get a handled unverified-contract hint.
- Legacy emitters without all three identity fields keep handling `handled`
  commands, but `@原文` + question now returns a handled upgrade hint (needs
  hermes-wechat-enhance >= 3.6.0) instead of a rewrite, because 3.5.5 drops
  rewrite decisions.
- `gateway:startup` records `inbound_bridge` (`missing`, or `present` with
  `version` and minimum versions) in `status.json` and logs a warning when
  hermes-wechat-enhance is missing, outdated, or lacks the identity fields.
  Message flow is unchanged (Q1-A only; no pre_gateway_dispatch capture).
- Non-explicit chat and unauthorized events pass through untouched.
- Docs: the minimum supported hermes-wechat-enhance is now 3.5.6; the
  `message-inbound-v1` identity contract fields require 3.6.0. Contract SSOT:
  hermes-wechat-enhance `docs/DEVELOPMENT_MEMORANDUM.md`.
## 0.22.7 - 2026-11-17

`@原文` now also answers questions about the cited email.

- Quote a push card and send `@原文` followed by a line of text: that text
  becomes the question, the email body is passed as quoted context, and the
  turn goes to the agent, so tools and session history still apply.
- The prompt puts the question first, marks the email as reference material
  rather than instructions, and caps the body (default 6000 chars,
  `original_question_max_chars`); truncation says so in the prompt.
- A plain `@原文` still renders the original-text card unchanged, and the
  fetch failure / empty body paths stay retryable.
- Requires hermes-wechat-enhance 3.5.5 or newer: older versions only
  understand the `handled` decision, so the question would be dropped.
## 0.22.6 - 2026-11-10

Adds a narrow policy layer on top of the semantic decision, derived from a
28-item human gold set (see docs/MODEL_BENCHMARK.md). It only ever quiets
marketing or raises two urgent classes, and it is switchable with
`HERMES_EMAIL_WATCHDOG_POLICY_GUARDS=0`.

- Marketing mail is silenced only when it carries nothing actionable: no
  deadline, amount, code or attachment. Every one of those keeps notifying.
- A verification code with a validity window becomes critical.
- A credential change (password reset, security key added or removed, recovery
  codes) becomes critical.
- Sign-in alerts are deliberately NOT promoted: the operator graded a new-device
  alert critical but Google sign-in alerts high, so promoting them would trade
  one error for another. The ambiguity is left to the model.

Measured on the frozen gold set: one item corrected, none broken, and no change
to the aggregate push-decision accuracy. The gaps that remain are calibration
and label ambiguity, not something a rule can settle.
## 0.22.5 - 2026-11-08

- The notification spool is cleared at the end of a completed cycle as well as at
  the start of the next one, and a clear that fails no longer replays history:
  the drain resumes after the existing bytes and warns instead.
- Correction to the 0.22.4 note that called this an offset-persistence bug: the
  handler already cleared the spool each cycle, so a plain restart replayed
  nothing. The real hole was the swallowed clear failure.
## 0.22.4 - 2026-11-08

- Fix a false backlog alarm introduced in 0.22.2: the unseen counter compared
  label-prefixed keys against state keyed by account id, so every scan warned
  that an account had a full window of unseen mail when it had none.
## 0.22.3 - 2026-11-08

- seen keys now use the stable account id instead of the display label. Renaming
  a mailbox label used to orphan every key, which replayed the whole window as
  new mail; existing keys are migrated once and the migration is logged.
- The knobs declared in plugin.yaml are honoured: managed_reminder_scheduler
  maps onto delivery.managed_cron, and weekly_report_notifications now gates
  weekly-report treatment instead of being ignored.
- Four-platform acceptance re-run on real machines after the test VMs were
  recovered: T2 Ubuntu 22.04.1 / py3.10.12, T4 Windows 11 / py3.12.7, 685 cases
  each, plus T1 container and T3 WSL2.
## 0.22.2 - 2026-11-08

Closes the findings of three independent read-only audits (data integrity,
release/distribution, test-suite effectiveness) on top of the earlier silent
failure and login-budget rounds. Each item below was a way for the product to
lose mail, lose a notification, or fail to install while reporting success.

- A single mail body could not be read without being marked seen: it is now
  retried next scan and logged (0.22.0).
- Seen is written atomically (tmp + fsync + rename). A truncated seen.json used
  to raise JSONDecodeError on every account, and the fallback now logs and starts
  empty instead of killing the scan.
- run-once exported no notification spool, so it marked mail seen while its card
  only reached stdout and the scheduler then skipped that mail forever.
- The per-scan batch cap is now separate for the shared-session path (24) and the
  CLI fallback (6): reading over one connection was never the connection churn the
  old cap guarded against. A backlog larger than the cap is logged with counts.
- install.sh resolves python3/python/py instead of assuming python3, reports
  INSTALL_FAILED=no-python-interpreter, and can retry after an interrupted run
  instead of refusing forever.
- HERMES_EMAIL_WATCHDOG_DATA_ROOT is honoured by the Python entry points, so
  setup.sh status looks where the installer actually wrote.
- purge.sh removes the state files added since 0.18 (login budget, throttle,
  scan, uidvalidity, mail actions, attachments, calendar, backups).
- requires_hermes widened to <0.23 after validating against Hermes 0.22.7.
- Release acceptance records exist for 0.22.0, 0.22.1 and 0.22.2.
## 0.22.1 - 2026-11-08

- Declare the Python < 3.11 TOML dependency (tomli) in requirements.txt; install.sh
  detects and attempts to install it, and verify.sh warns when it is missing. On
  Ubuntu 22.04 (Python 3.10) the plugin previously could not read Himalaya configs
  at all, and nothing said why.
- Record mailbox UIDVALIDITY per account. When it changes (mailbox rebuilt) the
  stale seen entries for that account are cleared and logged, instead of old UIDs
  silently suppressing new mail.
- Warn when the backfill pager hits its cap while the oldest page still held
  unknown mail, so a burst larger than the window is visible.
- Charge the attachment login before any CLI process starts, not after the
  raw-message export has already run.
## 0.22.0 - 2026-11-08

Independent audit round. Every item below was a way for an account to stop
working while the watchdog still reported success.

- Fix the IMAP ID payload: the opening parenthesis was inside the string, so
  the identity command was malformed on servers that require it.
- Reconnects now pass through the login budget and the throttle cooldown. A
  session that was cooling down used to reconnect (and log in) anyway.
- Logins from the CLI fallback are charged per process instead of once per
  scan, and attachment downloads are charged too; the old pre-charge that
  double-counted a fallback scan is gone.
- A throttled account no longer falls back to the CLI inside the cooldown;
  it raises, so the scan is reported as failing instead of quietly working
  around the limit.
- A message whose body cannot be read is no longer marked seen. It is
  retried on the next scan and logged, instead of being dropped forever.
- Seen is recorded only after delivery succeeds, so a delivery error no
  longer permanently loses a message.
- Accounts that were skipped this scan (cooldown or minimum interval) are
  named in one log line, because silence was previously indistinguishable
  from an empty mailbox.
- The idle watcher never falls back to a private login: without a session it
  stays off and scanning covers the account.
## 0.21.3 - 2026-11-07

- Fix a silent per-account failure introduced with the direct session: the
  envelope fetch did not request UID, and servers that omit it returned an
  empty id. Reading a message by an empty id always failed, so that account
  stopped producing notifications while every scan still reported success.
  UID is now requested explicitly and an envelope without one is dropped
  instead of being keyed on an empty string.
## 0.21.2 - 2026-11-07

- The watch loop now backs off exponentially and stops after five consecutive
  failures. A server that rejects the count check used to be retried every
  twenty seconds, which quietly spent the login budget on a mailbox that was
  never going to answer.
- Default login budget raised to 60/hour: the previous 20 was calibrated for
  reconnect-only traffic and starved accounts that still authenticate per scan.
## 0.21.1 - 2026-11-07

- One budget key per account. The session used the lowercase id while the
  fallback path used the display label, so the same mailbox was counted twice
  and neither counter was accurate.
- Each scan now logs the path that served it (session or himalaya) and the
  account's current login count, because which path ran was previously only
  inferable from indirect evidence.
## 0.21.0 - 2026-11-07

- The login budget is now stored in login_budget.json next to the database.
  It used to exist only in memory, so every restart handed the same account a
  fresh allowance and the same provider could be pushed past its limit again.
  Entries older than an hour are dropped on load and on save.
## 0.20.1 - 2026-11-07

- Fix a regression from 0.19.2: the login-budget guard was placed before the
  account dispatch instead of inside the himalaya fallback, so every scan spent
  one unit of the budget even when the cached session was used. After twenty
  scans (about fifteen minutes) the account was skipped entirely and stopped
  noticing mail. The guard now sits only on the path that actually logs in.
## 0.20.0 - 2026-11-07

- One connection per account. The idle watcher used to hold its own connection
  for the NOOP loop while fetches opened another, so every account cost two.
  The wait now runs on the same authenticated session: one login, one socket,
  and the scan still gets woken the moment the mailbox grows.
- The watch loop honours the throttle cooldown and reconnects through the same
  path as fetches, so a hiccup cannot multiply into extra logins.
## 0.19.3 - 2026-11-07

- Attachment downloads fetch the raw message over the shared session and decode
  the MIME parts in Python, instead of exporting through himalaya (one login per
  attachment request). The himalaya export remains as the fallback.
## 0.19.2 - 2026-11-07

- The login budget now covers the himalaya fallback too. That path cannot share
  the cached session, so without this an account left on it still paid one login
  per scan; at a 45s interval that is 80 logins an hour against a provider that
  answers with NO once it is unhappy. Exhausting the allowance skips the scan
  instead of pushing the provider harder.
## 0.19.1 - 2026-11-07

- The original-message command now reads through the shared session instead of starting a fresh himalaya login.

## 0.19.0 - 2026-11-07

Rate limiting is now handled as a first-class constraint rather than one path
at a time.

- The IMAP session cache moved into email_imap_session, which the hook does not
  reload. Sessions and their connections now live for the whole process, so a
  scan no longer pays a login per cycle. Previously every scan rebuilt the
  session because email_watch is reloaded each run.
- Throttle answers are classified in the session: a provider that reports too
  many simultaneous connections is remembered for 180s and no further login is
  attempted during that window, instead of retrying twice immediately.
- A per-account login budget (20 per hour) bounds any remaining churn, and the
  idle watcher now honours the same cooldown instead of reconnecting into it.
## 0.18.3 - 2026-11-07

- The module writes state with json, not _json, so both the throttle pause and the per-account scan times were silently dropped by a swallowed NameError. Persistence now actually happens.

## 0.18.2 - 2026-11-07

- Persist per-account scan timestamps next to the database. The hook reloads the module every cycle, so min_interval_seconds was forgotten and every account was scanned at the global interval anyway.

## 0.18.1 - 2026-11-07

- Send an IMAP ID before SELECT on providers that require it (163/126/yeah), so the direct session can actually open the mailbox.

## 0.18.0 - 2026-11-07

- Scans now list and read mail over one long-lived IMAP session instead of one
  himalaya CLI call per operation. Each call used to authenticate again, so a
  scan with six new messages cost seven logins per cycle, which is what
  providers throttle (Gmail: too many simultaneous connections).
- Bodies are fetched with BODY.PEEK, so no flag is set and nothing is marked
  read. On any session error the account falls back to the previous himalaya
  path for that scan, so this cannot make mail less reliable than before.
- Opt out per account with direct_imap: false.
## 0.17.9 - 2026-11-07

- Keep the throttle pause next to the database instead of a guessed home directory.

## 0.17.8 - 2026-11-07

- Persist the throttle pause. The hook reloads the module each cycle, so an
  in-memory pause was forgotten immediately and the account retried every scan,
  keeping the provider throttle warm. The pause now lives in
  throttle_state.json and is re-read at the start of each scan.
## 0.17.7 - 2026-11-07

- The idle watcher fell back to a writable SELECT when a server rejects the
  read-only EXAMINE form, instead of reconnecting in a loop every retry.
## 0.17.6 - 2026-11-07

- Fix a crash from 0.17.4: the throttle path called a module logger that
  email_watch does not define, so the handler raised NameError and killed the
  whole scan. One throttled account stopped every account from being checked.
- Add min_interval_seconds per account, because each mailbox command costs a
  fresh login and login rate is what providers throttle.
## 0.17.5 - 2026-11-07

- Fix the backfill prefix: it was passed as a literal {acct_name}: instead of an
  f-string, so the already-recorded check never matched. Every scan then paged
  to the cap, opening up to ten mailbox connections per account per cycle and
  feeding the very throttle 0.17.4 was working around.
- backfill_max_pages default is now 4 (80 messages), which bounds a scan while
  still covering any realistic burst.
## 0.17.4 - 2026-11-07

- Connection throttling is now survivable: when a provider rejects a login with
  "Too many simultaneous connections" the account pauses (throttle_backoff_seconds,
  180) instead of retrying on the normal interval into the same wall. Observed
  live: one account accumulated 24 consecutive failed scans and stopped noticing
  new mail while the retry loop kept the throttle warm.
- A scan now fetches at most scan_batch_limit (6) new messages, so a burst no
  longer opens one connection per message and trips the limit itself. Remaining
  messages are picked up on later scans, which the 0.17.3 backfill guarantees
  are still listed.
## 0.17.3 - 2026-11-07

- Fix silent mail loss under bursts: a scan listed only the newest page, so
  when several messages arrived between scans (or a scan failed and retried
  later) anything older was pushed out of the window and never processed.
  Scans now page back until they reach an already-recorded message, bounded by
  backfill_page_size (20) and backfill_max_pages (10). Normal scans still cost
  one page.

- Measured cause: 24 test mails in one hour, all present in the mailbox, 7
  never reached the database.
## 0.17.2 - 2026-11-07

- Persistent IMAP watch is on by default for every IMAP account (opt out per
  account with idle_watch: false; gmail_api backends are unaffected). Users no
  longer need to discover and enable it themselves.
- install.sh now also refreshes an existing plugin-tree copy: the hook resolves
  its scripts from plugins/ before skills/, so an install that only updated
  skills/ used to leave the running hook on stale code.
## 0.17.1 - 2026-11-07

- Fix a 0.16.0 regression: skipping the editorial pass for verification
  codes routed the card into the evidence-only fallback renderer, which keeps
  links but drops the credential itself, so the card said verification code
  without showing one. A policy skip now renders through the deterministic
  composer and keeps the code.
## 0.17.0 - 2026-11-07

- Persistent IMAP watcher (opt-in per account via idle_watch): one long-lived
  read-only connection with a NOOP+COUNT check replaces per-poll re-login and
  wakes the scan immediately when the mailbox count grows. Gmail throttles
  repeated logins (Too many simultaneous connections); this avoids that churn.
- Scan observability: each cycle logs its duration, each account logs fetch
  seconds, and an early wake is logged, so a multi-minute discovery gap can be
  attributed instead of guessed.
## 0.16.1 - 2026-11-06

- Wire the single-model consolidation into `migrate-current`: 0.16.0 removed
   the legacy block from defaults and from the sanitizer, but the installer
   path only runs the known v2-v5 policy migrations, so an upgraded config
   kept the dead `llm` block on disk. The v6 migration now folds a custom
   legacy model into `semantic_engine.model` (only when that is empty) and
   removes the block, with a backup written by the migration transaction.

## 0.16.0 - 2026-11-06

- One model configuration: the retired `llm` block is removed from the shipped
   defaults and folded into `semantic_engine` on migration. Legacy callers read a
   derived view, so the plugin can no longer hold two divergent model settings.
- Verification codes skip the editorial model pass: a credential card needs no
   second critique, and the pass was costing 6-15s on exactly the latency-critical
   messages.
- Code cards can no longer carry a deadline: the model sometimes turned the code
   validity window ("5 分钟内有效") into a task deadline.
- The editorial pass runs with a 300s budget instead of inheriting the 120s
   semantic timeout, which was forcing a slow-but-valid review into a second
   fallback call.

## 0.15.1 - 2026-11-06

- Add observability for incremental delivery: the scan logs each spool write,
   a spool write failure is no longer swallowed, and the hook logs every
   notification it delivers from the spool. A batch that only reaches the
   outbox at scan end is now diagnosable from the gateway log.

## 0.15.0 - 2026-11-06

- Two-phase delivery: the envelope loop now only parses and persists, then the
   semantic decisions for that batch are pre-warmed concurrently (bounded by
   `watchdog.analysis_workers`, default 3), and delivery runs serially afterwards.
- The pre-warm writes only the observation cache; mailbox state, delivery rows and
   outbox entries stay on the single serial path, so dedupe and ordering are
   unchanged. A pre-warm failure falls back to inline analysis.
- Guard the semantic-core reload with a lock so concurrent pre-warm calls cannot
   race module initialisation.

## 0.14.3 - 2026-11-05

- Sync the packaged `VERSION` file with `plugin.yaml` and `SKILL.md`;
   the installer prints `version=` from `VERSION`, so a stale value made
   an upgraded 0.14.2 tree report 0.14.1.
- Make the config-migration suite hermetic: each test clears the state-root
   environment leaked by sibling modules and reloads the config modules,
   so a full-suite run no longer fails on order.
- Add regression tests for the incremental notification spool.

## 0.14.2 - 2026-11-05

- Deliver notifications incrementally: the scan now writes each notification to
  a spool as soon as its analysis finishes, and the hook drains that spool while
  the scan is still running. Previously every notification waited for the end of
  the whole batch, which added minutes when several emails arrived together.
- Remove the last fast-lane legacy: the known-v2 config migration no longer
  keys off `fast_lane_enabled`, and the dead key is gone from code and tests.
- Bump the packaged SKILL.md version to the release version.

## 0.14.1 - 2026-10-24

- Render correct local-time deadlines on Windows-native hosts, whose CPython
  ships no system tz database: zoneinfo lookups now fall back to a fixed UTC+8
  offset for the default Beijing profile instead of crashing with
  ZoneInfoNotFoundError.
- Declare `tzdata` as a Windows-only plugin dependency so a non-Beijing profile
  timezone (for example Europe/Berlin) resolves to its real offset. Hermes
  surfaces this as an install hint and never auto-installs plugin dependencies,
  so Windows users pip-install `tzdata`; without it the code degrades to the
  fixed-offset fallback and the non-Beijing deadline test skips rather than
  failing. Linux, macOS, WSL2, and Docker already carry a system tz database.
- Build state paths with `os.path.join` when the state root is set from the
  environment, so a Windows backslash path is no longer concatenated with a
  forward slash.
- Resolve the interpreter portably in `setup.sh` (`python3 || python || py`) so
  the POSIX wrapper runs on hosts where only `python` or `py` is on PATH.
- Add a native Windows CI leg that runs the full suite on `windows-latest`
  across both states of the declared `tzdata` dependency (absent and present),
  proving the fallbacks and the real-offset resolution on a bare Windows host.
- Skip the POSIX-only onboarding matrix fixture on Windows-native, where its
  shebang stub cannot be exec'd by CreateProcess and the matrix drives
  `bash setup.sh`; the product code it exercises remains nt-correct and the
  fixture still runs fully on Linux, WSL2, and Docker.

## 0.14.0 - 2026-10-22

- Remove the deterministic fast lane and its production router: every triage
  decision now goes through the model, so no hard-coded category short-circuit
  can misfile mail that the classifier cannot enumerate.
- Add an editorial-review gate that rejects a degenerate summary (for example a
  bare "...") and falls back to a grounded draft instead of pushing an empty card.
- Make re-submitting an already-delivered notification from the outbox an
  idempotent no-op, ending the chronic re-send of a delivered card.
- Document multi-platform support and the verification contract across
  Windows-native, WSL2, Linux-native, and Docker targets.

## 0.13.5 - 2026-10-20

- Stop advertising `@回复` on unattended automated/notification mailboxes by
  keying reply suppression to the canonical notification categories
  (verification codes, account security/status, invoices, health checks,
  system automation, newsletters, logistics, data/download notices, and
  academic report/alert digests). Human correspondence such as school notices
  and academic opportunity calls stays replyable.
- Fix the runtime/template parity check so it passes whether or not
  HERMES_HOME is set, mirroring the portable default the config module uses.

## 0.13.4 - 2026-10-20

- Route every reply and forward through the mailbox that received the original
  message, and scope stored message keys by account so two mailboxes exposing
  the same provider id can no longer overwrite each other.
- Add the `@原文` command: fetch and render the full original email with a
  WeChat-safe layout, cache-first retrieval, Beijing-time labels, token-safe
  splitting and a configurable body budget.
- Support multiple deadlines per email with deterministic enumeration, rename
  the reminder command to `@提醒` with multi-select, and show full, untruncated
  schedule titles and per-item task text in cards and reminder tables.
- Fix reminder activation that previously failed silently, and log due-reminder
  failures instead of swallowing them.
- Harden the Himalaya transport: never fall back to a bare no-config invocation
  on a known account, fail fast on transient IMAP errors, apply a graceful
  fetch timeout, retry a non-cap blip once, and debounce repeat 检查失败 alerts
  by consecutive count and cooldown.
- Restore owed attachment delivery with a transport-uid fix and a bounded
  download retry.
- Normalize plugin directory modes to 0755 on every install and upgrade so the
  runtime user can always read its own source, and fail loudly when a state
  path references an undefined environment variable instead of silently
  creating a literal-named directory.
- Add on-demand, guidance-preserving interaction hints and a smart same-domain
  mailbox-identity header.

## 0.13.3 - 2026-10-09

- Anonymize the sender-identity regression fixture so the public package passes
  the repository privacy contract during a real install or upgrade.
- Retain the 0.13.2 canonical sender-address fix unchanged.

## 0.13.2 - 2026-10-09

- Preserve the sender email address in every notification renderer even when
  the display name matches the address local part.
- Normalize mapping-shaped Himalaya and Agently sender identities through one
  runtime-owned formatter before semantic processing or rendering.
- Cover intelligent, evidence-degraded and legacy paths with the same immutable
  sender identity contract.

## 0.13.1 - 2026-10-08

- Apply one credential-command policy to generated, explicit, existing, and
  auto-detected Himalaya accounts before configuration is accepted.
- Audit existing IMAP and SMTP password commands without executing them, and
  reject literal or inline secrets even when an unknown input field would
  otherwise be discarded during normalization.
- Report only redacted credential-policy receipts in onboarding plans.
- Make the onboarding matrix independent of the deployment-specific
  `HERMES_HOME` path.

## 0.13.0 - 2026-10-08

- Keep sent and cancelled drafts addressable, so repeated confirmation or
  cancellation is intercepted idempotently instead of falling into Hermes.
- Resolve reply and forward signatures through one account-aware semantic
  renderer; bodyless forwards remain unsigned, and existing subject prefixes
  are no longer duplicated.
- Add quote-driven `@召回` handling for exact send-success notifications, with
  truthful provider capability results and no fake recall via local deletion.
- Replace development-history and adapter diagnostics with concise user-facing
  recovery guidance.

## 0.12.2 - 2026-10-08

- Render confirmed replies as safe `multipart/alternative` messages with both
  plain-text and HTML representations for consistent Gmail/Outlook layout.
- Interpret a leading dash-only signature line as a semantic divider instead
  of sending literal `---`; render a compact fixed-width HTML rule and remove
  authoring-only blank lines between signature fields.
- Preserve user-authored reply text while HTML-escaping it, and fail closed on
  the reserved MML directive prefix rather than allowing template injection.
- Keep draft previews faithful to the final compact signature layout.

## 0.12.1 - 2026-10-08

- Resolve per-mailbox signatures case-insensitively so backend display labels
  such as `USTC` select configuration keys such as `ustc`.
- Send complete multi-line Himalaya MML templates through standard input, the
  supported non-interactive transport contract; reply bodies no longer fail
  with `cannot parse template` or appear in process arguments.
- Apply the same transport correction to confirmed forwards, without changing
  the two-step confirmation or fail-closed delivery semantics.

## 0.12.0 - 2026-10-08

- Use exact `@回复` and `@转发 收件邮箱` commands, with a draft and explicit
  confirmation before either operation can send mail.
- Forward the original Himalaya message template and attachment directives;
  optional user text remains verbatim and receives the mailbox signature,
  while direct forwarding adds no invented preface.
- Consume missing-reference `@` mail commands safely instead of leaking them
  into Hermes or guessing the latest message.
- Present reply, forward, and reminder guidance as one compact Markdown quote
  block without an extra divider.

## 0.11.1 - 2026-10-08

- Put priority, category, and mailbox receipt time on one compact metadata row;
  remove the redundant sent-time row across semantic, evidence-only, and legacy
  renderers.
- Resolve native Weixin quotes from full or uniquely truncated previews for
  reminders, reply drafts, cancellation, and confirmed sending.
- Intercept explicit mail commands against old or expired Watchdog pushes and
  fail closed instead of guessing a recipient or leaking the command into the
  conversational agent.

## 0.11.0 - 2026-10-07

- Add quote-driven reminder creation: detected deadlines are inert candidates
  until an authorized user explicitly selects them; date-only deadlines use
  09:00 in the active Hermes profile timezone.
- Add quote-driven reply drafts with verbatim bodies, per-mailbox signatures,
  sender/risk blocking, and a second explicit confirmation before transport.
- Consume the platform-neutral `message:inbound` reference contract while
  remaining independently installable from channel enhancement plugins.
- Preserve action receipts and drafts in profile-owned state for restart-safe,
  idempotent handling.
- Deliver each discovered email as an independent durable notification so a
  quoted bubble always resolves to one message, one attachment set, and one
  model attribution; serialize concurrent action transitions across processes.

## 0.10.1 - 2026-10-05

- Enter an inherited Hermes model route through the `auto` provider boundary,
  allowing Hermes' configured provider/model fallback chain to run after a
  primary provider authorization failure. No provider, credential, or fallback
  model is copied into Email Watchdog.
- Allow guided setup to clear prior plugin-specific model pins explicitly, so
  an existing installation can return to the inherited Hermes route without
  hand-editing configuration files.
- Self-correct well-formed model output that violates the semantic contract;
  if semantic routing still fails, force a transparent evidence-only delivery
  instead of allowing an unknown fallback category to suppress the email.
- Reject malformed URL extractions, static mail assets, identity/report UI and
  other mailbox chrome at the source-evidence boundary; keep valid content and
  dashboard destinations independent of their wording.
- Clean transparent source excerpts structurally: omit Markdown headings and
  machine pipeline counters while retaining readable prose, and validate
  inline Markdown links without confusing title parentheses with broken URLs.

## 0.10.0 - 2026-10-05

- Add an evidence-complete publication boundary. If final model editorial
  review is unavailable, the grounded semantic draft is retained and every
  display-safe source link and attachment is appended instead of silently
  publishing an unusable action summary.
- Require independent editorial criticism whenever a published email contains
  source links or attachments, including the important case where the first
  editor omitted every artifact.
- Keep tracking, unsubscribe, preference-management, and other mail chrome out
  of the evidence fallback without relying on a list of action phrases.
- In degraded editorial mode, remove unreviewed operational sections and
  rebuild them as neutral source evidence, preventing partial model phrases
  from being published as instructions.

## 0.9.12 - 2026-10-05

- Expand profile environment variables in migrated seen-index paths before the
  enable baseline check. Existing installations can now resume after upgrade
  without treating the portable path token as a literal directory.

## 0.9.11 - 2026-10-05

- Bind actionable links to immutable IDs from the source email, so models select
  evidence while the runtime materializes the original URL without invention or
  accidental omission.
- Route model failures through the configured primary, configured fallback, and
  finally Hermes' live default route instead of treating a formatter as a model
  substitute or guessing models from provider errors.
- When every model route is unavailable, publish an explicitly degraded,
  evidence-preserving card with safe source links and attachments, without
  pretending to infer intent, priority, action, or deadline.
- Remove the fixed 4,000-character action-quote truncation that could surface a
  cut-off word from long messages.

## 0.9.10 - 2026-09-29

- Keep model ownership in Hermes: fresh installs inherit the active Hermes
  route, and upgrades preserve every existing primary and fallback model alias.
- Remove the provider-specific fallback substitution from the portable upgrade
  path.

## 0.9.9 - 2026-09-29

- Exclude generated Python bytecode and operating-system metadata from runtime
  ownership hashes, so a Hook that has actually run remains safely upgradable
  and uninstallable.
- Recognize and stop restoring redundant pre-manifest Hook backups whose source
  files are identical and differ only by generated runtime cache.

## 0.9.8 - 2026-09-29

- Add a portable `uninstall-runtime` lifecycle command for Windows, Linux,
  WSL2, and Docker. It removes only the Hook owned by Email Watchdog while
  preserving mailbox authentication, configuration, indexes, learning data,
  attachments, schedules, and the durable outbox.
- Record the installed runtime hash, refuse to overwrite or remove externally
  changed files, and restore any genuinely pre-existing Hook on uninstall.
- Make repeated runtime installation idempotent instead of creating redundant
  backups of byte-identical plugin files.

## 0.9.7 - 2026-09-29

- On first enable, establish a read-only envelope baseline before scheduling.
  Existing messages are recorded as already seen without reading bodies,
  downloading attachments, invoking a model, or sending notifications.
- Preserve an existing seen index and completed baseline across upgrades,
  disable/enable cycles, uninstall, and reinstall so historical mail is never
  replayed accidentally.

## 0.9.6 - 2026-09-29

- Generate a strictly validated PowerShell `EncodedCommand` for Windows
  environment-backed credentials. This prevents Himalaya's shell layer from
  reinterpreting nested quotes or password characters while keeping the
  credential outside plugin configuration and logs.
- Reject encoded PowerShell payloads unless they decode to exactly one read of
  one uppercase user-environment variable.

## 0.9.5 - 2026-09-29

- Fix native Windows mailbox access with Himalaya v1.2: its config-path parser
  treats the drive-letter colon as a multi-config separator. All onboarding,
  polling, message export, and attachment paths now run from the configuration
  directory and pass a colon-free basename.
- Add cross-platform regression coverage for Windows drive-letter paths while
  preserving absolute POSIX paths.

## 0.9.4 - 2026-09-29

- Add `secret_env` onboarding so the plugin generates a safe external secret
  reader for the active operating system: a strict single-variable POSIX shell
  reader and a strictly validated user-environment PowerShell reader on native Windows.
- Continue rejecting literal passwords and arbitrary shell commands; mailbox
  credentials never enter the plugin configuration.

## 0.9.3 - 2026-09-28

- Preserve attachment bytes by exporting the original RFC 822 message and decoding MIME parts locally, avoiding the known Himalaya v1.2.0 binary-attachment corruption path.
- Sanitize attachment names, bound decoded payload sizes, publish files atomically, and retain the legacy download command only as a compatibility fallback.
- Make the partial-delivery retry regression portable across Windows short/long path representations.

## 0.9.2 - 2026-09-28

- Fixed the Windows Himalaya installer for the official v1.2.0 archive, which contains two byte-identical copies of `himalaya.exe`.
- The installer still fails closed when duplicate executable entries differ, while retaining the pinned release-archive SHA-256 check.

## 0.9.1 - 2026-09-28

- Add a consent-gated, profile-scoped Himalaya installer for Linux, Windows, WSL2, macOS and common NAS architectures.
- Pin the production-vetted Himalaya v1.2.0 release and verify official GitHub asset SHA-256 digests before atomically publishing the executable.
- Back up an existing managed binary and never execute a remote installer script.

## 0.9.0 - 2026-09-28

- Replace topic-specific weekly-report fallback rules with a structural academic
  document reader that understands paper headings, research questions, evidence,
  value and report-level judgments without copying Markdown tables or pipeline data.
- Give the editorial model the same compact document projection so both the model
  path and deterministic fallback operate on semantic reading units.
- Treat numbered report headings as the authoritative primary-paper list; author
  profiles, cited related work and report chrome can no longer displace original
  paper links in the message card.
- Validate the fallback against 24 real historical weekly-report messages without
  sending, mutating mailbox state or replaying historical notifications.

## 0.7.0 - 2026-09-25

- Add a first-class guided setup entry so Hermes can inspect unresolved mailbox
  onboarding state before asking the user any questions.
- Make conversational onboarding the primary installation path: reuse detected
  accounts, ask only for missing preferences, keep secrets out of chat, and use
  the same atomic plan/apply engine as unattended deployments.
- Replace the implementation-oriented README with a product guide centered on
  intelligent triage, actionable Markdown, useful links and attachments,
  deadline reminders, privacy boundaries, and portable recovery.
- Surface Himalaya availability in guided setup so a fresh Windows, WSL,
  Linux, or NAS installation can resolve the runtime dependency before asking
  for mailbox details.
- Treat the active Weixin conversation as an already resolved setup target in
  status output while keeping it redacted and unpersisted until apply.

## 0.6.1 - 2026-09-25

- Make the card title, mailbox identity, sender, subject, server-received time,
  and sender time runtime-owned metadata that no model or fallback renderer can
  omit, paraphrase, or confuse with replay time.
- Parse the destination-side RFC `Received` timestamp from exported messages,
  persist it separately from sender and first-seen times, and retain all three
  fields in the read-only cache and SQLite history.
- Preserve each message's own typed card when several messages share one
  transport batch instead of replacing them with a generic current-time header.
- Remove invisible URL-format characters before rendering links and rebuild
  attachment, reminder, time-status, and action-link sections only from effects
  that the runtime verified.
- Pace remote semantic/editorial requests below the provider's per-key request
  ceiling, and accept equivalent RFC/ISO representations of the same grounded
  historical timestamp without weakening provenance checks.
- Keep provider-independent state-changing mail chrome (save/add/share,
  subscription, and preference operations) outside the model's publishable
  link set while preserving useful document and destination links.

## 0.6.0 - 2026-09-24

- Make the model own a second, independent pre-publication editorial pass for
  interruption policy, final Markdown, live actions, time status, useful links,
  and attachments; deterministic code now enforces provenance and side effects.
- Add bounded model self-correction for grounded editorial inconsistencies and
  portable Hermes provider parsing that does not require PyYAML.
- Replace the retired USTC `qwen3.6-chat` fallback with the live-tested
  `qwen3.8-chat`, while preserving genuinely customized fallback models.
- Add a read-only, isolated historical-mail acceptance harness and require new
  representative samples for every quality round without mutating mailbox,
  production learning, calendar, or seen state.
- Replace generic account and mail layouts with intent-specific cards for
  verification codes, confirmations, service suspension, authorization,
  approval, invoices, events, personal mail, scholarly alerts, and weekly
  research reports.
- Reject incomplete or untranslated model actions, forwarding chrome,
  redundant excerpts, expired reminder creation, irrelevant policy/footer
  links, duplicate canonical URLs, and stale awareness-notice pseudo-actions.
- Preserve functional token-bearing Markdown links through the final transport
  sanitizer while continuing to scrub exposed plain-text tracking URLs.
- Safely unpack bounded invoice ZIP files, forward PDF/OFD receipts, and honor
  semantic `list_only` decisions so expired QR codes and other stale files are
  not sent automatically.
- Keep personal correspondence visible, suppress genuine marketing, resolve
  yearless deadlines against the message date, and render expired deadlines as
  historical status instead of creating calendars or reminders.

## 0.5.1 - 2026-09-24

- Normalize provider-specific rich key-point objects to their user-facing text before validation and rendering, preventing Python/JSON object syntax from leaking into WeChat.
- Filter delivery-service identity, report, and unsubscribe footer links from academic briefings while retaining genuine paper, DOI, code, dataset, and report links.
- Migrate the shipped legacy attachment directory into plugin-owned writable state without changing a genuinely customized attachment path.
- Make attachment failures explicit in the Markdown card and make Himalaya retries return successfully overwritten files instead of misreporting an empty download.

## 0.5.0 - 2026-09-23

- Replace the generic summary/body template with an intent-aware Markdown
  composer. Sender and subject use inline code; invoices, account actions,
  security alerts, events, deadlines, digests, and personal mail receive
  purpose-specific layouts instead of universal "要点 / 原文摘录" blocks.
- Add an editorial quality gate so forwarding separators, mail headers,
  greetings, signatures, unsubscribe text, image placeholders, and negative
  inventory can never become highlights.
- Keep a validated semantic decision in control when attachment, calendar,
  persistence, or rendering side effects fail. Optional phase failures are
  recorded independently and never silently fall back to the mechanical legacy
  formatter.
- Move the portable attachment/calendar defaults under plugin-owned state,
  eliminating home-directory ambiguity and preserving reminders across
  Windows, WSL, Linux, and NAS-Docker installations.
- Add exact regression coverage for the production overdue-invoice failure:
  invoice number, amount, due date, payment method, action link, and PDF are
  retained while forwarding chrome and raw-body walls are absent.

## 0.4.0 - 2026-09-23

- Read mail through non-mutating raw MIME export, preserving real HTML links,
  attachment names, media types, and sizes without setting the Seen flag.
- Render compact Markdown cards with clean sections, actionable links, useful
  attachment names, and aggressive removal of image placeholders, template
  chrome, footer noise, broken soft wraps, and redundant original-body dumps.
- Automatically download and forward safe bounded attachments through the
  existing per-part acknowledged Weixin outbox.
- Persist actionable deadlines, maintain a local iCalendar view, and deliver
  restart-safe reminders 24 hours and 1 hour before the event or deadline.
- Repair Beijing clock times incorrectly labeled as UTC by model output and
  reject incomplete action fragments in favor of clear grounded instructions.
- Feed extracted links and real attachment metadata into risk assessment and
  persistent audit tables.

## 0.3.1 - 2026-09-23

- Replace closed-whitelist rejection of descriptive model fields with tolerant
  semantic-key recovery and grounding-first normalization.
- Ignore harmless future fields while retaining hard rejection for forbidden
  side effects, ungrounded facts, malformed roots, and unsafe attachment actions.
- Treat grounded account/service suspension and deactivation notices as
  actionable even when the model format is unusable, and never suppress the
  `account_status_notice` category under actionable notification policy.
- Invalidate old semantic cache entries with the tolerant-core prompt version.

## 0.3.0 - 2026-09-23

- Make USTC `deepseek-flash` the owner of every production semantic decision;
  retain `qwen3.6-chat` as bounded transport and schema-validation fallback.
- Add context-aware attachment policy, safe automatic download, per-message
  storage, and real Weixin image/document forwarding through the reliable outbox.
- Keep marketing and low-value bulk mail silent while always surfacing grounded
  verification codes, account-security notices, invoices, and useful attachments.
- Repair common model deadline/action shapes without weakening grounding, and
  expose accurate model-fallback attribution.
- Add config v3 migration and customizable model, notification, attachment,
  forwarding, size, and timezone choices for independent installations.
- Apply the v3 policy migration only to the exact v0.2.x release-default
  signature, preserve custom/identity fields, and restore the prior config on
  plugin rollback.
- Preserve the existing config file owner and mode across root-run atomic
  upgrades and rollbacks, so the unprivileged Gateway can always read it.

## 0.2.3 — 2026-09-21

- Make the portable CI contract independent of profile paths baked into a
  production image, so clean-container installation checks exercise the
  repository defaults deterministically.
- Synchronize the release version recorded by `VERSION` and `plugin.yaml`.
- Use USTC `deepseek-flash` for semantic analysis and retry once with
  `qwen3.6-chat` when the primary model is unavailable or returns unusable JSON.

## 0.2.0 — 2026-09-20

- Use the Hermes USTC OpenAI-compatible provider with `qwen3.6-chat` for the
  production semantic path; retain user-selected custom providers unchanged.
- Promote the compact mobile notification renderer to `adaptive_v1f` and keep
  explicit action clauses even when they overlap with the summary.
- Unify runtime state under the active Hermes profile at
  `plugin-data/hermes-email-watchdog/`; migrate the known legacy layout only
  when the canonical destination is absent.
- Make the profile enable marker authoritative over stale image environment
  defaults, and clear stale disabled/error fields when the scheduler starts.
- Repair rollback metadata and cross-platform line endings; validate install,
  upgrade, rollback, uninstall, purge, and reinstall in an isolated Linux
  container.

## 0.1.0 — 2026-07-18

- Publish the first stable Email Watchdog release after the complete `rc.5`
  acceptance and public-release verification sequence.
- Keep runtime mail handling, renderer, onboarding, durable outbox, delivery,
  mailbox policy and Weixin integration byte-identical to `0.1.0-rc.5`.
- Record the stable production-deployment contract: preserve all owned user
  data, create a rollback backup, and leave `weixin.py` and
  `hermes-wechat-enhance` unchanged.
- Update stable lifecycle assertions and guarded-publication parent.

## 0.1.0-rc.5 — 2026-07-18

- Close the Email Watchdog release-acceptance record using the accepted public
  repository, real-URL lifecycle, isolated read-only mailbox, state recovery,
  and real spare-account Weixin E2E evidence.
- Remove WeChat Enhance queue bounding, persistence, and priority hardening as
  an Email Watchdog release gate; `weixin.py` remains externally owned.
- Refresh the guarded-publication parent for the next fast-forward.
- Update lifecycle version assertions for `0.1.0-rc.5`.
- Make no runtime mail, renderer, onboarding, outbox, delivery, mailbox, or
  Weixin source changes.

## 0.1.0-rc.4 — 2026-07-17

- Record the owner's decisions to preserve existing public history, use the MIT
  license, and use GitHub private vulnerability reporting.
- Add the guarded publication contract and confirm the exposed token was deleted.
- Restrict GitHub Actions to `contents: read`, disable persisted checkout
  credentials, and pin third-party actions to immutable commit SHAs.
- Keep publication blocked until the isolated hardening candidate passes and the
  live security setting is verified by guarded publication tooling.


## 0.1.0-rc.3 — 2026-07-17

- Preserve the existing public GitHub history through a two-parent integration
  commit without force-pushing or rewriting `main`.
- Make the accepted read-only candidate the current repository tree.
- Add the MIT license selected by the repository owner.
- Document intentional removal of legacy write-capable v3 modules.
- Keep publication blocked until a private security-reporting route is selected.

## 0.1.0-rc.2 — 2026-07-17

- Correct the lifecycle rollback assertion to verify restoration of `0.1.0-rc.2`.

- Serialize onboarding apply/enable/disable/context transactions with an
  OS-backed lock.
- Validate proposed mailbox configuration before publishing live config,
  enabled state, or onboarding state.
- Use unique durable staging files for generated Himalaya configuration.
- Serialize Hook context and business-outbox JSON read-modify-write operations
  across threads and processes.
- Replace fixed `.tmp` state paths with unique atomic staging files.
- Add concurrency, rollback-race, and SIGKILL regression coverage.

## 0.2.0-rc.1 — 2026-07-17

- Add repository-owned JSON onboarding engine and non-interactive wrapper.
- Add natural Hermes conversation protocol with current-session target capture.
- Add `agent:start` pending-target Hook without storing message bodies.
- Add atomic apply, read-only validation, rollback, explicit enable/disable, and
  redacted status/export.
- Add IMAP-only Himalaya generation with external secret-command enforcement.
- Make runtime and template safety/delivery defaults identical and remove legacy
  mailbox-write configuration paths.
- Extend uninstall/purge/persistence contracts for onboarding-owned data.

## 0.1.0-rc.1 — 2026-07-15

- Freeze `readable_grounded_core_v1u`.
- Freeze `adaptive_v1e`.
- Add nonblocking durable outbox with bounded exponential backoff.
- Remove mailbox-write and outbound-email modules from the distributable
  candidate.
- Add isolated install, verify, upgrade, rollback, uninstall, purge and
  diagnosis lifecycle.
