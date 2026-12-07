# AskKara

[![CI](https://github.com/karnyadavdev/askKara/actions/workflows/ci.yml/badge.svg)](https://github.com/karnyadavdev/askKara/actions/workflows/ci.yml)

AskKara is a research assistant that answers questions with live web sources. A React UI renders answers from a FastAPI backend, which discovers sources, scrapes pages through the [YADA scraper](https://github.com/karnyadavdev/YADA-Scraper-API), and cites every claim back to a URL.

**Live demo:** https://d24884eoij7cl7.cloudfront.net

<p align="center">
  <img src="docs/screenshots/answer-table.png" width="32%" alt="Answer with a pricing table and sources">
  <img src="docs/screenshots/answer-streaming.png" width="32%" alt="Research streaming with a followup box">
  <img src="docs/screenshots/answer-guide.png" width="32%" alt="How AskKara compares to ChatGPT">
</p>

## What it does

- Accepts natural-language questions and direct URLs.
- Discovers sources through a pluggable search provider chain: `ddgs` (keyless DuckDuckGo, the code default), `tavily`, `serper` (real Google results), `brave`. Set `KARA_SEARCH_PROVIDER` to a comma-separated chain; the first provider that returns results wins and failures fall through to the next. Production runs `serper,ddgs`, so search keeps working when the Serper credits run out. Multiple Serper keys can be listed in `SERPER_API_KEYS`: keys are tried in order, an exhausted key is skipped entirely until its `/account` balance shows quota again (checked lazily, only when a search needs it), and a recovered key becomes primary again automatically.
- Supports an optional freshness window that *restricts* results to a time range (ddgs `timelimit`, serper `tbs=qdr:`, brave `freshness`). The model chooses it per search call; there is no request field for it.
- Scrapes pages through YADA's HTTP layers only (`allow_browser=False`): fast, no browser launch per source.
- Runs a research loop in the background while stage/step narration streams to the UI, with per-source citations.
- Two modes: **normal** (fast) and **deep** (multi-step research, digest per page, higher reasoning effort).
- Optional JWT accounts. Guests can ask by default; set `KARA_AUTH_REQUIRED=1` to require sign-in. Deep research always requires an account, even with auth off.
- Rate limits: 15 asks per 300s normal, 3 per 300s deep, per client IP.

## Architecture

Why it's built this way: [ADR records](docs/adr/) on SQLite vs Postgres and the single-box deploy. Scaling plans: [docs/scaling.md](docs/scaling.md).

### Streaming protocol

The backend streams **NDJSON** (`application/x-ndjson`): one JSON object per line, newline-delimited. It is not Server-Sent Events — there is no `data:` prefix and no `EventSource`. The frontend reads the body with `fetch` + `ReadableStream` and splits on `\n` (`frontend/src/features/askStream.ts`, `parseEvents.ts`).

Seven event types:

| event | meaning |
| --- | --- |
| `conversation` | conversation id, emitted first |
| `stage` | research phase label |
| `step` | narration of a completed step |
| `ping` | keep-alive during long model silence |
| `sources` | source list, just before `done` |
| `done` | final answer plus sources |
| `error` | failure, with `message` and `retryable` |

There is deliberately no `stream_reset` event: the answer is never wiped mid-stream. Stage labels collapse into an archived disclosure in the UI, and the answer types in with a 2 to 12 ms per-character clamp.

**The answer is not streamed incrementally.** Only stage/step narration streams; the full answer arrives atomically in `done` and is then typed out client-side. (An older `token` event was removed in `bfec995`; tests assert its absence.)

The `ping` event matters in production: CloudFront's origin response timeout is an inter-packet timer, so a ping every 10 seconds keeps the connection alive even when the model thinks for minutes.

## Setup

Backend (Python 3.12; CI pins 3.12):

```bash
pip install -r requirements.txt
pip install pytest-cov ruff        # not in requirements.txt; CI installs these
```

YADA, which does the scraping, must be reachable in one of two ways:

```bash
pip install -e ../YADA-Scraper-API   # then set YADA_ROOT to that directory
```

```bash
# or skip the install and run YADA as a separate server
# YADA_MODE=http  and  YADA_API_URL=http://127.0.0.1:8000
```

Then:

```bash
cp .env.example .env
```

Two settings are easy to miss and both break things when absent:

- **`YADA_ROOT`** must point at an existing YADA checkout. The code bails out before importing if it is unset or invalid, and every scrape then fails with `YADA import unavailable: YADA_ROOT not found`. `.env.example` ships it empty.
- **`KARA_LLM_CHAIN`** selects the provider chain. The code default is `groq`, so setting only `INFERX_API_KEY` is not enough — you also need `KARA_LLM_CHAIN=inferx`.

Every setting is documented in `.env.example` except `OPENROUTER_API_KEY`/`OPENROUTER_MODEL`, `MISTRAL_API_KEY`/`MISTRAL_MODEL`, `KARA_LLM_TIMEOUT`, `KARA_DEEP_BATCH_CAP`, `KARA_DEEP_RATE_HITS`, `KARA_NORMAL_REASONING_EFFORT`, `KARA_DEEP_REASONING_EFFORT`, `KARA_AVATAR_BUCKET` and `KARA_AVATAR_REGION`.

Frontend (Node 24):

```bash
cd frontend
npm ci
```

## Running locally

Backend (port 4177):

```bash
python backend.py
```

Frontend (port 5173, proxies `/api` to the backend):

```bash
cd frontend
npm run dev
```

Open http://localhost:5173. Health check: http://127.0.0.1:4177/api/health

## Tests

```bash
python -m pytest tests -q --cov=kara   # 238 backend tests (needs pytest-cov)
cd frontend
npm run lint                           # oxlint
npm run test:coverage                  # 71 frontend tests (vitest)
npm run build                          # tsc + vite
ruff check --select F kara tests backend.py conftest.py alembic   # needs ruff
```

CI runs all of the above on every push to `main` and on pull requests, including coverage: backend must stay at or over 75%, frontend over 60% for statements and lines (branches and functions have no threshold).

## Deploy

**Pushes to `main` deploy automatically.** The `deploy` job in `ci.yml` (`needs: [backend, frontend]`) rsyncs the backend to EC2, runs `alembic upgrade head`, restarts `askkara.service`, ships the freshly built `frontend/dist` to the nginx webroot, verifies the live URL, and invalidates CloudFront distribution `E3FSEIVAQ7H3YG`.

Manual playbooks for when CI is unavailable are in the project HANDOFF (section 8.3/8.4). Note that this deploy job restarts only `askkara`; it does not restart `yada`, so YADA file changes need a separate manual deploy.

## YADA Standalone API

AskKara can import YADA in-process (the default, `YADA_MODE=import`), call a standalone YADA server over HTTP (`YADA_MODE=http`), or run with scraping off (`YADA_MODE=off`) for tests. The standalone server is only needed in `http` mode.

To run YADA separately (full strategy ladder including browser layers):

```bash
cd ../YADA-Scraper-API
python yada_scraper.py
```

YADA then runs at http://127.0.0.1:8000. If you use `YADA_MODE=http`, make sure `YADA_API_URL` matches the port you actually started it on.

Because askKara imports YADA's code into its own process, changing YADA files requires restarting both services: `sudo systemctl restart yada askkara`.

## Tech stack

- **Backend:** Python 3.12, FastAPI, SQLAlchemy (async), Alembic, httpx
- **Frontend:** React 19, Redux Toolkit, Vite 8, TypeScript 6, vitest, oxlint
- **Scraping:** YADA (curl_cffi TLS impersonation, Playwright fallback, strategy ladder). `curl_cffi` and `playwright` are YADA's dependencies and arrive via `pip install -e ../YADA-Scraper-API`, not from askKara's own `requirements.txt`.
- **LLM:** a comma-separated failover chain (`KARA_LLM_CHAIN`), first healthy provider wins and retriable failures (429/5xx/network) fall through to the next. Six providers are wired: groq, openai, openrouter, mistral, nim, inferx — an arbitrary OpenAI-compatible URL needs a code change. Selecting a provider also requires that provider's `*_API_KEY`. Production runs inferx.
- **Infra:** EC2 + nginx + systemd behind CloudFront
