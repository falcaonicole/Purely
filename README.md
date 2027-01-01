# yours Purely

**Making healthier food choices, one product at a time.**

yours Purely is an AI-powered food product intelligence platform designed to help consumers make more informed and healthier food choices while shopping online.

It combines browser extensions, intelligent data extraction, and an LLM-powered backend to analyse food products, break down their ingredients, highlight potential health concerns, and provide nutritional insights.

By transforming complex food labels and ingredient lists into easy-to-understand information, Purely aims to make clean eating more accessible, transparent, and convenient.

**The goal is simple: Know what you eat. Understand what you buy. Eat better.**

This repository contains the FastAPI backend, a background worker and the PostgreSQL setup. See the [design spec](docs/spec.md) and [API examples](docs/api.md).

## Set up a new development machine

Follow these steps once for a fresh local database. If you already have a working installation, jump to [starting the services](#6-start-the-api-and-worker) or [upgrading an existing database](#database-upgrades-and-deployment).

The commands use Bash or Zsh on macOS or Linux. On Windows, run them inside WSL with Linux Python and PostgreSQL. The worker uses Unix signal handlers.

### 1. Install the prerequisites

- Git and access to the repository.
- Python 3.12 and `venv`, or `uv` to manage Python and the virtual environment.
- PostgreSQL 16 or later with the `psql` client, UTF-8 encoding and the `pg_trgm` extension available. Start the server before continuing.
- For live analysis, an API key and model access for Gemini or OpenAI. You can run the API and automated tests without a provider key.

**macOS with Postgres.app** — Install and open Postgres.app, initialize a local server if needed and start it. If you use Homebrew, `brew install git uv` installs the other tools. Add the PostgreSQL tools to the current shell if `psql` is missing. Repeat this in new terminals or add the line to `~/.zshrc`.

```sh
export PATH="/Applications/Postgres.app/Contents/Versions/latest/bin:$PATH"
```

**Ubuntu 24.04 or Ubuntu 24.04 on WSL** — For a new local installation, install the packages and start PostgreSQL. Create a PostgreSQL login matching your Linux username if it doesn't already exist. Run the last command from your regular user account.

```sh
sudo apt update
sudo apt install git python3.12 python3.12-venv postgresql postgresql-contrib
sudo service postgresql start
sudo -u postgres createuser --createdb "$USER"
```

**Check the connection** — These commands assume a local PostgreSQL login with permission to create a database. For password authentication, set `PGHOST`, `PGPORT` and `PGUSER` in your shell first, for example `export PGHOST=127.0.0.1 PGPORT=5432 PGUSER=purely_dev`. Use an existing role and enter the password when prompted.

```sh
git --version
psql --version
psql -X -d postgres -c 'SELECT current_user, current_database(), version();'
```

### 2. Clone the application branch

```sh
git clone --branch feature/dev_nicole https://github.com/falcaonicole/Purely.git
cd Purely
```

Run all remaining commands from this repository root, where `app/`, `sql/`, `resources/` and `requirements-dev.txt` are located. If you already cloned the default branch, use `git fetch origin` and `git switch feature/dev_nicole` inside the checkout.

### 3. Install Python dependencies

Choose one method. The development requirements include [the runtime dependencies](requirements.txt) and test tools.

**Using uv**

```sh
uv venv --python 3.12
uv pip install -r requirements-dev.txt
```

**Using Python 3.12 and pip**

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
```

Check that `.venv/bin/python --version` reports Python 3.12. The commands below use the virtual environment directly, so activation is optional.

### 4. Configure the local environment

```sh
cp -n .env.example .env.dev
chmod 600 .env.dev
```

Open `.env.dev` in your editor. For the local socket login used above, set the database URL as follows.

```dotenv
PURELY_DATABASE_URL=postgresql:///YoursPurely
```

For a password login, use `postgresql://purely_dev:PASSWORD@127.0.0.1:5432/YoursPurely` instead. Replace the sample user and password, URL-encode special characters in credentials and match the host and port used by `psql`. Keep the capital **Y** and **P** in `YoursPurely`.

For Gemini, keep the model settings from [.env.example](.env.example) if your account has access to that model, then put your [Google AI Studio key](https://aistudio.google.com/apikey) in `GOOGLE_API_KEY`. For OpenAI, set `PURELY_LLM_PROVIDER=openai`, set `PURELY_LLM_MODEL` to an accessible model that supports structured output and fill in `OPENAI_API_KEY`. Only the worker needs provider credentials.

Keep real credentials in the ignored `.env.dev` file or process environment. Leave `PURELY_JWT_SECRET` blank for local installation tokens. Both processes must connect to the same database. See [environment profiles](#configure-an-environment) for staging and production.

### 5. Create and populate the database

#### Manual database setup

Run each command once, in order. Stop if a command fails. If you already have a database named `YoursPurely`, check whether it is empty before proceeding. Skip script 01 for an existing empty database. For populated installations, follow the [upgrade instructions](#database-upgrades-and-deployment).

```sh
psql -X -v ON_ERROR_STOP=1 -d postgres -f sql/01_create_database.sql
psql -X -v ON_ERROR_STOP=1 -d YoursPurely -f sql/02_create_tables.sql
```

Script **01** creates the database. Script **02** creates the [schema](docs/schema.md) in `public`, including `pg_trgm`, nine tables, indexes, three helper functions and the `product_label_items` view. The local setup uses the owner account. Script **03** is optional for [separate runtime roles](#database-upgrades-and-deployment). **Skip 04–06 on a fresh manual installation.** Alembic uses those scripts for upgrades.

#### Load the INS registry

Run [script 07](sql/07_load_ins_registry.sql) through `psql` from the repository root. Its `\copy` command reads [resources/ins_registry.csv](resources/ins_registry.csv) relative to your terminal's current directory.

```sh
psql -X -v ON_ERROR_STOP=1 -d YoursPurely -f sql/07_load_ins_registry.sql
```

Verify the installation.

```sh
psql -X -d YoursPurely -c "SELECT count(*) FROM pg_tables WHERE schemaname = 'public';"
psql -X -d YoursPurely -c "SELECT registry_version, count(*) FROM public.ins_registry GROUP BY registry_version;"
```

Expect **9 tables** and **674 codes** for `CXG 36-1989-2025`. New entries start with a null `ing_id`. Rerunning 07 updates changed names, classes and versions while preserving existing ingredient links.

### 6. Start the API and worker

Start PostgreSQL first. Use two terminals in the repository root. On later runs, start here and reuse the existing environment and database.

**Terminal 1 — FastAPI**

```sh
ENVIRONMENT=dev .venv/bin/uvicorn app.main:app --reload
```

Open [Swagger UI](http://127.0.0.1:8000/docs) or [the OpenAPI schema](http://127.0.0.1:8000/openapi.json). The application entry point is `app/main.py`.

**Terminal 2 — Background worker**

```sh
ENVIRONMENT=dev .venv/bin/python -m app.worker.main
```

The worker can be quiet while waiting for jobs. Without a worker, new analyses stay queued. Press Ctrl+C in each terminal to stop the services. Restart both processes after editing `.env.dev`.

### 7. Verify a request

In [Swagger UI](http://127.0.0.1:8000/docs), expand each endpoint and select **Try it out** and **Execute**. A new analysis can incur provider charges. For a check without a model call, stop after registration or run the [automated tests](#integration-tests).

1. Run `POST /v1/clients`. Expect HTTP `201`. Copy the returned `token` value without the quotes.
2. Select **Authorize** and paste the token into **InstallationToken**. Swagger adds the `Bearer` prefix.
3. Run `POST /v1/analyse` with the example below. A fresh request normally returns HTTP `202` with `jobId` and `requestId`. A cached result can return HTTP `200` immediately.
4. For a `202`, run `GET /v1/analyse/{jobId}` with both IDs and the same token. Repeat every few seconds until HTTP `200`. Check the result's `status` for `complete`, `partial` or `failed`.

```json
{"productName": "Sample Cereal", "Ingredients": "Oats, Salt"}
```

### Troubleshooting setup

| Symptom | What to check |
| --- | --- |
| The checkout lacks `app/` or `sql/` | Run `git branch --show-current` and check out `feature/dev_nicole`. |
| `psql` cannot connect | Check that the server is running and that the host, port and role match the connection check in step 1. |
| `pg_trgm` is unavailable | Install the PostgreSQL contrib package for your server version, then retry 02 after the failed transaction rolls back. |
| CSV file missing or `\copy` rejected | Run 07 with `psql` from the directory containing `resources/`. |
| API reports a missing database URL | Check `.env.dev`, the selected `ENVIRONMENT` and any exported `PURELY_DATABASE_URL`. |
| A job remains queued or fails | Check terminal 2, the database URL, model access and provider key. See [worker diagnostics](#worker-behavior-and-diagnostics). |

## Configuration and operations

### Configure an environment

[Central settings](app/config/settings.py) use Pydantic Settings. The process variable `ENVIRONMENT` selects exactly one profile relative to the repository root. It defaults to `dev` for existing local commands. Invalid selectors fail validation before file access. Setting `ENVIRONMENT` inside a file has no effect.

| Environment | File | Start FastAPI with the virtual environment active |
| --- | --- | --- |
| Development | `.env.dev` | `ENVIRONMENT=dev uvicorn app.main:app --reload` |
| Staging | `.env.staging` | `ENVIRONMENT=staging uvicorn app.main:app` |
| Production | `.env.prod` | `ENVIRONMENT=prod uvicorn app.main:app` |

1. On a fresh checkout, copy [.env.example](.env.example) to the profile you need if it does not already exist. Git ignores the local profiles. Limit their permissions to your account. You can omit the file entirely when the deployment supplies all required values through the environment.
2. Set `PURELY_DATABASE_URL` for the API and worker. A local PostgreSQL socket can use `postgresql:///YoursPurely`. Use separate database URLs and credentials for staging and production. Keep `PURELY_DEBUG=false` outside local development.
3. For the worker, set `PURELY_LLM_PROVIDER`, `PURELY_LLM_MODEL` and the [matching provider credential](#switching-langchain-providers). For Gemini, obtain a [Google AI Studio key](https://aistudio.google.com/apikey) and set `GOOGLE_API_KEY`. The API can run without model credentials. Keep `PURELY_WORKER_MAX_ATTEMPTS=1` for one call per job.
4. In deployed environments, supply secrets through the process environment from your secret manager. Keep provider keys scoped to the worker. The optional `PURELY_JWT_SECRET` accepts at least 32 characters when set. The existing installation tokens do not use JWTs.

Process variables override the selected file. Explicit constructor values take priority in tests. Blank file entries count as unset and dollar signs in credentials remain literal. Local development uses `.env.dev`. The generic `.env` is never loaded.

Import `from app.config.settings import settings` to reuse the process instance. `settings.worker` and `settings.llm` validate their respective settings on first access at worker startup. FastAPI exposes the same configuration through `app.state.settings`. Restart the affected processes after configuration changes.

### Database upgrades and deployment

**Alembic option** · After database creation, set `PURELY_DATABASE_URL` and use `.venv/bin/alembic upgrade head` instead of script 02. Then [load the registry](#load-the-ins-registry). Alembic adds its revision table. To track a verified fresh manual installation, use `.venv/bin/alembic stamp 0004_unique_ingredient_ids`. Revision 0001 uses the [frozen original baseline](migrations/0001_baseline.sql).

**Existing nine-table installations** · Back up the database and stop the API, workers and imports during the upgrade. For an Alembic-managed baseline run `.venv/bin/alembic upgrade head`. For manual installations apply only the outstanding scripts, in order. Run [04](sql/04_ingredient_resolution.sql) if the old `ingredients_alias` table still exists, then [05](sql/05_unique_product_names.sql) for product uniqueness. Apply [06](sql/06_unique_ingredient_ids.sql) to remove repeated ingredient IDs and keep the corresponding first label positions in existing requests. Reapply the runtime grants below before restarting. Fresh installations already include these changes.

The [upgrade](sql/04_ingredient_resolution.sql) accepts both original variants. It preserves existing additive names. Where the old SQL omitted that column, it derives the name from the linked ingredient, removing a trailing matching code in parentheses. Check those names against the reference before importing more codes. It makes registry ownership nullable, renames `ingredients_alias` to `ingredient_alias` and enforces one owner per normalized alias. A duplicate normalized alias, code or standard name aborts the transaction. Review those entries manually and retry. No ingredients are merged or deleted.

The product upgrade adds the `yp_product_name` normalization function and a unique index on the full `products.prd_name`. It creates no tables. Duplicate names abort the upgrade without deleting or merging products. Check for name collisions before upgrading a populated catalogue.

```sql
SELECT lower(btrim(regexp_replace(normalize(prd_name, NFKC), '[[:space:]]+', ' ', 'g'))) AS name_key,
       array_agg(prd_id ORDER BY prd_id) AS product_ids
FROM products GROUP BY 1 HAVING count(*) > 1;
```

The API and worker use [Python formatting](app/domain/text.py) when writing `products.prd_name` and `ingredients.ing_standard_name`. Responses use the same formatter for older records and direct imports. SQL writes retain their supplied capitalization. For example, `cITRIC ACID (330)` becomes `Citric Acid (330)`. INS suffixes like `500(ii)` and units like `250 ml` stay lowercase. Aliases and matching keys remain lowercase.

**Deployment roles** · Use dedicated non-owner logins without inherited write rights. Supply each process its own connection URL. Apply [runtime grants](sql/03_runtime_grants.sql) as owner with the existing role names.

```sh
psql -X -v ON_ERROR_STOP=1 -d YoursPurely -v api_role=yp_api -v worker_role=yp_worker -f sql/03_runtime_grants.sql
```

### Worker behavior and diagnostics

The API and worker can fill a missing link. An unknown code gets a provisional ingredient and code alias. A successful model identification sets its standard name to `Additive Name (code)` without adding a registry entry. Unidentified codes stay eligible for retry.

The worker records `PURELY_PROMPT_VERSION` with the model name. Choose a model with enough output capacity for 60 structured results.

**One model call per job by default.** The worker sends one entry per distinct ingredient ID needing analysis, in label order. An active ingredient is cached exactly when `is_ing_analysed` is true and its analysis row exists. Changing the prompt version or age alone does not schedule work. To request a refresh, clear the flag before resubmission. A full cache hit makes zero calls. When another job owns a needed ingredient, the worker waits in the queue and rechecks the cache before sending anything. The worker holds no database connection during inference.

The [prompt](app/llm/prompts/analyse_v1.md) and [schema](app/llm/schemas.py) require a single JSON object with an `items` array and a nullable `prdProcessingCategory`. The worker supplies the complete ingredient list for product classification. Only missing or stale entries carry an input key and receive ingredient analysis. The API returns the latest supported product estimate or null. A missing category alone never triggers another call. Each item echoes `input_key` and includes `ingCanonicalNameList`, `ingUsage`, `ingHealthCategory`, `ingRisks`, `diseaseLinkedToIng` and `studyLinks`, plus identity, status, type and processing category. Missing evidence can be reported explicitly. Links are checked for HTTPS syntax only. Claims and references remain unverified.

A malformed or duplicate item cannot displace a valid sibling. The worker saves valid items individually and drops ambiguous synonyms. A conflicting standard name or a mismatch with the stored INS code rejects the affected item and rolls back its new aliases. When several items propose the same standard name, only the ingredient that already owns that alias can use it. Failed refreshes preserve the last validated result. With the default budget, unresolved items produce a partial or failed result. The worker records attempts before dispatch. A crash between that commit and the network call can consume the attempt without producing a result. Submitting again can queue unresolved work.

| Worker setting | Default | Meaning |
| --- | ---: | --- |
| `PURELY_WORKER_MAX_ATTEMPTS` | 1 | Keep at 1 for a single call. Values 2 or 3 explicitly enable additional calls for unresolved items only. |
| `PURELY_WORKER_LEASE_SECONDS` | 180 | Active job and reservation lifetime. Renewed every 30 seconds or one third of the lease, whichever is shorter. |
| `PURELY_WORKER_POLL_SECONDS` | 1 | Idle and shared-work polling delay. |
| `PURELY_LLM_TIMEOUT_SECONDS` | 120 | Provider timeout per batch attempt. |

The worker writes the current analysis, inferred functional class, validated aliases, analysis flag and dates together. For a conflict, inspect the corresponding `ing_id` in `ingredients`, `ingredient_alias` and `ins_registry`. A `possible_duplicate` warning signals a conflicting or ambiguous model suggestion. Existing aliases and registry links stay with their owners. Use `retire_ingredient` to preserve historical label positions.

If the worker logs `provider_failure=service_unavailable http_status=503`, the model service could not handle the request. With the default one-attempt budget, wait briefly and repeat `POST /v1/analyse` with the same label and installation token. For a `202`, poll with the returned job and request IDs. Polling a failed job never schedules another call.

To allow up to three attempts for local testing, stop the current worker and run `ENVIRONMENT=dev PURELY_WORKER_MAX_ATTEMPTS=3 .venv/bin/python -m app.worker.main`. The worker schedules retries for unresolved ingredients after 15 seconds and then 45 seconds, measured from the end of each attempt. An explicit provider `Retry-After` in seconds or HTTP date format can extend the delay up to 24 hours. Waiting on another job's reservation consumes no attempts. Retries can increase model usage. Finished jobs stay closed.

| Provider response | Worker action |
| --- | --- |
| HTTP 429, 503, 504 or a local timeout | Requeue unresolved ingredients if attempts remain. |
| HTTP 400, 401, 402, 403, 404, 405, 413, 415 or 422 | Stop retrying the rejected request. Check the credentials, model, or request before resubmitting. |
| A valid response with only unrelated, duplicate or invalid items | Record `invalid_output` and retry within the same budget. |

To diagnose a job, bind its UUID string as `$1`. The error log contains sanitized categories and HTTP status codes.

```sql
SELECT request_id, request_status, attempt_count, started_at, completed_at,
       error_code, request_error_logs, input_json->>'run_after' AS run_after
FROM request_details WHERE job_id = $1 AND input_json->>'owner' = 'true';
```

### Product matching and polling

1. Register with `POST /v1/clients`. Send the token in `Authorization: Bearer <token>`. Revoked and expired tokens return `401`.
2. Send a [label](docs/api.md) to `POST /v1/analyse`. A `200` gives the current result. A `202` gives both UUIDs and a queued or running status. A refresh may include stale data in `previousResult`.
3. Poll `GET /v1/analyse/{jobId}?requestId={requestId}` with the same installation. Stop on a terminal `200`. An unmatched combination returns `404 JOB_NOT_FOUND`.

Provide a string `sku`, `brand` and seller when available. Full product names are globally unique after Unicode normalization, lowercasing, trimming and whitespace collapse. Word order and pack text remain significant. Compatible submissions reuse one product ID across sellers, SKUs and submitted sizes. For example, two submissions for `Grain Flour` with sizes `200 g` and `400 g` share a product. Each response shows the submitted size. Different brands or ordered ingredients under the same name require review. The SKU is optional metadata. A different product name has its own ID even when the SKU is the same. Trigram search suggests review candidates only. See [matching rules](docs/spec.md#step-6--identify-a-listing).

Each request retains its own UUID, parsed label, nutrition, flags and warnings. Unmapped metadata is discarded. Image URLs lose their query strings and fragments. Keep secrets out of free text. Comparable changes per 100 g or 100 ml add `NUTRITION_CHANGED` without overwriting the baseline. Only `products.ingredients_id_list` stores the canonical IDs. Each ID appears once in order of first appearance, even when a label uses several aliases or codes for the same ingredient. Query `product_label_items` ordered by `prd_id, position` and investigate any row with `missing_reference`.

One request owns the job. The worker records its dispatch budget and lease on that row and rechecks shared ingredients before calling the model. `PURELY_WORKER_LEASE_SECONDS` controls ownership during inference. `PURELY_DATABASE_LOCK_TIMEOUT_MS` and `PURELY_DATABASE_COMMAND_TIMEOUT_SECONDS` bound database waits.

### Integration tests

Run `.venv/bin/python -m pytest -q` for a local check. Tests that require PostgreSQL skip unless you enable one of the options below. Tests use fake providers and simulated HTTP transports, so you can leave the API and worker stopped.

**Local PostgreSQL** — Create a separate test database once with the same login used for setup. The test role needs permission to create schemas. Each test creates its own schema and removes it afterward.

```sh
createdb yours_purely_test
psql -X -v ON_ERROR_STOP=1 -d yours_purely_test -c 'CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;'
```

Run the full suite with the test database URL. For password authentication, use the same URL format as in step 4 with `yours_purely_test` as the database name.

```sh
PURELY_TEST_DATABASE_URL=postgresql:///yours_purely_test .venv/bin/python -m pytest -q
```

**Testcontainers** — With Docker running, use a disposable PostgreSQL container instead.

```sh
PURELY_TESTCONTAINERS=1 .venv/bin/python -m pytest -q
```

### Switching LangChain providers

The [provider factory](app/llm/factory.py) binds a Pydantic response schema to a LangChain chat model. Change `PURELY_LLM_MODEL` to a specific model ID that supports structured JSON output and restart the worker. Supply the matching key as a server-side secret.

| Provider | `PURELY_LLM_PROVIDER` | Credential |
| --- | --- | --- |
| Gemini (default) | `google_genai` | `GOOGLE_API_KEY` |
| OpenAI | `openai` | `OPENAI_API_KEY` |

`build_provider(settings.llm, ResponseSchema)` returns an `LLMProvider`. Call `await provider.analyse(instructions, label.parsed_ingredients)` with trusted instructions. Only ingredient keys and names from the label enter the graph and prompt. The worker requests strict JSON Schema output on OpenAI and JSON Schema output on Gemini. Both responses undergo local validation. The adapter makes one attempt with a 120-second timeout by default (`PURELY_LLM_TIMEOUT_SECONDS`). It never switches providers automatically.

The adapter validates the original model text as one complete JSON document before applying the response schema. Incomplete responses, duplicate JSON fields and trailing text fail validation. Run `.venv/bin/python -m pytest tests/test_llm.py` to exercise both SDKs with simulated HTTP responses. These tests require no credentials. Live model quality evaluation is separate from these tests.

### Inspect a parsed label locally

Run this from the repository root with the virtual environment active. Parsing needs no database or Gemini credentials.

```python
import json
from pathlib import Path

from app.api.submission import parse_submission

raw = json.loads(Path("tests/fixtures/maggi.json").read_text())
label = parse_submission(raw)
print(label.model_dump_json(
    include={"name_key", "parsed_ingredients", "measurements", "warnings"}, indent=2
))
```

The parser retains the original fragments in each item’s `inputs` and the position map in `ingredient_order`. It uses the first occurrence of each distinct key for inference, including its section, parent compounds and quantity. In `Filling (Emulsifiers: E322 & INS 476; Salt)`, both additives inherit the emulsifier class and all three items retain the filling context. In `Inner Layer (70%): Water`, only Water is an ingredient. The percentage belongs to the section. For `Contains Added Artificial Flavoring Substances (Ethyl Vanillin)`, the parser extracts Ethyl Vanillin. If the label omits the flavour name, it keeps Artificial Flavoring Substances.

The parser preserves label context and reports recoverable formatting problems in `warnings`. It skips extra closing brackets outside groups (`STRAY_CLOSING_BRACKET`) and can infer a missing comma between compound lists (`MISSING_INGREDIENT_SEPARATOR`). It preserves numeric suffixes such as `451(1)` and emits `AMBIGUOUS_INS_SUFFIX`. Unclosed groups, mismatched bracket types, nesting beyond 32 levels and lists with no usable ingredients return `422 INGREDIENTS_UNPARSEABLE`. More than 60 distinct keys returns `422 VALIDATION_FAILED`.

Nutrition values use a per-100 g or per-100 ml basis when the label provides enough information for conversion. A size in a heading such as `Per serving (25 g)` applies to that section. An explicit amount such as `Sodium 10 mg per 50 g` becomes 20 mg per 100 g without changing the basis for the next entry. The same conversion applies to structured fields such as `Sodium Per 50 g`.

Conflicting serving sizes produce `NUTRITION_MISMATCH`. If the parser cannot determine which size applies, it keeps the per-serving value. A field such as `Sodium (mg)` keeps an unknown basis even when the pack weight is available. Structured fields take precedence over conflicting free text on a comparable basis.

Run these Phase 2 checks without database or model credentials.

```sh
.venv/bin/python -m pytest tests/test_parsing.py tests/test_nutrition.py tests/test_submission.py tests/test_api.py -k 'not postgres'
.venv/bin/python -m mypy app
.venv/bin/ruff check app tests
```

### Request limits

Local limits apply per process. Configure shared limits at the gateway before running multiple workers. A `429` response includes a `Retry-After` header in seconds.

| Setting | Default | Applies to |
| --- | ---: | --- |
| `PURELY_REGISTRATIONS_PER_MINUTE` | 10 | Source IP |
| `PURELY_SUBMISSIONS_PER_MINUTE` | 30 | Installation |
| `PURELY_POLLS_PER_MINUTE` | 60 | Installation, independently of submissions |
| `PURELY_MAX_BODY_BYTES` | 32768 | Each analysis submission |
