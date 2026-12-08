import streamlit as st
import pandas as pd
import numpy as np
import altair as alt
from snowflake.snowpark.context import get_active_session

session = get_active_session()

st.set_page_config(page_title="Bookings Forecast", layout="wide")

# ============================================================================
# Sidebar
# ============================================================================
st.sidebar.title("Bookings Forecast")
page = st.sidebar.radio("Navigate", ["Forecast Overview", "Team Breakdown", "Target Practice", "Model Health",
                                     "Lead Source", "Pipeline Health (In Dev)"])

# ============================================================================
# Revenue Recovery (included on every page)
# Bookings logic below excludes split team 'Revenue Recovery'; RR is added back from the
# REVENUE_RETENTION_SEMANTIC semantic view (deals selling a 1P RR product; 3P divested). RR
# history is too sparse to model, so the finance plan is RR's forecast: 2026 from ANAPLAN_2026_BACKUP
# (no RR team loaded as of Nov 2026, so RR adds $0), 2027 from the ALIX_PLAN_2027 RR row.
# ============================================================================
RR_SV = "PROD_PROVISIONING.FINANCE_SHARE.REVENUE_RETENTION_SEMANTIC"
RR_TYPES = "('1P', 'Both')"
RR_TEAM = 'Revenue Recovery'
PLAN_2026_VERSION = '2026 Budget'  # ANAPLAN_2026_BACKUP version used for the 2026 plan/budget
PRED_COLS = ['PREDICTED_ARR', 'ETS_PRED', 'PROPHET_PRED', 'XGBOOST_PRED', 'SMLY_PRED', 'LGBM_V2_PIPE_PRED']
# One-time manual forecast adjustments by month (Joel, 2026-12-01: data gap, Dec 2026 +$1.88M)
MANUAL_ADJ = {'2026-12': 1_880_000.0}
MANUAL_ADJ_TEAM = 'Manual Adjustment'
# Revenue Recovery budget for months where the Anaplan 2026 Budget has no RR line (Joel, 2026-12-03:
# use the RR finance forecast so the budget KPIs compare like for like). 2027 plan includes RR.
RR_BUDGET_ADJ = {'2026-11': 1_000_000.0, '2026-12': 1_880_000.0}
# Lead source groups shared by the Lead Source and Pipeline Health pages (DEALS_DATA.LEAD_SOURCE_CATEGORY_1/2)
LEAD_SOURCES = ['Outbound', 'Inbound', 'Community', 'Channel', 'Internal Referral', 'External Referral',
                'Campaign / Add-on']

def lead_source_sql(a='d'):
    return f"""CASE WHEN {a}.LEAD_SOURCE_CATEGORY_1 IN ('Inbound', 'Website Plus') THEN 'Inbound'
                WHEN {a}.LEAD_SOURCE_CATEGORY_1 = 'Outbound' THEN 'Outbound'
                WHEN {a}.LEAD_SOURCE_CATEGORY_1 = 'Internal Referral' THEN 'Internal Referral'
                WHEN {a}.LEAD_SOURCE_CATEGORY_1 = 'External Referral' AND {a}.LEAD_SOURCE_CATEGORY_2 = 'Channel' THEN 'Channel'
                WHEN {a}.LEAD_SOURCE_CATEGORY_1 = 'External Referral' THEN 'External Referral'
                WHEN {a}.LEAD_SOURCE_CATEGORY_1 = 'Community' THEN 'Community'
                WHEN {a}.LEAD_SOURCE_CATEGORY_1 = 'Other' THEN 'Campaign / Add-on'
                ELSE 'Unknown' END"""

@st.cache_data(ttl=600)
def load_rr_bookings():
    # Won RR bookings by close date (semantic view metric REVENUE_RECOVERY_BOOKINGS, deal level)
    return session.sql(f"""
        SELECT MONTH_CLOSED, ESTIMATED_CLOSE_DATE::date AS CLOSE_DATE,
               REVENUE_RECOVERY_BOOKINGS::FLOAT AS ARR_USD, OPPORTUNITY_COUNT AS BOOKINGS
        FROM SEMANTIC_VIEW(
            {RR_SV}
            METRICS DEALS.REVENUE_RECOVERY_BOOKINGS, DEALS.OPPORTUNITY_COUNT
            DIMENSIONS DEALS.MONTH_CLOSED, DEALS.ESTIMATED_CLOSE_DATE
            WHERE DEALS.BOOKING = 'Booking' AND DEALS.REVENUE_RECOVERY_TYPE IN {RR_TYPES}
              AND DEALS.MONTH_CLOSED >= '2022-01'
        )
        WHERE MONTH_CLOSED <= TO_CHAR(CURRENT_DATE(), 'YYYY-MM')
    """).to_pandas()

@st.cache_data(ttl=3600)
def load_rr_plan():
    # RR plan by month: 2026 = ANAPLAN_2026_BACKUP teams named like 'Recovery'; 2027 = ALIX RR row
    return session.sql(f"""
        SELECT TO_CHAR(a.FORECAST_DATE, 'YYYY-MM') AS MONTH, SUM(a.ARR_BOOKINGS_AMOUNT)::FLOAT AS PLAN_ARR
        FROM PROD_PROVISIONING.FINANCE_SHARE.ANAPLAN_2026_BACKUP a
        JOIN PROD_PROVISIONING.ANAPLAN.SALES_TEAM st ON st.SALES_TEAM_KEY = a.SALES_TEAM_KEY
        WHERE a.VERSIONS_PLANNING = '{PLAN_2026_VERSION}' AND st.SALES_TEAM_NAME ILIKE '%recovery%'
            AND a.FORECAST_DATE < '2027-01-01'
        GROUP BY 1
        UNION ALL
        SELECT TO_CHAR(DATE, 'YYYY-MM'), SUM(CLOSED_ARR)::FLOAT
        FROM PROD_PROVISIONING.FINANCE_SHARE.ALIX_PLAN_2027 WHERE SALES_TEAM = '{RR_TEAM}' GROUP BY 1
    """).to_pandas()

@st.cache_data(ttl=600)
def load_rr_pipeline():
    # Open RR pipeline in the Open Pipeline shape (semantic view PIPELINE_ARR / PIPELINE_OPP_COUNT)
    return session.sql(f"""
        SELECT OPPORTUNITY_STAGE AS DEAL_STAGE,
            CASE WHEN ESTIMATED_CLOSE_DATE < CURRENT_DATE() THEN 'Past Due'
                 WHEN ESTIMATED_CLOSE_DATE <= LAST_DAY(CURRENT_DATE()) THEN 'This Month'
                 WHEN ESTIMATED_CLOSE_DATE <= LAST_DAY(DATEADD('month', 1, CURRENT_DATE())) THEN 'Next Month'
                 ELSE 'Later' END AS CLOSE_WINDOW,
            CASE WHEN DATEDIFF('day', DEAL_CREATED_DATE, CURRENT_DATE()) <= 14 THEN '0-14d'
                 WHEN DATEDIFF('day', DEAL_CREATED_DATE, CURRENT_DATE()) <= 30 THEN '15-30d'
                 WHEN DATEDIFF('day', DEAL_CREATED_DATE, CURRENT_DATE()) <= 90 THEN '31-90d'
                 WHEN DATEDIFF('day', DEAL_CREATED_DATE, CURRENT_DATE()) <= 180 THEN '91-180d'
                 ELSE '180d+' END AS AGE_BUCKET,
            SUM(PIPELINE_OPP_COUNT) AS DEAL_COUNT,
            SUM(PIPELINE_ARR)::FLOAT AS PIPELINE_ARR,
            SUM(PIPELINE_OPP_COUNT * DATEDIFF('day', DEAL_CREATED_DATE, CURRENT_DATE()))
                / NULLIF(SUM(PIPELINE_OPP_COUNT), 0) AS AVG_AGE_DAYS
        FROM SEMANTIC_VIEW(
            {RR_SV}
            METRICS DEALS.PIPELINE_ARR, DEALS.PIPELINE_OPP_COUNT
            DIMENSIONS DEALS.OPPORTUNITY_STAGE, DEALS.ESTIMATED_CLOSE_DATE, DEALS.DEAL_CREATED_DATE
            WHERE DEALS.BOOKING = 'Pipeline' AND DEALS.REVENUE_RECOVERY_TYPE IN {RR_TYPES}
        )
        GROUP BY 1, 2, 3
    """).to_pandas()

def rr_month_arr():
    return load_rr_bookings().groupby('MONTH_CLOSED')['ARR_USD'].sum()

def rr_plan_month():
    return load_rr_plan().groupby('MONTH')['PLAN_ARR'].sum()

def add_rr_forecast(df):
    # RR plan added to the aggregate ML forecast (and each model's prediction), plus an RR team row
    df = df.copy()
    if len(df) == 0:
        return df
    month = pd.to_datetime(df['PERIOD_DATE'].astype(str).str.strip('"')).dt.strftime('%Y-%m')
    rr = month.map(rr_plan_month()).fillna(0.0)
    is_agg = df['GRAIN'] == 'aggregate'
    for c in PRED_COLS:
        if c in df.columns:
            df.loc[is_agg, c] = df.loc[is_agg, c] + rr[is_agg]
    rr_rows = df.loc[is_agg, ['RUN_DATE', 'PERIOD_DATE', 'HORIZON']].copy()
    rr_rows['GRAIN'] = 'team'
    rr_rows['SEGMENT'] = RR_TEAM
    rr_rows['PREDICTED_ARR'] = rr[is_agg].values
    adj = month.map(MANUAL_ADJ).fillna(0.0)
    for c in PRED_COLS:
        if c in df.columns:
            df.loc[is_agg, c] = df.loc[is_agg, c] + adj[is_agg]
    adj_rows = df.loc[is_agg & (adj != 0), ['RUN_DATE', 'PERIOD_DATE', 'HORIZON']].copy()
    adj_rows['GRAIN'] = 'team'
    adj_rows['SEGMENT'] = MANUAL_ADJ_TEAM
    adj_rows['PREDICTED_ARR'] = adj[is_agg & (adj != 0)].values
    return pd.concat([df, rr_rows, adj_rows], ignore_index=True)

# ============================================================================
# Data loading (cached)
# ============================================================================
@st.cache_data(ttl=3600)
def load_forecast():
    return add_rr_forecast(session.sql("""
        SELECT * FROM FORECAST_RESULTS
        WHERE RUN_DATE = (SELECT MAX(RUN_DATE) FROM FORECAST_RESULTS)
        ORDER BY GRAIN, SEGMENT, PERIOD_DATE
    """).to_pandas())

@st.cache_data(ttl=3600)
def load_actuals():
    # Ex-RR bookings (split-weighted) + RR from the semantic view
    ex_rr = session.sql("""
        WITH fx AS (
            SELECT CURRENCY_CODE AS currency, TO_CHAR(STARTING_DATE, 'YYYY-MM') AS month_key, 1 / EXCHANGE_RATE AS rate
            FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CURRENCY_EXCHANGE_RATE
        ),
        nm(src, tgt) AS (
            SELECT * FROM VALUES
                ('Community Team','Community'),('APAC - Australia','Australia'),('APAC - Asia','Asia'),
                ('Retail - Enterprise','Retailer - Enterprise'),('Retail - Mid Market','Retailer - Mid Market'),
                ('SS - Analytics Ent','SS - Analytics Enterprise'),('SS - Analytics Mid','SS - Analytics Mid Market')
            AS t(src, tgt)
        )
        SELECT d.MONTH_CLOSED, SUM(
            (CASE WHEN d.CURRENCY_CODE IN ('AUD','CAD','EUR')
                  THEN d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE / f.rate
                  ELSE d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE END)
            * os.SPLIT_PERCENTAGE / 100
        ) AS ARR_USD
        FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
        JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os
            ON os.OPPORTUNITY_ID = d.OPP_ID AND os.OPPORTUNITY_SPLIT_TYPE = 'Commissionable ARR'
        JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o
            ON o.OPPORTUNITY_ID = d.OPP_ID
        LEFT JOIN fx f ON f.currency = d.CURRENCY_CODE AND f.month_key = d.MONTH_CLOSED
        LEFT JOIN nm ON nm.src = os.EMPLOYEE_REPORTING_GROUP
        WHERE d.DEAL_STAGE = 'Closed Won'
            AND d.MONTH_CLOSED >= '2024-01'
            AND d.MONTH_CLOSED <= TO_CHAR(CURRENT_DATE(), 'YYYY-MM')
            AND COALESCE(o.OPPORTUNITY_TYPE, '') <> 'Rate Reduction'
            AND COALESCE(d.BOOKING, '') <> 'Other'
            AND NOT (COALESCE(d.BOOKING, '') = '' AND d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE < 0)
            AND os.EMPLOYEE_REPORTING_GROUP NOT IN
                ('Do Not Report', 'System Admin', 'Customer Success', 'Revenue Recovery')
        GROUP BY 1 ORDER BY 1
    """).to_pandas()
    current_month = pd.Timestamp.today().strftime('%Y-%m')
    rr = rr_month_arr()
    rr = rr[(rr.index >= '2024-01') & (rr.index <= current_month)]
    out = ex_rr.set_index('MONTH_CLOSED')['ARR_USD'].astype(float).add(rr, fill_value=0)
    return out.rename('ARR_USD').rename_axis('MONTH_CLOSED').reset_index().sort_values('MONTH_CLOSED')

@st.cache_data(ttl=3600)
def load_team_actuals():
    # Same bookings logic as load_actuals, by team, for the prior 12 complete months; RR as its own team.
    # Team mapping must match FORECAST_PIPELINE_RUN so every actual lands on a forecast team.
    ex_rr = session.sql("""
        WITH fx AS (
            SELECT CURRENCY_CODE AS currency, TO_CHAR(STARTING_DATE, 'YYYY-MM') AS month_key, 1 / EXCHANGE_RATE AS rate
            FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CURRENCY_EXCHANGE_RATE
        ),
        nm(src, tgt) AS (
            SELECT * FROM VALUES
                ('Community Team','Community'),('APAC - Australia','Australia'),('APAC - Asia','Asia'),
                ('Retail - Enterprise','Retailer - Enterprise'),('Retail - Mid Market','Retailer - Mid Market'),
                ('SS - Analytics Ent','SS - Analytics Enterprise'),('SS - Analytics Mid','SS - Analytics Mid Market'),
                ('SS - Mid Market','SS - Emerging and Small'),('SS - Europe','Europe Sales')
            AS t(src, tgt)
        )
        SELECT COALESCE(nm.tgt, os.EMPLOYEE_REPORTING_GROUP) AS SEGMENT, d.MONTH_CLOSED, SUM(
            (CASE WHEN d.CURRENCY_CODE IN ('AUD','CAD','EUR')
                  THEN d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE / f.rate
                  ELSE d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE END)
            * os.SPLIT_PERCENTAGE / 100
        ) AS ARR_USD
        FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
        JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os
            ON os.OPPORTUNITY_ID = d.OPP_ID AND os.OPPORTUNITY_SPLIT_TYPE = 'Commissionable ARR'
        JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o
            ON o.OPPORTUNITY_ID = d.OPP_ID
        LEFT JOIN fx f ON f.currency = d.CURRENCY_CODE AND f.month_key = d.MONTH_CLOSED
        LEFT JOIN nm ON nm.src = os.EMPLOYEE_REPORTING_GROUP
        WHERE d.DEAL_STAGE = 'Closed Won'
            AND d.MONTH_CLOSED >= TO_CHAR(DATEADD(month, -12, CURRENT_DATE()), 'YYYY-MM')
            AND d.MONTH_CLOSED <  TO_CHAR(CURRENT_DATE(), 'YYYY-MM')
            AND COALESCE(o.OPPORTUNITY_TYPE, '') <> 'Rate Reduction'
            AND COALESCE(d.BOOKING, '') <> 'Other'
            AND NOT (COALESCE(d.BOOKING, '') = '' AND d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE < 0)
            AND os.EMPLOYEE_REPORTING_GROUP NOT IN
                ('Do Not Report', 'System Admin', 'Customer Success', 'Revenue Recovery')
        GROUP BY 1, 2 ORDER BY 1, 2
    """).to_pandas()
    today = pd.Timestamp.today().normalize().replace(day=1)
    start, end = (today - pd.DateOffset(months=12)).strftime('%Y-%m'), today.strftime('%Y-%m')
    rr = rr_month_arr()
    rr = rr[(rr.index >= start) & (rr.index < end)]
    rr_rows = pd.DataFrame({'SEGMENT': RR_TEAM, 'MONTH_CLOSED': rr.index, 'ARR_USD': rr.values})
    return pd.concat([ex_rr, rr_rows], ignore_index=True)

@st.cache_data(ttl=3600)
def load_surge_alerts():
    # Pipeline surge alert: teams whose deals (leads) created in the last complete month exceed
    # 1.5x their 6-month average (min 20/month). Backtest: flagged team-months ran ~20% under
    # the ML forecast at 1-3 month horizons. Leads lead opportunities by ~1 month (e.g. the
    # Jul-2026 UNFI load for Community). Team mapping matches FORECAST_PIPELINE_RUN.
    return session.sql("""
        WITH nm(src, tgt) AS (
            SELECT * FROM VALUES
                ('Community Team','Community'),('APAC - Australia','Australia'),('APAC - Asia','Asia'),
                ('Retail - Enterprise','Retailer - Enterprise'),('Retail - Mid Market','Retailer - Mid Market'),
                ('SS - Analytics Ent','SS - Analytics Enterprise'),('SS - Analytics Mid','SS - Analytics Mid Market'),
                ('SS - Mid Market','SS - Emerging and Small'),('SS - Europe','Europe Sales')
            AS t(src, tgt)
        ),
        ref AS (SELECT DATE_TRUNC('month', DATEADD(month, -1, CURRENT_DATE()))::DATE AS m),
        d AS (
            SELECT DEAL_ID, DATE_TRUNC('month', DEAL_CREATED_DATE)::DATE AS m, PRIMARY_CAMPAIGN_NAME, DEAL_CREATED_DATE,
                   COALESCE(EMPLOYEE_REPORTING_GROUP, REPORTING_GROUP_PROXY) AS grp
            FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA
            WHERE DEAL_CREATED_DATE >= DATEADD(month, -6, CURRENT_DATE())
        ),
        t AS (
            SELECT COALESCE(nm.tgt, d.grp) AS TEAM, d.*
            FROM d LEFT JOIN nm ON nm.src = d.grp
            WHERE COALESCE(d.grp, '') NOT IN ('', 'Do Not Report', 'System Admin', 'Customer Success', 'Revenue Recovery')
        ),
        s AS (
            SELECT t.TEAM,
                   COUNT(DISTINCT IFF(t.m = ref.m, t.DEAL_ID, NULL)) AS LAST_MONTH,
                   COUNT(DISTINCT IFF(t.m BETWEEN DATEADD(month, -5, ref.m) AND ref.m, t.DEAL_ID, NULL)) / 6 AS AVG_6M
            FROM t, ref GROUP BY 1
        ),
        camp AS (
            SELECT t.TEAM, COALESCE(t.PRIMARY_CAMPAIGN_NAME, '(no campaign)') AS CAMPAIGN,
                   COUNT(DISTINCT t.DEAL_ID) AS N, MIN(t.DEAL_CREATED_DATE)::DATE AS FIRST_LOADED
            FROM t, ref WHERE t.m = ref.m GROUP BY 1, 2
            QUALIFY ROW_NUMBER() OVER (PARTITION BY t.TEAM ORDER BY N DESC) <= 3
        )
        SELECT s.TEAM, (SELECT m FROM ref) AS REF_MONTH, s.LAST_MONTH, ROUND(s.AVG_6M)::INT AS AVG_6M,
               ROUND(s.LAST_MONTH / NULLIF(s.AVG_6M, 0), 2) AS RATIO,
               LISTAGG(c.CAMPAIGN || ' (' || c.N || ', from ' || TO_CHAR(c.FIRST_LOADED, 'Mon DD') || ')', '; ')
                   WITHIN GROUP (ORDER BY c.N DESC) AS TOP_CAMPAIGNS
        FROM s LEFT JOIN camp c ON c.TEAM = s.TEAM
        WHERE s.LAST_MONTH > 1.5 * s.AVG_6M AND s.AVG_6M >= 20
        GROUP BY 1, 2, 3, 4, 5
        ORDER BY RATIO DESC
    """).to_pandas()

@st.cache_data(ttl=3600)
def load_team_budget():
    # Budget by forecast team and month: 2026 = ANAPLAN_2026_BACKUP (PLAN_2026_VERSION), 2027+ = ALIX_PLAN_2027.
    # Same sources as the main-page budget KPI; team names mapped to FORECAST_PIPELINE_RUN teams
    # (SS - Mid Market rolls into SS - Emerging and Small, as in the pipeline).
    tb = session.sql(f"""
        WITH bm(src, tgt) AS (
            SELECT * FROM VALUES
                ('SS Emerging and Small','SS - Emerging and Small'),('SS Mid Market','SS - Emerging and Small'),
                ('SS - Mid Market','SS - Emerging and Small'),('SS Enterprise','SS - Enterprise'),
                ('SS Europe','Europe Sales'),('Analytics ENT','SS - Analytics Enterprise'),
                ('Analytics Emerging and Small','SS - Analytics Emerging and Small'),('Analytics Europe','SS - Analytics Europe'),
                ('Analytics SMB','SS - Analytics Mid Market'),('Retail Enterprise','Retailer - Enterprise'),
                ('Retail Mid Market','Retailer - Mid Market')
            AS t(src, tgt)
        )
        SELECT COALESCE(bm.tgt, st.SALES_TEAM_NAME) AS TEAM, DATE_TRUNC('month', a.FORECAST_DATE)::DATE AS MONTH,
               SUM(a.ARR_BOOKINGS_AMOUNT)::FLOAT AS BUDGET_ARR
        FROM PROD_PROVISIONING.FINANCE_SHARE.ANAPLAN_2026_BACKUP a
        JOIN PROD_PROVISIONING.ANAPLAN.SALES_TEAM st ON st.SALES_TEAM_KEY = a.SALES_TEAM_KEY
        LEFT JOIN bm ON bm.src = st.SALES_TEAM_NAME
        WHERE a.VERSIONS_PLANNING = '{PLAN_2026_VERSION}' AND a.FORECAST_DATE < '2027-01-01'
        GROUP BY 1, 2
        UNION ALL
        SELECT COALESCE(bm.tgt, p.SALES_TEAM), DATE_TRUNC('month', p.DATE)::DATE, SUM(p.CLOSED_ARR)::FLOAT
        FROM PROD_PROVISIONING.FINANCE_SHARE.ALIX_PLAN_2027 p
        LEFT JOIN bm ON bm.src = p.SALES_TEAM
        GROUP BY 1, 2
    """).to_pandas()
    # Same RR_BUDGET_ADJ as load_budget, as the RR team's budget, so team totals match the main-page budget
    rr = pd.DataFrame({'TEAM': RR_TEAM, 'MONTH': pd.to_datetime([m + '-01' for m in RR_BUDGET_ADJ]).date,
                       'BUDGET_ARR': list(RR_BUDGET_ADJ.values())})
    return pd.concat([tb, rr], ignore_index=True)

@st.cache_data(ttl=3600)
def load_budget():
    # 2026 plan = ANAPLAN_2026_BACKUP (all teams in the version, so any RR line is included),
    # plus RR_BUDGET_ADJ for months with no RR line in Anaplan
    budget = session.sql(f"""
        SELECT TO_CHAR(FORECAST_DATE, 'YYYY-MM') AS MONTH, SUM(ARR_BOOKINGS_AMOUNT)::FLOAT AS BUDGET_ARR
        FROM PROD_PROVISIONING.FINANCE_SHARE.ANAPLAN_2026_BACKUP
        WHERE VERSIONS_PLANNING = '{PLAN_2026_VERSION}'
        GROUP BY 1 ORDER BY 1
    """).to_pandas()
    budget['BUDGET_ARR'] = budget['BUDGET_ARR'] + budget['MONTH'].map(RR_BUDGET_ADJ).fillna(0.0)
    return budget

@st.cache_data(ttl=3600)
def load_plan():
    return session.sql("""
        SELECT TO_CHAR(DATE, 'YYYY-MM') AS MONTH, SUM(CLOSED_ARR)::FLOAT AS PLAN_ARR
        FROM PROD_PROVISIONING.FINANCE_SHARE.ALIX_PLAN_2027
        GROUP BY 1 ORDER BY 1
    """).to_pandas()

@st.cache_data(ttl=3600)
def load_health():
    return session.sql("""
        SELECT * FROM FORECAST_MODEL_HEALTH
        WHERE RUN_DATE = (SELECT MAX(RUN_DATE) FROM FORECAST_MODEL_HEALTH)
    """).to_pandas()

@st.cache_data(ttl=3600)
def load_accuracy():
    return session.sql("""
        SELECT * FROM FORECAST_ACCURACY_SUMMARY
        WHERE SCORED_DATE = (SELECT MAX(SCORED_DATE) FROM FORECAST_ACCURACY_SUMMARY)
        ORDER BY MODEL, HORIZON
    """).to_pandas()

forecast_df = load_forecast()
run_date = forecast_df['RUN_DATE'].iloc[0] if len(forecast_df) > 0 else "N/A"
st.sidebar.caption(f"Last run: {run_date}")
st.sidebar.caption("Revenue Recovery forecasting utilizes Finance forecasting at this time, due to lack of available historic data.")

# ============================================================================
# Month pacing (shared by Forecast Overview and Lead Source)
# ============================================================================
AGE_CLOSE_RATES = {'0-14d': 0.89, '15-30d': 0.80, '31-90d': 0.61, '91-180d': 0.39, '180d+': 0.31}

# Share of open pipeline ARR that books in the CURRENT month, by day-of-month window x close-date
# bucket x deal age. Backtested 2024-01..2026-10 by rebuilding pipeline as-of each day from
# LEAD_OPPORTUNITY_STATUS_HISTORY (open stages) + OPPORTUNITY_FIELD_HISTORY (CloseDate as-of).
# Captures in-month rep book updates: pushes out, losses, past-due resets and pull-ins.
PACING_RATES = {
    'w1': {'This Month': {'0-14d': 0.446, '15-30d': 0.354, '31-90d': 0.251, '91-180d': 0.196, '180d+': 0.204},
           'Past Due':   {'0-14d': 0.289, '15-30d': 0.314, '31-90d': 0.253, '91-180d': 0.102, '180d+': 0.078},
           'Later':      {'0-14d': 0.152, '15-30d': 0.096, '31-90d': 0.047, '91-180d': 0.027, '180d+': 0.015}},
    'w2': {'This Month': {'0-14d': 0.467, '15-30d': 0.357, '31-90d': 0.266, '91-180d': 0.215, '180d+': 0.232},
           'Past Due':   {'0-14d': 0.361, '15-30d': 0.260, '31-90d': 0.289, '91-180d': 0.120, '180d+': 0.084},
           'Later':      {'0-14d': 0.157, '15-30d': 0.088, '31-90d': 0.045, '91-180d': 0.023, '180d+': 0.013}},
    'w3': {'This Month': {'0-14d': 0.449, '15-30d': 0.334, '31-90d': 0.269, '91-180d': 0.230, '180d+': 0.259},
           'Past Due':   {'0-14d': 0.374, '15-30d': 0.208, '31-90d': 0.262, '91-180d': 0.074, '180d+': 0.097},
           'Later':      {'0-14d': 0.140, '15-30d': 0.071, '31-90d': 0.040, '91-180d': 0.018, '180d+': 0.009}},
    'w4': {'This Month': {'0-14d': 0.329, '15-30d': 0.278, '31-90d': 0.239, '91-180d': 0.225, '180d+': 0.224},
           'Past Due':   {'0-14d': 0.301, '15-30d': 0.191, '31-90d': 0.144, '91-180d': 0.061, '180d+': 0.054},
           'Later':      {'0-14d': 0.065, '15-30d': 0.038, '31-90d': 0.019, '91-180d': 0.009, '180d+': 0.005}},
}
WINDOW_LABELS = {'w1': 'Days 1-7', 'w2': 'Days 8-14', 'w3': 'Days 15-21', 'w4': 'Days 22+'}
today_dom = pd.Timestamp.today().day
pacing_window = 'w1' if today_dom <= 7 else 'w2' if today_dom <= 14 else 'w3' if today_dom <= 21 else 'w4'


def holiday_weight(day):
    # Working-day weight for Month Pacing, from 2024-2026 bookings on US holidays vs an average weekday:
    # ~0-20% of normal = off (New Year's Day, MLK, Memorial, July 4, Labor, Thanksgiving, Christmas);
    # ~40-65% = half day (day after Thanksgiving, Christmas Eve). Weekend fixed-date holidays move to
    # the observed Fri/Mon. Presidents Day, Good Friday and Juneteenth book like normal days.
    d = pd.Timestamp(day).normalize()
    y = d.year

    def nth_weekday(month, weekday, n):
        first = pd.Timestamp(y, month, 1)
        return first + pd.Timedelta(days=(weekday - first.dayofweek) % 7 + 7 * (n - 1))

    def observed(month, dom):
        t = pd.Timestamp(y, month, dom)
        return t - pd.Timedelta(days=1) if t.dayofweek == 5 else t + pd.Timedelta(days=1) if t.dayofweek == 6 else t

    last_mon_may = pd.Timestamp(y, 5, 31) - pd.Timedelta(days=(pd.Timestamp(y, 5, 31).dayofweek - 0) % 7)
    thanksgiving = nth_weekday(11, 3, 4)
    off = {observed(1, 1), nth_weekday(1, 0, 3), last_mon_may, observed(7, 4), nth_weekday(9, 0, 1),
           thanksgiving, observed(12, 25)}
    half = {thanksgiving + pd.Timedelta(days=1), pd.Timestamp(y, 12, 24)}
    if d in off:
        return 0.0
    if d in half:
        return 0.5
    return 1.0

# Avg remaining same-month bookings NOT in open pipeline as of end of day N (new deals,
# reopened/non-standard records). Same 2024-01..2026-10 backtest as PACING_RATES; forced
# non-increasing (day 29+ averages skip February).
INCOMING_REMAINING = {
    1: 4694137, 2: 4597215, 3: 4439502, 4: 4288195, 5: 4101700,
    6: 3937067, 7: 3808396, 8: 3665108, 9: 3513460, 10: 3327633,
    11: 3084956, 12: 2924219, 13: 2727617, 14: 2593602, 15: 2437847,
    16: 2272029, 17: 2088739, 18: 1893505, 19: 1761035, 20: 1583877,
    21: 1466765, 22: 1361783, 23: 1229891, 24: 1083254, 25: 1042734,
    26: 926267, 27: 813345, 28: 705577, 29: 705577, 30: 476294, 31: 0,
}

# ============================================================================
# PAGE 1: FORECAST OVERVIEW
# ============================================================================
if page == "Forecast Overview":
    st.title("Forecast Overview")

    agg = forecast_df[forecast_df['GRAIN'] == 'aggregate'].copy()
    actuals = load_actuals()
    budget = load_budget()

    # Metric cards
    if len(agg) > 0:
        current_month = pd.Timestamp.today().strftime('%Y-%m')
        last_month_str = (pd.Timestamp(current_month + '-01') - pd.DateOffset(months=1)).strftime('%Y-%m')
        next_month_str = (pd.Timestamp(current_month + '-01') + pd.DateOffset(months=1)).strftime('%Y-%m')

        # Match forecast rows to current/next month by PERIOD_DATE, not position
        agg['_month_key'] = pd.to_datetime(agg['PERIOD_DATE'].astype(str).str.strip('"')).dt.strftime('%Y-%m')
        this_month_rows = agg[agg['_month_key'] == current_month]
        next_month_rows = agg[agg['_month_key'] == next_month_str]
        agg_from_now = agg[agg['_month_key'] >= current_month].reset_index(drop=True)

        this_month_fc = this_month_rows.iloc[0] if len(this_month_rows) > 0 else agg_from_now.iloc[0] if len(agg_from_now) > 0 else agg.iloc[0]
        next_month_fc = next_month_rows.iloc[0] if len(next_month_rows) > 0 else (agg_from_now.iloc[1] if len(agg_from_now) > 1 else None)
        next_q = agg_from_now.iloc[:3]['PREDICTED_ARR'].sum() if len(agg_from_now) > 0 else agg.iloc[:3]['PREDICTED_ARR'].sum()
        full_year = agg_from_now.iloc[:12]['PREDICTED_ARR'].sum()

        # Last month actual from actuals data
        last_month_actual = actuals[actuals['MONTH_CLOSED'] == last_month_str]['ARR_USD'].sum() if 'ARR_USD' in actuals.columns else 0
        last_month_budget = budget[budget['MONTH'] == last_month_str]['BUDGET_ARR'].sum()

        # Budget for this month and next
        this_month_budget = budget[budget['MONTH'] == current_month]['BUDGET_ARR'].sum()
        next_month_budget = budget[budget['MONTH'] == next_month_str]['BUDGET_ARR'].sum()

        c0, c1, c2, c3, c4 = st.columns(5)
        last_delta = f"{(last_month_actual - last_month_budget) / last_month_budget * 100:+.1f}% vs budget" if last_month_budget > 0 else None
        c0.metric("Last Month", f"${last_month_actual/1e6:.1f}M", delta=last_delta,
                   help=f"{last_month_str} | Budget: ${last_month_budget/1e6:.1f}M")
        this_fc = this_month_fc['PREDICTED_ARR']
        this_delta = f"{(this_fc - this_month_budget) / this_month_budget * 100:+.1f}% vs budget" if this_month_budget > 0 else None
        c1.metric("This Month", f"${this_fc/1e6:.1f}M", delta=this_delta,
                   help=f"{current_month} | Budget: ${this_month_budget/1e6:.1f}M")
        if next_month_fc is not None:
            next_fc = next_month_fc['PREDICTED_ARR']
            next_delta = f"{(next_fc - next_month_budget) / next_month_budget * 100:+.1f}% vs budget" if next_month_budget > 0 else None
            c2.metric("Next Month", f"${next_fc/1e6:.1f}M", delta=next_delta,
                       help=f"{next_month_str} | Budget: ${next_month_budget/1e6:.1f}M")
        c3.metric("Next Quarter", f"${next_q/1e6:.1f}M")
        c4.metric("12-Month Total", f"${full_year/1e6:.1f}M")

    # Combined chart: actuals (rolling 2yr) + forecast (through the forecast horizon) + budget
    current_month = pd.Timestamp.today().strftime('%Y-%m')
    two_years_ago = (pd.Timestamp.today().normalize().replace(day=1) - pd.DateOffset(months=24)).strftime('%Y-%m')
    twelve_months_out = (pd.Timestamp.today().normalize().replace(day=1) + pd.DateOffset(months=12)).strftime('%Y-%m')
    forecast_end = pd.to_datetime(agg['PERIOD_DATE']).max().strftime('%Y-%m') if len(agg) > 0 else twelve_months_out
    chart_end = max(twelve_months_out, forecast_end)

    act_chart = actuals.copy()
    act_chart = act_chart.rename(columns={'ARR_USD': 'ARR'})
    act_chart = act_chart[(act_chart['MONTH_CLOSED'] >= two_years_ago) & (act_chart['MONTH_CLOSED'] < current_month)]
    act_chart['MONTH'] = act_chart['MONTH_CLOSED']
    act_chart['TYPE'] = 'Actual'

    fc_chart = agg[['PERIOD_DATE', 'PREDICTED_ARR']].copy()
    fc_chart = fc_chart.rename(columns={'PREDICTED_ARR': 'ARR'})
    fc_chart['MONTH'] = pd.to_datetime(fc_chart['PERIOD_DATE']).dt.strftime('%Y-%m')
    fc_chart = fc_chart[(fc_chart['MONTH'] >= current_month) & (fc_chart['MONTH'] <= chart_end)]
    fc_chart['TYPE'] = 'ML Forecast'

    budget_chart = budget.copy()
    budget_chart = budget_chart.rename(columns={'BUDGET_ARR': 'ARR', 'MONTH': 'MONTH'})
    budget_chart = budget_chart[(budget_chart['MONTH'] >= two_years_ago) & (budget_chart['MONTH'] <= chart_end)]
    budget_chart['TYPE'] = 'Budget'

    plan_chart = load_plan().rename(columns={'PLAN_ARR': 'ARR'})
    plan_chart = plan_chart[(plan_chart['MONTH'] >= two_years_ago) & (plan_chart['MONTH'] <= chart_end)]
    plan_chart['TYPE'] = 'Plan'

    combined = pd.concat([
        act_chart[['MONTH', 'ARR', 'TYPE']],
        fc_chart[['MONTH', 'ARR', 'TYPE']],
        budget_chart[['MONTH', 'ARR', 'TYPE']],
        plan_chart[['MONTH', 'ARR', 'TYPE']]
    ])
    combined = combined.sort_values('MONTH')

    series = ['Actual', 'ML Forecast', 'Budget', 'Plan']
    chart = alt.Chart(combined).mark_line(point=True).encode(
        x=alt.X('MONTH:O', title='Month', sort=None),
        y=alt.Y('ARR:Q', title='ARR (USD)', axis=alt.Axis(format='$,.0f')),
        color=alt.Color('TYPE:N',
            scale=alt.Scale(domain=series, range=['#4c78a8', '#e45756', '#9ca3af', '#54a24b'])),
        strokeDash=alt.StrokeDash('TYPE:N',
            scale=alt.Scale(domain=series, range=[[0], [5, 3], [3, 2], [1, 2]])),
        tooltip=[alt.Tooltip('MONTH:O', title='Month'), alt.Tooltip('ARR:Q', title='ARR', format='$,.0f'), 'TYPE:N']
    )

    # Light dotted marker at the current month
    now_rule = alt.Chart(pd.DataFrame({'MONTH': [current_month]})).mark_rule(
        strokeDash=[2, 3], color='#9ca3af', opacity=0.7
    ).encode(x=alt.X('MONTH:O', sort=None))
    chart = alt.layer(chart, now_rule).properties(
        width='container', height=400, title='Monthly Bookings ARR: Actual vs ML Forecast vs Plan')

    st.altair_chart(chart, use_container_width=True)
    st.caption("Revenue Recovery forecasting utilizes Finance forecasting at this time, due to lack of available historic data.")

    # ---- Load Pipeline Data (used by Month Pacing and Open Pipeline sections) ----

    @st.cache_data(ttl=600)
    def load_pipeline_scored():
        # Same basis as bookings: Commissionable ARR split %, USD via latest BC FX, same exclusions
        return session.sql("""
            WITH fx AS (
                SELECT CURRENCY_CODE AS currency, 1 / EXCHANGE_RATE AS rate
                FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CURRENCY_EXCHANGE_RATE
                QUALIFY ROW_NUMBER() OVER (PARTITION BY CURRENCY_CODE ORDER BY STARTING_DATE DESC) = 1
            )
            SELECT
                d.DEAL_STAGE,
                CASE WHEN d.ESTIMATED_CLOSE_DATE < CURRENT_DATE() THEN 'Past Due'
                     WHEN d.ESTIMATED_CLOSE_DATE <= LAST_DAY(CURRENT_DATE()) THEN 'This Month'
                     WHEN d.ESTIMATED_CLOSE_DATE <= LAST_DAY(DATEADD('month', 1, CURRENT_DATE())) THEN 'Next Month'
                     ELSE 'Later' END AS close_window,
                CASE WHEN DATEDIFF('day', d.DEAL_CREATED_DATE, CURRENT_DATE()) <= 14 THEN '0-14d'
                     WHEN DATEDIFF('day', d.DEAL_CREATED_DATE, CURRENT_DATE()) <= 30 THEN '15-30d'
                     WHEN DATEDIFF('day', d.DEAL_CREATED_DATE, CURRENT_DATE()) <= 90 THEN '31-90d'
                     WHEN DATEDIFF('day', d.DEAL_CREATED_DATE, CURRENT_DATE()) <= 180 THEN '91-180d'
                     ELSE '180d+' END AS age_bucket,
                COUNT(DISTINCT d.OPP_ID) AS deal_count,
                ROUND(SUM(
                    (CASE WHEN d.CURRENCY_CODE IN ('AUD','CAD','EUR')
                          THEN d.COMMISSIONABLE_ARR / COALESCE(f.rate, 1)
                          ELSE d.COMMISSIONABLE_ARR END)
                    * os.SPLIT_PERCENTAGE / 100
                )) AS pipeline_arr,
                ROUND(AVG(DATEDIFF('day', d.DEAL_CREATED_DATE, CURRENT_DATE()))) AS avg_age_days
            FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
            JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os
                ON os.OPPORTUNITY_ID = d.OPP_ID AND os.OPPORTUNITY_SPLIT_TYPE = 'Commissionable ARR'
            JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o
                ON o.OPPORTUNITY_ID = d.OPP_ID
            LEFT JOIN fx f ON f.currency = d.CURRENCY_CODE
            WHERE d.BOOKING = 'Pipeline'
                AND d.DEAL_TYPE IN ('opportunity from lead', 'direct opportunity')
                AND COALESCE(o.OPPORTUNITY_TYPE, '') <> 'Rate Reduction'
                AND os.EMPLOYEE_REPORTING_GROUP NOT IN
                    ('Do Not Report', 'System Admin', 'Customer Success', 'Revenue Recovery')
            GROUP BY 1, 2, 3
        """).to_pandas()

    pipe = pd.concat([load_pipeline_scored(), load_rr_pipeline()], ignore_index=True)
    pipe['PIPELINE_ARR'] = pipe['PIPELINE_ARR'].astype(float)
    pipe['AVG_AGE_DAYS'] = pipe['AVG_AGE_DAYS'].astype(float)
    this_month_expected = 0
    pacing_pipeline_expected = 0
    pacing_by_window = {}
    if len(pipe) > 0:
        pipe['CLOSE_RATE'] = pipe['AGE_BUCKET'].map(AGE_CLOSE_RATES).fillna(0.3)
        pipe['EXPECTED_ARR'] = pipe['PIPELINE_ARR'] * pipe['CLOSE_RATE']
        rate_bucket = pipe['CLOSE_WINDOW'].map({'This Month': 'This Month', 'Past Due': 'Past Due'}).fillna('Later')
        pipe['MONTH_RATE'] = [PACING_RATES[pacing_window][b].get(a, 0) for b, a in zip(rate_bucket, pipe['AGE_BUCKET'])]
        pipe['MONTH_EXPECTED_ARR'] = pipe['PIPELINE_ARR'] * pipe['MONTH_RATE']
        pacing_by_window = pipe.groupby(rate_bucket)['MONTH_EXPECTED_ARR'].sum().to_dict()
        pacing_pipeline_expected = pipe['MONTH_EXPECTED_ARR'].sum()
        this_month_expected = pacing_by_window.get('This Month', 0)

    # ---- Month Pacing (Burn-Up Chart) ----
    st.subheader("Month Pacing")

    forecast_target = None
    budget_target = None
    if len(agg) > 0:
        current_fc = agg[agg['PERIOD_DATE'].astype(str).str[:7] == current_month]
        if len(current_fc) > 0:
            forecast_target = current_fc.iloc[0]['PREDICTED_ARR']
    budget_row = budget[budget['MONTH'] == current_month]
    if len(budget_row) > 0:
        budget_target = budget_row.iloc[0]['BUDGET_ARR']

    @st.cache_data(ttl=600)
    def load_mtd_daily():
        return session.sql(f"""
            WITH fx AS (
                SELECT CURRENCY_CODE AS currency, TO_CHAR(STARTING_DATE, 'YYYY-MM') AS month_key, 1 / EXCHANGE_RATE AS rate
                FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CURRENCY_EXCHANGE_RATE
            ),
            fx_latest AS (
                -- Current month's BC rate usually isn't loaded in the first days; fall back to latest
                SELECT currency, rate FROM fx
                QUALIFY ROW_NUMBER() OVER (PARTITION BY currency ORDER BY month_key DESC) = 1
            ),
            nm(src, tgt) AS (
                SELECT * FROM VALUES
                    ('Community Team','Community'),('APAC - Australia','Australia'),('APAC - Asia','Asia'),
                    ('Retail - Enterprise','Retailer - Enterprise'),('Retail - Mid Market','Retailer - Mid Market'),
                    ('SS - Analytics Ent','SS - Analytics Enterprise'),('SS - Analytics Mid','SS - Analytics Mid Market')
                AS t(src, tgt)
            )
            SELECT
                d.ESTIMATED_CLOSE_DATE::date AS close_date,
                SUM(
                    (CASE WHEN d.CURRENCY_CODE IN ('AUD','CAD','EUR')
                          THEN d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE / COALESCE(f.rate, fl.rate)
                          ELSE d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE END)
                    * os.SPLIT_PERCENTAGE / 100
                ) AS arr_usd
            FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
            JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os
                ON os.OPPORTUNITY_ID = d.OPP_ID AND os.OPPORTUNITY_SPLIT_TYPE = 'Commissionable ARR'
            JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o
                ON o.OPPORTUNITY_ID = d.OPP_ID
            LEFT JOIN fx f ON f.currency = d.CURRENCY_CODE AND f.month_key = TO_CHAR(d.ESTIMATED_CLOSE_DATE, 'YYYY-MM')
            LEFT JOIN fx_latest fl ON fl.currency = d.CURRENCY_CODE
            LEFT JOIN nm ON nm.src = os.EMPLOYEE_REPORTING_GROUP
            WHERE d.DEAL_STAGE = 'Closed Won'
                AND TO_CHAR(d.ESTIMATED_CLOSE_DATE, 'YYYY-MM') = '{current_month}'
                AND COALESCE(o.OPPORTUNITY_TYPE, '') <> 'Rate Reduction'
                AND COALESCE(d.BOOKING, '') <> 'Other'
                AND NOT (COALESCE(d.BOOKING, '') = '' AND d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE < 0)
                AND os.EMPLOYEE_REPORTING_GROUP NOT IN
                    ('Do Not Report', 'System Admin', 'Customer Success', 'Revenue Recovery')
            GROUP BY 1
            ORDER BY 1
        """).to_pandas()

    mtd = load_mtd_daily()
    rr_mtd = load_rr_bookings()
    rr_mtd = rr_mtd[rr_mtd['MONTH_CLOSED'] == current_month][['CLOSE_DATE', 'ARR_USD']]
    mtd = pd.concat([mtd, rr_mtd]).groupby('CLOSE_DATE', as_index=False)['ARR_USD'].sum()
    mtd['ARR_USD'] = mtd['ARR_USD'].astype(float)

    if len(mtd) > 0 and forecast_target is not None:
        mtd['CLOSE_DATE'] = pd.to_datetime(mtd['CLOSE_DATE'])
        mtd = mtd.sort_values('CLOSE_DATE')
        mtd['CUMULATIVE_ARR'] = mtd['ARR_USD'].cumsum()

        # Build burn-up data
        month_start = pd.Timestamp(current_month + '-01')
        month_end = month_start + pd.offsets.MonthEnd(0)
        today = pd.Timestamp.today().normalize()

        burnup = mtd[['CLOSE_DATE', 'CUMULATIVE_ARR']].copy()
        burnup = burnup.rename(columns={'CLOSE_DATE': 'DATE', 'CUMULATIVE_ARR': 'ARR'})
        # Closed Won deals can carry a close date later this month; show them as booked today
        # so the actual line stops at today instead of running flat to month-end
        burnup['DATE'] = burnup['DATE'].clip(upper=today)
        burnup = burnup.groupby('DATE', as_index=False)['ARR'].max()
        burnup['TYPE'] = 'Actual MTD'

        # Target lines
        target_data = pd.DataFrame({
            'DATE': [month_start, month_end],
            'ARR': [forecast_target, forecast_target],
            'TYPE': ['Forecast', 'Forecast']
        })
        if budget_target:
            budget_line = pd.DataFrame({
                'DATE': [month_start, month_end],
                'ARR': [budget_target, budget_target],
                'TYPE': ['Budget', 'Budget']
            })
            target_data = pd.concat([target_data, budget_line])

        # Historical bookings pattern: average cumulative share of the month's bookings by share of the
        # month's working days completed, 2024-01..2026-11 in 5% steps. Working days = Mon-Fri weighted by
        # holiday_weight() (holidays 0, half days 0.5), so weekends, holidays and the month-end surge line
        # up across months.
        BD_PATTERN_X = [0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45, 0.50,
                        0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95, 1.0]
        BD_PATTERN_Y = [0.0, 0.0307, 0.0605, 0.0908, 0.1235, 0.1642, 0.2073, 0.2446, 0.2842, 0.3221, 0.3731,
                        0.4252, 0.4703, 0.5124, 0.5542, 0.6132, 0.6736, 0.7289, 0.7931, 0.8728, 1.0]
        # Same pattern split by quarter-end months (Mar/Jun/Sep book later) vs the rest. Leave-one-out backtest
        # (35 months): the group curve cuts projection error from 50% of working days on (quarter-end months
        # 8-9% -> 5-7%), but is noisier earlier, so the projection uses the all-months curve until half the
        # month's working days are done, then the group curve.
        QE_MONTHS = (3, 6, 9)
        BD_PATTERN_Y_QE = [0.0, 0.0272, 0.0600, 0.0891, 0.1286, 0.1589, 0.1952, 0.2280, 0.2653, 0.3008, 0.3538,
                           0.3984, 0.4368, 0.4760, 0.5100, 0.5634, 0.6223, 0.6778, 0.7510, 0.8367, 1.0]
        BD_PATTERN_Y_REG = [0.0, 0.0320, 0.0607, 0.0913, 0.1217, 0.1659, 0.2115, 0.2504, 0.2908, 0.3294, 0.3810,
                            0.4344, 0.4818, 0.5250, 0.5696, 0.6288, 0.6901, 0.7453, 0.8077, 0.8852, 1.0]
        group_y = BD_PATTERN_Y_QE if month_start.month in QE_MONTHS else BD_PATTERN_Y_REG

        total_days = (month_end - month_start).days + 1
        pace_dates = pd.date_range(month_start, month_end, freq='D')
        is_bd = np.array([holiday_weight(d) if d.dayofweek < 5 else 0.0 for d in pace_dates])
        total_bd = float(is_bd.sum())
        cum_bd = np.cumsum(is_bd)
        share_by_date = pd.Series(np.interp(cum_bd / total_bd, BD_PATTERN_X, group_y), index=pace_dates)

        # Build pattern pace line scaled to forecast target
        pace_data = pd.DataFrame({
            'DATE': pace_dates,
            'ARR': forecast_target * share_by_date.values,
            'TYPE': 'Bookings Pattern'
        })

        burn_combined = pd.concat([burnup, target_data, pace_data])

        # Projected finish: MTD / historical share after the business days completed through yesterday
        # (today is still in progress). On the first business day, fall back to the share through today.
        mtd_total = mtd['CUMULATIVE_ARR'].iloc[-1]
        days_elapsed = (today - month_start).days + 1
        days_in_month = total_days
        bd_done = float(is_bd[:max(days_elapsed - 1, 0)].sum())
        done_frac = bd_done / total_bd if bd_done > 0 else float(cum_bd[min(days_elapsed, len(cum_bd)) - 1]) / total_bd
        proj_curve = BD_PATTERN_Y if done_frac < 0.5 else group_y
        curve_label = 'all months' if done_frac < 0.5 else \
            ('quarter-end months' if month_start.month in QE_MONTHS else 'non-quarter-end months')
        hist_pct_today = float(np.interp(done_frac, BD_PATTERN_X, proj_curve))
        projected_finish = mtd_total / hist_pct_today if hist_pct_today > 0 else mtd_total
        projected_vs_target = (projected_finish / forecast_target - 1) * 100
        remaining_to_target = forecast_target - mtd_total

        # Projected finish line: from today's MTD to the projected finish, shaped by this month's pattern
        if today <= month_end:
            g_now = float(np.interp(done_frac, BD_PATTERN_X, group_y))
            future = share_by_date[share_by_date.index > today]
            span = max(1.0 - g_now, 1e-9)
            proj_data = pd.DataFrame({
                'DATE': [today] + list(future.index),
                'ARR': [mtd_total] + [mtd_total + (projected_finish - mtd_total) * max(s - g_now, 0.0) / span
                                      for s in future.values],
                'TYPE': 'Projected Finish'
            })
            burn_combined = pd.concat([burn_combined, proj_data])

        remaining_days = days_in_month - days_elapsed
        incoming_expected = INCOMING_REMAINING.get(days_elapsed, 0) if remaining_days > 0 else 0

        total_coverage = mtd_total + pacing_pipeline_expected + incoming_expected
        gap = total_coverage - forecast_target
        gap_pct = gap / forecast_target * 100 if forecast_target > 0 else 0

        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("Booked (MTD)", f"${mtd_total/1e6:.2f}M",
                   help=f"Day {days_elapsed} of {days_in_month}")
        c2.metric("Pipeline Expected", f"${pacing_pipeline_expected/1e6:.2f}M",
                   help=(f"Open pipeline expected to book this month, using historical rates for "
                         f"{WINDOW_LABELS[pacing_window].lower()} (accounts for reps pushing, losing and re-dating deals). "
                         f"Dated this month: ${pacing_by_window.get('This Month', 0)/1e6:.2f}M | "
                         f"Past due: ${pacing_by_window.get('Past Due', 0)/1e6:.2f}M | "
                         f"Dated later: ${pacing_by_window.get('Later', 0)/1e6:.2f}M"))
        c3.metric("Incoming Expected", f"${incoming_expected/1e6:.2f}M",
                   help=f"Same-month bookings historically not yet in open pipeline at this point ({remaining_days} days remaining)")
        c4.metric("Total Coverage", f"${total_coverage/1e6:.2f}M",
                   delta=f"{gap_pct:+.1f}% vs forecast",
                   delta_color="normal")
        c5.metric("Projected Finish", f"${projected_finish/1e6:.2f}M",
                   delta=f"{projected_vs_target:+.1f}% vs forecast",
                   delta_color="normal",
                   help=(f"Booked MTD ÷ historical share of the month booked after {bd_done:g} of {total_bd:g} working "
                         f"days ({hist_pct_today:.1%}, {curve_label} pattern); working days exclude weekends and holidays. Uses "
                         f"bookings to date only; Total Coverage adds pipeline."))
        proj_gap = projected_finish - forecast_target
        c5.markdown(f":{'green' if proj_gap >= 0 else 'red'}[{'+' if proj_gap >= 0 else '-'}\\${abs(proj_gap)/1e6:.2f}M vs forecast]")

        burn_chart = alt.Chart(burn_combined).mark_line(point=False).encode(
            x=alt.X('DATE:T', title='Day', axis=alt.Axis(format='%b %d')),
            y=alt.Y('ARR:Q', title='Cumulative ARR (USD)', axis=alt.Axis(format='$,.0f')),
            color=alt.Color('TYPE:N', scale=alt.Scale(
                domain=['Actual MTD', 'Forecast', 'Budget', 'Bookings Pattern', 'Projected Finish'],
                range=['#4c78a8', '#e45756', '#9ca3af', '#f5a623', '#4c78a8']
            )),
            strokeDash=alt.condition(
                alt.FieldOneOfPredicate(field='TYPE', oneOf=['Bookings Pattern', 'Projected Finish']),
                alt.value([4, 4]), alt.value([0])
            ),
            strokeWidth=alt.condition(
                alt.datum.TYPE == 'Actual MTD', alt.value(3), alt.value(1.5)
            )
        ).properties(width='container', height=350, title=f'Month Pacing: {month_start.strftime("%B %Y")}')

        st.altair_chart(burn_chart, use_container_width=True)

    # ---- Open Pipeline ----
    st.subheader("Open Pipeline")

    if len(pipe) > 0:
        total_pipe = pipe['PIPELINE_ARR'].sum()
        total_expected = pipe['EXPECTED_ARR'].sum()

        this_month = pipe[pipe['CLOSE_WINDOW'] == 'This Month']
        this_month_raw = this_month['PIPELINE_ARR'].sum()

        next_month_pipe = pipe[pipe['CLOSE_WINDOW'] == 'Next Month']
        next_raw = next_month_pipe['PIPELINE_ARR'].sum()
        next_expected = next_month_pipe['EXPECTED_ARR'].sum()

        past_due = pipe[pipe['CLOSE_WINDOW'] == 'Past Due']
        past_due_raw = past_due['PIPELINE_ARR'].sum()

        # Metrics row 1: raw pipeline
        p1, p2, p3, p4 = st.columns(4)
        p1.metric("Total Pipeline", f"${total_pipe/1e6:.1f}M",
                   help=f"{pipe['DEAL_COUNT'].sum():,} deals")
        p2.metric("This Month (raw)", f"${this_month_raw/1e6:.2f}M",
                   help=f"{this_month['DEAL_COUNT'].sum():,} deals with est. close this month")
        p3.metric("Next Month (raw)", f"${next_raw/1e6:.2f}M")
        p4.metric("Past Due", f"${past_due_raw/1e6:.2f}M")

        # Stage x close window chart
        window_order = ['This Month', 'Next Month', 'Past Due', 'Later']
        summary = pipe.groupby(['CLOSE_WINDOW', 'DEAL_STAGE']).agg(
            {'PIPELINE_ARR': 'sum', 'EXPECTED_ARR': 'sum', 'DEAL_COUNT': 'sum'}
        ).reset_index()
        summary = summary[summary['CLOSE_WINDOW'].isin(['This Month', 'Next Month'])]

        if len(summary) > 0:
            stage_order = ['Negotiation', 'Proof', 'Discovery', 'Qualification']

            bar = alt.Chart(summary).mark_bar().encode(
                x=alt.X('CLOSE_WINDOW:N', title=None, sort=['This Month', 'Next Month']),
                y=alt.Y('EXPECTED_ARR:Q', title='Expected ARR', axis=alt.Axis(format='$,.0f')),
                color=alt.Color('DEAL_STAGE:N', sort=stage_order,
                    scale=alt.Scale(domain=stage_order, range=['#2ca02c', '#ff7f0e', '#1f77b4', '#d3d3d3'])),
                tooltip=['DEAL_STAGE', 'CLOSE_WINDOW',
                         alt.Tooltip('PIPELINE_ARR:Q', format='$,.0f', title='Raw Pipeline'),
                         alt.Tooltip('EXPECTED_ARR:Q', format='$,.0f', title='Expected ARR'),
                         alt.Tooltip('DEAL_COUNT:Q', title='Deals')]
            ).properties(width='container', height=300, title='Expected Pipeline by Stage (probability-weighted)')

            st.altair_chart(bar, use_container_width=True)

        # Close rate reference
        with st.expander("Historical close rates used"):
            rate_df = pd.DataFrame([
                {'Deal Age': k, 'Close Rate': f"{v*100:.0f}%", 'Based On': '2024-2026 resolved deals'}
                for k, v in AGE_CLOSE_RATES.items()
            ])
            st.dataframe(rate_df, use_container_width=True)
            st.caption(f"Month Pacing rates in use ({WINDOW_LABELS[pacing_window]}): share of pipeline ARR that books this month")
            pacing_df = pd.DataFrame(PACING_RATES[pacing_window]).T[list(AGE_CLOSE_RATES.keys())]
            st.dataframe(pacing_df.style.format('{:.0%}'), use_container_width=True)

        # Detail table
        with st.expander("Pipeline detail by stage and close window"):
            detail = pipe.groupby(['CLOSE_WINDOW', 'DEAL_STAGE']).agg(
                {'DEAL_COUNT': 'sum', 'PIPELINE_ARR': 'sum', 'EXPECTED_ARR': 'sum', 'AVG_AGE_DAYS': 'mean'}
            ).reset_index()
            detail.columns = ['Close Window', 'Stage', 'Deals', 'Raw Pipeline', 'Expected ARR', 'Avg Age (days)']
            st.dataframe(detail.style.format({
                'Raw Pipeline': '${:,.0f}', 'Expected ARR': '${:,.0f}', 'Avg Age (days)': '{:.0f}'
            }), use_container_width=True)
    else:
        st.info("No open pipeline data found.")

    if forecast_target is None:
        st.info("No forecast available for the current month.")
    elif len(mtd) == 0:
        st.info("No bookings data yet for the current month.")
    show_components = st.checkbox("Show individual model predictions")
    if show_components and len(agg) > 0:
        comp_data = []
        for _, row in agg.iterrows():
            d = pd.to_datetime(row['PERIOD_DATE'])
            for model in ['ARIMA_PRED', 'PROPHET_PRED', 'XGBOOST_PRED']:
                if pd.notna(row[model]):
                    comp_data.append({'DATE': d, 'ARR': row[model], 'Model': model.replace('_PRED', '')})
            comp_data.append({'DATE': d, 'ARR': row['PREDICTED_ARR'], 'Model': 'ENSEMBLE'})

        comp_df = pd.DataFrame(comp_data)
        comp_chart = alt.Chart(comp_df).mark_line(point=True).encode(
            x='DATE:T', y=alt.Y('ARR:Q', axis=alt.Axis(format='$,.0f')),
            color='Model:N', strokeDash=alt.condition(alt.datum.Model == 'ENSEMBLE', alt.value([0]), alt.value([3, 3]))
        ).properties(width='container', height=350, title='Model Components')
        st.altair_chart(comp_chart, use_container_width=True)

# ============================================================================
# PAGE 2: TEAM BREAKDOWN
# ============================================================================
elif page == "Team Breakdown":
    st.title("Team Breakdown")

    teams_df = forecast_df[forecast_df['GRAIN'] == 'team'].copy()

    if len(teams_df) > 0:
        all_teams = sorted(teams_df['SEGMENT'].unique())
        selected = st.multiselect("Filter teams", all_teams, default=all_teams)

        filtered = teams_df[teams_df['SEGMENT'].isin(selected)]

        # Table — current month through the forecast horizon (at least 12 months)
        today = pd.Timestamp.today().normalize().replace(day=1)
        end_month = max(today + pd.DateOffset(months=12), pd.to_datetime(filtered['PERIOD_DATE']).max())
        filtered_window = filtered.copy()
        filtered_window['PERIOD_DATE'] = pd.to_datetime(filtered_window['PERIOD_DATE'])
        filtered_window = filtered_window[
            (filtered_window['PERIOD_DATE'] >= today) & (filtered_window['PERIOD_DATE'] <= end_month)
        ]

        pivot = filtered_window.pivot_table(index='SEGMENT', columns='PERIOD_DATE', values='PREDICTED_ARR', aggfunc='sum')
        pivot.columns = [c.strftime('%Y-%m') if hasattr(c, 'strftime') else str(c)[:7] for c in pivot.columns]
        st.dataframe(pivot.style.format("${:,.0f}"), use_container_width=True)

        # Pipeline surge alert — review flag only; the forecast itself is not adjusted
        SURGE_UPLIFT = 0.20
        st.subheader("Pipeline Surge Alerts")
        surge = load_surge_alerts()
        surge = surge[surge['TEAM'].isin(selected)]
        if len(surge) > 0:
            ref_label = pd.to_datetime(surge['REF_MONTH'].iloc[0]).strftime('%b %Y')
            st.warning(
                f"{len(surge)} team(s) created leads at more than 1.5x their 6-month average in {ref_label}. "
                f"In backtests, flagged teams ran about {SURGE_UPLIFT:.0%} above the ML forecast over the next 1-3 months, "
                "usually from retailer campaign loads. Review these teams before using their forecast."
            )
            next3 = filtered_window[filtered_window['PERIOD_DATE'] < today + pd.DateOffset(months=3)]
            next3 = next3.groupby('SEGMENT')['PREDICTED_ARR'].sum()
            surge_view = pd.DataFrame({
                'Team': surge['TEAM'],
                f'Leads ({ref_label})': surge['LAST_MONTH'],
                '6-mo avg': surge['AVG_6M'],
                'x avg': surge['RATIO'],
                'ML fcst next 3 mo': surge['TEAM'].map(next3).fillna(0),
            })
            surge_view[f'With +{SURGE_UPLIFT:.0%} uplift'] = surge_view['ML fcst next 3 mo'] * (1 + SURGE_UPLIFT)
            surge_view['Top campaigns (leads, first loaded)'] = surge['TOP_CAMPAIGNS'].fillna('')
            st.dataframe(
                surge_view.style.format({
                    'x avg': '{:.2f}x', 'ML fcst next 3 mo': '${:,.0f}', f'With +{SURGE_UPLIFT:.0%} uplift': '${:,.0f}',
                    f'Leads ({ref_label})': '{:,.0f}', '6-mo avg': '{:,.0f}',
                }),
                use_container_width=True, hide_index=True,
            )
            st.caption("Uplift column is a guide only (measured backtest bias, not a tested correction). "
                       "Leads = Salesforce deals created, by team, using the pipeline's team mapping.")
        else:
            st.success("No pipeline surges: no selected team created leads above 1.5x its 6-month average last month.")

        # ML forecast vs budget — spot team gaps ahead of time
        st.subheader("ML Forecast vs Budget")
        # Typical team-level monthly forecast error (WAPE) by horizon from the v4 rolling backtest.
        # Monthly errors partly cancel over a multi-month total, so the band for a period is the
        # monthly error / sqrt(months), floored at 10%; a gap inside the band is treated as noise.
        # (start offset from this month, months or None = to end of horizon, monthly team WAPE)
        GAP_PERIODS = {'This month': (0, 1, 0.20), 'Next month': (1, 1, 0.20),
                       'Next 3 months': (0, 3, 0.20), 'Next 6 months': (0, 6, 0.22),
                       'Next 12 months': (0, 12, 0.29), 'Full forecast horizon': (0, None, 0.33)}
        period = st.radio("Period", list(GAP_PERIODS), index=2, horizontal=True, key='gap_period')
        start_off, n_months, monthly_err = GAP_PERIODS[period]
        period_start = today + pd.DateOffset(months=start_off)
        fw = filtered_window[['SEGMENT', 'PERIOD_DATE', 'PREDICTED_ARR']].copy()
        last_fc = fw['PERIOD_DATE'].max()
        period_end = last_fc if n_months is None else min(period_start + pd.DateOffset(months=n_months - 1), last_fc)
        n_in_period = (period_end.year - period_start.year) * 12 + (period_end.month - period_start.month) + 1
        err_band = max(0.10, monthly_err / np.sqrt(max(n_in_period, 1)))
        fw = fw[(fw['PERIOD_DATE'] >= period_start) & (fw['PERIOD_DATE'] <= period_end)]
        tb = load_team_budget()
        tb['MONTH'] = pd.to_datetime(tb['MONTH'])
        tb = tb[(tb['MONTH'] >= period_start) & (tb['MONTH'] <= period_end) & tb['TEAM'].isin(selected)]

        gap = pd.DataFrame({'ML forecast': fw.groupby('SEGMENT')['PREDICTED_ARR'].sum(),
                            'Budget': tb.groupby('TEAM')['BUDGET_ARR'].sum()}).fillna(0)
        gap = gap[(gap['ML forecast'] != 0) | (gap['Budget'] != 0)]
        gap['Gap'] = gap['ML forecast'] - gap['Budget']
        gap['Gap %'] = np.where(gap['Budget'] > 0, gap['Gap'] / gap['Budget'].where(gap['Budget'] > 0), np.nan)

        ta = load_team_actuals()
        recent = ta[pd.to_datetime(ta['MONTH_CLOSED'] + '-01') >= today - pd.DateOffset(months=3)]
        recent_arr = recent.groupby('SEGMENT')['ARR_USD'].sum()

        def gap_status(team, r):
            if team == RR_TEAM:
                return 'Forecast = plan'
            if team == MANUAL_ADJ_TEAM:
                return 'Manual adjustment'
            if r['Budget'] <= 0:
                return 'No budget line'
            if r['ML forecast'] > 0 and recent_arr.get(team, 0) <= 0:
                return 'No bookings last 3 mo - check'
            if abs(r['Gap %']) <= err_band:
                return 'Within forecast error'
            return 'Below budget' if r['Gap'] < 0 else 'Above budget'

        gap['Status'] = [gap_status(t, r) for t, r in gap.iterrows()]
        gap = gap.sort_values('Gap')
        tot = gap[['ML forecast', 'Budget', 'Gap']].sum()
        n_below = int((gap['Status'] == 'Below budget').sum())
        period_label = f"{period_start.strftime('%b %Y')} - {period_end.strftime('%b %Y')}" \
            if period_end > period_start else period_start.strftime('%b %Y')
        m1, m2, m3 = st.columns(3)
        m1.metric(f"ML forecast ({period_label})", f"${tot['ML forecast']/1e6:.1f}M")
        m2.metric("Budget", f"${tot['Budget']/1e6:.1f}M")
        m3.metric("Gap to budget", f"${tot['Gap']/1e6:+.1f}M",
                  delta=f"{tot['Gap']/tot['Budget']*100:+.1f}%" if tot['Budget'] > 0 else None,
                  help=f"{n_below} team(s) below budget by more than the {err_band:.0%} typical forecast error for this period")
        gap.loc['Total'] = [tot['ML forecast'], tot['Budget'], tot['Gap'],
                            tot['Gap'] / tot['Budget'] if tot['Budget'] > 0 else np.nan, '']
        st.dataframe(
            gap.style.format({'ML forecast': '${:,.0f}', 'Budget': '${:,.0f}', 'Gap': '${:+,.0f}', 'Gap %': '{:+.1%}'},
                             na_rep='—'),
            use_container_width=True,
        )
        st.caption(f"Gaps within +/-{err_band:.0%} are marked 'Within forecast error' (typical team-level monthly error "
                   f"from backtests, {monthly_err:.0%}, scaled for a {n_in_period}-month total, minimum 10%). "
                   "ML runs ~7-10% high at 10+ months out, so long-horizon gaps are, if anything, understated. "
                   "Budget: 2026 = ANAPLAN_2026_BACKUP (2026 Budget), 2027 = ALIX_PLAN_2027.")

        chart_team = st.selectbox("Monthly view", ['All selected teams'] + list(gap.index.drop('Total')), key='gap_team')
        mf = fw if chart_team == 'All selected teams' else fw[fw['SEGMENT'] == chart_team]
        mb = tb if chart_team == 'All selected teams' else tb[tb['TEAM'] == chart_team]
        monthly = pd.concat([
            mf.groupby('PERIOD_DATE')['PREDICTED_ARR'].sum().rename('ARR').reset_index().assign(Series='ML forecast'),
            mb.groupby('MONTH')['BUDGET_ARR'].sum().rename('ARR').reset_index().rename(columns={'MONTH': 'PERIOD_DATE'}).assign(Series='Budget'),
        ])
        if len(monthly) > 0:
            gap_chart = alt.Chart(monthly).mark_line(point=True).encode(
                x=alt.X('PERIOD_DATE:T', title='Month'),
                y=alt.Y('ARR:Q', title='ARR', axis=alt.Axis(format='$,.0s')),
                color=alt.Color('Series:N', title=None),
                tooltip=[alt.Tooltip('PERIOD_DATE:T', title='Month', format='%b %Y'), 'Series:N',
                         alt.Tooltip('ARR:Q', format='$,.0f')],
            ).properties(height=320, title=f"{chart_team}: ML forecast vs budget")
            st.altair_chart(gap_chart, use_container_width=True)

        # Actual bookings — prior 12 complete months
        st.subheader("Actual Bookings — Prior 12 Months")
        team_actuals = load_team_actuals()
        team_actuals = team_actuals[team_actuals['SEGMENT'].isin(selected)]
        if len(team_actuals) > 0:
            actual_pivot = team_actuals.pivot_table(
                index='SEGMENT', columns='MONTH_CLOSED', values='ARR_USD', aggfunc='sum'
            ).sort_index(axis=1)
            actual_pivot['Total'] = actual_pivot.sum(axis=1)
            actual_pivot.loc['Total'] = actual_pivot.sum(axis=0)
            st.dataframe(actual_pivot.style.format("${:,.0f}", na_rep="—"), use_container_width=True)
        else:
            st.info("No closed-won bookings found for the selected teams in the prior 12 months.")

        # Reconciliation factors
        recon = filtered[['PERIOD_DATE', 'RECONCILIATION_FACTOR']].dropna().drop_duplicates()
        with st.expander("Reconciliation factors"):
            st.dataframe(recon, use_container_width=True)
    else:
        st.info("No team-level forecasts found.")

# ============================================================================
# PAGE 3: MODEL HEALTH
# ============================================================================
elif page == "Model Health":
    st.title("Model Health & Accuracy")

    # Ensemble accuracy by target month — one forecast per month and window (latest run),
    # so each closed month counts once. Actual is taken from any run that has it stamped.
    # Window = full months skipped between the end of training data and the forecasted month,
    # i.e. pipeline HORIZON - 1 (a 1-month window for Sep uses data through Jul = HORIZON 2).
    st.subheader("Ensemble Accuracy by Month (1 / 3 / 6 Month Windows)")
    st.caption("An N-month window means the model had data through N+1 months before the forecasted month "
               "(e.g. the 1-month forecast for September used data through July). "
               "Uses the latest run for each month and window; closed months only. "
               "Error = (Forecast - Actual) / Actual.")
    WINDOWS = {1: 2, 3: 4, 6: 7}  # window -> pipeline HORIZON
    month_acc = session.sql("""
        WITH r AS (
            SELECT PERIOD_DATE, HORIZON, RUN_DATE, PREDICTED_ARR,
                   MAX(ACTUAL_ARR) OVER (PARTITION BY PERIOD_DATE) AS ACTUAL_ARR
            FROM FORECAST_RESULTS
            WHERE GRAIN = 'aggregate'
              AND PERIOD_DATE < DATE_TRUNC('month', CURRENT_DATE())
        )
        SELECT PERIOD_DATE, HORIZON, RUN_DATE, PREDICTED_ARR, ACTUAL_ARR,
               DATEADD(month, -HORIZON, PERIOD_DATE) AS DATA_THROUGH
        FROM r
        WHERE HORIZON IN (2, 4, 7) AND ACTUAL_ARR IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (PARTITION BY PERIOD_DATE, HORIZON ORDER BY RUN_DATE DESC) = 1
        ORDER BY PERIOD_DATE, HORIZON
    """).to_pandas()

    if len(month_acc) > 0:
        month_acc['ERR_PCT'] = (month_acc['PREDICTED_ARR'] / month_acc['ACTUAL_ARR'] - 1) * 100

        # Headline: WMAPE / bias per window over distinct months
        kpi_cols = st.columns(3)
        for col, (h, hz) in zip(kpi_cols, WINDOWS.items()):
            sub = month_acc[month_acc['HORIZON'] == hz]
            if len(sub) > 0:
                wmape = (sub['PREDICTED_ARR'] - sub['ACTUAL_ARR']).abs().sum() / sub['ACTUAL_ARR'].sum() * 100
                bias = (sub['PREDICTED_ARR'].sum() / sub['ACTUAL_ARR'].sum() - 1) * 100
                col.metric(f"{h}-Month Window WMAPE", f"{wmape:.1f}%",
                           f"Bias {bias:+.1f}% | {len(sub)} month(s)", delta_color="off")
            else:
                col.metric(f"{h}-Month Window WMAPE", "N/A", "No closed months yet", delta_color="off")

        rows = []
        for pdt, g in month_acc.groupby('PERIOD_DATE'):
            row = {'Month': pd.Timestamp(pdt).strftime('%b %Y'),
                   'Actual ARR': f"${g['ACTUAL_ARR'].iloc[0]:,.0f}"}
            for h, hz in WINDOWS.items():
                hr_ = g[g['HORIZON'] == hz]
                if len(hr_) > 0:
                    x = hr_.iloc[0]
                    row[f'{h}M Data Through'] = pd.Timestamp(x['DATA_THROUGH']).strftime('%b %Y')
                    row[f'{h}M Forecast'] = f"${x['PREDICTED_ARR']:,.0f}"
                    row[f'{h}M Error'] = f"{x['ERR_PCT']:+.1f}%"
                else:
                    row[f'{h}M Data Through'] = row[f'{h}M Forecast'] = row[f'{h}M Error'] = "—"
            rows.append(row)
        st.dataframe(pd.DataFrame(rows).set_index('Month'), use_container_width=True)
    else:
        st.info("No closed months with ensemble forecasts at 1, 3 or 6 month windows yet.")

    # Health status
    health = load_health()
    if len(health) > 0:
        st.subheader("Latest Run Status")
        for _, row in health.iterrows():
            status_icon = "OK" if row['STATUS'] == 'success' else "WARN"
            runtime = f"{row['RUNTIME_SECONDS']:.1f}s" if pd.notna(row['RUNTIME_SECONDS']) else "N/A"
            params = row.get('ARIMA_PARAMS', '')
            st.text(f"  [{status_icon}] {row['MODEL']:10s}  {runtime:>6s}  {params or ''}")

        failed = health[~health['STATUS'].str.startswith('success')]
        if len(failed) > 0:
            st.warning(f"{len(failed)} model(s) failed in the latest run. Ensemble may be degraded.")
    else:
        st.info("No health data yet.")

    # Accuracy
    accuracy = load_accuracy()
    if len(accuracy) > 0:
        st.subheader("WMAPE by Model and Horizon")
        st.caption("Scored on fully closed months only — the current month is excluded until it ends. "
                   "Actuals are refreshed on every run, so late-booked deals are reflected.")

        pivot_acc = accuracy.pivot_table(index='HORIZON', columns='MODEL', values='WMAPE_PCT')
        if 'ensemble' in pivot_acc.columns:
            col_order = ['ensemble'] + [c for c in sorted(pivot_acc.columns) if c != 'ensemble']
            pivot_acc = pivot_acc[col_order]

        acc_chart = alt.Chart(accuracy).mark_line(point=True).encode(
            x=alt.X('HORIZON:O', title='Forecast Horizon (months)'),
            y=alt.Y('WMAPE_PCT:Q', title='WMAPE (%)'),
            color='MODEL:N'
        ).properties(width='container', height=350, title='Forecast Accuracy by Horizon')

        st.altair_chart(acc_chart, use_container_width=True)
        st.dataframe(pivot_acc.round(1), use_container_width=True)
    else:
        st.info("No accuracy data yet. Accuracy scoring runs after forecasts mature.")

    # Historical forecast vs actual
    scored_rows = session.sql("""
        SELECT PERIOD_DATE, PREDICTED_ARR, ACTUAL_ARR
        FROM FORECAST_RESULTS
        WHERE GRAIN = 'aggregate' AND ACTUAL_ARR IS NOT NULL
          AND PERIOD_DATE < DATE_TRUNC('month', CURRENT_DATE())
        ORDER BY RUN_DATE DESC, PERIOD_DATE
        LIMIT 100
    """).to_pandas()

    if len(scored_rows) > 0:
        st.subheader("Forecast vs Actual (Matured Months)")
        scatter = alt.Chart(scored_rows).mark_circle(size=60).encode(
            x=alt.X('ACTUAL_ARR:Q', title='Actual ARR', axis=alt.Axis(format='$,.0f')),
            y=alt.Y('PREDICTED_ARR:Q', title='Predicted ARR', axis=alt.Axis(format='$,.0f')),
            tooltip=['PERIOD_DATE', alt.Tooltip('ACTUAL_ARR:Q', format='$,.0f'), alt.Tooltip('PREDICTED_ARR:Q', format='$,.0f')]
        ).properties(width=500, height=400)

        line = alt.Chart(pd.DataFrame({'x': [scored_rows['ACTUAL_ARR'].min(), scored_rows['ACTUAL_ARR'].max()]})).mark_rule(
            strokeDash=[5, 3], color='gray'
        ).encode(x='x:Q', y='x:Q')

        st.altair_chart(scatter + line, use_container_width=True)

# ============================================================================
# PAGE 4: TARGET PRACTICE (top-down target back-solve)
# Plan ARR -> bookings -> opportunities -> leads, company top line first, then
# team contributions reconciled to it (same pattern as RECONCILIATION_FACTOR).
# Bookings use this app's definition (Commissionable ARR splits, BC FX, same
# exclusions) plus the pre-2026 SS segment re-map so history lines up with plan.
# ============================================================================
elif page == "Target Practice":
    import numpy as np

    st.title("Target Practice")
    st.caption("Top-down back-solve: what has to be booked, created and generated to hit plan. "
               "Company requirement first, then each team's contribution reconciled to it.")

    TP_NM = """
        nm(src, tgt) AS (
            SELECT * FROM VALUES
                ('Community Team','Community'),('APAC - Australia','Australia'),('APAC - Asia','Asia'),
                ('Retail - Enterprise','Retailer - Enterprise'),('Retail - Mid Market','Retailer - Mid Market'),
                ('SS - Analytics Ent','SS - Analytics Enterprise'),('SS - Analytics Mid','SS - Analytics Mid Market')
            AS t(src, tgt)
        )"""
    TP_EXCLUDED = "('Do Not Report', 'System Admin', 'Customer Success', 'Revenue Recovery')"

    def tp_team_expr(erg):
        # Pre-2026 SS re-map (matches the 2026/2027 plans), then this app's team names
        return f"""CASE
            WHEN {erg} = 'SS - Europe' THEN 'Europe Sales'
            WHEN d.ESTIMATED_CLOSE_DATE < '2026-01-01' AND {erg} = 'SS - Mid Market'
                 AND d.REVENUE_MARKET_SEGMENT IN ('Emerging', 'Small') THEN 'SS - Emerging and Small'
            WHEN d.ESTIMATED_CLOSE_DATE < '2026-01-01' AND {erg} = 'SS - Enterprise'
                 AND d.REVENUE_MARKET_SEGMENT = 'Mid-Market' THEN 'SS - Mid Market'
            WHEN d.ESTIMATED_CLOSE_DATE < '2026-01-01' AND {erg} = 'SS - Analytics Mid'
                 AND d.REVENUE_MARKET_SEGMENT IN ('Emerging', 'Small') THEN 'SS - Analytics Emerging and Small'
            ELSE COALESCE(nm.tgt, {erg}, '(unattributed)') END"""

    @st.cache_data(ttl=3600)
    def tp_bookings():
        # Same bookings logic as load_team_actuals, 48 months, plus booking counts
        return session.sql(f"""
            WITH fx AS (
                SELECT CURRENCY_CODE AS currency, TO_CHAR(STARTING_DATE, 'YYYY-MM') AS month_key, 1 / EXCHANGE_RATE AS rate
                FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CURRENCY_EXCHANGE_RATE
            ),
            {TP_NM}
            SELECT {tp_team_expr('os.EMPLOYEE_REPORTING_GROUP')} AS TEAM, d.MONTH_CLOSED, SUM(
                (CASE WHEN d.CURRENCY_CODE IN ('AUD','CAD','EUR')
                      THEN d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE / f.rate
                      ELSE d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE END)
                * os.SPLIT_PERCENTAGE / 100
            ) AS ARR_USD,
            COUNT(DISTINCT CASE WHEN d.BOOKING = 'Booking' THEN d.OPP_ID END) AS BOOKINGS
            FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
            JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os
                ON os.OPPORTUNITY_ID = d.OPP_ID AND os.OPPORTUNITY_SPLIT_TYPE = 'Commissionable ARR'
            JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o
                ON o.OPPORTUNITY_ID = d.OPP_ID
            LEFT JOIN fx f ON f.currency = d.CURRENCY_CODE AND f.month_key = d.MONTH_CLOSED
            LEFT JOIN nm ON nm.src = os.EMPLOYEE_REPORTING_GROUP
            WHERE d.DEAL_STAGE = 'Closed Won'
                AND d.MONTH_CLOSED >= TO_CHAR(DATEADD(month, -48, CURRENT_DATE()), 'YYYY-MM')
                AND d.MONTH_CLOSED <= TO_CHAR(CURRENT_DATE(), 'YYYY-MM')
                AND COALESCE(o.OPPORTUNITY_TYPE, '') <> 'Rate Reduction'
                AND COALESCE(d.BOOKING, '') <> 'Other'
                AND NOT (COALESCE(d.BOOKING, '') = '' AND d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE < 0)
                AND os.EMPLOYEE_REPORTING_GROUP NOT IN {TP_EXCLUDED}
            GROUP BY 1, 2
        """).to_pandas()

    @st.cache_data(ttl=3600)
    def tp_funnel():
        # Opportunities (by opp created month) and lead records (by lead created month), deal-level team
        common = f"""
                AND COALESCE(d.EMPLOYEE_REPORTING_GROUP, '') NOT IN {TP_EXCLUDED}
                AND COALESCE(d.EMPLOYEE_REPORTING_GROUP, '') <> 'InterTrade'
                AND d.REVENUE_RECOVERY_TYPE IS NULL
                AND COALESCE(d.LEAD_SOURCE_CATEGORY_2, '') <> 'Revenue Recovery'"""
        return session.sql(f"""
            WITH {TP_NM}
            SELECT 'opp' AS KIND, {tp_team_expr('d.EMPLOYEE_REPORTING_GROUP')} AS TEAM,
                TO_CHAR(d.OPP_CREATED_DATE, 'YYYY-MM') AS CM,
                d.DEAL_TYPE = 'opportunity from lead' AS LEAD_PATH,
                d.BOOKING = 'Booking' AS WON,
                CASE WHEN d.BOOKING = 'Booking'
                     THEN LEAST(GREATEST(DATEDIFF('month', d.OPP_CREATED_DATE, d.ESTIMATED_CLOSE_DATE), 0), 12) END AS LAG_M,
                COUNT(DISTINCT COALESCE(d.OPP_ID, d.DEAL_ID)) AS N
            FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
            LEFT JOIN nm ON nm.src = d.EMPLOYEE_REPORTING_GROUP
            WHERE d.DEAL_TYPE IN ('direct opportunity', 'opportunity from lead')
                AND d.BOOKING IS NOT NULL
                AND d.OPP_CREATED_DATE >= DATEADD(month, -48, DATE_TRUNC('month', CURRENT_DATE())){common}
            GROUP BY 1, 2, 3, 4, 5, 6
            UNION ALL
            SELECT 'lead', {tp_team_expr('d.EMPLOYEE_REPORTING_GROUP')},
                TO_CHAR(d.DEAL_CREATED_DATE, 'YYYY-MM'),
                d.DEAL_TYPE = 'opportunity from lead' AND d.BOOKING IS NOT NULL,
                FALSE, NULL,
                COUNT(DISTINCT d.DEAL_ID)
            FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
            LEFT JOIN nm ON nm.src = d.EMPLOYEE_REPORTING_GROUP
            WHERE d.DEAL_TYPE IN ('unconverted lead', 'opportunity from lead')
                AND d.DEAL_CREATED_DATE >= DATEADD(month, -48, DATE_TRUNC('month', CURRENT_DATE())){common}
            GROUP BY 1, 2, 3, 4, 5, 6
        """).to_pandas()

    @st.cache_data(ttl=3600)
    def tp_plan_versions():
        return session.sql("""
            SELECT DISTINCT VERSIONS_PLANNING AS V FROM PROD_PROVISIONING.FINANCE_SHARE.ANAPLAN_2026_BACKUP ORDER BY 1
        """).to_pandas()['V'].tolist()

    @st.cache_data(ttl=3600)
    def tp_plan(version):
        # 2026 = Anaplan backup (team only, includes any RR line), 2027 = ALIX (team x lead source x sales type) incl. Revenue Recovery
        return session.sql("""
            WITH pm(src, tgt) AS (
                SELECT * FROM VALUES
                    ('SS Emerging and Small','SS - Emerging and Small'),('SS Enterprise','SS - Enterprise'),
                    ('SS Mid Market','SS - Mid Market'),('SS Europe','Europe Sales'),
                    ('Analytics ENT','SS - Analytics Enterprise'),('Analytics Emerging and Small','SS - Analytics Emerging and Small'),
                    ('Analytics Europe','SS - Analytics Europe'),('Analytics SMB','SS - Analytics Mid Market'),
                    ('Retail Enterprise','Retailer - Enterprise'),('Retail Mid Market','Retailer - Mid Market')
                AS t(src, tgt)
            ),
            raw AS (
                SELECT TO_CHAR(a.FORECAST_DATE, 'YYYY-MM') AS MONTH, st.SALES_TEAM_NAME AS TEAM_RAW,
                       CAST(NULL AS VARCHAR) AS LEAD_SOURCE, CAST(NULL AS VARCHAR) AS SALES_TYPE,
                       a.ARR_BOOKINGS_AMOUNT AS PLAN_ARR
                FROM PROD_PROVISIONING.FINANCE_SHARE.ANAPLAN_2026_BACKUP a
                JOIN PROD_PROVISIONING.ANAPLAN.SALES_TEAM st ON st.SALES_TEAM_KEY = a.SALES_TEAM_KEY
                WHERE a.VERSIONS_PLANNING = ?
                UNION ALL
                SELECT TO_CHAR(DATE, 'YYYY-MM'), SALES_TEAM, LEAD_SOURCE, SALES_TYPE, CLOSED_ARR
                FROM PROD_PROVISIONING.FINANCE_SHARE.ALIX_PLAN_2027
            )
            SELECT r.MONTH, COALESCE(pm.tgt, r.TEAM_RAW) AS TEAM, r.LEAD_SOURCE, r.SALES_TYPE, SUM(r.PLAN_ARR) AS PLAN_ARR
            FROM raw r LEFT JOIN pm ON pm.src = r.TEAM_RAW
            GROUP BY 1, 2, 3, 4
        """, params=[version]).to_pandas()

    def tp_months(end, n):
        return [(end - pd.DateOffset(months=i)).strftime('%Y-%m') for i in range(n)]

    MIN_BOOKINGS = 30  # below this a team uses the company rates (Target Backsolve's sample rule)

    def tp_rates(bk, fn, window_n):
        last_full = pd.Timestamp.today().normalize().replace(day=1) - pd.DateOffset(months=1)
        close_win = tp_months(last_full, window_n)
        # Conversion cohorts end 3 months earlier so recent opportunities have time to resolve
        cohort = tp_months(last_full - pd.DateOffset(months=3), window_n)
        lag_cohort = tp_months(last_full - pd.DateOffset(months=12), 24)

        b = bk[bk['MONTH_CLOSED'].isin(close_win)].groupby('TEAM')[['ARR_USD', 'BOOKINGS']].sum()
        o = fn[(fn['KIND'] == 'opp') & fn['CM'].isin(cohort)]
        lds = fn[(fn['KIND'] == 'lead') & fn['CM'].isin(cohort)]
        t = pd.DataFrame({
            'ARR_USD': b['ARR_USD'], 'BOOKINGS': b['BOOKINGS'],
            'OPPS': o.groupby('TEAM')['N'].sum(),
            'WON': o[o['WON']].groupby('TEAM')['N'].sum(),
            'LEAD_OPPS': o[o['LEAD_PATH']].groupby('TEAM')['N'].sum(),
            'LEADS': lds.groupby('TEAM')['N'].sum(),
            'LEADS_CONV': lds[lds['LEAD_PATH']].groupby('TEAM')['N'].sum(),
        }).fillna(0)

        def calc(df):
            df = df.copy()
            df['ARR_PER_BOOKING'] = df['ARR_USD'] / df['BOOKINGS'].replace(0, np.nan)
            df['OPP_TO_BOOKING'] = df['WON'] / df['OPPS'].replace(0, np.nan)
            df['LEAD_PATH_SHARE'] = df['LEAD_OPPS'] / df['OPPS'].replace(0, np.nan)
            df['LEAD_TO_OPP'] = df['LEADS_CONV'] / df['LEADS'].replace(0, np.nan)
            return df

        company = calc(t.sum().to_frame().T).iloc[0]
        teams = calc(t)
        rate_cols = ['ARR_PER_BOOKING', 'OPP_TO_BOOKING', 'LEAD_PATH_SHARE', 'LEAD_TO_OPP']
        teams['FALLBACK'] = (teams['BOOKINGS'] < MIN_BOOKINGS) | teams[rate_cols].isna().any(axis=1)
        for c in rate_cols:
            teams.loc[teams['FALLBACK'], c] = company[c]
        # Teams with few leads keep their opp rates but use the company lead-to-opp rate
        teams.loc[teams['LEADS'] < 200, 'LEAD_TO_OPP'] = company['LEAD_TO_OPP']

        won = fn[(fn['KIND'] == 'opp') & fn['WON'] & fn['CM'].isin(lag_cohort)]
        lag = won.groupby('LAG_M')['N'].sum()
        lag = (lag / lag.sum()).reindex(range(13), fill_value=0.0)
        return company, teams, lag, (close_win[-1], close_win[0]), (cohort[-1], cohort[0])

    def tp_backsolve(plan_team, company, teams):
        # Level 1: company top line from company rates; Level 2: team raw needs scaled to it
        rate_cols = ['ARR_PER_BOOKING', 'OPP_TO_BOOKING', 'LEAD_PATH_SHARE', 'LEAD_TO_OPP']
        r = plan_team.merge(teams[rate_cols + ['FALLBACK']], left_on='TEAM', right_index=True, how='left')
        r['UNPLANNED_RATES'] = r['ARR_PER_BOOKING'].isna()
        for c in rate_cols:
            r[c] = r[c].fillna(company[c])
        r['FALLBACK'] = r['FALLBACK'].fillna(True).astype(bool)
        r['BOOKINGS_RAW'] = r['PLAN_ARR'] / r['ARR_PER_BOOKING']
        r['OPPS_RAW'] = r['BOOKINGS_RAW'] / r['OPP_TO_BOOKING']
        r['LEADS_RAW'] = r['OPPS_RAW'] * r['LEAD_PATH_SHARE'] / r['LEAD_TO_OPP']

        top = r.groupby('MONTH')['PLAN_ARR'].sum().to_frame()
        top['BOOKINGS'] = top['PLAN_ARR'] / company['ARR_PER_BOOKING']
        top['OPPS'] = top['BOOKINGS'] / company['OPP_TO_BOOKING']
        top['LEADS'] = top['OPPS'] * company['LEAD_PATH_SHARE'] / company['LEAD_TO_OPP']

        raw_sum = r.groupby('MONTH')[['BOOKINGS_RAW', 'OPPS_RAW', 'LEADS_RAW']].sum()
        factors = pd.DataFrame({k: top[k] / raw_sum[f'{k}_RAW'] for k in ['BOOKINGS', 'OPPS', 'LEADS']})
        for k in ['BOOKINGS', 'OPPS', 'LEADS']:
            r[k] = r[f'{k}_RAW'] * r['MONTH'].map(factors[k])
            check = r.groupby('MONTH')[k].sum()
            assert np.allclose(check.values, top.loc[check.index, k].values), f"{k} team sum does not reconcile"
        return top.reset_index(), r, factors.reset_index()

    def tp_create_schedule(needed, lag):
        # needed: Series indexed by booking month 'YYYY-MM' -> opps to create, shifted earlier by the lag profile
        out = {}
        for m, v in needed.items():
            mt = pd.Timestamp(m + '-01')
            for k, share in lag.items():
                cm = (mt - pd.DateOffset(months=int(k))).strftime('%Y-%m')
                out[cm] = out.get(cm, 0.0) + v * share
        return pd.Series(out).sort_index()

    # ---- Controls ----
    current_month = pd.Timestamp.today().strftime('%Y-%m')
    versions = tp_plan_versions()
    cc1, cc2, cc3 = st.columns(3)
    year = cc1.selectbox("Plan year", [2026, 2027], index=1)
    version = cc2.selectbox("2026 plan version (Anaplan)", versions,
                            index=versions.index('2026 Budget') if '2026 Budget' in versions else 0,
                            disabled=(year != 2026))
    window_label = cc3.radio("Rate window", ["12 months", "36 months"], horizontal=True)
    window_n = 12 if window_label == "12 months" else 36

    bk = tp_bookings()
    fn = tp_funnel()
    # RR (semantic view) joins the actuals for outlook/gap only; rates stay on the ex-RR history and the
    # RR team gets company rates (it has no team rate row)
    rr_bk = load_rr_bookings().groupby('MONTH_CLOSED', as_index=False)[['ARR_USD', 'BOOKINGS']].sum().assign(TEAM=RR_TEAM)
    bk_out = pd.concat([bk, rr_bk], ignore_index=True)
    plan_all = tp_plan(version)
    plan_all = plan_all[plan_all['MONTH'].str[:4] == str(year)]
    company, teams, lag, close_rng, cohort_rng = tp_rates(bk, fn, window_n)

    if len(plan_all) == 0:
        st.info(f"No plan rows found for {year}.")
        st.stop()

    plan_team = plan_all.groupby(['MONTH', 'TEAM'], as_index=False)['PLAN_ARR'].sum()
    top, team_rows, factors = tp_backsolve(plan_team, company, teams)

    # Forecast (this app's model) on the same months: aggregate for the top line, team grain for teams
    fc = forecast_df.copy()
    fc['MONTH'] = pd.to_datetime(fc['PERIOD_DATE'].astype(str).str.strip('"')).dt.strftime('%Y-%m')
    fc_agg = fc[fc['GRAIN'] == 'aggregate'].set_index('MONTH')['PREDICTED_ARR']
    fc_team = fc[fc['GRAIN'] == 'team'].groupby(['SEGMENT', 'MONTH'])['PREDICTED_ARR'].sum()
    act_month = bk_out.groupby('MONTH_CLOSED')['ARR_USD'].sum()

    top['FORECAST'] = top['MONTH'].map(fc_agg)
    top['ACTUAL'] = top['MONTH'].map(act_month).where(top['MONTH'] < current_month)
    # Best view of each month: actual for closed months, forecast for open ones
    top['OUTLOOK'] = top['ACTUAL'].where(top['MONTH'] < current_month, top['FORECAST'])
    top['GAP'] = top['OUTLOOK'] - top['PLAN_ARR']
    covered = top['OUTLOOK'].notna()
    # Extra leads to close a forecast shortfall (Target Backsolve review build, "2027 at a glance"):
    # shortfall / ARR per booking -> extra bookings, / opp-to-booking -> extra opportunities,
    # leads = direct opportunities + lead records. Open months only; months at or above plan get 0.
    leads_per_opp = (1 - company['LEAD_PATH_SHARE']) + company['LEAD_PATH_SHARE'] / company['LEAD_TO_OPP']
    shortfall = (-top['GAP']).clip(lower=0).where((top['MONTH'] >= current_month) & top['FORECAST'].notna())
    top['EXTRA_BOOKINGS'] = shortfall / company['ARR_PER_BOOKING']
    top['EXTRA_OPPS'] = top['EXTRA_BOOKINGS'] / company['OPP_TO_BOOKING']
    top['EXTRA_LEADS'] = top['EXTRA_OPPS'] * leads_per_opp
    opps_create = tp_create_schedule(top.set_index('MONTH')['OPPS'], lag)
    top['OPPS_TO_CREATE'] = top['MONTH'].map(opps_create)
    top['LEADS_TO_CREATE'] = top['OPPS_TO_CREATE'] * company['LEAD_PATH_SHARE'] / company['LEAD_TO_OPP']

    # ---- 1. Top line ----
    st.subheader(f"{year} top line")
    m1, m2, m3, m4, m5 = st.columns(5)
    plan_total = top['PLAN_ARR'].sum()
    plan_cov = top.loc[covered, 'PLAN_ARR'].sum()
    out_cov = top.loc[covered, 'OUTLOOK'].sum()
    m1.metric("Plan (incl. Revenue Recovery)", f"${plan_total/1e6:.1f}M",
              help="2026: ANAPLAN_2026_BACKUP " + version + " (no RR line). 2027: ALIX_PLAN_2027 incl. RR.")
    m2.metric("Actual + forecast", f"${out_cov/1e6:.1f}M",
              delta=f"{(out_cov - plan_cov)/plan_cov*100:+.1f}% vs plan" if plan_cov > 0 else None,
              help=f"{int(covered.sum())} of {len(top)} months covered. Closed months use actuals, open months use the ML forecast; "
                   "months beyond the forecast horizon are left out of this comparison.")
    m3.metric("Bookings needed", f"{top['BOOKINGS'].sum():,.0f}",
              help=f"Plan / company ARR per booking (${company['ARR_PER_BOOKING']:,.0f})")
    m4.metric("Opportunities needed", f"{top['OPPS'].sum():,.0f}",
              help=f"Bookings / opp-to-booking rate ({company['OPP_TO_BOOKING']*100:.1f}%)")
    m5.metric("Leads needed", f"{top['LEADS'].sum():,.0f}",
              help=f"Opportunities x lead-path share ({company['LEAD_PATH_SHARE']*100:.1f}%) / "
                   f"lead-to-opp rate ({company['LEAD_TO_OPP']*100:.1f}%)")

    chart_df = pd.concat([
        top[['MONTH', 'PLAN_ARR']].rename(columns={'PLAN_ARR': 'ARR'}).assign(TYPE='Plan'),
        top[['MONTH', 'ACTUAL']].rename(columns={'ACTUAL': 'ARR'}).assign(TYPE='Actual'),
        top[top['MONTH'] >= current_month][['MONTH', 'FORECAST']].rename(columns={'FORECAST': 'ARR'}).assign(TYPE='ML Forecast'),
    ]).dropna(subset=['ARR'])
    series = ['Actual', 'ML Forecast', 'Plan']
    st.altair_chart(alt.Chart(chart_df).mark_line(point=True).encode(
        x=alt.X('MONTH:O', title='Month'),
        y=alt.Y('ARR:Q', title='Bookings ARR (USD)', axis=alt.Axis(format='$,.0f')),
        color=alt.Color('TYPE:N', scale=alt.Scale(domain=series, range=['#4c78a8', '#e45756', '#54a24b'])),
        strokeDash=alt.StrokeDash('TYPE:N', scale=alt.Scale(domain=series, range=[[0], [5, 3], [1, 2]])),
        tooltip=['MONTH:O', alt.Tooltip('ARR:Q', format='$,.0f'), 'TYPE:N']
    ).properties(width='container', height=350, title=f'{year}: Plan vs Actual vs ML Forecast'),
        use_container_width=True)
    st.markdown("NOTE: For Comprehensive Target analysis and details, see "
                "[**Target Back-Solve**](https://app.snowflake.com/cm53495/corpspscommerce/#/streamlit-apps/"
                "PROD_PROVISIONING.MARKETING_SHARE.TARGET_BACKSOLVE_REVIEW).")

    month_tbl = top[['MONTH', 'PLAN_ARR', 'ACTUAL', 'FORECAST', 'GAP', 'EXTRA_LEADS', 'BOOKINGS', 'OPPS', 'LEADS',
                     'OPPS_TO_CREATE', 'LEADS_TO_CREATE']].copy()
    month_tbl.columns = ['Month', 'Plan', 'Actual', 'ML Forecast', 'Gap (outlook - plan)', 'Incremental Leads needed',
                         'Bookings needed', 'Opps needed', 'Leads needed', 'Opps to create', 'Leads to create']
    st.dataframe(month_tbl.set_index('Month').style.format({
        'Plan': '${:,.0f}', 'Actual': '${:,.0f}', 'ML Forecast': '${:,.0f}', 'Gap (outlook - plan)': '${:,.0f}',
        'Incremental Leads needed': '{:,.0f}',
        'Bookings needed': '{:,.0f}', 'Opps needed': '{:,.0f}', 'Leads needed': '{:,.0f}',
        'Opps to create': '{:,.0f}', 'Leads to create': '{:,.0f}'}, na_rep='—'), use_container_width=True)
    st.caption(f"'Incremental Leads needed' closes the month's forecast shortfall: shortfall / ARR per booking "
               f"(${company['ARR_PER_BOOKING']:,.0f}) = extra bookings, / opp-to-booking ({company['OPP_TO_BOOKING']*100:.1f}%) "
               f"= extra opportunities, x {leads_per_opp:.2f} leads per opportunity (direct opportunities + lead records, "
               "as in Target Backsolve). 0 where the forecast meets plan; blank for closed months and months past the "
               "forecast horizon. It is counted in the booking month, not shifted to when the leads must be created.")
    st.caption("'Opps needed' are by the month they book; 'Opps to create' shifts them to the month they need to be "
               "created, using the creation-to-booking lag profile. Early months of the year also need opportunities "
               "created in the prior year, which this table does not show.")

    # ---- 2. Team contributions ----
    st.subheader("Team contributions")
    tt = team_rows.groupby('TEAM').agg(
        PLAN_ARR=('PLAN_ARR', 'sum'), BOOKINGS=('BOOKINGS', 'sum'), OPPS=('OPPS', 'sum'), LEADS=('LEADS', 'sum'),
        ARR_PER_BOOKING=('ARR_PER_BOOKING', 'first'), OPP_TO_BOOKING=('OPP_TO_BOOKING', 'first'),
        FALLBACK=('FALLBACK', 'first'))
    months_cov = top.loc[covered, 'MONTH'].tolist()
    team_out = {}
    for tm in tt.index:
        vals = []
        for m in months_cov:
            if m < current_month:
                vals.append(bk_out[(bk_out['TEAM'] == tm) & (bk_out['MONTH_CLOSED'] == m)]['ARR_USD'].sum())
            else:
                vals.append(fc_team.get((tm, m), np.nan))
        team_out[tm] = np.nansum(vals) if not all(pd.isna(v) for v in vals) else np.nan
    tt['OUTLOOK'] = pd.Series(team_out)
    tt['PLAN_COVERED'] = team_rows[team_rows['MONTH'].isin(months_cov)].groupby('TEAM')['PLAN_ARR'].sum()
    tt['GAP'] = tt['OUTLOOK'] - tt['PLAN_COVERED']
    hist = teams['ARR_USD']
    tt['HIST_SHARE'] = (hist / hist.sum()).reindex(tt.index)
    tt['PLAN_SHARE'] = tt['PLAN_ARR'] / tt['PLAN_ARR'].sum()
    tt = tt.sort_values('PLAN_ARR', ascending=False)
    tt['RATES'] = np.where(tt['FALLBACK'], 'company', 'team')

    show = tt[['PLAN_ARR', 'PLAN_SHARE', 'HIST_SHARE', 'OUTLOOK', 'GAP', 'ARR_PER_BOOKING', 'OPP_TO_BOOKING',
               'BOOKINGS', 'OPPS', 'LEADS', 'RATES']].copy()
    show.loc['Total'] = [show['PLAN_ARR'].sum(), 1.0, 1.0, show['OUTLOOK'].sum(), show['GAP'].sum(),
                         company['ARR_PER_BOOKING'], company['OPP_TO_BOOKING'],
                         show['BOOKINGS'].sum(), show['OPPS'].sum(), show['LEADS'].sum(), '']
    show.columns = ['Plan', 'Plan share', 'Historical share', 'Actual + forecast', 'Gap', 'ARR / booking',
                    'Opp to booking', 'Bookings', 'Opps', 'Leads', 'Rates']
    st.dataframe(show.style.format({
        'Plan': '${:,.0f}', 'Plan share': '{:.1%}', 'Historical share': '{:.1%}', 'Actual + forecast': '${:,.0f}',
        'Gap': '${:,.0f}', 'ARR / booking': '${:,.0f}', 'Opp to booking': '{:.1%}',
        'Bookings': '{:,.0f}', 'Opps': '{:,.0f}', 'Leads': '{:,.0f}'}, na_rep='—'), use_container_width=True)
    st.caption("Team bookings, opps and leads are each team's raw need (plan / team rates) scaled so the teams add up "
               "exactly to the company top line. 'Historical share' is the team's share of bookings ARR in the rate "
               "window, a sanity check on the plan split. Gap covers only the months with an actual or forecast.")

    with st.expander("Reconciliation factors (company top line / sum of team raw needs)"):
        st.dataframe(factors.set_index('MONTH').style.format('{:.3f}'), use_container_width=True)
        st.caption("Below 1: teams' own rates imply more volume than the company average (mix skews to smaller deals or "
                   "lower conversion). Above 1: the reverse.")

    if year == 2027 and plan_all['LEAD_SOURCE'].notna().any():
        with st.expander("2027 by lead source and sales type (allocated by plan ARR mix within each team)"):
            sl = plan_all.groupby(['TEAM', 'LEAD_SOURCE', 'SALES_TYPE'], as_index=False)['PLAN_ARR'].sum()
            sl['SHARE'] = sl['PLAN_ARR'] / sl.groupby('TEAM')['PLAN_ARR'].transform('sum')
            sl['BOOKINGS'] = sl['SHARE'] * sl['TEAM'].map(tt['BOOKINGS'])
            sl['OPPS'] = sl['SHARE'] * sl['TEAM'].map(tt['OPPS'])
            by_src = sl.groupby(['LEAD_SOURCE', 'SALES_TYPE'])[['PLAN_ARR', 'BOOKINGS', 'OPPS']].sum()
            st.dataframe(by_src.style.format({'PLAN_ARR': '${:,.0f}', 'BOOKINGS': '{:,.0f}', 'OPPS': '{:,.0f}'}),
                         use_container_width=True)

    # ---- 3. This month ----
    # Creation need this month comes from every remaining plan month (both years), so it
    # compares like-for-like with all opportunities created this month.
    st.subheader(f"{pd.Timestamp.today().strftime('%B %Y')}: created to date vs. needed")
    plan_fwd = tp_plan(version)
    plan_fwd = plan_fwd[plan_fwd['MONTH'] >= current_month].groupby(['MONTH', 'TEAM'], as_index=False)['PLAN_ARR'].sum()
    _, fwd_rows, _ = tp_backsolve(plan_fwd, company, teams)
    team_create = {}
    for tm, g in fwd_rows.groupby('TEAM'):
        sched = tp_create_schedule(g.set_index('MONTH')['OPPS'], lag)
        team_create[tm] = sched.get(current_month, 0.0)
    created = fn[(fn['KIND'] == 'opp') & (fn['CM'] == current_month)].groupby('TEAM')['N'].sum()
    leads_created = fn[(fn['KIND'] == 'lead') & (fn['CM'] == current_month)].groupby('TEAM')['N'].sum()
    today = pd.Timestamp.today().normalize()
    month_frac = today.day / (today + pd.offsets.MonthEnd(0)).day
    now = pd.DataFrame({'OPPS_TO_CREATE': pd.Series(team_create)})
    now['OPPS_CREATED'] = created.reindex(now.index).fillna(0)
    now['PACE'] = now['OPPS_CREATED'] / (now['OPPS_TO_CREATE'] * month_frac).replace(0, np.nan)
    now['LEADS_CREATED'] = leads_created.reindex(now.index).fillna(0)
    if RR_TEAM in now.index:
        # RR opportunities/leads are outside the funnel history, so 'created' is unknown here, not zero
        now.loc[RR_TEAM, ['OPPS_CREATED', 'PACE', 'LEADS_CREATED']] = np.nan
    now = now.sort_values('OPPS_TO_CREATE', ascending=False)
    if now['OPPS_TO_CREATE'].sum() > 0:
        n1, n2, n3 = st.columns(3)
        n1.metric("Opps to create this month", f"{now['OPPS_TO_CREATE'].sum():,.0f}",
                  help="Needed for all remaining plan months (rest of this year and next), shifted by the lag profile")
        n2.metric("Opps created to date", f"{now['OPPS_CREATED'].sum():,.0f}")
        n3.metric("Day of month", f"{today.day} ({month_frac:.0%})")
        now.columns = ['Opps to create', 'Opps created', 'Pace vs. straight line', 'Leads created']
        st.dataframe(now.style.format({'Opps to create': '{:,.0f}', 'Opps created': '{:,.0f}',
                                       'Pace vs. straight line': '{:.0%}', 'Leads created': '{:,.0f}'}, na_rep='—'),
                     use_container_width=True)
    else:
        st.info(f"Nothing needs creating this month for {year} bookings under the lag profile.")

    # ---- 4. Rates & assumptions ----
    with st.expander("Rates and assumptions"):
        st.markdown(
            f"- **ARR per booking:** bookings ARR / closed-won bookings (BOOKING = 'Booking'), close months {close_rng[0]} to {close_rng[1]}.\n"
            f"- **Opp to booking, lead-path share:** opportunities created {cohort_rng[0]} to {cohort_rng[1]} "
            "(3 months held back to let them resolve), BOOKING not null.\n"
            "- **Lead to opp:** lead records created in the same cohort that became eligible opportunities.\n"
            f"- **Fallback:** teams with fewer than {MIN_BOOKINGS} bookings in the window use company rates; "
            "teams with fewer than 200 lead records use the company lead-to-opp rate.\n"
            "- **Teams:** split owner for bookings, deal owner for opportunities and leads; pre-2026 SS segment re-map "
            "applied (this page only). Plan 'Analytics SMB' is treated as SS - Analytics Mid Market.\n"
            "- **Revenue Recovery:** included in plan and actuals (RR actuals from the REVENUE_RETENTION_SEMANTIC semantic "
            "view, 1P RR products). RR is kept out of the rate history and uses company rates; 2026 RR plan comes from "
            "ANAPLAN_2026_BACKUP, which has no RR line yet.\n"
            "- **Excluded from rates:** Revenue Recovery, Do Not Report, System Admin, "
            "Customer Success, InterTrade; Rate Reduction opportunities and BOOKING = 'Other' from bookings.")
        rt = teams[['BOOKINGS', 'ARR_PER_BOOKING', 'OPPS', 'OPP_TO_BOOKING', 'LEAD_PATH_SHARE', 'LEADS',
                    'LEAD_TO_OPP', 'FALLBACK']].sort_values('BOOKINGS', ascending=False)
        rt.loc['Company'] = [company['BOOKINGS'], company['ARR_PER_BOOKING'], company['OPPS'], company['OPP_TO_BOOKING'],
                             company['LEAD_PATH_SHARE'], company['LEADS'], company['LEAD_TO_OPP'], False]
        st.dataframe(rt.style.format({'BOOKINGS': '{:,.0f}', 'ARR_PER_BOOKING': '${:,.0f}', 'OPPS': '{:,.0f}',
                                      'OPP_TO_BOOKING': '{:.1%}', 'LEAD_PATH_SHARE': '{:.1%}', 'LEADS': '{:,.0f}',
                                      'LEAD_TO_OPP': '{:.1%}'}), use_container_width=True)
        lag_df = lag.rename_axis('Months from opp created to booked').reset_index(name='Share')
        st.dataframe(lag_df.style.format({'Share': '{:.1%}'}), use_container_width=True)
        missing = sorted(set(plan_team['TEAM']) - set(teams.index))
        if missing:
            st.warning("Plan teams with no booking history (company rates used): " + ", ".join(missing))
        no_fc = sorted(set(plan_team['TEAM']) - set(fc[fc['GRAIN'] == 'team']['SEGMENT']))
        if no_fc:
            st.warning("Plan teams with no ML forecast segment (outlook shows actuals only): " + ", ".join(no_fc))

# ============================================================================
# PAGE: LEAD SOURCE
# Bookings, win/loss and open pipeline by lead source. Bookings use the same split-weighted logic as
# load_actuals (so they reconcile to ex-RR actuals). Revenue Recovery is excluded throughout; the ML
# comparison removes the RR plan and MANUAL_ADJ from the aggregate forecast to stay like for like.
# Open/lost deals have no bookings ARR, so they are valued at COMMISSIONABLE_ARR.
# ============================================================================
elif page == "Lead Source":
    st.title("Lead Source")
    st.caption("Bookings, win rates and open pipeline by lead source. Revenue Recovery is excluded on this page.")

    SOURCES = LEAD_SOURCES

    @st.cache_data(ttl=3600)
    def load_lead_source():
        return session.sql(f"""
            WITH fx AS (
                SELECT CURRENCY_CODE AS currency, TO_CHAR(STARTING_DATE, 'YYYY-MM') AS month_key, 1 / EXCHANGE_RATE AS rate
                FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CURRENCY_EXCHANGE_RATE
            ),
            base AS (
                SELECT d.OPP_ID, d.DEAL_STAGE, d.BOOKING, d.MONTH_CLOSED, d.LEAD_SOURCE_CATEGORY_2 AS CAT2,
                       d.OPP_CREATED_DATE::DATE AS CREATED, d.ESTIMATED_CLOSE_DATE::DATE AS ECD, d.DAYS_OPP_TO_CLOSE,
                       {lead_source_sql('d')} AS SRC,
                       IFF(d.DEAL_STAGE = 'Closed Won', d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE, d.COMMISSIONABLE_ARR)
                         / IFF(d.CURRENCY_CODE IN ('AUD', 'CAD', 'EUR'), f.rate, 1) * os.SPLIT_PERCENTAGE / 100 AS ARR
                FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
                JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os
                    ON os.OPPORTUNITY_ID = d.OPP_ID AND os.OPPORTUNITY_SPLIT_TYPE = 'Commissionable ARR'
                JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o ON o.OPPORTUNITY_ID = d.OPP_ID
                LEFT JOIN fx f ON f.currency = d.CURRENCY_CODE
                    AND f.month_key = IFF(d.DEAL_STAGE = 'Closed Won', d.MONTH_CLOSED, TO_CHAR(CURRENT_DATE(), 'YYYY-MM'))
                WHERE COALESCE(o.OPPORTUNITY_TYPE, '') <> 'Rate Reduction'
                  AND os.EMPLOYEE_REPORTING_GROUP NOT IN ('Do Not Report', 'System Admin', 'Customer Success', 'Revenue Recovery')
            ),
            opp AS (
                SELECT OPP_ID, ANY_VALUE(SRC) AS SRC, ANY_VALUE(CAT2) AS CAT2, MIN(CREATED) AS CREATED, MIN(ECD) AS ECD,
                       ANY_VALUE(MONTH_CLOSED) AS MONTH_CLOSED, SUM(ARR) AS ARR, MAX(DAYS_OPP_TO_CLOSE) AS CYCLE_DAYS,
                       CASE WHEN ANY_VALUE(DEAL_STAGE) = 'Closed Won' AND COALESCE(ANY_VALUE(BOOKING), '') <> 'Other' THEN 'won'
                            WHEN ANY_VALUE(DEAL_STAGE) IN ('Closed Lost', 'Closed Won - Cancelled')
                              OR ANY_VALUE(DEAL_STAGE) ILIKE 'Decline%' OR ANY_VALUE(DEAL_STAGE) ILIKE 'No Commitment%' THEN 'lost'
                            WHEN ANY_VALUE(DEAL_STAGE) IN ('Qualification', 'Discovery', 'Proof', 'Negotiation') THEN 'open'
                       END AS OUTCOME
                FROM base GROUP BY 1
            )
            SELECT 'booked' AS KIND, SRC, TO_DATE(MONTH_CLOSED || '-01') AS MONTH, 'won' AS OUTCOME,
                   COUNT(DISTINCT OPP_ID) AS N, SUM(ARR) AS ARR, NULL AS MED_CYCLE_DAYS
            FROM base
            WHERE DEAL_STAGE = 'Closed Won' AND MONTH_CLOSED >= '2023-01' AND MONTH_CLOSED <= TO_CHAR(CURRENT_DATE(), 'YYYY-MM')
              AND COALESCE(BOOKING, '') <> 'Other' AND NOT (COALESCE(BOOKING, '') = '' AND ARR < 0)
            GROUP BY 1, 2, 3, 4
            UNION ALL
            SELECT 'cohort', SRC, DATE_TRUNC('quarter', CREATED), OUTCOME, COUNT(*), SUM(ARR),
                   MEDIAN(IFF(OUTCOME = 'won' AND CYCLE_DAYS >= 0, CYCLE_DAYS, NULL))
            FROM opp WHERE OUTCOME IN ('won', 'lost') AND COALESCE(CAT2, '') <> 'Revenue Recovery'
              AND CREATED >= '2023-01-01' AND CREATED < DATE_TRUNC('month', CURRENT_DATE())
            GROUP BY 1, 2, 3, 4
            UNION ALL
            SELECT 'open', SRC, GREATEST(DATE_TRUNC('month', ECD), DATE_TRUNC('month', CURRENT_DATE())), 'open',
                   COUNT(*), SUM(ARR), NULL
            FROM opp WHERE OUTCOME = 'open' AND COALESCE(CAT2, '') <> 'Revenue Recovery'
              AND ECD < DATEADD(month, 3, DATE_TRUNC('month', CURRENT_DATE()))
            GROUP BY 1, 2, 3, 4
        """).to_pandas()

    with st.spinner("Loading lead source data..."):
        ls = load_lead_source()
    ls['MONTH'] = pd.to_datetime(ls['MONTH'])
    ls[['N', 'ARR', 'MED_CYCLE_DAYS']] = ls[['N', 'ARR', 'MED_CYCLE_DAYS']].astype(float)
    this_month = pd.Timestamp.today().normalize().replace(day=1)
    this_q = this_month.to_period('Q').start_time

    sel = st.multiselect("Filter lead sources", SOURCES, default=SOURCES, key='ls_sources')
    if not sel:
        st.info("Select at least one lead source.")
        st.stop()
    ls = ls[ls['SRC'].isin(sel)]
    order = [s for s in SOURCES if s in sel]
    src_scale = alt.Scale(domain=order)

    booked = ls[ls['KIND'] == 'booked']
    cohort = ls[ls['KIND'] == 'cohort']
    open_p = ls[ls['KIND'] == 'open']

    # Trailing win rates from the 8 most recent mature quarters (the last two created quarters are still open)
    mature_end = this_q - pd.DateOffset(months=3)
    win_start = mature_end - pd.DateOffset(months=24)
    hist = cohort[(cohort['MONTH'] >= win_start) & (cohort['MONTH'] < mature_end)]
    h = hist.pivot_table(index='SRC', columns='OUTCOME', values='N', aggfunc='sum', fill_value=0.0) \
            .reindex(columns=['won', 'lost'], fill_value=0.0)
    h_arr = hist[hist['OUTCOME'] == 'won'].groupby('SRC')['ARR'].sum()
    h_cycle = hist[hist['OUTCOME'] == 'won'].groupby('SRC')['MED_CYCLE_DAYS'].median()
    stats = pd.DataFrame({
        'Win rate': h['won'] / (h['won'] + h['lost']),
        'Won': h['won'], 'Lost': h['lost'],
        'ARR per win': h_arr / h['won'],
        'Median days to close': h_cycle,
    }).reindex([s for s in order if s in h.index])

    # Expected bookings by source and month. Current month = Forecast Overview month-pacing method (MTD +
    # open pipeline x PACING_RATES + incoming + RR actual/pipeline), so it ties to Total Coverage. Later months =
    # open pipeline closing that month x trailing win rate, with RR at its finance forecast.
    @st.cache_data(ttl=600)
    def load_ls_pacing(current_month):
        return session.sql(f"""
            WITH fx AS (
                SELECT CURRENCY_CODE AS currency, TO_CHAR(STARTING_DATE, 'YYYY-MM') AS month_key, 1 / EXCHANGE_RATE AS rate
                FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CURRENCY_EXCHANGE_RATE
            ),
            fx_latest AS (
                SELECT currency, rate FROM fx
                QUALIFY ROW_NUMBER() OVER (PARTITION BY currency ORDER BY month_key DESC) = 1
            )
            SELECT 'mtd' AS KIND, {lead_source_sql('d')} AS SRC, NULL AS CLOSE_WINDOW, NULL AS AGE_BUCKET,
                   COUNT(DISTINCT d.OPP_ID) AS N,
                   SUM((CASE WHEN d.CURRENCY_CODE IN ('AUD','CAD','EUR')
                             THEN d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE / COALESCE(f.rate, fl.rate)
                             ELSE d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE END) * os.SPLIT_PERCENTAGE / 100) AS ARR
            FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
            JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os
                ON os.OPPORTUNITY_ID = d.OPP_ID AND os.OPPORTUNITY_SPLIT_TYPE = 'Commissionable ARR'
            JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o ON o.OPPORTUNITY_ID = d.OPP_ID
            LEFT JOIN fx f ON f.currency = d.CURRENCY_CODE AND f.month_key = TO_CHAR(d.ESTIMATED_CLOSE_DATE, 'YYYY-MM')
            LEFT JOIN fx_latest fl ON fl.currency = d.CURRENCY_CODE
            WHERE d.DEAL_STAGE = 'Closed Won'
                AND TO_CHAR(d.ESTIMATED_CLOSE_DATE, 'YYYY-MM') = '{current_month}'
                AND COALESCE(o.OPPORTUNITY_TYPE, '') <> 'Rate Reduction'
                AND COALESCE(d.BOOKING, '') <> 'Other'
                AND NOT (COALESCE(d.BOOKING, '') = '' AND d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE < 0)
                AND os.EMPLOYEE_REPORTING_GROUP NOT IN
                    ('Do Not Report', 'System Admin', 'Customer Success', 'Revenue Recovery')
            GROUP BY 1, 2, 3, 4
            UNION ALL
            SELECT 'pipe', {lead_source_sql('d')},
                CASE WHEN d.ESTIMATED_CLOSE_DATE < CURRENT_DATE() THEN 'Past Due'
                     WHEN d.ESTIMATED_CLOSE_DATE <= LAST_DAY(CURRENT_DATE()) THEN 'This Month'
                     ELSE 'Later' END,
                CASE WHEN DATEDIFF('day', d.DEAL_CREATED_DATE, CURRENT_DATE()) <= 14 THEN '0-14d'
                     WHEN DATEDIFF('day', d.DEAL_CREATED_DATE, CURRENT_DATE()) <= 30 THEN '15-30d'
                     WHEN DATEDIFF('day', d.DEAL_CREATED_DATE, CURRENT_DATE()) <= 90 THEN '31-90d'
                     WHEN DATEDIFF('day', d.DEAL_CREATED_DATE, CURRENT_DATE()) <= 180 THEN '91-180d'
                     ELSE '180d+' END,
                COUNT(DISTINCT d.OPP_ID),
                SUM((CASE WHEN d.CURRENCY_CODE IN ('AUD','CAD','EUR')
                          THEN d.COMMISSIONABLE_ARR / COALESCE(fl.rate, 1)
                          ELSE d.COMMISSIONABLE_ARR END) * os.SPLIT_PERCENTAGE / 100)
            FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
            JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os
                ON os.OPPORTUNITY_ID = d.OPP_ID AND os.OPPORTUNITY_SPLIT_TYPE = 'Commissionable ARR'
            JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o ON o.OPPORTUNITY_ID = d.OPP_ID
            LEFT JOIN fx_latest fl ON fl.currency = d.CURRENCY_CODE
            WHERE d.BOOKING = 'Pipeline'
                AND d.DEAL_TYPE IN ('opportunity from lead', 'direct opportunity')
                AND COALESCE(o.OPPORTUNITY_TYPE, '') <> 'Rate Reduction'
                AND os.EMPLOYEE_REPORTING_GROUP NOT IN
                    ('Do Not Report', 'System Admin', 'Customer Success', 'Revenue Recovery')
            GROUP BY 1, 2, 3, 4
        """).to_pandas()

    months3 = [this_month + pd.DateOffset(months=i) for i in range(3)]
    cur_key = this_month.strftime('%Y-%m')

    def pace_rate(window, age):
        return PACING_RATES[pacing_window][window if window in ('This Month', 'Past Due') else 'Later'].get(age, 0)

    lp = load_ls_pacing(cur_key)
    lp[['N', 'ARR']] = lp[['N', 'ARR']].astype(float)
    lp_pipe = lp[lp['KIND'] == 'pipe'].copy()
    lp_pipe['EXPECTED'] = lp_pipe['ARR'] * [pace_rate(w, a) for w, a in zip(lp_pipe['CLOSE_WINDOW'], lp_pipe['AGE_BUCKET'])]
    cur_booked = lp[lp['KIND'] == 'mtd'].groupby('SRC')['ARR'].sum()
    cur_pipe = lp_pipe.groupby('SRC').agg(N=('N', 'sum'), ARR=('ARR', 'sum'), EXPECTED=('EXPECTED', 'sum')).reset_index()
    cur_pipe['MONTH'] = this_month

    # Revenue Recovery this month: actual RR bookings + RR pipeline at pacing rates (as Forecast Overview)
    rr_pipe = load_rr_pipeline()
    rr_pipe_exp = float((rr_pipe['PIPELINE_ARR'].astype(float)
                         * [pace_rate(w, a) for w, a in zip(rr_pipe['CLOSE_WINDOW'], rr_pipe['AGE_BUCKET'])]).sum()) \
        if len(rr_pipe) else 0.0
    rr_now = rr_month_arr().get(cur_key, 0.0) + rr_pipe_exp
    days_in_month = (this_month + pd.offsets.MonthEnd(0)).day
    days_elapsed = pd.Timestamp.today().day
    incoming = INCOMING_REMAINING.get(days_elapsed, 0) if days_in_month - days_elapsed > 0 else 0

    # Later months: open pipeline dated that month x trailing win rate
    op = open_p[open_p['MONTH'] > this_month].groupby(['SRC', 'MONTH'])[['N', 'ARR']].sum().reset_index()
    op['EXPECTED'] = op['ARR'] * op['SRC'].map(stats['Win rate']).fillna(0.0)
    op = pd.concat([cur_pipe[cur_pipe['SRC'].isin(order)], op], ignore_index=True)
    op['WIN_RATE'] = op['EXPECTED'] / op['ARR'].where(op['ARR'] != 0)
    exp_tbl = op.pivot_table(index='SRC', columns='MONTH', values='EXPECTED', aggfunc='sum') \
                .reindex(index=order, columns=months3).fillna(0.0)
    exp_tbl[this_month] = exp_tbl[this_month] + cur_booked.reindex(order).fillna(0.0)
    # Revenue Recovery has no lead-source pipeline; later months use its finance forecast (RR plan + MANUAL_ADJ)
    mkeys = [m.strftime('%Y-%m') for m in months3]
    rr_fc = pd.Series(rr_plan_month(), dtype=float).reindex(mkeys).fillna(0.0) \
        + pd.Series(MANUAL_ADJ, dtype=float).reindex(mkeys).fillna(0.0)
    rr_fc.index = months3
    rr_fc[this_month] = rr_now
    INCOMING_ROW = 'Incoming (not yet in pipeline)'
    inc_fc = pd.Series(0.0, index=months3)
    inc_fc[this_month] = incoming
    exp_tbl.loc[RR_TEAM] = rr_fc
    exp_tbl.loc[INCOMING_ROW] = inc_fc

    # Table — expected bookings, current month through 3 months out
    show_exp = exp_tbl.copy()
    show_exp.columns = [c.strftime('%Y-%m') for c in show_exp.columns]
    show_exp['Total'] = show_exp.sum(axis=1)
    show_exp.loc['Total'] = show_exp.sum(axis=0)
    st.dataframe(show_exp.style.format("${:,.0f}"))
    st.caption(f"{this_month:%b %Y} uses the Forecast Overview month-pacing method (booked so far + open pipeline at "
               f"{WINDOW_LABELS[pacing_window].lower()} pacing rates + incoming + Revenue Recovery actual/pipeline), so its "
               "total ties to Total Coverage. Later months = open pipeline closing that month × trailing win rate, "
               "with Revenue Recovery at its finance forecast.")

    # Expected bookings vs ML forecast
    st.subheader("Expected Bookings vs ML Forecast")
    LS_PERIODS = {'This month': (0, 1), 'Next month': (1, 1), 'Next 3 months': (0, 3)}
    period = st.radio("Period", list(LS_PERIODS), index=2, horizontal=True, key='ls_period')
    start_off, n_months = LS_PERIODS[period]
    pmonths = months3[start_off:start_off + n_months]
    period_label = pmonths[0].strftime('%b %Y') if len(pmonths) == 1 else \
        f"{pmonths[0]:%b %Y} - {pmonths[-1]:%b %Y}"

    agg_fc = forecast_df[forecast_df['GRAIN'] == 'aggregate'].copy()
    agg_fc['MONTH'] = pd.to_datetime(agg_fc['PERIOD_DATE'].astype(str).str.strip('"')).dt.to_period('M').dt.to_timestamp()
    agg_fc['MKEY'] = agg_fc['MONTH'].dt.strftime('%Y-%m')
    # Full ML forecast, as on Forecast Overview / Team Breakdown (includes the RR finance forecast)
    ml = agg_fc.set_index('MONTH')['PREDICTED_ARR'].astype(float).reindex(pmonths)

    pop = op[op['MONTH'].isin(pmonths)]
    by_src = pop.groupby('SRC').agg(OPEN_OPPS=('N', 'sum'), PIPELINE=('ARR', 'sum'), EXPECTED=('EXPECTED', 'sum')) \
                .reindex(order).fillna(0.0)
    by_src['WIN_RATE'] = by_src['EXPECTED'] / by_src['PIPELINE'].where(by_src['PIPELINE'] != 0)
    by_src['BOOKED'] = by_src.index.map(cur_booked).fillna(0.0) if this_month in pmonths else 0.0
    by_src['TOTAL'] = by_src['BOOKED'] + by_src['EXPECTED']
    for row, fc in [(RR_TEAM, rr_fc), (INCOMING_ROW, inc_fc)]:
        by_src.loc[row] = 0.0
        by_src.loc[row, 'WIN_RATE'] = float('nan')
        by_src.loc[row, 'TOTAL'] = fc.reindex(pmonths).sum()
    if this_month not in pmonths:
        by_src = by_src.drop(index=INCOMING_ROW)
    by_src['SHARE'] = by_src['TOTAL'] / by_src['TOTAL'].sum() if by_src['TOTAL'].sum() else 0.0
    by_src = by_src[['BOOKED', 'OPEN_OPPS', 'PIPELINE', 'WIN_RATE', 'EXPECTED', 'TOTAL', 'SHARE']]
    tot = by_src.sum()
    total_ml = ml.sum() if ml.notna().any() else float('nan')
    needed = total_ml - tot['TOTAL']

    m1, m2, m3 = st.columns(3)
    m1.metric(f"Booked + expected ({period_label})", f"${tot['TOTAL'] / 1e6:.1f}M")
    m2.metric("ML forecast", f"${total_ml / 1e6:.1f}M" if pd.notna(total_ml) else "—")
    m3.metric("Gap to ML forecast", f"${-needed / 1e6:+.1f}M" if pd.notna(needed) else "—",
              delta=f"{-needed / total_ml:+.0%} vs ML forecast" if pd.notna(needed) and total_ml else None,
              delta_color="normal",
              help="Booked + expected minus the ML forecast. This month includes incoming (deals not yet in "
                   "pipeline), as on Forecast Overview; for later months a shortfall is the amount that must come "
                   "from deals not yet in the pipeline.")
    by_src.loc['Total'] = tot
    by_src.loc['Total', 'WIN_RATE'] = tot['EXPECTED'] / tot['PIPELINE'] if tot['PIPELINE'] else float('nan')
    by_src.loc['Total', 'SHARE'] = 1.0 if tot['TOTAL'] else float('nan')
    st.dataframe(
        by_src.rename(columns={'BOOKED': 'Booked so far', 'OPEN_OPPS': 'Open opps', 'PIPELINE': 'Open pipeline',
                               'WIN_RATE': 'Expected rate', 'EXPECTED': 'Expected from pipeline',
                               'TOTAL': 'Booked + expected', 'SHARE': 'Share'})
        .style.format({'Booked so far': '${:,.0f}', 'Open opps': '{:,.0f}', 'Open pipeline': '${:,.0f}',
                       'Expected rate': '{:.1%}', 'Expected from pipeline': '${:,.0f}', 'Booked + expected': '${:,.0f}',
                       'Share': '{:.1%}'}, na_rep='—'))
    st.caption("Current month: open pipeline = all open opportunities (dated this month, past due or later) at "
               "the Forecast Overview pacing rates by deal age; booked so far uses estimated close date in the month. "
               "Later months: open opportunities dated that month at the trailing win rate (Expected rate = expected "
               "÷ pipeline). Pipeline valued at Commissionable ARR. The ML forecast matches the other pages. "
               "Unknown lead sources are excluded, so this month can differ from Total Coverage by their small amount.")

    chart_src = st.selectbox("Monthly view", ['All selected sources'] + order, key='ls_chart_src')
    srcs = order if chart_src == 'All selected sources' else [chart_src]
    month_rows = []
    for m in pmonths:
        b = cur_booked.reindex(srcs).fillna(0.0).sum() if m == this_month else 0.0
        e = op[(op['MONTH'] == m) & op['SRC'].isin(srcs)]['EXPECTED'].sum()
        month_rows += [{'MONTH': m, 'SERIES': 'Booked so far', 'ORDER': 0, 'ARR': b},
                       {'MONTH': m, 'SERIES': 'Expected from open pipeline', 'ORDER': 1, 'ARR': e}]
        if chart_src == 'All selected sources':
            rr_m = rr_fc.get(m, 0.0)
            month_rows.append({'MONTH': m, 'SERIES': 'Revenue Recovery', 'ORDER': 2, 'ARR': rr_m})
            month_rows.append({'MONTH': m, 'SERIES': INCOMING_ROW, 'ORDER': 3, 'ARR': inc_fc.get(m, 0.0)})
            if pd.notna(ml.get(m)):
                month_rows.append({'MONTH': m, 'SERIES': 'Gap to ML forecast', 'ORDER': 4,
                                   'ARR': max(ml[m] - b - e - rr_m - inc_fc.get(m, 0.0), 0.0)})
    mdf = pd.DataFrame(month_rows)
    layers = alt.Chart(mdf).mark_bar().encode(
        x=alt.X('yearmonth(MONTH):T', title='Month'),
        y=alt.Y('ARR:Q', title='ARR', axis=alt.Axis(format='$,.0s'), stack=True),
        color=alt.Color('SERIES:N', title=None,
                        sort=['Booked so far', 'Expected from open pipeline', 'Revenue Recovery', INCOMING_ROW,
                              'Gap to ML forecast']),
        order=alt.Order('ORDER:Q'),
        tooltip=[alt.Tooltip('yearmonth(MONTH):T', title='Month'), alt.Tooltip('SERIES:N', title='Component'),
                 alt.Tooltip('ARR:Q', format='$,.0f')])
    if chart_src == 'All selected sources':
        ml_df = pd.DataFrame({'MONTH': ml.index, 'ML': ml.values}).dropna()
        layers = layers + alt.Chart(ml_df).mark_tick(thickness=3, size=40, color='black').encode(
            x='yearmonth(MONTH):T', y='ML:Q',
            tooltip=[alt.Tooltip('yearmonth(MONTH):T', title='Month'),
                     alt.Tooltip('ML:Q', format='$,.0f', title='ML forecast')])
    st.altair_chart(layers.properties(height=320, title=f"{chart_src}: booked and expected bookings"))
    if chart_src == 'All selected sources':
        st.caption("Black tick = ML forecast. The ML forecast is not split by lead source, so it is shown "
                   "only for all selected sources.")

    # Actual bookings — prior 12 complete months
    st.subheader("Actual Bookings — Prior 12 Months")
    a12 = booked[(booked['MONTH'] >= this_month - pd.DateOffset(months=12)) & (booked['MONTH'] < this_month)]
    if len(a12) > 0:
        actual_pivot = a12.pivot_table(index='SRC', columns='MONTH', values='ARR', aggfunc='sum').reindex(
            [s for s in order if s in set(a12['SRC'])]).sort_index(axis=1)
        actual_pivot.columns = [c.strftime('%Y-%m') for c in actual_pivot.columns]
        actual_pivot['Total'] = actual_pivot.sum(axis=1)
        actual_pivot.loc['Total'] = actual_pivot.sum(axis=0)
        st.dataframe(actual_pivot.style.format("${:,.0f}", na_rep="—"))
    else:
        st.info("No closed-won bookings found for the selected lead sources in the prior 12 months.")

    # Bookings by year
    st.subheader("Bookings by Year")
    yr = booked.assign(YEAR=booked['MONTH'].dt.year).pivot_table(index='SRC', columns='YEAR', values='ARR',
                                                                 aggfunc='sum', fill_value=0.0)
    yr = yr.reindex([s for s in order if s in yr.index])
    ytd = booked[(booked['MONTH'].dt.year == this_month.year) & (booked['MONTH'] < this_month)].groupby('SRC')['ARR'].sum()
    ly = booked[(booked['MONTH'].dt.year == this_month.year - 1)
                & (booked['MONTH'] < this_month - pd.DateOffset(years=1))].groupby('SRC')['ARR'].sum()
    yr.columns = [f"{c} YTD" if c == this_month.year else str(c) for c in yr.columns]
    last_col = yr.columns[-1]
    yr[f'Share of {last_col}'] = yr[last_col] / yr[last_col].sum() if yr[last_col].sum() else 0.0
    yr['YTD vs last year'] = (ytd / ly - 1).reindex(yr.index)
    yr.loc['Total'] = yr.sum()
    yr.loc['Total', 'YTD vs last year'] = ytd.sum() / ly.sum() - 1 if ly.sum() else float('nan')
    fmt = {c: '${:,.0f}' for c in yr.columns}
    fmt[f'Share of {last_col}'] = '{:.1%}'
    fmt['YTD vs last year'] = '{:+.1%}'
    st.dataframe(yr.style.format(fmt, na_rep='—'))
    st.caption(f"Split-weighted Closed Won bookings ARR, same rules as the Forecast Overview actuals (excluding RR). "
               f"YTD vs last year compares complete months through {(this_month - pd.DateOffset(months=1)):%b} "
               "with the same months a year earlier; the current month is excluded.")

    # Win rates
    st.subheader("Win Rates")
    st.caption(f"Trailing win rates use opportunities created {win_start:%b %Y} to "
               f"{(mature_end - pd.DateOffset(days=1)):%b %Y} (8 mature quarters) and drive the expected bookings above.")
    st.dataframe(stats.style.format({'Win rate': '{:.1%}', 'Won': '{:,.0f}', 'Lost': '{:,.0f}',
                                     'ARR per win': '${:,.0f}', 'Median days to close': '{:,.0f}'}, na_rep='—'))
    wr = cohort.pivot_table(index=['SRC', 'MONTH'], columns='OUTCOME', values='N', aggfunc='sum', fill_value=0.0)
    wr = wr.reindex(columns=['won', 'lost'], fill_value=0.0).reset_index()
    wr['WIN_RATE'] = wr['won'] / (wr['won'] + wr['lost'])
    base_wr = alt.Chart(wr).encode(
        x=alt.X('MONTH:T', title='Opportunity created (quarter)', axis=alt.Axis(format='%Y Q%q')),
        y=alt.Y('WIN_RATE:Q', title='Win rate', axis=alt.Axis(format='%')),
        color=alt.Color('SRC:N', title=None, scale=src_scale, legend=alt.Legend(orient='top')),
        tooltip=[alt.Tooltip('MONTH:T', format='%Y Q%q', title='Created'), alt.Tooltip('SRC:N', title='Source'),
                 alt.Tooltip('WIN_RATE:Q', format='.1%', title='Win rate'),
                 alt.Tooltip('won:Q', format=',.0f', title='Won'), alt.Tooltip('lost:Q', format=',.0f', title='Lost')])
    st.altair_chart(
        (base_wr.transform_filter(alt.datum.MONTH < mature_end.value / 1e6).mark_line(point=True)
         + base_wr.transform_filter(alt.datum.MONTH >= (mature_end - pd.DateOffset(months=3)).value / 1e6)
                  .mark_line(point=True, strokeDash=[4, 3]))
        .properties(height=320, title="Win rate by quarter created")
    )
    st.caption("Won ÷ (won + lost). Lost = Closed Lost, Decline, No Commitment, Closed Won - Cancelled; Duplicate, "
               "Invalid Vendor, Exempted, On Hold and Escalation are left out. The last two quarters are still open "
               "and shown dashed; their rates will move.")

    with st.expander("Open pipeline by source and month"):
        detail = op.copy()
        detail['MONTH'] = detail['MONTH'].dt.strftime('%Y-%m')
        st.dataframe(detail.rename(columns={'SRC': 'Source', 'MONTH': 'Close month', 'N': 'Open opps',
                                            'ARR': 'Pipeline', 'WIN_RATE': 'Win rate', 'EXPECTED': 'Expected'})
                     .style.format({'Open opps': '{:,.0f}', 'Pipeline': '${:,.0f}', 'Win rate': '{:.1%}',
                                    'Expected': '${:,.0f}'}), hide_index=True)

    with st.expander("Definitions"):
        st.markdown(
            "**Lead source** comes from DEALS_DATA.LEAD_SOURCE_CATEGORY_1/2:\n"
            "- **Inbound:** Inbound and Website Plus (website, email, SPS events).\n"
            "- **Outbound**, **Internal Referral** and **Community** as labelled.\n"
            "- **Channel:** External Referral with category 2 = Channel.\n"
            "- **External Referral:** all other External Referral (customer, logistics), excluding Revenue Recovery.\n"
            "- **Campaign / Add-on:** lead source 'Other' — campaign-driven add-on sales to existing customers "
            "(Additional Username Campaign through 2024, VDR Solution, PDF Order Automation, Analytics master contracts).\n"
            "- **Unknown / blank** lead sources are excluded (about $24K of 2026 bookings).\n\n"
            "**Values.** Won deals use bookings ARR; open and lost deals use Commissionable ARR (bookings ARR is "
            "zero until a deal is won). Split-weighted, FX-converted for AUD/CAD/EUR, excluding Rate Reduction and "
            "the Do Not Report, System Admin, Customer Success and Revenue Recovery split teams.\n\n"
            "**Win rates** are counts, not ARR: lost deals often have no amount filled in, which would overstate an "
            "ARR-based win rate.")

# ============================================================================
# PAGE 5: PIPELINE HEALTH (IN DEV)
# Historic open pipeline rebuilt from SALESFORCE.LEAD_OPPORTUNITY_STATUS_HISTORY (status start/end
# dates), restricted to legitimate deals via the lead/deal cleanup rules R1-R8 plus the bookings
# report's admin-team and rate-reduction exclusions. Unlike the rest of the app, Revenue Recovery is
# EXCLUDED here (rule R1): it is program volume, not organic demand.
# ============================================================================
elif page == "Pipeline Health (In Dev)":
    st.title("Pipeline health")
    st.caption("In development. Open pipeline as of the 1st of each month, rebuilt from Salesforce status history "
               "and limited to legitimate deals (see Definitions below). Revenue Recovery is excluded on this page.")

    @st.cache_data(ttl=3600)
    def load_pipeline_health(sources):
        # sources comes only from LEAD_SOURCES (multiselect options), never free text
        src_in = ", ".join("'" + s + "'" for s in sources if s in LEAD_SOURCES) or "''"
        return session.sql("""
            WITH d AS (
                SELECT d.*, o.OPPORTUNITY_TYPE AS OPP_TYPE,
                       COALESCE(d.PRIMARY_CAMPAIGN_NAME, '') AS CN, COALESCE(d.OPPORTUNITY_NAME, '') AS ONM,
                       COALESCE(d.OPP_ID, d.LEAD_ID) AS DEAL_KEY
                FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
                LEFT JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o ON o.OPPORTUNITY_ID = d.OPP_ID
                WHERE COALESCE(d.OPP_ID, d.LEAD_ID) IS NOT NULL
            ),
            r8 AS (
                SELECT PRIMARY_CAMPAIGN_NAME, MONTH_CREATED FROM d
                WHERE DEAL_TYPE = 'unconverted lead' AND COALESCE(LEAD_SOURCE_CATEGORY_1, '') <> 'Community'
                  AND PRIMARY_CAMPAIGN_NAME IS NOT NULL
                GROUP BY 1, 2 HAVING COUNT(*) >= 1000
            ),
            c AS (
                SELECT d.DEAL_KEY, d.OPP_ID, d.BOOKING, d.MONTH_CLOSED, d.BOOKINGS_AMOUNT_CONVERTED AS BK,
                       d.OPPORTUNITY_AMOUNT_CONVERTED AS AMT,
                       IFF(d.LEAD_SOURCE_CATEGORY_1 = 'Community', 1, 0) AS IS_COMMUNITY,
                       __SRC_CASE__ AS SRC,
                       COALESCE(d.DEAL_CREATED_DATE, d.LEAD_CREATED_DATE, d.OPP_CREATED_DATE)::DATE AS CREATED,
                       CASE
                         WHEN d.REVENUE_RECOVERY_TYPE IS NOT NULL OR d.LEAD_LEAD_SOURCE = 'Revenue Recovery'
                              OR d.OPP_LEAD_SOURCE = 'Revenue Recovery' OR d.CN ILIKE '%revenue recovery%' THEN 'R1'
                         WHEN d.ONM ILIKE '%price increase%' OR d.CN ILIKE '%price increase%' THEN 'R2'
                         WHEN d.PRODUCT_CODES = 'MAX' AND COALESCE(d.BOOKINGS_AMOUNT_CONVERTED, 0) = 0
                              AND COALESCE(d.OPPORTUNITY_AMOUNT_CONVERTED, 0) = 0 THEN 'R3'
                         WHEN d.ONM ILIKE 'Netsuite Customer%' OR d.CN ILIKE '%migration%' THEN 'R4'
                         WHEN d.CN ILIKE ANY ('Contract Standardization%', '20__ Variable%', 'CIA/Genius Central%',
                                              'Additional Username Campaign%', 'Finance Campaign%') THEN 'R5'
                         WHEN d.CN ILIKE '%Analytics Prospecting%' THEN 'R6'
                         WHEN d.DEAL_TYPE = 'opportunity from lead' AND d.DAYS_TO_CONVERT > 180
                              AND d.OPPORTUNITY_STAGE ILIKE '%0\\\\%%' ESCAPE '\\\\' THEN 'R7'
                         WHEN d.DEAL_TYPE = 'unconverted lead' AND r8.PRIMARY_CAMPAIGN_NAME IS NOT NULL THEN 'R8'
                         WHEN COALESCE(d.EMPLOYEE_REPORTING_GROUP, '~') IN ('Do Not Report', 'System Admin',
                              'Customer Success', 'Revenue Recovery') THEN 'ADMIN'
                         WHEN COALESCE(d.OPP_TYPE, '') IN ('Rate Reduction', 'Cloned Secondary Opportunity') THEN 'RATE_REDUCTION'
                         ELSE 'KEEP'
                       END AS CLS
                FROM d LEFT JOIN r8 ON r8.PRIMARY_CAMPAIGN_NAME = d.PRIMARY_CAMPAIGN_NAME
                                   AND r8.MONTH_CREATED = d.MONTH_CREATED
            ),
            legit AS (
                SELECT DEAL_KEY, MAX(AMT) AS AMT, MIN(CREATED) AS CREATED, MAX(IS_COMMUNITY) AS IS_COMMUNITY
                FROM c WHERE CLS = 'KEEP' AND SRC IN (__SRC_IN__) GROUP BY 1
            ),
            months AS (
                SELECT M FROM (SELECT DATEADD(month, SEQ4(), '2019-01-01'::DATE) AS M
                               FROM TABLE(GENERATOR(ROWCOUNT => 240)))
                WHERE M <= DATE_TRUNC('month', CURRENT_DATE())
            ),
            hist AS (
                SELECT CURRENT_RECORD_ID AS DEAL_KEY, STATUS_TYPE, START_DATE,
                       COALESCE(END_DATE, '9999-12-31'::DATE) AS END_DATE
                FROM PROD_PROVISIONING.SALESFORCE.LEAD_OPPORTUNITY_STATUS_HISTORY
                WHERE (STATUS_TYPE = 'Opportunity' AND RECORD_STATUS IN ('Qualification', 'Discovery', 'Proof', 'Negotiation'))
                   OR (STATUS_TYPE = 'Lead' AND RECORD_STATUS IN ('Open', 'In Progress', 'Pre-Qualified', 'Qualified',
                       'Working', 'Contacted', 'Open - Not Contacted', 'Escalation', 'Escalation Resolution',
                       'In Progress, Open', 'Working - Contacted via Sendbloom'))
            ),
            open_m AS (
                SELECT mo.M, h.DEAL_KEY, MAX(IFF(h.STATUS_TYPE = 'Opportunity', 1, 0)) AS IS_OPP
                FROM months mo JOIN hist h ON h.START_DATE <= mo.M AND h.END_DATE > mo.M
                GROUP BY 1, 2
            ),
            pipe AS (
                SELECT o.M,
                       SUM(o.IS_OPP) AS OPEN_OPPS,
                       SUM(IFF(o.IS_OPP = 1, l.AMT, 0)) AS OPEN_PIPELINE_ARR,
                       MEDIAN(IFF(o.IS_OPP = 1 AND l.AMT > 0, l.AMT, NULL)) AS MEDIAN_OPP_SIZE,
                       SUM(IFF(o.IS_OPP = 0 AND DATEDIFF(day, l.CREATED, o.M) <= 270 AND l.IS_COMMUNITY = 0, 1, 0)) AS LEADS_270D,
                       SUM(IFF(o.IS_OPP = 0 AND DATEDIFF(day, l.CREATED, o.M) <= 270 AND l.IS_COMMUNITY = 1, 1, 0)) AS COMMUNITY_LEADS_270D,
                       SUM(IFF(o.IS_OPP = 1 AND DATEDIFF(day, l.CREATED, o.M) <= 270, 1, 0)) AS OPPS_270D
                FROM open_m o JOIN legit l ON l.DEAL_KEY = o.DEAL_KEY
                GROUP BY 1
            ),
            bk AS (
                SELECT TO_DATE(MONTH_CLOSED || '-01') AS M, SUM(BK) AS BOOKINGS_ARR, COUNT(*) AS WON_DEALS,
                       MEDIAN(BK) AS MEDIAN_WON_SIZE
                FROM (SELECT OPP_ID, ANY_VALUE(MONTH_CLOSED) AS MONTH_CLOSED, MAX(BK) AS BK
                      FROM c WHERE CLS = 'KEEP' AND SRC IN (__SRC_IN__) AND BOOKING = 'Booking' AND OPP_ID IS NOT NULL GROUP BY 1)
                WHERE MONTH_CLOSED >= '2019-01' AND MONTH_CLOSED <= TO_CHAR(CURRENT_DATE(), 'YYYY-MM')
                GROUP BY 1
            ),
            sp AS (
                SELECT s.OPPORTUNITY_ID AS OPP_ID, s.OPPORTUNITY_SPLIT_EMPLOYEE_ID AS REP
                FROM PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT s
                JOIN (SELECT DISTINCT OPP_ID FROM c WHERE CLS = 'KEEP' AND SRC IN (__SRC_IN__) AND OPP_ID IS NOT NULL) l
                  ON l.OPP_ID = s.OPPORTUNITY_ID
                WHERE s.OPPORTUNITY_SPLIT_TYPE = 'Commissionable ARR' AND s.SPLIT_PERCENTAGE > 0
                  AND s.OPPORTUNITY_SPLIT_EMPLOYEE_ID IS NOT NULL
                  AND COALESCE(s.EMPLOYEE_REPORTING_GROUP, '') NOT IN ('Do Not Report', 'System Admin',
                      'Customer Success', 'Revenue Recovery')
            ),
            reps AS (
                SELECT o.M, COUNT(DISTINCT sp.REP) AS PIPELINE_REPS
                FROM open_m o JOIN sp ON sp.OPP_ID = o.DEAL_KEY
                WHERE o.IS_OPP = 1
                GROUP BY 1
            )
            SELECT p.M AS MONTH, p.OPEN_OPPS, p.OPEN_PIPELINE_ARR, p.LEADS_270D, p.COMMUNITY_LEADS_270D,
                   p.OPPS_270D, r.PIPELINE_REPS, b.BOOKINGS_ARR, b.WON_DEALS, p.MEDIAN_OPP_SIZE, b.MEDIAN_WON_SIZE
            FROM pipe p
            LEFT JOIN reps r ON r.M = p.M
            LEFT JOIN bk b ON b.M = p.M
            ORDER BY 1
        """.replace('__SRC_CASE__', lead_source_sql('d')).replace('__SRC_IN__', src_in)).to_pandas()

    ph_sources = st.multiselect("Lead sources", LEAD_SOURCES, default=LEAD_SOURCES, key='ph_sources')
    if not ph_sources:
        st.info("Select at least one lead source.")
        st.stop()
    with st.spinner("Rebuilding monthly pipeline history..."):
        ph = load_pipeline_health(tuple(sorted(ph_sources)))

    ph['MONTH'] = pd.to_datetime(ph['MONTH'])
    num_cols = ['OPEN_OPPS', 'OPEN_PIPELINE_ARR', 'LEADS_270D', 'COMMUNITY_LEADS_270D', 'OPPS_270D',
                'PIPELINE_REPS', 'BOOKINGS_ARR', 'WON_DEALS', 'MEDIAN_OPP_SIZE', 'MEDIAN_WON_SIZE']
    ph[num_cols] = ph[num_cols].astype(float)
    ph = ph.sort_values('MONTH').reset_index(drop=True)
    this_month = pd.Timestamp.today().normalize().replace(day=1)
    # Bookings for the current month are partial; next-quarter bookings need 3 complete months ahead.
    ph.loc[ph['MONTH'] >= this_month, ['BOOKINGS_ARR', 'WON_DEALS', 'MEDIAN_WON_SIZE']] = float('nan')
    ph['NEXT_Q_BOOKINGS'] = ph['BOOKINGS_ARR'][::-1].rolling(3, min_periods=3).sum()[::-1]
    ph['AVG_OPP_SIZE'] = ph['OPEN_PIPELINE_ARR'] / ph['OPEN_OPPS']
    ph['AVG_WON_SIZE'] = ph['BOOKINGS_ARR'] / ph['WON_DEALS']
    ph['PIPELINE_PER_REP'] = ph['OPEN_PIPELINE_ARR'] / ph['PIPELINE_REPS']
    ph['COVERAGE'] = ph['NEXT_Q_BOOKINGS'] / ph['OPEN_PIPELINE_ARR']

    # ---- KPIs: latest month start vs one year earlier ----
    latest = ph.iloc[-1]
    prior = ph[ph['MONTH'] == latest['MONTH'] - pd.DateOffset(years=1)]
    prior = prior.iloc[0] if len(prior) else None

    def _yoy(col):
        if prior is None or pd.isna(prior[col]) or pd.isna(latest[col]) or prior[col] == 0:
            return None
        return f"{latest[col] / prior[col] - 1:+.1%} YoY"

    st.subheader(f"As of {latest['MONTH']:%b 1, %Y}")
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Open pipeline", f"${latest['OPEN_PIPELINE_ARR'] / 1e6:,.1f}M", _yoy('OPEN_PIPELINE_ARR'))
    k2.metric("Open opportunities", f"{latest['OPEN_OPPS']:,.0f}", _yoy('OPEN_OPPS'))
    k3.metric("Average open opp", f"${latest['AVG_OPP_SIZE']:,.0f}", _yoy('AVG_OPP_SIZE'))
    k4.metric("Pipeline per rep", f"${latest['PIPELINE_PER_REP'] / 1e3:,.0f}K", _yoy('PIPELINE_PER_REP'))

    # ---- Open pipeline value vs closed won bookings ----
    st.subheader("Open pipeline vs closed won bookings")
    st.caption("Open pipeline = legitimate opportunities in Qualification, Discovery, Proof or Negotiation on the 1st "
               "of the month, valued at current opportunity amount (USD). Closed won = legitimate won bookings ARR "
               "closed in that month. Closing rate = closed won ÷ open pipeline. The current month is left off "
               "until it is complete.")
    val = ph.loc[ph['MONTH'] >= this_month - pd.DateOffset(years=4), ['MONTH', 'OPEN_PIPELINE_ARR', 'BOOKINGS_ARR']].copy()
    val['CLOSING_RATE'] = val['BOOKINGS_ARR'] / val['OPEN_PIPELINE_ARR']
    val_long = val.melt(['MONTH', 'CLOSING_RATE'], var_name='SERIES', value_name='ARR').dropna(subset=['ARR'])
    val_long['SERIES'] = val_long['SERIES'].map({'OPEN_PIPELINE_ARR': 'Open pipeline',
                                                 'BOOKINGS_ARR': 'Closed won bookings'})
    lines = alt.Chart(val_long).mark_line(point=False).encode(
        x=alt.X('MONTH:T', title=None),
        y=alt.Y('ARR:Q', title='USD', axis=alt.Axis(format='$~s')),
        color=alt.Color('SERIES:N', title=None, legend=alt.Legend(orient='top'),
                        sort=['Open pipeline', 'Closed won bookings']),
        tooltip=[alt.Tooltip('MONTH:T', format='%b %Y', title='Month'), alt.Tooltip('SERIES:N', title='Series'),
                 alt.Tooltip('ARR:Q', format='$,.0f'),
                 alt.Tooltip('CLOSING_RATE:Q', format='.1%', title='Closing rate')]
    )
    # Year markers: light gray dashed rule at each Jan 1 inside the window
    years = pd.DataFrame({'MONTH': [m for m in val['MONTH'] if m.month == 1 and m > val['MONTH'].min()]})
    year_rules = alt.Chart(years).mark_rule(color='lightgray', strokeDash=[4, 4]).encode(x='MONTH:T')
    st.altair_chart((year_rules + lines).properties(height=320))
    recent = val.dropna(subset=['BOOKINGS_ARR']).tail(12)
    if len(recent):
        st.caption(f"Last 12 complete months: {recent['BOOKINGS_ARR'].sum() / recent['OPEN_PIPELINE_ARR'].sum():.1%} "
                   "of open pipeline value closed won each month on average.")

    # ---- Open deal counts by phase ----
    st.subheader("Open deals created in the last 270 days")
    st.caption("Lead phase = unconverted leads plus converted deals before conversion, in an open lead status "
               "(Nurture and On Hold are treated as parked). Community leads are shown separately because retailer "
               "enablement waves create large one-off spikes (e.g. the UNFI program in Jul 2026).")
    cnt_long = ph[['MONTH', 'LEADS_270D', 'COMMUNITY_LEADS_270D', 'OPPS_270D']].melt(
        'MONTH', var_name='PHASE', value_name='DEALS')
    cnt_long['PHASE'] = cnt_long['PHASE'].map({'OPPS_270D': 'Opportunity phase',
                                               'LEADS_270D': 'Lead phase (non-Community)',
                                               'COMMUNITY_LEADS_270D': 'Lead phase (Community)'})
    st.altair_chart(
        alt.Chart(cnt_long).mark_area().encode(
            x=alt.X('MONTH:T', title=None),
            y=alt.Y('DEALS:Q', title='Open deals', stack=True),
            color=alt.Color('PHASE:N', title=None, legend=alt.Legend(orient='top'),
                            sort=['Opportunity phase', 'Lead phase (non-Community)', 'Lead phase (Community)']),
            order=alt.Order('PHASE:N', sort='descending'),
            tooltip=[alt.Tooltip('MONTH:T', format='%b %Y', title='Month'), alt.Tooltip('PHASE:N', title='Phase'),
                     alt.Tooltip('DEALS:Q', format=',.0f', title='Open deals')]
        ).properties(height=320)
    )

    # ---- Opp count vs average opp size ----
    left, right = st.columns(2)
    with left:
        st.subheader("Open opportunity count")
        st.altair_chart(
            alt.Chart(ph).mark_line().encode(
                x=alt.X('MONTH:T', title=None),
                y=alt.Y('OPEN_OPPS:Q', title='Open opportunities', scale=alt.Scale(zero=False)),
                tooltip=[alt.Tooltip('MONTH:T', format='%b %Y', title='Month'),
                         alt.Tooltip('OPEN_OPPS:Q', format=',.0f', title='Open opps')]
            ).properties(height=260)
        )
        st.subheader("Closed won count")
        st.altair_chart(
            alt.Chart(ph.dropna(subset=['WON_DEALS'])).mark_line().encode(
                x=alt.X('MONTH:T', title=None),
                y=alt.Y('WON_DEALS:Q', title='Closed won deals', scale=alt.Scale(zero=False)),
                tooltip=[alt.Tooltip('MONTH:T', format='%b %Y', title='Month'),
                         alt.Tooltip('WON_DEALS:Q', format=',.0f', title='Closed won')]
            ).properties(height=260)
        )
        st.caption("Legitimate won deals closed in the month (current month left off).")
    with right:
        st.subheader("Average open opportunity size")
        opp_sz = ph[['MONTH', 'AVG_OPP_SIZE', 'MEDIAN_OPP_SIZE']].melt('MONTH', var_name='STAT', value_name='USD') \
            .dropna().replace({'STAT': {'AVG_OPP_SIZE': 'Average', 'MEDIAN_OPP_SIZE': 'Median'}})
        st.altair_chart(
            alt.Chart(opp_sz).mark_line().encode(
                x=alt.X('MONTH:T', title=None),
                y=alt.Y('USD:Q', title='USD', axis=alt.Axis(format='$,.0f'), scale=alt.Scale(zero=False)),
                color=alt.Color('STAT:N', title=None, legend=alt.Legend(orient='top'), sort=['Average', 'Median']),
                tooltip=[alt.Tooltip('MONTH:T', format='%b %Y', title='Month'), alt.Tooltip('STAT:N', title='Stat'),
                         alt.Tooltip('USD:Q', format='$,.0f', title='Open opp size')]
            ).properties(height=260)
        )
        st.caption("Median uses open opportunities with an amount entered (many open opps are still $0).")
        st.subheader("Average won deal size")
        won_sz = ph[['MONTH', 'AVG_WON_SIZE', 'MEDIAN_WON_SIZE']].melt('MONTH', var_name='STAT', value_name='USD') \
            .dropna().replace({'STAT': {'AVG_WON_SIZE': 'Average', 'MEDIAN_WON_SIZE': 'Median'}})
        st.altair_chart(
            alt.Chart(won_sz).mark_line().encode(
                x=alt.X('MONTH:T', title=None),
                y=alt.Y('USD:Q', title='USD', axis=alt.Axis(format='$,.0f'), scale=alt.Scale(zero=False)),
                color=alt.Color('STAT:N', title=None, legend=alt.Legend(orient='top'), sort=['Average', 'Median']),
                tooltip=[alt.Tooltip('MONTH:T', format='%b %Y', title='Month'), alt.Tooltip('STAT:N', title='Stat'),
                         alt.Tooltip('USD:Q', format='$,.0f', title='Won deal size')]
            ).properties(height=260)
        )
        st.caption("Won deal size = legitimate won bookings ARR per deal closed in the month (current month left off).")

    # ---- Reps and productivity ----
    left, right = st.columns(2)
    with left:
        st.subheader("Pipeline reps")
        st.caption("Distinct reps holding a Commissionable ARR split on an open legitimate opportunity.")
        st.altair_chart(
            alt.Chart(ph.dropna(subset=['PIPELINE_REPS'])).mark_line().encode(
                x=alt.X('MONTH:T', title=None),
                y=alt.Y('PIPELINE_REPS:Q', title='Reps', scale=alt.Scale(zero=False)),
                tooltip=[alt.Tooltip('MONTH:T', format='%b %Y', title='Month'),
                         alt.Tooltip('PIPELINE_REPS:Q', format=',.0f', title='Reps')]
            ).properties(height=260)
        )
    with right:
        st.subheader("Open pipeline per rep")
        st.caption("Open pipeline divided by pipeline reps.")
        st.altair_chart(
            alt.Chart(ph.dropna(subset=['PIPELINE_PER_REP'])).mark_line().encode(
                x=alt.X('MONTH:T', title=None),
                y=alt.Y('PIPELINE_PER_REP:Q', title='USD', axis=alt.Axis(format='$~s'), scale=alt.Scale(zero=False)),
                tooltip=[alt.Tooltip('MONTH:T', format='%b %Y', title='Month'),
                         alt.Tooltip('PIPELINE_PER_REP:Q', format='$,.0f', title='Pipeline per rep')]
            ).properties(height=260)
        )

    # ---- Does pipeline predict bookings? ----
    st.subheader("Does pipeline predict bookings?")
    st.caption("Correlations from Jan 2020 through the latest month with three complete months of bookings ahead. "
               "Growth = log change vs the same month a year earlier. 'Holding X constant' is a partial correlation.")
    corr = ph.set_index('MONTH')[['OPEN_PIPELINE_ARR', 'OPEN_OPPS', 'PIPELINE_REPS', 'NEXT_Q_BOOKINGS']].copy()
    growth = np.log(corr / corr.shift(12))
    growth = growth[(growth.index >= '2020-01-01')].dropna()
    levels = corr[(corr.index >= '2020-01-01')].dropna()

    def _partial(df, y, x, z):
        r = df[[y, x, z]].corr()
        ryx, ryz, rxz = r.loc[y, x], r.loc[y, z], r.loc[x, z]
        return (ryx - ryz * rxz) / np.sqrt((1 - ryz ** 2) * (1 - rxz ** 2))

    if len(growth) >= 24:
        g = growth.corr()
        y = 'NEXT_Q_BOOKINGS'
        corr_rows = [
            {'Driver': 'Open pipeline $',
             'Levels': levels.corr().loc['OPEN_PIPELINE_ARR', y],
             'YoY growth': g.loc['OPEN_PIPELINE_ARR', y],
             'YoY growth, holding reps constant': _partial(growth, y, 'OPEN_PIPELINE_ARR', 'PIPELINE_REPS')},
            {'Driver': 'Open opportunity count',
             'Levels': levels.corr().loc['OPEN_OPPS', y],
             'YoY growth': g.loc['OPEN_OPPS', y],
             'YoY growth, holding reps constant': _partial(growth, y, 'OPEN_OPPS', 'PIPELINE_REPS')},
            {'Driver': 'Pipeline reps',
             'Levels': levels.corr().loc['PIPELINE_REPS', y],
             'YoY growth': g.loc['PIPELINE_REPS', y],
             'YoY growth, holding reps constant': float('nan')},
        ]
        corr_df = pd.DataFrame(corr_rows).set_index('Driver')
        c1, c2 = st.columns([3, 1])
        c1.dataframe(corr_df.style.format('{:.2f}', na_rep='—'))
        cov = ph.dropna(subset=['NEXT_Q_BOOKINGS'])
        cov = cov[cov['MONTH'] >= '2020-01-01']
        c2.metric("Next-quarter bookings per $1 of open pipeline",
                  f"${cov['NEXT_Q_BOOKINGS'].sum() / cov['OPEN_PIPELINE_ARR'].sum():.2f}",
                  f"{len(growth)} months", delta_color="off")
    else:
        st.info("Not enough history to compute growth correlations.")

    with st.expander("Monthly data"):
        show = ph[['MONTH', 'OPEN_PIPELINE_ARR', 'OPEN_OPPS', 'AVG_OPP_SIZE', 'OPPS_270D', 'LEADS_270D',
                   'COMMUNITY_LEADS_270D', 'PIPELINE_REPS', 'PIPELINE_PER_REP', 'BOOKINGS_ARR', 'NEXT_Q_BOOKINGS']].copy()
        show['MONTH'] = show['MONTH'].dt.strftime('%Y-%m')
        st.dataframe(show.sort_values('MONTH', ascending=False).style.format({
            'OPEN_PIPELINE_ARR': '${:,.0f}', 'OPEN_OPPS': '{:,.0f}', 'AVG_OPP_SIZE': '${:,.0f}',
            'OPPS_270D': '{:,.0f}', 'LEADS_270D': '{:,.0f}', 'COMMUNITY_LEADS_270D': '{:,.0f}',
            'PIPELINE_REPS': '{:,.0f}', 'PIPELINE_PER_REP': '${:,.0f}', 'BOOKINGS_ARR': '${:,.0f}',
            'NEXT_Q_BOOKINGS': '${:,.0f}'}, na_rep='—'), hide_index=True)

    with st.expander("Definitions"):
        st.markdown(
            "**Legitimate deals.** Rows from FINANCE_SHARE.DEALS_DATA, first matching rule decides:\n"
            "- **R1 Revenue Recovery:** REVENUE_RECOVERY_TYPE set, lead/opp lead source 'Revenue Recovery', or "
            "campaign contains 'revenue recovery'.\n"
            "- **R2 Price increase:** opportunity or campaign name contains 'price increase'.\n"
            "- **R3 Product provisioning:** PRODUCT_CODES = 'MAX' with $0 bookings and opportunity amount.\n"
            "- **R4 Migrations:** opportunity name starts with 'Netsuite Customer' or campaign contains 'Migration'.\n"
            "- **R5 Contract / admin:** Contract Standardization, 20__ Variable, CIA/Genius Central, "
            "Additional Username Campaign, Finance Campaign.\n"
            "- **R6 Prospecting list upload:** campaign contains 'Analytics Prospecting'.\n"
            "- **R7 Stale-lead cleanup:** opportunity from a lead over 180 days old at conversion, stage contains '0%'.\n"
            "- **R8 Marketing list load:** unconverted lead in a non-Community campaign that created 1,000+ "
            "unconverted leads that month.\n"
            "- **Also excluded:** split teams Do Not Report, System Admin, Customer Success, Revenue Recovery; "
            "opportunity types Rate Reduction and Cloned Secondary Opportunity.\n\n"
            "**Open status** comes from SALESFORCE.LEAD_OPPORTUNITY_STATUS_HISTORY: opportunity stages Qualification, "
            "Discovery, Proof, Negotiation; lead statuses Open, In Progress, Pre-Qualified, Qualified, Working, "
            "Contacted, Escalation. Stage names before 2017 differ, so history starts in 2019.\n\n"
            "**Known limits.** Opportunities are valued at their current amount, not the amount at the time. "
            "'Reps' are anyone holding a Commissionable ARR split (includes managers/overlays), not quota-carrying "
            "headcount. Leads have no dollar value.")
