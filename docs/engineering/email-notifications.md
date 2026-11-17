# Email notifications: approved behavior and implementation

Approved product decisions: dedicated notification workstream, 2026-10-22, with local-only build authorization on 2026-10-30. This document is the detailed notification policy referenced by `atlas-source-of-truth.md`.

## Status and environment boundaries

The implementation commit is present on the GitHub `mobile-beta` branch. Live delivery in Railway `mobile-beta` remains Off and requires explicit owner authorization. The implementation includes a durable event/outbox, dedicated worker, Resend transport, signed webhook handling, recipient controls, templates, history, and desktop/mobile Notifications page. Neither code presence nor local simulation is evidence of verified live delivery.

**Local Atlas must never send real email or contain Resend credentials.** Only previews and simulation are permitted locally. Development settings hard-disable the transport; it also checks the production settings module, Railway project identity, and exact `mobile-beta` environment before any provider access. Cloning Railway data or environment flags into a development instance cannot enable delivery.

Do not create another checkout, branch, database source of truth, or mobile-specific implementation. Email has its own worker and does not process optimizer jobs. No provider call occurs inside a scheduling/optimizer action. Do not restart services, change active optimizer Runs, or deploy during active optimization without express permission.

## Identity and DNS

- Product name, sender display name/address/domain, logo, footer, support/application/settings links, and beta labeling are configurable. ATLAS and the purchased domain are provisional branding.
- Initial sending domain: `mail.atlasscheduling.com`; sender: `notifications@mail.atlasscheduling.com`; display name: `ATLAS Beta`.
- Use https://www.atlasscheduling.com for beta application links. The Railway address remains available as a fallback. Configure the separate sending subdomain for outbound email only, without a monitored inbox or reply forwarding.
- Every email prominently says **Do not reply to this email. To respond or take action, open ATLAS using the link below.** Substitute the configured product name.
- Show shift, facility, date, start/end times, timezone, event explanation, and needed action where relevant. Links require sign-in and current permission. Email itself never accepts, approves, declines, or changes a schedule.
- All beta test messages are clearly marked **BETA TEST MESSAGE**. History retains the sender identity actually used. Retry payloads remain immutable for provider idempotency; a sender change suppresses the old retry rather than changing its body under the same key.
- Prepare exact DNS names/types/values/purposes for approval before changing any records. Preserve current website/email records. Verification is not delivery authorization.
- Staff announcements and their monitored reply-address rules are deferred.

## Safety controls and administration

Two independent gates start Off: an environment master switch and administrator mode (**Off**, **Beta testers only**, **All eligible users**). Missing/unreadable safety configuration fails closed. All eligible users requires the owner's explicit approval, represented separately from the UI selection. A prominent **Disable all email notifications** control stops further submissions, including required and Urgent email. Already accepted provider submissions cannot be recalled.

Record suppressed messages with reasons; never silently discard or replay them when controls change. Preserve the disabled-at-creation decision even if materialization was delayed. New activation boundaries prevent historical trades from becoming a backlog of newly sendable messages.

Beta approval binds an explicit account to its exact address. A profile address, role, or Domain membership is not approval. Address changes require renewed approval; revocation suppresses pending messages and retries. Mandatory and Urgent messages obey these restrictions.

Do not assume a Platform Administrator role. Initially the owner's explicitly designated existing account alone controls global mode and allowlist. An Org Admin role does not automatically confer global control. Protected deployment configuration identifies that account and controls the environment switch. Organization administrators manage their own organization; **Manage notification settings** delegates authorized Domain management. **Mark notifications Urgent** is separate. Audit actor, time, and old/new values.

Each Domain explicitly designates approval-email recipients from users already permitted to approve trades/pickups. Scheduler status alone does not subscribe someone. Resolution closes all approvers' pending actions and suppresses unsent approval emails. Missing recipients are flagged in the Domain settings. A request-window timezone must be explicitly configured before collecting window notices; do not infer one from unrelated facilities.

The new administrator Notifications page contains controls, beta allowlist, Domain recipients/timezone, preview/test tools, history, settings audit, and Failed sends. The user page explains Required categories without disable switches. There is no all-email-off preference overriding required messages. Future optional categories require separate decisions.

## Event rules

All following required notifications are non-disableable by recipients and remain subject to safety gates, scope, eligibility, and relevance.

| Event | Trigger, recipients, and behavior |
| --- | --- |
| Trade proposal | A saved valid proposal requiring the target shift owner's response emails that owner. Assignments stay unchanged. Suppress a request resolved before delivery. |
| Posted pickup with approval | Do not ask the original owner to approve whoever picks it up. Only designated scheduler approvers receive the approval request. On approval, outgoing and incoming users receive assignment-change notices. On denial, both receive the scheduler's denial notice. |
| Posted pickup without approval | Complete immediately and notify outgoing and incoming users of assignment changes. |
| Accepted trade requiring approval | Email only designated scheduler approvers. Do not email participants that it is awaiting approval. Approval sends one combined approval/assignment-change email per participant; denial notifies both. Assignments remain unchanged pending approval. |
| Trade without approval | Recipient acceptance immediately swaps assignments and sends one combined confirmation/assignment email to each participant; no scheduler email. |
| Recipient declines a proposal | Email only its proposer; assignments stay unchanged. |
| Sender withdraws a proposal | No withdrawal email. Remove pending actions, suppress unsent request/approval messages, and retain history. |
| Shift starts before resolution | Expire trade/pickup, close actions, suppress pending emails, retain history. No expiration email. |
| Ownership changes invalidate other proposals | Cancel competing requests silently. Only users whose assignments change receive completion/assignment emails. The unchosen participant receives no cancellation email. |
| Unassigned open-shift pickup | If approval is required, email only designated approvers; approval notifies the pickup user, denial notifies only that user. Without approval, assign immediately and notify that user. There is no prior owner. |

Posting an available shift does not send a broadcast. Draft BUILD edits, optimizer assignments, viewing a request, and validation failures do not create assignment-change email.

### Schedule Block approval tab and email destinations

Each Schedule Block includes an **Approvals** tab for requests in that block awaiting the signed-in scheduler's authorized decision. A clinically active scheduler's proposals involving their own clinical shifts remain in personal **Trade requests** without changing their permission-based approval authority. Highlight the Approvals tab and show its pending count, for example **Approvals (3)**, while any requests await that scheduler's decision. Opening the tab does not clear the highlight. Clear it when no approvals remain.

Approval-request emails open the relevant Schedule Block Approvals tab after sign-in, using **Review trade** or **Review pickup**. Personal trade proposals and outcomes open personal Trade requests. Assignment notifications open the recipient's published schedule at the affected date/shift. Schedule-request opening/reminder emails open Requests for that specific block. Every destination enforces current permissions.

These tab, highlight, and destination decisions are implemented. The existing personal Trade requests unseen indicator remains governed by its own rule.

### Direct scheduler changes

Before changing someone else's published shift, require **Send email notification** or **Do not send email notification**. Cover ownership, date, actual times, facility, removal, and scheduler split/recombine. If Send, notify only affected users: outgoing/incoming for reassignment, both users for a swap. If Do not send, save with no email. Audit the choice; Send overrides user preferences but never safety gates. Trade/pickup approval follows automatic rules instead of this discretionary choice.

Own split/recombine retaining identical responsibility sends no email and is audited; subsequent ownership changes follow normal rules.

Urgent is intentional and available only with explicit permission for scheduler shift-change notifications. Selecting it sends a clearly URGENT, required message to affected users. Scheduler roles never make messages automatically Urgent; clinically active schedulers' personal trades/pickups remain ordinary. Do not add an existing-request urgency/escalation workflow.

## Schedule-request windows

Recipients are active users eligible to submit personal requests in that block's Domain. Users cannot disable these notices in production.

- **Open:** one notice with schedule period, deadline/timezone, and submission link. A block created after opening sends when requests become available.
- **Reminders:** three calendar days and one calendar day before the deadline, at its local clock time in the block's designated timezone, preserving clock time across daylight saving. Send to all active eligible users. Skip reminder times before opening or already missed; no retrospective reminder sends.
- **Deadline changed while open:** one required notice showing old/new deadlines/timezones. Recalculate unsent reminders; never resend a milestone already delivered in that window. Skip elapsed times. An immediately closing deadline produces one combined deadline-change/closure notice.
- **Reopened:** one notice with new deadline/timezone. Start a new notification generation permitting fresh three-day, one-day, and closure notices, skipping elapsed reminder times. Preserve existing requests.
- **Newly eligible:** one current open notice and subsequent reminders/closure, without past reminders. Losing eligibility before submission suppresses the message.
- **Closed:** one notice identifying the period. It does not imply finalization/publication.

## Reliability, retention, and failure review

Use a durable outbox separate from scheduling and optimization. Assignment actions retain a notification-decision journal; an event-materialization failure is recoverable without undoing the primary assignment action. Trade records are durable sources for background event collection. Deduplicate by event/recipient and reuse a stable provider idempotency key; combine completion and assignment notices. Recovery must respect Do not send, suppression, eligibility, and expiration. Logs alone are insufficient recovery sources.

After the initial attempt, retry temporary failures at successive delays of one minute, five minutes, fifteen minutes, one hour, and four hours. Honor a longer provider wait. Recheck all safety and relevance conditions before every attempt. Invalid addresses, permanent address failures, and complaints block further delivery to that address. Exhaustion becomes Failed. Unknown acceptance must not be blindly retried beyond the provider idempotency window.

| Unsent message | Expiration |
| --- | --- |
| Trade/pickup response/approval request | Resolution, cancellation, or relevant shift start |
| Request-window open/reminder | Window closure |
| Assignment change or trade/pickup outcome | 24 hours after the event, earlier if superseded |
| Window closure notice | 24 hours |

Expired messages are Suppressed - expired, never automatically replayed. Submission and delivery are distinct statuses; signed, replay-safe provider webhooks record delivery, bounce, complaint, and failure. Retain notification events, attempts, suppression reasons, and setting audits for **six months**, without shortening underlying schedule/trade/assignment or disaster-recovery history. Preserve address safety suppressions; deleting notification history must not re-enable a bounced/complained address. Keep sender/template identity; clear rendered retry bodies after they are no longer needed.

Only permanent or retry-exhausted sends appear as one failed-send entry on the administrator page, with recipient, type, reason, and history. No heartbeat, delay, temporary-error, repeated-provider-error, suppression, or separate email alerts. Mark Reviewed clears an outstanding entry without resending or deleting history.

## Deployment preparation, not activation

No Railway email worker service is created by the local build. An eventual separate service uses `/backend` and `sh scripts/start_notification_worker.sh`, with no public domain. Apply schema migrations with the backend before starting the worker. Keep optimizer services independent. The worker runs its own six-month history maintenance; no extra scheduler service is needed.

Required protected configuration for future review:

- `ATLAS_NOTIFICATION_OWNER_IDS`: exact approved existing account IDs, empty by default.
- `ATLAS_EMAIL_ENABLED`: environment master gate, false by default.
- `ATLAS_EMAIL_ALL_USERS_APPROVED`: separate explicit expansion approval, false by default.
- `RESEND_API_KEY`: sending credential in the approved Railway environment only.
- `RESEND_WEBHOOK_SECRET`: provider signing secret in that environment only.
- Verified sender identity, HTTPS application URL, Domain timezone and approvers, and exact beta approvals.

Do not put provider secrets in local files or Git. Never log credentials, authorization headers, or full provider exception bodies. The webhook endpoint uses a verified provider signature, not session authentication; ordinary settings/actions retain session CSRF enforcement.

Rollout remains: disabled infrastructure, approved DNS verification, simulation, one exact approved owner address, tiny approved allowlist, failure/retry/duplicate/suppression/emergency-Off tests, then separately approved expansion. A test previews exact From/To/subject/content before explicit send; it obeys both gates and exact beta approval, changes no scheduling data, and cannot send locally. Concrete DNS values, live acceptance tests, owner account designation, first test recipient, pushing, and deployment remain approval steps.

## Local validation recorded 2026-10-30

The backend notification, trade/pickup, backdate, Domain, and account checks passed in a 124-test run. After final assignment-locking and duplicate-submission changes, all 83 affected notification/trade/backdate tests passed again. The frontend production build and all 85 existing frontend tests passed. Django system checks and migration-state checks passed. A one-pass simulation worker smoke test completed without provider contact.

The final local safety check confirmed mode Off, environment sending disabled, live runtime false, zero approved beta addresses, no Resend key, and no globally designated notification-owner account. That exact account still needs explicit designation before global controls can be used. No live provider delivery or DNS verification was attempted. The repository-wide standalone TypeScript check still reports pre-existing errors in areas including ImportMeta typing, Calendar, Contracts, and ScheduleBuildWorkspace; no new Notifications-view type errors were reported. The production Vite build succeeds, but this is not a claim that the full standalone type check passes.
