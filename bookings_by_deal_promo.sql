-- =============================================================================
-- Bookings ARR by Deal, with Promotion Duration
--
-- Deal-level companion to bookings_by_sales_team.sql. Same filters, FX and
-- Commissionable ARR split logic; one row per opportunity. ARR_USD is the sum
-- of the opp's included splits (admin-team splits excluded), so the total ties
-- to bookings_by_sales_team.sql.
--
-- Promotion duration:
--   BC contract lines are entered at close with a future STARTING_DATE for
--   promo deals. PROMO_MONTHS = months from close (ESTIMATED_CLOSE_DATE) to the
--   earliest positive-amount contract line start, floored at 0. NULL when no
--   promotion or no BC lines yet. DAYS_CLOSE_TO_START is shown for all deals.
-- =============================================================================

WITH

fx_aud(mon, rate) AS (
    SELECT * FROM VALUES
        ('01', 1.4358), ('02', 1.4056), ('03', 1.4056),
        ('04', 1.3888), ('05', 1.3888), ('06', 1.3888),
        ('07', 1.3888), ('08', 1.3900)
    AS t(mon, rate)
),

fx_bc AS (
    SELECT CURRENCY_CODE AS currency,
           TO_CHAR(STARTING_DATE, 'YYYY-MM') AS month_key,
           EXCHANGE_RATE AS rate
    FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CURRENCY_EXCHANGE_RATE
    WHERE CURRENCY_CODE <> 'AUD'
),

nm(src, tgt) AS (
    SELECT * FROM VALUES
        ('Community Team',       'Community'),
        ('APAC - Australia',     'Australia'),
        ('APAC - Asia',          'Asia'),
        ('Retail - Enterprise',  'Retailer - Enterprise'),
        ('Retail - Mid Market',  'Retailer - Mid Market'),
        ('SS - Analytics Ent',   'SS - Analytics Enterprise'),
        ('SS - Analytics Mid',   'SS - Analytics Mid Market')
    AS t(src, tgt)
),

-- First billable contract line start per opportunity (BC)
bc_start AS (
    SELECT SALESFORCE_OPPORTUNITY_ID AS opp_id,
           MIN(STARTING_DATE)        AS first_line_start,
           LISTAGG(DISTINCT CONTRACT_NUMBER, ', ') AS contract_numbers
    FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CONTRACT_LINE
    WHERE LINE_AMOUNT_EXCLUDING_TAX > 0
    GROUP BY SALESFORCE_OPPORTUNITY_ID
),

-- Split-level USD ARR (same logic as bookings_by_sales_team.sql)
base AS (
    SELECT
        d.OPP_ID,
        d.MONTH_CLOSED,
        o.ESTIMATED_CLOSE_DATE::DATE                   AS close_date,
        d.ACCOUNT_NAME,
        d.OPPORTUNITY_NAME,
        d.PRODUCT_CODES,
        d.CURRENCY_CODE,
        NULLIF(TRIM(d.PROMOTION), '')                  AS promotion,
        COALESCE(nm.tgt, os.EMPLOYEE_REPORTING_GROUP)  AS sales_team,
        os.SPLIT_PERCENTAGE,
        (CASE
            WHEN d.CURRENCY_CODE = 'AUD'
            THEN d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE / fa.rate
            WHEN d.CURRENCY_CODE <> 'USD' AND fb.rate IS NOT NULL
            THEN d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE * fb.rate
            ELSE d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE
        END) * os.SPLIT_PERCENTAGE / 100               AS arr_usd
    FROM PROD_PROVISIONING.REVENUE_OPERATIONS_SHARE.DEALS_DATA d
    JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os
        ON  os.OPPORTUNITY_ID = d.OPP_ID
        AND os.OPPORTUNITY_SPLIT_TYPE = 'Commissionable ARR'
    JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o
        ON o.OPPORTUNITY_ID = d.OPP_ID
    LEFT JOIN fx_aud fa
        ON  d.CURRENCY_CODE = 'AUD'
        AND fa.mon = SUBSTR(d.MONTH_CLOSED, 6, 2)
    LEFT JOIN fx_bc fb
        ON  fb.currency = d.CURRENCY_CODE
        AND fb.month_key = d.MONTH_CLOSED
    LEFT JOIN nm
        ON nm.src = os.EMPLOYEE_REPORTING_GROUP
    WHERE d.DEAL_STAGE = 'Closed Won'
        AND d.MONTH_CLOSED >= '2026-01'
        AND COALESCE(o.OPPORTUNITY_TYPE, '') <> 'Rate Reduction'
        AND COALESCE(d.BOOKING, '') <> 'Other'
        AND NOT (COALESCE(d.BOOKING, '') = ''
                 AND d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE < 0)
        AND os.EMPLOYEE_REPORTING_GROUP NOT IN
            ('Do Not Report', 'System Admin', 'Customer Success', 'Revenue Recovery')
)

SELECT
    b.OPP_ID,
    b.MONTH_CLOSED,
    b.close_date,
    b.ACCOUNT_NAME,
    b.OPPORTUNITY_NAME,
    b.PRODUCT_CODES,
    b.CURRENCY_CODE,
    LISTAGG(DISTINCT b.sales_team || ' (' || b.SPLIT_PERCENTAGE || '%)', ', ')
        WITHIN GROUP (ORDER BY b.sales_team || ' (' || b.SPLIT_PERCENTAGE || '%)')
                                                       AS sales_teams,
    ROUND(SUM(b.arr_usd), 2)                           AS arr_usd,
    b.promotion,
    IFF(b.promotion IS NOT NULL, 'Y', 'N')             AS promo_flag,
    bs.contract_numbers,
    bs.first_line_start,
    DATEDIFF(day, b.close_date, bs.first_line_start)   AS days_close_to_start,
    CASE WHEN b.promotion IS NOT NULL AND bs.first_line_start IS NOT NULL
         THEN GREATEST(0, ROUND(DATEDIFF(day, b.close_date, bs.first_line_start) / 30.4, 1))
    END                                                AS promo_months
FROM base b
LEFT JOIN bc_start bs
    ON bs.opp_id = b.OPP_ID
GROUP BY
    b.OPP_ID, b.MONTH_CLOSED, b.close_date, b.ACCOUNT_NAME, b.OPPORTUNITY_NAME,
    b.PRODUCT_CODES, b.CURRENCY_CODE, b.promotion,
    bs.contract_numbers, bs.first_line_start
ORDER BY b.MONTH_CLOSED, arr_usd DESC;
