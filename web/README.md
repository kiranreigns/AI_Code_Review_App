# Dashboard

The web dashboard for AI Code Review: Next.js (App Router, TypeScript), Tailwind CSS with shadcn/ui, and TanStack Query. It is a client of the FastAPI server in the parent directory and has no database of its own.

```bash
cd web
npm ci
cp .env.example .env.local     # API_URL defaults to http://localhost:8000
npm run dev                    # http://localhost:3000
```

Signing in needs the API to be set up for GitHub sign-in (see "Dashboard API and sign-in" in the main README).

| Command | What it does |
| --- | --- |
| `npm run dev` | Development server |
| `npm run build` / `npm start` | Production build and server |
| `npm run lint` / `npm run typecheck` | ESLint, and the TypeScript check |
| `npm run gen:api` | Regenerate `src/lib/api/schema.d.ts` from `openapi.json` |
| `npm run test:e2e` | Browser tests (Playwright) against a mock API. The first time, run `npx playwright install chromium` |

## How it fits together

- **The browser never sees the session token.** `src/app/auth/*` handles the GitHub sign-in on the server and keeps the API's session token in an httpOnly cookie. `src/app/api/[...path]/route.ts` forwards the dashboard's calls to the API with that token, only for the routes the dashboard uses.
- **Types come from the API.** `openapi.json` is exported from FastAPI (`uv run python scripts/export_openapi.py` in the parent directory), and `npm run gen:api` turns it into TypeScript types used by every call. A test in the backend suite fails when `openapi.json` is out of date, and CI fails when the generated types are.
- **`src/proxy.ts`** only sends people without a session to the sign-in page. The API checks the token on every request.
- **Next.js here is a recent version** with changes from older ones (for example `middleware` is now `proxy`). The docs for the installed version are in `node_modules/next/dist/docs/`.

After changing the API:

```bash
uv run python scripts/export_openapi.py && (cd web && npm run gen:api)
```
