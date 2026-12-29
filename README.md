<p align="center">
  <img src="docs/screenshots/overview.png" width="340" alt="Holy Spend's Overview card, inline in a chat">
</p>

<h1 align="center">Holy Spend</h1>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2ea043.svg" alt="MIT license"></a>
  <img src="https://img.shields.io/badge/hosting-self--hosted-2ea043.svg" alt="Self-hosted">
  <img src="https://img.shields.io/badge/works%20with-any%20MCP%20client-2ea043.svg" alt="Works with any MCP client">
  <a href="https://adi-sharma-96.github.io/holy-spend/"><img src="https://img.shields.io/badge/site-adi--sharma--96.github.io%2Fholy--spend-2ea043.svg" alt="Live site"></a>
</p>

<p align="center">
You already have Claude, ChatGPT, Cursor, or something else that speaks
MCP open all day. Now it also knows what you spent at the grocery store
this month, whether that "deal" on olive oil is actually cheaper than
what you paid last time, and whether your own basket is getting better
or worse for you.
</p>

> No new app. No dashboard to remember to check. You just ask.

<p align="center"><a href="https://adi-sharma-96.github.io/holy-spend/"><strong>→ See it as a page</strong></a></p>

---

## The actual point of it

Most expense trackers make you do the work: type in every purchase, pick
a category, remember to open the app. This one flips that. Forward a
bill and it's logged, full stop, that part works for anything. Itemize
a grocery receipt instead and it goes further: per-unit pricing, price
alerts, your own inflation number, a nutrition grade.

Full pitch, with screens: **[→ See it as a page](https://adi-sharma-96.github.io/holy-spend/)**.
Real examples of all of it in use: **[docs/use-cases.md](docs/use-cases.md)**.

All of it lives inside a chat you already have open. That's the whole
idea.

It's built for one person per deployment, on purpose. No sign-up page,
no multi-user login. Your data sits in a database only you control.
Nothing about your spending goes anywhere except the model you're
already talking to.

It also doesn't run its own OCR or call out to a separate AI API to
read a receipt. It uses the model you're already talking to, the one
in the subscription you already pay for. No metered API bill stacking
on top.

---

Everything below is just how to get it running.

## Is this for you?

No coding required, but you'll need:

- a free [Supabase](https://supabase.com) account, for the database
- somewhere to host the backend (a free option, covered in Step 2)
- a chat client with custom MCP connector support, Claude, ChatGPT,
  Cursor, or similar
- about 30-45 minutes

## Step 1: Set up the database

1. Create a project at [supabase.com](https://supabase.com). Pick a name
   and password, you'll need the password again shortly.
2. Open the SQL Editor and run:
   ```sql
   create role expense_app login password 'pick-a-password-here' nosuperuser nocreatedb nocreaterole noinherit nobypassrls;
   ```
   Then open
   [`supabase/bootstrap/001_runtime_role.sql`](supabase/bootstrap/001_runtime_role.sql),
   copy everything from the `alter role expense_app...` line to the end of
   the file, paste it into a new query, and run it.
3. Open [`supabase/migrations`](supabase/migrations). Run each `.sql` file
   in numeric order in the SQL Editor, one at a time.

   Have `psql` and a terminal? Steps 2 and 3 both collapse into this. Go
   to Project Settings → Database and copy the connection string shown
   there as-is (it already has a `postgres` user and the password you set
   in step 1, don't touch it):
   ```bash
   psql "<paste the connection string here>" -f supabase/bootstrap/001_runtime_role.sql
   for f in supabase/migrations/*.sql; do psql "<same connection string>" -f "$f"; done
   ```
   The bootstrap script asks you to type an `expense_app` password when it
   runs. That's a new password you're creating for the app, different from
   your project password above.
4. **Authentication → Users → Add user.** Any email/password works, it's
   never used to log in. Copy the User UID.
5. Back in the SQL Editor:
   ```sql
   insert into profiles (id, display_name, default_currency)
   values ('paste-the-user-uid-here', 'Your Name', 'USD');
   ```
   Save that UID, it's your `OWNER_USER_ID`.
6. **Storage → New bucket**, name it exactly `receipt-originals`, leave it
   private.
7. Grab three values for the next step, from Project Settings: your
   **Project URL**, your backend-only **secret key** (called `service_role`
   on older Supabase projects), and your **connection string** from the
   Database page (URI tab). Edit the connection string's username/password
   to `expense_app:<the password from step 2>`.

## Step 2: Deploy the backend

Two services from the same Docker image: one private (does the work), one
public (what your chat client connects to).

- **[Cloud Run](docs/gcp-cloud-run-deployment.md)**, genuinely free at
  this app's scale, no trial to run out later. A few more setup steps (a
  GCP project, a Docker image registry, IAM permissions).

Prefer another host? It's the same Docker image and the same env vars,
so anywhere that runs containers works, you're just on your own for the
setup steps. The guide uses the values from Step 1 (`OWNER_USER_ID`, the
connection string, `SUPABASE_URL`/`SUPABASE_SECRET_KEY`) and ends with a
working `api` URL, that's what Step 3 below needs. Come back here once
you have it.

## Step 3: Connect it

This works with any client that supports custom MCP connectors. Claude's
the fastest to walk through, so that's below.

1. Claude: **Settings → Connectors → Add custom connector.**
2. URL: your `api` domain plus `/mcp`.
3. Authentication: OAuth. Advanced settings: paste in the
   `OAUTH_CLIENT_ID`/`OAUTH_CLIENT_SECRET` you set in Step 2.
4. Connect. Claude handles the approval redirect on its own.

Using ChatGPT? See [docs/chatgpt-connection.md](docs/chatgpt-connection.md).
Cursor or anything else that speaks MCP: same shape, add a custom
connector pointing at your `api` domain plus `/mcp`, OAuth, same client
ID/secret from Step 2.

If your host cannot render the widget, ask it to open the hosted tracker.
When enabled by the instance owner, the chat returns a short-lived **Open
tracker** link for read-only access. Spend comparisons use inclusive local dates. Month and year
compare through the same calendar date, capped at the prior month end or
February 28. Rolling windows use the preceding equal number of days.
Verified changes require declared coverage throughout. With undeclared
days, only the change in recorded amounts is shown. Any declared gap,
unequal day counts, empty side or nonpositive baseline suppresses both
percentages. Ordinary comparisons also require completed classification.

Nutrition separates verified labels from source-backed estimates (≈).
Each tier divides net eligible cost by purchased protein and scales to
100 g. Price headlines show up to three changes of at least CAD 5 at the
latest purchased quantity. Other currencies and smaller changes remain
in history. See [self-hosting](docs/self-hosting.md) for setup.

## Step 4: Try it

- "Open my expense tracker"
- "I spent $12.50 at Starbucks today, add it"
- Attach a receipt photo and say "add this"
- "What did I spend on groceries this month?"

---

## Extending it

The whole thing is a normal FastAPI + React repo. If you use Claude Code
or Codex, point it at this repo and it can walk you through setup, debug a
deployment, or build on top of it (new categories, a different chat host,
whatever you want).

## Want more?

**Deployment**
- Cloud Run in detail, including the actual free-tier cost breakdown: [docs/gcp-cloud-run-deployment.md](docs/gcp-cloud-run-deployment.md)
- Connecting ChatGPT specifically (Developer Mode, the Secure MCP Tunnel): [docs/chatgpt-connection.md](docs/chatgpt-connection.md)
- Every environment variable, running from source, Docker: [docs/self-hosting.md](docs/self-hosting.md)

**Automate it further**, both optional, both work by giving a scheduled
chat task (Claude or ChatGPT, running on a timer) a prompt to follow, no
app code changes either way.
- Nutrition scoring stays current on its own, pulls from USDA/Open Food Facts automatically: [docs/nutrition-automation.md](docs/nutrition-automation.md)
- Forward receipt emails (Amazon, Uber Eats, Instacart, and more) and have them added on their own: [docs/email-receipt-ingestion.md](docs/email-receipt-ingestion.md)

**Building on it**, for contributing, or if you're pointing Claude Code
or Codex at this repo per "Extending it" above.
- Architecture and how the pieces fit together: [docs/architecture.md](docs/architecture.md)
- Security model: [docs/security.md](docs/security.md)
- Taxonomy v2, the classification system behind Price Watch, Nutrition, and every category: [docs/taxonomy-v2.md](docs/taxonomy-v2.md)
- **Price Watch** rebuilds comparable unit-price histories from confirmed purchases, including older receipts. **Deals** highlights drops between the two most recent comparable purchases, with dates and stores. Historical lows are reference prices. The tracker has no live store quotes.
- **My Inflation** compares up to three early and three late purchase dates per product at the same store and channel over 180 days. **What I Paid** pools stores and channels. Each uses its own early spending weights, capped at 35% per product where possible.
- Matching checks product, variant, brand, pack, unit and currency across stores. Receipt abbreviations and scale annotations can match without rewriting historical evidence. Estimates, conflicting aliases and unresolved refunds stay out of automatic matches. **Fix matches** handles exceptions.
- For one original purchase, submit the file and extracted facts once with `capture_receipt`. Approve the returned draft revision to confirm. Missing brand or package details limit comparisons without delaying a balanced purchase. Recheck the source and ask once for missing financial facts.
- Connect once per platform at `/mcp` for single receipts, batches, email processing, nutrition and the tracker. Existing profile URLs work after refreshing tool discovery. Reading an inbox requires mailbox access in the host.
- Automatic confirmation is off by default. The owner can enable it for clean routine purchases through private server configuration. See [receipt consent, connector setup and rollback](docs/analyze-before-commit-receipts.md). Use `create_receipt_draft_from_file` to always save a draft.
- “Show my tracker” returns the existing widget and a short overview by currency, even in text-only clients.
- Receipt storage and lifecycle: [docs/supabase-storage.md](docs/supabase-storage.md), [docs/analyze-before-commit-receipts.md](docs/analyze-before-commit-receipts.md)
- Multi-receipt batches persist per-file progress for resume and retry. Confirmation checks the reviewed revision and warnings; adjusted orders can retain multiple originals and sourced wallet events on one purchase.

## License

[MIT](LICENSE)

## PAT verification and pepper rotation

`python -m scripts.manage_pat create` now requires `--verify-url https://your-api.example` (or `PAT_VERIFY_BASE_URL`) and checks the committed token against `/v1/auth/verify`. The explicit flag takes precedence. A saved token is printed once even when the check fails; a nonzero result means it has **not** been verified. Use `--skip-verification` only for offline provisioning: it returns `CREATED_UNVERIFIED` (exit 15). For a local HTTP server, add `--allow-loopback-http`; remote targets require HTTPS. Do not point the CLI at `/mcp`.

Creation requires a non-development `PAT_PEPPER` even when `ENVIRONMENT` defaults to `local`. The default pepper is allowed only with `--allow-development-pepper` and an explicitly selected literal loopback target; local HTTP also requires `--allow-loopback-http`. This exception is for disposable local development only.

To check a previously saved token without database access or a local pepper, run `python -m scripts.manage_pat verify --verify-url https://your-api.example --user-id <UUID> --token-id <UUID>`. The token is entered at a hidden prompt; `--stdin` is available for protected pipelines. Repeat `--scope <SCOPE>` for an exact expected scope set. Without scopes, only identity is checked. Exit codes: `VERIFIED=0`, `AUTH_REJECTED=10`, `IDENTITY_MISMATCH=11`, `VERIFICATION_UNAVAILABLE=12`, `TARGET_INCOMPATIBLE=13`, `VERIFICATION_DENIED=14`, `CREATED_UNVERIFIED=15`, `CONFIGURATION_ERROR=16`. A 401 does not identify the cause; network failure does not imply rejection. Verification proves acceptance at the selected origin, not MCP or host readiness.

`PAT_PEPPER` remains the current hashing secret. An optional previous secret requires all three settings: `PAT_PREVIOUS_PEPPER`, `PAT_PREVIOUS_PEPPER_VERSION`, and a timezone-aware `PAT_PREVIOUS_PEPPER_RETIRE_AT`; label the current key with `PAT_PEPPER_VERSION` (default `v1`). New PAT and OAuth tokens use only the current key. The previous key stops authenticating at the deadline, without a restart. Deploy dual-key-capable code with the old key still current before activating a new current key. Keep both keys available while any new-key tokens may exist; an older single-key revision cannot authenticate them.

## Offline catalogue review

Display names are derived at read time. Keep raw wording, measurement evidence and existing history keys when saving. The optional display fields require no database upgrade. Roll back by restoring the prior API and widget together.

Use a private ignored directory with a sanitized single-owner export. In `inventory.json`, put the ordered list responses in `pages` and one detail response per transaction in `details`. Remove notes, file names, URLs, secrets and free-form metadata. In `closing.json`, store the second listing under `pages` and a `checks` map from each transaction ID to the result of comparing two complete detail reads. Use a pseudonymous owner scope. Never combine accounts.

Freeze `baseline.json` by calling `scripts.catalogue_replay.replay(observations(details, scope), end_date)` against the baseline dashboard and serializing its return value to JSON. Use the same scope and date in the dry run.

```sh
python -m scripts.catalogue_audit output/review local 2026-01-01
python -m pytest tests/test_catalogue.py
```

The command validates paging, compares both simulations, and writes local JSON reports and grouped questions. It has no live writer. Older exports may lack alias counts, decisions or legacy evidence markers. Review those independently before considering any link. The SQLite rehearsal is in memory only. No deployment, migration or reader applies the manifest.

Keep the private targets.json registry across replays for the same owner. It binds confirmed variant and pack evidence to a stable proposal even as observations change. A stored identity takes precedence over a new proposal. Disagreements must be resolved independently. A missing identity does not generate a question by itself.

The optional stored_evidence_empty marker distinguishes empty stored evidence from explicit unknowns in new detail exports. Old exports can be explored in sensitivity.json only. To compare a frozen capture with a server listing, supply server.json with listing and basket, end.json with the closing listing, details.json keyed by transaction ID, and history.json keyed by basket identity. Optional queue.json contains review rows with evidence revisions. Missing or capped supporting records are not proof of approval. The offline sandbox requires explicit selection and a separate approval digest for each direction. It cannot write to Holy Spend.

For a full audit request `get_expense` with `include_catalogue_evidence=true` for every transaction, including resolved items. Keep the top-level `catalogue_evidence` array with each detail. Each entry contains the item ID, evidence revision, owner-wide alias target count used by repeat matching and the latest product decision for that revision. An explicit null decision means no matching decision was found. An absent projection means unknown. The issue queue is only a partial fallback. Use ordered lists of pages for both server listings when pagination is required.

Freeze the baseline with the same evidence. The audit rejects inconsistent revisions and missing pages. Check support.json for gaps and supported-links.json for evidence-backed candidates. The separate proposed.json and sensitivity.json scenarios may include blocked hypothetical links. Never import those as mappings. The manifest counts overlap between display previews and primary dispositions. See manifest-counts.json for the breakdown.

## Receipt product review

Saving a draft returns a product review for its purchase lines. The original wording and charged amounts stay intact. Review exceptions together and choose a product for just this purchase, edit the draft for another product, or leave a line unknown. Strong matches show their basis in a disclosure. Selecting **Remember at this store** is a separate opt-in. Approving an expense no longer writes store or global legacy aliases. Existing aliases remain classification hints.

For text clients, send the latest reviewed revision and warning acknowledgement to the existing confirmation tool. Include the snapshot's product review token and choices only for the relevant lines. Each choice contains an item ID, a candidate anchor ID or null, and an optional remember flag, default false. Cached clients can still approve expenses without learning. Use the batch snapshot to collect exceptions, then confirm each authorized attachment independently. Email capture stays subject to owner review. Use draft_only on routine capture to force a draft.

Only supply printed identifiers in field_provenance.identity.source_ref with observed evidence, using sku:VALUE or gtin:DIGITS. Keep the actual retailer distinct from the provider. Current lookup uses the merchant spelling, channel, provider and source. No fuzzy store merges. Product selections are separate observations and do not backfill price history. To forget or restore a remembered observation, inspect the current event with get_expense and use decide_product_review with the event ID, a fresh operation ID and decision forget or restore.

Apply migrations in numerical order through 0041, then apply supabase/migrations/0042_receipt_choices.sql before starting this application. The existing expense_app role needs SELECT and INSERT only on receipt_choices. New installations receive those permissions during runtime role setup. No hosted reader grant or backfill is required. Older servers ignore the new table but still write legacy hints. For rollback, drain writes and restore the previous application, leaving receipt_choices and its audit trail intact. Keep consent unchanged. Historical data changes require separate approval.

### Personal price comparisons

Price Watch keeps historical Deals separate from two 180-day comparisons. My Inflation matches retailer and channel. What I Paid pools stores and channels, so promotions and switches can affect it. Neither is annualized. The baskets can differ.

Both views include documented product discounts. Only What I Paid includes general basket coupons. Fees, payment credits and delivery waivers do not reduce merchandise prices. The coverage denominator follows the same discount policy as each view. Unknown allocations remain excluded from comparisons.

On new receipt and email drafts, add the optional `promotion` field to a discount or coupon adjustment only for additional, documented savings. For example, a $3 brand offer applying only to the first and third purchase lines can be recorded as

```json
{"type":"coupon","amount":"3.00","promotion":{"scope":"product","eligible":[0,2],"evidence":"Save $3 on eligible brand purchases over $15"}}
```

Use zero-based positions in the full items array. Use `basket` for general offers with every eligible position and `fee` with an empty list for verified fee offsets. Enter the credit actually applied after thresholds and caps. Never repeat savings already reflected in net line amounts. Shared product credits are allocated first, then basket credits against remaining eligible prices. Proportional shares use whole cents and are marked as estimates. Changed receipt lines invalidate the allocation. Existing receipts without documented scope are not assigned guessed terms.

Before upgrading from 0043, apply 0044_green_bell_peppers.sql and 0045_price_store_aliases.sql in order from supabase/migrations. Run scripts/verify_p4_rollout.sql before switching traffic. The comparison queries require the new table even when there are no store mappings. Both migrations leave purchase history unchanged.

Existing hosted tracker installations need the read-only column grants in `supabase/bootstrap/003_hosted_price_trends.sql` before upgrading. Run that file with psql in a single transaction with ON_ERROR_STOP enabled. Fresh hosted setup includes it automatically. Skip this step if hosted tracking is disabled.

Call `get_personal_basket_index` with currency and mode `my_inflation` or `what_i_paid`. Omit mode for the original blended result. Version 2 uses charged purchase amounts less line taxes and fees as its trackable denominator. Lines with uncertain credits stay in that denominator but cannot establish a price. Within each series, divide daily net spend by comparable quantity. Average the first and last one to three dates separately. Weight returns by early spend, combining stores within products before applying a 35% product cap (relaxed for fewer than three products).

Confidence starts low below eight products or 50% coverage. A product at 35% weight or more also lowers confidence. So does a majority of weight on one date per side, spans under 30 days or observations over 60 days old, evaluated separately.
