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

Cloud operators can find the primary API and worker configuration, publishing steps and Vercel verification in the [private Cloud runbook](https://github.com/dograh-hq/dograh-cloud/blob/main/README.md#publishing-and-distribution). For the instructions matching a particular Dograh release, see `cloud/README.md` at its pinned revision.

Community and self-hosted Enterprise installations read public announcements from `https://app.dograh.com/api/updates/v1/feed`. Each installation applies audience, version and feature rules locally. Users can watch a linked video on demand. Dismissing the notice keeps the sidebar badge until the user visits **What’s new** or marks the posts as seen. Read history stays in the installation's onboarding records. Sync sends no user or workspace details.

For self-hosted Docker Compose, set `DOGRAH_UPDATES_MODE` in the deployment's `.env` and recreate the API and UI containers. For separate services, match the setting on the API, ARQ worker, and UI.

- `online` (default) fetches announcements at worker startup and twice daily. The UI server checks releases at `https://app.dograh.com/api/updates/v1/releases`. It falls back to GHCR if the releases endpoint is unavailable. For Enterprise notices during an outage, you can set `DOGRAH_ENTERPRISE_RELEASE` on the UI server to a confirmed private release. Both matching public image tags must also exist.
- `bundled` imports the snapshot included in the API image without outbound update checks.
- `disabled` hides announcements and skips both checks.

Release builds download one snapshot for both Community API architectures. Source builds and releases built during a feed outage include the two launch posts as their offline fallback. A failed refresh preserves previously imported posts and read receipts. The stack upgrade link only appears on a reachable self-hosted installation when a verified release can update at least one component without downgrading the other.
