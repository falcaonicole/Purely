# Installation and request access

These are black-box acceptance tests for the [POC API](../../docs/spec.md). Run against an isolated database and a controllable fake worker. Use the [Milano submission](../fixtures/milano.json) after loading its approved codes in the test registry. Start each scenario with no matching product. Do not record real tokens in test output.

## A1 · Registration and token storage

- **Given** two new extension installations A and B without accounts or credentials.
- **When** each service worker calls `POST /v1/clients` without authorization.
- **Then** each receives `201` and a different nonempty token once. Only the hashes are stored in `web_clients`. Neither token appears in logs, traces or later API responses.
- **And** restarting A reuses its token from `chrome.storage.local`. Network inspection shows the service worker makes every Purely API call. Content scripts neither read nor send the token.
- **And** exceeding the configured registration limit from one IP returns `429 RATE_LIMITED` without creating another client.

## A2 · Invalid token returns 401

- **Given** A has submitted a valid request with its bearer token and received job J and request R.
- **When** a client uses a non-issued bearer token on each of `POST /v1/analyse` with a valid body and `GET /v1/analyse/J?requestId=R`.
- **Then** both responses are `401` with `Content-Type: application/problem+json`, `status=401` and `code=UNAUTHORIZED`. Neither response reveals job state, caller data or the credential.
- **Repeat** without the authorization header and with a malformed bearer header. No unauthorized submission creates a request, product or job, or calls Gemini.

## A3 · One installation cannot read another installation’s job

- **Given** A and B hold valid, distinct tokens. Pause the worker. A submits the fixture and receives `202` with J and R. B has never submitted this product.
- **When** B polls `GET /v1/analyse/J?requestId=R` using B’s token, even with A’s `callerId` added to the query.
- **Then** B receives `404 JOB_NOT_FOUND` with the same public error shape and detail as an unknown job. A can poll the same URL and gets `202`.
- **When** the worker finishes, repeat both requests. B still gets `404` and A gets `200` with R’s result. No lookup trusts the supplied `callerId`.

## A4 · Shared work does not share submissions

- **Given** the worker is paused. A submits the fixture twice, changing only the second request’s sodium field from 192 mg to 193 mg. B submits the original fixture with a different price.
- **Then** all three submissions receive `202`, one shared job J and three distinct request IDs R1, R2 and R3. Only R2 has `NUTRITION_MISMATCH`.
- **And** one product stores baseline nutrition. Three `request_details` rows reference J. Only R1 owns the job. Unmapped fields are absent.
- **When** A polls J with R3, or B polls J with R1 or R2, each gets `404 JOB_NOT_FOUND` even though both installations participate in J.
- **When** the worker finishes, A retrieves R2 then R1. R2 returns 193 mg and its mismatch warning. R1 still returns 192 mg without that warning. B retrieves R3 with its own price.
- **And** a repeat submission with a different price returns `200` with that price. The product’s nutrition baseline is unchanged and never appears in any response.
- **And** missing or malformed `requestId` returns `422 VALIDATION_FAILED`. A valid ID paired with the wrong job returns `404 JOB_NOT_FOUND`. There is no fallback to the latest submission.
