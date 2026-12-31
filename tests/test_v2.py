import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import llm_engine as engine  # noqa: E402
from backend.samples import SAMPLES, format_state, render_sample_sql  # noqa: E402
from backend.server import (  # noqa: E402
    AnalyzeRequest,
    _list_samples_sync,
    _load_kpis_sync,
    _load_meta_sync,
    _run_analysis_sync,
    app,
)


class TestV2DatabaseAndSamples(unittest.TestCase):
    def test_five_views_indexes_and_stats_exist(self):
        conn = sqlite3.connect(f"file:{engine.DB_PATH}?mode=ro", uri=True)
        try:
            objs = dict(conn.execute("SELECT name, type FROM sqlite_master").fetchall())
            for view in ("vw_orders", "vw_order_items", "vw_customer_rfm", "vw_payments", "vw_sellers"):
                self.assertEqual(objs.get(view), "view", f"Missing view: {view}")
            indexes = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")]
            self.assertGreaterEqual(len(indexes), 10)
            self.assertIn("sqlite_stat1", objs)
        finally:
            conn.close()

    def test_all_non_tagged_samples_execute(self):
        for s in SAMPLES:
            if s["requires_tags"]:
                continue
            for st_code, yr in ((None, None), ("SP", "2018")):
                sql = render_sample_sql(s, st_code, yr)
                self.assertTrue(engine.is_safe_sql(sql), f"Unsafe sample: {s['id']}")
                df = engine.run_query(sql)
                self.assertFalse(df.empty, f"Empty result for {s['id']} ({st_code}/{yr})")

    def test_authorizer_blocks_base_tables_and_sqlite_master(self):
        for blocked in (
            "SELECT * FROM orders LIMIT 1",
            "SELECT * FROM order_payments LIMIT 1",
            "SELECT * FROM sellers LIMIT 1",
            "SELECT * FROM sqlite_master",
        ):
            with self.assertRaises(sqlite3.DatabaseError):
                engine.run_query(blocked)

    def test_state_formatting(self):
        self.assertEqual(format_state("SP"), "SP — São Paulo")
        self.assertEqual(format_state("All States"), "All States")


class TestV2LLMEngine(unittest.TestCase):
    def setUp(self):
        self._orig_transport = engine._transport
        self._orig_cache = engine.CACHE_PATH
        self._tmp = tempfile.TemporaryDirectory()
        engine.CACHE_PATH = Path(self._tmp.name) / "cache.sqlite"
        engine.configure("fake-gemini", "fake-openrouter")

    def tearDown(self):
        engine._transport = self._orig_transport
        engine.CACHE_PATH = self._orig_cache
        engine._providers = None
        self._tmp.cleanup()

    def test_atomic_bucket_concurrency(self):
        b = engine._Bucket(rpm=60, burst=1)
        wins = []
        lock = threading.Lock()

        def worker():
            if b.try_acquire(max_wait=0.0) == 0.0:
                with lock:
                    wins.append(1)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(wins), 1)

    def test_gemini_thought_parts_stripped(self):
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "parts": [
                                    {"text": "thinking garbage SELECT 999", "thought": True},
                                    {"text": "SELECT COUNT(*) FROM vw_orders"},
                                ]
                            },
                        }
                    ]
                },
            )

        engine._transport = httpx.MockTransport(handler)
        p = engine.Provider("Gemini test", "gemini", "gemini-2.5-flash", 10)
        self.assertEqual(engine._call_gemini(p, "hi", None, 100, 0.0), "SELECT COUNT(*) FROM vw_orders")

    def test_openrouter_reasoning_only_and_http200_429(self):
        def h1(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"role": "assistant", "content": None, "reasoning": "..."}}
                    ]
                },
            )

        engine._transport = httpx.MockTransport(h1)
        p = engine.Provider("OR test", "openrouter", "openrouter/free", 12)
        with self.assertRaises(engine.ProviderError) as ctx:
            engine._call_openrouter(p, "hi", None, 100, 0.0)
        self.assertEqual(ctx.exception.kind, "empty")

        def h2(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"error": {"code": "429", "message": "Rate limit exceeded"}})

        engine._transport = httpx.MockTransport(h2)
        with self.assertRaises(engine.ProviderError) as ctx2:
            engine._call_openrouter(p, "hi", None, 100, 0.0)
        self.assertEqual(ctx2.exception.kind, "rate_limit")

    def test_retry_hint_accuracy(self):
        reset_s = int(time.time()) + 50
        r1 = httpx.Response(429, headers={"x-ratelimit-reset": str(reset_s)}, text="rate limit")
        hint1, daily1 = engine._retry_hint(r1)
        self.assertGreater(hint1, 35)
        self.assertFalse(daily1)
        r2 = httpx.Response(429, text='{"error":{"message":"Throttled. See daily tips."}}')
        _, daily2 = engine._retry_hint(r2)
        self.assertFalse(daily2)
        r3 = httpx.Response(429, text='{"error":{"message":"free-models-per-day exceeded"}}')
        _, daily3 = engine._retry_hint(r3)
        self.assertTrue(daily3)

    def test_clean_sql_preamble_and_trailing_prose(self):
        self.assertEqual(
            engine.clean_sql("Here is SQL with rounding:\nSELECT ROUND(AVG(review_score),2) FROM vw_orders; Extra text"),
            "SELECT ROUND(AVG(review_score),2) FROM vw_orders",
        )


class TestV2BackendAndFrontendAssets(unittest.TestCase):
    def test_frontend_files_and_routes_registered(self):
        self.assertTrue((ROOT / "frontend" / "index.html").exists())
        self.assertTrue((ROOT / "frontend" / "styles.css").exists())
        self.assertTrue((ROOT / "frontend" / "app.js").exists())
        route_paths = {getattr(r, "path", "") for r in app.routes}
        for expected in ("/", "/api/health", "/api/meta", "/api/kpis", "/api/samples", "/api/ai/status", "/api/analyze", "/api/export/csv", "/assets"):
            self.assertIn(expected, route_paths)

    def test_meta_kpis_samples_and_analysis(self):
        meta = _load_meta_sync()
        self.assertEqual(len(meta["states"]), 27)
        self.assertEqual(len(meta["views"]), 5)

        kpis = _load_kpis_sync("SP", "2018")
        self.assertTrue(kpis["filtered"])
        self.assertGreater(kpis["orders"]["value"], 0)
        self.assertGreater(len(kpis["orders"]["spark"]), 0)

        samples = _list_samples_sync()
        self.assertGreaterEqual(len(samples["samples"]), 10)
        self.assertFalse(any(s["id"] == "complaint_tags" for s in samples["samples"]))

        status, body = _run_analysis_sync(
            AnalyzeRequest(
                question="How do customers pay? Revenue share by payment method.",
                mode="sample",
                sample_id="payment_methods",
                state="SP",
                year="2018",
                use_ai_brief=False,
            )
        )
        self.assertEqual(status, 200, body)
        self.assertFalse(body["empty"])
        self.assertGreaterEqual(len(body["rows"]), 2)
        self.assertIn("São Paulo", body["scope_label"])

        rfm_status, rfm_body = _run_analysis_sync(
            AnalyzeRequest(
                question="Show customer count and revenue by RFM segment.",
                mode="sample",
                sample_id="customer_segments",
                state="SP",
                year="2018",
                use_ai_brief=False,
            )
        )
        self.assertEqual(rfm_status, 200)
        self.assertTrue(rfm_body["all_time_only"])
        self.assertTrue(any("all-time" in w.lower() for w in rfm_body["warnings"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
