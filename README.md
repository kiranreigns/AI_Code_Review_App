# CodeHorse

Reviews code changes with an OpenAI model. It can work from a git repository (scan it, then review its commits from the command line) or as an HTTP API that accepts diffs and reviews them in the background.

> **Status:** early development. The CLI, review engine and API are built and tested with a mocked model. A real model call has been checked end to end, but review quality and cost at volume are not yet measured. See [Known limitations](#known-limitations).

## Features

- **Repository scanner**: reads source files (`.py`, `.js`, `.java`, `.cpp`, `.ts`), detects their language, and skips `.git`, `node_modules`, `__pycache__` and `.venv`.
- **Git history extraction**: stores recent commits (default 50) and the diff of every file in each commit, using GitPython.
- **Diff parser**: turns unified diffs (full `git diff` output, a single-file diff, or hunks only) into files, hunks and numbered lines.
- **Context for reviews**: for each changed file it gathers file info, recent history, related files (imports, importers, files changed together), an outline of the APIs it imports, and surrounding code the diff doesn't already show. The context is cut to a size budget.
- **Review engine**: reviews a commit file by file. Large diffs are split between hunks, model calls run in parallel, and reviews are stored. Repeating a review of unchanged input makes no API call.
- **Error handling**: the LLM client retries rate limits, connection errors and server errors with exponential backoff. The engine keeps going when one file fails, stops after repeated failures, and stops on an authentication error while keeping finished reviews.
- **Structured findings**: each review is a summary plus a list of findings with a line number, severity, category and, where possible, replacement code. Line numbers are checked against the diff.
- **HTTP API**: submit a set of file diffs, get a `202` straight away, and fetch the reviews when they are ready.
- **API keys**: every API route needs a key. Each key sees only its own changesets.
- **Durable job queue**: submitted reviews run in separate worker processes. Queued work survives restarts, and a job whose worker crashes is picked up by another worker.
- **Per-repository settings**: a `.ai-review.yaml` file sets which paths are reviewed, extra instructions for the model, and the lowest severity to post.
- **Web dashboard** (`web/`): sign in with GitHub, then browse repositories, each pull request's reviews and their findings (filter by severity), switch automatic reviews on or off, and see usage.
- **Accounts and dashboard API**: people sign in with GitHub and see only the repositories they can open on GitHub: their reviews, findings and usage, plus a per-repository switch for automatic reviews.
- **Pull request chat**: mention the bot in a comment, or reply in one of its threads, to ask about a finding. Commands review, pause or resume a pull request, resolve a thread, and remember team preferences for later reviews.
- **GitHub App**: install the App on an account, and opening or pushing to a pull request queues a review of its changed files automatically. The review is posted on the pull request as line comments with one-click suggestions, plus a check run. A webhook on a single repository with a personal token works too.

## Requirements

- Python 3.13+
- [uv](https://docs.astral.sh/uv/) (or pip)
- An OpenAI API key for anything that calls the model

## Setup

```bash
git clone <this-repo>
cd AI_Code_Review_App
uv sync            # or: pip install -e .
```

Create a `.env` file:

```env
OPENAI_API_KEY=sk-...

# Optional
DATABASE_URL=sqlite:///codebase.db   # default. Any SQLAlchemy URL works, for example Postgres
OPENAI_MODEL=...                     # overrides the default model
MAX_ACTIVE_PER_KEY=10                # unfinished changesets one API key may have at once
EMBEDDED_WORKER=false                # true runs a worker inside the API process (development)
MAX_REQUEST_BYTES=2097152            # requests declaring a larger body get 413 (default 2 MiB)
SCAN_ROOTS=/home/me/repos            # directories POST /scan may scan (absolute, separated like PATH). Unset disables it

# GitHub (see "GitHub" below). Unset GITHUB_WEBHOOK_SECRET disables the webhook endpoint
GITHUB_WEBHOOK_SECRET=...            # the secret entered in GitHub, at least 16 characters
GITHUB_APP_ID=123456                 # the GitHub App's id. Needed by workers only
GITHUB_APP_SLUG=my-review-app        # the App's URL name, to answer comments. API and workers
GITHUB_APP_PRIVATE_KEY_PATH=/secrets/app.pem   # the App's private key file. Needed by workers only
# GITHUB_APP_PRIVATE_KEY="-----BEGIN RSA PRIVATE KEY-----\n...\n-----END RSA PRIVATE KEY-----\n"   # or the key itself
WEBHOOK_API_KEY_ID=1                 # optional with an App: default API key that can read webhook reviews
GITHUB_TOKEN=github_pat_...          # only for a webhook on a single repository (no App)
GITHUB_ALLOWED_REPOS=me/repo,acme/*  # optional allow list. Unset accepts any repository
GITHUB_POST_REVIEWS=true             # false keeps reviews in this app and posts nothing to pull requests
GITHUB_API_URL=https://api.github.com  # change only for GitHub Enterprise
```

The default model name is set in `services/llm_client.py`. If your account doesn't have it, set `OPENAI_MODEL`.

## Running with Docker

```bash
cp .env.example .env          # fill in OPENAI_API_KEY and anything else you need
docker compose up --build
```

This starts Postgres, runs the migrations once (the `migrate` service exits when done), then starts the API on http://localhost:8000, one worker, and the dashboard on http://localhost:3000. Create an API key inside the API container:

```bash
docker compose exec api python main.py api-key create my-script
```

- **The dashboard** (`web` service) needs sign-in set up (see "Dashboard API and sign-in"), and its address must match `GITHUB_OAUTH_REDIRECT_URI`: that is `WEB_PUBLIC_URL` plus `/auth/callback`. If port 3000 is taken on your machine, set `WEB_PORT` and `WEB_PUBLIC_URL` in `.env` (for example `3200` and `http://localhost:3200`), and use the same address in the GitHub App's Callback URL.
- Run more workers with `docker compose up --scale worker=3`. With Postgres, workers can safely share the queue.
- Compose sets `DATABASE_URL` to its own Postgres and ignores the one in `.env`. Data is kept in the `pgdata` volume. `docker compose down --volumes` deletes it.
- The image runs as a non-root user and can't modify its own code. It is the same image for every role: the default command starts the API, `python main.py worker` starts a worker, and `python main.py db upgrade` migrates. In production, run `db upgrade` as a deploy step before starting the API and workers, like the `migrate` service does.
- The API trusts `X-Forwarded-*` headers (for the `status_url` and `Location` links), so run it behind a reverse proxy that sets them.

## Database migrations

The schema is managed with [Alembic](https://alembic.sqlalchemy.org/). Tables are never created implicitly, so set up or update a database with:

```bash
python main.py db upgrade     # apply pending migrations (creates the tables on a new database)
python main.py db current     # is the schema up to date? (exit code 1 if not)
```

- `scan` and `api-key create` run `db upgrade` for you, so a first run on a new machine just works.
- The **API and the workers refuse to start** on a database that isn't up to date, and tell you to run `db upgrade`. In production, run `db upgrade` once as a deploy step, before starting them.
- **Databases created before migrations existed** are adopted by `db upgrade`: it creates only the missing tables and keeps your data. It also fixes an older `changesets` table that lacks `api_key_id`.
- `scan --reset` deletes all data and rebuilds the tables from the migrations.

**Changing the models** (for developers):

```bash
uv run alembic revision --autogenerate -m "describe the change"   # then read the generated file
python main.py db upgrade
```

Always read the generated migration, since autogenerate can miss things such as renames. A test fails if the models and migrations disagree, so a forgotten migration is caught. `uv run alembic check` does the same from the command line.

## Command line

Run commands from the project root with `uv run python main.py ...`.

```bash
# Scan a repository: store its files, commits and diffs
python main.py scan [PATH] [--max-commits N] [--reset]

# Review a stored commit (full hash or unique prefix), or the latest N commits
python main.py review COMMIT
python main.py review --last 5 --workers 4 --max-files 20
python main.py review COMMIT --format markdown -o review.md
python main.py review COMMIT --refresh      # ignore stored reviews and call the model again
```

- `scan --reset` deletes all stored data first (and rebuilds the tables). Without it, existing data is kept.
- `--max-files` caps how many files are sent to the model in one run, which limits cost.
- The exit code is `1` if any file failed or the run stopped early, and `2` for bad arguments.

## HTTP API

The API stores submitted changesets and queues them. Workers do the reviewing.

### 1. Create an API key

```bash
python main.py api-key create my-script     # prints the key once. It can't be shown again
python main.py api-key list
python main.py api-key revoke 1
```

Only a hash of each key is stored. Send the key in the `X-API-Key` header.

### 2. Start the API and a worker

```bash
# Terminal 1: the API
uv run uvicorn api.main:app

# Terminal 2: a worker (needs OPENAI_API_KEY)
python main.py worker
```

For local development you can skip the second terminal: set `EMBEDDED_WORKER=true` and the API process runs a worker itself. In production, run separate worker processes.

Interactive docs are at http://127.0.0.1:8000/docs. Use the **Authorize** button there to enter your key.

### 3. Submit and fetch

```bash
curl -X POST http://127.0.0.1:8000/changesets \
  -H "X-API-Key: cra_..." -H "content-type: application/json" \
  -d '{
        "title": "Fix off-by-one in pager",
        "author": "dev@example.com",
        "commit_message": "Pager showed one row too many on the last page",
        "files": [{"path": "src/pager.py", "diff": "@@ -1,2 +1,3 @@\n a\n+b\n c\n"}]
      }'
# 202 {"id": 1, "status": "pending", "file_count": 1, "status_url": ".../changesets/1"}

curl -H "X-API-Key: cra_..." http://127.0.0.1:8000/changesets/1
```

| Method and path | What it does |
| --- | --- |
| `POST /changesets` | Validate and store a changeset, queue its review, return `202` with a `Location` header |
| `GET /changesets/{id}` | Status and per-file reviews. `404` if it isn't yours |
| `GET /changesets` | Your changesets, newest first by creation date. Filters: `status`, `limit` (default 10, max 100), `offset`. The `X-Total-Count` header gives the number matching the filter |
| `POST /changesets/{id}/cancel` | Stop an unfinished changeset |
| `POST /changesets/{id}/retry` | Review the failed files again (failed or partial changesets only) |
| `DELETE /changesets/{id}` | Delete a finished changeset with its files and reviews |
| `POST /scan` | Count the code files in a directory on the server. Body: `{"repo_path": "/abs/path"}`. Disabled unless `SCAN_ROOTS` is set |
| `POST /webhooks/github` | Receives GitHub deliveries. Authenticated by the signature, not an API key |
| `GET /webhooks/github/events` | Webhook deliveries recorded for your key, newest first. `limit` (default 10, max 100), `offset` |
| `GET /health` | Liveness check (no key needed) |

Each entry in `files` is the diff for **one** file.

**What a review looks like.** Each reviewed file in `GET /changesets/{id}` has:

```json
{
  "path": "src/pager.py",
  "status": "completed",
  "summary": "Fixes the last-page count. One edge case is still wrong.",
  "findings": [
    {
      "line": 42,
      "end_line": null,
      "severity": "major",
      "category": "bug",
      "title": "An empty result divides by zero",
      "body": "`pages = total / per_page` fails when `per_page` is 0 ...",
      "suggestion": "pages = total // per_page if per_page else 0"
    }
  ],
  "review": "## Summary\n\n... the same review as Markdown ..."
}
```

- `line` and `end_line` are line numbers in the **new** version of the file. They always point at a line that is in the diff (added or unchanged context), never at a removed line.
- If the model names a line just outside the diff (up to 3 lines off), the finding moves to the nearest line in the diff. Further off, `line` is `null`: the finding is kept as a note about the whole file, and its `suggestion` is dropped.
- A range (`end_line`) always stays inside one hunk. A range that doesn't is reduced to its first line and loses its `suggestion`.
- `severity` is `critical`, `major`, `minor` or `nit`. `category` is `bug`, `security`, `performance`, `maintainability`, `style` or `testing`.
- `suggestion` is replacement code for `line`..`end_line`, or `null`.
- `findings` is `[]` when nothing was found. If the model's reply couldn't be read as JSON even after one more try, the review is kept as plain text in `review`, with no findings and no `summary`.

**Validation.** Anything that breaks these rules is refused with `422` before anything is stored. The error says which field and why, and never repeats what you sent.

| Field | Rule |
| --- | --- |
| `title` | Optional. Not blank, at most 200 characters (surrounding spaces are trimmed first) |
| `author` | Optional. A plain email address such as `dev@example.com`. Names like `Dev <dev@example.com>` are refused |
| `commit_message` | Optional, at most 10,000 characters |
| `files` | 1 to 50 entries, with no repeated paths |
| `files[].path` | Relative, forward slashes only, at most 500 characters. No `..` or `.` segments, no leading `/` or drive letter, no empty segments (`a//b`), no backslashes, no control characters such as newlines |
| `files[].diff` | At most **50 KB** (measured in bytes), a valid diff for exactly one file, valid UTF-8 text with no null bytes |
| Whole request | The diffs together at most 500 KB. A body declared larger than `MAX_REQUEST_BYTES` gets `413` before it is read |

The path is never used to open a file. The rules keep `..`, absolute paths and newlines out of the database and out of the review prompt.

**Database errors.** Every write runs in a transaction that is rolled back if anything fails, so nothing half-written is kept. A constraint violation returns `409`. A database that is down or busy returns `503` with `Retry-After`. Any other database error returns a generic `500`. Details go to the server log, never to the caller.

**Changeset status:** `pending` → `running` → `completed`, `partial` (some files failed), `failed` or `cancelled`. Each file is `pending`, `completed`, `failed` or `skipped` (binary or deleted files, or cancelled before it was reviewed).

**Managing changesets**
- **Cancel** marks the files not yet reviewed as `skipped`. A file the worker is reviewing at that moment still finishes and keeps its review. Cancelling twice is fine. A finished changeset can't be cancelled (`409`). Cancelled changesets no longer count toward your limit on unfinished ones.
- **Retry** resets only the failed files and queues the changeset again, so files that already have a review are not sent to the model again. It returns `202`, and it is refused with `409` for a changeset that isn't failed or partial, and with `429` if you're at your limit.
- **Delete** needs the changeset to be finished. Cancel an unfinished one first, and if a worker is still stopping you get `409`, so try again shortly.
- All three return `404` for changesets that belong to another key.

### Scanning a directory

`POST /scan` returns how many code files the scanner processed, and stores nothing:

```bash
curl -X POST http://127.0.0.1:8000/scan -H "X-API-Key: cra_..." -H "content-type: application/json" \
  -d '{"repo_path": "/home/me/repos/my-project"}'
# {"repo_path": "/home/me/repos/my-project", "files_processed": 42}
```

Because the caller supplies a path on the **server's** filesystem, the endpoint is off unless you set `SCAN_ROOTS`, and it only scans directories inside those roots. Paths are resolved first, so `..` and symlinks can't escape a root. A path outside the roots gets `403` whether or not it exists, so the endpoint can't be used to explore the filesystem. A missing directory gets `404`, a file instead of a directory gets `400`, and any unexpected failure gets a generic `500` with the details in the server log only. Roots must be absolute paths, and the app refuses to start if one isn't.

### GitHub

Pull requests can be reviewed automatically: GitHub calls the API when a pull request is opened, reopened, marked ready for review, or gets new commits, and a worker downloads the changed files and reviews them like any other changeset.

There are two ways to connect GitHub. Use the **GitHub App** unless you only ever need one repository.

#### Option 1: a GitHub App (recommended)

One App can be installed on any number of accounts and repositories. It needs no personal token: the workers sign in as the App and get a separate, short-lived token for each account that installed it.

1. On GitHub go to **Settings → Developer settings → GitHub Apps → New GitHub App** and fill in:
   - **Webhook URL**: `https://your-server/webhooks/github`
   - **Webhook secret**: a random value, for example from `python -c "import secrets; print(secrets.token_hex(32))"`
   - **Repository permissions**: *Contents* read-only, *Pull requests* **read and write** (to post the review), *Checks* **read and write** (to show the result next to other checks). *Metadata* read-only is added automatically.
   - **Subscribe to events**: *Pull request*, and *Issue comment* and *Pull request review comment* to let people talk to the bot. If GitHub doesn't offer *Issue comment*, give the App *Issues* read-only.
   - Leave "Request user authorization (OAuth) during installation" off.
2. After creating it, note the **App ID** and click **Generate a private key**. A `.pem` file is downloaded.
3. Configure the server:
   - API: `GITHUB_WEBHOOK_SECRET` (the same secret).
   - Workers: `GITHUB_APP_ID`, and `GITHUB_APP_PRIVATE_KEY_PATH` pointing at the `.pem` file (or `GITHUB_APP_PRIVATE_KEY` with the key's text, where `\n` may be written literally).
4. Check the credentials: `python main.py github check` prints the App's name if GitHub accepts them.
5. Click **Install App** and choose the account and repositories. Open a pull request there and it is reviewed.

The private key is only needed where workers run. The API only verifies signatures, so it never holds the key.

**Reading an installation's reviews.** The reviews run as soon as the App is installed. To read them through the API, link the installation to an API key:

```bash
python main.py github installations          # lists installations: id, account, status, repositories, linked key
python main.py github link 12345678 2        # installation 12345678's reviews can be read with API key 2
```

Linking also hands over that installation's earlier reviews that no key owned. An installation without a linked key uses the key in `WEBHOOK_API_KEY_ID`, if that is set. With neither, the reviews are still made and stored, and become readable once you link a key.

The app keeps track of installations and their repositories from GitHub's `installation` and `installation_repositories` deliveries (GitHub sends these to every App automatically). If one is missed, the next pull request from that installation records it.

#### Option 2: a webhook on one repository

1. Create an API key to own the reviews (`python main.py api-key create github`), find its id with `api-key list`, and set `WEBHOOK_API_KEY_ID`. Use that key to read the reviews.
2. Pick a random secret and set `GITHUB_WEBHOOK_SECRET`.
3. Create a GitHub token that can read the repository's contents and pull requests (a fine-grained token with read-only "Contents" and "Pull requests"), and set `GITHUB_TOKEN` where the **workers** run.
4. In the repository on GitHub, go to **Settings → Webhooks → Add webhook**:
   - Payload URL: `https://your-server/webhooks/github`
   - Content type: `application/json`
   - Secret: the same value as `GITHUB_WEBHOOK_SECRET`
   - Events: "Let me select individual events" → **Pull requests**
5. GitHub sends a `ping` straight away. The **Recent Deliveries** tab should show `200` with `{"status": "pong"}`.

For local testing with either option, expose the API with a tunnel such as `ngrok http 8000` or `smee.io` and use its URL as the webhook URL.

#### Talking to the bot

Set `GITHUB_APP_SLUG` for the API and the workers (`python main.py github check` prints it), and subscribe the App to the two comment events. Then, on a pull request, mention `@your-app-slug`, or just reply in a thread the bot started.

| Comment | What happens |
| --- | --- |
| `@bot why is this a problem?` | An answer in the same place, using the diff around the comment, the thread and the finding |
| `@bot review` | Reviews the current commit, also when the pull request is a draft, paused, or automatic reviews are off |
| `@bot pause` / `resume` | Stops or restarts automatic reviews of this pull request |
| `@bot resolve` | Inside one of the bot's threads: marks it resolved |
| `@bot remember <preference>` | Kept for this repository and given to the model in later reviews and answers |
| `@bot preferences` / `forget <id>` | Lists or removes them |
| `@bot help` | Lists the commands |

A command without an argument must be the whole line, so `@bot review the locking here` is a question.

**Who is answered.** The repository's owners, members and collaborators, and the pull request's author. `pause`, `resume`, `remember` and `forget` are for owners, members and collaborators only. Bots are never answered. Preferences are only stored when someone asks with `remember`; nothing is learned on its own.

**Safety.** Comments and code are untrusted. They reach the model as marked data, its reply can't notify anyone, and it can't run commands: only the person's own comment can. Each reply costs one model call.

**What happens to a delivery**

| Delivery | Response |
| --- | --- |
| Missing or wrong `X-Hub-Signature-256` | `401`. Checked first, on the raw body, before anything is parsed |
| `ping` | `200 {"status": "pong"}` |
| App installed, uninstalled, suspended, or its repositories changed | `200 {"status": "ok", "installation": "active"}` (or `suspended`, `deleted`) |
| Other events, other actions, draft pull requests, repositories not in `GITHUB_ALLOWED_REPOS` | `200 {"status": "ignored", "reason": ...}` |
| A delivery GitHub already sent (same `X-GitHub-Delivery`), or a commit that is already reviewed or being reviewed | `200 {"status": "duplicate", ...}` |
| A pull request to review | `202 {"status": "queued", "event_id": ..., "changeset_id": ...}` |
| Malformed payload or missing delivery id | `400` |
| Too many unfinished reviews for the key or the installation (`MAX_ACTIVE_PER_KEY`) | `429` |
| Webhook not configured, or (repository webhook only) the owner key is missing or revoked | `503`, so GitHub shows the delivery as failed and you can redeliver it once fixed |

Ignored and duplicate deliveries get `200` on purpose: GitHub treats other codes as failures.

The webhook answers quickly and stores no files. A worker then downloads the pull request's files from the GitHub API and reviews them. Files that can't be reviewed (binary, a diff GitHub didn't include, a file over 50 KB, or beyond the 50-file or 500 KB limits) are skipped and listed in the event's `notes`. If GitHub is down or rate-limits the worker, the job is retried with backoff. If the credentials are missing or wrong, the App was uninstalled, or the pull request is gone, the changeset fails with the reason in the event's `error`.

```bash
curl -H "X-API-Key: cra_..." http://127.0.0.1:8000/webhooks/github/events
# [{"id": 3, "repo": "me/repo", "pr_number": 12, "head_sha": "...", "status": "fetched", "changeset_id": 7, ...}]
```

Event status is `received` (queued), `fetched` (files downloaded, review running or done) or `failed`. The review itself is the linked changeset: `GET /changesets/{changeset_id}`.

**Per-repository settings.** A repository can tune its reviews with a `.ai-review.yaml` file in the root of its **default branch**. Every setting is optional:

```yaml
enabled: true                 # false turns reviews off for this repository

paths:
  include: ["src/**"]         # review only these files (default: all)
  exclude: ["*.lock", "docs/", "**/generated/**"]   # never review these. Exclude wins over include

instructions: |               # extra guidance for every file
  We target Python 3.13. Don't ask for type comments.

path_instructions:            # extra guidance for matching files, added to the above
  - paths: ["migrations/**"]
    instructions: Check that every migration can be undone.

min_severity: minor           # critical | major | minor | nit. Findings below this are not posted
```

- **Patterns:** `*` matches within one directory, `**` across directories, `?` one character. A pattern without a slash (`*.lock`) matches that file name in any directory, and a trailing slash (`docs/`) means everything under that directory. Matching is case-sensitive.
- **The file is read from the default branch, never from the pull request.** A pull request that adds or edits `.ai-review.yaml` can't change how it is itself reviewed. The change applies once it is merged.
- **A mistake in the file never blocks reviews.** If it isn't valid YAML, has an unknown setting (a typo such as `enabld`) or a bad value, the whole file is ignored, the review runs with the defaults, and the posted review says what to fix.
- **`min_severity` only affects what is posted.** Findings below it are still stored and returned by the API.
- **Limits:** the file at most 64 KB, 50 patterns per list, 20 `path_instructions` rules, 2,000 characters per instruction.
- Files left out by `paths` are not sent to the model, so they cost nothing.

**Later pushes are reviewed incrementally.** When a pull request gets new commits and its previous commit was reviewed in full, only the changes since that commit are reviewed. The event's `base_sha` shows the commit a review started from (`null` for a review of the whole pull request).

| Situation | What is reviewed |
| --- | --- |
| First review of a pull request | The whole pull request |
| New commits on top of a fully reviewed commit | Only the changes since that commit, in files that belong to the pull request |
| Force-push or rebase (the old commit is no longer in the history, or no longer exists) | The whole pull request |
| The previous review was partial, failed or cancelled | The whole pull request, so no file is left unreviewed |
| The base branch was merged in | Files that only changed on the base branch are left out |
| More than 300 files changed since the last review (GitHub's list may be cut short) | The whole pull request |

**Findings aren't repeated.** Each finding has a fingerprint made from its file, its category and the code on its line (ignoring whitespace, so it survives the line moving). A finding whose fingerprint was already posted on the same pull request is left out of later reviews, and the review says how many were left out. The check run still counts them, because it describes the commit. The model's wording is not part of the fingerprint, since it differs from run to run. A finding about a whole file is identified by its title.

**Posting the review to the pull request** (GitHub App only). When the review finishes, the worker posts it:

- **One pull request review** on the reviewed commit. Its body has the finding counts and a summary per file. Each finding with a line is a comment on that line, and a finding with replacement code becomes a GitHub *suggestion* the author can apply with one click. Findings about a whole file, and any beyond the 50 most serious, are listed in the body.
- **One check run** named "CodeHorse" with the counts by severity. Its result is `success`, or `neutral` when there are critical or major findings. It never fails the commit.
- The review is always a plain comment. It never approves and never requests changes.

Each event shows what happened in `review_status`: `posted`, `failed`, `skipped`, or `null` while it hasn't been posted yet. `review_error` has the reason and `review_url` links to the review.

| Situation | What happens |
| --- | --- |
| GitHub is down or rate limiting | The job is retried with backoff. The review is not run again, only the posting |
| A retry after the review was already posted | Nothing is posted twice. The posted review carries a hidden marker, so even a worker that crashed mid-way recognises it |
| A finding's line is not in the pull request's diff (possible in an incremental review, whose context lines can lie outside it) | That finding is listed in the body with its file and line |
| GitHub refuses the line comments (`422`) | The review is posted once more with every finding listed in the body |
| The App lacks *Pull requests* write | `review_status` is `failed` with the reason. The review itself is still stored and readable through the API |
| The App lacks *Checks* write | The review is posted, and `review_error` notes that the check run wasn't created |
| The review failed, was cancelled, or no file could be reviewed | Nothing is posted |
| A webhook on one repository (no App), or `GITHUB_POST_REVIEWS=false` | Nothing is posted |

Text written by the model can't notify anyone: `@name` outside code is posted with an invisible break after the `@`.

### Dashboard API and sign-in

The web dashboard (a separate frontend) talks to these routes. They use a **session token**, not an API key, and a user sees only what GitHub says they can open.

**Set up sign-in** on the same GitHub App: under *General*, generate a **client secret**, and set the **Callback URL** to the page of the web app that receives GitHub's answer (for example `http://localhost:3000/auth/callback`). Then set:

```
GITHUB_CLIENT_ID=Iv...                              # the App's Client ID
GITHUB_CLIENT_SECRET=...
GITHUB_OAUTH_REDIRECT_URI=http://localhost:3000/auth/callback   # exactly the Callback URL
# SESSION_TTL_HOURS=24
```

**Bring people back after they choose repositories:** in the App's settings, set the **Setup URL** to the web app's `/auth/login` and tick **Redirect on update**. GitHub then returns them to the dashboard after installing the App and after changing its repositories, with the list up to date. Leave **Request user authorization (OAuth) during installation** unticked: it turns the Setup URL off. The web app never trusts the `installation_id` GitHub puts in the address: what someone may see always comes from GitHub, asked with their own sign-in.

Without them the sign-in routes answer 503 and everything else keeps working.

**The sign-in flow.** The browser never calls this API to sign in. The web app's server does:

1. It makes a random `state`, keeps it in a cookie, and asks `GET /auth/github/url?state=...` where to send the browser.
2. GitHub sends the person back to the Callback URL with `?code=...&state=...`. The web app checks `state` against its cookie.
3. It sends the code to `POST /auth/github/exchange` with `{"code": "..."}`, and gets back `{"token": "crs_...", "expires_at": ..., "user": {...}}`.
4. It keeps the token in an httpOnly cookie, and sends it on every API call as `Authorization: Bearer crs_...`. The token never reaches the browser's JavaScript, and because the API reads no cookies, it needs no CORS or CSRF handling.

At sign-in the API asks GitHub, as the user, which installations and repositories they can open, and whether they are admin on each. It records that and drops GitHub's token. Sessions last 24 hours (`SESSION_TTL_HOURS`) and can be ended with `POST /auth/logout`. Only a hash of the session token is stored.

| Route | What it does |
| --- | --- |
| `GET /me` | The signed-in user |
| `GET /accounts` | GitHub accounts (people or organizations) with repositories the user can open |
| `GET /installation-targets` | Where the user could install the App: their account and organizations, as of the last sign-in. GitHub may leave out private memberships |
| `GET /installation-targets/url` | GitHub's page for choosing repositories (`target`: a `github_id` from the list) |
| `GET /accounts/{id}/repositories` | Their repositories, with `auto_review`, `can_admin`, review count and last review |
| `PATCH /repositories/{id}` | `{"auto_review": false}` stops automatic reviews. Needs admin access to the repository on GitHub |
| `GET /repositories/{id}/reviews` | A repository's reviews, newest first (`pr_number`, `limit`, `offset`), with finding counts by severity |
| `GET /reviews/{id}` | One review: files, summaries and findings |
| `GET /accounts/{id}/usage?days=30` | Reviews, reviewed files and findings over a period |

Anything the user can't open answers **404**, the same as something that doesn't exist, so ids can't be probed. A user in an organization sees only the organization's repositories that they can open themselves. API keys and session tokens are not interchangeable.

While `auto_review` is off for a repository, its pull requests are acknowledged and not reviewed.

### Workers and the queue

- A worker claims the oldest job and keeps a lease on it, renewing the lease between files.
- If a worker dies, its lease expires and another worker takes the job over. Files that were already reviewed are not reviewed again.
- Unexpected errors retry with backoff, up to 3 attempts. After that the job and its changeset are marked `failed`.
- `python main.py worker --once` processes what is queued and exits. `--poll-interval` and `--lease-seconds` tune the loop. The lease must be longer than the slowest single file review.
- Stop a worker with Ctrl+C or SIGTERM. It finishes its current job first.
- Several workers can share one database. With SQLite use one worker, and use Postgres for more.

## Project structure

```
.
├── api/
│   ├── main.py               # create_app(): app factory, optional embedded worker
│   ├── auth.py               # X-API-Key and session-token dependencies
│   ├── deps.py               # per-request database session
│   ├── schemas.py            # Pydantic request/response models and validation
│   ├── limits.py             # per-key cap on unfinished changesets
│   └── routes/               # changesets, scan, webhooks, auth (sign-in), dashboard
├── core/
│   ├── scanner.py            # RepositoryScanner: finds and reads code files
│   ├── storage.py            # store files and per-file diffs
│   ├── file_sync.py          # add/update/delete sync of stored files
│   ├── db_population.py      # populate_database: files, commits and diffs
│   ├── diff_parser.py        # unified diff parser
│   ├── import_resolver.py    # import graph and API outlines (Python/JS/TS/Java)
│   ├── context_generator.py  # builds the context sent with each diff
│   ├── review_engine.py      # batching, parallel workers, cost cap, failure guards
│   ├── review_store.py       # stored reviews keyed by an input hash
│   ├── changeset_review.py   # reviews one API changeset (run by workers)
│   ├── structured_review.py  # merges chunk reviews and ties findings to diff lines
│   ├── changeset_validation.py  # rules for submitted file paths and diffs
│   ├── github_pipeline.py    # downloads a pull request's files before its review
│   ├── accounts.py           # users, sessions, and who may see which repository
│   ├── github_installations.py  # who installed the App, their repositories, linking to API keys
│   ├── github_publisher.py   # posts a finished review to its pull request
│   ├── chat_intake.py        # which pull request comments the bot answers
│   ├── chat.py               # the comment commands and answers (run by workers)
│   ├── review_queue.py       # records and queues a review, for a push or a comment
│   ├── repo_config.py        # .ai-review.yaml: settings, path patterns, validation
│   ├── job_queue.py          # durable database-backed queue with leases
│   ├── worker.py             # worker loop
│   └── api_keys.py           # create, revoke and check API keys
├── db/
│   ├── models.py             # all tables
│   ├── database.py           # engine, sessions, init_db, reset_db
│   ├── migrate.py            # run and check migrations from the app
│   └── db_setup.py           # sample data for testing file sync
├── migrations/               # Alembic environment and versions/
├── alembic.ini
├── web/                      # the dashboard: Next.js, TypeScript, Tailwind, TanStack Query (see web/README.md)
├── scripts/export_openapi.py # writes web/openapi.json, which the dashboard's types are generated from
├── services/
│   ├── openai_setup.py       # builds the OpenAI client from the environment
│   ├── llm_client.py         # LLMClient: prompt, retries, backoff, error types
│   ├── review_generator.py   # shared default client
│   ├── review_schema.py      # the JSON shape of a review, parsing and Markdown rendering
│   ├── github_client.py      # GitHub REST client (pull request files)
│   ├── github_app.py         # GitHub App sign-in: JWT and installation tokens
│   ├── github_oauth.py       # "Sign in with GitHub": code exchange, the user's repositories
│   └── github_webhook.py     # signature check and payload models
├── git_extractor.py          # GitHistoryExtractor
├── commit_file_linker.py     # link commits to their file changes
├── cli.py / main.py          # command line entry point
├── project_setup.py          # standalone dataclass examples
├── tests/                    # pytest suite (test_postgres.py needs TEST_DATABASE_URL)
├── Dockerfile                # one image for the API, workers and migrations
├── docker-compose.yml        # local stack: Postgres, migrate, API, worker
└── .github/workflows/ci.yml  # lint, tests on SQLite and Postgres, Docker smoke test
```

## Data model

| Table | Purpose |
| --- | --- |
| `code_files` | Scanned files: `file_path` (unique), `content`, `language` |
| `commits` | `hash` (unique), `message`, `author`, `date` |
| `file_commits` | One file's diff in one commit (unique per file and commit) |
| `reviews` | Latest review for a file change, with the `input_hash` that produced it |
| `api_keys` | Key hash, name, prefix, last-used and revoked times. Never the key itself |
| `changesets` | Submitted changesets: status, title, author, commit message, owning key |
| `changeset_files` | One submitted file: its diff, status, review (Markdown), summary or error |
| `review_findings` | One finding of a file's review: line, severity, category, title, body, suggestion |
| `jobs` | Queue: status, attempts, lease owner and expiry, retry time, last error |
| `webhook_events` | One GitHub delivery: delivery id (unique), repository, pull request, commit, status, notes or error, linked changeset and installation, and where its review was posted |
| `github_installations` | One account that installed the GitHub App: GitHub's installation id, account, status, linked API key |
| `repositories` | A repository an installation shared with the App: GitHub's id, name, when access was removed, whether automatic reviews are on |
| `chat_requests` | A pull request comment for the bot: who, where, what it said, and what was done about it |
| `repository_preferences` | Something the maintainers asked the bot to remember, and when it was removed |
| `paused_pull_requests` | A pull request whose automatic reviews are paused |
| `users` | A person who signed in to the dashboard: GitHub's id, login, name, avatar |
| `user_sessions` | A dashboard sign-in: hash of the session token, expiry, when it was ended |
| `repository_access` | A repository a user could open on GitHub at their last sign-in, and whether they are admin. The boundary between customers |

**Stored reviews and the cache.** `input_hash` covers the model, the prompt template, the commit message, the context and the diff. If any of them changes, the stored review is treated as stale and regenerated on the next run. That includes editing the prompt, so a prompt change regenerates everything once.

## Tests

```bash
uv run pytest            # the whole suite, on SQLite
uv run ruff check .      # lint
```

The suite uses a fake model and a fake GitHub, so it makes no API calls.

The dashboard has its own checks, run from `web/`: `npm run lint`, `npm run typecheck`, and `npm run test:e2e` (Playwright, against a mock API, including the whole GitHub sign-in round trip). A backend test fails when `web/openapi.json` no longer matches the API.

`tests/test_postgres.py` covers what SQLite can't: migrations on Postgres, foreign keys when deleting, and several workers claiming jobs at once. It is skipped unless `TEST_DATABASE_URL` points at a Postgres database. That database is **wiped** before each test:

```bash
docker run -d --rm --name review-test-db -e POSTGRES_PASSWORD=test -p 55432:5432 postgres:17-alpine
TEST_DATABASE_URL=postgresql+psycopg2://postgres:test@localhost:55432/postgres uv run pytest tests/test_postgres.py
```

**CI** (`.github/workflows/ci.yml`) runs on every pull request and on pushes to `main`. It runs ruff, a check that the models and migrations agree, the full suite, the Postgres tests against a Postgres service, and a Docker job that starts the compose stack and calls `/health`.

## Known limitations

- **Structured reviews are checked against a real model on one small diff only.** It returned valid JSON with correct line numbers. Everything else (the fallbacks, the line checks) is tested with faked replies, and how often a real model names the right line on large diffs is not measured.
- **Command-line reviews store Markdown only.** They use the same structured prompt, but the findings are kept as rendered text in `reviews`, not as rows. Stored CLI reviews are regenerated once, because the prompt changed.
- **Migrations adopt old databases only approximately.** The baseline migration creates missing tables and repairs one known older shape, but it doesn't compare the columns of tables that already exist. A database that drifted in some other way needs a manual fix.
- **Run `db upgrade` once per deploy.** Migrations don't take a lock, so two processes upgrading the same Postgres database at once can collide. SQLite can't roll back a half-finished schema change, so back up the file before upgrading anything that matters.
- **One database for all repositories.** File paths from different repositories can collide.
- **API submissions have no repository**, so they get no history or surrounding code.
- **API keys are basic.** They don't expire, have no scopes and no admin role. There is a per-key cap on unfinished changesets but no full rate limiter.
- **SQLite with several workers.** Concurrent writers can hit lock errors. Use Postgres for more than one worker.
- **Surrounding code** is only included for a file's latest stored change, because the database stores current file content, not the content at each commit.
- **Import detection is a heuristic**, and a single hunk larger than the diff limit is truncated.
- **A request body without a `Content-Length` header** (chunked upload) isn't stopped by the body limit, so put a reverse proxy with its own limit in front of a public deployment. The 50 KB per file and 500 KB total limits still apply once the body is parsed.
- **Little of this has run against real GitHub.** A full review and an incremental review (a second push) were each posted on one small pull request. That the incremental review leaves out findings already posted, and `.ai-review.yaml` are tested with a faked GitHub only.
- **Dashboard access is as fresh as the last sign-in.** If someone loses access to a repository on GitHub, they keep seeing its reviews until their session ends (24 hours by default) and they sign in again. Lower `SESSION_TTL_HOURS` to tighten this.
- **Sign-in has no rate limit yet.** `POST /auth/github/exchange` accepts any number of attempts. Put a limit in front of a public deployment. Rate limiting is planned for the hardening step.
- **Talking to the bot has not been tried against real GitHub yet.** Comments, replies and `resolve` are tested with a faked GitHub and a faked model.
- **The bot answers from what is near the comment.** It gets the diff hunk, the thread and its findings, not the whole repository, and only the most recent comments of a long thread.
- **A comment edited after posting is not read again**, and preferences can't yet be managed in the dashboard.
- **Comments are limited only while waiting.** Each installation has a cap on unanswered comments, but no hourly or cost limit until the hardening step.
- **Times are read as UTC.** The API stores times without a zone, and the dashboard assumes UTC, which is right when the API runs in Docker. An API run directly on a machine in another time zone shows times shifted by the difference.
- **Finding text is plain text.** The model's explanations are shown as written, not rendered as Markdown. Suggested code is shown in a code block.
- **The dashboard starts dark**, whatever the system's setting. The sun and moon button switches it, per browser.
- **Usage is counts only.** Token use and cost per account are not measured yet.
- **The config is read on every review.** One extra GitHub request per review, with no caching. A change to the file applies from the next review, and does not re-review open pull requests.
- **Instructions are trusted as the maintainers' words.** Anyone who can push to the default branch can steer the reviews of that repository through `instructions`. They can't change the reply format, and the model's text still can't notify people.
- **Fingerprints are approximate.** Two different problems of the same category on the same line of code count as one, so the second is not posted. A problem the model reports on a different line the next time is posted again.
- **A finding that was fixed is not marked as resolved.** Its comment stays on the pull request until someone resolves it.
- **Incremental reviews see less.** The model gets only the new changes, not the rest of the pull request, so it can miss a problem that needs both.
- **A retried changeset isn't posted again.** If a partial review was posted and you retry its failed files through the API, the new results are stored but not added to the pull request.
- **Only App installations get reviews posted.** A webhook on one repository with a personal token stores its reviews without posting them.
- **The GitHub App flow has not been run against GitHub itself.** Signing, tokens and installation events are tested with a faked GitHub. `python main.py github check` is the first real test once you create the App.
- **Installation tokens are cached per worker process**, not shared between workers, so each worker asks GitHub for its own (one request per installation per hour).
- **An installation's reviews are read through one linked API key.** Per-user access comes with accounts (a later step).
- `commit_file_linker.link_commit_to_files` returns inside its loop, so it only checks the first change.
- `review` needs `OPENAI_API_KEY` even when every review is already stored.
- Review quality, the default 4000-character context budget and the default of 4 workers have not been tuned on real data.
