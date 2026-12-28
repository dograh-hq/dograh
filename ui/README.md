This is a [Next.js](https://nextjs.org) project bootstrapped with [`create-next-app`](https://nextjs.org/docs/app/api-reference/cli/create-next-app).

## Getting Started

First, run the development server:

```bash
npm run dev
# or
yarn dev
# or
pnpm dev
# or
bun dev
```

### Login Flow

1. The redirection happens server side using `ui/src/stack.tsx` after the user has logged in.

### Sentry and PostHog

1. Initialized in `ui/src/instrumentation-client.ts`

### Product updates and release checks

Publish once from **Superadmin → Manage product updates** on the primary Cloud installation. The primary API and its worker use `DOGRAH_UPDATES_MODE=publisher`. A Superadmin can preview, publish, edit, or withdraw posts. Every post and video link is public. Audience, minimum version, and feature settings control in-app visibility and notifications. Keep confidential information out of posts.

When the primary worker first starts with an empty publisher, it loads the approved Live Calls and Agent Sharing posts. IDs 1 and 2 are reserved for them so an offline installation recognizes those posts when it first syncs. Editing or withdrawing either post survives worker restarts.

On the existing **app.dograh.com** Vercel project, set the server-only `DOGRAH_UPDATES_ORIGIN` to the HTTPS origin of that primary API. Leave it unset on other UI deployments. After deploying, verify both public GET routes without signing in.

- `/api/updates/v1/feed` reads the primary API's `/api/v1/updates/catalog`. It contains published content, revision numbers, and withdrawn IDs. A withdrawal stops future distribution after caches refresh. Copies in existing offline images remain available until the installation syncs or imports a newer snapshot.
- `/api/updates/v1/releases` checks all pages of the Community UI and API image tags on GHCR. After verifying both private Enterprise artifacts are available, set `DOGRAH_ENTERPRISE_RELEASE` on Vercel to the matching numeric version and redeploy. Leave it unset if the release is unconfirmed.

Vercel caches successful responses for five minutes. Other Cloud regions sync at worker startup and every five minutes. Self-hosted installations sync at worker startup and twice daily. Visits, dismissals, and badges use the local database. Sync never sends user or workspace details to the publisher.

For self-hosted Docker Compose, set `DOGRAH_UPDATES_MODE` in the deployment's `.env` and recreate the API and UI containers. For separate services, match the setting on the API, ARQ worker, and UI.

- `online` (default) fetches public announcements and checks releases. The UI server falls back to GHCR if the releases endpoint is unavailable. For Enterprise notices during an outage, you can set `DOGRAH_ENTERPRISE_RELEASE` on the UI server to a confirmed private release. Both matching public image tags must also exist.
- `bundled` imports the snapshot included in the API image without outbound update checks.
- `disabled` hides announcements and skips both checks.

Release builds download one snapshot for both Community API architectures. Source builds and releases built during a feed outage include the two launch posts as their offline fallback. A failed refresh preserves previously imported posts and read receipts. The stack upgrade link only appears on a reachable self-hosted installation when a verified release can update at least one component without downgrading the other.
