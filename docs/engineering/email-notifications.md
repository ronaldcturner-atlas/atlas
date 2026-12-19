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
- **Deadline changed while open:** one required notice showing old/new deadlines/timezones. Recalculate unsent reminders; never resend a milestone already delivered in that window. Skip elapsed times. An immediately closing deadline produces the deadline-change notice with the new closed-window status, without an additional closure email.
- **Reopened:** one notice with new deadline/timezone. Start a new notification generation permitting fresh three-day and one-day reminders, skipping elapsed reminder times. Preserve existing requests.
- **Newly eligible:** one current open notice and subsequent reminders, without past reminders. Losing eligibility before submission suppresses the message.
- **Closed:** no email. The user removed the closure notification from the approved scope. Closing the window still expires unsent opening/reminder messages and updates request availability.

## Reliability, retention, and failure review

Use a durable outbox separate from scheduling and optimization. Assignment actions retain a notification-decision journal; an event-materialization failure is recoverable without undoing the primary assignment action. Trade records are durable sources for background event collection. Deduplicate by event/recipient and reuse a stable provider idempotency key; combine completion and assignment notices. Recovery must respect Do not send, suppression, eligibility, and expiration. Logs alone are insufficient recovery sources.

After the initial attempt, retry temporary failures at successive delays of one minute, five minutes, fifteen minutes, one hour, and four hours. Honor a longer provider wait. Recheck all safety and relevance conditions before every attempt. Invalid addresses, permanent address failures, and complaints block further delivery to that address. Exhaustion becomes Failed. Unknown acceptance must not be blindly retried beyond the provider idempotency window.

| Unsent message | Expiration |
| --- | --- |
| Trade/pickup response/approval request | Resolution, cancellation, or relevant shift start |
| Request-window open/reminder | Window closure |
| Assignment change or trade/pickup outcome | 24 hours after the event, earlier if superseded |

Expired messages are Suppressed - expired, never automatically replayed. Submission and delivery are distinct statuses; signed, replay-safe provider webhooks record delivery, bounce, complaint, and failure. Retain notification events, attempts, suppression reasons, and setting audits for **six months**, without shortening underlying schedule/trade/assignment or disaster-recovery history. Preserve address safety suppressions; deleting notification history must not re-enable a bounced/complained address. Keep sender/template identity; clear rendered retry bodies after they are no longer needed.

Only permanent or retry-exhausted sends appear as one failed-send entry on the administrator page, with recipient, type, reason, and history. No heartbeat, delay, temporary-error, repeated-provider-error, suppression, or separate email alerts. Mark Reviewed clears an outstanding entry without resending or deleting history.

## Railway and Resend setup

- Railway `mobile-beta` has a separate private `notification-worker` sourced from the existing GitHub `mobile-beta` branch under `/backend`. It uses the existing beta Postgres over Railway's private network. The backend startup migration check found no pending migrations, including notifications.
- GitHub auto-deploys are disabled for the worker. A manual deployment starts one replica. Removing that deployment stops the instance and leaves the service configured, offline, and with no active deployment. Railway's dashboard still shows one configured replica for the next manual deployment. Verify the worker is offline after any settings change. Saving the provider key triggered a deployment despite using the dashboard's documented no-deploy control.
- The normal worker startup invokes `sh scripts/start_notification_worker.sh` after checking that both email gates are Off. The startup command uses worker-local bootstrap values for Django and calendar settings. It does not share the web application's or calendar worker's keys. The notification worker is independent of the optimizer and handles its own six-month history maintenance.
- The application URL is `https://www.atlasscheduling.com`. The global notification owner is existing account ID `2`, configured through `ATLAS_NOTIFICATION_OWNER_IDS` on `backend-web`. The owner is the sole active beta allowlist entry. The environment master gate `ATLAS_EMAIL_ENABLED` and the administrator mode are Off. `ATLAS_EMAIL_ALL_USERS_APPROVED` is false.
- Resend verified `mail.atlasscheduling.com` in North Virginia (`us-east-1`) for sending. The sender is `ATLAS Beta <notifications@mail.atlasscheduling.com>`. The approved Cloudflare records are TXT `resend._domainkey.mail` with Resend's generated DKIM value, CNAME `rsend.mail` to `rsend.forge.rmta.net`, and CNAME `send.mail` to `send.forge.rmta.net`. All use Auto TTL and DNS only. The record names are relative to `atlasscheduling.com`. Inbound receiving stays off and DMARC was deferred.
- The domain-scoped sending-only `RESEND_API_KEY` is stored as a masked service variable only on the Railway notification worker. Keep credentials out of local files, Git, and logs. The signed Resend webhook sends `email.delivered` events to `https://events.atlasscheduling.com/resend`. The [Cloudflare delivery filter](demo.md#delivery-filter) acknowledges Demo notices separately and forwards the original signed ATLAS notification bytes to `https://www.atlasscheduling.com/api/notifications/webhooks/resend/`. Its signing secret is stored as `RESEND_WEBHOOK_SECRET` only on Railway `mobile-beta` `backend-web`. The backend accepts signed callbacks with both outbound controls Off and the notification worker offline. Review the filter's sender allowlist before changing the configured sender name or email.

## Beta acceptance recorded 2026-11-17

- Dry run in Railway used the normal event and outbox code. The disabled environment produced `SUPPRESSED / environment_off`. An isolated policy simulation for an address outside the allowlist produced `SUPPRESSED / not_beta_approved`. Both cases had zero send attempts. Test rows were rolled back, and the worker was stopped.
- The owner approved one exact preview and one live test to the sole allowlisted address. The worker's single-message test process enabled its environment gate only for that process and used Beta testers only mode for that message without draining the shared outbox. ATLAS recorded `SUBMITTED` with one attempt. [Resend confirmed delivery](https://resend.com/emails/01a1eab4-4e92-7b4c-bc86-949617525d4d) of **[BETA TEST MESSAGE] ATLAS: Notification test**. Both gates returned to Off and Railway confirmed the worker had no active deployment.
- The signed handler rejected an invalid signature and accepted a valid event and its duplicate in a rolled-back test. The first live email predates the webhook and had no Resend event to replay. Its ATLAS status remains `SUBMITTED`.
- The owner approved a second single-message beta test to the same sole allowlisted address. ATLAS submitted it once. Resend sent a signed `email.delivered` callback for that exact provider message ID and received HTTP 200. The corresponding ATLAS record changed from `SUBMITTED` to `DELIVERED`. Both controls returned to Off and Railway confirmed the worker was offline with no active deployment. [Resend delivery record](https://resend.com/emails/01a1eaf4-ca64-73e2-80aa-a05efabe3afc) · [Resend webhook history](https://resend.com/webhooks/3626a038-6d33-4a32-8cb8-21d6ec4b9c10)
- Keep ordinary delivery Off between tests. Remaining live acceptance includes failure and retry handling, send duplicate protection, and the emergency Off control. Any additional live send, recipient expansion, or regular worker operation requires separate owner approval.

## Approve or revoke a beta tester

1. Sign in as the designated notification owner and open **Notifications → Approved beta recipients**.
2. Enter the active user's **Account ID** and **Exact current email** from their ATLAS profile. Click **Approve recipient**, confirm the address in the prompt, and verify the list shows **Approved**.
3. Use **Revoke** in the same section to remove eligibility and suppress pending messages. If the profile address changes, approve the new exact address before that user can receive beta email.

Approval can be recorded with both controls Off and the worker offline. It grants that exact account and address eligibility during **Beta testers only** sessions, subject to the event's recipient rules and suppression checks.


## Local validation recorded 2026-10-30

The backend notification, trade/pickup, backdate, Domain, and account checks passed in a 124-test run. After final assignment-locking and duplicate-submission changes, all 83 affected notification/trade/backdate tests passed again. The frontend production build and all 85 existing frontend tests passed. Django system checks and migration-state checks passed. A one-pass simulation worker smoke test completed without provider contact.

The final local safety check confirmed mode Off, environment sending disabled, live runtime false, zero approved beta addresses, no Resend key, and no globally designated notification-owner account. Those results describe local validation. The Railway setup and live acceptance are recorded above. The repository-wide standalone TypeScript check still reports pre-existing errors in areas including ImportMeta typing, Calendar, Contracts, and ScheduleBuildWorkspace; no new Notifications-view type errors were reported. The production Vite build succeeds, but this is not a claim that the full standalone type check passes.


## Approved email mockups

These mockups record the wording approved in the notification review. They use fictional people, facilities, and dates. Actual templates substitute event data and configurable branding, sender identity, application host, timezone, and beta labeling. This catalogue records the approved copy implemented in the primary local checkout.

Every example uses **ATLAS Beta <notifications@mail.atlasscheduling.com>** as From and begins its body with **BETA TEST MESSAGE**. Blank lines separate the paragraphs below. The subject prefix is **[BETA TEST MESSAGE]**. Production branding and beta labeling remain configurable.

Append the following footer to every body below, replacing **{action sentence}** and **{button label}** with the values specified for that mockup. The mockup links shown in review used https://www.atlasscheduling.com/. New local event payloads use the destinations defined above, with the same configurable application host.

> Do not reply to this email. {action sentence}
>
> [{button label}](https://www.atlasscheduling.com/)
>
> Notification rules: https://www.atlasscheduling.com/notifications

### Trade proposed for your shift

Recipient is the target shift owner when a saved valid proposal awaits their response. Suppress it if resolved before delivery. This is a required category subject to both gates and beta approval.

**Subject** — [BETA TEST MESSAGE] ATLAS: Trade proposed for your shift

**Body**

BETA TEST MESSAGE

Dr. Jordan Lee proposed a trade for your shift.

**Your shift**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

**Shift offered by Dr. Lee**\
Thursday, December 10, 2026 · 3:00–11:00 PM Eastern\
Harbor Hospital · Emergency Department

Your assignment is unchanged. To accept or decline the proposal, open ATLAS and select **Trade requests**.

Footer action sentence is **To respond or take action, open ATLAS using the link below.** Button is **Open ATLAS**. Approved destination is personal Trade requests.

### Trade awaiting scheduler approval

Recipients are explicitly designated Domain approvers who retain approval permission. Trigger after participant acceptance when scheduler approval is required. Participants receive their outcome after the decision.

**Subject** — [BETA TEST MESSAGE] ATLAS: Trade awaiting your approval

**Body**

BETA TEST MESSAGE

Dr. Jordan Lee and Dr. Taylor Morgan have agreed to a trade that requires scheduler approval.

**Dr. Taylor Morgan's current shift**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

**Dr. Jordan Lee's current shift**\
Thursday, December 10, 2026 · 3:00–11:00 PM Eastern\
Harbor Hospital · Emergency Department

If approved, each physician will take the other's shift. Current assignments remain in effect pending your decision.

Open ATLAS to review and approve or deny this request.

Footer action sentence is **To respond or take action, open ATLAS using the link below.** Button is **Review trade**. Destination is that Schedule Block's Approvals tab.

### Pickup awaiting scheduler approval

Recipients are explicitly designated Domain approvers who retain approval permission. Trigger when a pickup requires scheduler approval.

**Subject** — [BETA TEST MESSAGE] ATLAS: Shift pickup awaiting your approval

**Body**

BETA TEST MESSAGE

Dr. Jordan Lee requested to pick up a shift posted by Dr. Taylor Morgan. This pickup requires scheduler approval.

**Shift requested**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

**Currently assigned to**\
Dr. Taylor Morgan

**Proposed new assignee**\
Dr. Jordan Lee

The current assignment remains in effect pending your decision.

Open ATLAS to review and approve or deny this request.

Footer action sentence is **To respond or take action, open ATLAS using the link below.** Button is **Review pickup**. Destination is that Schedule Block's Approvals tab. For an unassigned open shift, describe it as open and unassigned, omitting the original owner's name and assignment-retention sentence.

### Approved trade, outgoing Tuesday assignee

Both trade participants receive one combined approval/assignment email each when the trade is finalized. This version goes to Dr. Taylor Morgan.

**Subject** — [BETA TEST MESSAGE] ATLAS: Trade approved — your assignment has changed

**Body**

BETA TEST MESSAGE

Your trade with Dr. Jordan Lee has been approved.

**You are now assigned to**\
Thursday, December 10, 2026 · 3:00–11:00 PM Eastern\
Harbor Hospital · Emergency Department

**You are no longer assigned to**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

Your published schedule has been updated.

Footer action sentence is **To view your assignment, open ATLAS using the link below.** Button is **View your schedule**. Destination is the recipient's published schedule at the affected assignment.

### Approved trade, incoming Tuesday assignee

This combined approval/assignment version goes to Dr. Jordan Lee.

**Subject** — [BETA TEST MESSAGE] ATLAS: Trade approved — your assignment has changed

**Body**

BETA TEST MESSAGE

Your trade with Dr. Taylor Morgan has been approved.

**You are now assigned to**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

**You are no longer assigned to**\
Thursday, December 10, 2026 · 3:00–11:00 PM Eastern\
Harbor Hospital · Emergency Department

Your published schedule has been updated.

Footer action sentence is **To view your assignment, open ATLAS using the link below.** Button is **View your schedule**. Destination is the recipient's published schedule at the affected assignment.

### Approved pickup, incoming assignee

Goes to the user acquiring the shift when the pickup is finalized.

**Subject** — [BETA TEST MESSAGE] ATLAS: Pickup approved — shift added to your schedule

**Body**

BETA TEST MESSAGE

Your request to pick up Dr. Taylor Morgan's shift has been approved.

**You are now assigned to**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

Your published schedule has been updated.

Footer action sentence is **To view your assignment, open ATLAS using the link below.** Button is **View your schedule**. Destination is the recipient's published schedule at the affected assignment. For an unassigned open shift, the opening sentence is **Your request to pick up this open shift has been approved.**

### Approved pickup, original owner

Goes to the outgoing owner when a posted pickup is finalized.

**Subject** — [BETA TEST MESSAGE] ATLAS: Pickup approved — shift removed from your schedule

**Body**

BETA TEST MESSAGE

Dr. Jordan Lee's request to pick up your shift has been approved.

**You are no longer assigned to**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

Dr. Jordan Lee is now assigned to this shift. Your published schedule has been updated.

Footer action sentence is **To view your schedule, open ATLAS using the link below.** Button is **View your schedule**. Destination is the recipient's published schedule at the affected date. An unassigned open shift has no original-owner email.

### Trade declined by the participant

Goes only to the proposer when the other participant declines.

**Subject** — [BETA TEST MESSAGE] ATLAS: Your trade proposal was declined

**Body**

BETA TEST MESSAGE

Dr. Taylor Morgan declined your trade proposal.

**Shift you requested**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

**Shift you offered**\
Thursday, December 10, 2026 · 3:00–11:00 PM Eastern\
Harbor Hospital · Emergency Department

Your current assignment remains in effect.

Footer action sentence is **To review the outcome, open ATLAS using the link below.** Button is **View trade request**. Destination is the specific personal trade outcome.

### Trade denied by the scheduler

Both participants receive this email after scheduler denial.

**Subject** — [BETA TEST MESSAGE] ATLAS: Trade denied by the scheduler

**Body**

BETA TEST MESSAGE

The scheduler denied the proposed trade between Dr. Jordan Lee and Dr. Taylor Morgan.

**Dr. Taylor Morgan remains assigned to**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

**Dr. Jordan Lee remains assigned to**\
Thursday, December 10, 2026 · 3:00–11:00 PM Eastern\
Harbor Hospital · Emergency Department

Footer action sentence is **To review the outcome, open ATLAS using the link below.** Button is **View trade request**. Destination is the specific personal trade outcome.

### Pickup denied by the scheduler

Both the pickup requester and original owner receive this email after scheduler denial.

**Subject** — [BETA TEST MESSAGE] ATLAS: Shift pickup denied by the scheduler

**Body**

BETA TEST MESSAGE

The scheduler denied Dr. Jordan Lee's request to pick up the following shift.

**Shift requested**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

Dr. Taylor Morgan remains assigned to this shift.

Footer action sentence is **To review the outcome, open ATLAS using the link below.** Button is **View pickup request**. Destination is the specific personal pickup outcome. For an unassigned open shift, send only to the requester and replace the assignment sentence with **This shift remains open and unassigned.** Denial reasons were omitted pending a separate product decision.

### Published reassignment, original assignee

Goes to the outgoing assignee when the scheduler transfers a published shift and selects Send email notification.

**Subject** — [BETA TEST MESSAGE] ATLAS: Published assignment changed — shift removed

**Body**

BETA TEST MESSAGE

The scheduler changed an assignment on your published schedule.

**You are no longer assigned to**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

Dr. Jordan Lee is now assigned to this shift. Your published schedule has been updated.

Footer action sentence is **To review your schedule, open ATLAS using the link below.** Button is **View your schedule**. Destination is the recipient's published schedule at the affected date.

### Published reassignment, incoming assignee

Goes to the incoming assignee when the scheduler transfers a published shift and selects Send email notification.

**Subject** — [BETA TEST MESSAGE] ATLAS: Published assignment changed — shift added

**Body**

BETA TEST MESSAGE

The scheduler changed an assignment on your published schedule.

**You are now assigned to**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern\
Harbor Hospital · Emergency Department

Your published schedule has been updated.

Footer action sentence is **To review your assignment, open ATLAS using the link below.** Button is **View your schedule**. Destination is the recipient's published schedule at the affected date/shift.

### Urgent published shift-time change

Goes to the assigned user when an authorized scheduler explicitly selects Urgent for the change. The master controls and beta allowlist still apply.

**Subject** — [BETA TEST MESSAGE] URGENT - ATLAS: Your published shift time has changed

**Body**

BETA TEST MESSAGE

URGENT

The scheduler marked this shift change as Urgent. Please review your updated assignment promptly.

**Your updated assignment**\
Tuesday, December 8, 2026 · 6:00 AM–2:00 PM Eastern\
Harbor Hospital · Emergency Department

**Previous shift time**\
Tuesday, December 8, 2026 · 7:00 AM–3:00 PM Eastern

Your published schedule has been updated.

Footer action sentence is **To review your assignment, open ATLAS using the link below.** Button is **View your updated shift**. Destination is the recipient's published schedule at the affected shift. A time or location change goes to the current assignee. A transfer goes to both original and incoming assignees.

### Schedule requests open

Goes to active users eligible for the block's request window when it opens.

**Subject** — [BETA TEST MESSAGE] ATLAS: Schedule requests are open — January 2027

**Body**

BETA TEST MESSAGE

Schedule requests are now open for the January 2027 Schedule Block.

**Schedule period**\
January 1–31, 2027\
Harbor Hospital · Emergency Department

**Request deadline**\
Tuesday, December 15, 2026 · 5:00 PM Eastern

Open ATLAS to enter or review your schedule requests before the deadline.

Footer action sentence is **To enter or review your requests, open ATLAS using the link below.** Button is **Open schedule requests**. Destination is Requests for this Schedule Block.

### Schedule requests, three-day reminder

Goes to all active eligible users, including users who have already entered requests. Example send time is December 12, 2026 at 5:00 PM Eastern.

**Subject** — [BETA TEST MESSAGE] ATLAS: Schedule requests close in 3 days — January 2027

**Body**

BETA TEST MESSAGE

Schedule requests for the January 2027 Schedule Block close in 3 days.

**Schedule period**\
January 1–31, 2027\
Harbor Hospital · Emergency Department

**Request deadline**\
Tuesday, December 15, 2026 · 5:00 PM Eastern

Open ATLAS to enter or review your schedule requests before the deadline. If you have already entered requests, you can review them and make any permitted changes while the window is open.

Footer action sentence is **To enter or review your requests, open ATLAS using the link below.** Button is **Open schedule requests**. Destination is Requests for this Schedule Block.

### Schedule requests, one-day reminder

Goes to all active eligible users, including users who have already entered requests. Example send time is December 14, 2026 at 5:00 PM Eastern.

**Subject** — [BETA TEST MESSAGE] ATLAS: Schedule requests close tomorrow — January 2027

**Body**

BETA TEST MESSAGE

Schedule requests for the January 2027 Schedule Block close tomorrow.

**Schedule period**\
January 1–31, 2027\
Harbor Hospital · Emergency Department

**Request deadline**\
Tuesday, December 15, 2026 · 5:00 PM Eastern

Please enter or review your schedule requests before the deadline. If you have already entered requests, you can review them and make any permitted changes while the window is open.

Footer action sentence is **To enter or review your requests, open ATLAS using the link below.** Button is **Open schedule requests**. Destination is Requests for this Schedule Block. Reminders use calendar days at the deadline's local clock time. Skip times before opening or already missed.

### Local implementation and verification

The primary local checkout implements the approved subjects and body copy through event-captured recipient content, retaining legacy payload support. Shift times use the Facility timezone and include the end date for overnight shifts. Schedule-request messages identify the block's Region and Domain from authoritative block data. Sender identity, product name, host, and beta labels remain configurable.

The existing Schedule Block approval queue now uses **Trade & pickup approvals**, refreshes pending counts, highlights the linked request, and retains its accent until decisions are resolved. Approval-only work remains in the block's queue while personal requests retain the personal workflow. Links preserve their destination through sign-in, open specific personal request outcomes, open block requests on desktop/mobile, and focus dated personal assignments when those assignments are still owned by the recipient.

The collector no longer creates request-closed events. Legacy queued closure messages are suppressed with reason **notification_type_retired**. Existing closure history is retained. Deadline-change and reopening behavior and expiry of opening/reminder messages remain in effect.

This work is local and awaits push and deployment. Both local controls were verified Off and the local environment contains no Resend key. Railway controls and the offline notification worker were untouched during implementation.
