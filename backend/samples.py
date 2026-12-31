"""
Curated, pre-verified stakeholder questions for NovaMart Analytics Co-Pilot v2.
Zero LLM calls required — instant answers even when free-tier API quotas are exhausted.
"""
from __future__ import annotations

import re
import textwrap

STATE_NAMES: dict[str, str] = {
    "AC": "Acre",
    "AL": "Alagoas",
    "AM": "Amazonas",
    "AP": "Amapá",
    "BA": "Bahia",
    "CE": "Ceará",
    "DF": "Distrito Federal",
    "ES": "Espírito Santo",
    "GO": "Goiás",
    "MA": "Maranhão",
    "MG": "Minas Gerais",
    "MS": "Mato Grosso do Sul",
    "MT": "Mato Grosso",
    "PA": "Pará",
    "PB": "Paraíba",
    "PE": "Pernambuco",
    "PI": "Piauí",
    "PR": "Paraná",
    "RJ": "Rio de Janeiro",
    "RN": "Rio Grande do Norte",
    "RO": "Rondônia",
    "RR": "Roraima",
    "RS": "Rio Grande do Sul",
    "SC": "Santa Catarina",
    "SE": "Sergipe",
    "SP": "São Paulo",
    "TO": "Tocantins",
}


def format_state(code: str) -> str:
    if not code or code == "All States":
        return "All States"
    name = STATE_NAMES.get(code)
    return f"{code} — {name}" if name else code


def scoped(view: str, state: str | None = None, year: str | None = None) -> str:
    clauses = []
    if state and state != "All States":
        if not re.fullmatch(r"[A-Z]{2}", state):
            raise ValueError("Invalid state code")
        clauses.append(f"customer_state = '{state}'")
    if year and year != "All Years":
        if not re.fullmatch(r"\d{4}", year):
            raise ValueError("Invalid year")
        clauses.append(f"STRFTIME('%Y', order_date) = '{year}'")
    return view if not clauses else f"(SELECT * FROM {view} WHERE {' AND '.join(clauses)})"


SAMPLES: list[dict] = [
    {
        "id": "monthly_revenue",
        "category": "Revenue & Growth",
        "question": "How is monthly revenue trending?",
        "all_time_only": False,
        "requires_tags": False,
        "sql": """
            SELECT order_month, COUNT(*) AS orders, ROUND(SUM(gross_revenue), 2) AS revenue
            FROM {orders}
            GROUP BY order_month
            ORDER BY order_month
        """,
    },
    {
        "id": "top_states_revenue",
        "category": "Revenue & Growth",
        "question": "Which 10 states bring in the most revenue and AOV?",
        "all_time_only": False,
        "requires_tags": False,
        "sql": """
            SELECT customer_state, COUNT(*) AS orders,
                   ROUND(SUM(gross_revenue), 2) AS revenue,
                   ROUND(AVG(gross_revenue), 2) AS avg_order_value
            FROM {orders}
            GROUP BY customer_state
            ORDER BY revenue DESC
            LIMIT 10
        """,
    },
    {
        "id": "top_categories_revenue",
        "category": "Revenue & Growth",
        "question": "Which 10 product categories generate the most revenue?",
        "all_time_only": False,
        "requires_tags": False,
        "sql": """
            SELECT category,
                   COUNT(DISTINCT order_id) AS orders,
                   ROUND(SUM(gross_revenue), 2) AS revenue,
                   ROUND(AVG(item_price), 2) AS avg_item_price
            FROM {items}
            GROUP BY category
            ORDER BY revenue DESC
            LIMIT 10
        """,
    },
    {
        "id": "shipping_burden",
        "category": "Delivery & Operations",
        "question": "Which 10 product categories have the highest shipping cost %?",
        "all_time_only": False,
        "requires_tags": False,
        "sql": """
            SELECT category, COUNT(DISTINCT order_id) AS orders,
                   ROUND(SUM(item_price), 2) AS product_revenue,
                   ROUND(SUM(freight_value) / NULLIF(SUM(item_price), 0) * 100, 2) AS freight_pct_of_price
            FROM {items}
            GROUP BY category
            HAVING COUNT(DISTINCT order_id) >= 50
            ORDER BY freight_pct_of_price DESC
            LIMIT 10
        """,
    },
    {
        "id": "worst_otd_states",
        "category": "Delivery & Operations",
        "question": "Which 10 states have the lowest on-time delivery rate?",
        "all_time_only": False,
        "requires_tags": False,
        "sql": """
            SELECT customer_state, COUNT(*) AS orders,
                   ROUND(AVG(is_on_time) * 100, 2) AS otd_pct,
                   ROUND(AVG(delay_days), 2) AS avg_delay_days
            FROM {orders}
            GROUP BY customer_state
            HAVING COUNT(*) >= 100
            ORDER BY otd_pct ASC, avg_delay_days DESC
            LIMIT 10
        """,
    },
    {
        "id": "lateness_vs_reviews",
        "category": "Delivery & Operations",
        "question": "How does delivery lateness affect customer review scores?",
        "all_time_only": False,
        "requires_tags": False,
        "sql": """
            SELECT CASE WHEN delay_days <= 0 THEN '1. On time or early'
                        WHEN delay_days <= 3 THEN '2. 1-3 days late'
                        WHEN delay_days <= 7 THEN '3. 4-7 days late'
                        ELSE '4. 8+ days late' END AS delivery_status,
                   COUNT(*) AS orders,
                   ROUND(AVG(review_score), 2) AS avg_review_score,
                   ROUND(AVG(review_score <= 2) * 100, 2) AS low_score_pct
            FROM {orders}
            WHERE delay_days IS NOT NULL AND review_score IS NOT NULL
            GROUP BY 1 ORDER BY 1
        """,
    },
    {
        "id": "repeat_customers",
        "category": "Customers & Retention",
        "question": "How many customers come back to place repeat orders?",
        "all_time_only": True,
        "requires_tags": False,
        "sql": """
            SELECT CASE WHEN frequency = 1 THEN '1 order (one-time)'
                        WHEN frequency = 2 THEN '2 orders'
                        ELSE '3+ orders' END AS order_frequency,
                   COUNT(*) AS customers,
                   ROUND(COUNT(*) * 100.0 / NULLIF(SUM(COUNT(*)) OVER (), 0), 2) AS pct_of_customers,
                   ROUND(SUM(monetary), 2) AS total_revenue
            FROM vw_customer_rfm
            GROUP BY 1 ORDER BY 1
        """,
    },
    {
        "id": "customer_segments",
        "category": "Customers & Retention",
        "question": "Show customer count and revenue by RFM segment.",
        "all_time_only": True,
        "requires_tags": False,
        "sql": """
            SELECT customer_segment, COUNT(*) AS customers,
                   ROUND(SUM(monetary), 2) AS total_revenue,
                   ROUND(AVG(monetary), 2) AS avg_spend_per_customer
            FROM vw_customer_rfm
            GROUP BY customer_segment
            ORDER BY total_revenue DESC
        """,
    },
    {
        "id": "payment_methods",
        "category": "Payments & Installments",
        "question": "How do customers pay? Revenue share by payment method.",
        "all_time_only": False,
        "requires_tags": False,
        "sql": """
            SELECT REPLACE(payment_type, '_', ' ') AS payment_method,
                   COUNT(DISTINCT order_id) AS orders,
                   ROUND(SUM(payment_value), 2) AS total_payment_value,
                   ROUND(AVG(payment_installments), 2) AS avg_installments
            FROM {payments}
            GROUP BY payment_type
            ORDER BY total_payment_value DESC
        """,
    },
    {
        "id": "installment_behavior",
        "category": "Payments & Installments",
        "question": "How does credit card revenue vary by installment count?",
        "all_time_only": False,
        "requires_tags": False,
        "sql": """
            SELECT CASE WHEN payment_installments = 1 THEN '01x (paid in full)'
                        WHEN payment_installments BETWEEN 2 AND 3 THEN '02-03x'
                        WHEN payment_installments BETWEEN 4 AND 6 THEN '04-06x'
                        WHEN payment_installments BETWEEN 7 AND 10 THEN '07-10x'
                        ELSE '11+ installments' END AS installment_band,
                   COUNT(*) AS payments,
                   ROUND(SUM(payment_value), 2) AS total_payment_value,
                   ROUND(AVG(payment_value), 2) AS avg_payment_value
            FROM {payments}
            WHERE payment_type = 'credit_card' AND payment_installments > 0
            GROUP BY 1 ORDER BY 1
        """,
    },
    {
        "id": "top_sellers_states",
        "category": "Sellers & Marketplace",
        "question": "Which seller states drive the most marketplace revenue?",
        "all_time_only": True,
        "requires_tags": False,
        "sql": """
            SELECT seller_state,
                   COUNT(*) AS sellers,
                   SUM(orders) AS total_orders,
                   ROUND(SUM(gross_revenue), 2) AS revenue,
                   ROUND(AVG(on_time_pct), 2) AS avg_on_time_pct
            FROM vw_sellers
            GROUP BY seller_state
            HAVING COUNT(*) >= 10
            ORDER BY revenue DESC
            LIMIT 10
        """,
    },
    {
        "id": "seller_sla_leaders",
        "category": "Sellers & Marketplace",
        "question": "Top 10 high-volume sellers by on-time delivery & reviews",
        "all_time_only": True,
        "requires_tags": False,
        "sql": """
            SELECT SUBSTR(seller_id, 1, 8) || '… (' || seller_state || ')' AS seller,
                   orders,
                   ROUND(gross_revenue, 2) AS revenue,
                   on_time_pct,
                   avg_review_score
            FROM vw_sellers
            WHERE orders >= 150
            ORDER BY on_time_pct DESC, avg_review_score DESC
            LIMIT 10
        """,
    },
    {
        "id": "complaint_tags",
        "category": "Customers & Retention",
        "question": "What do unhappy customers complain about? (AI-tagged sample)",
        "all_time_only": False,
        "requires_tags": True,
        "sql": """
            SELECT COALESCE(ai_complaint_tag, 'Not tagged yet') AS complaint_category,
                   COUNT(*) AS low_star_orders,
                   ROUND(SUM(gross_revenue), 2) AS revenue_at_risk
            FROM {orders}
            WHERE review_score <= 2
            GROUP BY 1 ORDER BY low_star_orders DESC
        """,
    },
]

SAMPLES_BY_ID: dict[str, dict] = {s["id"]: s for s in SAMPLES}
SAMPLES_BY_Q: dict[str, dict] = {s["question"]: s for s in SAMPLES}

STARTER_PROMPTS: list[str] = [
    "Which 5 product categories generate the most revenue?",
    "Compare payment methods by average order value",
    "Which seller states have the lowest on-time rate?",
    "Monthly on-time delivery rate trend",
]


def render_sample_sql(sample: dict, state: str | None = None, year: str | None = None) -> str:
    return textwrap.dedent(
        sample["sql"].format(
            orders=scoped("vw_orders", state, year),
            items=scoped("vw_order_items", state, year),
            payments=scoped("vw_payments", state, year),
        )
    ).strip()
