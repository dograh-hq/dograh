# Workspaces, RBAC & Enterprise Licensing — v1 plan

**Distribution prototype (December 10).** The paid implementation lives in the private `ee/` git submodule. The historical task descriptions below predate that extraction. Public Docker builds now use Community components. The paired image build, loopback subscription registry, and test issuer are documented in the private repository's README.


Status: draft for agent execution · Owner: Abhishek · Created 2026-12-03

## Implementation status (2026-12-03, branch `t3/review-oss-account-switching`, uncommitted)

Built and tested on self-hosted (`oss` + `local` auth). Hosted (Stack) paths
are unit-tested but have not been run against Stack.

| Task | Status |
|---|---|
| T0.1 redirect, T0.2 membership check | Done |
| T0.3 MPS signup-grant check | **Not done** (MPS repo) |
| T1.1 migration, T1.2 names | Done. Existing orgs have no name and show as "Workspace <id>" until renamed |
| T2.1 `ee/` layout | Partly: `api/ee`, `ui/src/ee`, boundary test + ESLint rule, AGENTS.md. **Not done:** top-level LICENSE/README note, CLA note; `ee/LICENSE` is a placeholder |
| T2.2 entitlements, T2.3 licence verification | Done. No `DOGRAH_DEV_ENTITLEMENTS` override (a dev licence does the job). **The trusted key in `api/ee/licensing/keys.py` is a development key; replace before release** |
| T2.4 issuing tool | Dev-only script at `~/.dograh-license-dev/issue_license.py` on the dev box. **Production tool not done** |
| T2.5 MPS per-org enterprise flag | **Not done.** Hosted gets the cloud defaults for every org |
| T2.6 licence status in UI | Done in Platform Settings. No app-wide expiry banner; not added to `/health` |
| T3.1–T3.8 RBAC core | Done. Changes from the plan: added `calls.create`, `settings.read`, `members.read`, `org.ownership`; multiple owners instead of a transfer endpoint; no `RBAC_ENFORCE` shadow mode (every existing membership is backfilled as owner, so nothing is denied on day one); the error code is a response header (`X-Dograh-Error-Code`), `detail` stays a string; route inventory is the diff itself plus `api/tests/test_route_permissions.py`, not a separate file |
| T4.1, T4.2 membership (local) | Done. Switching, leaving and removing members are in core and need no licence; invitations, role changes and new workspaces are in `api/ee` |
| T4.3 Stack workspace management, T4.4 Stack sync | Shared Dograh workspace menu and management page. Dograh invitation links add the verified recipient to the Stack team with the invited Dograh role. Creation, rename, removal and selection call Stack. Background sync for changes made outside Dograh is pending. |
| T5.1–T5.3, T5.5 UI | Done (`/workspace`, `/invite/[token]`, shared workspace switcher for local and Stack auth) |
| T5.4 permission-aware UI | Partly: sidebar filtered by permission, agent builder read-only, refused actions show a toast. **Not done:** hiding every create/edit/delete button on list pages; a "no access" placeholder where transcripts are hidden |
| T6 service accounts | **Not done.** Interim: an API key acts with its creator's *current* role and stops working when they leave |
| T7 OIDC SSO | **Not done** |
| T8.1 test matrix | Partly: unit + DB-backed tests for roles, redaction, licence, invitations, guards; no Stack-mode integration run |
| T8.2 docs, T8.3 rollout, T8.4 Glik reply | **Not done** |

Before deploying to hosted, check for API keys whose creator has no membership
row in the key's organization; those keys would start returning 401:

```sql
select count(*) from api_keys k
left join organization_users m
  on m.user_id = k.created_by and m.organization_id = k.organization_id
where k.is_active and k.archived_at is null and m.user_id is null;
```

## Goal

One login, many named workspaces, with roles inside each workspace — working
the same under **Stack Auth (hosted)** and **local auth (self-hosted)** — with
the enterprise parts unlocked by a licence key on self-hosted installs.

Trigger: Glik (Roberto Calzavara, "Information request", 8 Nov; follow-up 30 Nov)
asked for a Retell-style workspace switcher on their self-hosted install
(`AUTH_PROVIDER=local`), named orgs, invites into an existing org, and
Microsoft (Entra ID) login. They listed multi-tenant support as a top-3
priority for migrating off Retell.

## v1 scope

In: org names · membership + invites + switcher on both auth backends ·
built-in roles + backend enforcement + call-content (transcript) gating ·
entitlements layer + offline licence key · `ee/` code layout · service
accounts for API keys · instance-level OIDC SSO for self-hosted (Entra, Google,
Okta, Keycloak) · docs.

Out (later): custom roles · per-organization SSO on cloud · native SAML ·
SCIM · per-workflow/folder grants · audit-log UI (v1 only records events) ·
subscription "Pro" plan · trial member caps · FOSS mirror without `ee/`.

## Decisions already made (do not re-litigate)

1. **Code layout:** enterprise code lives **in this repo** under `api/ee/` and
   `ui/src/ee/` with its own licence (PostHog/GitLab model). Core reaches it
   only through the `entitlements` interface and a small registry, never by
   direct import, so it can be moved to a private package later.
2. **Identity vs authorization split:** each auth backend only answers
   "who is this user, and which org did they pick?". Membership, role and
   permissions live in **Dograh's DB** and are checked by one shared code path.
   Roles are never stored in Stack.
3. **Permissions, not role names:** code checks `Perm.X`; roles are bundles.
   No `if role == "admin"` anywhere.
4. **Enforcement is backend-only;** the UI hides/disables but is never the guard.
   Default-deny, enforced by a CI test.
5. **Security code is OSS:** membership check, `require()`, content redaction
   and service accounts are core (BSD). The licence unlocks *assigning* roles,
   invites/multi-workspace on self-hosted, and SSO.
6. **Cloud (hosted):** every org gets workspaces, invites and built-in roles
   for free (match Retell). Enterprise flag per org (set by hand in MPS) unlocks
   custom roles / SSO / audit log later. No Pro plan.
7. **Self-hosted, no licence:** today's behaviour — one workspace per user,
   that user is owner. Licensed: invites, switcher, add-workspace, roles, SSO.
8. **Licence key:** Ed25519-signed, verified **offline** against a public key
   in the code. Expiry never breaks calls or existing access (Langfuse model).
9. **API keys → service accounts** (Grafana lesson): org-owned identities with
   their own role; existing keys migrate to service accounts.
10. **SSO:** generic OIDC first (covers Entra/Google/Okta/Keycloak); SAML via
    a Keycloak/Authentik bridge until demand justifies native SAML.

## Open decisions (defaults agents should assume unless told otherwise)

| # | Question | Default |
|---|---|---|
| D1 | Built-in role names & matrix | `owner`, `admin`, `editor`, `analyst`, `viewer` — matrix in T3.1 |
| D2 | Role for members who join via a Stack invite sent outside Dograh | org setting `default_member_role`, default `admin` on hosted (keeps today's behaviour) |
| D3 | Invite delivery on self-hosted | copyable invite link in v1; email only if SMTP is configured (later) |
| D4 | Licence text for `ee/LICENSE` | placeholder ("production use requires a subscription") — **needs a lawyer before release** |
| D5 | Unlock cloud-level features for self-hosted installs linked to a paying Dograh account | not in v1 |
| D6 | Session lifetime for SSO users | 12 h (local password users keep `OSS_JWT_EXPIRY_HOURS`, 720 h) |

## Rules for agents working on this plan

- Run the app with `devbox` only (`devbox setup`, `devbox up`, `devbox urls`). Never bare uvicorn/npm.
- Tests: `source venv/bin/activate && set -a && source api/.env.test && set +a && python -m pytest api/tests/...`
- **Test both auth modes.** To run a worktree as self-hosted: in `api/.env` set
  `DEPLOYMENT_MODE="oss"` and `AUTH_PROVIDER="local"`, `rm -rf ui/.next`,
  `devbox down && devbox up`. (`devbox setup`/`sync` copy the box env back —
  re-apply after.) Until T0.1 lands, open `/auth/login` directly on the devbox URL.
- Follow `api/AGENTS.md`: routes stay thin, DB access only via `db/` clients,
  every org-scoped read/write filtered by `organization_id`.
- After adding backend routes used by the UI: `cd ui && npm run generate-client`.
- Migrations: `./scripts/makemigrate.sh "..."`. Only one task at a time adds a
  migration; rebase onto the current alembic head before opening the PR.
- One PR per task (or per batch where noted). MPS tasks get their own PR in
  `model_services`. **Never merge or close a PR without Abhishek's per-PR go-ahead.**
- Each PR description: what changed, how it was tested in **both** auth modes,
  screenshots for UI.

---

## Phase 0 — Fixes and prerequisites (start immediately, all parallel)

- [x] **T0.1 Fix OSS login redirect to `localhost`** · UI · S
  - `ui/src/middleware.ts:66` builds `new URL('/auth/login', request.url)`;
    behind a proxy Next reports its own host (`localhost:3007`), so users land
    on `https://localhost:3007/`. Verified: Next honours `X-Forwarded-Proto` but
    ignores `Host`/`X-Forwarded-Host`.
  - Fix: return a relative redirect —
    `new NextResponse(null, { status: 307, headers: { Location: '/auth/login' } })`
    (preserve `?next=` if added later).
  - Accept: through the devbox URL with local auth, `/` → `/auth/login` on the
    same host. Unit test for the middleware.

- [x] **T0.2 Check membership on every request** · API core · M
  - Today local auth trusts `users.selected_organization_id` and API keys
    (`api/db/api_key_client.py::validate_api_key`) never check membership.
  - Add `db_client.get_membership(user_id, organization_id)`; in
    `api/services/auth/depends.py` (`_handle_oss_auth`, `_handle_api_key_auth`,
    Stack path, `get_user_ws`) and `api/mcp_server/auth.py`, reject with 403 when
    the user is not a member of the org they are acting in.
  - Accept: removing a row from `organization_users` immediately blocks that
    user's JWT and their API keys for that org. Tests in `api/tests/test_auth_depends.py`.

- [ ] **T0.3 MPS: make sure extra workspaces can't farm the signup grant** · MPS · S
  - `ensure_signup_grant` (`api/services/mps_billing.py:46`) claims once "per
    person and organization"; MPS decides eligibility.
  - Investigate in `model_services`: can one person creating N workspaces get N
    grants? If yes, make eligibility per person (verified email / Stack user id).
  - Accept: test in MPS proving a second workspace by the same person gets no grant.

## Phase 1 — Data model

- [x] **T1.1 Migration: names, roles, invites** · API core · M · depends: —
  - `organizations.name` (nullable text), `organizations.default_member_role`
    (text, default `'admin'`).
  - `organization_users.role` (text, not null, server default `'owner'`,
    backfill every existing row as `owner`), `organization_users.created_at`.
  - New `organization_invitations`: id, organization_id, email, role,
    token_hash, invited_by_user_id, created_at, expires_at, accepted_at,
    revoked_at, stack_invitation_id (nullable). Unique pending invite per (org, email).
  - DB client methods + Pydantic schemas. No behaviour change.
  - Accept: migration up/down clean on a copy of the dev DB; existing users
    unaffected.

- [x] **T1.2 Org names end to end** · API core + UI · S · depends: T1.1
  - Stack path: write the Stack team display name into `organizations.name`
    (`_stack_team_name` already exists in `depends.py`).
  - Local signup (`api/routes/auth.py`): default name "<email local-part>'s workspace".
  - `PATCH /organizations/current` `{name}` (needs `org.manage`, after T3.2;
    ship without permission and add it in T3.4 if T3.2 isn't merged yet).
  - Show the name in the sidebar instead of `org_oss_…`.

## Phase 2 — Entitlements and licensing

- [ ] **T2.1 `ee/` layout and boundary checks** · repo · S
  - Create `api/ee/__init__.py`, `ui/src/ee/`, `ee/LICENSE` (placeholder, D4);
    top-level `LICENSE`/README note: "BSD-2 except `ee/` directories".
  - CI check that core doesn't import `api.ee` except via the registry
    (import-linter contract or a pytest that scans imports); ESLint
    `no-restricted-imports` for `@/ee/*` outside allowed files.
  - CONTRIBUTING: contributions to `ee/` need a CLA.

- [x] **T2.2 Entitlements interface** · API core · M · depends: T2.1
  - `api/services/entitlements/`: `has(org_id, Feature.X)`, `limit(org_id, name)`.
    Features: `multi_workspace`, `member_invites`, `role_assignment`,
    `sso_oidc`, `audit_log`, `custom_roles` (reserved).
  - Resolution: hosted (`DEPLOYMENT_MODE != "oss"`) → cloud defaults (workspaces,
    invites, built-in roles on) + enterprise flag from MPS (T2.5; stub until then);
    self-hosted → licence (T2.3); no licence → all off.
  - Dev override for local testing only (e.g. `DOGRAH_DEV_ENTITLEMENTS=all`,
    refused unless `ENVIRONMENT=local`).
  - Gated endpoints return 403 `{"code": "feature_not_licensed", "feature": ...}`.

- [x] **T2.3 Licence key verification** · API `ee/` · M · depends: T2.2
  - Format: Ed25519-signed token (EdDSA JWT or PASETO v4.public). Claims:
    `iss`, `sub` (customer), `iat`, `nbf`, `exp`, `features[]`, `limits{}`,
    `grace_days`, optional `install_id`. `kid` for key rotation.
  - Public key(s) in `api/ee/licensing/keys.py`. **No private key in this repo.**
  - Source: env `DOGRAH_LICENSE_KEY`, or uploaded via Settings and stored in DB
    (env wins). Verify at startup + cache; re-verify on change.
  - Expiry: warning from 30 days out → grace period → after grace: no new
    invites, role changes, workspaces or SSO config. Existing members, roles,
    SSO logins already configured, calls and campaigns keep working.
  - Accept: tests for valid, expired, in-grace, wrong signature, unknown kid, tampered features.

- [ ] **T2.4 Licence issuing tool** · MPS (private) · S · depends: T2.3 format
  - CLI in `model_services` (or ops tooling) to generate keypairs and sign
    licences. Private key stored outside both repos (secrets manager).
  - Accept: a key it signs verifies in T2.3.

- [ ] **T2.5 MPS: per-org enterprise flag for hosted** · MPS + API · S
  - MPS stores an `enterprise` flag (and future limits) per org; endpoint for
    the dograh API to read entitlements; dograh caches in Redis (TTL ~5 min).
  - Set by hand for contract customers; no billing integration.

- [ ] **T2.6 Licence status in the API and UI** · API + UI · S · depends: T2.3
  - Expose licence/entitlement status in `/api/v1/health` (public bits only)
    and the user context endpoint (T3.9).
  - UI: Settings → Licence page (paste key, show customer/expiry/features) on
    self-hosted; banner when expiring/expired.

## Phase 3 — RBAC core (OSS)

- [x] **T3.1 Permission catalogue and built-in roles** · API core · S
  - `api/services/authz/permissions.py`:
    `workflows.read|write|publish`, `calls.read` (list, status, duration, cost),
    `calls.content.read` (transcripts, recordings, extracted variables, logs,
    live monitoring), `campaigns.read|write|run`, `telephony.manage`,
    `credentials.manage` (model connections, tool secrets, KB), `members.manage`,
    `org.manage`, `billing.read`, `api_keys.manage`, `license.manage`.
  - Built-in roles (D1):
    | Role | Grants |
    |---|---|
    | owner | everything + ownership transfer |
    | admin | everything except ownership transfer |
    | editor | workflows.*, calls.*, campaigns.*, telephony/credentials read-use only |
    | analyst | workflows.read, calls.read, calls.content.read, campaigns.read |
    | viewer | workflows.read, calls.read, campaigns.read |
  - Unit tests asserting the matrix.

- [ ] **T3.2 `require()` dependency and `AuthContext`** · API core · M · depends: T0.2, T1.1, T3.1
  - `Depends(require(Perm.X, ...))` → `AuthContext(user, organization_id, role,
    permissions, actor_type: user|service_account)`; loads membership once per request.
  - 403 `{"code": "permission_denied", "permission": ...}`.
  - Without the `role_assignment` entitlement every member resolves as owner
    (keeps unlicensed self-hosted behaviour).
  - **Shadow mode** flag (`RBAC_ENFORCE=false` → log denials, don't block) for
    the hosted rollout.

- [x] **T3.3 Route inventory** · API core · S · depends: T3.1
  - Generate a table of every route (method, path, current dependency,
    proposed permission, public?) into `plans/route-permissions.md` for review
    **before** T3.4 starts. Mark public routes (`/telephony/*`, `/public/*`,
    embeds, health, auth) explicitly.

- [ ] **T3.4 Apply permissions to every route** · API core · L · depends: T3.2, approved T3.3
  - Split into parallel PRs by router (each replaces `get_user` /
    `get_user_with_selected_organization` with `require(...)`):
    - [x] a. `workflow.py`, `workflow_builder.py`, `workflow_recording.py`, `workflow_text_chat.py`, `node_types.py`, `folder.py`
    - [x] b. `campaign.py`, `reports.py`
    - [x] c. `telephony.py` (authenticated parts), `turn_credentials.py`, `webrtc_signaling.py`, `agent_stream.py`
    - [x] d. `model_connections.py`, `credentials.py`, `tool.py`, `knowledge_base.py`, `tts_cache.py`
    - [x] e. `organization.py`, `organization_usage.py`, `user.py`, `service_keys.py`, `dograh_account_connect.py`, `s3_signed_url.py`
    - [x] f. MCP server tools (`api/mcp_server/`) and websocket auth (`get_user_ws`)
  - `superuser.py` keeps `get_superuser` (platform admin, not a workspace role).

- [x] **T3.5 Default-deny CI test** · API core · S · depends: T3.2
  - Walk `app.routes`; fail if an authenticated route has no `require()` and is
    not in an explicit `PUBLIC_ROUTES` allowlist. Lands before or with T3.4.

- [x] **T3.6 Call-content redaction** · API core · M · depends: T3.2
  - One helper (e.g. `api/services/authz/redaction.py`) that strips transcript,
    recording URLs, extracted variables/gathered context and logs when
    `calls.content.read` is missing.
  - Apply everywhere content leaves the API: workflow run list/detail
    (`workflow.py`), `workflow_recording.py`, `s3_signed_url.py` (deny),
    CSV/report exports (`api/services/reports/run_report.py`, `daily_report.py`),
    `organization_usage.py`, `organization.py`, `telephony.py`,
    `workflow_text_chat.py`, live monitoring websocket, MCP `call_history` tool.
  - Accept: tests per path — `analyst` sees content, `viewer` gets metadata only.

- [x] **T3.7 Role-change guards** · API core · S · depends: T3.2
  - Nobody grants a role above their own; last owner can't be removed or
    demoted; ownership transfer only by owner; structured log event for every
    membership/role/invite change (feeds the audit log later).

- [x] **T3.8 User context endpoint** · API core · S · depends: T3.2, T2.2
  - Extend `/auth/user` (or `/auth/me`) to return: current org (id, name),
    role, permissions, memberships list (id, name, role), entitlements, licence
    status. Regenerate the UI client.

## Phase 4 — Membership on both auth backends

- [x] **T4.1 Membership service interface** · API core · M · depends: T1.1, T3.2
  - `api/services/membership/`: `list_for_user`, `create_workspace`, `invite`,
    `accept_invite`, `revoke_invite`, `remove_member`, `change_role`, `switch`,
    `rename`, `leave`. Picks the implementation from `AUTH_PROVIDER`.
  - Routes under `/organizations/...`; each gated by permission and entitlement.

- [x] **T4.2 Local implementation** · API `ee/` (+ core plumbing) · L · depends: T4.1, T2.3
  - `POST /organizations` create workspace (`multi_workspace`); bootstrap it
    with `ensure_organization_bootstrapped`.
  - `POST /organizations/switch` → membership check → update `selected_organization_id`.
  - Invites: create (token, hashed in DB, 7-day expiry), list, revoke; accept via
    `/invite/{token}` — logged-in user joins; new user signs up with the email
    pre-filled (allowed even when public signup is disabled).
  - Remove member: delete row; reset that user's `selected_organization_id` if it pointed there.
  - Unlicensed: create/invite/switch return `feature_not_licensed`.

- [ ] **T4.3 Stack implementation** · API core · M · depends: T4.1
  - Invite → Stack team invitation (server API) + pending row in
    `organization_invitations` holding the role; when the mirrored membership
    appears, apply the pending role, else `default_member_role`.
  - Remove → Stack remove-member API + delete row. Rename → Stack team update + `organizations.name`.
  - Switch stays client-side (`setSelectedTeam`) — Stack rejects teams the user isn't in.

- [ ] **T4.4 Stack membership sync** · API core · M · depends: T4.3
  - Webhook route for Stack team-membership created/deleted and team
    updated/deleted (verify signatures; confirm event names in Stack docs);
    allowlist it in T3.5.
  - ARQ periodic reconcile job as a backstop (deletes stale rows, syncs names).
  - Accept: removing a member in Stack revokes their API keys/service-account
    access and removes them from member lists within one sync cycle.

## Phase 5 — UI

- [x] **T5.1 Unified workspace switcher** · UI · M · depends: T3.8
  - Replace `ui/src/components/layout/SidebarTeamSwitcher.tsx` with a Dograh
    component fed by the user context: workspace name + initial avatar, search,
    check on active, role badge, "Add another workspace" (hidden/upsell when not
    entitled). Calls `setSelectedTeam` (stack) or `POST /organizations/switch`
    (local), then reloads.
  - Keep the `!user` unmount guard lesson (Sentry JAVASCRIPT-NEXTJS-2Z) and its test.
  - Reference: Retell screenshots in Roberto's 8 Nov email.

- [x] **T5.2 Members page** · UI · M · depends: T4.2/T4.3
  - List members (name, email, role), invite (email + role), pending invites
    (copy link, revoke), change role, remove, leave. Upgrade prompt when unlicensed.

- [x] **T5.3 Invite accept page** · UI · S · depends: T4.2
  - `/invite/[token]`: login-or-signup flow; add to `PUBLIC_PATHS` in middleware.

- [ ] **T5.4 Permission-aware UI** · UI · L · depends: T3.8
  - `usePermissions()` hook. Hide/disable create/edit/delete/publish/run actions.
  - Read-only workflow builder (no drag, edit, save, publish).
  - Transcripts/recordings replaced by a "no access" placeholder without `calls.content.read`.
  - Handle `permission_denied` / `feature_not_licensed` with `detailFromError` + toast.

- [x] **T5.5 Workspace settings** · UI · S · depends: T1.2, T4.1
  - Rename, default member role, leave workspace.

## Phase 6 — Service accounts (API keys)

- [ ] **T6.1 Service accounts model + migration** · API core · M · depends: T3.2
  - `service_accounts` (org-owned, name, role, created_by). API keys belong to a
    service account. Migrate each existing key to a service account with role
    `admin` (keeps behaviour), preserving `created_by`.
  - Key auth (`_handle_api_key_auth`, MCP auth) returns an `AuthContext` with
    `actor_type=service_account` and the account's role.
  - Creating an account: role can't exceed the creator's.

- [ ] **T6.2 Service accounts UI + docs/SDK** · UI + docs · M · depends: T6.1
  - Replace the API keys page with service accounts → keys. Update docs and SDK examples.

## Phase 7 — SSO for self-hosted (instance-level OIDC, `ee/`)

- [ ] **T7.1 `user_identities` table** · API · S
  - (issuer, subject) unique → user_id; email at link time; created_at, last_login_at.

- [ ] **T7.2 OIDC login** · API `ee/` + UI · L · depends: T7.1, T2.3
  - Authlib, authorization code + PKCE, `state` + `nonce`; validate signature
    (JWKS), `iss`, `aud`, `exp`, `nonce`.
  - Config env: `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`,
    `OIDC_ALLOWED_TENANTS` (Entra `tid`), `OIDC_ALLOWED_DOMAINS`,
    `OIDC_DEFAULT_ORG`, `OIDC_DEFAULT_ROLE`, `OIDC_BUTTON_LABEL`,
    `PUBLIC_BASE_URL` (redirect URI).
  - Link by (iss, sub) — **never by email alone**; link to an existing account
    only if `email_verified` and the domain is allowed (nOAuth lesson). On Entra
    reject tokens whose `tid` isn't allowed (`/common` accepts any tenant).
  - Just-in-time provisioning into the default org with the default role;
    issue the normal local JWT with SSO lifetime (D6).
  - Login page: "Sign in with <label>" button when configured.

- [ ] **T7.3 Enforce SSO + break-glass** · API `ee/` · S · depends: T7.2
  - Setting to disable password login for everyone except designated
    break-glass owner(s).

- [ ] **T7.4 SSO setup guides** · docs · S · depends: T7.2
  - Microsoft Entra ID (for Glik), Google Workspace, Okta, Keycloak (incl. as
    SAML bridge). Redirect URI behind reverse proxies.

## Phase 8 — Tests, docs, rollout

- [ ] **T8.1 Auth-mode × role test matrix** · API tests · M · depends: Phase 3–4
  - Fixtures that run key flows under `stack` (mocked Stack) and `local`, for
    each built-in role: workflow CRUD, publish, run, view call list, view
    transcript, invite, switch, remove.

- [ ] **T8.2 Public docs** · docs · M
  - Workspaces & members, roles & permissions matrix, service accounts,
    self-hosted licence key, SSO. (Mintlify under `docs/`.)

- [ ] **T8.3 Hosted rollout** · ops · S · depends: T3.4, T4.4
  - Deploy with `RBAC_ENFORCE=false` (shadow) → watch denial logs for a week →
    fix any wrong mappings → enforce. Backfill check: every hosted membership is `owner`.

- [ ] **T8.4 Glik** · business · S
  - Reply to Roberto's 30 Nov email with status/timeline for workspaces,
    invites, roles and Microsoft SSO (OIDC).
  - Issue Glik a licence key (T2.4) once T4.2 ships; walk them through the upgrade.

## Suggested execution waves

| Wave | Tasks (parallel within a wave) |
|---|---|
| 1 | T0.1, T0.2, T0.3, T1.1, T2.1, T3.1 |
| 2 | T1.2, T2.2, T3.2, T3.3, T3.5, T2.4 |
| 3 | T2.3, T2.5, T3.4a–f (after T3.3 is approved), T3.6, T3.7, T4.1 |
| 4 | T2.6, T3.8, T4.2, T4.3, T6.1 |
| 5 | T4.4, T5.1–T5.5, T6.2, T7.1 |
| 6 | T7.2–T7.4, T8.1–T8.4 |

Hot spots to serialize: `api/services/auth/depends.py` (T0.2 → T3.2 → T6.1),
alembic migrations (one at a time), `ui/src/components/layout/AppSidebar.tsx`.

## v1 done when

- On a self-hosted install with a licence: a user signs in (password or
  Entra), sees named workspaces in the switcher, switches, invites a colleague
  as `analyst`, and that colleague can read workflows and transcripts but
  can't edit anything — enforced by the API, not just hidden.
- Same flows work on hosted through Stack Auth, with no change for existing users.
- Without a licence, self-hosted behaves exactly as before.
- Every authenticated route declares a permission (CI-enforced); no path
  returns transcripts or recordings to a role without `calls.content.read`.
- Removing a member cuts their sessions' and service accounts' access to that org.

## References

- Langfuse licence key & RBAC: https://langfuse.com/self-hosting/license-key · https://langfuse.com/docs/administration/rbac
- Dify workspaces/roles: https://docs.dify.ai/en/self-host/use-dify/workspace/team-members-management
- PostHog `ee/` layout: https://github.com/posthog/posthog
- GitLab single codebase: https://about.gitlab.com/blog/merging-ce-and-ee-codebases/ · https://docs.gitlab.com/development/ee_features
- Grafana service accounts: https://grafana.com/blog/grafana-update-service-account-tokens-are-replacing-api-keys
- Oso roles guide: https://osohq.com/post/roles-guide · WorkOS multi-tenant RBAC: https://workos.com/blog/how-to-design-multi-tenant-rbac-saas
- Retell access control (Glik's reference): https://docs.retellai.com/accounts/access-control.md · Vapi roles/plans: https://docs.vapi.ai/enterprise/plans
