-- =============================================================================
-- Ensemble Forecast Pipeline — DDL (v3: ETS+Prophet+XGB+SMLY+LGBMv2_pipe)
-- Horizon = max(run month + 12, last plan/budget month); WMAPE scores closed months only.
-- Creates tables, stored procedure, and weekly task.
-- =============================================================================
USE ROLE PROD_FINANCE_FULLACCESS_ROLE;
USE WAREHOUSE FINANCE_WH;
USE DATABASE PROD_PROVISIONING;
USE SCHEMA FINANCE_SHARE;

-- ============================================================================
-- 1. TABLES
-- ============================================================================

CREATE TABLE IF NOT EXISTS FORECAST_RESULTS (
    RUN_DATE              DATE         NOT NULL,
    GRAIN                 VARCHAR(20)  NOT NULL,
    SEGMENT               VARCHAR(100) NOT NULL,
    PERIOD_DATE           DATE         NOT NULL,
    HORIZON               INT          NOT NULL,
    PREDICTED_ARR         FLOAT,
    ETS_PRED              FLOAT,
    PROPHET_PRED          FLOAT,
    XGBOOST_PRED          FLOAT,
    SMLY_PRED             FLOAT,
    LGBM_V2_PIPE_PRED    FLOAT,
    ACTUAL_ARR            FLOAT,
    RECONCILIATION_FACTOR FLOAT
);

CREATE TABLE IF NOT EXISTS FORECAST_MODEL_HEALTH (
    RUN_DATE          DATE        NOT NULL,
    MODEL             VARCHAR(30) NOT NULL,
    STATUS            VARCHAR(80) NOT NULL,
    ARIMA_PARAMS      VARCHAR(100),
    TRAINING_MONTHS   INT,
    RUNTIME_SECONDS   FLOAT
);

CREATE TABLE IF NOT EXISTS FORECAST_ACCURACY_SUMMARY (
    SCORED_DATE  DATE        NOT NULL,
    MODEL        VARCHAR(30) NOT NULL,
    HORIZON      INT         NOT NULL,
    WMAPE_PCT    FLOAT,
    BIAS_PCT     FLOAT,
    N_PERIODS    INT
);

-- ============================================================================
-- 2. STORED PROCEDURE
-- ============================================================================

-- v4 (deployed 2026-12-03)
-- Based on the live procedure as of 2026-12-03 (forecast_pipeline_run_live_backup_20261203.sql), keeping its
-- actuals refresh (re-pull closed months every run), same-day-excluded scoring and plan-driven horizon length.
-- Changes vs live:
--   1. Europe Sales modelled separately (own 5-model ensemble); top-down ensemble runs on all other teams.
--      Aggregate row = ex-Europe ensemble + Europe ensemble (per-model columns summed the same way).
--   2. Team split = credited headcount (avg last 3 months) x ARR per head (last 12 months), replacing
--      team ETS reconciled to the total.
--   3. Inactive-team rule: a team is zeroed when its last-3-month avg AND its last month are both below
--      10% of its 12-month monthly average.
--   4. Horizon bias correction, h1-h7 only: static factors = 1/(1 + 0.5 * backtest bias), from the
--      rolling backtest (34 cutoffs Jan-2024..Oct-2026). h8+ uncorrected (correction hurt there).
-- Output schema unchanged. Team rows: ETS_PRED = pre-correction allocation, RECONCILIATION_FACTOR = bias factor.
CREATE OR REPLACE PROCEDURE FORECAST_PIPELINE_RUN()
COPY GRANTS
RETURNS VARCHAR
LANGUAGE PYTHON
RUNTIME_VERSION = '3.11'
PACKAGES = ('snowflake-snowpark-python','pandas','numpy','statsmodels','prophet','lightgbm','scikit-learn')
HANDLER = 'run'
EXECUTE AS CALLER
AS $$
import pandas as pd
import numpy as np
import time
import warnings
warnings.filterwarnings('ignore')
from statsmodels.tsa.holtwinters import ExponentialSmoothing
from prophet import Prophet
import lightgbm as lgb

FM = 15  # reset in run() to the plan-driven horizon
EU_TEAM = 'Europe Sales'
MODELS = ['ets', 'prophet', 'xgboost', 'smly', 'lgbm_v2_pipe']
# 1/(1 + 0.5 * bias_h) from the v4 rolling backtest; h8+ left at 1.0
BIAS_H1_H7 = [0.9880, 0.9852, 0.9854, 0.9826, 0.9805, 0.9772, 0.9742]

def m_ets(sv):
    if len(sv) >= 24:
        for s in ['mul', 'add']:
            try: return np.maximum(ExponentialSmoothing(sv, seasonal_periods=12, trend='add', seasonal=s, initialization_method='estimated').fit(optimized=True).forecast(FM), 0)
            except: pass
    return np.maximum(ExponentialSmoothing(sv, trend='add', damped_trend=True, initialization_method='estimated').fit(optimized=True).forecast(FM), 0)

def m_prophet(sv, dts):
    m = Prophet(yearly_seasonality=len(sv) >= 24, weekly_seasonality=False, daily_seasonality=False, seasonality_mode='multiplicative')
    m.fit(pd.DataFrame({'ds': dts, 'y': sv}))
    return np.maximum(m.predict(m.make_future_dataframe(periods=FM, freq='MS'))['yhat'].iloc[-FM:].values, 0)

def m_xgb(sv):
    d = pd.DataFrame({'y': sv})
    for l in [1, 2, 3, 6, 12]: d[f'lag_{l}'] = d['y'].shift(l)
    d['month'] = [(i % 12) + 1 for i in range(len(d))]; d['quarter_end'] = d['month'].isin([3, 6, 9, 12]).astype(int); d = d.dropna()
    if len(d) < 6: raise ValueError('short history')
    xm = lgb.LGBMRegressor(n_estimators=200, learning_rate=0.1, max_depth=4, num_leaves=15, min_child_samples=3, verbose=-1, random_state=42)
    xm.fit(d.drop('y', axis=1), d['y'])
    hi = list(sv); xp = []
    for s in range(FM):
        r = {f'lag_{l}': hi[-l] for l in [1, 2, 3, 6, 12]}; n = ((len(sv) + s) % 12) + 1; r['month'] = n; r['quarter_end'] = int(n in [3, 6, 9, 12])
        p = max(xm.predict(pd.DataFrame([r]))[0], 0); xp.append(p); hi.append(p)
    return np.array(xp)

def m_lgbm(sv, pb, pc, pn):
    d = pd.DataFrame({'y': sv})
    for l in [1, 2, 3, 6, 12, 13]: d[f'lag_{l}'] = d['y'].shift(l)
    d['roll_3'] = d['y'].rolling(3).mean().shift(1); d['roll_6'] = d['y'].rolling(6).mean().shift(1); d['roll_12'] = d['y'].rolling(12).mean().shift(1)
    d['yoy_change'] = (d['lag_1'] - d['lag_13']) / d['lag_13'].replace(0, np.nan); d['seasonal_ratio'] = d['lag_1'] / d['roll_12'].replace(0, np.nan)
    d['month'] = [(i % 12) + 1 for i in range(len(d))]; d['quarter_end'] = d['month'].isin([3, 6, 9, 12]).astype(int)
    for k in [1, 2, 3]: d[f'pb{k}'] = pd.Series(pb).shift(k); d[f'pc{k}'] = pd.Series(pc).shift(k); d[f'pn{k}'] = pd.Series(pn).shift(k)
    d['pbr1'] = pd.Series(pb).shift(1) / d['lag_1'].replace(0, np.nan); d = d.dropna(); fc = [c for c in d.columns if c != 'y']
    if len(d) < 6: raise ValueError('short history')
    lm = lgb.LGBMRegressor(n_estimators=300, learning_rate=0.08, max_depth=5, num_leaves=20, min_child_samples=3, verbose=-1, random_state=42)
    lm.fit(d[fc], d['y'])
    h2 = list(sv); lb = list(pb); lc = list(pc); ln = list(pn); lp = []
    for s in range(FM):
        r = {f'lag_{l}': h2[-l] for l in [1, 2, 3, 6, 12, 13]}
        r['roll_3'] = np.mean(h2[-3:]); r['roll_6'] = np.mean(h2[-6:]); r['roll_12'] = np.mean(h2[-12:])
        r['yoy_change'] = (r['lag_1'] - r['lag_13']) / r['lag_13'] if r['lag_13'] != 0 else 0
        r['seasonal_ratio'] = r['lag_1'] / r['roll_12'] if r['roll_12'] != 0 else 1
        n = ((len(sv) + s) % 12) + 1; r['month'] = n; r['quarter_end'] = int(n in [3, 6, 9, 12])
        for k in [1, 2, 3]:
            r[f'pb{k}'] = lb[-(k + s)] if (k + s) <= len(lb) else lb[0]
            r[f'pc{k}'] = lc[-(k + s)] if (k + s) <= len(lc) else lc[0]
            r[f'pn{k}'] = ln[-(k + s)] if (k + s) <= len(ln) else ln[0]
        r['pbr1'] = r['pb1'] / r['lag_1'] if r['lag_1'] != 0 else 1
        p = max(lm.predict(pd.DataFrame([r])[fc])[0], 0); lp.append(p); h2.append(p)
    return np.array(lp)

def ensemble(sv, dts, pb, pc, pn, label, hr):
    # returns (ensemble mean, {model: preds or NaN array}); appends health rows
    fns = {'ets': lambda: m_ets(sv), 'prophet': lambda: m_prophet(sv, dts), 'xgboost': lambda: m_xgb(sv),
           'smly': lambda: np.resize(sv[-12:], FM).astype(float), 'lgbm_v2_pipe': lambda: m_lgbm(sv, pb, pc, pn)}
    mo = {}
    for name in MODELS:
        t0 = time.time()
        try:
            p = np.asarray(fns[name](), dtype=float)
            if len(p) != FM or np.isnan(p).any(): raise ValueError('bad output')
            mo[name] = p; st = 'success'
        except Exception as e:
            mo[name] = np.full(FM, np.nan); st = f'fail:{str(e)[:40]}'
        hr.append({'MODEL': f'{name}{label}', 'STATUS': st, 'ARIMA_PARAMS': None, 'TRAINING_MONTHS': len(sv), 'RUNTIME_SECONDS': round(time.time() - t0, 1)})
    ok = [mo[m] for m in MODELS if not np.isnan(mo[m]).any()]
    efc = np.mean(ok, axis=0) if ok else np.full(FM, float(np.mean(sv[-3:])))
    return efc, mo

def run(session):
    global FM
    from datetime import date, timedelta
    run_date = date.today()
    train_cutoff = (run_date.replace(day=1) - timedelta(days=62)).strftime('%Y-%m')

    aq = """
    WITH fx AS (SELECT CURRENCY_CODE AS currency, TO_CHAR(STARTING_DATE, 'YYYY-MM') AS month_key, 1/EXCHANGE_RATE AS rate FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CURRENCY_EXCHANGE_RATE),
    nm(src,tgt) AS (SELECT * FROM VALUES
        ('Community Team','Community'),('APAC - Australia','Australia'),('APAC - Asia','Asia'),
        ('Retail - Enterprise','Retailer - Enterprise'),('Retail - Mid Market','Retailer - Mid Market'),
        ('SS - Analytics Ent','SS - Analytics Enterprise'),('SS - Analytics Mid','SS - Analytics Mid Market'),
        ('SS - Mid Market','SS - Emerging and Small'),('SS - Europe','Europe Sales')
    AS t(src,tgt))
    SELECT COALESCE(nm.tgt, os.EMPLOYEE_REPORTING_GROUP) AS sales_team, d.MONTH_CLOSED,
        SUM((CASE WHEN d.CURRENCY_CODE IN ('AUD','CAD','EUR') THEN d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE/f.rate ELSE d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE END)*os.SPLIT_PERCENTAGE/100) AS arr_usd,
        COUNT(DISTINCT IFF(os.SPLIT_PERCENTAGE>0, os.OPPORTUNITY_SPLIT_EMPLOYEE_ID, NULL)) AS hc
    FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
    JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os ON os.OPPORTUNITY_ID=d.OPP_ID AND os.OPPORTUNITY_SPLIT_TYPE='Commissionable ARR'
    JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o ON o.OPPORTUNITY_ID=d.OPP_ID
    LEFT JOIN fx f ON f.currency=d.CURRENCY_CODE AND f.month_key=d.MONTH_CLOSED
    LEFT JOIN nm ON nm.src=os.EMPLOYEE_REPORTING_GROUP
    WHERE d.DEAL_STAGE='Closed Won' AND d.MONTH_CLOSED>='2020-01'
        AND COALESCE(o.OPPORTUNITY_TYPE,'')<>'Rate Reduction' AND COALESCE(d.BOOKING,'')<>'Other'
        AND NOT (COALESCE(d.BOOKING,'')='' AND d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE<0)
        AND os.EMPLOYEE_REPORTING_GROUP NOT IN ('Do Not Report','System Admin','Customer Success','Revenue Recovery')
    GROUP BY 1,2 ORDER BY 1,2
    """
    adf = session.sql(aq).to_pandas(); adf['MONTH_CLOSED'] = adf['MONTH_CLOSED'].astype(str)
    # Score only fully closed months (before the run month); refresh every run so late-booked deals are picked up
    cms = run_date.replace(day=1); mc = (cms - timedelta(days=1)).strftime('%Y-%m')
    session.sql(f"UPDATE FORECAST_RESULTS SET ACTUAL_ARR=NULL WHERE ACTUAL_ARR IS NOT NULL AND PERIOD_DATE>='{cms}'").collect()
    try: session.sql(f"UPDATE FORECAST_RESULTS fr SET ACTUAL_ARR=act.a FROM (SELECT MONTH_CLOSED,SUM(ARR_USD) a FROM ({aq}) GROUP BY 1) act WHERE fr.GRAIN='aggregate' AND TO_CHAR(fr.PERIOD_DATE,'YYYY-MM')=act.MONTH_CLOSED AND act.MONTH_CLOSED<='{mc}'").collect()
    except: pass
    try: session.sql(f"UPDATE FORECAST_RESULTS fr SET ACTUAL_ARR=act.a FROM (SELECT SALES_TEAM,MONTH_CLOSED,SUM(ARR_USD) a FROM ({aq}) GROUP BY 1,2) act WHERE fr.GRAIN='team' AND fr.SEGMENT=act.SALES_TEAM AND TO_CHAR(fr.PERIOD_DATE,'YYYY-MM')=act.MONTH_CLOSED AND act.MONTH_CLOSED<='{mc}'").collect()
    except: pass

    scored = session.sql(f"""
        SELECT 'ensemble' MODEL,HORIZON,ROUND(DIV0(SUM(ABS(PREDICTED_ARR-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1) WMAPE_PCT,ROUND((DIV0(SUM(PREDICTED_ARR),SUM(ACTUAL_ARR))-1)*100,1) BIAS_PCT,COUNT(*) N_PERIODS FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<'{run_date}' AND GRAIN='aggregate' GROUP BY 2
        UNION ALL SELECT 'ets',HORIZON,ROUND(DIV0(SUM(ABS(ETS_PRED-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1),ROUND((DIV0(SUM(ETS_PRED),SUM(ACTUAL_ARR))-1)*100,1),COUNT(*) FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<'{run_date}' AND GRAIN='aggregate' GROUP BY 2
        UNION ALL SELECT 'prophet',HORIZON,ROUND(DIV0(SUM(ABS(PROPHET_PRED-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1),ROUND((DIV0(SUM(PROPHET_PRED),SUM(ACTUAL_ARR))-1)*100,1),COUNT(*) FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<'{run_date}' AND GRAIN='aggregate' AND PROPHET_PRED IS NOT NULL GROUP BY 2
        UNION ALL SELECT 'xgboost',HORIZON,ROUND(DIV0(SUM(ABS(XGBOOST_PRED-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1),ROUND((DIV0(SUM(XGBOOST_PRED),SUM(ACTUAL_ARR))-1)*100,1),COUNT(*) FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<'{run_date}' AND GRAIN='aggregate' GROUP BY 2
        UNION ALL SELECT 'smly',HORIZON,ROUND(DIV0(SUM(ABS(SMLY_PRED-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1),ROUND((DIV0(SUM(SMLY_PRED),SUM(ACTUAL_ARR))-1)*100,1),COUNT(*) FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<'{run_date}' AND GRAIN='aggregate' GROUP BY 2
        UNION ALL SELECT 'lgbm_v2_pipe',HORIZON,ROUND(DIV0(SUM(ABS(LGBM_V2_PIPE_PRED-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1),ROUND((DIV0(SUM(LGBM_V2_PIPE_PRED),SUM(ACTUAL_ARR))-1)*100,1),COUNT(*) FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<'{run_date}' AND GRAIN='aggregate' GROUP BY 2
    """).to_pandas()
    if len(scored) > 0:
        scored['SCORED_DATE'] = run_date; scored = scored[['SCORED_DATE','MODEL','HORIZON','WMAPE_PCT','BIAS_PCT','N_PERIODS']]
        session.sql(f"DELETE FROM FORECAST_ACCURACY_SUMMARY WHERE SCORED_DATE='{run_date}'").collect()
        session.create_dataframe(scored).write.mode('append').save_as_table('FORECAST_ACCURACY_SUMMARY')

    # Training frame: team x month (ARR, credited headcount) through train_cutoff
    tadf = adf[adf['MONTH_CLOSED'] <= train_cutoff]
    arr = tadf.pivot_table(index='MONTH_CLOSED', columns='SALES_TEAM', values='ARR_USD', aggfunc='sum').fillna(0).sort_index()
    hcp = tadf.pivot_table(index='MONTH_CLOSED', columns='SALES_TEAM', values='HC', aggfunc='sum').reindex(index=arr.index, columns=arr.columns).fillna(0)
    months = list(arr.index); dts = pd.to_datetime([m + '-01' for m in months])
    # Horizon: forecast through the later of run month + 12 or the last plan/budget month
    lmts = pd.Timestamp(months[-1] + '-01')
    tgt_end = pd.Timestamp(run_date.replace(day=1)) + pd.DateOffset(months=12)
    try:
        pe = session.sql("SELECT GREATEST((SELECT MAX(DATE_TRUNC('month',DATE)) FROM PROD_PROVISIONING.FINANCE_SHARE.ALIX_PLAN_2027),(SELECT MAX(TO_DATE(MONTH||'-01')) FROM PROD_PROVISIONING.FINANCE_SHARE.FORECAST_BUDGET)) PE").collect()[0]['PE']
        if pe is not None: tgt_end = max(tgt_end, pd.Timestamp(pe))
    except: pass
    FM = (tgt_end.year - lmts.year) * 12 + (tgt_end.month - lmts.month)
    tot = arr.sum(axis=1).values.astype(float)
    eu = arr[EU_TEAM].values.astype(float) if EU_TEAM in arr.columns else np.zeros(len(months))
    xe = tot - eu

    ppdf = session.sql("SELECT MONTH_CREATED,COUNT(*) DC,SUM(BOOKINGS_ANNUALIZED_RECURRING_REVENUE) PB,SUM(COMMISSIONABLE_ARR) PC FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA WHERE MONTH_CREATED>='2020-01' GROUP BY 1 ORDER BY 1").to_pandas()
    ppdf['MONTH_CREATED'] = ppdf['MONTH_CREATED'].astype(str); pi = ppdf.set_index('MONTH_CREATED')
    pb = pi['PB'].reindex(months).fillna(0).values.astype(float)
    pc = pi['PC'].reindex(months).fillna(0).values.astype(float)
    pn = pi['DC'].reindex(months).fillna(0).values.astype(float)

    hr = []
    e_xe, mo_xe = ensemble(xe, dts, pb, pc, pn, '', hr)
    es = next((k for k, v in enumerate(eu) if v > 0), None)
    if es is not None and len(eu) - es >= 6:
        e_eu, mo_eu = ensemble(eu[es:], dts[es:], pb[es:], pc[es:], pn[es:], '_europe', hr)
    else:
        e_eu = np.full(FM, float(eu[es:].mean()) if es is not None else 0.0); mo_eu = {m: e_eu for m in MODELS}

    bf = np.array((BIAS_H1_H7 + [1.0] * FM)[:FM])
    efc = (e_xe + e_eu) * bf
    model_tot = {m: (mo_xe[m] + mo_eu[m]) for m in MODELS}

    # Headcount split for non-Europe teams, with inactive-team zeroing
    A = arr.values.astype(float); H = hcp.values.astype(float); teams = list(arr.columns)
    a12 = A[-12:].sum(0); h12 = H[-12:].sum(0); h3 = H[-3:].mean(0); a3 = A[-3:].mean(0); a1 = A[-1]
    wt = np.clip(np.where(h12 > 0, h3 * a12 / np.where(h12 > 0, h12, 1), 0.0), 0, None)
    inactive = (a3 < 0.10 * a12 / 12) & (a1 < 0.10 * a12 / 12) & (a12 > 0)
    wt[inactive] = 0
    if EU_TEAM in teams: wt[teams.index(EU_TEAM)] = 0
    share = wt / wt.sum() if wt.sum() > 0 else wt

    fdts = pd.date_range(lmts + pd.DateOffset(months=1), periods=FM, freq='MS')

    session.sql(f"DELETE FROM FORECAST_RESULTS WHERE RUN_DATE='{run_date}'").collect()
    session.sql(f"DELETE FROM FORECAST_MODEL_HEALTH WHERE RUN_DATE='{run_date}'").collect()
    def sf(a, i):
        v = a[i]; return float(v) if not np.isnan(v) else None
    ar = []
    for hv in range(FM):
        ar.append({'RUN_DATE': run_date, 'GRAIN': 'aggregate', 'SEGMENT': 'ALL', 'PERIOD_DATE': fdts[hv].date(), 'HORIZON': hv + 1,
            'PREDICTED_ARR': float(efc[hv]), 'ETS_PRED': sf(model_tot['ets'], hv), 'PROPHET_PRED': sf(model_tot['prophet'], hv),
            'XGBOOST_PRED': sf(model_tot['xgboost'], hv), 'SMLY_PRED': sf(model_tot['smly'], hv), 'LGBM_V2_PIPE_PRED': sf(model_tot['lgbm_v2_pipe'], hv),
            'ACTUAL_ARR': None, 'RECONCILIATION_FACTOR': None})
    tr = []
    for k, team in enumerate(teams):
        if team != EU_TEAM and a12[k] <= 0: continue
        raw = e_eu if team == EU_TEAM else e_xe * share[k]
        for hv in range(FM):
            tr.append({'RUN_DATE': run_date, 'GRAIN': 'team', 'SEGMENT': team, 'PERIOD_DATE': fdts[hv].date(), 'HORIZON': hv + 1,
                'PREDICTED_ARR': float(raw[hv] * bf[hv]), 'ETS_PRED': float(raw[hv]), 'PROPHET_PRED': None, 'XGBOOST_PRED': None,
                'SMLY_PRED': None, 'LGBM_V2_PIPE_PRED': None, 'ACTUAL_ARR': None, 'RECONCILIATION_FACTOR': float(bf[hv])})
    allr = ar + tr; rdf = pd.DataFrame(allr)
    rdf = rdf[['RUN_DATE','GRAIN','SEGMENT','PERIOD_DATE','HORIZON','PREDICTED_ARR','ETS_PRED','PROPHET_PRED','XGBOOST_PRED','SMLY_PRED','LGBM_V2_PIPE_PRED','ACTUAL_ARR','RECONCILIATION_FACTOR']]
    session.create_dataframe(rdf).write.mode('append').save_as_table('FORECAST_RESULTS')
    hdf = pd.DataFrame(hr); hdf['RUN_DATE'] = run_date; hdf = hdf[['RUN_DATE','MODEL','STATUS','ARIMA_PARAMS','TRAINING_MONTHS','RUNTIME_SECONDS']]
    session.create_dataframe(hdf).write.mode('append').save_as_table('FORECAST_MODEL_HEALTH')
    nok = sum(1 for m in MODELS if not np.isnan(mo_xe[m]).any())
    nin = [teams[k] for k in range(len(teams)) if inactive[k]]
    return f"Forecast v4 complete: {nok}/5 models (ex-Europe), Europe separate, {len(tr)//FM} teams, inactive={nin}, {len(allr)} rows, FM={FM}, cutoff={train_cutoff}, {run_date}"
$$;


-- ============================================================================
-- 3. WEEKLY TASK
-- ============================================================================

CREATE OR REPLACE TASK FORECAST_WEEKLY_RUN
  WAREHOUSE = 'FINANCE_WH'
  SCHEDULE = 'USING CRON 0 2 * * 0 America/Chicago'
  COMMENT = 'Weekly ensemble bookings forecast (v4: ETS+Prophet+XGB+SMLY+LGBMv2_pipe, Europe separate, headcount team split) — runs Sunday 2 AM CT'
AS
  CALL FORECAST_PIPELINE_RUN();

-- Task is created in suspended state. Enable with:
-- ALTER TASK FORECAST_WEEKLY_RUN RESUME;
