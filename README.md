# Two-wheeler PDF service

A FastAPI service that generates a Key Facts Statement (KFS) or a Digital Application Form from a Salesforce JSON payload. Generation is synchronous. Salesforce receives PDF bytes or a Base64 JSON response in the original call. Each Gunicorn worker handles one generation at a time.

## Documents and languages

- **KFS** uses `metadata.documentType = "TWO_WHEELER_LOAN_KFS"`. The service fills disclosures and paginates the supplied repayment schedule. [Example KFS payload](tests/fixtures/kfs.json)
- **Digital Application Form** uses `requestMetadata.formType = "DIGITAL_APPLICATION_FORM"`. Set `requestMetadata.hasCoApplicant` to the JSON boolean `false` for an applicant-only form, or `true` and supply the `coApplicant` details for a joint form. [Example application payload](tests/fixtures/application-full.json)

Both documents have Assamese, Bengali, Gujarati, Hindi, Kannada, Malayalam, Marathi, Odia, Tamil, and Telugu templates. KFS supports these ten regional languages exclusively. Use the authenticated `/ready` endpoint to see which editions are available in a running deployment.

## Run locally

Use Linux, Python 3.12, and a shell in the directory containing `server.py`. From the full integration checkout, run `cd python` first. These commands start a loopback server with an ephemeral API key and auditing disabled for the local example.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock
export PDF_API_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export APP_ENV=development PDF_AUDIT_ENABLED=0 REQUIRE_TEMPLATE_APPROVAL=0
export HOST=127.0.0.1 PORT=8000
python server.py &
PDF_SERVER_PID=$!
```

Wait for startup, then run the examples below **in the same shell** so curl uses the same key. Stop this instance with `kill "$PDF_SERVER_PID"`. For repeat use, supply your settings through a private `.env` file or the deployment environment. The launcher gives exported variables precedence.

## Generate a PDF

```bash
curl --fail --silent --show-error http://127.0.0.1:8000/health
curl --fail --silent --show-error -H "X-API-Key: $PDF_API_KEY" \
  http://127.0.0.1:8000/ready

curl --fail --silent --show-error \
  -H "X-API-Key: $PDF_API_KEY" -H 'Content-Type: application/json' \
  --data-binary @tests/fixtures/kfs.json \
  'http://127.0.0.1:8000/generate-pdf?language=hindi' \
  --output kfs-hindi.pdf
```

For an application form, use `tests/fixtures/application-full.json`, select `language=hindi`, and save the response as `application-hindi.pdf`. If the payload also specifies a language, it must agree with the query parameter.

**Postman:** Use the same POST URL, set `X-API-Key` to the service key, select **Body → raw → JSON**, and paste the fixture. Save the successful response to a PDF. For a printable JSON response, use `POST /generate-pdf-base64`. It returns `pdfBase64`, `fileName`, `pageCount`, and `sizeBytes` alongside the request metadata.

PDF downloads and Base64 responses use the same filename. An application uses its case ID when filename-safe, then the Salesforce record ID or request ID as a fallback. A KFS uses the record ID or request ID. Examples include `TW-621001_Application_Applicant_Hindi.pdf`, `TW-621001_Application_Joint_Telugu.pdf`, and `TEST-KFS-1_KFS_Hindi.pdf`.

## Health, errors, and audit

- `GET /health` is public. HTTP 200 means ready. HTTP 503 includes reason codes. Authenticated `GET /ready` adds per-document and per-language details.
- Generation errors return JSON with `requestId`, `errorCode`, and `message`. JSON syntax errors report a one-based line and column. A missing value after a recognized field name also reports the field path, expected value, and what the parser encountered. HTTP 422 responses include an `errors` array of messages and a matching `errorDetails` array for Salesforce. Each detail includes `field` (a field path), `code`, `message`, `line` and `column`. Positions are one-based and are null for schema checks. A document-level error can have a null field. For example, an unquoted PAN has code `UNQUOTED_VALUE` and a string missing its closing quote has code `UNTERMINATED_STRING`. `message` retains the first diagnostic for existing clients. The validator collects independent schema errors and can continue past missing member values, missing commas between object fields, or Python-style literals for diagnostics only. A broken structure or a failed prerequisite can prevent later checks. Repayment row indexes start at zero. For a busy worker, honor the `Retry-After` header. Generation errors include `traceId` in the JSON body. It matches the `X-Trace-Id` header and the audit event for that attempt. Successful binary and Base64 responses include `X-Template-SHA256` and `X-Mapping-SHA256` for the files used to render the document. Startup configuration errors log the setting and its requirement without exposing its value.
- For production auditing, set `PDF_AUDIT_ENABLED=1`, supply a separate `PDF_AUDIT_HMAC_KEY` of at least 32 bytes, and set `PDF_AUDIT_DB_URL` to a reachable PostgreSQL connection URL. Successful generation commits its audit record before sending the PDF. Successful Digital Application events include `application_variant` (`applicant_only` or `with_co_applicant`) inside the signed JSON event. Historical events may omit it.
- For a rejected `FIELD_OVERFLOW`, read `errorDetails[].field`, `.page` (one-based PDF page) and `.language`. Repayment cell paths include the zero-based schedule row index.
- Default limits are 1 MiB per request, 1 MiB per generated PDF, and 120 KFS instalments. Worker, timeout, retention, and template-approval settings are documented in the [deployment guide](DEPLOYMENT.md).

## Code and tests

Requests enter through [main.py](main.py). The [API layer](api/) handles authentication, validation, generation responses, and auditing. [Salesforce adapters](adapters/) translate the two payload shapes. The [document router](services/document_router.py) selects the renderer and application variant. [Templates](templates/) and [field maps](config/) are paired by document, variant, and language. Shared KFS terms and field mappings live in [kfs_product.json](config/kfs_product.json).

Run the service tests from the same activated environment:

```bash
python -m pip install pytest httpx
python -m pytest -q tests
```

The tests generate PDFs from synthetic payloads and inspect their contents. Set `TEST_POSTGRES_URL` to a disposable database to exercise PostgreSQL auditing. The separate process-level health stress suite has additional prerequisites in the [deployment guide](DEPLOYMENT.md).

## AWS deployment status

AWS Lambda is the target. The current [Dockerfile](Dockerfile) starts Gunicorn through [server.py](server.py). A Lambda invocation adapter, AWS deployment definition, and a verified API Gateway callout from Salesforce are still pending.
