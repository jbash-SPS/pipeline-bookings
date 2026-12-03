CREATE OR REPLACE PROCEDURE "FORECAST_PIPELINE_RUN"()
RETURNS VARCHAR
LANGUAGE PYTHON
RUNTIME_VERSION = '3.11'
PACKAGES = ('snowflake-snowpark-python','pandas','numpy','statsmodels','prophet','lightgbm','scikit-learn')
HANDLER = 'run'
EXECUTE AS CALLER
AS '
import pandas as pd
import numpy as np
import time
import warnings
warnings.filterwarnings(''ignore'')

def run(session):
    from datetime import date, timedelta
    run_date = date.today()
    train_cutoff = (run_date.replace(day=1) - timedelta(days=62)).strftime(''%Y-%m'')

    aq = """
    WITH fx AS (SELECT CURRENCY_CODE AS currency, TO_CHAR(STARTING_DATE, ''YYYY-MM'') AS month_key, 1/EXCHANGE_RATE AS rate FROM PROD_PROVISIONING.BUSINESS_CENTRAL.CURRENCY_EXCHANGE_RATE),
    nm(src,tgt) AS (SELECT * FROM VALUES
        (''Community Team'',''Community''),(''APAC - Australia'',''Australia''),(''APAC - Asia'',''Asia''),
        (''Retail - Enterprise'',''Retailer - Enterprise''),(''Retail - Mid Market'',''Retailer - Mid Market''),
        (''SS - Analytics Ent'',''SS - Analytics Enterprise''),(''SS - Analytics Mid'',''SS - Analytics Mid Market''),
        (''SS - Mid Market'',''SS - Emerging and Small''),(''SS - Europe'',''Europe Sales'')
    AS t(src,tgt))
    SELECT COALESCE(nm.tgt, os.EMPLOYEE_REPORTING_GROUP) AS sales_team, d.MONTH_CLOSED,
        SUM((CASE WHEN d.CURRENCY_CODE IN (''AUD'',''CAD'',''EUR'') THEN d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE/f.rate ELSE d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE END)*os.SPLIT_PERCENTAGE/100) AS arr_usd
    FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA d
    JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY_SPLIT os ON os.OPPORTUNITY_ID=d.OPP_ID AND os.OPPORTUNITY_SPLIT_TYPE=''Commissionable ARR''
    JOIN PROD_PROVISIONING.SALESFORCE.OPPORTUNITY o ON o.OPPORTUNITY_ID=d.OPP_ID
    LEFT JOIN fx f ON f.currency=d.CURRENCY_CODE AND f.month_key=d.MONTH_CLOSED
    LEFT JOIN nm ON nm.src=os.EMPLOYEE_REPORTING_GROUP
    WHERE d.DEAL_STAGE=''Closed Won'' AND d.MONTH_CLOSED>=''2020-01''
        AND COALESCE(o.OPPORTUNITY_TYPE,'''')<>''Rate Reduction'' AND COALESCE(d.BOOKING,'''')<>''Other''
        AND NOT (COALESCE(d.BOOKING,'''')='''' AND d.BOOKINGS_ANNUALIZED_RECURRING_REVENUE<0)
        AND os.EMPLOYEE_REPORTING_GROUP NOT IN (''Do Not Report'',''System Admin'',''Customer Success'',''Revenue Recovery'')
    GROUP BY 1,2 ORDER BY 1,2
    """
    adf=session.sql(aq).to_pandas(); adf[''MONTH_CLOSED'']=adf[''MONTH_CLOSED''].astype(str)
    aa=adf.groupby(''MONTH_CLOSED'')[''ARR_USD''].sum().reset_index(); aa.columns=[''MONTH_CLOSED'',''ACTUAL_TOTAL'']
    # Score only fully closed months (before the run month); refresh every run so late-booked deals are picked up
    cms=run_date.replace(day=1); mc=(cms-timedelta(days=1)).strftime(''%Y-%m'')
    session.sql(f"UPDATE FORECAST_RESULTS SET ACTUAL_ARR=NULL WHERE ACTUAL_ARR IS NOT NULL AND PERIOD_DATE>=''{cms}''").collect()
    try: session.sql(f"UPDATE FORECAST_RESULTS fr SET ACTUAL_ARR=act.a FROM (SELECT MONTH_CLOSED,SUM(ARR_USD) a FROM ({aq}) GROUP BY 1) act WHERE fr.GRAIN=''aggregate'' AND TO_CHAR(fr.PERIOD_DATE,''YYYY-MM'')=act.MONTH_CLOSED AND act.MONTH_CLOSED<=''{mc}''").collect()
    except: pass
    try: session.sql(f"UPDATE FORECAST_RESULTS fr SET ACTUAL_ARR=act.a FROM (SELECT SALES_TEAM,MONTH_CLOSED,SUM(ARR_USD) a FROM ({aq}) GROUP BY 1,2) act WHERE fr.GRAIN=''team'' AND fr.SEGMENT=act.SALES_TEAM AND TO_CHAR(fr.PERIOD_DATE,''YYYY-MM'')=act.MONTH_CLOSED AND act.MONTH_CLOSED<=''{mc}''").collect()
    except: pass

    scored=session.sql(f"""
        SELECT ''ensemble'' MODEL,HORIZON,ROUND(DIV0(SUM(ABS(PREDICTED_ARR-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1) WMAPE_PCT,ROUND((DIV0(SUM(PREDICTED_ARR),SUM(ACTUAL_ARR))-1)*100,1) BIAS_PCT,COUNT(*) N_PERIODS FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<''{run_date}'' AND GRAIN=''aggregate'' GROUP BY 2
        UNION ALL SELECT ''ets'',HORIZON,ROUND(DIV0(SUM(ABS(ETS_PRED-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1),ROUND((DIV0(SUM(ETS_PRED),SUM(ACTUAL_ARR))-1)*100,1),COUNT(*) FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<''{run_date}'' AND GRAIN=''aggregate'' GROUP BY 2
        UNION ALL SELECT ''prophet'',HORIZON,ROUND(DIV0(SUM(ABS(PROPHET_PRED-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1),ROUND((DIV0(SUM(PROPHET_PRED),SUM(ACTUAL_ARR))-1)*100,1),COUNT(*) FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<''{run_date}'' AND GRAIN=''aggregate'' AND PROPHET_PRED IS NOT NULL GROUP BY 2
        UNION ALL SELECT ''xgboost'',HORIZON,ROUND(DIV0(SUM(ABS(XGBOOST_PRED-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1),ROUND((DIV0(SUM(XGBOOST_PRED),SUM(ACTUAL_ARR))-1)*100,1),COUNT(*) FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<''{run_date}'' AND GRAIN=''aggregate'' GROUP BY 2
        UNION ALL SELECT ''smly'',HORIZON,ROUND(DIV0(SUM(ABS(SMLY_PRED-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1),ROUND((DIV0(SUM(SMLY_PRED),SUM(ACTUAL_ARR))-1)*100,1),COUNT(*) FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<''{run_date}'' AND GRAIN=''aggregate'' GROUP BY 2
        UNION ALL SELECT ''lgbm_v2_pipe'',HORIZON,ROUND(DIV0(SUM(ABS(LGBM_V2_PIPE_PRED-ACTUAL_ARR)),SUM(ACTUAL_ARR))*100,1),ROUND((DIV0(SUM(LGBM_V2_PIPE_PRED),SUM(ACTUAL_ARR))-1)*100,1),COUNT(*) FROM FORECAST_RESULTS WHERE ACTUAL_ARR IS NOT NULL AND RUN_DATE<''{run_date}'' AND GRAIN=''aggregate'' GROUP BY 2
    """).to_pandas()
    if len(scored)>0:
        scored[''SCORED_DATE'']=run_date; scored=scored[[''SCORED_DATE'',''MODEL'',''HORIZON'',''WMAPE_PCT'',''BIAS_PCT'',''N_PERIODS'']]
        session.sql(f"DELETE FROM FORECAST_ACCURACY_SUMMARY WHERE SCORED_DATE=''{run_date}''").collect()
        session.create_dataframe(scored).write.mode(''append'').save_as_table(''FORECAST_ACCURACY_SUMMARY'')

    sd=aa[aa[''MONTH_CLOSED'']<=train_cutoff].copy().sort_values(''MONTH_CLOSED'')
    sv=sd[''ACTUAL_TOTAL''].values.astype(float); sdts=pd.to_datetime(sd[''MONTH_CLOSED'']+''-01'')
    ppdf=session.sql("SELECT MONTH_CREATED,COUNT(*) DC,SUM(BOOKINGS_ANNUALIZED_RECURRING_REVENUE) PB,SUM(COMMISSIONABLE_ARR) PC FROM PROD_PROVISIONING.FINANCE_SHARE.DEALS_DATA WHERE MONTH_CREATED>=''2020-01'' GROUP BY 1 ORDER BY 1").to_pandas()
    ppdf[''MONTH_CREATED'']=ppdf[''MONTH_CREATED''].astype(str); pi=ppdf.set_index(''MONTH_CREATED'')
    pb=pi[''PB''].reindex(sd[''MONTH_CLOSED'']).fillna(0).values.astype(float)
    pc=pi[''PC''].reindex(sd[''MONTH_CLOSED'']).fillna(0).values.astype(float)
    pn=pi[''DC''].reindex(sd[''MONTH_CLOSED'']).fillna(0).values.astype(float)

    # Horizon: forecast through the later of run month + 12 or the last plan/budget month
    lmts=pd.Timestamp(sd[''MONTH_CLOSED''].iloc[-1]+''-01'')
    tgt_end=pd.Timestamp(run_date.replace(day=1))+pd.DateOffset(months=12)
    try:
        pe=session.sql("SELECT GREATEST((SELECT MAX(DATE_TRUNC(''month'',DATE)) FROM PROD_PROVISIONING.FINANCE_SHARE.ALIX_PLAN_2027),(SELECT MAX(TO_DATE(MONTH||''-01'')) FROM PROD_PROVISIONING.FINANCE_SHARE.FORECAST_BUDGET)) PE").collect()[0][''PE'']
        if pe is not None: tgt_end=max(tgt_end,pd.Timestamp(pe))
    except: pass
    FM=(tgt_end.year-lmts.year)*12+(tgt_end.month-lmts.month); mo={}; hr=[]
    from statsmodels.tsa.holtwinters import ExponentialSmoothing
    from prophet import Prophet
    import lightgbm as lgb

    t0=time.time()
    try:
        em=ExponentialSmoothing(sv,seasonal_periods=12,trend=''add'',seasonal=''mul'',initialization_method=''estimated'').fit(optimized=True)
        mo[''ets'']=np.maximum(em.forecast(FM),0); hr.append({''MODEL'':''ets'',''STATUS'':''success'',''ARIMA_PARAMS'':None,''TRAINING_MONTHS'':len(sv),''RUNTIME_SECONDS'':round(time.time()-t0,1)})
    except:
        try:
            em=ExponentialSmoothing(sv,seasonal_periods=12,trend=''add'',seasonal=''add'',initialization_method=''estimated'').fit(optimized=True)
            mo[''ets'']=np.maximum(em.forecast(FM),0); hr.append({''MODEL'':''ets'',''STATUS'':''success (add)'',''ARIMA_PARAMS'':None,''TRAINING_MONTHS'':len(sv),''RUNTIME_SECONDS'':round(time.time()-t0,1)})
        except Exception as e2:
            mo[''ets'']=np.full(FM,np.nan); hr.append({''MODEL'':''ets'',''STATUS'':f''fail:{str(e2)[:50]}'',''ARIMA_PARAMS'':None,''TRAINING_MONTHS'':len(sv),''RUNTIME_SECONDS'':round(time.time()-t0,1)})

    t0=time.time()
    try:
        prdf=pd.DataFrame({''ds'':sdts,''y'':sv}); prm=Prophet(yearly_seasonality=True,weekly_seasonality=False,daily_seasonality=False,seasonality_mode=''multiplicative'')
        prm.fit(prdf); fut=prm.make_future_dataframe(periods=FM,freq=''MS''); prd=prm.predict(fut)
        mo[''prophet'']=np.maximum(prd[''yhat''].iloc[-FM:].values,0); hr.append({''MODEL'':''prophet'',''STATUS'':''success'',''ARIMA_PARAMS'':None,''TRAINING_MONTHS'':len(sv),''RUNTIME_SECONDS'':round(time.time()-t0,1)})
    except Exception as e:
        mo[''prophet'']=np.full(FM,np.nan); hr.append({''MODEL'':''prophet'',''STATUS'':f''fail:{str(e)[:50]}'',''ARIMA_PARAMS'':None,''TRAINING_MONTHS'':len(sv),''RUNTIME_SECONDS'':round(time.time()-t0,1)})

    t0=time.time()
    try:
        def mkf(v):
            d=pd.DataFrame({''y'':v})
            for l in [1,2,3,6,12]: d[f''lag_{l}'']=d[''y''].shift(l)
            d[''month'']=[(i%12)+1 for i in range(len(d))]; d[''quarter_end'']=d[''month''].isin([3,6,9,12]).astype(int); return d.dropna()
        fd=mkf(sv); xm=lgb.LGBMRegressor(n_estimators=200,learning_rate=0.1,max_depth=4,num_leaves=15,verbose=-1,random_state=42); xm.fit(fd.drop(''y'',axis=1),fd[''y''])
        hi=list(sv); xp=[]
        for s in range(FM):
            r={f''lag_{l}'':hi[-l] if l<=len(hi) else 0 for l in [1,2,3,6,12]}; n=((len(sv)+s)%12)+1; r[''month'']=n; r[''quarter_end'']=int(n in [3,6,9,12])
            p=max(xm.predict(pd.DataFrame([r]))[0],0); xp.append(p); hi.append(p)
        mo[''xgboost'']=np.array(xp); hr.append({''MODEL'':''xgboost'',''STATUS'':''success'',''ARIMA_PARAMS'':None,''TRAINING_MONTHS'':len(sv),''RUNTIME_SECONDS'':round(time.time()-t0,1)})
    except Exception as e:
        mo[''xgboost'']=np.full(FM,np.nan); hr.append({''MODEL'':''xgboost'',''STATUS'':f''fail:{str(e)[:50]}'',''ARIMA_PARAMS'':None,''TRAINING_MONTHS'':len(sv),''RUNTIME_SECONDS'':round(time.time()-t0,1)})

    t0=time.time(); mo[''smly'']=np.tile(sv[-12:],FM//12+1)[:FM]; hr.append({''MODEL'':''smly'',''STATUS'':''success'',''ARIMA_PARAMS'':None,''TRAINING_MONTHS'':len(sv),''RUNTIME_SECONDS'':round(time.time()-t0,1)})

    t0=time.time()
    try:
        def mkf2(v,b,c,n):
            d=pd.DataFrame({''y'':v})
            for l in [1,2,3,6,12,13]: d[f''lag_{l}'']=d[''y''].shift(l)
            d[''roll_3'']=d[''y''].rolling(3).mean().shift(1); d[''roll_6'']=d[''y''].rolling(6).mean().shift(1); d[''roll_12'']=d[''y''].rolling(12).mean().shift(1)
            d[''yoy_change'']=(d[''lag_1'']-d[''lag_13''])/d[''lag_13'']; d[''seasonal_ratio'']=d[''lag_1'']/d[''roll_12'']
            d[''month'']=[(i%12)+1 for i in range(len(d))]; d[''quarter_end'']=d[''month''].isin([3,6,9,12]).astype(int)
            sb=pd.Series(b,index=d.index); sc=pd.Series(c,index=d.index); sn=pd.Series(n,index=d.index)
            for k in [1,2,3]: d[f''pb{k}'']=sb.shift(k); d[f''pc{k}'']=sc.shift(k); d[f''pn{k}'']=sn.shift(k)
            d[''pbr1'']=sb.shift(1)/d[''lag_1''].replace(0,np.nan); return d.dropna()
        fd2=mkf2(sv,pb,pc,pn); fc2=[c for c in fd2.columns if c!=''y'']
        lm=lgb.LGBMRegressor(n_estimators=300,learning_rate=0.08,max_depth=5,num_leaves=20,min_child_samples=5,verbose=-1,random_state=42); lm.fit(fd2[fc2],fd2[''y''])
        h2=list(sv); llb=list(pb); llc=list(pc); lln=list(pn); lp=[]
        for s in range(FM):
            r={f''lag_{l}'':h2[-l] if l<=len(h2) else 0 for l in [1,2,3,6,12,13]}
            r[''roll_3'']=np.mean(h2[-3:]); r[''roll_6'']=np.mean(h2[-6:]); r[''roll_12'']=np.mean(h2[-12:])
            r[''yoy_change'']=(r[''lag_1'']-r[''lag_13''])/r[''lag_13''] if r[''lag_13'']!=0 else 0; r[''seasonal_ratio'']=r[''lag_1'']/r[''roll_12''] if r[''roll_12'']!=0 else 1
            n=((len(sv)+s)%12)+1; r[''month'']=n; r[''quarter_end'']=int(n in [3,6,9,12])
            for k in [1,2,3]: r[f''pb{k}'']=llb[-(k+s)] if (k+s)<=len(llb) else llb[0]; r[f''pc{k}'']=llc[-(k+s)] if (k+s)<=len(llc) else llc[0]; r[f''pn{k}'']=lln[-(k+s)] if (k+s)<=len(lln) else lln[0]
            r[''pbr1'']=r[''pb1'']/r[''lag_1''] if r[''lag_1'']!=0 else 1
            p=max(lm.predict(pd.DataFrame([r]))[0],0); lp.append(p); h2.append(p)
        mo[''lgbm_v2_pipe'']=np.array(lp); hr.append({''MODEL'':''lgbm_v2_pipe'',''STATUS'':''success'',''ARIMA_PARAMS'':None,''TRAINING_MONTHS'':len(sv),''RUNTIME_SECONDS'':round(time.time()-t0,1)})
    except Exception as e:
        mo[''lgbm_v2_pipe'']=np.full(FM,np.nan); hr.append({''MODEL'':''lgbm_v2_pipe'',''STATUS'':f''fail:{str(e)[:50]}'',''ARIMA_PARAMS'':None,''TRAINING_MONTHS'':len(sv),''RUNTIME_SECONDS'':round(time.time()-t0,1)})

    em_list=[''ets'',''prophet'',''xgboost'',''smly'',''lgbm_v2_pipe'']
    vld=[mo[m] for m in em_list if m in mo and not np.isnan(mo[m]).any()]
    efc=np.mean(vld,axis=0) if vld else np.full(FM,np.nan)
    fdts=pd.date_range(lmts+pd.DateOffset(months=1),periods=FM,freq=''MS'')

    tadf=adf[adf[''MONTH_CLOSED'']<=train_cutoff].copy()
    ts=tadf.pivot_table(index=''MONTH_CLOSED'',columns=''SALES_TEAM'',values=''ARR_USD'',aggfunc=''sum'').fillna(0).sort_index()
    at=[t for t in ts.columns if ts[t].iloc[-12:].sum()>0]; tf={}
    for team in at:
        v=ts[team].values.astype(float)
        try: m=ExponentialSmoothing(v,seasonal_periods=12,trend=''add'',seasonal=''mul'',initialization_method=''estimated'').fit(optimized=True); tf[team]=np.maximum(m.forecast(FM),0)
        except:
            try: m=ExponentialSmoothing(v,seasonal_periods=12,trend=''add'',seasonal=''add'',initialization_method=''estimated'').fit(optimized=True); tf[team]=np.maximum(m.forecast(FM),0)
            except: tf[team]=np.full(FM,max(v[-12:].mean(),0))
    trs=np.zeros(FM)
    for fc in tf.values(): trs+=fc
    rf=np.where(trs>0,efc/trs,1.0)

    session.sql(f"DELETE FROM FORECAST_RESULTS WHERE RUN_DATE=''{run_date}''").collect()
    session.sql(f"DELETE FROM FORECAST_MODEL_HEALTH WHERE RUN_DATE=''{run_date}''").collect()
    def sf(a,i):
        v=a[i]; return float(v) if not np.isnan(v) else None
    ar=[]
    for hv in range(FM):
        ar.append({''RUN_DATE'':run_date,''GRAIN'':''aggregate'',''SEGMENT'':''ALL'',''PERIOD_DATE'':fdts[hv].date(),''HORIZON'':hv+1,
            ''PREDICTED_ARR'':float(efc[hv]),''ETS_PRED'':sf(mo[''ets''],hv),''PROPHET_PRED'':sf(mo[''prophet''],hv),
            ''XGBOOST_PRED'':sf(mo[''xgboost''],hv),''SMLY_PRED'':sf(mo[''smly''],hv),''LGBM_V2_PIPE_PRED'':sf(mo[''lgbm_v2_pipe''],hv),
            ''ACTUAL_ARR'':None,''RECONCILIATION_FACTOR'':None})
    tr=[]
    for team,fc in tf.items():
        for hv in range(FM):
            tr.append({''RUN_DATE'':run_date,''GRAIN'':''team'',''SEGMENT'':team,''PERIOD_DATE'':fdts[hv].date(),''HORIZON'':hv+1,
                ''PREDICTED_ARR'':float(fc[hv]*rf[hv]),''ETS_PRED'':float(fc[hv]),''PROPHET_PRED'':None,''XGBOOST_PRED'':None,
                ''SMLY_PRED'':None,''LGBM_V2_PIPE_PRED'':None,''ACTUAL_ARR'':None,''RECONCILIATION_FACTOR'':float(rf[hv])})
    allr=ar+tr; rdf=pd.DataFrame(allr)
    rdf=rdf[[''RUN_DATE'',''GRAIN'',''SEGMENT'',''PERIOD_DATE'',''HORIZON'',''PREDICTED_ARR'',''ETS_PRED'',''PROPHET_PRED'',''XGBOOST_PRED'',''SMLY_PRED'',''LGBM_V2_PIPE_PRED'',''ACTUAL_ARR'',''RECONCILIATION_FACTOR'']]
    session.create_dataframe(rdf).write.mode(''append'').save_as_table(''FORECAST_RESULTS'')
    hdf=pd.DataFrame(hr); hdf[''RUN_DATE'']=run_date; hdf=hdf[[''RUN_DATE'',''MODEL'',''STATUS'',''ARIMA_PARAMS'',''TRAINING_MONTHS'',''RUNTIME_SECONDS'']]
    session.create_dataframe(hdf).write.mode(''append'').save_as_table(''FORECAST_MODEL_HEALTH'')
    nok=sum(1 for mn in em_list if mn in mo and not np.isnan(mo[mn]).any())
    return f"Forecast complete: {nok}/5 models, {len(tf)} teams, {len(allr)} rows, FM={FM}, cutoff={train_cutoff}, {run_date}"
';
