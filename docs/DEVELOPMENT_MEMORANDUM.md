# Development memorandum

This document records non-negotiable engineering invariants and regression
history. It is intentionally separate from the product README.

## 2026-12-24 — Hermes v1.1.0 compatibility (0.26.3)

- `requires_hermes` is `>=0.21.3,<1.2` after validating against the official target `nousresearch/hermes-agent:v1.1.0-desktop@sha256:c234f5a10c9d99f66b17183dc464346e05b96a2b484d1b30a1cf5e1cda9cd1c8` (Hermes Agent v1.1.0, upstream `064c0c9d`, Python 3.14.9): `hermes plugins validate --json` ok=true (15/15 checks including security scan safe); `hermes plugins doctor --ci` rc=0 (runtime discovery, manifest parsing, import, registration); isolated `HookRegistry` discovery loaded `hermes-email-watchdog` for `gateway:startup`, `agent:start`, `message:inbound`; `gateway:startup` emitted with `HERMES_EMAIL_WATCHDOG_ENABLED=false` produced disabled status and inbound-bridge-missing status as expected; fake-adapter `_send_channel` delivery succeeded with `_delivery_source=hermes-email-watchdog` and `_delivery_id=smoke-1`; full suite inside the v1.1.0 image passed 69 files / 803 cases / 0 skipped.
- Test portability invariant: keepalive ownership tests must derive the mismatched uid from the fake store owner (for example `owner + 1000`), never hard-code 10000. The Hermes container runs as uid 10000, so a hard-coded 10000 can make the "mismatched owner" test pass only on developer machines with a different uid.
- Known forward risk: Hermes v1.1.0 release notes say existing `register(ctx)` plugins keep working and old internal plugin imports such as `hermes_state` work through v1.2 and are removed in v1.3.0. `plugins validate` currently emits a private core imports warning for `hooks/hermes-email-watchdog/handler.py:1235 gateway.run._gateway_runner_ref`, `scripts/email_delivery.py:1106 hermes_time.get_timezone_name`, and `scripts/email_llm.py:52` / `scripts/email_semantic_engine.py:1035 agent.auxiliary_client.call_llm` + `extract_content_or_reasoning`. These warnings are not new to v1.1.0 and the v1.1.0 smoke exercises `_gateway_runner_ref` delivery; plan migration to public SDK/ctx APIs before Hermes v1.3.

## 2026-12-18 — GitHub Actions run-failed notifications are silent (0.26.1)

- Operator instruction (2026-12-18): `GitHub 的 run failed 邮件以后静默掉，不推送`. GitHub Actions `Run failed` / `PR run failed` notifications are audit-only and must never produce a push. Keep the read-only record (`push_status=suppressed` on the production route, `skipped` on the legacy route), classification, summary/card and facts for audit; do not drop or mutate mailbox state.
- Fast path `email_fast_path_github` (VERSION 2) sets `notification.should_notify=False` for matched failures. Because fast path can be disabled, a module can be disabled, an email can carry attachments, or the durable LLM route can choose to notify, the delivery layer also applies a hard sender+subject gate (`email_fast_path_github.is_run_failed_notification`: `notifications@github.com` and `[repo] (PR )?Run failed: … (sha)`) on every route. Non-failure GitHub mails (PR comments/reviews, other subjects) and other senders are not suppressed by this rule.
- Gold regression documents the policy mismatch as `policy_github_silent` (historical gold rows had `should_notify=true`). Tests cover fast-path suppression, LLM-route suppression with attachments, and sender/subject matching (`tests/test_email_fast_path.py`).

## 2026-12-19 — Scanner-hardening invariants (0.26.2)

- Secret-reader onboarding must never suggest or generate a command that dumps all environment variables. POSIX `secret_env` generates exactly `sh -c 'printf %s "$VAR"'` with one uppercase variable name; `_validate_secret_command` accepts this only by exact regex before the allowlist check. Other `sh -c` forms are rejected. Legacy full-environment command forms are not allowlisted; regenerate affected configs with onboarding or use a supported secret manager (`pass`, `gopass`, `secret-tool`, `op`, `bw`, `security`, PowerShell user-env reader).
- CI and optional dependency guidance pin exact versions (`tzdata==2025.2`, `tomli==1.2.3`); do not reintroduce floating `pip install` commands in scripts or CI.
- Keep Unicode/byte handling explicit and readable (literal CJK range characters or named `chr` code points; `bytes.fromhex` for binary magic) rather than long `\uXXXX`/`\xNN` chains. Scanner-triggering legitimate subprocess calls and prompt-injection regression fixtures remain documented for operator review; do not hide them via dynamic lookups or scanner evasion.

## 2026-12-18 — Agently keepalive must preflight ownership and retry fast (0.26.0)

- The watchdog owns Agently OAuth keepalive (`email_agently_keepalive.tick`), default 12h refresh for canonical workspace `hermes`. It was present and working, but a 2026-12-17 verification ran `docker exec ... agently-cli +me` as the container default `root`; `+me` auto-refreshed and rewrote `bootstrap_token.enc` as `root:root 0600`. The gateway runs as `hermes` (uid 10000); keepalive then got `credential_store_unwritable` (permission denied) on 2026-12-17 22:41 and 2026-12-18 10:42. Because failures retried only after 12h and permission errors were treated as generic transient failures (2 consecutive), the alert did not fire until 10:42, and the refresh token subsequently failed with `invalid_grant` (user completed a new OAuth login on 2026-12-18 22:16).
- Invariants: every tick (watchdog scans about every 45s) runs a cheap local `inspect_store` preflight (stat ownership/mode and read/write access only; never reads token content or makes network calls). If existing canonical paths are owned by another uid than the current process or are not accessible, do not invoke `agently-cli`; record `credential_store_unwritable`/`ownership_drift` and alert immediately once per failure cycle. This also refuses a root-forced manual tick against a `hermes`-owned store.
- Scheduling: after any failure, `_is_due` retries after `retry_minutes` (default 15, range 1–240) instead of `interval_hours`; a fixed local ownership/permission issue retries on the next scan. `invalid_grant`, `credential_store_unwritable` and `ownership_drift` alert immediately (edge-triggered); transient timeout/transport errors still need two consecutive failures. Success clears `alert_id` and `consecutive_failures`; recovery sends no separate notification.
- Operational rule: run every `agently-cli` command (`auth login`, `auth refresh`, `+me`, even `auth status`) as the service user with its canonical HOME/workspace (container: `docker exec -u hermes -e HOME=/opt/data -e AGENTLY_WORKSPACE=hermes ...`). `auth status` only reports stored fields and can be a false positive; use real `auth refresh`/`+me` for validation. Never keep parallel writable credential stores; only `hermes` is canonical.

## 2026-12-17 — Direct-IMAP transient failure must not double-spend login budget (0.25.1)

- When a direct-IMAP account raises a transient transport/TLS error
  (`SSL: UNEXPECTED_EOF_WHILE_READING`, timeout, reset/refused, tls handshake
  eof, stream error, …), `email_watch.check_account` surfaces the failure to
  the existing per-account failure debounce/alert path and does NOT fall back
  to the himalaya CLI on the same endpoint. Each himalaya invocation charges
  `login_budget.json`; the 2026-12-16 Gmail tunnel outage showed the fallback
  burning 2 logins per scan (60/h exhausted) and blocking automatic reconnect
  after the tunnel recovered. Non-transient direct-IMAP errors keep the
  himalaya fallback. Covered by `tests/test_email_direct_imap_fallback.py`.

## 2026-12-16 — Agently credential keepalive is owned by the watchdog (0.24.0)

- The watchdog hook loop owns periodic Agently OAuth keepalive
  (`scripts/email_agently_keepalive.py`, `agently_keepalive` config block,
  default-on, `interval_hours=12`, workspaces `["hermes"]`).
  It runs `agently-cli auth refresh` per workspace with an explicit
  `AGENTLY_WORKSPACE` and without `HERMES_SESSION_ID`, so the canonical
  Hermes HOME + `hermes` workspace credential store is the single writable
  primary path. Other workspaces can be added explicitly, but are not kept
  as parallel writable credential stores by default (on 2026-12-16 a new
  device login for the same Agently account was observed to coincide with
  the other workspace's refresh token turning invalid_grant).
  The CLI is only a credential control-plane call: no Agently mail transport
  is re-introduced (the dead-transport test allowlists this one module).
- A missing CLI or a never-logged-in workspace is silent and writes no state.
  Definitive failures (`invalid_grant`, or credentials lost after a healthy
  state) alert once per failure cycle through the durable notification outbox;
  transient timeout/transport errors alert only after two consecutive
  failures. Recovery clears the alert state; a later failure is a new cycle.
  Alert text/metadata never include token values; state lives in
  `agently_keepalive.json` under the plugin state root and is summarized in
  `status.json` (`agently_keepalive`).
- Keepalive tests inject a fake `runner`/`base_env` and a temporary state file;
  an absent CLI returns before touching state.

## 2026-12-16 — Deterministic fast path (enabled by default since 0.23.0)

- The fast path (`scripts/email_fast_path.py` + `email_fast_path_*` modules)
  is an evidence-bound registry in front of the durable semantic route. Since
  0.23.0 it is enabled by default
  (`notification.fast_path.enabled=true`, all modules on) after the operator
  approved the gold regression report on 2026-12-16; disabling it
  (`enabled=false` or a per-module `false`) restores the previous all-LLM
  route without a code change.
- Modules are pure and evidence-bound. A module may only fire when its
  preconditions match exactly (sender family, subject/body evidence format,
  no attachments); otherwise it returns None and the existing LLM route runs.
  Exceptions, invalid schema drafts and disabled modules degrade to
  `matched=False`; they never break delivery.
- A fast-path match is a terminal decision: it replaces both the semantic
  model call and the editorial review, and its `notification.should_notify`
  is honoured directly by the delivery route (not re-derived by the
  conservative suppression policy). Delivery must render the module's
  deterministic gold-style card template (structured heading, bullet facts,
  `快捷操作` links) under the canonical card chrome and interaction guidance,
  persist `decision_source="fast_path"` / `model="fastpath"`, and keep the
  one-bubble-per-email and read-only mailbox invariants. Fast-path cards never
  fall back to a generic "邮件摘要" paragraph card when the module provides a
  template. Verification-code cards wrap the code in a fenced code block so
  the recipient can tap-copy it from the WeChat push (0.23.2).
- Fast-path decisions own only fields with deterministic gold: category,
  content_mode, should_notify, action/deadline/risk/attachments/reminders
  policy values and fact-preserving template summaries. Where historical
  gold is non-deterministic (GitHub CI importance/action, Google sign-in
  content_mode/risk, verification-code risk/deadline-era policy) the module
  uses the documented majority/policy value and the regression report lists
  every differing row with evidence; unexplained mismatches are errors.
- Gold defects are never reproduced: anti-fraud education mail must not
  become a code card, tax-invoice check codes (`票据校验码`) and phone/amount
  numbers must never be extracted as verification codes, and meaningless
  editorial artifacts (`Please do` actions, deadlines equal to a workflow's
  own finished timestamp) are deliberately dropped.
- Verification-code routing is sender-agnostic since 0.25.0. Registered
  provider profiles (Binance critical, Bybit high, npm high, OpenAI normal,
  USTC critical) keep their deterministic service identity and importance
  tier; any other sender matches the generic policy (importance high,
  service from_name or sender) only when `extract_code` yields a grounded
  code AND the mail carries explicit verification-code intent
  (`_KW_RE`/`_VC_INTENT_RE`). The extractor is generic and multilingual and
  is covered by negative fixtures (anti-fraud, promotional coupon, invoice,
  phone, currency, year, link-only, stopword mixed-case) and multi-provider
  format fixtures. Generic no-digit codes are accepted only as an explicitly
  anchored mixed-case token (5–8 chars, not a stopword). Historical gold
  mislabels of clear code mails (`unknown_needs_llm` / `summary_only` /
  low-or-normal importance for non-registry senders) are documented
  `gold_noise_vc_*` rules; the code-less Bybit binding notice and the
  anti-fraud reminder remain required negative cases. Cross-message dedupe
  is not applied; one visible notification bubble corresponds to exactly one
  email action.
- Sender binding audit (0.25.0): the other four fast-path modules remain
  bound to their exact service senders (`notifications@github.com`,
  `no-reply@accounts.google.com` / `noreply-accounts@google.com`,
  `support@npmjs.com`, `service@service.citiccard.com`). A full scan of the
  2398-row corpus found zero same-family mails from other senders; loosening
  those checks would add false-positive risk without coverage gain.
- The dead pre-0.14 `notification.fast_lane_enabled` config key must not
  linger next to `notification.fast_path`: `migrate-current` and config
  sanitize drop it (with backup + atomic write) while preserving every live
  setting.

## 2026-12-16 — Hermes v1.0.4 compatibility

- `requires_hermes` is `>=0.21.3,<1.1` after validating against `nousresearch/hermes-agent:v1.0.4` (upstream commit `3158e0779add`): `hermes plugins validate --json` OK, `hermes plugins doctor --ci` OK, the full plugin suite passes inside the v1.0.4 image (66 files / 727 cases), and the gateway hook loads and emits `gateway:startup` via the v1.0.4 `HookRegistry`.
- v1.0.4 moved the Weixin platform adapter out of core into the official `hermes-weixin` plugin (not bundled in the v1.0.4 image). The plugin's `weixin` delivery target therefore needs the platform plugin installed on v1.0.4; this is a deployment dependency, not a manifest gate.

## 2026-10-07 — Quoted-message actions are structured events

- Never infer Weixin quote order or parse a display string. The current user
  text is `text_item.text`; the quoted bubble is `ref_msg.message_item`.
- Channel integration must publish a platform-neutral `message:inbound` event
  only after refreshing the inbound Context Token and resuming durable FIFO.
- Email Watchdog consumes that optional event but channel plugins must not
  import, require, or special-case Email Watchdog.
- `message:inbound` identity contract `message-inbound-v1` (coordination ID
  `IF-wechat-email-inbound-v1`): emitters with identity fields must send
  `emitter="hermes-wechat-enhance"`, `emitter_version` (read from plugin.yaml
  at runtime) and `contract="message-inbound-v1"`. Email Watchdog gates explicit
  mail commands: `< 3.5.6` or unknown contract/emitter gets a handled hint;
  legacy contexts without all three fields keep `handled` commands working but
  never receive `rewrite` (`@原文` + question needs >= 3.6.0). Non-explicit chat
  and unauthorized events return None. Contract SSOT is hermes-wechat-enhance
  `docs/DEVELOPMENT_MEMORANDUM.md`; startup dependency health is recorded in
  `status.json` -> `inbound_bridge` (missing / present + version).
- An email deadline is evidence, not authorization. Store an inert candidate;
  create active reminders only after exact user intent (`@提醒` or selected
  numbers). Date-only deadlines mean 09:00 in the Hermes profile timezone.
- A reply is a two-phase operation. Preserve all text after the first `回复`
  newline byte-for-byte (apart from newline normalization), append only the
  configured mailbox signature, render a draft, then require `确认发送` quoted
  against that draft.
- Reply only to the sender. Block no-reply/automated/high-risk destinations.
  Every action is paired-user gated, restart-safe, and idempotent.
- One visible notification bubble must correspond to exactly one email action.
  Polling may discover many messages, but each is stored, retried, attributed,
  and sent as a separate outbox entry with only its own attachments and model
  provenance. Never ask the user to disambiguate a batch bubble that the system
  itself created.
- Serialize action-state transitions with a cross-thread and cross-process
  lock. Duplicate or concurrent inbound delivery must produce one reminder
  activation or one confirmation transition, not repeated side effects.
- Consumers must require the channel contract's explicit `authorized: true`;
  a syntactically valid Hook event is not authorization.
- `safety.outbound_email_enabled` must describe the real configured transport
  capability. Its default is false; when confirmed replies are enabled it is
  true, while `mailbox_read_only` and `mailbox_mutation_enabled=false` continue
  to describe monitoring and mailbox-state behavior. Never publish a config
  whose safety flags contradict what runtime code can do.
- Himalaya's generated reply template may inject its own signature and quoted
  original. Keep its addressing/thread headers, but replace the entire body
  with the already reviewed Watchdog draft before `template send`; otherwise
  “verbatim body plus one configured signature” is not true in production.
- Before transport, persist a draft as `transmitting`. If a send times out or
  the process dies after handoff, fail closed as `delivery_uncertain` and never
  retry automatically; the user must inspect Sent mail. Avoiding duplicate
  external email is more important than pretending an ambiguous timeout failed.

## 2026-10-05 — Evidence-bound actions and real model fallback

### Incident

A Springer Nature review invitation contained a valid accept/decline URL in the
source cache and link table, but the delivered notification mentioned the action
without exposing the URL. The same card contained `please decli`, a word cut in
the middle.

The failure had three independent causes:

1. The configured semantic model completed, but both editorial model aliases
   returned HTTP 403. The pipeline then treated deterministic composition as if
   it were an equivalent semantic model fallback.
2. The deterministic link selector used an incomplete list of action verbs.
   Because accept/decline was absent, it discarded valid source evidence.
3. Action-quote extraction truncated the source to 4,000 characters before
   inspecting its last line, making the artificial boundary look like prose.

### Required architecture

- Models own open-ended meaning: classification, usefulness, action intent,
  importance, deadline interpretation, and presentation judgment.
- Runtime code owns evidence, safety, and execution: source identity, stable
  link IDs, attachment identity, credential boundaries, idempotency, and actual
  delivery/reminder receipts.
- Source URLs are never copied from model output. Every source URL receives a
  stable `link_N` ID. A model may select only display-safe IDs; the runtime
  resolves those IDs back to the original URL.
- Link safety is structural. Tracking wrappers, unsubscribe/preferences, and
  mail-chrome actions may be hidden. Business usefulness must never depend on a
  finite verb/category allowlist.
- Explicit plugin model aliases are preferences, not ownership of provider
  routing. Attempt the explicit primary, then explicit fallback, then an empty
  model request that delegates to Hermes' current live route. Never scrape a
  provider's error response to invent another alias.
- Deterministic rendering is not a semantic model fallback. If every model route
  fails, emit a visibly degraded evidence-preservation card containing sender,
  subject, source time, bounded source excerpt, all structurally safe source
  links, and attachment status. State that action, deadline, and importance were
  not inferred.
- Editorial rewriting may improve prose but may not remove verified evidence or
  weaken source provenance.
- Input truncation must not promote a synthetic cut boundary into user-visible
  content. Extraction operates on the bounded full semantic source, and tests
  must cover words crossing the former 4,000-character boundary.

### Mandatory regression coverage

- A review invitation preserves its source accept/decline link without a
  hard-coded accept/decline rule.
- Unsafe opt-out/tracking links cannot be selected by model-provided IDs.
- Missing model link selection on an actionable message retains all structurally
  safe source links under neutral labels.
- Semantic and editorial paths both attempt explicit primary, explicit fallback,
  then Hermes default routing.
- Complete model-route failure produces the transparent evidence card and never
  enters the legacy semantic formatter.
- The historical incident message can be replayed locally without network
  delivery, preserving the invitation URL and never emitting a truncated word.

### Release and production rules

- Do not deploy from a dirty or untested tree.
- Invalidate cached semantic decisions whenever the evidence contract changes.
- Before production replacement, record the current status and hashes and create
  a rollback copy of plugin, Skill, Hook, configuration, outbox, seen state, and
  databases (including SQLite WAL/SHM state or consistent database backups).
- Never replay a historical email over a real notification channel during an
  upgrade unless the user explicitly authorizes it.
- Verify behavior, not merely file presence: scheduler running, Hook loaded,
  configuration preserved, historical dry replay correct, and no change to
  mailbox authentication or message-adapter code.

## 2026-10-05 — Portable path expansion during enable

Production recovery exposed a migrated configuration whose `paths.seen` value
was `$HERMES_EMAIL_WATCHDOG_STATE_ROOT/seen.json`. Runtime loading expanded it,
but the enable-time baseline check constructed a `Path` directly and attempted
to access a literal dollar-prefixed directory. Every lifecycle entry point must
apply the same portable path expansion contract. Upgrade acceptance must include
disable → restart → enable with an existing non-empty seen index and must prove
that no historical message is replayed.

## 2026-10-08 — Receipt time and native-quote action ownership

Notification chrome has one operational timestamp: mailbox receipt time. The
priority, category, and receipt time belong on one metadata row. Do not show a
second ``Date:``/sent timestamp or move either time into a separate prose row;
when a provider lacks server receipt time, the source sent time is only a
fallback for that single slot.

An available sender email address is equally immutable notification chrome.
A display name may be shown as `Name <address>`, but it can never replace the
address merely because the name equals or appears inside the address local
part. Envelope adapters normalize `addr`, `email`, `address` and mapping-shaped
sender fields through one identity module; intelligent, degraded and legacy
renderers must all use that canonical formatter. Models do not own sender
identity and may not abbreviate it.

Weixin native quotes are previews, not guaranteed full-message copies. Email
actions must accept an exact durable-message match or one sufficiently long,
unique normalized preview match. The same rule applies to reply-draft
confirmation. Never use “most recent email” or a short fuzzy snippet. If a
mail-shaped quote belongs to an old pre-action push or has fallen outside local
retention, consume the explicit mail command and explain that the source cannot
be safely restored; do not pass it to the conversational agent and never guess
the recipient. Multiple matches always fail closed.

The command namespace is exact: ``@回复`` starts a verbatim reply body on the
next line, and ``@转发 address@example.com`` starts a single-recipient forward
with an optional verbatim body on later lines. Both produce a durable draft and
require a separately quoted ``@确认发送``; ``@取消`` discards it. Forwarding must
use the mail client's native forward template so the original MIME/MML body and
attachments survive. Remove the client's implicit preface/signature, then add
only the user's explicit body and configured mailbox signature. With no body,
forward directly and add nothing.

Channel plugins may drop native quote metadata, so a leading ``@`` mail command
can arrive without a reference. It still belongs to Email Watchdog's namespace
and must be consumed with a safe “quote required” explanation. Never infer the
latest email. WeChat Enhance remains business-neutral: it only publishes the
generic event after Context Token refresh/FIFO handling.

## 2026-10-08 — Real transport contracts and mailbox identity

Unit mocks must not define a third-party CLI contract. Himalaya accepts simple
one-line templates as positional values, but complete multi-line MML reply and
forward templates must be supplied on standard input. Passing a whole template
as one argv item produces `cannot parse template` in the real v1.2 client even
when mocked calls appear correct. Regression tests must assert both that stdin
contains the complete template and that no user-authored body appears in argv.

Mailbox account labels are presentation values, not case-stable identifiers.
Every lookup of per-account signatures must normalize both the runtime label
and configured keys with Unicode-aware `casefold`; the signature content itself
must remain user-authored apart from newline normalization.

For production acceptance, creating a draft is insufficient. A newly created
draft must visibly contain the configured account signature, and an explicit
confirmation must traverse the real configured mail client successfully. A
failed or uncertain attempt must never be retried automatically.

## 2026-10-08 — Signature authoring is not wire formatting

Do not send a configured Markdown separator or authoring whitespace directly
as an email body. A leading dash-only line in a mailbox signature represents a
semantic divider: remove it from content, compact the signature fields below
it, and render it as a fixed-width HTML rule. The plain-text alternative uses a
Unicode rule rather than three literal dashes.

Confirmed replies are `multipart/alternative`: the text part remains usable in
plain clients, while the HTML part provides deterministic spacing and signature
layout in Gmail and Outlook. User-authored reply text remains unchanged in the
plain part and is HTML-escaped in the rich part. Because MML directives are
active inside template text, reject the reserved `<#` prefix rather than
silently rewriting it or permitting template injection. Draft previews must use
the same signature-layout semantics as the eventual wire message.

## 2026-10-08 — Terminal drafts, one signature path, and truthful recall

A draft remains an Email Watchdog object after it reaches a terminal state.
Quoting a sent or cancelled draft with ``@确认发送`` or ``@取消`` must produce an
idempotent state explanation; it must never fall through to Hermes and must
never repeat delivery. Delivery-uncertain drafts remain fail-closed. Success
notifications are durable addressable objects too, with recipient and subject,
so a quoted ``@召回`` can resolve the exact sent draft rather than a recent
message heuristic.

Reply and forward are different transports but not different identities. Any
outgoing message that has a user-authored body uses the same per-account
signature resolver and semantic signature renderer. A bodyless forward adds no
signature. Subject prefixing is idempotent: an existing ``Fwd:``/``Fw:`` or
``Re:`` must not be duplicated.

Recall is a provider capability, not an IMAP deletion. Never report success
unless the provider returns a verifiable recall result. Coremail recall is only
eligible for unread recipients in the same Coremail system and may require a
Webmail-only operation. External recipients and transports without a recall
adapter receive the truthful capability result and safe next action. Repeated
recall commands record and return their result without inventing state.

User-facing failures must describe the current action only. Do not expose
development-history wording such as “the system will not guess the latest
mail”, internal match fields, or adapter debugging advice.

## 2026-10-20 — Check-failure signalling, installer permissions, and path-resolution invariants

A mailbox check failure is a signal to be shaped, not an event to surface on
every poll. Failures must be classified before any retry or alert decision.
Provider connection-cap markers (``too many simultaneous connections``,
``code: some(alert)``) are throttling: fail fast and never retry, because a
retry opens another session and deepens the cap. A non-cap transient blip
(TLS handshake eof, stream error, connection reset, timeout) earns exactly one
bounded retry of the canonical command after a short backoff — one additional
session, not a variant sweep. Unknown and configuration/CLI/parse failures keep
their existing behaviour (fail fast, or fall back to more variants for a
suspected config error). The retry must never apply to the send path, which
owns its own stdin contract.

Alerting is debounced, not immediate. A user-visible check-failure card is
emitted only after N consecutive same-signature failures for that account, and
is then suppressed by a cooldown. A signature change — a genuinely new failure
class — bypasses both the consecutive gate and the cooldown so a new outage
surfaces at once. Success resets the consecutive streak but must not erase the
cooldown timestamp; clearing the whole entry on success re-arms a flapping
connection and re-alerts on every fail-after-success. Per-account state is
independent, and every threshold is environment-tunable rather than a hardcoded
magic number.

Regression history: an earlier fail-fast hardening removed an incidental
"try every variant on any failure" loop that had been masking single-poll
blips, so alert frequency rose; combined with success wiping the cooldown
entry, a flapping mailbox re-alerted on each cycle. The class-split bounded
retry plus the consecutive-and-cooldown debounce above is the fix.

The installer must leave the runtime user able to read the plugin. The active
runtime identity has no supplementary groups, so any directory it must traverse
has to be world-readable-and-executable. An installer that re-extracts source
from an archive must normalize directory modes (0755), never preserve the
developer working tree's restrictive umask modes (e.g. 0770 owned by a foreign
uid:gid). A 0770 installed directory blocks the runtime user as "other"; the
per-poll module reload then fails with ``spec not found`` and the scheduler
stops silently while the container still reports healthy. The state root is the
security boundary (owner-only, 0700); the code subtree beneath it can and must
be world-readable. Verify the runtime uid can read the installed source before
restarting, and treat that check as a mandatory post-install gate — a mode
normalization applied by hand is not durable across the next archive
extraction, so the installer itself owns the fix.

Deployment must refresh the active hook, not merely the source tree. The
gateway loads the hook handler from a dedicated active-hook directory that is
resolved ahead of the source/skills directory. Copying source into the plugin
directory updates importable modules but leaves the active handler stale, so
handler-level fixes never take effect and the install manifest drifts from
reality. Only the canonical installer refreshes the active handler, rewrites
the manifest (recording the installed handler digest so staleness is
detectable), runs the idempotent config migration, and preserves user state.
Use it for any change to the files that are not on the hot-reload path; a bare
source copy is acceptable only for hot-reloaded modules and still requires the
permission gate above.

Path resolution must never fall back to a literal unexpanded variable name.
When the state-root environment variable is unset, resolution must fail fast or
use a fully expanded default — never the literal ``$VAR`` text. A literal
fallback silently creates a parallel junk state tree the moment the runtime
environment is absent (for example during a bare diagnostic import), and the
stray database is then mistaken for real state. This is a split-brain hazard,
not a cosmetic one.

## 2026-10-20 — Multi-platform support and verification contract

Email Watchdog is a portable Python plugin plus a hook handler loaded by the
cross-platform Hermes core. It must install, onboard, run, and be verifiable on
four deployment targets, and a release must state honestly which were verified.

### Supported targets

- Docker/NAS (Linux container). The gateway is supervised by the container init
  (s6-overlay on the reference NAS); the plugin is installed into the profile
  plugins directory and its hook activated. The runtime identity may have no
  supplementary groups, so the installer must normalize directory modes to 0755
  (see the installer-permissions invariant above). Himalaya is a Linux binary.
- Linux native. Hermes runs directly on Linux; the POSIX code paths are active
  (`fcntl` locking, SIGTERM-then-SIGKILL graceful Himalaya shutdown). Himalaya is
  a Linux binary.
- Windows via WSL2. WSL2 provides a real Linux kernel, so it executes the same
  code paths as Linux native. It is verified as a thin environment smoke layered
  on the Linux target — scheduler/systemd availability, `/mnt/<drive>` path
  translation, ext4 case-sensitivity, and no dependency on host-Windows tools —
  not as a separate full matrix.
- Windows native (Hermes desktop). The `os.name == "nt"` paths are active:
  `himalaya.exe` resolution (plus `HERMES_EMAIL_WATCHDOG_HIMALAYA_BIN` and
  `shutil.which`), `portable_lock` via `msvcrt` byte-range locking rather than
  `fcntl`, no POSIX signal semantics, and `os.chmod(0o600)` is not a security
  boundary (confidentiality relies on NTFS ACLs, not mode bits). There is no
  POSIX shell, so installation and onboarding must go through the Python CLI.

### Hermes-driven install and onboarding is the cross-platform contract path

- The canonical, platform-independent install/enable path is the Hermes plugin
  CLI (`plugin_cli.py`): `install-runtime`, `himalaya-install --yes`, `setup`,
  `onboarding-plan`, `onboarding-apply`, `doctor`, `run-once`, `enable`,
  `disable`, and `uninstall-runtime`. Hermes core must be able to install the
  plugin and drive the onboarding/configuration bootstrap conversationally on
  all four targets without a POSIX shell.
- `install.sh`, `upgrade.sh`, `verify.sh`, `uninstall.sh`, and `purge.sh` are
  POSIX convenience wrappers for the Docker, Linux, and WSL2 targets. They must
  never be a hard dependency of Windows-native install or onboarding.
- Himalaya provisioning must use the vetted, checksum-pinned asset table (which
  includes windows/x86_64, darwin, and the Linux architectures) through
  `himalaya-install`; never `curl | sh` and never an unvetted binary. A target
  with no vetted Himalaya asset must fail closed with a clear message.
- The onboarding engine is single (`email_onboarding.py`): conversational and
  non-interactive flows share `status/plan/apply/validate/enable/disable` and
  must produce identical configuration hashes on every target.

### Verification matrix

- Code-level portability must be verified continuously on both an Ubuntu runner
  and a Windows runner. The Ubuntu leg runs `scripts/ci.sh` and
  `tests/test_repository_lifecycle.sh` plus the full `tests/run_suite.py`. The
  Windows leg runs the Python suite on `windows-latest`, skipping only the
  POSIX-only concurrency/signal cases by platform. The Windows-native unit tests
  (`test_windows_himalaya_paths.py`, `test_windows_secret_reader.py`,
  `test_plugin_cli_portable.py`, `test_hook_portable_import.py`) must actually
  execute on a Windows runner, not only be simulated from Linux by parameter
  injection.
- Docker/NAS is verified by the fresh-container installation from the real tag
  plus the runtime-uid readability gate.
- WSL2 is verified by the thin environment smoke described above; its full
  matrix is inherited from Linux native.
- Windows-native Hermes-desktop end-to-end (Hermes-driven install, onboarding,
  enable, and one read-only poll) must be verified on a real Windows host before
  a release claims that target. Where CI cannot provide a Hermes desktop, this is
  a documented manual acceptance with retained evidence.

### Claims and degradations

- A release must state exactly which targets were verified and by what means
  (CI-automated versus manual-with-evidence), and must not imply a target is
  accepted when only its code paths were unit-simulated from another OS.
- POSIX-only behaviors that legitimately cannot run on Windows (SIGTERM grace
  shutdown; `0600` as a confidentiality boundary) must be enumerated as Windows
  degradations together with the Windows-safe alternative or the documented
  limitation.
