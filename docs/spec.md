# Purely /analyse workflow specification

POC design · 21 December 2026 · All food categories

## API at a glance

The extension submits one product label. Purely returns a result immediately when it knows the ingredients. Otherwise it accepts the submission, analyses the missing or stale ingredients in the background and lets the extension poll for that submission.

| Endpoint | Authentication | Success |
| --- | --- | --- |
| `POST /v1/clients` | None, rate-limited by IP | `201` with a one-time installation token |
| `POST /v1/analyse` | Installation bearer token | `200` with a result or `202` with both identifiers |
| `GET /v1/analyse/{jobId}?requestId={requestId}` | Same installation that submitted the request | `202` while pending, then `200` with the result |

**A request identifies one submission. A job identifies shared work.** Two installations can share a job without seeing each other’s submissions. Even two requests from the same installation can have different prices, sizes, nutrition and warnings.

See the [schema](#schema-design), [request flow](#flow-at-a-glance), [response examples](#response-examples) and [phased acceptance tests](#phased-implementation-and-acceptance-tests).

## Scope and principles

- One browser installation is one caller. No accounts or shared extension key.
- The database starts empty. Products share ingredient knowledge across sellers. Each full product name has one owner. Multiple sellers and SKUs can share a product.
- Resolve the full product name, then check the ordered formulation. Similarity only suggests candidates.
- The API validates, parses, matches and persists the submission. It never waits for Gemini. A separate LangGraph worker analyses only the ingredients that need work.
- The configured model generates qualitative ingredient categories and descriptions. Gemini is the default provider in this spec. Both numerical health scores stay null in the POC. There is no product summary or human review workflow.
- The product retains baseline nutrition. Each submission keeps its own normalized result context. Reanalysis updates the shared ingredient in place.

## Tech stack

Target Python 3.12. Use the [runtime dependencies](../requirements.txt) for the application and the [development dependencies](../requirements-dev.txt) for testing.

`requirements.txt`

```
# API
fastapi==0.168.0
uvicorn[standard]==0.56.0
pydantic==2.14.4
pydantic-settings==2.16.4
python-dotenv==1.2.4
httpx==0.29.0
httpx2==2.18.1

# Agentic workflow
langgraph==1.3.3
langchain==1.7.1
langchain-core==1.9.4
langchain-google-genai==4.5.3
langchain-openai==1.8.11
openai==3.74.1

# Database
asyncpg==0.32.0
simplejson==4.3.0
alembic==1.20.1
sqlalchemy[asyncio]==2.0.59

# Resilience
tenacity==9.1.4
```

`requirements-dev.txt`

```
-r requirements.txt

pytest==9.2.0
pytest-asyncio==1.5.0
pytest-cov==7.1.0
types-simplejson==4.3.0.20261217
testcontainers[postgres]==4.15.0
ruff==0.17.7
mypy==2.4.1
asyncpg-stubs==0.32.0
pre-commit==4.7.0
```

| Need | Used here |
| --- | --- |
| Config | `pydantic-settings` |
| Workflow | LangGraph state graph, run by a worker process |
| LLM | LangChain structured output for Gemini or OpenAI behind `LLMProvider` |
| Database | PostgreSQL through `asyncpg` |
| Database setup | Manual SQL or the Alembic baseline for PostgreSQL 16+. |
| Background work | Claim the first request of each group in `request_details` with `FOR UPDATE SKIP LOCKED` |
| Retries | `tenacity` |
| Cleaning | `unicodedata`, `re` (standard library) |
| Rate and size limits | API gateway or reverse proxy |
| Logging and tracing | `logging`, LangSmith |

## Registration and authentication

1. On first run the extension service worker calls `POST /v1/clients` without authentication. Rate-limit registration by source IP. Exceeding the limit returns `429 RATE_LIMITED` without creating a client.
2. Generate a random opaque token using a cryptographically secure generator. Store only its unique hash with the server-generated installation ID in `web_clients`. Return `201 Created` with `{"token":"<opaque token>"}` once. Do not log or trace credentials.
3. The service worker stores the token in `chrome.storage.local` and sends `Authorization: Bearer <token>` on analysis submissions and polls. All Purely API calls go through the service worker. Content scripts receive neither tokens nor API credentials.
4. The server maps the bearer token to `callerId` through its hash. Ignore any client-supplied caller identity for authorization. Check revocation and expiry and update the last-use time on success. Missing, malformed, expired, revoked or unknown tokens return `401 UNAUTHORIZED` before job lookup. Admin credentials, if introduced, remain separate. Gemini credentials stay on the backend.
5. Per-install access is tested in [A1–A4](../tests/acceptance/installation-access.md).

## Schema design

The [DDL](schema.md) defines nine application tables. The two field lists below describe the public API. SQL column names and types are defined in the DDL.

| Tables | Responsibility |
| --- | --- |
| `ingredients`, `ingredient_alias` | Named ingredients with active flags and one owner per normalized alias |
| `ins_registry` | Curated additive names, codes and classes with optional ingredient links |
| `ingredient_analysis` | One current result per ingredient, including inferred roles and provenance |
| `products` | One row per full name, ordered ingredient IDs, nutrition baseline, attributes and flags |
| `contaminants`, `product_contaminants` | Contaminant definitions and per-product detection status and studies |
| `web_clients` | Unique token digest, expiry, revocation and last use |
| `request_details` | Installation-scoped inputs, matching decisions, queue state and diagnostics |

`product_label_items` exposes each ingredient position and identifies missing references. Use soft retirement for ingredients. The POC does not infer contamination or generate numerical health scores.

### `product`

| Column | Type | Source |
| --- | --- | --- |
| `prdId` | bigint, primary key | Generated |
| `prdName` | text | Title-cased catalogue name from `products.prd_name` |
| `prdType` | text | `Product Type`, `Beverage Type` or `Item Type Name`, else null |
| `prdImage` | text URL | Optional request field |
| `price` | numeric | Optional request field |
| `country` | text | `Country of Origin` or `Country as Labeled` |
| `fssai_license` | text | `FSSAI License` |
| `ingredients_name_list` | text[] | First label name or code for each resolved ID, in label order |
| `ingredients_table_id_list` | Derived | Read `products.ingredients_id_list` in first appearance order, with each ID listed once |
| `prdFeatures` | text | `Key Features` |
| `nutrition` | jsonb | Parsed nutrition |
| `seller` | text | `Seller` or `Seller Name` |
| `size` | text | Declared net quantity or pack size |
| `serveSize` | text | `Serve Size`, when available |
| `shelfLife` | text | `Shelf Life` |
| `prdProcessingCategory` | nullable text | Whole-product estimate from the latest supported model classification |
| `prdHealthScore` | nullable smallint | Always null in the POC |
| `contaminantStudy` | jsonb | Null in the POC |
| `isPrdAnalysed` | boolean | True for a complete product result |
| `lastAnalysisDate` | nullable timestamptz | Last complete product analysis, null until the first complete result |
| `prdFlags` | text[] | Presence and explicit label claims only |

### `ingredients`

Descriptions and classifications may be null for pending, failed or insufficient-evidence items. Use empty arrays for absent aliases and study links. The public response adds `labelText` for an unidentified item and `source` for AI-generated content. These values are derived when rendering the request.

| Column | Type | Source |
| --- | --- | --- |
| `ingId` | bigint, primary key | Generated |
| `ingStandardName` | text, required in `ingredients` | Title-cased catalogue name such as `Citric Acid (330)` |
| `ingCanonicalNameList` | text[] | LLM, validated |
| `ingType` | text | LLM |
| `ingHealthScore` | nullable smallint | Always null in the POC |
| `ingHealthCategory` | nullable text | Gemini qualitative category |
| `ingUsage` | text | LLM |
| `ingRisks` | text | LLM |
| `isIngAnalysed` | boolean | True for a substantive, validated analysis |
| `lastAnalysisDate` | nullable timestamptz | Last validated outcome, including insufficient evidence. Null before the first validated outcome. |
| `diseaseLinkedToIng` | text | Optional long text, may describe multiple associations without links |
| `studyLinks` | text[] | Optional HTTPS URLs, empty array if absent |
| `analysisStatus` | text | `pending`, `analysed`, `insufficient_evidence` or `failed` |
| `processingCategory` | nullable text | Reserved for compatibility. The schema stores processing category only at product level. |

### How a request carries shared work

`request_details.request_id` and `web_client_id` use bigint identities. Public request UUIDs live in the server-generated `input_json.request_id`. Public job UUIDs use `job_id` text. The normalized payload contains the parsed label, a position map into its distinct keys, nutrition and flags. Warnings and error logs use their own columns.

A cache hit is `completed` with no job. The first request needing work owns the job. Joiners share the job ID and have separate payloads. Database states `pending` and `processing` map to `queued` and `running` on the wire. On completion the worker marks the group `completed` or `failed`. The API derives complete, partial or failed results from available analyses. The owner envelope carries the lease, deadline, retry schedule and per-key attempt counts.

## Flow at a glance

```mermaid
sequenceDiagram
    participant E as Extension service worker
    participant A as Purely API
    participant D as PostgreSQL
    participant W as LangGraph worker
    opt First run
        E->>A: POST /v1/clients
        A->>D: Store installation and token hash
        A-->>E: 201 with token once
    end
    E->>A: POST /v1/analyse with bearer token
    A->>D: Resolve active ingredients and verified codes
    A->>D: Match full name, verify ordered ingredient IDs
    alt No work due
        A->>D: Save individual request
        A-->>E: 200 with requestId and result
    else Work due
        A->>D: Save request and assign new or shared jobId
        A-->>E: 202 with jobId and requestId
        par Background analysis
            W->>D: Claim the first request in the group
            W->>D: Save validated ingredients and finalize shared status
        and Installation polling
            loop Until terminal response
                E->>A: GET with jobId, requestId and bearer token
                A->>D: Authorize the exact request, then read shared status
                A-->>E: 202 pending, 200 result or 404 if unmatched
            end
        end
    end
```

Polling can begin as soon as the API returns both IDs. The worker runs `analyse → check_output → save` independently with one provider call per job by default. Additional attempts require explicit configuration.

## Step 1 · Receive the request

Assign a trace ID at ingress for every HTTP call, including errors. The submission’s `requestId` remains stable across polls. Authenticate `POST /v1/analyse` and `GET /v1/analyse/{jobId}?requestId={requestId}` as above. Require one authorization header and exactly one polling request ID. The API allows 30 submissions and 60 polls per installation per minute in independent windows. Return `Retry-After` in seconds with `429`. Require one JSON content type (`415` otherwise) and limit the request body to 32 KiB by default (`413`). Apply shared limits at the gateway for multiple workers.

## Step 2 · Validate the input body

Match recognized fields case-insensitively after whitespace normalization. Keep only parsed fields required for processing and display. Discard unmapped metadata and strip query strings and fragments from image URLs.

| Field | Rule | If it fails |
| --- | --- | --- |
| Body | UTF-8 JSON object with unique keys, valid Unicode and finite numbers. Reject duplicate normalized product names, ingredient lists and nutrition fields. | `422` |
| `brand`, `sku` | Optional nonblank strings up to 200 characters | `422` |
| `productName` | Required string, 3–200 characters after trim | `422` |
| `Ingredients` | Required string, 3–3000 characters | `422` |
| `Ingredients` | Not a placeholder such as `NA`, `-` or `See pack` | `422 INGREDIENTS_MISSING` |
| `Nutrition Information` | Optional string, up to 1000 characters | If absent, continue with a warning |
| `Country of Origin`, `Country as Labeled` | Optional string | If absent, use `unknown` |
| `Unit`, `Serve Size` | Optional, number plus unit | If unreadable, ignore with a warning |
| `FSSAI License` | Optional, 14 digits | Store null and warn |
| Product type, `Key Features`, `Seller`, `Seller Name`, `Shelf Life` | Optional strings, up to 2000 characters | Store null and warn |
| `prdImage`, `price` | Optional HTTPS URL without embedded credentials and non-negative number up to 9999999999.99 | Store null and warn |

Prefer `Unit` when it is a mass or volume. Otherwise use `Weight`, `Item Weight`, `Net Quantity` or `Size` before a pack count. Keep serving and package measures distinct. A seller license is distinct from the product FSSAI license. If seller data is absent, add `SELLER_MISSING` and preserve the unknown value. Never substitute an importer or manufacturer for the seller.

## Step 3 · Clean the text

Apply to the name, ingredients and nutrition strings:

1. Unicode NFKC normalisation (`unicodedata.normalize`).
2. Strip HTML tags and control characters.
3. Convert `[ ]` and `{ }` to `( )`, and collapse repeated spaces.
4. Lowercase with `casefold()` for matching. Keep the original text for display.
5. For the ingredient string, remove a leading `Ingredients:` label and a trailing full stop.

### Product name

1. Remove pack sizes by regex: `\b\d+(\.\d+)?\s?(ml|l|g|kg|oz)\b` and `pack of \d+`. Remove the estimated-quantity symbol `℮` alongside measures.
2. The initial removable phrases are `soft drink`, `bottle` and `pouch`. Remove only whole words or phrases.
3. Never remove variant words: `diet`, `zero`, `light`, `classic`, `sugar free`, flavour names.
4. Replace punctuation with spaces.

Example: `Coca-Cola Diet Coke Soft Drink` becomes `coca cola diet coke`.

If the cleaned name is empty, use the casefolded original.

Then build `normalized_prd_name` from the unique words in sorted order: `coca coke cola diet`.

## Step 4 · Parse nutrition

Use a JSON object keyed by normalized nutrient name. Each value is a list of measurements with `value`, `unit`, `basis`, `source` and `original`. Use the structured field name or the free-text field name as the source. When comparable observations agree, keep one measurement and prefer the structured source.

- Read separate nutrient fields and free text, including `Energy 518 kcal` and `Energy (kcal) 384.0`. Support energy/calories, carbohydrate(s), total and added sugar(s), fat/total fat, saturated, unsaturated and trans fat, protein, fibre/fiber, sodium, salt, cholesterol and iron.
- Preserve original text, source, normalized amount, unit and basis per measurement. Bases are `per_100_g`, `per_100_ml`, `per_serving`, `per_pack` and `unknown`. An explicit section heading applies to its entries. Stop at RDA percentages. A pack weight or marketing claim alone does not establish a basis.
- Convert energy to kcal (kJ ÷ 4.184), macronutrients to g and sodium to mg (salt in g × 400). Convert bases only with sufficient compatible measurements. Never assume equal mass and volume.
- Compare like bases after conversion. Prefer a structured value on disagreement and add `NUTRITION_MISMATCH`. Preserve incomparable observations separately. Reject negative amounts, values over 100 g or 900 kcal per 100 g as applicable, total or added sugar above carbohydrate, added sugar above total sugar, or a fat component above total fat on the same basis. Null the affected value and warn.
- Missing nutrition is a warning. The ingredient analysis can proceed. A missing numerical health score or missing nutrition alone does not make an analysis partial.

## Step 5 · Parse ingredients

1. Track bracket depth. At each level split on commas and semicolons outside deeper brackets. Recognize section headings, sentence boundaries and conjunctions separating distinct functional groups. Keep a heading's percentage in the section so `Inner Layer (70%): Water` yields only Water. Preserve decimal points, multiword names and alternatives such as `and/or`.
2. Keep quantities with their item or compound, including `Chocolate (26%) [ ... ]` and `Caffeine (10 mg/100 g)`. Recursively extract the constituents of compounds. Preserve the parent as label context and skip standalone analysis of that parent.
3. Recognize singular and plural functional classes, including colours, emulsifiers, flavours, sweeteners and raising agents. Resolve each child independently, including mixed names and codes. Split grouped codes on commas, `&` or `and`.
4. Normalize bare, INS and E codes with three or four digits, optional letter and optional Roman suffix. Accept internal spacing, including `503 (ii)`. Preserve ambiguous numeric suffixes such as `451(1)` in label text and warn instead of silently converting them to Roman numerals.
5. Keep the full name for a qualifier such as `Vegetable Oil (Palm)` or `Refined wheat flour (Maida)`. Use names inside functional classes such as `Emulsifier (Soy Lecithin)`. A bracketed code supplies the search key. Retain an outside ingredient name only to detect conflicting registrations. Separate allergen warnings, source annotations, additive numbering notes and origin footnotes from ingredients. Do not turn `May also contain` text into confirmed ingredients. For added flavours, extract named constituents inside brackets. Treat combined modifiers such as `Natural & Nature Identical & Artificial Flavours` as one heading. If absent, keep the outer description after `Contains Added`.
6. Assign keys such as `ins:951` and `name:carbonated water`. For ingredient names and proposed aliases, normalize the whole words `flavor`, `flavors`, `flavoring` and `flavorings` to their British spellings. Keep first occurrence order, deduplicate analysis work and retain the original label and section context. Reject more than 60 unique parsed keys with `422 VALIDATION_FAILED`.
7. Ignore a stray closing bracket outside a group and warn with `STRAY_CLOSING_BRACKET`. When a constituent list runs directly into another named compound with a percentage and its own list, infer a comma and warn with `MISSING_INGREDIENT_SEPARATOR`. Keep the parsed context. Unclosed groups, mismatched bracket types, nesting beyond 32 levels or no usable ingredients yield `422 INGREDIENTS_UNPARSEABLE` before queueing or model work. Log a diagnostic without the raw submission.

Diet Coke reference label — Carbonated Water, Acidity Regulators (338, 331(iii)), Sweeteners (951, 950), Preservative (211), Caffeine (10 mg/100 g), Colour (150d), Flavours (Natural Flavouring Substances).

| Position | Key | Class | Quantity |
| --- | --- | --- | --- |
| 1 | `name:carbonated water` |  |  |
| 2 | `ins:338` | acidity regulator |  |
| 3 | `ins:331(iii)` | acidity regulator |  |
| 4 | `ins:951` | sweetener |  |
| 5 | `ins:950` | sweetener |  |
| 6 | `ins:211` | preservative |  |
| 7 | `name:caffeine` |  | 10 mg/100 g |
| 8 | `ins:150d` | colour |  |
| 9 | `name:natural flavouring substances` | flavour |  |

## Step 6 · Identify a listing

PostgreSQL enforces global uniqueness on `yp_product_name(prd_name)`. The key applies Unicode NFKC, lowercasing and whitespace normalization to the complete title. Preserve punctuation, word order and pack sizes. Use the separate `normalized_prd_name` field for search only.

Match by the full product name using the unique index. Compatible submissions share the same product ID across SKUs, sellers, sizes and prices. Keep the first size in `products.prd_size` and return each request’s own size on submission and polling. A change in normalized brand or the ordered list of distinct ingredient IDs requires review (`PRODUCT_NAME_CONFLICT`). A SKU is optional metadata and cannot change the product name.

## Step 7 · Resolve ingredients

Trim, lowercase, collapse whitespace and remove percentages. After resolving aliases and codes, keep only the first position for each ingredient ID in the stored request and product lists. Batch exact lookups against normalized aliases, standard names and registry names or codes. Lock matching registry rows in ID order, then lock the lookup terms and recheck ownership. Reuse an agreed owner or create an ingredient with the cleaned name or `Additive Name (code)`. Add the input alias and both registry aliases, filling only missing links. On an alias race roll back the savepoint and resolve again. Unknown codes receive a provisional code identity until a validated additive name is available.

Ambiguous registrations, retired ingredients, conflicting owners and overlong index entries return HTTP 422. Roll back catalogue changes and retain a failed request with `match_decision='review'` and a safe reason code. Review requires an operator and resubmission.

## Step 8 · Save and queue

Use one transaction. Check active IDs under row locks and lock the matching product row. On a concurrent insertion of the same name, roll back the savepoint and reread the winner at READ COMMITTED. Limit the operation to three attempts. Hold the product lock through job selection and request insertion. Record the match decision, parser version and request-specific nutrition and flags. Add `NUTRITION_CHANGED` for comparable differences without replacing the baseline. Return a cached result only when all ingredients have both an analysis row and a true `is_ing_analysed` flag. Clear that flag explicitly to request another analysis. A missing row resets an inconsistent true flag during resolution.

### Product flags

Return `prdFlags` as an array. Derive presence flags such as `CONTAINS_CAFFEINE` from parsed ingredients. Record explicit label claims with their source in normalized data and distinguish them from calculated flags. Use the submission’s own data on both immediate and polled responses. Defer numerical `HIGH_SUGAR`, `HIGH_SODIUM` and `HIGH_SATURATED_FAT` rules until thresholds are defined. Defer code-based sweetener classification until a list is configured. An absent flag makes no safety claim.

## Step 9 · Call Gemini in the worker

1. Claim a due or expired owner in creation order with `FOR UPDATE SKIP LOCKED`. Set a fresh lease and mark the group processing. Renew every 30 seconds or one third of the lease, whichever is shorter.
2. Serialize overlapping dispatches with transaction advisory locks. Recheck freshness and active leases. If another group owns required work, queue a later check without charging an attempt. Commit the budget and release the connection before inference.
3. Send ingredient names or INS codes in label order through `LLMProvider`. Include `input_key` only for ingredients due for analysis. Others provide context for estimating the processing of the entire product. Treat input as data. Analyse each requested ingredient independently. Exclude product names, seller, raw payload, credentials and user details.
4. Require one JSON object with a nullable `prdProcessingCategory` and an `items` array containing one structured item per requested key. Allow `insufficient_evidence` explicitly. Never request a product summary, database match ID or numerical score.

### Output contract

The top-level `prdProcessingCategory` estimates the NOVA group from the full ingredient list. The following labels are stored and returned verbatim.

- `NOVA 1 - Unprocessed or Minimally Processed Foods`
- `NOVA 2 - Processed Culinary Ingredients`
- `NOVA 3 - Processed Foods`
- `NOVA 4 - Ultra-Processed Foods (UPFs)`

Store a supported value in `product.prd_processing_category` under the active worker lease. Failed calls, missing categories and null or unsupported values preserve the previous estimate. A full cache hit returns the stored value or null without a separate model call.

Each entry in `items` follows these rules.

| Field | Rule |
| --- | --- |
| `input_key` | Exactly one requested key |
| `analysisStatus` | `analysed` or `insufficient_evidence` |
| `ingStandardName`, `ingCanonicalNameList` | Standard name and array of alternate names or codes |
| `ingType`, `ingUsage`, `ingRisks` | Model-generated type and descriptive text |
| `ingHealthCategory` | Worst, Very Bad, Bad, Neutral, Fair, Good, Very Good, Excellent, or Insufficient Evidence |
| `processingCategory` | `culinary`, `processed` or `ultra_processed_marker` when supported |
| `diseaseLinkedToIng`, `studyLinks` | Optional long text and optional array of links from any domain |

Map `insufficient_evidence` to the category `Insufficient Evidence`. Allow unsupported fields, including the standard name, to remain null. When the standard name is null, keep only the unresolved input mapping in the work tables and ignore proposed synonyms. A null name during refresh leaves earlier identified data untouched. The API supplies null scores independently of Gemini.

## Step 10 · Validate output and limit retries

- Validate with Pydantic. Ignore extra keys, retain valid unique results and mark missing, duplicate or invalid requested items unresolved. Check that an INS input agrees with the returned codes. Drop conflicting synonyms. If two ingredients propose the same standard name, accept it only for its existing alias owner.
- Accept well-formed HTTPS study links from any domain. Remove malformed links. Preserve disease text even when no link remains. URL syntax does not establish that a source exists or supports a claim.
- Return AI claims directly as `source: ai_estimate` with an unverified-content disclaimer. There is no review gate or admin review API in this POC.
- Use one persisted budget across timeouts, rate limits, invalid output, truncation and job restarts. Default to one call per job. Setting `PURELY_WORKER_MAX_ATTEMPTS` to 2 or 3 opts into retries for unresolved items only. Count each dispatched batch against its items before sending it. Disable hidden retries and verify actual call counts. Waiting and database-only retries make no provider calls.
- Schedule retries after 15 and 45 seconds. A longer provider `Retry-After` can extend the wait up to 24 hours. Stop on permanent request rejections such as invalid credentials or an unavailable model ID. Store a sanitized failure category and HTTP status in `request_error_logs`. Keep the public polling response independent of provider diagnostics.

## Step 11 · Save and finalize

Save each ingredient in a separate transaction. Validate the lease and batch membership, reject conflicting identities and skip ambiguous synonyms. Register accepted normalized alternative names as aliases. When exactly one unlinked registry entry matches and its name and code have no other owner, link it and adopt the registry standard name. Log possible duplicates for review. For an unknown code use the validated model name followed by the code in parentheses. Models cannot add INS entries. Replace the current analysis completely, clear old verification and confidence fields, synchronize dates and the analysis flag, and invalidate affected product scores. Store model and prompt version as `model@version` in `llm`. Unversioned imports use v1. Preserve prior validated data when a refresh fails.

| Terminal state | Meaning |
| --- | --- |
| `complete` | Every distinct ingredient has a current substantive analysis. Null numerical scores are expected. |
| `partial` | At least one insufficient-evidence result, a mixture of available results and failures, or a failed refresh with a previously saved result. Include a reason and mark any stale data. |
| `failed` | All required analyses failed and no result is available. Include a safe reason. |

Set `isPrdAnalysed` true only for complete results and record the completion date. For a named ingredient a validated insufficient-evidence result sets the database completion flag and retains the public partial status with `isIngAnalysed` false. An unknown code still requires a specific additive name and substantive analysis. Do not refresh a current insufficient-evidence result just because the product is partial.

Record the execution outcome on the first request in the group. A completed poll uses the latest available ingredient data and derives the public result status from those data. An older submission can therefore improve after a later successful analysis. Polling alone never enqueues a refresh. Preserve the submission’s listing, nutrition, flags and warnings throughout.

## Step 12 · Return the individual submission

| Request | Situation | Response |
| --- | --- | --- |
| `POST /v1/analyse` | No work due | `200` result with `requestId` and null `jobId` |
| `POST /v1/analyse` | New or shared work | `202` with `jobId`, unique `requestId` and job status |
| `GET /v1/analyse/{jobId}?requestId={requestId}` | Queued or running | `202` with both IDs and status |
| Same GET | Finished | `200` with both IDs and result |
| Same GET | Missing request ID or malformed UUID | `422 VALIDATION_FAILED` |
| Same GET | Unknown ID, mismatched pair or another installation’s submission | `404 JOB_NOT_FOUND` |

Both IDs are server-generated UUIDs. The service worker always sends the original submission’s `requestId`. Poll every two seconds, backing off to ten. Require a single matching `request_details` for the authenticated `callerId`, `jobId` and `requestId` before exposing any state. After authorization, read only worker status and outcomes from the group’s first request. Read listing fields, nutrition, flags and warnings from the authorized request. Never select the latest row or authorize by job membership alone.

While refreshing, include available previous analysis in the `202` response under `previousResult`, clearly marked stale. The final response uses the following public contract.

- Put every public product field from the schema at the root. No `product` wrapper. Use the stored product and ingredient display names. Use this submission’s nutrition, flags, price, size, seller, image and serving information. Use the ordered keys retained in the normalized request to align names, resolved IDs and ingredient records with this submission even on a cache hit.
- Include each resolved ID once in `ingredients`, using the first label occurrence and the latest shared analysis. Include the label text for unidentified ingredients. Use `source` of `ai_estimate` for Gemini content. Failed items without prior data have null analysis fields.
- Include `requestId`, `jobId`, `status`, `reason` (null for complete), `warnings` and `disclaimer`. Suggested wording is “AI-generated information. Claims and links have not been independently verified. Informational only, not medical advice.”
- Never expose raw payloads, identity hashes, caller identities, tokens, reservations, internal job errors or worker metadata.

### Response examples

This synthetic example uses one ingredient to show the complete response shape. The extension sends the bearer token on both calls. The example nutrition value is test data.

**Submission** · `POST /v1/analyse`

```json
{
  "productName": "Sample Grain Flour 200 g",
  "Ingredients": "Sample grain",
  "Seller": "Sample Shop",
  "Country of Origin": "India",
  "Unit": "200 g",
  "Nutrition Information": "Per 100 g: Sodium 8 mg",
  "Sodium Per 100 g": "8 mg"
}
```

**Accepted** · HTTP `202`. Keep both IDs. While pending, polling returns the same identifiers with status `queued` or `running`.

```json
{
  "jobId": "719c7ab6-3d1b-4837-b56e-763d3a0b664d",
  "requestId": "c15c4259-af0b-4779-a572-4019bafc8ec4",
  "status": "queued"
}
```

**Poll** · `GET /v1/analyse/719c7ab6-3d1b-4837-b56e-763d3a0b664d?requestId=c15c4259-af0b-4779-a572-4019bafc8ec4`

**Finished** · HTTP `200`. Gemini returned insufficient evidence for the ingredient. The client stops polling. Each nutrient contains a list of measurements so values with different bases can coexist.

```json
{
  "jobId": "719c7ab6-3d1b-4837-b56e-763d3a0b664d",
  "requestId": "c15c4259-af0b-4779-a572-4019bafc8ec4",
  "status": "partial",
  "reason": "Insufficient evidence for one or more ingredients.",
  "prdId": 41,
  "prdName": "Sample Grain Flour 200 g",
  "prdType": null,
  "prdProcessingCategory": null,
  "prdImage": null,
  "price": null,
  "country": "India",
  "fssai_license": null,
  "ingredients_name_list": ["Sample grain"],
  "ingredients_table_id_list": [73],
  "prdFeatures": null,
  "nutrition": {
    "sodium": [
      {
        "value": 8,
        "unit": "mg",
        "basis": "per_100_g",
        "source": "Sodium Per 100 g",
        "original": "8 mg"
      }
    ]
  },
  "seller": "Sample Shop",
  "size": "200 g",
  "serveSize": null,
  "shelfLife": null,
  "prdHealthScore": null,
  "contaminantStudy": null,
  "isPrdAnalysed": false,
  "lastAnalysisDate": null,
  "prdFlags": [],
  "ingredients": [
    {
      "ingId": 73,
      "ingStandardName": "Sample Grain",
      "ingCanonicalNameList": [],
      "ingType": null,
      "ingHealthScore": null,
      "ingHealthCategory": "Insufficient Evidence",
      "ingUsage": null,
      "ingRisks": null,
      "isIngAnalysed": false,
      "lastAnalysisDate": "2026-12-21T12:00:00Z",
      "diseaseLinkedToIng": null,
      "studyLinks": [],
      "analysisStatus": "insufficient_evidence",
      "processingCategory": null,
      "labelText": "Sample grain",
      "source": "ai_estimate"
    }
  ],
  "warnings": [],
  "disclaimer": "AI-generated information. Claims and links have not been independently verified. Informational only, not medical advice."
}
```

**Cached partial** · A repeat of the identical POST while this outcome is current returns HTTP `200` immediately without queueing work. Only the following fields change from the finished result.

```json
{
  "requestId": "ae98f692-b572-46ff-ae7d-8a27a8db686e",
  "jobId": null
}
```

For a complete result, `reason` is null and `isPrdAnalysed` is true. Both numerical scores remain null.

## Error format

Every `4xx` and `5xx` uses Problem Details (RFC 9457) with `Content-Type: application/problem+json`. Override FastAPI’s default handlers, and configure the gateway to send the same shape.

```json
{
  "type": "about:blank",
  "title": "Unprocessable Content",
  "status": 422,
  "detail": "Ingredients could not be parsed.",
  "instance": "/v1/analyse",
  "code": "INGREDIENTS_UNPARSEABLE",
  "requestId": "...",
  "errors": []
}
```

| Status | `code` |
| --- | --- |
| 401 | `UNAUTHORIZED` |
| 404 | `JOB_NOT_FOUND` |
| 413 | `BODY_TOO_LARGE` |
| 415 | `UNSUPPORTED_MEDIA_TYPE` |
| 422 | `VALIDATION_FAILED`, `INGREDIENTS_MISSING`, `INGREDIENTS_UNPARSEABLE` |
| 429 | `RATE_LIMITED` |
| 500 | `INTERNAL_ERROR` |
| 503 | `SERVICE_UNAVAILABLE` |

Never put stack traces, SQL or provider errors in `detail`.

## Project structure

```
app/
  main.py
  config/    settings.py for API, worker and LLM settings
  api/       routes, auth, errors
  domain/    cleaning, parser, nutrition, matching, flags
  db/        pool, repositories
  llm/       base.py, factory.py, schemas.py
    providers/  gemini.py, fake.py
    prompts/    analyse_v1.md
  worker/    main.py, graph.py
migrations/
tests/       acceptance, fixtures, unit, integration, contract, quality
docs/spec.md
```

`domain/` does no I/O and imports nothing from `api/`, `db/` or `llm/`.

## LLM layer and operations

- Keep the `LLMProvider` boundary. An adapter accepts system instructions, ingredient data and a structured schema. It returns parsed items, token counts, model ID and stop reason. Map vendor failures to rate limit, timeout, truncation or invalid output. Only provider adapters import vendor libraries.
- Select Gemini or OpenAI through [worker settings](../README.md#switching-langchain-providers). Keep credentials on the server. Pin the model ID in `PURELY_LLM_MODEL` and use a shared versioned prompt. No automatic fallback. A model switch affects new work. Raise `promptVersion` to refresh old analyses.
- Keep the qualitative category definitions in the prompt. Numerical scoring, external grounding, secondary models, human approval and vector search are deferred.
- For manual setup, follow the [database instructions](../README.md#manual-database-setup). Run the [table script](../sql/02_create_tables.sql) in the empty `YoursPurely` database or use Alembic. Select [the environment profile](../README.md#configure-an-environment) with `ENVIRONMENT`. Configure locks, timeout, attempt budget and prompt version via `pydantic-settings`.
- Use structured logs with trace, submission and job IDs where available. Monitor cache hits, duration, failures and tokens per product. Exclude raw requests and credentials. LangSmith tracing is optional and sends ingredient text outside the service.

## Phased implementation and acceptance tests

Use a fake provider for routine tests, `httpx.AsyncClient` for HTTP contracts and Testcontainers with real PostgreSQL for persistence and concurrency. The [installation access scenarios](../tests/acceptance/installation-access.md) specify the authentication tests in detail.

| Phase | Acceptance criteria |
| --- | --- |
| 0 · Contract and fixtures | Check the four label cases below. Verify the response examples against all public fields. A cached partial returns a fresh request ID, null job ID and no new work. |
| 1 · Registration and API | A1 and A2 pass. Invalid tokens return `401` before processing. Invalid JSON, placeholders, oversized bodies, incorrect media types and exceeded limits yield the specified errors. |
| 2 · Parsing | Pass the label cases below, 60/61 unique-item boundary and unbalanced bracket tests. No parser failure calls Gemini. Diet Coke, Coke Zero and Coke remain distinct. Word order does not change the search key. |
| 3 · Persistence | Verify nine empty tables, the diagnostic view, deduplication in first appearance order, registry checks, retirement, constraints and rollback. |
| 4 · Matching and queue | Concurrent identical submissions create one product with one claimable job. Compatible SKUs share a product. Conflicting labels leave the product unchanged. Cache hits make no model calls. |
| 5 · Worker | Two products share one new ingredient analysis. Reclaim expired leases and reject old writes. Retry only unresolved items. Simulated repeated failures stay within budget and release reservations. A stale result remains visible during refresh. |
| 6 · Gemini | Validate categories with null scores. Preserve optional disease text without studies. Drop malformed links. A current insufficient-evidence result returns `partial` without repeat billing. Verify the provider sees only ingredient data. |
| 7 · Retrieval | A3 and A4 pass before and after completion. A joining caller sees only their own request ID and fields. Reanalysis updates the existing ingredient. Older requests show its latest analysis with their own nutrition, flags and warnings. Responses exclude the raw input and private worker fields. |
| 8 · Reliability and quality | Exercise proxy errors, database outages and worker restarts. Check at least 50 real labels by hand. Run the separate model evaluation below before model or prompt changes. |

### Reference label cases

| Input | Expected checks |
| --- | --- |
| Diet Coke in Step 5 | Exactly nine keys in the specified order, including `331(iii)` and the caffeine quantity. |
| [Milano cookies](../tests/fixtures/milano.json) | Keep the 26% chocolate context, extract soy lecithin and `503(ii)`, `500(ii)`, `472e`. Deduplicate sugar. Exclude the trailing allergen list. Retain 518 kcal per 100 g and ignore RDA percentages. |
| [Tim Tam](../tests/fixtures/tim-tam.json) | Preserve “Original”, remove both pack measures, map Australia and 163 g, warn about missing nutrition and seller. Extract `E476` and `E223`. Exclude origin and precautionary allergy text. |
| [Maggi noodles](../tests/fixtures/maggi.json) | Accept lowercase keys and `Seller Name`. Distinguish both sections, extract the spice constituents, preserve the ambiguous `451(1)` annotation and deduplicate `508`. Read sodium as 1000 mg with unknown basis. Preserve the 70 g pack weight. |

### Separate Gemini quality evaluation

Run paid tests separately. Record model and prompt version for 30–50 hand-checked ingredients. Compare full batches with batches of five. For substantive cases, require a category within one step of the expected category, all key risks and no disease beyond the accepted set. Check insufficient evidence as a separate outcome. Do not evaluate numerical scores. Investigate any failure before adopting a changed prompt or model.
