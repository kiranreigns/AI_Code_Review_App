// A stand-in for the FastAPI server, for the browser tests. Its data and answers are typed
// against the generated schema, so an API change that breaks the dashboard fails the typecheck.
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import type { components } from "../src/lib/api/schema";

type S = components["schemas"];

export const TOKEN = "crs_e2e_token";
const PORT = Number(process.env.MOCK_API_PORT ?? 4010);
const WEB = process.env.WEB_PUBLIC_URL ?? "http://localhost:3100";

const accounts: S["AccountOut"][] = [
  { id: 1, login: "acme", type: "Organization", repository_count: 2 },
  { id: 2, login: "alice", type: "User", repository_count: 1 },
];
const repositories: Record<number, S["RepositoryOut"] & { account: number }> = {
  1: { id: 1, account: 1, full_name: "acme/web", private: true, auto_review: true, can_admin: true, review_count: 25, last_review_at: minutesAgo(5) },
  2: { id: 2, account: 1, full_name: "acme/api", private: true, auto_review: true, can_admin: false, review_count: 1, last_review_at: minutesAgo(120) },
  3: { id: 3, account: 2, full_name: "alice/notes", private: false, auto_review: true, can_admin: true, review_count: 0, last_review_at: null },
};
const user: S["UserOut"] = { id: 1, login: "alice", name: "Alice", avatar_url: null };

function minutesAgo(n: number): string {
  return new Date(Date.now() - n * 60_000).toISOString().replace("Z", "");
}

function summary(id: number, repositoryId: number, pr: number): S["ReviewSummaryOut"] {
  const detailed = id === 25;
  return {
    id,
    repository_id: repositoryId,
    repository: repositories[repositoryId].full_name,
    pr_number: pr,
    pr_title: detailed ? "Add the export endpoint" : `Change number ${pr}`,
    head_sha: `${id}`.padStart(40, "a"),
    base_sha: id === 24 ? "b".repeat(40) : null,
    sender: "octocat",
    status: id === 23 ? "failed" : "completed",
    error: id === 23 ? "GitHub refused access" : null,
    received_at: minutesAgo(id),
    review_status: "posted",
    review_url: `https://github.com/${repositories[repositoryId].full_name}/pull/${pr}#pullrequestreview-${id}`,
    findings: detailed ? { critical: 1, major: 0, minor: 1, nit: 1 } : { critical: 0, major: 0, minor: 0, nit: 0 },
  };
}

function detail(id: number): S["ReviewDetailOut"] {
  const repositoryId = id === 100 ? 2 : 1;
  const base = summary(id, repositoryId, id === 100 ? 7 : id);
  if (id !== 25) return { ...base, notes: null, files: [] };
  return {
    ...base,
    notes: null,
    files: [
      {
        id: 1,
        path: "app/export.py",
        status: "completed",
        summary: "The endpoint works, but it reads every row into memory.",
        error: null,
        findings: [
          { line: 12, end_line: 14, severity: "critical", category: "security", title: "SQL built from user input", body: "The `table` parameter goes straight into the query.", suggestion: 'cur.execute("SELECT * FROM exports WHERE id = %s", (export_id,))' },
          { line: 30, end_line: null, severity: "minor", category: "performance", title: "All rows are loaded at once", body: "Stream the rows instead.", suggestion: null },
          { line: null, end_line: null, severity: "nit", category: "style", title: "Module has no docstring", body: "", suggestion: null },
        ],
      },
      { id: 2, path: "docs/export.md", status: "completed", summary: "Documentation only.", error: null, findings: [] },
      { id: 3, path: "app/huge.py", status: "failed", summary: null, error: "The file is too large to review.", findings: [] },
    ],
  };
}

function usage(days: number): S["UsageOut"] {
  return {
    days,
    reviews: days,
    files_reviewed: days * 2,
    findings: { critical: 1, major: 2, minor: 3, nit: 4 },
    repositories: [{ repository_id: 1, full_name: "acme/web", reviews: days }],
  };
}

const state = { patches: [] as { id: number; auto_review: boolean }[], loggedOut: 0, exchanged: 0, hits: 0, installTarget: null as string | null };
function reset() {
  state.patches = [];
  state.loggedOut = 0;
  state.exchanged = 0;
  state.hits = 0;
  state.installTarget = null;
  repositories[1].auto_review = true;
}

function send(res: ServerResponse, status: number, body?: unknown, headers: Record<string, string> = {}) {
  res.writeHead(status, { "content-type": "application/json", ...headers });
  res.end(body === undefined ? undefined : JSON.stringify(body));
}

async function readBody(req: IncomingMessage): Promise<string> {
  let text = "";
  for await (const chunk of req) text += chunk;
  return text;
}

const server = createServer(async (req, res) => {
  const url = new URL(req.url ?? "/", `http://localhost:${PORT}`);
  const path = url.pathname;
  const method = req.method ?? "GET";

  // Test controls
  if (path === "/__reset" && method === "POST") return reset(), send(res, 204);
  if (path === "/__state") return send(res, 200, state);

  state.hits += 1; // every request that isn't a test control

  // A stand-in for GitHub's approval page: approve at once and go back to the app.
  if (path === "/mock-github/authorize") {
    res.writeHead(302, { location: `${WEB}/auth/callback?code=good-code&state=${url.searchParams.get("state")}` });
    return res.end();
  }

  // A stand-in for GitHub's install page, which comes back to the Setup URL.
  if (path === "/mock-github/install") {
    state.installTarget = url.searchParams.get("target");
    res.writeHead(302, { location: `${WEB}/auth/login?installation_id=7&setup_action=install` });
    return res.end();
  }

  if (path === "/auth/github/url") {
    const wanted = url.searchParams.get("state") ?? "";
    if (!/^[A-Za-z0-9._~-]{16,200}$/.test(wanted)) return send(res, 422, { detail: [] });
    return send(res, 200, { url: `http://localhost:${PORT}/mock-github/authorize?state=${wanted}` } satisfies S["AuthorizeUrlOut"]);
  }
  if (path === "/auth/github/exchange" && method === "POST") {
    const body = JSON.parse((await readBody(req)) || "{}") as { code?: string };
    if (body.code !== "good-code") return send(res, 400, { detail: "GitHub did not accept the sign-in. Start again." });
    state.exchanged += 1;
    const expires = new Date(Date.now() + 24 * 3600_000).toISOString().replace("Z", "");
    return send(res, 200, { token: TOKEN, token_type: "bearer", expires_at: expires, user } satisfies S["SessionOut"]);
  }

  // Someone who signed in but has not installed the App anywhere.
  const isNew = req.headers.authorization === "Bearer crs_new";
  const signedIn = isNew || req.headers.authorization === `Bearer ${TOKEN}`;
  if (path === "/auth/logout" && method === "POST") {
    if (!signedIn) return send(res, 401, { detail: "Not signed in, or the session has expired" });
    state.loggedOut += 1;
    return send(res, 204);
  }
  if (!signedIn) return send(res, 401, { detail: "Not signed in, or the session has expired" });

  if (path === "/me") return send(res, 200, user);
  if (path === "/accounts") return send(res, 200, isNew ? [] : accounts);

  if (path === "/installation-targets") {
    const targets: S["InstallationTargetOut"][] = [
      { github_id: 1, login: "alice", type: "User", avatar_url: null, installed: !isNew },
      { github_id: 900, login: "acme", type: "Organization", avatar_url: null, installed: !isNew },
      { github_id: 901, login: "newco", type: "Organization", avatar_url: null, installed: false },
    ];
    return send(res, 200, targets);
  }
  if (path === "/installation-targets/url") {
    const target = url.searchParams.get("target");
    if (target === "1") return send(res, 503, { detail: "The GitHub App is not set up on this server" });
    return send(res, 200, { url: `http://localhost:${PORT}/mock-github/install?target=${target ?? "none"}` } satisfies S["AuthorizeUrlOut"]);
  }

  let m = path.match(/^\/accounts\/(\d+)\/repositories$/);
  if (m) {
    const rows = Object.values(repositories).filter((r) => r.account === Number(m![1]));
    return rows.length ? send(res, 200, rows.map(({ account, ...r }) => (void account, r))) : send(res, 404, { detail: "Not found" });
  }
  m = path.match(/^\/accounts\/(\d+)\/usage$/);
  if (m) return send(res, 200, usage(Number(url.searchParams.get("days") ?? 30)));

  m = path.match(/^\/repositories\/(\d+)$/);
  if (m) {
    const repo = repositories[Number(m[1])];
    if (!repo) return send(res, 404, { detail: "Not found" });
    if (method === "PATCH") {
      if (!repo.can_admin) return send(res, 403, { detail: "Changing settings needs admin access to the repository" });
      const body = JSON.parse(await readBody(req)) as { auto_review: boolean };
      repo.auto_review = body.auto_review;
      state.patches.push({ id: repo.id, auto_review: body.auto_review });
    }
    const { account, ...out } = repo;
    return send(res, 200, (void account, out));
  }

  m = path.match(/^\/repositories\/(\d+)\/reviews$/);
  if (m) {
    const repositoryId = Number(m[1]);
    if (!repositories[repositoryId]) return send(res, 404, { detail: "Not found" });
    const limit = Number(url.searchParams.get("limit") ?? 20);
    const offset = Number(url.searchParams.get("offset") ?? 0);
    const ids = repositoryId === 1 ? Array.from({ length: 25 }, (_, i) => 25 - i) : repositoryId === 2 ? [100] : [];
    const page = ids.slice(offset, offset + limit).map((id) => summary(id, repositoryId, id === 100 ? 7 : id));
    return send(res, 200, page);
  }

  m = path.match(/^\/reviews\/(\d+)$/);
  if (m) {
    const id = Number(m[1]);
    return (id >= 1 && id <= 25) || id === 100 ? send(res, 200, detail(id)) : send(res, 404, { detail: "Not found" });
  }

  return send(res, 404, { detail: "Not found" });
});

server.listen(PORT, () => console.log(`mock API on ${PORT}`));
