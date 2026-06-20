# Project Aletheia — Dynamic Context-Window Compression Engine

A working prototype of the architecture described in the brief:

```
Client
  │  POST /ingest {session_id, role, text}
  ▼
Go Gateway  (8080)
  │  appends to active window in Redis, checks byte threshold every ingest
  │
  ├─ under threshold ─────────────────────────► responds immediately
  │
  └─ over threshold:
        evicts oldest blocks (LPOP) from Redis
              │
              ▼
        POST /compress  ──────────►  Python/SpaCy Pipeline (5001)
                                         │
                                         ├─ NER + dependency-parse
                                         │  extraction (no LLM calls)
                                         │
                                         ├─ LPUSH dense summary back onto
                                         │  the Redis active window
                                         │
                                         └─ archive raw blocks + summary
                                            + run metadata to Postgres
                                                   │
                                                   ▼
                                          (permanent audit trail)
```

## Repo layout

```
aletheia/
├── docker-compose.yml
├── gateway/              # Go ingestion gateway
│   ├── main.go           # HTTP server, threshold check, orchestration
│   ├── window.go         # Redis-backed active window (LIST of JSON blocks)
│   ├── eviction.go       # eviction-count selection logic
│   ├── compressor_client.go
│   ├── eviction_test.go  # unit tests (passing)
│   └── Dockerfile
├── pipeline/             # Python/SpaCy compression service
│   ├── extraction.py     # NER + dependency-parsing core (no LLM)
│   ├── app.py            # Flask wrapper: Redis write + Postgres archive
│   ├── test_extraction.py
│   ├── stub_compressor.py # test double, not part of the real system
│   └── Dockerfile
└── postgres/
    └── init.sql           # schema: sessions, archived_blocks, compression_runs
```

## Running it

```bash
cd aletheia
docker compose up --build
```

This starts, in order (via healthchecks): Redis → Postgres → the SpaCy
pipeline service → the Go gateway. First boot will take a minute longer
than usual because the pipeline image downloads the `en_core_web_sm`
SpaCy model during build.

### Try it

```bash
# Send a few turns into a session
curl -X POST http://localhost:8080/ingest \
  -H 'Content-Type: application/json' \
  -d '{"session_id":"abc","role":"user","text":"Maria proposed switching to GraphQL for the mobile client."}'

# Inspect the live window
curl "http://localhost:8080/window?session_id=abc"
```

Each `/ingest` response tells you the current window size and whether
compression fired on that call:

```json
{
  "session_id": "abc",
  "window_bytes_after_ingest": 2150,
  "threshold_bytes": 4000,
  "compression_fired": true,
  "blocks_evicted": 6,
  "compression_run_id": "f2c1...e9"
}
```

### Configuration

| Variable                   | Default            | Where         |
|----------------------------|---------------------|---------------|
| `ALETHEIA_BYTE_THRESHOLD`  | `4000`              | gateway       |
| `REDIS_ADDR`                | `redis:6379`        | gateway       |
| `COMPRESSOR_URL`            | `http://pipeline:5001` | gateway   |
| `REDIS_URL`                 | `redis://redis:6379/0` | pipeline  |
| `DATABASE_URL`              | postgres dsn        | pipeline      |
| `SPACY_MODEL`               | `en_core_web_sm`    | pipeline      |

The gateway evicts down to **50% of the threshold** on each trigger
(`targetRatio` in `eviction.go`), not just one block at a time — this
avoids re-triggering compression on every single subsequent message.

## How compression works (no LLM calls)

`pipeline/extraction.py` is the entire "intelligence" layer, and it is
pure SpaCy:

- **Entities**: `doc.ents` (NER), grouped by label, deduplicated, ranked
  by frequency.
- **Action states**: walks the dependency tree per sentence, pulling
  subject → verb → object triples off `nsubj`/`dobj` (and similar) arcs,
  with negation (`neg`) and modal (`aux`, e.g. "will", "should") detection
  layered on. This is the rule-based stand-in for "what was decided/what
  happened."
- **Key sentences**: a simple extractive salience score — entity density
  + decision-verb presence + conciseness — no embeddings, no LLM.

These three outputs are rendered into one terse summary string and
`LPUSH`ed back onto the session's Redis window, while the raw evicted
blocks and the summary are both durably written to Postgres
(`archived_blocks`, `compression_runs`) for audit purposes.

## Honest test-coverage notes

I want to be precise about what's actually been verified versus what's
implemented but unverified, since I ran into a real sandbox limitation
while building this:

**Verified by running real code in this environment:**
- The Go gateway compiles clean (`go build`, `go vet` both clean).
- `eviction.go`'s eviction-count logic has unit tests that pass — these
  caught and fixed a real bug (single-block windows were being
  force-evicted, which violated the gateway's own "always keep ≥1 block"
  invariant).
- Full integration test of gateway ↔ real Redis ↔ a stub compressor:
  ingested messages, watched the byte counter climb, watched eviction
  fire automatically at threshold, confirmed the gateway calls
  `POST /compress` with the correct payload and handles the response.

**Implemented, logically reviewed, but *not* executed here:**
- `pipeline/extraction.py` and the real `pipeline/app.py` (the actual
  SpaCy NER/dependency-parsing logic, and its Redis-prepend +
  Postgres-archive write path). This sandbox's network allowlist blocks
  `release-assets.githubusercontent.com`, which is where spaCy's
  `en_core_web_sm` model wheel is actually hosted (PyPI only lists a
  placeholder with no files). I traced the dependency-parsing logic by
  hand against spaCy's documented grammar and fixed two bugs I found
  that way (a dead truthy-check on subject-span extraction, and a
  modal-detection miss caused by spaCy's tokenization of contractions
  like "won't"), but **you should run `pytest pipeline/` yourself**
  after `docker compose build` (or a local venv) to get real
  confirmation — your environment won't have this network restriction.

If `pytest pipeline/test_extraction.py` fails on your machine, that's
useful signal and worth fixing before relying on this; please don't
assume it works just because it's well-reasoned.

## Schema (Postgres)

- `sessions` — one row per session_id.
- `archived_blocks` — every evicted raw block, forever (the audit trail).
- `compression_runs` — one row per compression event: bytes in/out,
  compression ratio, and the full summary JSON (entities, action states,
  key sentences) for traceability.

## Known simplifications / what I'd harden next

- No auth on either HTTP service — add a shared secret or mTLS between
  gateway ↔ pipeline before this touches anything real.
- No retry/backoff on the gateway→pipeline call; a failed compression
  call currently just logs and leaves the evicted blocks "in flight"
  (already popped from Redis, not yet archived). A production version
  should hold evicted blocks in a pending queue until the compressor
  ack's, or make eviction+compression transactional.
- `extract_action_states` is a simple SVO walker; it won't handle
  coordinated clauses ("approved X and rejected Y") or conditionals
  well. That's a reasonable v1 scope boundary for a rule-based, no-LLM
  system — diminishing returns without adding actual NLP complexity.
