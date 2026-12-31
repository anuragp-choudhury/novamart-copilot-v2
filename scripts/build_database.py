"""
Atomic SQLite database builder for NovaMart Co-Pilot v2.

Loads Olist CSVs (orders, items, customers, products, translations, reviews, payments, sellers),
preserves existing AI complaint tags, builds 12 targeted indexes, creates 5 analytical views
from `sql/kpi_views.sql`, runs ANALYZE, and atomically swaps the DB into place.

Looks for CSVs in `./data/` first, falling back to `../ecommerce-genai-copilot/data/` so the
original dataset does not need to be duplicated on disk.

Usage:
    python scripts/build_database.py
    python scripts/build_database.py --views-only
    python scripts/build_database.py --tag 200
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
LOCAL_DATA = ROOT / "data"
SIBLING_DATA = ROOT.parent / "ecommerce-genai-copilot" / "data"
DB_PATH = ROOT / "ecommerce.db"
VIEWS_SQL = ROOT / "sql" / "kpi_views.sql"

TAGS = ["Late Delivery", "Damaged/Defective", "Wrong Item", "Seller/Support Issue", "Other"]
TAG_MODEL = os.environ.get("GEMINI_TAG_MODEL", "gemini-2.5-flash-lite")
TAG_BATCH = 100
TAG_PAUSE_SEC = 8

INDEX_STATEMENTS = [
    "CREATE INDEX IF NOT EXISTS ix_orders_status ON orders(order_status)",
    "CREATE INDEX IF NOT EXISTS ix_orders_cust ON orders(customer_id)",
    "CREATE INDEX IF NOT EXISTS ix_orders_purchase ON orders(order_purchase_timestamp)",
    "CREATE INDEX IF NOT EXISTS ix_items_order ON order_items(order_id)",
    "CREATE INDEX IF NOT EXISTS ix_items_product ON order_items(product_id)",
    "CREATE INDEX IF NOT EXISTS ix_items_seller ON order_items(seller_id)",
    "CREATE INDEX IF NOT EXISTS ix_cust_id ON customers(customer_id)",
    "CREATE INDEX IF NOT EXISTS ix_cust_state ON customers(customer_state)",
    "CREATE INDEX IF NOT EXISTS ix_prod_id ON products(product_id)",
    "CREATE INDEX IF NOT EXISTS ix_rev_order ON order_reviews(order_id)",
    "CREATE INDEX IF NOT EXISTS ix_pay_order ON order_payments(order_id)",
    "CREATE INDEX IF NOT EXISTS ix_sellers_id ON sellers(seller_id)",
]


def resolve_data_dir() -> Path:
    env_dir = os.environ.get("NOVAMART_DATA_DIR")
    if env_dir and Path(env_dir).is_dir():
        return Path(env_dir)
    if (LOCAL_DATA / "olist_orders_dataset.csv").exists():
        return LOCAL_DATA
    if (SIBLING_DATA / "olist_orders_dataset.csv").exists():
        return SIBLING_DATA
    sys.exit(
        "Could not locate Olist CSV files. Place them in `data/` or set NOVAMART_DATA_DIR."
    )


def _read_existing_tags(db_path: Path) -> dict[str, str]:
    if not db_path.exists():
        return {}
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
            old = pd.read_sql_query(
                "SELECT review_id, ai_complaint_tag FROM order_reviews WHERE ai_complaint_tag IS NOT NULL",
                conn,
            )
        return dict(zip(old["review_id"], old["ai_complaint_tag"])) if not old.empty else {}
    except Exception:
        return {}


def _apply_indexes_and_views(conn: sqlite3.Connection) -> dict[str, int]:
    for stmt in INDEX_STATEMENTS:
        conn.execute(stmt)
    conn.executescript(VIEWS_SQL.read_text(encoding="utf-8"))
    conn.execute("ANALYZE")
    counts = {}
    for view in ("vw_orders", "vw_order_items", "vw_customer_rfm", "vw_payments", "vw_sellers"):
        counts[view] = conn.execute(f"SELECT COUNT(*) FROM {view}").fetchone()[0]
    return counts


def build_atomic_db() -> None:
    data_dir = resolve_data_dir()
    print(f"1. Reading CSVs from: {data_dir}")

    orders = pd.read_csv(
        data_dir / "olist_orders_dataset.csv",
        usecols=[
            "order_id",
            "customer_id",
            "order_status",
            "order_purchase_timestamp",
            "order_delivered_customer_date",
            "order_estimated_delivery_date",
        ],
    )
    items = pd.read_csv(
        data_dir / "olist_order_items_dataset.csv",
        usecols=["order_id", "order_item_id", "product_id", "seller_id", "price", "freight_value"],
    )
    customers = pd.read_csv(
        data_dir / "olist_customers_dataset.csv",
        usecols=["customer_id", "customer_unique_id", "customer_city", "customer_state"],
    )
    products = pd.read_csv(
        data_dir / "olist_products_dataset.csv",
        usecols=["product_id", "product_category_name"],
    )
    translations = pd.read_csv(data_dir / "product_category_name_translation.csv", encoding="utf-8-sig")
    reviews = pd.read_csv(
        data_dir / "olist_order_reviews_dataset.csv",
        usecols=["review_id", "order_id", "review_score", "review_comment_message", "review_creation_date"],
    )
    payments = pd.read_csv(
        data_dir / "olist_order_payments_dataset.csv",
        usecols=["order_id", "payment_sequential", "payment_type", "payment_installments", "payment_value"],
    )
    sellers = pd.read_csv(
        data_dir / "olist_sellers_dataset.csv",
        usecols=["seller_id", "seller_city", "seller_state"],
    )

    products = products.merge(translations, on="product_category_name", how="left")
    products["product_category_name"] = products["product_category_name_english"].fillna("unknown")
    products = products.drop(columns=["product_category_name_english"])

    reviews = (
        reviews.sort_values("review_creation_date", kind="stable")
        .drop_duplicates("order_id", keep="last")
        .copy()
    )
    reviews["ai_complaint_tag"] = None

    tag_map = _read_existing_tags(DB_PATH)
    if tag_map:
        reviews["ai_complaint_tag"] = reviews["review_id"].map(tag_map)
        print(f"   Preserved {reviews['ai_complaint_tag'].notna().sum():,} existing AI tags.")

    tmp_path = DB_PATH.with_suffix(".db.tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    print("2. Building tables, 12 indexes, and 5 analytical views in temporary DB...")
    t0 = time.monotonic()
    try:
        conn = sqlite3.connect(tmp_path)
        try:
            orders.to_sql("orders", conn, if_exists="replace", index=False)
            items.to_sql("order_items", conn, if_exists="replace", index=False)
            customers.to_sql("customers", conn, if_exists="replace", index=False)
            products.to_sql("products", conn, if_exists="replace", index=False)
            reviews.to_sql("order_reviews", conn, if_exists="replace", index=False)
            payments.to_sql("order_payments", conn, if_exists="replace", index=False)
            sellers.to_sql("sellers", conn, if_exists="replace", index=False)
            counts = _apply_indexes_and_views(conn)
            conn.commit()
        finally:
            conn.close()
        os.replace(tmp_path, DB_PATH)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    dt = time.monotonic() - t0
    print(f"3. Atomic swap complete in {dt:.1f}s -> {DB_PATH}")
    for view, n in counts.items():
        print(f"   {view:16s}: {n:,} rows")


def apply_views_only() -> None:
    print("Applying indexes, kpi_views.sql, and ANALYZE...")
    with sqlite3.connect(DB_PATH) as conn:
        counts = _apply_indexes_and_views(conn)
    for view, n in counts.items():
        print(f"   {view:16s}: {n:,} rows")


def _extract_wait_seconds(err_text: str, attempt: int) -> tuple[float, bool]:
    if re.search(r"PerDay|per.?day|free-models-per-day|daily\s+(?:quota|limit)", err_text, re.I):
        return 0.0, True
    m = re.search(r"retry(?:Delay| in)[\s\"':=]+([\d.]+)\s*s", err_text, re.I)
    if m:
        return min(max(float(m.group(1)) + 1.0, 5.0), 120.0), False
    return min(20.0 * (attempt + 1), 90.0), False


def tag_negative_reviews(limit: int | None = None) -> None:
    from google import genai
    from google.genai import types

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        sys.exit("Set GEMINI_API_KEY environment variable to run tagging.")
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=30_000))

    with sqlite3.connect(DB_PATH) as conn:
        sql = (
            """
            SELECT review_id, review_comment_message FROM order_reviews
            WHERE review_score <= 2 AND ai_complaint_tag IS NULL
              AND review_comment_message IS NOT NULL AND TRIM(review_comment_message) != ''
            ORDER BY review_id
            """
            + (f" LIMIT {int(limit)}" if limit else "")
        )
        todo = pd.read_sql_query(sql, conn)

    if todo.empty:
        print("No untagged low-star reviews with comments.")
        return

    print(f"Tagging {len(todo):,} reviews with {TAG_MODEL} (Ctrl+C safe; saved per batch)...")
    for i in range(0, len(todo), TAG_BATCH):
        records = todo.iloc[i : i + TAG_BATCH].to_dict(orient="records")
        prompt = (
            "Classify each customer review (Portuguese) into EXACTLY ONE of: "
            + ", ".join(TAGS)
            + '. Return a JSON array of objects with keys "review_id" and "tag".\nReviews:\n'
            + json.dumps(records, ensure_ascii=False)
        )
        out = None
        for attempt in range(4):
            try:
                resp = client.models.generate_content(
                    model=TAG_MODEL,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.0,
                        thinking_config=types.ThinkingConfig(thinking_budget=0),
                    ),
                )
                out = json.loads(resp.text)
                break
            except Exception as e:
                wait, is_daily = _extract_wait_seconds(str(e), attempt)
                if is_daily:
                    print("   Daily quota exhausted. Re-run later to resume.")
                    return
                print(f"   Batch {i // TAG_BATCH + 1} failed ({type(e).__name__}); retry in {wait:.0f}s")
                time.sleep(wait)
        if out is None:
            print("   Stopping for now. Re-run to resume.")
            return

        valid_ids = {r["review_id"] for r in records}
        updates = [
            (t["tag"] if t.get("tag") in TAGS else "Other", t["review_id"])
            for t in out
            if isinstance(t, dict) and t.get("review_id") in valid_ids
        ]
        with sqlite3.connect(DB_PATH) as conn:
            conn.executemany("UPDATE order_reviews SET ai_complaint_tag = ? WHERE review_id = ?", updates)
            conn.commit()
        print(f"   Saved {min(i + TAG_BATCH, len(todo)):,}/{len(todo):,}")
        if i + TAG_BATCH < len(todo):
            time.sleep(TAG_PAUSE_SEC)
    print("Tagging complete.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", help="number of reviews to tag, or 'all'")
    ap.add_argument("--views-only", action="store_true", help="only re-apply indexes, views, and ANALYZE")
    args = ap.parse_args()

    if args.views_only:
        apply_views_only()
    else:
        build_atomic_db()
    if args.tag:
        tag_negative_reviews(None if args.tag == "all" else int(args.tag))
