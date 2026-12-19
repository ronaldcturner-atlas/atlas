# Public Demo and Demo Leads

## Current state

Railway `mobile-beta` has an isolated `atlas-demo` service and a private `demo-leads` database with its own volume. The signed-out ATLAS landing page links to guest sign-in on desktop and mobile. Anyone with a working mailbox can request a guest code. The frontend Docker build defaults to `VITE_PUBLIC_DEMO=enabled`. Rebuild with `VITE_PUBLIC_DEMO=disabled` to hide the button. This leaves direct access available. To pause access on the Demo service, set `DEMO_SETUP_ONLY=true` and redeploy it. Only `GET /health` will be available. All other requests will return 503.

## Access and data

The public service has its own sign-in at `https://demo.atlasscheduling.com/`. A browser must submit its challenge identifier and the six-digit email code within ten minutes. Five failed attempts exhaust that code. A resend replaces it. Requests are limited per address, source IP and service. The code, email and source IP are represented by keyed hashes during verification. The email provider receives the destination address and code to deliver the message. Verification messages do not use the ATLAS notification worker.

Only successful visitor verification creates or updates a lead. Email is trimmed and lowercased. Repeat sign-ins increment the count and replace the contact preference, which defaults to unchecked. The first and last verified sign-in times and the latest affirmative consent time are stored. A visit is a successful verification, not a page load. The owner sign-in does not create a lead. Expired codes, hashed sessions and rate-limit records are removed at startup and every minute. The owner can delete a lead. A future verified visit can create it again. Keep exported CSV files private. There is no automatic marketing email.

The owner uses `https://demo.atlasscheduling.com/leads`. The service checks the designated address fingerprint for a separate owner challenge and restricts every list, search, export and delete operation to an owner session. Changing the configured fingerprint invalidates prior owner sessions. Owner sessions last 15 minutes. Visitor sessions last up to one hour with a 15-minute idle timeout. The browser sends no scheduling data. The sample is cleared on reload or exit. Cookie names and host scope are independent from ATLAS.

## Backup procedure

The owner has chosen manual exports. Clear the search and submit it before selecting **Export CSV**. The file includes all pages of verified leads with first and last visit times, counts and contact preferences. Store dated copies privately. This export does not contain temporary sessions or codes. The ATLAS scheduling backup does not include Demo data. No automatic Demo backups are configured.

## Provisioning and release checks

1. Review the pending `mobile-beta` changes. The only new resources should be `atlas-demo`, `demo-leads` and `demo-leads-volume`. Keep the existing ATLAS Postgres, web, workers, backups, email gates and shared variables unchanged. Do not attach the scheduling database, an ATLAS environment file, a shared secret or a public TCP proxy. The services share the Railway environment's private network. Data isolation comes from separate servers, storage, credentials, fixed connection settings and independent application permissions.
2. The database uses `postgres:17-alpine`, `POSTGRES_USER=demo_user`, `POSTGRES_DB=demo_leads`, `POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256`, and `PGDATA=/var/lib/postgresql/data/pgdata`. Its dedicated volume mounts at `/var/lib/postgresql/data`. Before the first start, generate a unique random 32-byte hex `POSTGRES_PASSWORD` directly in secure credential storage. Reference this inside `atlas-demo` as `DEMO_PG_PASSWORD=${{demo-leads.POSTGRES_PASSWORD}}`. The service only targets `demo-leads.railway.internal:5432/demo_leads`. Confirm that the network name resolves to the new database.
3. The application uses `PORT=3000`, `RAILWAY_DOCKERFILE_PATH=demo/Dockerfile` and `DEMO_OWNER_SHA256`, the lowercase SHA-256 hex digest of the owner's trimmed, lowercased address. The fingerprint selects an address. It does not authenticate the owner. Protect that mailbox and limit Railway project administration to trusted operators. Generate an independent random 32-byte lowercase hex `DEMO_CODE_KEY` for the service. Keep all secret values out of local files, chat, Git and logs.
4. Use the existing Resend workspace with the external delivery filter below. Verify `verify.atlasscheduling.com` for the sender `ATLAS Demo <access@verify.atlasscheduling.com>`. Store a dedicated domain-restricted sending-only key as `DEMO_RESEND_KEY` on `atlas-demo` only. Do not reuse the existing ATLAS sender or worker credentials. Do not enable the ordinary notification worker.
5. After release approval and tests, use the authorized GitHub commit on `ronaldcturner-atlas/atlas` branch `mobile-beta` with the repository root as build context. Connect only the Demo service to that source with its own Dockerfile. Use `/health` for health checks. Deploy the new database before the service. First startup checks database identity and creates the Demo tables. Set up the Demo hostname and HTTPS only for `atlas-demo`. Do not change the ATLAS API proxy, trust list or cookie domains.
6. After DNS, HTTPS and sender verification, set `DEMO_SETUP_ONLY=false` with the restricted sending key configured. Missing or invalid credentials then prevent startup. Verify actual mailbox delivery with authorization, separate owner sign-in, denied visitor access to all lead operations, duplicate-code rejection, repeat visit counting, export, deletion, sign-out and no calls to ATLAS. The landing link is a separate release. To withdraw guest access, set `DEMO_SETUP_ONLY=true` and redeploy only the Demo service. Leave the database intact.

## Delivery filter

The existing Resend `email.delivered` endpoint goes to `https://events.atlasscheduling.com/resend`. Cloudflare Worker `atlas-resend-filter` owns that custom hostname. It has no bindings, secrets or database. Keep invocation logs, traces and request logging disabled. The Worker handles delivery status only. Sign-in codes are sent directly from the Demo service through Resend.

The [filter source](../../infrastructure/cloudflare/resend-filter.mjs) accepts only the configured path and event. It acknowledges the Demo sender with HTTP 200 and stops there. For `ATLAS Beta <notifications@mail.atlasscheduling.com>`, it forwards the original body and three Svix signature headers to `https://www.atlasscheduling.com/api/notifications/webhooks/resend/`. ATLAS still verifies the signature. Both bare sender addresses are recognized. Unknown senders and unexpected events do not reach ATLAS. A forwarding failure returns 503 for Resend to retry. Check Resend delivery history for failed attempts. Review this allowlist before changing either sender or adding events.

Use `node --test infrastructure/cloudflare/resend-filter.test.mjs` before updating the Worker. Verify the active custom domain, disabled logs and responses to synthetic Demo and unknown-sender events before directing live events to it. Confirm real deliveries in Resend and verify that Demo delivery events generated no ATLAS webhook traffic. While Demo delivery is enabled or notices are pending, keep the Worker as the endpoint. If it fails, pause Demo access and roll back to a working Worker version.

The free Resend workspace shares the sending quota and suppression list across both domains. A bounce or complaint for a Demo recipient can affect ATLAS email for that address. The separate sending key does not provide a separate quota.

## Local checks

The normal local `/demo` still uses **Sign in as guest**. The production service refuses to run against a local or shared database. No real email keys or PostgreSQL instance are required to test it.

- In `frontend`, run `npm ci`, `npm run build:demo`, `npm run build` and `npm test`.
- In `demo`, run `npm ci --ignore-scripts` and `npm test`. Tests use in-memory PostgreSQL and a simulated inbox.
- From the repository root, check packaging with `docker --context desktop-linux buildx build --file demo/Dockerfile --output=type=cacheonly .`. The Docker build excludes local guest sign-in, the ATLAS backend, unrelated public assets, credentials, test data and the test database.
