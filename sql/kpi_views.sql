-- NovaMart Analytics Co-Pilot v2 — Analytical Views
-- Five approved read-only views (delivered orders only, Sep 2016 – Aug 2018):
--   1. vw_orders       : 1 row per delivered order (revenue, delivery, reviews)
--   2. vw_order_items  : 1 row per line item (product category & seller detail)
--   3. vw_customer_rfm : 1 row per customer (all-time RFM with fixed 1 / 2 / 3+ bands)
--   4. vw_payments     : 1 row per payment record (payment type & installments)
--   5. vw_sellers      : 1 row per seller (all-time SLA, volume, revenue, reviews)

DROP VIEW IF EXISTS vw_sellers;
DROP VIEW IF EXISTS vw_payments;
DROP VIEW IF EXISTS vw_customer_rfm;
DROP VIEW IF EXISTS vw_orders;
DROP VIEW IF EXISTS vw_order_items;

-- ---------------------------------------------------------------------------
-- 1. Item grain: one row per order line.
-- Use COUNT(DISTINCT order_id) when counting orders here.
-- ---------------------------------------------------------------------------
CREATE VIEW vw_order_items AS
SELECT
    o.order_id,
    c.customer_unique_id,
    c.customer_state,
    oi.seller_id,
    s.seller_state,
    p.product_category_name                               AS category,
    DATE(o.order_purchase_timestamp)                      AS order_date,
    STRFTIME('%Y-%m', o.order_purchase_timestamp)         AS order_month,
    oi.price                                              AS item_price,
    oi.freight_value                                      AS freight_value,
    ROUND(oi.price + oi.freight_value, 2)                 AS gross_revenue,
    ROUND(oi.freight_value / NULLIF(oi.price, 0) * 100, 2) AS freight_pct_of_price
FROM orders o
JOIN customers   c  ON o.customer_id = c.customer_id
JOIN order_items oi ON o.order_id    = oi.order_id
JOIN products    p  ON oi.product_id = p.product_id
LEFT JOIN sellers s ON oi.seller_id  = s.seller_id
WHERE o.order_status = 'delivered';

-- ---------------------------------------------------------------------------
-- 2. Order grain: one row per delivered order. Safe to COUNT(*) and AVG().
-- ---------------------------------------------------------------------------
CREATE VIEW vw_orders AS
WITH item_totals AS (
    SELECT
        order_id,
        COUNT(*)           AS item_count,
        SUM(price)         AS items_revenue,
        SUM(freight_value) AS freight_total
    FROM order_items
    GROUP BY order_id
)
SELECT
    o.order_id,
    c.customer_unique_id,
    c.customer_state,
    DATE(o.order_purchase_timestamp)                      AS order_date,
    STRFTIME('%Y-%m', o.order_purchase_timestamp)         AS order_month,
    t.item_count,
    ROUND(t.items_revenue, 2)                             AS items_revenue,
    ROUND(t.freight_total, 2)                             AS freight_total,
    ROUND(t.items_revenue + t.freight_total, 2)           AS gross_revenue,
    CASE
        WHEN o.order_delivered_customer_date IS NULL THEN NULL
        WHEN DATE(o.order_delivered_customer_date) <= DATE(o.order_estimated_delivery_date) THEN 1
        ELSE 0
    END                                                   AS is_on_time,
    CAST(JULIANDAY(DATE(o.order_delivered_customer_date))
       - JULIANDAY(DATE(o.order_estimated_delivery_date)) AS INTEGER) AS delay_days,
    CAST(JULIANDAY(DATE(o.order_delivered_customer_date))
       - JULIANDAY(DATE(o.order_purchase_timestamp)) AS INTEGER)      AS delivery_days,
    r.review_score,
    r.ai_complaint_tag
FROM orders o
JOIN customers   c ON o.customer_id = c.customer_id
JOIN item_totals t ON o.order_id    = t.order_id
LEFT JOIN order_reviews r ON o.order_id = r.order_id
WHERE o.order_status = 'delivered';

-- ---------------------------------------------------------------------------
-- 3. Customer RFM (all-time): fixed frequency bands because ~97% ordered once.
-- ---------------------------------------------------------------------------
CREATE VIEW vw_customer_rfm AS
WITH base AS (
    SELECT
        customer_unique_id,
        CAST(JULIANDAY((SELECT MAX(order_date) FROM vw_orders))
           - JULIANDAY(MAX(order_date)) AS INTEGER)       AS recency_days,
        COUNT(*)                                          AS frequency,
        ROUND(SUM(gross_revenue), 2)                      AS monetary
    FROM vw_orders
    GROUP BY customer_unique_id
),
scored AS (
    SELECT
        *,
        NTILE(4) OVER (ORDER BY recency_days DESC)        AS r_score,
        CASE WHEN frequency = 1 THEN 1
             WHEN frequency = 2 THEN 2
             ELSE 3 END                                   AS f_score,
        NTILE(4) OVER (ORDER BY monetary ASC)             AS m_score
    FROM base
)
SELECT
    *,
    (r_score + f_score + m_score)                         AS total_rfm_score,
    CASE WHEN frequency > 1 THEN 1 ELSE 0 END             AS is_repeat_customer,
    CASE
        WHEN f_score >= 2 AND r_score >= 3 AND m_score >= 3 THEN 'Champions'
        WHEN f_score >= 2                                    THEN 'Loyal Repeat'
        WHEN r_score >= 3 AND m_score >= 3                   THEN 'New High Value'
        WHEN r_score <= 2 AND m_score >= 3                   THEN 'At-Risk High Value'
        WHEN r_score >= 3                                    THEN 'New Low Value'
        ELSE                                                      'Lapsed Low Value'
    END                                                   AS customer_segment
FROM scored;

-- ---------------------------------------------------------------------------
-- 4. Payments grain: one row per payment record on delivered orders.
-- ---------------------------------------------------------------------------
CREATE VIEW vw_payments AS
SELECT
    op.order_id,
    c.customer_state,
    DATE(o.order_purchase_timestamp)                      AS order_date,
    STRFTIME('%Y-%m', o.order_purchase_timestamp)         AS order_month,
    op.payment_sequential,
    op.payment_type,
    op.payment_installments,
    ROUND(op.payment_value, 2)                            AS payment_value
FROM order_payments op
JOIN orders    o ON op.order_id   = o.order_id
JOIN customers c ON o.customer_id = c.customer_id
WHERE o.order_status = 'delivered';

-- ---------------------------------------------------------------------------
-- 5. Seller rollup (all-time): SLA, volume, revenue, and review performance.
-- ---------------------------------------------------------------------------
CREATE VIEW vw_sellers AS
WITH seller_orders AS (
    SELECT DISTINCT
        oi.seller_id,
        o.order_id,
        CASE
            WHEN o.order_delivered_customer_date IS NULL THEN NULL
            WHEN DATE(o.order_delivered_customer_date) <= DATE(o.order_estimated_delivery_date) THEN 1
            ELSE 0
        END AS is_on_time,
        CAST(JULIANDAY(DATE(o.order_delivered_customer_date))
           - JULIANDAY(DATE(o.order_estimated_delivery_date)) AS INTEGER) AS delay_days,
        r.review_score
    FROM order_items oi
    JOIN orders o ON oi.order_id = o.order_id
    LEFT JOIN order_reviews r ON o.order_id = r.order_id
    WHERE o.order_status = 'delivered'
),
seller_rev AS (
    SELECT
        oi.seller_id,
        COUNT(*) AS items_sold,
        ROUND(SUM(oi.price + oi.freight_value), 2) AS gross_revenue,
        ROUND(AVG(oi.price), 2) AS avg_item_price
    FROM order_items oi
    JOIN orders o ON oi.order_id = o.order_id
    WHERE o.order_status = 'delivered'
    GROUP BY oi.seller_id
),
seller_sla AS (
    SELECT
        seller_id,
        COUNT(*) AS orders,
        ROUND(AVG(is_on_time) * 100, 2) AS on_time_pct,
        ROUND(AVG(delay_days), 2) AS avg_delay_days,
        ROUND(AVG(review_score), 2) AS avg_review_score
    FROM seller_orders
    GROUP BY seller_id
)
SELECT
    s.seller_id,
    s.seller_city,
    s.seller_state,
    sa.orders,
    sr.items_sold,
    sr.gross_revenue,
    sr.avg_item_price,
    sa.on_time_pct,
    sa.avg_delay_days,
    sa.avg_review_score
FROM sellers s
JOIN seller_rev sr ON s.seller_id = sr.seller_id
JOIN seller_sla sa ON s.seller_id = sa.seller_id;
