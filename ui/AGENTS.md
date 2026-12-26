# UI - Frontend Application

Next.js 15 frontend for the Dograh voice AI platform.

## Project Structure

```
ui/
├── src/
│   ├── app/          # Next.js App Router pages
│   ├── components/   # React components
│   ├── lib/          # Utilities and configurations
│   ├── client/       # Auto-generated API client
│   ├── context/      # React context providers
│   ├── hooks/        # Custom React hooks
│   ├── constants/    # Application constants
│   └── types/        # TypeScript type definitions
├── public/           # Static assets
└── package.json
```

## Where to Find Things

| Looking for...      | Go to...                                             |
| ------------------- | ---------------------------------------------------- |
| Pages/routes        | `src/app/` - Next.js App Router (file-based routing) |
| Reusable components | `src/components/` - organized by feature             |
| Base UI primitives  | `src/components/ui/` - shadcn/ui components          |
| Workflow builder    | `src/components/flow/` - React Flow based            |
| API calls           | `src/client/` - auto-generated from OpenAPI spec     |
| Auth utilities      | `src/lib/auth/`                                      |
| Helper functions    | `src/lib/utils.ts`                                   |
| Global state        | `src/context/` - React context providers             |

## Tech Stack

- Next.js 15 with App Router, React 19, TypeScript
- Tailwind CSS with shadcn/ui components
- Zustand for state management
- @xyflow/react for workflow builder

## API Client

The `src/client/` directory is generated from the backend's OpenAPI spec. Whenever you add or
change an API route the UI uses, regenerate it with the api venv active and `api/.env` sourced:

```bash
npm run generate-client
```

It builds the spec from the code in this checkout, not from a running server, and covers the
Community API only, so the result is the same on every machine. CI fails a PR whose client is
out of date. Never edit the generated files by hand.

Routes added by the Enterprise package are not in this client. When that package is staged, the
same command also writes their client to `ee/ui/ee/client`, which is committed in the private
`ee` repository and imported by Enterprise UI code only. Open-source UI code that needs an
Enterprise call goes through `@/ee`.

## Conventions

### File Uploads

Always use a hidden `<input type="file">` with a visible `<Button>` that triggers it via `fileInputRef.current?.click()`. Never use a visible `<Input type="file">` — the native file input styling is inconsistent and confusing. Show the selected filename next to or below the button.

### Authenticated API Calls

Components that make API calls must wait for auth to be ready before fetching. Use `useAuth()` and guard the `useEffect` with `authLoading` and `user`:

```tsx
const { user, loading: authLoading } = useAuth();
const hasFetched = useRef(false);

useEffect(() => {
  if (authLoading || !user || hasFetched.current) return;
  hasFetched.current = true;
  fetchData();
}, [authLoading, user]);
```

The auth interceptor (which attaches the Bearer token) is only registered once auth is fully loaded. Fetching before that sends unauthenticated requests that silently fail.

### API Error Handling

The generated client does **not** throw on HTTP error responses — it resolves to `{ data, error }`. A `try/catch` only catches network failures, so a 4xx/5xx slips through silently if you only check `response.data`. Always check `response.error`:

```tsx
const response = await someApiCall({ ... });
if (response.error) {
  setError(detailFromError(response.error, "Failed to save thing"));
  return;
}
// ...use response.data
```

Use `detailFromError` from `@/lib/apiError` to turn the error into a string — never render `error.detail` directly. FastAPI returns `detail` as a string for `HTTPException` but as an **array** of `{ msg, loc, ... }` objects for 422 validation errors; passing that array to React (`{error}`) crashes the page with "Objects are not valid as a React child". The helper normalizes both shapes and takes an optional fallback message.

### Permissions and Enterprise UI

`useAccess()` (`src/context/AccessContext.tsx`) exposes the signed-in member's workspace, role, permissions and enabled features:

```tsx
const { can, hasFeature } = useAccess();
{can(Perm.WORKFLOWS_WRITE) && <Button onClick={save}>Save</Button>}
```

Use it to hide or disable controls a role cannot use. It is presentation only: the API enforces permissions, and a 403 that carries the `permission_denied` error code shows a toast automatically. `can()` returns true while access is loading or after it fails to load, so never treat it as a security check. Permission and feature names live in `src/lib/access/permissions.ts` and mirror the backend.

`src/ee` provides the Community fallback. Enterprise builds overlay the private `ee/ui/ee` entry point. Import it from `"@/ee"` only (ESLint rejects deeper imports).

## Development

```bash
npm install
npm run dev    # Runs on port 3000
```
