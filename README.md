# NovaMart Analytics Co-Pilot v2

A completely rebuilt, SaaS-style AI Business Analytics Web App designed for **non-technical stakeholders and managers**. Ask business questions in plain English, get instant executive briefs, interactive charts, sortable formatted tables, CSV & Markdown exports, and full SQL audit transparency — with zero API quota crashes.

## What's New in v2

- **Brand-new SaaS Web UI** (Starlette ASGI backend + zero-build modern HTML/CSS/SVG frontend):
  - Clean **Light / Dark mode** toggle, responsive collapsible sidebar, smooth executive layout.
  - **KPI cards with inline SVG sparklines**, delta badges, and active scope pill.
  - **Interactive offline-ready SVG charts** (Bar / Line / Area switcher, metric selector, hover tooltips, PNG download) + **smart single-row KPI grid**.
  - **Sortable, searchable, formatted data table** (`R$`, `%`, integer commas) + 1-click **CSV** & **Markdown brief** downloads.
  - **Stale-filter warning banner** with 1-click re-run if you change State/Year after running a query.
  - **Non-technical sidebar** — developer telemetry (cooldowns, cache entries, SQL views) is neatly tucked inside an **Admin Status** modal.
- **Richer Database (5 Analytical Views + 12 Indexes + `ANALYZE`)**:
  - `vw_orders`, `vw_order_items`, `vw_customer_rfm`
  - **NEW:** `vw_payments` (credit card, boleto, voucher, debit card, installments)
  - **NEW:** `vw_sellers` (seller volume, revenue, on-time SLA, avg review score)
- **Hardened Free-Tier LLM Engine** (Gemini + OpenRouter):
  - Sequential fallback (no parallel burst crashes) + atomic thread-safe token bucket.
  - Strips Gemini `thought: True` parts; handles OpenRouter reasoning-only & HTTP-200 errors.
  - Accurate `Retry-After` (seconds & HTTP-date) and `x-ratelimit-reset` (s/ms) parsing; no false-positive daily lockouts.
  - Persistent disk cache (`.cache/llm_cache.sqlite`) including repaired SQL.
  - Engine-level SQLite `set_authorizer` allowing **read-only access to the 5 approved views only**.

## How to Run (Windows PowerShell)

Using the existing virtual environment from your v1 folder (zero extra installs needed!):

```powershell
cd "d:\Project Edited\novamart-copilot-v2"
& "d:\Project Edited\ecommerce-genai-copilot\venv\Scripts\python.exe" -m uvicorn backend.server:app --host 127.0.0.1 --port 8000
```

Then open **http://127.0.0.1:8000** in your browser!

### API Keys (optional — 12 curated questions work with zero API keys!)

The backend automatically checks in order:
1. Environment variables (`GEMINI_API_KEY`, `OPENROUTER_API_KEY`)
2. `.env` in `d:\Project Edited\novamart-copilot-v2\.env`
3. Your existing `d:\Project Edited\ecommerce-genai-copilot\.streamlit\secrets.toml`

### Rebuilding the Database

```powershell
& "d:\Project Edited\ecommerce-genai-copilot\venv\Scripts\python.exe" scripts/build_database.py
```

### Running Automated Tests

```powershell
& "d:\Project Edited\ecommerce-genai-copilot\venv\Scripts\python.exe" -m unittest discover -s tests -v
```
