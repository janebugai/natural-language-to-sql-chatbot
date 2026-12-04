# Natural Language to SQL Chatbot

AI-powered analytics assistant that lets business users query relational
data in plain English. It dynamically inspects the database schema,
generates and validates read-only SQL, executes the query, and returns an
interpretable answer with key metrics, visualizations, source data, and the
generated SQL.

<p align="center">
  <img src="nl-to-sql-chatbot-demo.gif" alt="Demo">
</p>

It exists to cut the volume of routine data requests to the analytics team
and give stakeholders faster self-serve reporting. It only runs read-only
`SELECT` queries and caps rows returned. Available as a web app and a JSON
API, it currently runs on a demo database.

## How it works

A question travels through five steps before an answer comes back:

```mermaid
flowchart TD
    Q(["Question in plain English"]) --> S["Read the database schema"]
    S --> G["LLM writes a SQL query"]
    G --> V{"Read-only SELECT?"}
    V -- no --> X["Rejected"]
    V -- yes --> R["Run the query, row-capped"]
    R --> A(["Answer: summary, number, chart, table"])
```

1. **Read the schema** — list the tables, columns, and relationships so the
   model knows what it can query.
2. **Write the SQL** — the LLM turns the question plus schema into a single
   `SELECT`.
3. **Safety check** — reject anything that isn't a read-only `SELECT` (no
   `INSERT`/`UPDATE`/`DELETE`/`DROP`, no stacked statements).
4. **Run it** — execute against the database with a short timeout and a row
   cap.
5. **Answer** — return the rows, a written summary, the headline figure, and
   a chart; the generated SQL is always included.

The sections below break down the same flow at the code level.

### Component overview

| Layer | File | Responsibility |
|-------|------|----------------|
| HTTP API | `app/main.py` | FastAPI routes (`/`, `/ask`, `/schema`, `/health`), request/response models, error mapping, browser-origin checks |
| LLM | `app/llm.py` | `generate_sql()` and `summarize_results()`; model IDs from `SQL_MODEL` / `SUMMARY_MODEL`; prompt rules; response cleanup |
| Data | `app/db.py`, `app/query_worker.py` | schema introspection and isolated, allowlisted DuckDB query execution |
| Data build | `dbt/`, `scripts/generate_seed_data.py` | dbt project that builds the demo dataset (`demo.duckdb`): seed CSVs -> typed staging models -> mart tables with real PK/FK constraints and a few computed columns (margin, lifetime revenue, delivery time) |
| Schema RAG | `app/rag/` | retrieves a relevant slice of the schema per question instead of sending the whole thing — see [Schema-aware RAG](#schema-aware-rag) below |
| Frontend | `app/static/index.html` | single-file UI: chat history, schema view, and rendering of summary / callout / chart / table |

### Request lifecycle (`POST /ask`)

1. **Get schema context** — when `RAG_ENABLED` (default: on), retrieve the
   relevant tables for the question (semantic + keyword ranking, then
   foreign-key graph expansion) and render just those into a compact
   schema context. Falls back to the full schema — the original,
   always-on behavior — if RAG is disabled, retrieval's confidence is too
   low, or anything in the RAG layer errors; see [Schema-aware RAG](#schema-aware-rag).
2. **Generate** — send that schema context + question to the LLM at
   `temperature=0`; the system prompt constrains it to a single
   schema-bound `SELECT`, forbids inventing tables/columns, and requires
   case-insensitive text comparisons. The raw reply is stripped of
   markdown fences and any surrounding prose.
3. **Validate** — the query worker parses the SQL and accepts a single
   reporting query using approved tables and functions. Rejection returns
   HTTP 400.
4. **Run** — the worker opens DuckDB read-only with external access and
   extension autoloading disabled. It returns at most 200 rows. The app
   terminates the worker if it exceeds the five-second deadline.
5. **Summarize** — if `include_summary` is true (default), a second LLM call
   turns the rows into 1–2 sentences. This step is best-effort: any failure
   leaves `summary` null rather than failing the request.
6. **Respond** — return `question`, `sql`, `rows`, `row_count`, `summary`,
   and (only when `RAG_DEBUG` is on) `rag_debug` with the retrieval
   diagnostics. The web UI derives the headline figure, the
   descending-sorted bar chart, and the results table from this payload
   on the client.

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Add your OpenAI API key

```bash
cp .env.example .env
```

Then edit `.env` and set `OPENAI_API_KEY=sk-...` (get a key at
https://platform.openai.com/api-keys). The app loads `.env` automatically on
startup via `python-dotenv`; a plain `export OPENAI_API_KEY=...` works too.

Optional: set `SQL_MODEL` / `SUMMARY_MODEL` in `.env` to use a different model
(default `gpt-4o-mini`).

### 3. Build the demo database

Generate the synthetic dataset locally from the repository root:

```bash
python scripts/generate_seed_data.py
dbt seed --project-dir dbt --profiles-dir dbt
dbt run  --project-dir dbt --profiles-dir dbt
```

This builds `demo.duckdb`: an eight-table online-store schema (`categories`,
`customers`, `products`, `orders`, `order_items`, `reviews`, `shipments`,
`returns`) with ~300 customers and ~3,500 orders, plus a few dbt-computed
columns (product margin, customer lifetime revenue, shipment delivery time).
Dates are anchored to the day the seed files were generated. The generator
uses a fixed random seed.
`dbt test --project-dir dbt --profiles-dir dbt`
runs the schema's data-quality tests (uniqueness, not-null, FK relationships).

### 4. Run

```bash
uvicorn app.main:app --reload
```

- **Web UI:** http://localhost:8000/
- **Interactive API docs:** http://localhost:8000/docs

## Web UI

A two-pane workspace: the conversation on the left, the answer on the right.
Each answer shows the model's summary, a large headline figure, a sorted bar
chart, the full result table, and the generated SQL (collapsed). A
**Result / Data model** toggle lets you view the database schema at any time
without losing your place.

## API

| Method | Path      | Purpose                                  |
|--------|-----------|------------------------------------------|
| GET    | `/`       | Web UI                                   |
| GET    | `/docs`   | Swagger UI                               |
| GET    | `/schema` | Current database schema (text)           |
| GET    | `/health` | Liveness check                           |
| POST   | `/ask`    | Natural-language question -> SQL + rows  |

```bash
curl -X POST http://localhost:8000/ask \
  -H "Content-Type: application/json" \
  -d '{"question": "Which 5 customers spent the most money on completed orders?"}'
```

```json
{
  "question": "Which 5 customers spent the most money on completed orders?",
  "sql": "SELECT ...",
  "rows": [...],
  "row_count": 5,
  "summary": "..."
}
```

The bundled UI calls the API on the same origin. The API sends no CORS
allow-origin header, and `POST /ask` rejects cross-origin browser requests
before spending any rate-limit or model budget. Direct API clients such as
curl can still call `/ask`.

`POST /ask` accepts questions from 1 to 2,000 characters. Valid requests
share a budget of 10 per client IP and 60 total per fixed minute. Over-budget
requests return HTTP 429 with a `Retry-After` header before any model call.
The local SQLite budget is shared across workers on the same service instance.
For multiple instances, use a shared gateway limit. Behind a reverse proxy,
configure the ASGI server to trust forwarding headers only from that proxy.

Set `"include_summary": false` in the request to skip the summary call (roughly
halves the OpenAI cost per request).

## Deploy to Render

The repo includes [`render.yaml`](render.yaml), a Blueprint that provisions a
free web service.

1. Push to GitHub.
2. In Render: **New +** -> **Blueprint** -> select this repo -> **Apply**.
   (Use Blueprint, not "Web Service" — a manually created service ignores
   `render.yaml` and you'd have to set the build/start commands by hand.)
3. When prompted, set `OPENAI_API_KEY` (it is `sync: false`, so Render never
   reads it from the repo).

What the Blueprint runs:

| Step  | Command |
|-------|---------|
| Build | `pip install -r requirements.txt && python scripts/generate_seed_data.py && dbt seed --project-dir dbt --profiles-dir dbt && dbt run --project-dir dbt --profiles-dir dbt` |
| Start | `gunicorn app.main:app -k uvicorn.workers.UvicornWorker -w 2 -b 0.0.0.0:$PORT --timeout 120` |

Notes:

- **Python version.** `.python-version` pins CPython 3.11.9. Render otherwise
  defaults to its newest interpreter, which may not have prebuilt wheels for
  the pinned dependencies (pip then tries to compile them and fails in the
  build sandbox).
- **gunicorn + uvicorn worker.** Render (Linux) runs gunicorn as the process
  manager with a uvicorn ASGI worker. gunicorn does **not** run on Windows, so
  keep using `uvicorn app.main:app --reload` for local development.
- `$PORT` is injected by Render; bind to it, not a fixed port.
- `--timeout 120` gives the OpenAI round-trip room before a worker is killed.
- `demo.duckdb` is rebuilt on every deploy (Render's disk is ephemeral).
  That's fine — the app only opens it read-only. To ship your own data
  instead, replace the dbt project's seeds/models with your own and point
  `app/db.py` at wherever the resulting file (or a managed database) lives.
- `dbt-core`/`dbt-duckdb` in `requirements.txt` are only needed for the
  build step — the running app itself only imports the lightweight
  `duckdb` client, not dbt.
- Prefer plain uvicorn? Swap the start command for
  `uvicorn app.main:app --host 0.0.0.0 --port $PORT` and drop `gunicorn` from
  `requirements.txt`.

## Swapping in your own database

`app/db.py` is written for DuckDB, but the pattern generalizes — and
`app/rag/catalog/physical_schema.py` already formalizes it as a
`SchemaLoader` interface with two implementations (DuckDB, and a legacy
SQLite one) that the rest of the RAG layer doesn't care about the
difference between:

- **Postgres**: use `psycopg2` / `asyncpg` for the connection; introspect via
  `information_schema.columns` and `information_schema.table_constraints`
  instead of `duckdb_columns()` / `duckdb_constraints()`.
- **MySQL**: similar — `information_schema` again, with `pymysql` or
  `mysql-connector-python`.

Update the query worker's dialect, approved sources and functions, and
connection security settings for the new backend.

## Schema-aware RAG

Instead of always sending the entire schema to the SQL-generation LLM,
`app/rag/` retrieves just the tables relevant to each question:

```
question -> hybrid retrieval (semantic + keyword) + value-aware matching
-> foreign-key graph expansion (adds join-path tables retrieval missed)
-> compact context -> LLM
```

- **Business metadata** (`app/metadata/<domain>.yaml`) enriches the
  physically-discovered schema with descriptions, synonyms, and metric
  definitions — human-editable, never duplicating what the database
  already knows (column types, foreign keys).
- **Retrieval** blends semantic similarity (OpenAI embeddings, cached and
  reused across requests) with keyword/business-term matching
  (`RAG_SEMANTIC_WEIGHT` / `RAG_KEYWORD_WEIGHT`, default 0.7/0.3).
- **Value-aware matching** (`app/rag/retrieval/value_index.py`) catches
  what schema-level retrieval structurally can't: a question mentioning a
  specific record (a customer's name, a product name, a status like
  "cancelled") force-includes that table, since a proper noun or literal
  value matches nothing in the schema/business-term vocabulary no matter
  how retrieval is tuned. Built fresh from the live database each time the
  app starts (not cached — it depends on actual data, not just schema).
- **Graph expansion** adds bridge tables via the shortest real
  foreign-key path when retrieval picks tables that aren't directly
  joinable — see `app/rag/retrieval/schema_graph.py`.
- **Fallback**: if RAG is disabled, retrieval's confidence is too low
  (`RAG_MIN_SCORE`) with no value match to override it, or anything in the
  RAG layer errors, the request transparently falls back to the original
  full-schema behavior — RAG is an additional context-selection layer,
  never a replacement for the safety/validation layer.

Key settings (all in `app/rag/config.py`, env-overridable):

| Variable | Default | Meaning |
|---|---|---|
| `RAG_ENABLED` | `true` | Master switch; `false` restores the pre-RAG full-schema behavior |
| `RAG_TOP_K` | `4` | Tables selected by retrieval, before graph expansion |
| `RAG_MIN_SCORE` | `0.10` | Below this, fall back to the full schema |
| `RAG_MAX_CONTEXT_TABLES` | `6` | Hard cap after graph expansion |
| `RAG_DEBUG` | `false` | Adds a `rag_debug` field to `/ask` with per-table scores, graph-added tables, and fallback reason |
| `EMBEDDING_MODEL` | `text-embedding-3-small` | Used for both schema documents and questions |

### Adding a new schema/domain

1. Add the database (a new backend, a new set of tables — however it gets built).
2. Register it in `app/metadata/schemas.yaml`:
   ```yaml
   schemas:
     finance:
       description: Finance domain.
       backend: duckdb           # or sqlite
       database_path: finance.duckdb
       database_schema: main
       metadata_file: metadata/finance.yaml
   ```
3. Create its business metadata file — copy `app/metadata/_template.yaml` to
   `app/metadata/finance.yaml` and fill in descriptions/business terms.
   Table/column *physical* facts (types, PKs, FKs) never go here — they're
   discovered automatically.
4. Run:
   ```bash
   python -m app.rag.refresh --schema finance
   ```
5. Point `app/main.py`'s `RAG_DOMAIN` at it (domain selection is hardcoded
   to one domain for now — see `app/rag/pipeline.py`), and run the test
   suite / an eval pass against it.

No retrieval code (`app/rag/retrieval/`) needs to change for any of this.

### Updating business metadata

1. Edit the domain's YAML file (e.g. `app/metadata/ecommerce.yaml`) —
   change a description, add a synonym, add/adjust a metric definition.
2. Run:
   ```bash
   python -m app.rag.refresh --schema ecommerce
   ```
3. Only the tables whose *rendered document* actually changed get
   re-embedded (content-hash based) — editing one table's description
   doesn't cost an API call for the other seven.

`--all` refreshes every registered domain instead of just one.

## Tests

```bash
pip install -r requirements.txt
pytest
```

No live OpenAI credentials are required — question/document embeddings in
tests use a deterministic fake provider (`FakeEmbeddingProvider` in
`tests/conftest.py`), and every LLM chat call is mocked. Tests that need
the real ecommerce database (`demo.duckdb`) skip cleanly with a clear
message if it hasn't been built yet, rather than failing confusingly —
see [Build the demo database](#3-build-the-demo-database).

## Evaluation

`eval/` measures the RAG pipeline against the pre-RAG full-schema baseline
on 30 real questions, using real OpenAI calls and the real database — not
a synthetic benchmark. See **[eval/README.md](eval/README.md)** for the
actual methodology and results, including what didn't come out well (RAG's
context is larger than the baseline's on this small schema; precision is
moderate despite perfect recall). Re-run it yourself:

```bash
python -m eval.evaluator   # writes eval/results.json
python -m eval.metrics      # prints the report
```

## Safety notes

This is a starting point, not a production-hardened system. Before pointing it
at a real database, also consider:

- **OS sandbox**: run the query worker in a sandbox with access to only the
  runtime and reporting database and with outbound networking disabled. The
  subprocess uses the app's OS identity, with filesystem and network access
  restricted at the DuckDB layer.
- **Row-level security / column masking** if some data shouldn't be queryable
  by all users.
- **Query cost limits**: a syntactically safe `SELECT` can still be a full
  table scan. Consider `EXPLAIN`-ing first or setting a statement timeout.
- **Rate limiting** on the `/ask` endpoint.
- **Logging generated SQL** for auditing.

## Model quality tips

- Keep the schema description concise and accurate — avoid dumping unrelated
  tables into the prompt.
- If generated SQL is subtly wrong (wrong join, wrong aggregation), add a few
  example question -> SQL pairs to the system prompt (few-shot).
- This already retrieves only the relevant tables per question rather than
  sending the whole schema every time (see [Schema-aware RAG](#schema-aware-rag)) —
  on a much larger schema than this demo's 8 tables, that's where the real
  prompt-size win shows up.
- `gpt-4o-mini` is a solid default; upgrade to `gpt-4o` for complex multi-join
  queries if you see accuracy issues.

## Cost note

Every `/ask` call makes 2–3 OpenAI API calls: one embedding call to
retrieve relevant schema (skipped when `RAG_ENABLED=false`), SQL
generation, and an optional summary call. Track usage on the OpenAI
dashboard.
