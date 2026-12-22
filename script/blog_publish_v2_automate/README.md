# Blog publishing automation V2

One article JSON, one command, six independent blog targets. The existing V1 CLI
and dashboard handlers are not edited. V2 uses the existing JSON validators,
image binding, API-key verifier, operator grants and V1.1 handlers/services.

## Article publishing

Run from `D:/AIModels_SearchAPIS`:

```powershell
# Option A: receive an already issued key without saving it in command history.
$env:BLOG_AUTOMATION_KEY = Read-Host -MaskInput "Automation API key"

# Option B: store an already issued key in a NEW Windows DPAPI file.
uv run python -m script.blog_publish_v2_automate.main --store-key "C:/secure/blog-automation.key"

# Read the selected app's own profiles. Do not assume IDs match between apps.
uv run python -m script.blog_publish_v2_automate.main --key-file "C:/secure/blog-automation.key" --list-creators ailettergen

# Edit the example's article text, paths and creator_id, then validate without HTTP.
uv run python -m script.blog_publish_v2_automate.main --payload "C:/articles/article.json" --dry-run

# Upload, create/update, publish and read back one article.
uv run python -m script.blog_publish_v2_automate.main --key-file "C:/secure/blog-automation.key" --payload "C:/articles/article.json"
```

Use `--base-url https://your-backend.example` for a hosted backend. HTTP is allowed
only for loopback. There are no redirects, automatic write retries, browser login,
session-cookie copying, or changes to Google authentication. An environment key
takes precedence over the encrypted key file. DPAPI key files require the same
Windows account; environment credentials work on other operating systems.

Targets: `azeemlab`, `ailettergen`, `bondsgame`, `e_sahulat`, `genzee_video`,
`sikanderart`. Routing stays in the existing server-owned blog registry. Gateway
AuthorizedApp IDs identify credentials/owners; they never select a blog database.
Each target needs its existing DB/schema/public blog URL configuration. V2 does
not migrate app databases or invent creators. Creator selection remains admin-only
where the existing V1.1 schema supports it. Existing membership/profile rules apply.

## JSON contract

Use `examples/article.json` for a cover-only article; `examples/article.with-body.json`
adds a separate optional body image. They use the same contract as V1:

- `app_key`: one allowed blog target; `post_id: null` creates a new post.
- Positive `post_id`: update that existing post, using its latest version. An
  optional `version` asserts your last-read version and fails on stale edits.
- `status: published`: publish in this operation. `draft` saves a draft.
- `creator_id`: an existing ID from the selected app's creators endpoint.
- `uploads`: local PNG/JPEG/WebP paths, resolved relative to the JSON file;
  at most 10 MiB per image. `$cover` and `$body1` bind returned registered asset IDs.
- Cover is not inserted into the body. Body images are optional; at most three.
- `alt_text`, source credit, HTTPS `sourceUrl`, license and `licenseUrl` live in
  each image's `blog_details` entry. Unknown optional attribution stays empty.

Only one object is accepted; no arrays or folder batch publishing. The service
retains existing asset ownership, validation, no-delete, SEO, audit and version rules.

## One-time backend activation

The implementation includes a central migration; no table is created at startup.
Review the configured central DB/revision, then apply the explicit migration and
restart/deploy the backend containing the new automation router:

```powershell
uv run alembic current
uv run alembic upgrade ba20d619c2f1
```

The new endpoint prefix is `/api/v1/blog-automation/apps/{app_key}`. V2 is the
operator workflow version; post bodies reuse the V1.1 content contract.
No endpoint grants, key credentials or live publication are provisioned by tests.

Provision against an existing gateway AuthorizedApp whose active API-enabled owner
has an approved dashboard membership. The following defaults to a **plan only**;
replace IDs and choose scopes deliberately:

```powershell
# Plan grants for an existing key.
uv run python -m app.blog_automation.provisioning --key-id 123 --app-key ailettergen --app-key azeemlab --permissions read upload create update publish --days 90

# Apply that reviewed plan (same args plus --apply).
uv run python -m app.blog_automation.provisioning --key-id 123 --app-key ailettergen --app-key azeemlab --permissions read upload create update publish --days 90 --apply

# Alternatively, issue a dedicated key for an EXISTING gateway app, with an encrypted output file.
uv run python -m app.blog_automation.provisioning --issue-for-app 7 --key-file "C:/secure/new-blog-automation.key" --app-key ailettergen --permissions read upload create update publish --days 90 --apply

# Revoke one target; other explicit target grants are retained.
uv run python -m app.blog_automation.provisioning --key-id 123 --app-key ailettergen --revoke --apply
```

Repeat `--app-key` for any of the six targets. Grants last 1–365 days (default 90)
and can be renewed by reapplying a plan. Key revocation and account/membership
disablement take effect on the next request. Renewal is an operator action, not a
browser session refresh. A normal app key without an explicit blog grant has no
blog access. Admin membership never bypasses the per-key target/operation grant.

Provisioning adds only exact automation routes to the credential app's existing
endpoint catalog. It does not add dashboard membership permissions. Operators
also need the existing endpoint execute grants plus blog page/app/action grants;
viewers retain existing read restrictions. Publish requires a publish scope and a
complete owner profile. No app scope is implied by an Origin header.

## Interrupted runs

Receipts in `.receipts/` bind the input file/content and backend, including across key rotation.
They save upload UUIDs and asset IDs, never raw credentials. Upload retries reuse
their original token. Re-running an unchanged completed input reads its saved post.
Post timeout, 503 or an interrupted post write leaves a pending fence; inspect the
server record before manually reconciling it. Do not delete a receipt to blindly
repeat a create. A crashed process may leave its `.lock`; remove it only after
confirming the original process has stopped and checking the receipt/write state.

## Verification scope

Automated tests use six disposable SQLite databases, actual auth dependencies and
fake B2. They verify target/asset isolation, publish scopes, account and grant
revocation/expiry, image upload and post read-back, client retry behavior, migration
DDL and retained V1 behavior. They do not prove hosted PostgreSQL load or live B2
availability, and do not publish live test articles.
