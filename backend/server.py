"""
NovaMart Analytics Co-Pilot v2 — Starlette ASGI Backend & Static SPA Server.

Serves:
  GET  /                  -> Modern SaaS Web App (frontend/index.html)
  GET  /assets/*          -> CSS & JS modules (zero build step)
  GET  /api/health        -> Server & DB readiness
  GET  /api/meta          -> States, years, date bounds, views catalog, AI config state
  GET  /api/kpis          -> Headline KPIs + deltas + monthly sparkline points
  GET  /api/samples       -> Categorized stakeholder question library
  GET  /api/ai/status     -> Non-blocking AI provider status, cooldowns, cache stats
  POST /api/analyze       -> Run verified sample SQL or sequential AI SQL + brief
  POST /api/export/csv    -> RFC-4180 CSV download
"""
from __future__ import annotations

import csv
import io
import math
import os
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field, ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import llm_engine as engine
from .samples import SAMPLES, SAMPLES_BY_ID, SAMPLES_BY_Q, STARTER_PROMPTS, format_state, render_sample_sql

ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = ROOT / "frontend"

# Initialize API keys from env / .env / sibling secrets.toml on import.
engine.auto_configure()


# ----------------------------------------------------------------------------------------------
# Bounded in-memory LRU query cache (avoids unbounded RAM growth)
# ----------------------------------------------------------------------------------------------
class _QueryCache:
    def __init__(self, max_entries: int = 80, ttl_sec: float = 3600.0):
        self.max_entries = max_entries
        self.ttl_sec = ttl_sec
        self._data: OrderedDict[tuple[str, tuple], tuple[float, pd.DataFrame]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[str, tuple]) -> pd.DataFrame | None:
        with self._lock:
            entry = self._data.get(key)
            if not entry:
                return None
            ts, df = entry
            if time.monotonic() - ts > self.ttl_sec:
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return df

    def put(self, key: tuple[str, tuple], df: pd.DataFrame) -> None:
        with self._lock:
            self._data[key] = (time.monotonic(), df)
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)


_qcache = _QueryCache()


def cached_query(sql: str, params: tuple = ()) -> pd.DataFrame:
    key = (sql, params)
    hit = _qcache.get(key)
    if hit is not None:
        return hit
    df = engine.run_query(sql, params)
    _qcache.put(key, df)
    return df


# ----------------------------------------------------------------------------------------------
# Formatting & schema inference helpers
# ----------------------------------------------------------------------------------------------
_LABEL_MAP = {
    "customer_state": "State",
    "seller_state": "Seller State",
    "order_month": "Month",
    "order_date": "Date",
    "delivery_status": "Delivery Status",
    "order_frequency": "Order Frequency",
    "customer_segment": "Customer Segment",
    "complaint_category": "Complaint Category",
    "category": "Product Category",
    "payment_method": "Payment Method",
    "installment_band": "Installments",
    "seller": "Seller",
    "orders": "Orders",
    "total_orders": "Total Orders",
    "sellers": "Sellers",
    "customers": "Customers",
    "payments": "Payments",
    "low_star_orders": "Low-Star Orders",
    "revenue": "Revenue",
    "total_revenue": "Total Revenue",
    "product_revenue": "Product Revenue",
    "total_payment_value": "Payment Volume",
    "avg_payment_value": "Avg Payment",
    "revenue_at_risk": "Revenue at Risk",
    "avg_order_value": "Avg Order Value",
    "avg_item_price": "Avg Item Price",
    "avg_spend_per_customer": "Avg Spend / Customer",
    "monetary": "Total Spend",
    "gross_revenue": "Gross Revenue",
    "otd_pct": "On-Time %",
    "on_time_pct": "On-Time %",
    "avg_on_time_pct": "Avg On-Time %",
    "low_score_pct": "Low-Score %",
    "pct_of_customers": "Customer Share %",
    "freight_pct_of_price": "Shipping % of Price",
    "avg_delay_days": "Avg Delay (days)",
    "avg_review_score": "Avg Review",
    "avg_installments": "Avg Installments",
}

_MONEY_TOKENS = ("revenue", "payment_value", "monetary", "spend", "price", "freight_total", "aov", "order_value")
_PCT_TOKENS = ("pct", "percent", "rate", "share")
_TIME_TOKENS = ("date", "month", "year", "week")
_ID_TOKENS = ("_id", "uuid", "order_id", "customer_unique_id", "product_id", "review_id")


def humanize_col(col: str) -> str:
    return _LABEL_MAP.get(col, col.replace("_", " ").title())


def infer_col_type(col: str, series: pd.Series) -> str:
    low = col.lower()
    if any(t in low for t in _ID_TOKENS):
        return "id"
    if pd.api.types.is_numeric_dtype(series):
        if any(t in low for t in _PCT_TOKENS):
            return "pct"
        if any(t in low for t in _MONEY_TOKENS):
            return "money"
        if any(t in low for t in _TIME_TOKENS):
            vals = series.dropna()
            if not vals.empty and vals.between(1900, 2100).all():
                return "time"
        if pd.api.types.is_integer_dtype(series):
            return "int"
        return "float"
    if any(t in low for t in _TIME_TOKENS):
        return "time"
    return "text"


def _json_safe(v):
    if v is None:
        return None
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return None
        return round(v, 4)
    if hasattr(v, "item"):
        val = v.item()
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return None
        return val
    try:
        if pd.isna(v):
            return None
    except Exception:
        pass
    return v


def build_where(state: str | None, year: str | None) -> tuple[str, tuple]:
    clauses, params = [], []
    if state and state != "All States":
        if not re.fullmatch(r"[A-Z]{2}", state):
            raise ValueError("State must be a 2-letter uppercase code or 'All States'.")
        clauses.append("customer_state = ?")
        params.append(state)
    if year and year != "All Years":
        if not re.fullmatch(r"\d{4}", year):
            raise ValueError("Year must be a 4-digit year or 'All Years'.")
        clauses.append("STRFTIME('%Y', order_date) = ?")
        params.append(year)
    return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), tuple(params)


def human_scope(state: str | None, year: str | None) -> str:
    parts = []
    if state and state != "All States":
        parts.append(format_state(state))
    if year and year != "All Years":
        parts.append(year)
    return " • ".join(parts) if parts else "All states • All years"


def sql_filter_note(state: str | None, year: str | None) -> str:
    parts = []
    if state and state != "All States":
        parts.append(f"customer_state = '{state}'")
    if year and year != "All Years":
        parts.append(f"STRFTIME('%Y', order_date) = '{year}'")
    return ", ".join(parts)


# ----------------------------------------------------------------------------------------------
# Request schemas
# ----------------------------------------------------------------------------------------------
class AnalyzeRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)
    mode: Literal["sample", "custom"] = "sample"
    sample_id: str | None = None
    state: str = "All States"
    year: str = "All Years"
    use_ai_brief: bool = True
    regenerate: bool = False


class ExportCSVRequest(BaseModel):
    columns: list[str]
    rows: list[list]


# ----------------------------------------------------------------------------------------------
# Route handlers
# ----------------------------------------------------------------------------------------------
async def serve_index(request: Request) -> Response:
    return FileResponse(FRONTEND_DIR / "index.html")


async def api_health(request: Request) -> JSONResponse:
    db_exists = Path(engine.DB_PATH).exists()
    db_url_set = bool((os.environ.get("NOVAMART_DB_URL") or "").strip())
    return JSONResponse(
        {
            "ok": db_exists or db_url_set,
            "db_ready": db_exists,
            "db_url_configured": db_url_set,
            "db_path": Path(engine.DB_PATH).name,
            "ai_configured": engine.ai_configured(),
            "is_vercel": engine.IS_VERCEL,
            "views": sorted(engine.ALLOWED_VIEWS),
        }
    )


def _load_meta_sync() -> dict:
    engine.ensure_database()
    states_df = cached_query("SELECT DISTINCT customer_state FROM vw_orders ORDER BY 1")
    years_df = cached_query("SELECT DISTINCT STRFTIME('%Y', order_date) AS yr FROM vw_orders ORDER BY 1")
    bounds = cached_query(
        "SELECT MIN(order_date) AS min_dt, MAX(order_date) AS max_dt, "
        "SUM(CASE WHEN ai_complaint_tag IS NOT NULL THEN 1 ELSE 0 END) AS tagged_count "
        "FROM vw_orders"
    ).iloc[0]
    sellers_n = int(cached_query("SELECT COUNT(*) AS n FROM vw_sellers").iloc[0]["n"])
    states = [
        {"code": code, "label": format_state(code)}
        for code in states_df["customer_state"].tolist()
    ]
    return {
        "states": states,
        "years": [str(y) for y in years_df["yr"].tolist()],
        "min_date": str(bounds["min_dt"] or ""),
        "max_date": str(bounds["max_dt"] or ""),
        "tagged_reviews": int(bounds["tagged_count"] or 0),
        "total_sellers": sellers_n,
        "ai_configured": engine.ai_configured(),
        "key_source": engine.key_source(),
        "starter_prompts": STARTER_PROMPTS,
        "views": [
            {"name": "vw_orders", "desc": "1 row per delivered order (revenue, delivery SLA, reviews)"},
            {"name": "vw_order_items", "desc": "1 row per order line (category, seller state, shipping %)"},
            {"name": "vw_customer_rfm", "desc": "1 row per customer (all-time RFM segments)"},
            {"name": "vw_payments", "desc": "1 row per payment record (method & installments)"},
            {"name": "vw_sellers", "desc": "1 row per seller (all-time volume, SLA, reviews)"},
        ],
    }


async def api_meta(request: Request) -> JSONResponse:
    try:
        data = await run_in_threadpool(_load_meta_sync)
        return JSONResponse(data)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


def _load_kpis_sync(state: str, year: str) -> dict:
    where_sql, params = build_where(state, year)
    filtered = bool(params)
    kpi_sql = """
        SELECT COUNT(*) AS orders,
               ROUND(COALESCE(SUM(gross_revenue), 0), 2) AS revenue,
               ROUND(COALESCE(AVG(gross_revenue), 0), 2) AS aov,
               ROUND(COALESCE(AVG(is_on_time) * 100, 0), 1) AS otd,
               ROUND(COALESCE(AVG(review_score), 0), 2) AS score
        FROM vw_orders {where}
    """
    base = cached_query(kpi_sql.format(where="")).iloc[0]
    cur = cached_query(kpi_sql.format(where=where_sql), params).iloc[0] if filtered else base

    spark_sql = f"""
        SELECT order_month,
               COUNT(*) AS orders,
               ROUND(SUM(gross_revenue), 2) AS revenue,
               ROUND(AVG(is_on_time) * 100, 1) AS otd,
               ROUND(AVG(review_score), 2) AS score
        FROM vw_orders {where_sql}
        GROUP BY order_month
        ORDER BY order_month
    """
    spark_df = cached_query(spark_sql, params)
    return {
        "scope_label": human_scope(state, year),
        "filtered": filtered,
        "orders": {
            "value": int(cur["orders"]),
            "delta": f"{cur['orders'] / base['orders'] * 100:.1f}% of total" if filtered and base["orders"] else "All-time volume",
            "tone": "neutral",
            "spark": [float(v) for v in spark_df["orders"].fillna(0).tolist()],
        },
        "revenue": {
            "value": float(cur["revenue"]),
            "aov": float(cur["aov"]),
            "delta": f"Avg order R${cur['aov']:,.2f}",
            "tone": "neutral",
            "spark": [float(v) for v in spark_df["revenue"].fillna(0).tolist()],
        },
        "otd": {
            "value": float(cur["otd"]),
            "delta": f"{cur['otd'] - base['otd']:+.1f} pts vs overall" if filtered else "By estimated date",
            "tone": ("good" if cur["otd"] >= base["otd"] else "warn") if filtered else "neutral",
            "spark": [float(v) for v in spark_df["otd"].fillna(0).tolist()],
        },
        "score": {
            "value": float(cur["score"]),
            "delta": f"{cur['score'] - base['score']:+.2f} vs overall" if filtered else "Reviewed orders",
            "tone": ("good" if cur["score"] >= base["score"] else "warn") if filtered else "neutral",
            "spark": [float(v) for v in spark_df["score"].fillna(0).tolist()],
        },
        "months": spark_df["order_month"].tolist(),
    }


async def api_kpis(request: Request) -> JSONResponse:
    state = request.query_params.get("state", "All States")
    year = request.query_params.get("year", "All Years")
    try:
        data = await run_in_threadpool(_load_kpis_sync, state, year)
        return JSONResponse(data)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


def _list_samples_sync() -> dict:
    tagged_n = int(
        cached_query(
            "SELECT SUM(CASE WHEN ai_complaint_tag IS NOT NULL THEN 1 ELSE 0 END) AS n FROM vw_orders"
        ).iloc[0]["n"]
        or 0
    )
    items = []
    for s in SAMPLES:
        if s["requires_tags"] and tagged_n == 0:
            continue
        items.append(
            {
                "id": s["id"],
                "category": s["category"],
                "question": s["question"],
                "all_time_only": s["all_time_only"],
            }
        )
    return {"samples": items, "tagged_reviews": tagged_n}


async def api_samples(request: Request) -> JSONResponse:
    try:
        return JSONResponse(await run_in_threadpool(_list_samples_sync))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


async def api_ai_status(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "configured": engine.ai_configured(),
            "key_source": engine.key_source(),
            "providers": engine.provider_status(allow_network=False),
            "stats": engine.get_stats(),
            "cache_entries": engine.cache_count(),
        }
    )


def _run_analysis_sync(req: AnalyzeRequest) -> tuple[int, dict]:
    state = None if req.state == "All States" else req.state
    year = None if req.year == "All Years" else req.year
    # Validate state/year inputs upfront.
    build_where(req.state, req.year)

    before_stats = engine.get_stats()
    sample = None
    if req.mode == "sample":
        sample = SAMPLES_BY_ID.get(req.sample_id or "") or SAMPLES_BY_Q.get(req.question.strip())
        if sample is None:
            return 404, {"error": "Selected sample question was not found."}

    warnings: list[str] = []
    is_all_time = bool(sample and sample["all_time_only"])
    scope_label = "All states • All years" if is_all_time else human_scope(req.state, req.year)
    if is_all_time and (state or year):
        warnings.append("This analysis uses an all-time view, so your State/Year filters were not applied.")

    filter_note = sql_filter_note(req.state, req.year)

    if sample is not None:
        sql = render_sample_sql(sample, state, year)
        sql_source, sql_time = "Verified template (0 AI calls)", 0.0
    else:
        blocked_msg = engine.check_blocked_intent(req.question)
        if blocked_msg:
            return 400, {"error": blocked_msg, "kind": "blocked"}
        invalid_msg = engine.check_invalid_question(req.question)
        if invalid_msg:
            return 400, {"error": invalid_msg, "kind": "cannot_answer"}
        if not engine.ai_configured():
            return 400, {
                "error": "No AI API key is configured. Add GEMINI_API_KEY or OPENROUTER_API_KEY to `.env` — or choose any verified sample question.",
                "kind": "no_key",
            }
        try:
            r = engine.generate_sql(req.question, filter_note, use_cache=not req.regenerate)
            sql, sql_source, sql_time = r.sql, r.provider, r.seconds
        except engine.CannotAnswerError as e:
            return 400, {"error": str(e), "kind": "cannot_answer"}
        except engine.AIUnavailable as e:
            after = engine.get_stats()
            joined = " | ".join(e.details).lower()
            is_rate_limit = any(k in joined for k in ("429", "rate limit", "daily quota", "perday"))
            return (429 if is_rate_limit else 503), {
                "error": (
                    "AI providers are temporarily rate-limited right now."
                    if is_rate_limit
                    else "AI providers are temporarily unavailable or misconfigured."
                ),
                "retry_in": round(e.retry_in, 1),
                "kind": "rate_limit" if is_rate_limit else "unavailable",
                "details": e.details[:4],
                "stats_delta": {k: after[k] - before_stats[k] for k in after},
            }

    if not engine.is_safe_sql(sql):
        return 400, {
            "error": "Blocked by Safety Checks: Only read-only SELECT queries against approved views are allowed.",
            "sql": sql,
            "kind": "blocked",
        }

    try:
        df = cached_query(sql)
    except Exception as e:
        err_msg = str(e)
        if sample is not None or not engine.ai_configured():
            return 500, {"error": f"Query execution error: {err_msg}", "sql": sql, "kind": "sql_error"}
        try:
            fixed = engine.repair_sql(req.question, sql, err_msg, filter_note)
            sql, sql_source, sql_time = fixed.sql, f"{fixed.provider} (repaired)", sql_time + fixed.seconds
            df = cached_query(sql)
            warnings.append("The initial SQL query needed an automatic fix and was repaired once.")
        except Exception as e2:
            engine.cache_evict(engine.sql_cache_key(req.question, filter_note))
            return 500, {"error": f"Query failed after automatic repair: {e2}", "sql": sql, "kind": "sql_error"}

    if df.empty:
        return 200, {
            "question": req.question,
            "mode": req.mode,
            "empty": True,
            "sql": sql,
            "sql_source": sql_source,
            "sql_time": round(sql_time, 2),
            "scope_label": scope_label,
            "filter_state": req.state,
            "filter_year": req.year,
            "all_time_only": is_all_time,
            "warnings": warnings,
            "brief": "No matching records were found for the current filters. Try widening your state or year selection.",
            "brief_source": "Built-in summary",
            "columns": [],
            "rows": [],
            "truncated": False,
        }

    # Warn if an AI query uses an all-time view (RFM segments / sellers) while filters are active.
    sql_low = sql.lower()
    if sample is None and (state or year) and ("vw_customer_rfm" in sql_low or "vw_sellers" in sql_low):
        if "vw_orders" not in sql_low and "vw_order_items" not in sql_low and "vw_payments" not in sql_low:
            is_all_time = True
            scope_label = "All states • All years"
            warnings.append("This question uses an all-time marketplace view; State/Year filters do not apply.")
        else:
            warnings.append(
                "Heads up: RFM customer segments and seller rollups are calculated all-time across Brazil, "
                "even when filtered to your selected state/year orders."
            )

    brief, brief_source, display_question = engine.generate_narrative_with_heading(
        df, req.question, use_llm=req.use_ai_brief
    )

    columns = [
        {"key": col, "label": humanize_col(col), "type": infer_col_type(col, df[col])}
        for col in df.columns
    ]
    rows = [[_json_safe(v) for v in row] for row in df.itertuples(index=False, name=None)]
    after = engine.get_stats()

    return 200, {
        "question": req.question,
        "display_question": display_question,
        "mode": req.mode,
        "sample_id": sample["id"] if sample else None,
        "empty": False,
        "sql": sql,
        "sql_source": sql_source,
        "sql_time": round(sql_time, 2),
        "brief": brief,
        "brief_source": brief_source,
        "scope_label": scope_label,
        "filter_state": req.state,
        "filter_year": req.year,
        "all_time_only": is_all_time,
        "warnings": warnings,
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": bool(df.attrs.get("truncated") or len(df) >= engine.MAX_RESULT_ROWS),
        "stats_delta": {k: after[k] - before_stats[k] for k in after},
    }


async def api_analyze(request: Request) -> JSONResponse:
    try:
        payload = await request.json()
        req = AnalyzeRequest.model_validate(payload)
    except ValidationError as e:
        return JSONResponse({"error": "Invalid request payload.", "details": e.errors()}, status_code=400)
    except Exception:
        return JSONResponse({"error": "Body must be valid JSON."}, status_code=400)

    try:
        status_code, body = await run_in_threadpool(_run_analysis_sync, req)
        return JSONResponse(body, status_code=status_code)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"error": f"Unexpected server error: {e}"}, status_code=500)


async def api_export_csv(request: Request) -> Response:
    try:
        payload = await request.json()
        req = ExportCSVRequest.model_validate(payload)
    except Exception:
        return JSONResponse({"error": "Invalid CSV export payload."}, status_code=400)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(req.columns)
    for row in req.rows:
        writer.writerow(row)
    return Response(
        content=buf.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="novamart_results.csv"'},
    )


routes = [
    Route("/", serve_index),
    Route("/api/health", api_health),
    Route("/api/meta", api_meta),
    Route("/api/kpis", api_kpis),
    Route("/api/samples", api_samples),
    Route("/api/ai/status", api_ai_status),
    Route("/api/analyze", api_analyze, methods=["POST"]),
    Route("/api/export/csv", api_export_csv, methods=["POST"]),
    Mount("/assets", app=StaticFiles(directory=str(FRONTEND_DIR)), name="assets"),
]

app = Starlette(
    debug=False,
    routes=routes,
    middleware=[
        Middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["GET", "POST"],
            allow_headers=["*"],
        )
    ],
)
