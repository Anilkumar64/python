# Production PDF service

Install Python 3.12 and run the following commands from the service directory in an activated virtual environment.

```sh
python -m pip install --require-hashes -r requirements.lock
python server.py
```

The launcher starts Gunicorn with the Uvicorn worker class. It binds to HOST and PORT, recycles workers after MAX_REQUESTS plus random MAX_REQUESTS_JITTER, and applies GRACEFUL_SHUTDOWN_SECONDS during shutdown. Set HOST to 127.0.0.1 for loopback testing. Each admitted request owns its worker's generation lock from body read through audit. An overlapping request receives HTTP 503 and Retry-After of one second. A deadline kills the worker and closes the request. Gunicorn also monitors worker heartbeats if a native call stalls the interpreter.

## Service layout

Gunicorn loads `main:app`. The routes delegate request parsing and Salesforce validation to `api/validation.py`, generation and response auditing to `api/generation.py`, and worker startup and shutdown to `api/lifecycle.py`. Document schemas live in `models/`. Salesforce translation lives in `adapters/`. The adapter and renderer share the versioned product rules in `config/kfs_product.json`; language-specific mappings provide the PDF coordinates and labels. Review printed template wording whenever changing the product terms. Reissue calibration receipts for changed language mappings when approvals are enabled. PDF rendering, template selection, audit storage, and health checks live in `services/`. The Docker image packages both the language-specific field maps in `config/` and the PDFs in `templates/`.

## Configuration

- Set APP_ENV to production. Supply a printable PDF_API_KEY. Production requires auditing. Development can run with auditing disabled. For production set PDF_AUDIT_ENABLED=1 and supply an independent PDF_AUDIT_HMAC_KEY of at least 32 UTF-8 bytes. PDF_AUDIT_KEY_ID defaults to v1. Rotate the key and its ID together and retain previous verification keys securely.
- With auditing enabled, supply PDF_AUDIT_DB_URL for PostgreSQL across replicas. Alternatively, supply PDF_AUDIT_DB as a path on a persistent single-host volume writable by the service UID. PostgreSQL takes precedence when both are set. PDF_AUDIT_RETENTION_DAYS defaults to 90. Workers apply retention at startup.
- PDF_SERVICE_RELEASE identifies the deployment. RENDER_GIT_COMMIT supplies a fallback. MAX_REQUEST_BYTES, MAX_PDF_BYTES, MAX_DATA_KEYS and MAX_KFS_ROWS limit the accepted work. GENERATION_TIMEOUT_SECONDS defaults to 30.
- WEB_CONCURRENCY defaults to one process. MAX_REQUESTS defaults to 500 and MAX_REQUESTS_JITTER to 50. GRACEFUL_SHUTDOWN_SECONDS defaults to 45. The launcher accepts HOST and PORT. The full example is in .env.example.
- REQUIRE_TEMPLATE_APPROVAL defaults to 0. Packaged PDF and mapping checks still run. If a receipt exists, its reviewer, hashes and expiry must validate. Set REQUIRE_TEMPLATE_APPROVAL=1 to require a receipt for every served edition. ALLOW_UNAUTHENTICATED_DEV=1 enables local unauthenticated testing. Production always requires authentication and verification.

## Template release

Place the reviewed receipt beside the matching *_fields.json using the same stem and the suffix *_approval.json. Include the reviewer's name in reviewer, the SHA-256 hashes of the exact source PDF and mapping bytes in template_sha256 and mapping_sha256, and an ISO 8601 timestamp with an explicit timezone in expires_at. Ship the PDF, map and receipt as an immutable release. Restart workers when replacing them. Workers recheck expiry at every resolution. Renew approvals before expiry.

Public GET /health returns UP or DOWN with reason codes and uses HTTP 503 when DOWN. GET /ready requires X-API-Key and includes the release identifier, audit-enabled flag, and both application variants. Verify a generation using its X-Trace-Id in the target PostgreSQL database. For a remote database with measured network latency above the default 350 ms readiness probe deadline, tune PDF_AUDIT_PROBE_TIMEOUT_MS for that environment. Required coverage is ten regional KFS editions and ten regional editions of each application variant. English application generation also works if its original resources and approval are installed. Each worker measures its own store and resources. A server-side render failure marks that worker unhealthy for 60 seconds. Health reads use the cached probe results.

## Audit verification

With PDF_AUDIT_ENABLED=1, both endpoints commit a row in pdf_audit before returning a document. Look up trace_id using the X-Trace-Id response header. To verify a row, remove event_hmac from its JSON object, serialize the remainder with sorted keys, UTF-8, compact separators and ensure_ascii=False, and calculate HMAC-SHA256 with the indicated key. Compare the lowercase hex digest in constant time. Request correlation uses the same algorithm over a JSON object containing requestId. Supply opaque request identifiers. Error outcomes retain their original HTTP error if writing the error audit also fails. The service logs the failure with its trace ID.

## Capacity

On a Linux staging host, run the load client from the checkout against an isolated Gunicorn server with the same API key in its environment. It alternates two synthetic photo attachments with a 120-instalment KFS, measures successful PDFs separately from total responses, and samples each local worker's resident memory every 50 ms.

```sh
python scripts/load.py --url http://127.0.0.1:8000 --master-pid "$GUNICORN_PID" --clients 1 --requests 40
python scripts/load.py --url http://127.0.0.1:8000 --master-pid "$GUNICORN_PID" --clients 4 --requests 100
```

Start with one worker. Measure accepted PDFs per second and resident memory at the target document mix, then increase WEB_CONCURRENCY while CPU and memory permit. Reserve capacity for the master, OS and overlapping workers during restarts. Divide target peak successful requests per second by measured sustainable throughput per replica and round up. Exercise bursts and worker loss with the intended replica count. Salesforce should honor Retry-After and use a bounded retry policy.

## Health under load

Workers refresh readiness every `HEALTH_REFRESH_SECONDS` (default 5, supported range 0.1–60). File changes trigger verification on the next refresh. A replacement request also checks the selected resources before rendering. Approval expiry uses UTC. Cache age, render-failure recovery and repeated logging use elapsed time. An overdue cache or stopped refresher returns HTTP 503 with `HEALTH_STATE_STALE`. A failed store probe can recover while the worker remains online.

For sustained probing during native PDF rendering, set `HEALTH_PORT` to a free port distinct from `PORT`. Gunicorn starts a separate Linux process that serves public `GET /health` on that port. It combines worker state and checks each worker's heartbeat. A missing worker or stale heartbeat makes this endpoint DOWN. Docker uses port 8001 for its container health check. Direct high-rate probes to this listener or route the external health path to it. The generation port continues to serve per-worker health and authenticated `/ready`. A deployment that checks only the generation port can see latency from long native render calls.

Run the local reliability matrix from the service directory with `python scripts/health_stress.py`. It uses Linux process signals, an unprivileged private mount namespace for a 1 MiB tmpfs, PostgreSQL server binaries, Go, pytest and the service dependencies. `--output DIRECTORY` retains raw probes, process logs, measurements and JUnit results. The runner reports the timed checks separately from any previous-state responses observed immediately after a mutation. A previous-state observation fails the immediate-truth gate.
