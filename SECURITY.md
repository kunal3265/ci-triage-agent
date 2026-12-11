# Security

This service holds a GitHub token and a model key, and it runs code that arrives
in a pull request. That is the whole risk surface, and it is small enough to
describe exactly.

## What it is, and what it is not

There are **no user accounts, no login, no admin panel and no database**. The
process exposes exactly two routes:

| Route | Method | Auth |
| --- | --- | --- |
| `/webhook/github` | POST | HMAC-SHA256 of the body (`X-Hub-Signature-256`), required by default |
| `/healthz` | GET | none, returns `{"status": "ok"}` and nothing else |

Everything else — the CLI, the agent, the tools — runs in-process on one host.
There is no endpoint that edits files, changes configuration, installs anything,
or grants a role, so "make themselves admin" has nothing to reach. The only
write the code can perform against GitHub is `POST /issues/{n}/comments`.

## The secrets

| Name | What it is | Where it must live |
| --- | --- | --- |
| `GITHUB_TOKEN` | read-only access plus issue comments | platform secret store or an untracked `.env` |
| `GITHUB_WEBHOOK_SECRET` | shared HMAC key | same |
| `OPENAI_API_KEY` | model billing | same |

None of them are read from a file that ships with the project. `.env` is
ignored by git and by the Docker build context, and `.env.example` contains no
values.

## Where a key could leak, and what stops it

| Vector | Mitigation |
| --- | --- |
| Committed by accident | `.gitignore` and `.dockerignore` exclude `.env`, `.env.*`, `*.pem`, `*.key`; only `.env.example` is tracked |
| Baked into an image | `.dockerignore` keeps secrets out of the build context, so no `COPY . .` can capture them in a layer |
| Printed by CI logs and sent to the model | `redact()` runs on the log and diff before the model sees them; known token formats, `KEY=value` pairs, URL credentials and private-key blocks are replaced |
| Printed by the test suite into the report | verification output, install output and failing-test names are redacted before the report is written, so `reports/*.json` is clean too |
| Read by the agent | the agent has no shell, no filesystem and no HTTP tool; `read_repository_file` refuses `.env`, `*.pem`, `*.key`, `*.npmrc`, `id_rsa` |
| Inherited by the sandbox | container environments are an explicit allowlist (`PATH`, `HOME`, `PYTHONPATH`, pip flags). Nothing is passed with `--env` or `--env-file` |
| Exposed by the HTTP surface | `/docs`, `/redoc` and `/openapi.json` are disabled; `/healthz` returns only a status |
| Leaked in an error message | the webhook answers fixed strings (`bad signature`, `repository not allowed`) and logs the detail server-side |

## Isolation of the code being tested

The patch is only ever executed in the **verify** phase, which has:

- no network (`network_disabled=True`),
- a read-only root filesystem, with one writable volume holding the checkout,
- `cap_drop: ALL`, `no-new-privileges`, user `1000:1000`,
- 1 GB memory, 1 CPU, 256 PIDs, hard wall-clock timeout,
- automatic removal of both containers and the volume, even on timeout.

The **install** phase does have network access, because dependencies cannot be
fetched without it, and it runs the repository's own install scripts. That is
the same trust a project already gives its own CI, but it is a trust decision —
and the model's patch is not part of it, because install runs before the patch
is ever verified. No secrets are present in that container to steal.

A repository can also name its own install and test commands in
`.ci-triage.json`. That file comes from the repository under triage, so treat it
the same way: those commands run in the sandbox with the limits above, on a
checkout of that repository, and they never run on the host.

## Privilege and spend

- `WEBHOOK_SECRET_REQUIRED=true` by default: without a secret the process refuses
  to start rather than accepting unsigned payloads.
- Signatures are compared with `hmac.compare_digest` over the raw body; a bad or
  missing signature is rejected before any triage work starts.
- `ALLOWED_REPOSITORIES` restricts which repositories can trigger a run. Set it.
  An empty allowlist accepts every repository the token can see.
- `MAX_CONCURRENT_TRIAGES` (default 2) caps how many runs execute at once; excess
  deliveries get `429` instead of fanning out into containers and model calls.
- Deliveries are de-duplicated by `X-GitHub-Delivery`, so GitHub retries do not
  bill twice.
- Request bodies are read in chunks and rejected at 5 MB without buffering.

**Use a fine-grained personal access token**, scoped to the repositories you
want triaged, with:

- Actions: read (logs and jobs)
- Contents: read (tarball, file reads)
- Pull requests: read (files and diff)
- Issues: write (the single comment)

Do not use a classic `repo`-scoped token, and never grant `contents: write`,
`workflows: write` or administration. The code has no method that could use
them, and a token that cannot push is a token that cannot be tricked into
pushing.

## Deploying it safely

1. Copy `.env.example` to `.env` on the host (or set the variables as platform
   secrets) — never commit the file, never copy it into an image.
2. Generate the webhook secret with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
3. Set `ALLOWED_REPOSITORIES` to the exact `owner/repo` list.
4. Build the service image with the provided `Dockerfile` (it already runs as
   uid 1000) and publish the port to loopback only:
   `docker run --rm --env-file .env -p 127.0.0.1:8787:8787 ci-triage-agent`,
   behind a TLS-terminating reverse proxy, since GitHub requires HTTPS.
5. Keep `POST_COMMENTS=true` only if you want comments on pull requests.
6. Do not serve `reports/` over HTTP; it contains logs, and logs are only
   redacted, not censored.
7. **The Docker socket is root on the host.** `SANDBOX_MODE=docker` inside a
   container requires mounting `/var/run/docker.sock`, which lets that process
   control every container on the machine. Run the sandbox on a dedicated host
   you control, or use `SANDBOX_MODE=local` there and accept that isolation is
   gone, or run the service itself on the host and give only the sandbox a
   daemon.
8. Watch the logs for repeated `401` (wrong or absent secret) and `429` (someone
   is hammering the endpoint).
9. Rotate the webhook secret and the token periodically; both are read at start.

## If a key leaks

Revoke the GitHub token first (it is the one with repository access), rotate the
webhook secret, then replace `OPENAI_API_KEY`. Check the repository's audit log
for comments or events you do not recognise, and `reports/` for runs you did not
trigger.

## Reporting a problem

Open a private security advisory on the repository, or an issue that describes
the class of problem without including a live token. Please do not paste working
credentials into an issue.
