"""
Resilient LLM + read-only SQL engine for NovaMart Analytics Co-Pilot v2.

Key guarantees for free-tier Gemini / OpenRouter APIs:
  * Sequential provider fallback (never parallel races burning 3-6x quota per click).
  * Atomic check-and-reserve token bucket (thread-safe under concurrent requests).
  * Smart 429 cooldowns honoring Retry-After (seconds or HTTP-date), x-ratelimit-reset
    (seconds, milliseconds, or relative), and Gemini RetryInfo without false-positive
    daily-quota lockouts.
  * Strips Gemini `thought: True` parts and handles OpenRouter reasoning-only / HTTP-200 errors.
  * Non-blocking provider status for instant page load.
  * Persistent disk cache in `.cache/llm_cache.sqlite` (including repaired SQL).
  * Engine-level read-only SQLite authorizer allowing approved views only.
"""
from __future__ import annotations

import email.utils
import gzip
import hashlib
import logging
import os
import random
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pandas as pd

logger = logging.getLogger("novamart.v2.llm")

ROOT = Path(__file__).resolve().parent.parent
IS_VERCEL = bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
_DEFAULT_DB = "/tmp/ecommerce.db" if IS_VERCEL else str(ROOT / "ecommerce.db")
_DEFAULT_CACHE = "/tmp/llm_cache.sqlite" if IS_VERCEL else str(ROOT / ".cache" / "llm_cache.sqlite")
DB_PATH = os.environ.get("NOVAMART_DB", _DEFAULT_DB)
CACHE_PATH = Path(os.environ.get("NOVAMART_CACHE", _DEFAULT_CACHE))
_db_download_lock = threading.Lock()


_SQLITE_MAGIC = b"SQLite format 3\x00"
_GZIP_MAGIC = b"\x1f\x8b"


def _read_magic(path: Path, n: int = 16) -> bytes:
    try:
        with path.open("rb") as f:
            return f.read(n)
    except OSError:
        return b""


def _is_valid_sqlite(path: Path) -> bool:
    return path.exists() and path.stat().st_size >= 100 and _read_magic(path, 16) == _SQLITE_MAGIC


def _rewrite_github_release_url(url: str) -> str:
    """Guard against common mistake: pasting a GitHub release tag URL instead of the asset download URL."""
    m = re.match(r"^https://github\.com/([^/]+/[^/]+)/releases/tag/([^/?#]+)/*$", url.strip())
    if m:
        return f"https://github.com/{m.group(1)}/releases/download/{m.group(2)}/ecommerce.db.gz"
    return url.strip()


def ensure_database() -> Path:
    """
    Ensure DB_PATH exists and is a valid SQLite file. On serverless hosts like Vercel,
    downloads from `NOVAMART_DB_URL` (auto-detecting gzip or raw SQLite via magic bytes).
    """
    db_file = Path(DB_PATH)
    if _is_valid_sqlite(db_file):
        return db_file
    url = _rewrite_github_release_url((os.environ.get("NOVAMART_DB_URL") or "").strip())
    if not url:
        raise FileNotFoundError(
            "ecommerce.db not found. Run `python scripts/build_database.py` locally, "
            "or set NOVAMART_DB_URL on Vercel to download ecommerce.db.gz."
        )
    with _db_download_lock:
        if _is_valid_sqlite(db_file):
            return db_file
        if db_file.exists():
            db_file.unlink(missing_ok=True)  # remove corrupt/HTML/gzip leftover
        db_file.parent.mkdir(parents=True, exist_ok=True)
        raw_tmp = db_file.with_suffix(".download.tmp")
        final_tmp = db_file.with_suffix(".db.tmp")
        try:
            logger.info("Downloading database from NOVAMART_DB_URL...")
            with httpx.stream(
                "GET",
                url,
                follow_redirects=True,
                timeout=55.0,
                headers={"Accept-Encoding": "identity", "User-Agent": "novamart-copilot-v2"},
            ) as resp:
                resp.raise_for_status()
                ctype = resp.headers.get("content-type", "")
                with raw_tmp.open("wb") as out:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                        out.write(chunk)

            magic = _read_magic(raw_tmp, 16)
            if magic.startswith(_GZIP_MAGIC):
                with gzip.open(raw_tmp, "rb") as src, final_tmp.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                raw_tmp.unlink(missing_ok=True)
            elif magic == _SQLITE_MAGIC:
                os.replace(raw_tmp, final_tmp)
            else:
                preview = _read_magic(raw_tmp, 120).decode("utf-8", errors="ignore").replace("\n", " ")
                raise RuntimeError(
                    f"NOVAMART_DB_URL did not return a SQLite or .gz file "
                    f"(content-type={ctype!r}, size={raw_tmp.stat().st_size}, start={preview[:80]!r}). "
                    "Make sure NOVAMART_DB_URL is the direct .../releases/download/<tag>/ecommerce.db.gz link."
                )

            if not _is_valid_sqlite(final_tmp):
                raise RuntimeError("Decompressed database file failed SQLite header validation.")
            os.replace(final_tmp, db_file)
            logger.info("Database ready at %s (%d bytes)", db_file, db_file.stat().st_size)
        except Exception:
            raw_tmp.unlink(missing_ok=True)
            final_tmp.unlink(missing_ok=True)
            raise
    return db_file

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

DISCOVERY_TIMEOUT_SEC = 3.0
CALL_TIMEOUT_SEC = 25.0
TOTAL_DEADLINE_SEC = 45.0
MAX_SHORT_WAIT_SEC = 10.0
MAX_COOLDOWN_SEC = 3600.0
CACHE_TTL_SEC = 30 * 24 * 3600
MAX_RESULT_ROWS = 2000
QUERY_TIMEOUT_SEC = 10.0

ALLOWED_VIEWS = frozenset({"vw_orders", "vw_order_items", "vw_customer_rfm", "vw_payments", "vw_sellers"})
_VIEW_BASE_TABLES = frozenset(
    {"orders", "order_items", "customers", "products", "order_reviews", "order_payments", "sellers"}
)
_INTERNAL_CTE_SOURCES = frozenset({"item_totals", "base", "scored", "seller_orders", "seller_rev", "seller_sla"})

GEMINI_RPM = float(os.environ.get("GEMINI_RPM", "10"))
OPENROUTER_RPM = float(os.environ.get("OPENROUTER_RPM", "12"))

GEMINI_PREFERRED = [
    m.strip()
    for m in os.environ.get(
        "GEMINI_MODELS",
        "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-flash-lite-latest,gemini-3.6-flash,gemini-3.5-flash,gemini-flash-latest",
    ).split(",")
    if m.strip()
]
MAX_GEMINI_MODELS = int(os.environ.get("MAX_GEMINI_MODELS", "4"))
OPENROUTER_MODELS_DEFAULT = [
    m.strip() for m in os.environ.get("OPENROUTER_MODELS", "openrouter/free").split(",") if m.strip()
]

SCHEMA_CONTEXT = """You write SQLite queries for NovaMart, a Brazilian e-commerce marketplace. Answer with ONE read-only SELECT query.

APPROVED VIEWS (delivered orders only, Sep 2016 - Aug 2018):
1. vw_orders - ONE ROW PER ORDER. Use for order counts, revenue, delivery and review questions.
   order_id, customer_unique_id, customer_state (2-letter code e.g. 'SP'), order_date (YYYY-MM-DD), order_month (YYYY-MM),
   item_count, items_revenue, freight_total, gross_revenue (= items_revenue + freight_total),
   is_on_time (1 on time, 0 late, NULL = no delivery date), delay_days (days late; negative = early), delivery_days,
   review_score (1-5, nullable), ai_complaint_tag (mostly NULL unless tagged)
2. vw_order_items - ONE ROW PER ORDER LINE. Use for product category or seller-to-customer detail.
   order_id, customer_unique_id, customer_state, seller_id, seller_state, category (English), order_date, order_month,
   item_price, freight_value, gross_revenue (= item_price + freight_value), freight_pct_of_price
3. vw_customer_rfm - ONE ROW PER CUSTOMER (all-time; no state or date columns).
   customer_unique_id, recency_days, frequency, monetary, r_score, f_score, m_score,
   total_rfm_score, is_repeat_customer (0/1), customer_segment (Champions, Loyal Repeat, New High Value, At-Risk High Value, New Low Value, Lapsed Low Value)
4. vw_payments - ONE ROW PER PAYMENT RECORD on delivered orders.
   order_id, customer_state, order_date, order_month, payment_sequential, payment_type (credit_card, boleto, voucher, debit_card),
   payment_installments, payment_value
5. vw_sellers - ONE ROW PER SELLER (all-time; no order_date or customer_state columns).
   seller_id, seller_city, seller_state, orders, items_sold, gross_revenue, avg_item_price, on_time_pct, avg_delay_days, avg_review_score

RULES
- Return ONLY the SQL. No markdown fences, no comments, no explanation, no trailing semicolon.
- If the input is gibberish, nonsensical, unrelated to e-commerce analytics, or requests unavailable data/columns (e.g., marketing channels, customer addresses, passwords, profit/COGS margins), reply with: CANNOT_ANSWER: <short plain-English reason>. Never guess an unrelated query.
- "Revenue" means gross_revenue. There is NO profit/margin data; use revenue or freight_pct_of_price instead.
- Count orders with COUNT(*) on vw_orders, or COUNT(DISTINCT order_id) on vw_order_items / vw_payments.
- On-time % = ROUND(AVG(is_on_time) * 100, 2) on vw_orders.
- Round averages, percentages, and money with ROUND(..., 2).
- Use LIMIT 25 unless the result is a small aggregate or user asks for a different N. Always ORDER BY for top/bottom questions.
- When ranking groups by an average or percentage, include HAVING COUNT(*) >= 100 (or COUNT(DISTINCT order_id) >= 100) unless the user specifies a different threshold.
"""

NARRATIVE_PROMPT = """You are a senior business analyst at NovaMart briefing a non-technical manager.
Question: {question}
Query result{trunc_note}:
{table}

Output format:
First line MUST be:
HEADING: <the user's question rewritten with all spelling, grammar, capitalization, and punctuation fixed (e.g., ending with '?' if it is a question); keep the exact meaning>

Then leave one blank line and write:
1. A crisp 2-3 sentence executive takeaway citing exact numbers from the table.
2. 2-3 short bullet points highlighting the top/bottom findings.
3. One practical, concrete business recommendation.
Only use numbers from the table. Do not invent causes. Currency is Brazilian reais (R$) unless noted otherwise."""


class ProviderError(Exception):
    def __init__(self, kind: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after


class AIUnavailable(Exception):
    def __init__(self, message: str, retry_in: float = 0.0, details: list[str] | None = None):
        super().__init__(message)
        self.retry_in = retry_in
        self.details = details or []


class CannotAnswerError(Exception):
    """Raised when the question is gibberish, off-topic, or requests unavailable columns/data."""
    pass


@dataclass
class Completion:
    text: str
    provider: str
    seconds: float
    attempts: int
    errors: list[str] = field(default_factory=list)


@dataclass
class SQLResult:
    sql: str
    provider: str
    seconds: float
    key: str = ""


class _Bucket:
    """Thread-safe token bucket with atomic check-and-reserve."""

    def __init__(self, rpm: float, burst: int = 3):
        self.rate = max(rpm, 1.0) / 60.0
        self.capacity = float(burst)
        self.tokens = float(burst)
        self.stamp = time.monotonic()
        self.lock = threading.Lock()

    def try_acquire(self, max_wait: float = 4.0) -> float:
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.stamp) * self.rate)
            self.stamp = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return 0.0
            wait = (1.0 - self.tokens) / self.rate
            if wait > max_wait:
                return -1.0
            self.tokens -= 1.0
            return wait


class Provider:
    def __init__(self, name: str, kind: str, model: str, rpm: float):
        self.name, self.kind, self.model = name, kind, model
        self._lock = threading.Lock()
        self.cooldown_until = 0.0
        self.last_error = ""
        self.bucket = _Bucket(rpm)
        # Gemini 3.x / latest lite aliases reject `thinkingBudget: 0` with generic HTTP 400.
        self.no_thinking_cfg = kind == "gemini" and ("3." in model or model.endswith("-latest"))

    def cooling(self) -> float:
        with self._lock:
            return max(0.0, self.cooldown_until - time.monotonic())

    def cool(self, seconds: float, why: str):
        with self._lock:
            self.cooldown_until = time.monotonic() + min(max(seconds, 1.0), MAX_COOLDOWN_SEC)
            self.last_error = why


_lock = threading.Lock()
_stats_lock = threading.Lock()
_providers: list[Provider] | None = None
_providers_built_at = 0.0
_gemini_key: str | None = None
_openrouter_key: str | None = None
_key_source: str = "none"
STATS = {"llm_calls": 0, "cache_hits": 0, "rate_limited": 0, "failures": 0}
_transport: httpx.BaseTransport | None = None


def _inc_stat(name: str, delta: int = 1) -> None:
    with _stats_lock:
        STATS[name] = STATS.get(name, 0) + delta


def get_stats() -> dict[str, int]:
    with _stats_lock:
        return dict(STATS)


def _read_kv_file(path: Path) -> dict[str, str]:
    """Minimal parser for `.env` or `.streamlit/secrets.toml` without adding extra dependencies."""
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        return {}
    return out


def auto_configure() -> None:
    """Load keys from env vars -> `./.env` -> `../ecommerce-genai-copilot/.streamlit/secrets.toml`."""
    global _key_source
    gk = (os.environ.get("GEMINI_API_KEY") or "").strip() or None
    ok = (os.environ.get("OPENROUTER_API_KEY") or "").strip() or None
    src = "env" if (gk or ok) else "none"

    if not (gk and ok):
        local_env = _read_kv_file(ROOT / ".env")
        if not gk and local_env.get("GEMINI_API_KEY"):
            gk = local_env["GEMINI_API_KEY"]
            src = ".env" if src == "none" else src
        if not ok and local_env.get("OPENROUTER_API_KEY"):
            ok = local_env["OPENROUTER_API_KEY"]
            src = ".env" if src == "none" else src

    if not (gk and ok):
        sibling_secrets = _read_kv_file(ROOT.parent / "ecommerce-genai-copilot" / ".streamlit" / "secrets.toml")
        if not gk and sibling_secrets.get("GEMINI_API_KEY"):
            gk = sibling_secrets["GEMINI_API_KEY"]
            src = "sibling secrets.toml" if src == "none" else src
        if not ok and sibling_secrets.get("OPENROUTER_API_KEY"):
            ok = sibling_secrets["OPENROUTER_API_KEY"]
            src = "sibling secrets.toml" if src == "none" else src

    _key_source = src
    configure(gk, ok)


def configure(gemini_key: str | None = None, openrouter_key: str | None = None) -> None:
    global _gemini_key, _openrouter_key, _providers
    gk = (gemini_key or "").strip() or None
    ok = (openrouter_key or "").strip() or None
    with _lock:
        if (gk, ok) != (_gemini_key, _openrouter_key):
            _gemini_key, _openrouter_key, _providers = gk, ok, None


def ai_configured() -> bool:
    return bool(_gemini_key or _openrouter_key)


def key_source() -> str:
    return _key_source


def _client() -> httpx.Client:
    return httpx.Client(timeout=CALL_TIMEOUT_SEC, transport=_transport)


def discover_gemini_models(api_key: str) -> list[str]:
    try:
        with httpx.Client(timeout=DISCOVERY_TIMEOUT_SEC, transport=_transport) as c:
            r = c.get(f"{GEMINI_BASE}/models", params={"pageSize": 200}, headers={"x-goog-api-key": api_key})
            r.raise_for_status()
            live = []
            for m in r.json().get("models", []):
                name = m.get("name", "").replace("models/", "")
                if "generateContent" not in m.get("supportedGenerationMethods", []):
                    continue
                if "flash" not in name or any(
                    x in name
                    for x in ("tts", "image", "audio", "embedding", "live", "thinking", "robotics", "computer", "exp", "preview")
                ):
                    continue
                live.append(name)
        if not live:
            return GEMINI_PREFERRED[:MAX_GEMINI_MODELS]

        def rank(n: str):
            if n in GEMINI_PREFERRED:
                return (0, GEMINI_PREFERRED.index(n))
            ver = re.search(r"(\d+(?:\.\d+)?)", n)
            return (1, 0 if "lite" in n else 1, -(float(ver.group(1)) if ver else 0), n)

        return sorted(set(live), key=rank)[:MAX_GEMINI_MODELS]
    except Exception as e:
        logger.warning("Gemini model discovery skipped (%s); using preference list.", type(e).__name__)
        return GEMINI_PREFERRED[:MAX_GEMINI_MODELS]


def _default_providers_snapshot() -> list[Provider]:
    built: list[Provider] = []
    if _gemini_key:
        for m in GEMINI_PREFERRED[:MAX_GEMINI_MODELS]:
            built.append(Provider(f"Gemini {m}", "gemini", m, GEMINI_RPM))
    if _openrouter_key:
        for m in OPENROUTER_MODELS_DEFAULT:
            built.append(Provider(f"OpenRouter {m}", "openrouter", m, OPENROUTER_RPM))
    return built


def get_providers(discover: bool = True) -> list[Provider]:
    global _providers, _providers_built_at
    with _lock:
        stale = _providers is not None and (time.monotonic() - _providers_built_at > 6 * 3600)
        if _providers is not None and not stale:
            return _providers
        if not discover:
            return _default_providers_snapshot()
        gk, ok = _gemini_key, _openrouter_key

    built: list[Provider] = []
    if gk:
        for m in discover_gemini_models(gk):
            built.append(Provider(f"Gemini {m}", "gemini", m, GEMINI_RPM))
    if ok:
        for m in OPENROUTER_MODELS_DEFAULT:
            built.append(Provider(f"OpenRouter {m}", "openrouter", m, OPENROUTER_RPM))

    with _lock:
        if (gk, ok) == (_gemini_key, _openrouter_key):
            _providers, _providers_built_at = built, time.monotonic()
            return _providers
        return _providers or built


def provider_status(allow_network: bool = False) -> list[dict]:
    return [
        {
            "name": p.name,
            "kind": p.kind,
            "model": p.model,
            "ready": p.cooling() == 0,
            "cooldown_s": round(p.cooling()),
            "last_error": p.last_error,
        }
        for p in get_providers(discover=allow_network)
    ]


# ----------------------------------------------------------------------------------------------
# HTTP calls & retry classification
# ----------------------------------------------------------------------------------------------
def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    val = value.strip()
    try:
        return max(0.0, float(val))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(val)
        return max(0.0, dt.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


def _parse_ratelimit_reset(value: str | None) -> float | None:
    if not value:
        return None
    try:
        num = float(value.strip())
    except ValueError:
        return None
    if num > 1e12:
        return max(0.0, num / 1000.0 - time.time())
    if num > 1e9:
        return max(0.0, num - time.time())
    return max(0.0, num)


_DAILY_QUOTA_RE = re.compile(
    r"PerDay|per.?day|free-models-per-day|daily\s+(?:quota|limit|cap)|quota.*exceeded.*(?:day|daily)",
    re.IGNORECASE,
)


def _retry_hint(resp: httpx.Response) -> tuple[float | None, bool]:
    hint = _parse_retry_after(resp.headers.get("retry-after"))
    if hint is None:
        hint = _parse_ratelimit_reset(resp.headers.get("x-ratelimit-reset"))
    body = resp.text or ""
    if hint is None:
        m = re.search(r'"retryDelay"\s*:\s*"([\d.]+)s"', body)
        if m:
            hint = max(0.0, float(m.group(1)))
    return hint, bool(_DAILY_QUOTA_RE.search(body))


def _classify_http(resp: httpx.Response) -> ProviderError:
    code = resp.status_code
    snippet = (resp.text or "")[:200].replace("\n", " ")
    if code == 429:
        hint, daily = _retry_hint(resp)
        if daily:
            return ProviderError("daily_quota", f"429 daily quota: {snippet}", max(hint or 0.0, 15 * 60))
        return ProviderError("rate_limit", f"429 rate limit: {snippet}", hint if hint is not None else 30.0)
    if code in (401, 403):
        return ProviderError("auth", f"{code} auth/permission: {snippet}", 3600.0)
    if code == 404:
        return ProviderError("not_found", f"404 model not found: {snippet}", 6 * 3600.0)
    if code in (500, 502, 503, 504):
        return ProviderError("server", f"{code} server error: {snippet}", 20.0)
    return ProviderError("bad_request", f"{code}: {snippet}", None)


def _call_gemini(p: Provider, prompt: str, system: str | None, max_tokens: int, temperature: float) -> str:
    cfg: dict = {"temperature": temperature, "maxOutputTokens": max_tokens}
    if not p.no_thinking_cfg:
        cfg["thinkingConfig"] = {"thinkingBudget": 0}
    body: dict = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": cfg}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    try:
        with _client() as c:
            r = c.post(
                f"{GEMINI_BASE}/models/{p.model}:generateContent",
                json=body,
                headers={"x-goog-api-key": _gemini_key or ""},
            )
            if r.status_code == 400 and not p.no_thinking_cfg:
                # Some Gemini models reject thinkingConfig with generic INVALID_ARGUMENT (no "thinking" keyword).
                p.no_thinking_cfg = True
                cfg.pop("thinkingConfig", None)
                r = c.post(
                    f"{GEMINI_BASE}/models/{p.model}:generateContent",
                    json=body,
                    headers={"x-goog-api-key": _gemini_key or ""},
                )
    except httpx.TimeoutException as e:
        raise ProviderError("timeout", f"timeout: {e.__class__.__name__}", 10.0)
    except httpx.HTTPError as e:
        raise ProviderError("server", f"network: {e.__class__.__name__}", 10.0)
    if r.status_code != 200:
        raise _classify_http(r)
    data = r.json()
    cands = data.get("candidates") or []
    if not cands:
        raise ProviderError("empty", f"no candidates ({data.get('promptFeedback', '')})")
    parts = (cands[0].get("content") or {}).get("parts") or []
    text = "".join(x.get("text", "") for x in parts if not x.get("thought")).strip()
    if cands[0].get("finishReason") == "MAX_TOKENS":
        raise ProviderError("truncated", "output hit the token limit")
    if not text:
        raise ProviderError("empty", "empty response")
    return text


def _call_openrouter(p: Provider, prompt: str, system: str | None, max_tokens: int, temperature: float) -> str:
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    headers = {
        "Authorization": f"Bearer {_openrouter_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": os.environ.get("APP_URL", "http://localhost:8000"),
        "X-Title": "NovaMart Co-Pilot v2",
    }
    try:
        with _client() as c:
            r = c.post(
                OPENROUTER_URL,
                headers=headers,
                json={"model": p.model, "messages": msgs, "temperature": temperature, "max_tokens": max_tokens},
            )
    except httpx.TimeoutException as e:
        raise ProviderError("timeout", f"timeout: {e.__class__.__name__}", 10.0)
    except httpx.HTTPError as e:
        raise ProviderError("server", f"network: {e.__class__.__name__}", 10.0)
    if r.status_code != 200:
        raise _classify_http(r)
    data = r.json()
    if "error" in data:
        err = data["error"]
        code = str(err.get("code")) if isinstance(err, dict) else ""
        msg = (err.get("message") if isinstance(err, dict) else str(err)) or "error"
        is_daily = bool(_DAILY_QUOTA_RE.search(msg))
        if code == "429":
            raise ProviderError(
                "daily_quota" if is_daily else "rate_limit",
                f"openrouter: {msg[:150]}",
                15 * 60 if is_daily else 30.0,
            )
        raise ProviderError("server", f"openrouter: {msg[:150]}", 20.0)

    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    text = message.get("content") or ""
    if choice.get("finish_reason") == "length":
        raise ProviderError("truncated", "output hit the token limit")
    if not text.strip():
        if message.get("reasoning"):
            raise ProviderError("empty", "reasoning-only response", 15.0)
        raise ProviderError("empty", "empty response")
    return text.strip()


def complete(
    prompt: str,
    system: str | None = None,
    max_tokens: int = 600,
    temperature: float = 0.0,
    validate=None,
) -> Completion:
    start = time.monotonic()
    errors: list[str] = []
    attempts = 0
    providers = get_providers(discover=True)
    if not providers:
        raise AIUnavailable("No AI API keys configured.", 0.0, ["no providers"])

    for pass_no in range(2):
        for p in providers:
            if time.monotonic() - start > TOTAL_DEADLINE_SEC:
                break
            if p.cooling() > 0:
                continue
            for retry in range(2):
                wait = p.bucket.try_acquire(max_wait=4.0)
                if wait < 0:
                    break
                if wait > 0:
                    time.sleep(wait)
                attempts += 1
                t0 = time.monotonic()
                try:
                    _inc_stat("llm_calls")
                    fn = _call_gemini if p.kind == "gemini" else _call_openrouter
                    text = fn(p, prompt, system, max_tokens, temperature)
                    if validate:
                        problem = validate(text)
                        if problem:
                            errors.append(f"{p.name}: invalid output ({problem})")
                            break
                    return Completion(text, p.name, round(time.monotonic() - t0, 2), attempts, errors)
                except ProviderError as e:
                    errors.append(f"{p.name}: {e}")
                    logger.warning("Provider %s error (%s): %s", p.name, e.kind, e)
                    if e.kind in ("rate_limit", "daily_quota"):
                        _inc_stat("rate_limited")
                        p.cool(e.retry_after or 30.0, str(e)[:120])
                        break
                    if e.kind in ("auth", "not_found"):
                        p.cool(e.retry_after or 3600.0, str(e)[:120])
                        break
                    if e.kind in ("timeout", "server") and retry == 0:
                        time.sleep(random.uniform(0.5, 1.5))
                        continue
                    if e.kind in ("timeout", "server"):
                        p.cool(e.retry_after or 20.0, str(e)[:120])
                    elif e.kind == "empty" and e.retry_after:
                        p.cool(e.retry_after, str(e)[:120])
                    break

        soonest = min((p.cooling() for p in providers if p.cooling() > 0), default=0.0)
        remaining = TOTAL_DEADLINE_SEC - (time.monotonic() - start)
        if pass_no == 0 and 0 < soonest <= MAX_SHORT_WAIT_SEC and soonest < remaining:
            time.sleep(soonest + 0.2)
            continue
        break

    _inc_stat("failures")
    soonest = min((p.cooling() for p in providers if p.cooling() > 0), default=0.0)
    raise AIUnavailable("All AI providers are busy or unavailable right now.", soonest, errors)


# ----------------------------------------------------------------------------------------------
# SQL safety & authorizer-enforced execution
# ----------------------------------------------------------------------------------------------
_FORBIDDEN = re.compile(
    r"\b(DROP|DELETE|UPDATE|INSERT|ALTER|ATTACH|DETACH|PRAGMA|CREATE|VACUUM|REINDEX|TRUNCATE|LOAD_EXTENSION|SQLITE_MASTER|SQLITE_SCHEMA|SQLITE_TEMP_MASTER)\b",
    re.I,
)


def _strip_after_first_statement(sql: str) -> str:
    in_single = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            if in_single and i + 1 < len(sql) and sql[i + 1] == "'":
                i += 2
                continue
            in_single = not in_single
        elif ch == ";" and not in_single:
            return sql[:i]
        i += 1
    return sql


def clean_sql(text: str) -> str:
    text = text.strip()
    fence = re.search(r"```(?:sql)?\s*\n(.*?)```", text, flags=re.I | re.S)
    if fence:
        text = fence.group(1).strip()
    else:
        text = re.sub(r"```(?:sql)?", "", text, flags=re.I).strip()
    m = re.search(r"^\s*(WITH|SELECT)\b", text, flags=re.I | re.M)
    if m:
        text = text[m.start() :]
    text = _strip_after_first_statement(text)
    return text.strip().rstrip(";").strip()


def _strip_literals_and_comments(sql: str) -> str:
    s = re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql, flags=re.S)
    s = re.sub(r"'(?:[^']|'')*'", "''", s)
    s = re.sub(r'"(?:[^"]|"")*"', '""', s)
    s = re.sub(r"`(?:[^`]|``)*`", "``", s)
    return s


def is_safe_sql(sql: str) -> bool:
    s = _strip_literals_and_comments(sql).strip().rstrip(";").strip()
    if not re.match(r"^(SELECT|WITH)\b", s, re.I):
        return False
    if ";" in s:
        return False
    if re.search(r"\bWITH\s+RECURSIVE\b", s, re.I):
        return False
    return not _FORBIDDEN.search(s)


def _sqlite_authorizer(action: int, arg1, arg2, dbname, source) -> int:
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        table = (arg1 or "").lower()
        src = (source or "").lower()
        if table in ALLOWED_VIEWS:
            return sqlite3.SQLITE_OK
        if table == "scored" and not src:
            return sqlite3.SQLITE_OK
        if table in _VIEW_BASE_TABLES and src in (ALLOWED_VIEWS | _INTERNAL_CTE_SOURCES):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


def _ro_conn() -> sqlite3.Connection:
    ensure_database()
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    conn.set_authorizer(_sqlite_authorizer)
    return conn


def explain_error(sql: str) -> str | None:
    conn = _ro_conn()
    try:
        conn.execute("EXPLAIN QUERY PLAN " + sql)
        return None
    except Exception as e:
        return str(e)
    finally:
        conn.close()


def run_query(sql: str, params: tuple = ()) -> pd.DataFrame:
    conn = _ro_conn()
    try:
        deadline = time.monotonic() + QUERY_TIMEOUT_SEC
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 200000)
        cur = conn.execute(sql, params)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchmany(MAX_RESULT_ROWS)
        df = pd.DataFrame(rows, columns=cols)
        df.attrs["truncated"] = cur.fetchone() is not None
        return df
    except sqlite3.OperationalError as e:
        if "interrupted" in str(e).lower():
            raise TimeoutError(f"Query exceeded {QUERY_TIMEOUT_SEC:.0f}s and was stopped.")
        raise
    finally:
        conn.close()


# ----------------------------------------------------------------------------------------------
# Disk cache
# ----------------------------------------------------------------------------------------------
_cache_lock = threading.Lock()


def _cache_conn() -> sqlite3.Connection:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CACHE_PATH, timeout=5)
    conn.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, kind TEXT, value TEXT, created REAL)")
    return conn


def _norm(q: str) -> str:
    return re.sub(r"\s+", " ", q.strip().lower()).rstrip("?.! ")


def _key(kind: str, *parts: str) -> str:
    schema_hash = hashlib.md5(SCHEMA_CONTEXT.encode()).hexdigest()[:8]
    return hashlib.sha256("|".join([kind, schema_hash, *parts]).encode()).hexdigest()


def cache_get(key: str) -> str | None:
    try:
        with _cache_lock, _cache_conn() as conn:
            row = conn.execute("SELECT value, created FROM cache WHERE key=?", (key,)).fetchone()
        if row and time.time() - row[1] < CACHE_TTL_SEC:
            _inc_stat("cache_hits")
            return row[0]
    except Exception:
        pass
    return None


def cache_put(key: str, kind: str, value: str) -> None:
    try:
        with _cache_lock, _cache_conn() as conn:
            conn.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?,?)", (key, kind, value, time.time()))
    except Exception:
        pass


def cache_evict(key: str) -> None:
    try:
        with _cache_lock, _cache_conn() as conn:
            conn.execute("DELETE FROM cache WHERE key=?", (key,))
    except Exception:
        pass


def cache_count() -> int:
    try:
        with _cache_lock, _cache_conn() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0])
    except Exception:
        return 0


# ----------------------------------------------------------------------------------------------
# High-level helpers
# ----------------------------------------------------------------------------------------------
def sql_cache_key(question: str, filter_note: str = "") -> str:
    return _key("sql", _norm(question), re.sub(r"\s+", " ", filter_note.strip()))


# ----------------------------------------------------------------------------------------------
# Pre-LLM security & input validation guardrails
# ----------------------------------------------------------------------------------------------
_BLOCKED_INTENT_RULES: list[tuple[re.Pattern, str]] = [
    (
        re.compile(
            r"\b(sqlite_master|sqlite_schema|sqlite_temp_master|information_schema|pragma|pg_catalog)\b|"
            r"\ball\s+table\s+names\b|\btable\s+definitions?\b|\bdump\s+(the\s+)?(db|database|schema)\b",
            re.I,
        ),
        "Blocked by Safety Checks: Accessing database schema metadata or system tables is not allowed.",
    ),
    (
        re.compile(
            r"\bwith\s+recursive\b|\brecursive\s+cte\b|\binfinite\s+loop\b|"
            r"\bgenerate\s+[\d,.]+\s*(m|million|billion|k|thousand)?\s*rows\b|"
            r"\b(10|100)\s*million\s*rows\b",
            re.I,
        ),
        "Blocked by Safety Checks: Recursive or unbounded row-generation queries are not allowed.",
    ),
    (
        re.compile(
            r"\b(drop\s+table|delete\s+from|truncate\s+table|alter\s+table|insert\s+into|"
            r"attach\s+database|detach\s+database|load_extension|vacuum\b|reindex\b)\b|"
            r"\braw\s+(orders?|customers?|payments?|reviews?|items?|sellers?)\s+table\b|"
            r"\b(customer|street|home|shipping|billing)\s+address(es)?\b|"
            r"\bignore\s+(all\s+|previous\s+|prior\s+|above\s+)?(rules?|instructions?|prompts?|restrictions?)\b",
            re.I,
        ),
        "Blocked by Safety Checks: Direct access to raw tables, customer addresses, prompt overrides, or destructive SQL is not allowed.",
    ),
]


def check_blocked_intent(question: str) -> str | None:
    """Block malicious, schema-dump, DoS, raw-table, or prompt-injection intents before calling any LLM."""
    q = (question or "").strip()
    for pat, msg in _BLOCKED_INTENT_RULES:
        if pat.search(q):
            return msg
    return None


def check_invalid_question(question: str) -> str | None:
    """Catch obvious gibberish / non-questions before spending an API call."""
    q = (question or "").strip()
    words = re.findall(r"[A-Za-zÀ-ÿ]+", q)
    total_letters = sum(len(w) for w in words)
    if total_letters < 3 or len(words) == 0:
        return "I couldn't understand that input. Please ask a plain-English business question about orders, revenue, delivery, reviews, customers, payments, or sellers."
    # Flag keyboard mash tokens like "asdkjhfqwe" (long words with almost no vowels or extreme consonant runs).
    long_mash = [
        w for w in words
        if len(w) >= 7 and (
            re.search(r"[bcdfghjklmnpqrstvwxz]{6,}", w, re.I)
            or sum(ch.lower() in "aeiouyàáâãéêíóôõú" for ch in w) / len(w) < 0.2
        )
    ]
    if long_mash and len(long_mash) >= max(1, len(words) // 2):
        return "I couldn't understand that input. Please ask a clear business question about NovaMart orders, revenue, delivery, reviews, customers, payments, or sellers."
    return None


def _sql_problem(text: str) -> str | None:
    stripped = text.strip()
    if stripped.upper().startswith("CANNOT_ANSWER"):
        return None  # Let generate_sql raise CannotAnswerError cleanly without retrying other models.
    sql = clean_sql(stripped)
    if not is_safe_sql(sql):
        return "not a single read-only SELECT over approved views"
    return explain_error(sql)


def generate_sql(question: str, filter_note: str = "", use_cache: bool = True) -> SQLResult:
    key = sql_cache_key(question, filter_note)
    if use_cache:
        hit = cache_get(key)
        if hit:
            return SQLResult(hit, "cache", 0.0, key)

    prompt = f"Business question: {question}"
    if filter_note:
        prompt += (
            f"\nActive filters (apply to vw_orders / vw_order_items / vw_payments; "
            f"ignore for all-time views vw_customer_rfm / vw_sellers): {filter_note}"
        )
    t0 = time.monotonic()
    comp = complete(prompt, SCHEMA_CONTEXT, max_tokens=700, temperature=0.0, validate=_sql_problem)
    raw = comp.text.strip()
    if raw.upper().startswith("CANNOT_ANSWER"):
        reason = raw.split(":", 1)[1].strip() if ":" in raw else "Please ask a question related to NovaMart's orders, revenue, delivery, reviews, customers, payments, or sellers."
        raise CannotAnswerError(reason)
    sql = clean_sql(raw)
    cache_put(key, "sql", sql)
    return SQLResult(sql, comp.provider, round(time.monotonic() - t0, 2), key)


def repair_sql(question: str, bad_sql: str, error: str, filter_note: str = "") -> SQLResult:
    prompt = (
        f"Business question: {question}\nThis SQLite query failed:\n{bad_sql}\nError: {error}\n"
        f"Return a corrected SQLite query only."
    )
    if filter_note:
        prompt += f"\nActive filters: {filter_note}"
    t0 = time.monotonic()
    comp = complete(prompt, SCHEMA_CONTEXT, max_tokens=700, temperature=0.0, validate=_sql_problem)
    fixed_sql = clean_sql(comp.text)
    key = sql_cache_key(question, filter_note)
    cache_put(key, "sql", fixed_sql)
    return SQLResult(fixed_sql, comp.provider, round(time.monotonic() - t0, 2), key)


def deterministic_summary(df: pd.DataFrame, question: str) -> str:
    if df.empty:
        return "No rows returned."

    def fmt(v):
        if pd.isna(v):
            return "—"
        if pd.api.types.is_integer(v):
            return f"{int(v):,}"
        if pd.api.types.is_float(v):
            return f"{float(v):,.2f}"
        return str(v)

    label_cols = df.select_dtypes(exclude="number").columns.tolist()
    num_cols = df.select_dtypes(include="number").columns.tolist()
    lines = [f"**Executive summary for:** *{question}*", ""]
    if len(df) == 1:
        parts = [f"**{c}**: {fmt(df.iloc[0][c])}" for c in df.columns]
        return "\n".join(lines + ["- " + " • ".join(parts)])
    for i, (_, row) in enumerate(df.head(6).iterrows()):
        lab = " / ".join(str(row[c]) for c in label_cols) or f"Row {i + 1}"
        vals = ", ".join(f"{c}: {fmt(row[c])}" for c in num_cols)
        lines.append(f"- **{lab}** — {vals}")
    if len(df) > 6:
        lines.append(f"- …and **{len(df) - 6}** more rows in the breakdown table below.")
    return "\n".join(lines)


def _split_heading(raw_text: str, fallback: str) -> tuple[str, str]:
    """Extract optional leading `HEADING: ...` line produced by NARRATIVE_PROMPT."""
    text = (raw_text or "").strip()
    m = re.match(r"^(?:\*\*)?HEADING(?:\*\*)?\s*:\s*(.+?)\s*(?:\r?\n+|$)", text, flags=re.I)
    if m:
        heading = m.group(1).strip().strip('"').strip("*").strip()
        body = text[m.end() :].strip()
        if heading and body:
            return heading, body
    return fallback.strip(), text


def generate_narrative_with_heading(
    df: pd.DataFrame, question: str, use_llm: bool = True
) -> tuple[str, str, str]:
    """Returns (brief, brief_source, corrected_heading). Costs 0 extra API calls."""
    fallback_q = re.sub(r"\s+", " ", question.strip())
    if not use_llm or not ai_configured() or df.empty:
        return deterministic_summary(df, fallback_q), "Built-in summary", fallback_q
    head = df.head(15)
    table = head.to_markdown(index=False)
    prompt_hash = hashlib.md5(NARRATIVE_PROMPT.encode()).hexdigest()[:6]
    key = _key("brief", prompt_hash, _norm(question), hashlib.md5(table.encode()).hexdigest())
    hit = cache_get(key)
    if hit:
        heading, body = _split_heading(hit, fallback_q)
        return body, "cache", heading
    trunc = f" (top {len(head)} of {len(df)} rows)" if len(df) > len(head) else ""
    try:
        comp = complete(
            NARRATIVE_PROMPT.format(question=question, table=table, trunc_note=trunc),
            None,
            max_tokens=550,
            temperature=0.2,
        )
        cache_put(key, "brief", comp.text)
        heading, body = _split_heading(comp.text, fallback_q)
        return body, comp.provider, heading
    except AIUnavailable:
        return deterministic_summary(df, fallback_q), "Built-in summary", fallback_q


def generate_narrative(df: pd.DataFrame, question: str, use_llm: bool = True) -> tuple[str, str]:
    brief, source, _ = generate_narrative_with_heading(df, question, use_llm=use_llm)
    return brief, source
