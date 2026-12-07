<img src="frontend/public/favicon.svg" width="44" height="44" alt="AskKara logo" />

# AskKara

AskKara is a live web research agent powered by my own scraper ([YADA-Scraper-API](https://github.com/karnyadavdev/YADA-Scraper-API)). Instead of answering from stale search snippets or slow browser agents that open one page at a time, it bulk-scrapes full live pages in parallel over HTTP/TLS (including sites that block ChatGPT, Claude, Gemini, and Codex) and returns cited answers in a clean UI.

<p>
  <strong><a href="https://d24884eoij7cl7.cloudfront.net">Try AskKara live →</a></strong> &nbsp;·&nbsp;
  <a href="#why-i-built-this">Why I built this</a> &nbsp;·&nbsp;
  <a href="#how-it-works">How it works</a> &nbsp;·&nbsp;
  <a href="#under-the-hood">Under the hood</a> &nbsp;·&nbsp;
  <a href="#stack">Stack</a>
</p>

<p>
  <a href="https://github.com/karnyadavdev/askKara/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/karnyadavdev/askKara/ci.yml?branch=main&style=flat-square&label=CI" alt="CI" /></a>
</p>

<br>

<table>
  <tr>
    <td width="33%" valign="top">
      <img src="docs/screenshots/answer-table.png" width="100%" alt="Live pricing comparison table with numbered source citations" />
      <p align="center"><sub>Live pricing table with cited sources</sub></p>
    </td>
    <td width="33%" valign="top">
      <img src="docs/screenshots/answer-streaming.png" width="100%" alt="Live research progress and follow-up prompt" />
      <p align="center"><sub>Live research progress &amp; follow-ups</sub></p>
    </td>
    <td width="33%" valign="top">
      <img src="docs/screenshots/answer-guide.png" width="100%" alt="How AskKara compares to ChatGPT" />
      <p align="center"><sub>Full-page scraping vs. standard AI chat</sub></p>
    </td>
  </tr>
</table>

<br>

## Why I built this

I got tired of asking ChatGPT, Claude, Gemini, and Codex for live prices or real Reddit threads and getting stale search snippets, slow browser loops, or "I can't access this site" replies. To fix that, I built my own scraper (YADA) for fast parallel HTTP scraping without browser overhead, and wired a research agent around it that reads the actual live pages. It worked well enough that I built a proper UI and hosted it.

<br>

| | AskKara | ChatGPT / Claude / Gemini (incl. deep research modes) |
| :--- | :--- | :--- |
| **How it reads pages** | Bulk-scrapes full live pages in parallel over HTTP/TLS (no browsers; YADA's browser layers stay off) | Cached search snippets, or slow browser agents opening one tab at a time |
| **Exploration depth** | Fast parallel scraping lets the agent follow links recursively across multiple hops | Latency and bot walls force browser agents to stop after a few pages |
| **Bot-walled sites** | Reads live prices on Amazon & Flipkart, Reddit threads, X posts, LinkedIn, HN & YouTube comments | Usually blocked or falls back to secondhand summaries |
| **Grounding & math** | Search is only for URLs, never for answering; math on scraped numbers runs through a Python calculator | Often guesses math or cites unread snippets |

<br>

## How it works

1. **Unrestricted URL discovery:** The agent finds URLs through search (Google via Serper with DuckDuckGo fallback), by following links inside pages it already scraped, or from direct URLs (pasted by the user or inferred directly). Search snippets are never used as evidence.

2. **Parallel bulk scraping without browsers:** Scrapes batches of 2 to 10 full pages at once through YADA using only its HTTP/TLS layers. Because it doesn't launch browsers, it stays fast enough to explore leads recursively instead of stopping after a few links.

3. **Normal vs. Deep mode:** **Normal** mode skips page summarization so answers stay fast. **Deep** mode runs a parallel summarizer (up to 12 pages at once) to compress noise, fit far more sources into context, and gives the model a higher thinking budget. Any arithmetic on scraped numbers runs through a Python calculator tool.

4. **Transparent working steps & real citations:** Live working steps stream to the UI while research runs (searching, which pages fetched, and which sources were read), then collapse neatly once done. Citations are locked strictly to scraped URLs, so fake or unread sources can never be cited, and the final answer arrives cleanly as one piece.

<br>

## Under the hood

- **Accounts & history:** Built-in sign-up and login (JWT auth) with saved conversation history and user profiles. Guests can try Normal mode right away; Deep mode requires an account, with per-IP rate limits on both.
- **Hosting:** Deployed on AWS EC2 (nginx + systemd + FastAPI) behind CloudFront, using SQLite (async SQLAlchemy + Alembic) with nightly S3 backups.
- **Streaming & failover:** NDJSON streaming with 10s keep-alive pings to avoid CloudFront timeouts, multi-key Serper pool + DuckDuckGo search fallback, and a configurable multi-provider LLM client with retries and fallback.
- **CI/CD:** GitHub Actions runs tests and linting on every push and auto-deploys `main` to EC2 and CloudFront.

<br>

## Stack

Python, FastAPI, SQLAlchemy, Alembic, SQLite · React, TypeScript, Redux Toolkit, Vite · [YADA-Scraper-API](https://github.com/karnyadavdev/YADA-Scraper-API) · AWS EC2, nginx, CloudFront, S3

<br>

<details>
<summary><strong>Run locally</strong></summary>
<br>

Clone the repo, copy `.env.example` to `.env`, and add your API keys and local YADA path.

```bash
# Backend (port 4177)
pip install -r requirements.txt
pip install -e ../YADA-Scraper-API
python backend.py

# Frontend (port 5173)
cd frontend && npm ci && npm run dev
```

</details>
