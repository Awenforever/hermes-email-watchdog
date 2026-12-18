# Deterministic fast path

> Reader: maintainers and reviewers of `hermes-email-watchdog`.
> Purpose: design, gold evidence and operating contract of the deterministic
> fast-path router (`scripts/email_fast_path.py`).
> As of 2026-12-16 (release 0.23.2), the fast path is implemented,
> gold-validated and **enabled by default** (`notification.fast_path.enabled=true`,
> all modules on). Fast-path cards render deterministic gold-style module
> templates under the shared chrome, and the delivery model tag is the short
> `fastpath`. The operator approved the default-on setting and the production
> rollout after reviewing the gold regression report; set `enabled=false` (or
> a per-module `false`) to restore the LLM route.

## 1. Why

Every pushed notification currently pays for two model passes (semantic
decision + editorial review). Measured on the production corpus, model
analysis dominated end-to-end latency for short-lived mail: a verification
code that was fetched 9 s after arrival was analysed at +75 s and finally
delivered with a batch 6 m 35 s later, after the code had expired (project
E13); controlled verification-code probes averaged ~60 s, of which 47–58 s was
model time (project E25). At the same time, most production mail volume is
structurally repetitive and was historically decided with the same output
every time. The fast path restores a deterministic route for exactly those
families — as an evidence-bound module registry that replaced the removed
0.13-era regex lane (`1ad7e82`), which was removed because it hard-coded
categories for *all* mail and could misfile what it did not enumerate.

## 2. Data sources and coverage

The gold analysis uses a read-only snapshot of the production data root
(`hermes-v0213-gateway`, plugin 0.22.8, snapshot taken 2026-12-16 ~19:34
+0800). The snapshot lives outside the repository; only aggregate numbers
and rule descriptions are published here.

| Source | Rows | Notes |
|---|---|---|
| `email.db` → `messages` | 2398 | 3 accounts: 163=1392, Gmail=758, USTC=248; `date_seen` 2026-09-25 → 2026-12-16; `push_status`: pushed 2200, suppressed 178, pending 18, skipped 2 |
| `learning/email_learning.sqlite` → `semantic_observations` | 2200 | full SemanticDecisionV2 per pushed message: llm_validated 2115, conservative_fallback 79, fast_lane 2, empty 4; maps to 2177 unique (account, uid) slots (23 duplicate message-key variants across older/newer key formats) |
| `learning/email_learning.sqlite` → `message_decisions` | 2407 | `decision_json.delivery.notification_text` = rendered card text for 2223 messages |
| `outbox.json` | 200 | delivered cards for 2026-12-15 23:51 → 2026-12-16 19:33 + `mail_actions` metadata |
| `email_cache/` | 200 | full original bodies of the newest 200 messages (2026-12-15/16) |
| Read-only IMAP mailbox scan | 14635 headers, 1585 bodies | all three INBOXes (USTC 1963, Gmail 7239, 163 5433); headers for every message; bodies fetched with `EXAMINE` + `BODY.PEEK[]` only (no flags changed) |
| Additional read-only body fetch | 1735 + 137 | every corpus message missing a body, plus the unprocessed verification-code-like mailbox mail |

Body coverage for the historical corpus is therefore 2398/2398 (200 from
`email_cache`, 2198 from the read-only mailbox fetch; 9 bodies are empty in
the source mail).

### 2.1 Pipeline eras in the corpus

The corpus spans several pipeline generations, which matters for "what is the
gold":

* **LLM semantic era** (`intelligent_v2`, semantic decision_json present,
  `decision_source=llm_validated`): the conformance slice. 2080 mapped rows
  (2079 pushed + 1 skipped), plus 12 pending LLM rows excluded from
  comparison.
* **Legacy era** (no semantic observation; older renderer/rule schema such as
  `code_extraction`, `adaptive_v1e`): 215 rows, plus 2 `fast_lane` rows.
* **Failover placeholders** (`decision_source=conservative_fallback`): 79
  rows — the model failed at the time, so the pipeline emitted the
  conservative evidence card. These are *not* LLM judgments.
* **Pending / skipped**: 18 pending (not delivered at snapshot time) and 2
  skipped; the 4 rows with an empty semantic source are counted as "other".

The regression harness classifies every row into one of these buckets before
comparing anything.

## 3. Historical email types (Top N) and routing recommendation

`final_category` distribution in `messages` (2398 rows):

| Category | Count | Share |
|---|---|---|
| system_automation_notice | 1621 | 67.6% |
| academic_report_digest | 196 | 8.2% |
| newsletter_marketing | 121 | 5.0% |
| account_security | 84 | 3.5% |
| personal_or_general | 74 | 3.1% |
| academic_alert_digest | 68 | 2.8% |
| invoice_receipt | 52 | 2.2% |
| account_status_notice | 44 | 1.8% |
| verification_code | 40 | 1.7% |
| personal_task | 19 | 0.8% |
| unknown_needs_llm | 14 | 0.6% |
| other | 12 | 0.5% |
| school_notice | 11 | 0.5% |
| academic_opportunity_call | 10 | 0.4% |
| meeting_event | 9 | 0.4% |
| paper_manuscript_feedback | 8 | 0.3% |
| research_feedback_thread | 6 | 0.3% |
| (none) | 5 | 0.2% |
| task_deadline | 3 | 0.1% |
| data_download_order_notice | 1 | 0.0% |

Top sender families and the routing decision:

| Family (sender pattern) | Rows | Dominant gold | Decision |
|---|---|---|---|
| GitHub Actions `Run failed …` (`notifications@github.com`) | 1264 | system_automation_notice; normal/low split 694/519 | **Fast path** `github_actions`; since 0.26.1 `should_notify=false` (silent audit only, never pushed) |
| GitHub Actions `PR run failed …` | 31 | system_automation_notice; low 29 / normal 2 | **Fast path** `github_actions`; since 0.26.1 `should_notify=false` (silent audit only, never pushed) |
| GitHub reply threads (`Re: […]`) | 44 | system_automation_notice / personal / research | LLM (free-form threads) |
| npm `Successfully published …` (`support@npmjs.com`) | 315 | system_automation_notice / low (284/287 llm rows) | **Fast path** `npm_publish` |
| npm account notices (token/2FA/OTP) | 8 | mixed categories | LLM (OTP goes through `verification_code`) |
| Google Scholar alerts (`scholaralerts-noreply@google.com`) | 215 | academic_report_digest 143 / academic_alert_digest 68 | LLM (digest content) |
| Google security alerts (`no-reply@accounts.google.com`) | 32 | account_security / high 28 | **Fast path** `google_account` |
| Google account data sharing (`noreply-accounts@google.com`) | 9 | account_security / low | **Fast path** `google_account` |
| CITIC daily transaction summary (`service@service.citiccard.com`) | 14 | invoice_receipt / low (14/14) | **Fast path** `citic_daily` |
| Bybit security / codes / marketing | 32 | account_security 17, newsletter 7, verification_code 4 | **Fast path** only for the code profile; rest LLM |
| Binance status / security / codes | 18 | account_status_notice 9, verification_code 5, account_security 4 | **Fast path** only for the code profile; rest LLM |
| OpenAI (`tm.openai.com`/`email.openai.com`) | 14 | newsletter 10, status 2, verification_code 1 | **Fast path** only for the temporary-code profile |
| Synthetic test senders (`*@agent.qq.com`, self-sent Gmail/163) | ~177 | mixed; test traffic | LLM (gold importance is non-deterministic) |
| Academic publishers (Springer/Elsevier) | 32 | academic_opportunity_call / paper feedback / newsletter | LLM |
| Marketing SaaS (LinkedIn, Adobe, Descript, Steam) | 30+ | newsletter_marketing / low, suppressed | LLM (policy already suppresses silently) |
| Remaining (`other` 124, USTC domain 39, …) | — | mixed | LLM |

### 3.1 Gold stability findings

* **Stable families exist**: GitHub CI notifications are 100% `summary_only`
  with no action/deadline/risk/attachments; npm publish notifications are
  284/287 `system_automation_notice` + `low`; CITIC daily statements are 14/14
  identical in every field; Google data-sharing notices are 9/9 identical;
  registered provider verification codes are 10/10 stable on
  category/format/push/code/importance-tier, and generic content-anchored
  verification codes are stable on category/format/push/code (importance
  policy high with documented gold noise, see §5.4).
* **Some fields are not deterministic in the LLM gold** — identical input
  produced both labels, so no deterministic module can reproduce them:
  GitHub CI importance (694 normal vs 519 low, interleaved on the same day),
  GitHub `action.required` (39/1213 sporadic editorial live-actions), Google
  “new sign-in” `content_mode` (16 `summary_only` vs 8
  `summary_plus_original`), Google `risk.level`, verification-code
  `risk.level`, and verification-code `action.required` (6/10 — all with
  artifact descriptions, see §7.4). These are documented policy fields; the
  fast path takes the majority / current-pipeline value and lists every
  differing row in the regression report.
* **Gold defects** (historical gold contradicts the product contract) are
  documented individually: two LLM-validated GitHub rows labelled
  `unknown_needs_llm`; one editorial deadline equal to the workflow's own
  `Finished` timestamp; an anti-fraud notice mislabelled as a verification
  code with a code card (`USTC:1599727832`); a “Google Authenticator bound”
  notice labelled `code_card` with a code scraped from a tracking URL
  (`Gmail:6590`); verification-code action descriptions `Please do` or a
  truncated subject fragment.

## 4. Architecture

```
email_delivery.deliver_email (production route, durable lane)
        │
        ├─ email_fast_path.route(email, rule_result, analysis)
        │      ├─ settings(): notification.fast_path {enabled, modules{}}   (default on)
        │      ├─ module registry (import order, per-module boolean toggle)
        │      │      verification_code → github_actions → google_account → npm_publish → citic_daily
        │      ├─ first module that returns a match → decision draft
        │      ├─ email_semantic_schema.normalize_and_validate(decision, message_key, facts)
        │      └─ matched? semantic_meta(decision_source="fast_path", model="fastpath", llm_called=False)
        │
        ├─ matched  → skip analyze_email() and skip editorial review (decision is terminal)
        │             module card template (gold-style sections) → ensure_card_chrome → append_interaction_guidance
        │             _persist_delivery (analysis carries fast_path_module/fast_path_version)
        │             persist_production_observation (semantic_observations.decision_source="fast_path")
        └─ no match → existing durable semantic + editorial route, unchanged
```

Key properties:

* **Pure router.** `email_fast_path.route()` reads no mailbox/outbox/database
  and performs no network I/O. `prepare_delivery_semantics` (the concurrent
  pre-warm) calls the router first, so matched mail never triggers an LLM
  warm-up.
* **Fail-safe.** Any module exception, invalid schema, disabled module or
  missing dependency degrades to `matched=False`; the LLM route runs exactly
  as before. A fast-path match is final: its `notification.should_notify` is
  honoured directly (not re-derived by `should_push_notification`), and the
  editorial review is skipped. `route_reasons=["fast_path:<module>"]` and
  `result["fast_path"]` expose provenance to the delivery record.
* **Uniform module contract.** Each `scripts/email_fast_path_*.py` module
  exports `NAME`, `VERSION`, `MARKER` and
  `evaluate(email, features, facts, context) -> None | {decision, facts, reasons, confidence}`.
  The decision draft is a complete SemanticDecisionV2 (`schema_version=2`,
  `message_key`, classification/importance/notification/action/deadline/
  attachments/risk/reminders/memory_observation/evidence) and must pass
  `email_semantic_schema.normalize_and_validate` with the same deterministic
  facts as the semantic route (attachments present, attachment names, link
  inventory).
* **Config switch.** `notification.fast_path = {"enabled": true, "modules": {}}`
  in `email_config.DEFAULT_CONFIG` and
  `references/email_watchdog_config.template.json` (default-on since 0.23.0).
  `modules` maps module `NAME` → bool; an omitted name is enabled. Flipping
  `enabled` to `false` restores the previous all-LLM route without a code
  change.
* **No new side effects.** Modules never write mailbox state, never request
  reminders, never create schedules (`reminders=[]`, `deadlines=[]`), never
  produce replyable categories, and never emit `@回复` hints (all fast-path
  categories are in `_REPLY_BLOCKED_CATEGORIES` or replyable=false).

### 4.1 Module summary

| Module | `NAME` | Preconditions | Owned policy |
|---|---|---|---|
| `email_fast_path_code.py` | `verification_code` | registered provider sender + subject family + grounded code + no attachments, OR any sender with grounded code + verification-code intent + no attachments | `verification_code` / `code_card` / importance by provider (Binance critical, Bybit high, npm high, OpenAI normal, USTC critical) or `high` for the generic policy / `action.required=false` / no deadline / risk none |
| `email_fast_path_github.py` | `github_actions` | `notifications@github.com` + `[repo] (PR )?Run failed: … - … (sha)` + no attachments | `system_automation_notice` / `summary_only` / importance normal (policy) / `should_notify=false` (0.26.1 silent policy) / action false / no deadline |
| `email_fast_path_google.py` | `google_account` | `no-reply@accounts.google.com` `Security alert` (new sign-in, backup codes, app password, access grant) or `noreply-accounts@google.com` data sharing + no attachments | `account_security`; per-type importance/mode/risk (§4.2) |
| `email_fast_path_npm.py` | `npm_publish` | `support@npmjs.com` + `Successfully published <pkg>@<ver>` + no attachments | `system_automation_notice` / `low` / `summary_only` / `should_notify=true` |
| `email_fast_path_citic.py` | `citic_daily` | `service@service.citiccard.com` + subject `每日交易助手` + parsed date/amount + no attachments | `invoice_receipt` / `low` / `summary_only` / `should_notify=true` |

**GitHub run-failed silence (0.26.1, operator policy 2026-12-18):** matched GitHub Actions failure mails are audit-only and never pushed (`should_notify=false`); the delivery layer also suppresses the same sender+subject family on every route via `is_run_failed_notification` (fast path disabled/disabled module, LLM decision, attachments, or evidence fallback). The deterministic summary/card remains available as recorded evidence but is not sent. The gold regression explains the historical `should_notify=true` rows with rule `policy_github_silent`.

### 4.2 Field ownership: fast path vs LLM

| Field | Fast path (matched rows) | LLM |
|---|---|---|
| category, content_mode, special_card, original_policy | deterministic per module, validated against gold | everything else |
| importance | module/provider/type table (majority or policy value where gold is noisy) | everything else |
| should_notify | explicit `true` (terminal decision, honoured by delivery) | everything else |
| action.required / deadline / risk / attachments / reminders | fixed module policy (`false` / `false` / per-type or none / `none` when preconditions hold / empty) | everything else |
| notification summary | deterministic Chinese template built from parsed facts (repo/workflow/branch/sha/duration/jobs; code/validity/service; device/app/alert type; package/version/time/shasum; date/amount) | LLM prose for unmatched mail |
| headline/body card sections, quick actions | deterministic gold-style module card template (`email_fast_path.card_body`): heading, bullet facts with inline code, closing line, `**快捷操作**` links (GitHub `查看运行结果`, Google `检查账户活动`/`查看账户安全通知`); verification codes keep the composer code-card layout (`**验证码**` + `## \`code\``) | LLM + editorial review |
| code, service, validity, dedupe_key | verification-code facts (for audit/dedup) | — |
| memory/learning side effects | none written by the router; delivery still records learning/memory/observations with `decision_source="fast_path"` | unchanged |

### 4.3 Deterministic card templates (since 0.23.1)

Each module returns a `card` body built by `email_fast_path.card_body` (the
same `**发件人**`/`**主题**` block as the composer, never the model prose).
The delivery route prepends the shared chrome and appends the interaction
guidance, so matched mail keeps the historical gold card layout:

* **GitHub Actions** (`Run failed` on a branch; card kept for audit only, never pushed since 0.26.1):
  `**<workflow> 工作流运行失败**` followed by
  `仓库`/`分支`/`提交`/`耗时`/`结果`（`<job>` 作业失败，含 N 条注解）/
  optional `通过作业`, the closing `可查看运行结果以定位失败原因。`, and
  `**快捷操作** - [查看运行结果](run_url)`.
  `PR run failed` uses `**<workflow> 运行失败**` with one bullet per job
  (`失败/成功（N 条注解）`) and the PR title.
* **npm publish**: `**<pkg>@<version> 已成功发布。**` with `发布时间`
  (UTC + 北京时间), `发布来源 IP`, `包校验值（shasum）`.
* **Google security alert**: `**新登录提醒**` (device, recovery-copy note),
  `**两步验证备用码已生成**`, `**应用专用密码已创建**`,
  `**第三方应用访问授权**`; `**快捷操作**` carries `检查账户活动`
  (AccountChooser link from the mail) and `查看账户安全通知`.
  Data sharing: `**共享摘要**` with `应用` / `共享时间`.
* **CITIC daily**: `**<M>月<D>日交易汇总**` with `当日交易合计 **CNY X**`.
* **Verification code**: `**验证码**` + a fenced code block
  (` ```\n<code>\n``` `) so a WeChat recipient can tap the block to copy
  (0.23.2; historical composer gold cards used ``## `code` `` inline; the
  same fenced block is used by the composer's code-card branch).

The model tag shown under fast-path deliveries is the short `fastpath`
(module identity stays in `fast_path={module,version}` and
`normalization_repairs`).

## 5. Verification-code fast path (deep dive)

### 5.1 Inventory across all three mailboxes

* **Database gold candidates**: 40 `verification_code` final-category rows
  (Gmail 28, USTC 12, 163 0) plus 3 `unknown_needs_llm` rows that are
  actually code-bearing verification mails (Google recovery email, HeroSMS
  EN/CN confirmations). Since 0.25.0 the generic policy matches 38 of the 40
  final-category rows (all 38 with a grounded code) and all 3 mislabelled
  code mails; 1 legacy forwarded `Your Code - 922779` label+intent mail also
  matches (42 verification-code matches total). The only two unmatched
  `verification_code` rows are non-code negatives: the Bybit “authenticator
  bound” notice (no code in body) and an anti-fraud reminder mislabelled in
  gold.
* **Provider breakdown (DB)**: Bybit 4 (3 real code cards + 1 “authenticator
  bound” gold defect), Binance 5, OpenAI 1, npm 1, USTC 1 (legacy
  `code_extraction`), synthetic test senders 22 (test agent, self-sent
  163/Gmail), anti-fraud mislabel 1, non-VC code-like 8.
* **Mailbox-wide sweep**: header scan of all 14635 INBOX messages found 180
  verification-like headers — 43 already processed (above) and 137 older
  unprocessed mails (USTC 24, Gmail 36, 163 77) from ~30 services (Microsoft,
  GitHub, Warframe, Telegram, Twitter/Facebook, ORCID, giffgaff, vscloud,
  ToDesk, CCF, IEEE, Parsec, SimpleTex, W&B, HuggingFace, …). Their bodies
  were fetched read-only and categorized: 113 contain code context,
  12 link-only verification (“Verify your email address”), 4 tax-invoice
  check-code mails (must be rejected), 8 other/HTML-shell mails. These are
  historical unprocessed mail; the 0.25.0 generic content-anchored policy
  handles them without needing per-sender registrations.
* **Generic extractor coverage on those 113**: a code is extracted from 94;
  the 19 non-extractions are 12 link-only mails, 4 tax-invoice check codes
  (rejected by design), 3 “please open this URL in a browser” HTML-shell
  mails with no code in the text. No genuine code-bearing historical mailbox
  message is missed.
* The 22 synthetic test mails now route through the generic policy
  (`provider=generic`, importance `high`); their historical gold importance
  flips between high/low (one low probe, normal mislabels) and is documented
  as `gold_noise_vc_importance` in the regression report.

### 5.2 Extraction engine (`email_fast_path_code.extract_code`)

1. Mask URLs and e-mail addresses (tokens inside links never become codes).
2. Candidate tokens: 4–8 digit numbers, or 4–8 char alphanumeric tokens that
   contain both letters and digits (e.g. `7YCL9G`); an explicitly anchored
   mixed-case token without digits (e.g. `您的验证码 Lfgoyk`) is accepted
   only for 5–8 chars and never when it is a common stopword (`below`,
   `confirm`, `verify`, `email`, …).
3. Scoring: explicit `keyword … code` anchors (100) > `code:` label anchors
   (70) > keyword-window hits (45–55) > alnum window hits (50).
   Multilingual keyword set: Chinese simplified/traditional (验证码/校验码/
   安全码/认证码/确认码/登录码/动态码/动态口令/一次性密码/短信码/安全代码/
   驗證碼/認證碼/安全碼/確認碼), English (OTP, one-time password/code,
   verification code/pin, security/authentication/authorization/confirmation/
   login/sign-in/access code, passcode, temporary code, verify code,
   “use/enter/input this code”, “code to verify/confirm”), Turkish
   (`doğrulama kodu*`, `güvenlik kodu*`), German (`Bestätigungscode`,
   `Verifizierungscode`), French (`code de vérification`), Spanish
   (`código de verificación`), Russian (`код подтверждения`), Japanese
   (`認証コード`/`認証番号`), Korean (`인증번호`).
4. Rejections: 4-digit years (1900–2099), any candidate in a tax-invoice
   window (`票据|发票|税额|invoice…`), a promotional-coupon window
   (`优惠码|折扣码|优惠券|促销|满减|立减|coupon|promo|discount|checkout|
   shop now|buy now|% off`), currency amounts (`¥/$/CNY/USD` left or
   `元/CNY…` right), phone/hotline/contact/order/postal hints within 24
   chars, phone-shaped `digits-digits` groups (e.g. `0551-63600800`), and
   unanchored candidates without digits.
5. Deduplication: the same code value repeated inside one mail collapses to
   one candidate; `extract_code` returns the best-scored, earliest candidate.
   Cross-message dedupe is not applied: one notification bubble corresponds
   to exactly one email action (development memorandum invariant), and gold
   pushed repeated codes from distinct mails separately. `dedupe_key =
   sha256(account|provider|code)[:16]` is exposed in match facts for audit.

### 5.3 Validity parsing (`extract_validity`)

Returns `{kind: minutes|datetime|none, minutes, text}` from the multilingual
patterns: `有效期为/有效时长(为) N 分钟`, `N 分钟内有效`, `N 分钟/小时(内|后|之后)
(有效|过期|失效)`, `valid for/within N minutes`, `expires in N minutes`,
`N minutes valid`, Chinese numerals (`两小时后过期` → 120 min), plus explicit
deadlines (`有效期至 …`, `valid until …`, `在 2021-07-12 12:10:00 之前有效`).

### 5.4 Provider profiles and generic sender policy (since 0.25.0)

| id | sender match | subject family | importance | service label |
|---|---|---|---|---|
| `binance` | domain `ses.binance.com` | `^\[binance\]` | critical | Binance |
| `bybit` | domain `email-service.bybit.com` | `[Bybit]…(验证码|安全码)` | high | Bybit |
| `openai` | domain `tm.openai.com` | contains `验证码` | normal | OpenAI |
| `npm` | `support@npmjs.com` | `^\[npm\].*\botp\b` | high | npm |
| `ustc` | `id@ustc.edu.cn` | `新环境|非受信设备|验证码` | critical | 中国科学技术大学统一身份认证 |

Any other sender falls through to the **generic policy** (`provider=generic`):
the mail matches when `extract_code` finds a grounded code AND the message
has explicit verification-code intent (`_KW_RE` in subject/body, or a
label-anchor `your code is: …`/`code: …` together with `verify your email` /
`confirm your account` / `your code` intent). Generic policy values:
`verification_code` / `code_card` / importance `high` / `service = from_name
or sender` / confidence 0.96 / `action.required=false` / no deadline / risk
`none`. Attachments, missing codes, anti-fraud / tax-invoice / phone /
amount / promo-guard negatives and messages without verification intent
return no match so the LLM keeps ownership.

**Sender-binding audit of the other fast-path modules (0.25.0)** — each of
the remaining four modules still matches its exact service sender, and a
full scan of all 2398 corpus rows found **zero** same-family mails from any
other sender, so their sender checks are kept:

| module | sender condition | corpus rows of same family from other senders | verdict |
|---|---|---|---|
| `github_actions` | `notifications@github.com` + `[repo] (PR )?Run failed: … (sha)` | 0 | keep sender check (same-sender unmatched rows are PR comment/review `Re:` mails, not workflow failures) |
| `google_account` | `no-reply@accounts.google.com` / `noreply-accounts@google.com` | 0 | keep (unmatched account-security mail is from other services: Bybit/Binance/OpenAI/Steam/…) |
| `npm_publish` | `support@npmjs.com` + `Successfully published <pkg>@<ver>` | 0 | keep (same-sender unmatched rows are token/2FA notices, not publish confirmations) |
| `citic_daily` | `service@service.citiccard.com` + `每日交易助手` | 0 | keep |

The generic extractor above is shared by all profiles and is unit-tested on
generic formats; adding a provider profile is a single table entry plus a
gold sample.

### 5.5 Card presentation

For matched verification-code decisions (registered provider or generic) the
decision is `content_mode=code_card`,
`special_card=code`, `summary_style=paragraph`, `action.required=false`,
`deadline.has_deadline=false`, `risk=none`, `should_notify=true`. The
production composer renders the canonical card:

```
### 🔐 验证码｜<account>
`<priority>` · `验证码` · `<receipt time>`
**发件人** `Name <address>`
**主题** `…`
**验证码**
## `<code>`
> 引用本消息并：`@转发 目标邮箱` 换行可附言 ｜ `@原文` 查看原文
```

No `@回复` hint (automatic category), no schedule/reminder section (current
0.22.x pipeline forces code-card deadlines off).

## 6. Gold regression contract and results

### 6.1 Harness

`scripts/fast_path_gold_regression.py --data-root <snapshot> [--out report.json] [--strict]`
replays every message in the snapshot through `email_fast_path.route` with all
modules enabled and compares each fired LLM-validated pushed row with the
persisted gold:

* category, importance (with legacy aliases normalised), content_mode,
  should_notify, action.required, deadline.has_deadline, risk.level,
  attachments.policy, reminders (must be empty);
* for verification codes: extracted code vs the gold code (analysis_json,
  card `## \`code\`` or summary), service label;
* summary fact preservation: repo/workflow/branch/sha/duration, code and
  validity, device/app, package/version, date/amount must appear in the
  template summary;
* card conformance for verification codes: render the production card
  (`card` body + chrome + guidance) and compare with the historical card text;
* card template fact checks: every fired row must produce a non-empty module
  card carrying its structured facts (heading, repo/commit/run URL, code
  block, device/app, package/version, amount);
* negative cases: anti-fraud mislabel, Bybit binding notice, Google Support
  request, synthetic test sender, tax-invoice check code must never fire.

An **error** is any owned-field mismatch that is not explained by one of the
12 documented rules printed in the report (policy / gold_noise / gold_defect).
`--strict` exits non-zero if any error remains.

### 6.2 Result (snapshot 2026-12-16, strict mode exit 0; updated for 0.25.0)

* Corpus: 2398 messages → buckets: LLM-validated 2080 (2079 pushed + 1
  skipped, none of the skipped row fires), pending 18, legacy 215, failover
  placeholders 79, legacy fast-lane 2, other 4.
* Coverage: fast path matched **1706 / 2398 (71.14%)** — github_actions 1295,
  npm_publish 315, google_account 40, verification_code 42, citic_daily 14.
  On the LLM-validated conformance slice: **1579 / 2080 (75.91%)** matched;
  501 rows stayed on the LLM route (Scholar digests, newsletters, personal
  mail, non-code provider notices, …). Verification-code coverage: all 42
  real code-bearing candidates in the snapshot match (including pending /
  legacy / mislabelled rows); the only 2 unmatched `verification_code` rows
  are non-code negatives (Bybit binding notice, anti-fraud reminder).
* Conformance: **fired LLM rows 1579, aligned rows 1579, errors 0**.
  * verification-code code alignment 28/28; summary facts aligned 100% in
    every module (1579/1579); card template fact checks 1579/1579
    (verification-code cards 28/28 require the fenced code block).
  * Negative cases: 4/4 pass (never fire; tax-invoice extractor returns no
    code).
  * Card conformance (28 LLM verification-code rows): 10 composer-era cards
    share identical chrome and carry the same code in a fenced block where
    the gold card uses ``## `code` ``; 9 are pre-composer adaptive-era cards;
    1 same-code-different-chrome; 8 other-difference (the newly-matched
    generic/mislabelled rows use the code-card layout instead of the gold
    summary card).
* Documented expected differences (field-mismatch entries, with row ids and
  samples in the JSON report):

| Rule | Kind | Entries | Why |
|---|---|---|---|
| `policy_github_importance` | policy | 519 | gold splits normal/low on identical input; fast path = normal (majority) |
| `policy_github_action_required` | policy | 39 | sporadic editorial live_action; fast path = false |
| `policy_google_signin_content_mode` | policy | 8 | identical “new sign-in” alerts get both modes; fast path = summary_only (majority 16) |
| `policy_google_action_required` | policy | 3 | sporadic editorial live_action; fast path = false |
| `policy_vc_code_card_deadline` | policy | 8 | historical code-card gold rows (Bybit, recovery email, mislabelled HeroSMS) predate the current code-card no-deadline policy (`email_delivery.py`) |
| `gold_noise_vc_risk` | gold_noise | 12 | risk level varies by message in gold; fast path = none |
| `gold_noise_vc_category` | gold_noise | 3 | clear code mails (HeroSMS ×2, Google recovery) were labelled `unknown_needs_llm` by the historical LLM |
| `gold_noise_vc_content_mode` | gold_noise | 3 | the same three mislabelled rows were delivered as `summary_only`; fast path = `code_card` |
| `gold_noise_vc_importance` | gold_noise | 3 | non-registry sender importance has no deterministic signal (majority high; one low probe, two normal mislabels); generic policy = high |
| `gold_noise_google_risk` | gold_noise | 6 | risk varies across identical alerts; fast path uses per-type policy (sign-in medium, backup codes/app password high, access grant low, sharing none) |
| `gold_noise_npm_publish_label` | gold_noise | 4 (3 rows) | 2 `unknown_needs_llm` rows + 1 `normal` importance row against the 284-row pattern |
| `gold_noise_github_category` | gold_noise | 2 | two `unknown_needs_llm` labels against the 1211-row pattern |
| `gold_noise_github_risk` | gold_noise | 2 | the same two rows carry risk low |
| `gold_defect_vc_action_artifact` | gold_defect | 8 | gold `action.required=true` with `Please do` (5 Binance), truncated `pm] OTP…` (npm), or mislabelled code rows; fast path = false |
| `gold_defect_github_deadline_artifact` | gold_defect | 1 | gold deadline equals the workflow `Finished` timestamp |

## 7. Operations

### 7.1 Switching (default-on since 0.23.0)

```json
"notification": {
  "fast_path": {
    "enabled": true,
    "modules": {"citic_daily": false}
  }
}
```

* Defaults: `enabled=true`, `modules={}` (every module on). No config block
  is needed to use the fast path.
* Disable everything: set `enabled=false` (or remove the block and set it to
  false explicitly) — the LLM route runs exactly as before.
* Per-module disable: set `modules.<NAME>` to `false`.
* Rollback: set `enabled=false` and restart/reload.

### 7.2 Observability

A fast-path delivery records: `routes_reasons=["fast_path:<module>"]`,
result `fast_path={module, version, reasons, facts}`, semantic meta
`decision_source="fast_path"`, `model="fastpath"`, `llm_called=false`,
`normalization_repairs=["fast_path:<module>:<version>"]`, and
`analysis_json.fast_path_module/fast_path_version`. `semantic_observations`
stores the fast-path decision with `decision_source="fast_path"` and
`llm_called=0`; learning/memory observations continue to receive the final
decision. `email_fast_path.status()` returns the switch state and module
catalog.

### 7.3 Adding a module

1. Create `scripts/email_fast_path_<family>.py` exporting `NAME`, `VERSION`,
   `evaluate(...)` returning `email_fast_path.decision_draft(...)`.
2. Append the module file to `MODULE_IMPORTS` in `scripts/email_fast_path.py`.
3. Add unit tests (match, non-match, negative cases, schema validation) and a
   gold-regression rule table entry only if a mismatch is genuinely
   documented; otherwise the row is an error by design.
4. Regenerate `checksums/SHA256SUMS` and run the full suite plus the regression.

### 7.4 Known limits / residual risks

* 501 LLM-validated rows still use the model route (Scholar digests,
  newsletters, personal correspondence, provider account notices, non-code
  notifications). That is intentional: their gold labels are not
  deterministic enough for a zero-error deterministic module.
* Fast-path cards are deterministic gold-style templates (structured
  headings, bullet facts and `快捷操作` links) rendered under the shared card
  chrome and interaction guidance; the LLM editorial prose and editorial
  link selection for unmatched mail are not reproduced.
* Verification-code routing is sender-agnostic since 0.25.0: registered
  profiles keep their service identity/importance; other senders use the
  generic content-anchored policy (importance high, service from_name or
  sender). Three historical `unknown_needs_llm`/summary_only mislabels are
  documented `gold_noise_vc_*` rules; the two non-code negatives (Bybit
  binding notice, anti-fraud reminder) remain required non-matches, and
  promotional coupon codes are rejected by the promo window guard.
* The other four fast-path modules stay sender-bound to their exact service
  senders after a full-corpus audit found zero same-family mails from other
  senders (see §5.4).
* The gold regression ran against the 2026-12-16 production snapshot and the
  read-only mailbox body fetch without modifying production configuration,
  data, queues or the running gateway during analysis. The 0.23.0 release is
  deployed through the canonical installer and a single `s6-svc` gateway
  restart under the operator's explicit authorization.
* The snapshot includes private mail bodies and must stay outside the
  repository (scratch/snapshot directories only). The JSON report echoes
  aggregate counts, rule descriptions, opaque row ids — and the top
  unmatched sender addresses — so it is operator-only and must not be
  committed either; this document contains only sanitized aggregates.
