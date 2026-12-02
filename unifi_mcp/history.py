"""V5 supervision and conservative radio-change planning. No live writes here."""
import sqlite3, time, threading, math, hashlib, json, copy, re
from contextlib import contextmanager

DAY = 86400
def valid_id(value):
    return isinstance(value,str) and bool(re.fullmatch(r"[A-Za-z0-9_-]+",value))

def rows(result):
    if not isinstance(result,dict) or "error" in result or not isinstance(result.get("data"),list):
        raise ValueError("Incomplete API response")
    data=result["data"]
    if result.get("totalCount",len(data))!=len(data):
        raise ValueError("Truncated API response")
    return data

def plan_radio(table, band, channel=None, width=None, power=None):
    """Pure conservative preview. Never sends a request."""
    if band not in ("ng","na","6e") or not isinstance(table,list):
        raise ValueError("Unsupported radio")
    if not all(isinstance(r,dict) for r in table):
        raise ValueError("Invalid radio table")
    if sum(r.get("radio")==band for r in table)!=1:
        raise ValueError("Missing or ambiguous radio")
    if channel is None and width is None and power is None:
        raise ValueError("No requested change")
    # Regulatory/channel capabilities must be independently verified for other bands.
    if channel is not None and (band!="ng" or type(channel)!=int or channel not in (1,6,11)):
        raise ValueError("Channel outside conservative preview policy")
    if width is not None and (type(width)!=int or width not in (20,40,80) or (band=="ng" and width!=20)):
        raise ValueError("Width outside conservative preview policy")
    if power is not None and power not in ("low","medium","high","auto"):
        raise ValueError("Unsupported power mode")
    before=copy.deepcopy(table)
    after=copy.deepcopy(table)
    target=next(r for r in after if r["radio"]==band)
    if target.get("tx_power_mode")=="disabled":
        raise ValueError("Disabled radio")
    if channel is not None: target["channel"]=channel
    if width is not None: target["ht"]=width
    if power is not None: target["tx_power_mode"]=power
    if before==after: raise ValueError("No actual change")
    return before,after

class History:
    def __init__(self,path,devices,clients,stats,details=None,clock=time.time):
        self.path=path
        self.devices=devices
        self.clients=clients
        self.stats=stats
        self.details=details
        self.client_history=None
        self.clock=clock
        self.guard=threading.Lock()
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS cycles(ts INTEGER PRIMARY KEY, devices INTEGER, clients INTEGER, errors INTEGER, offline INTEGER);
            CREATE TABLE IF NOT EXISTS radios(ts INTEGER, ap TEXT, band REAL, retry REAL, PRIMARY KEY(ts,ap,band));
            CREATE TABLE IF NOT EXISTS associations(ts INTEGER, client TEXT, ap TEXT, PRIMARY KEY(ts,client));
            CREATE TABLE IF NOT EXISTS device_metrics(ts INTEGER, ap TEXT, cpu REAL, memory REAL, tx REAL, rx REAL, PRIMARY KEY(ts,ap));
            CREATE TABLE IF NOT EXISTS radio_config(ts INTEGER, ap TEXT, config TEXT, PRIMARY KEY(ts,ap));
            """)
    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=5)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            with db:
                yield db
        finally:
            db.close()
    @staticmethod
    def number(x,maximum=None):
        return x if type(x) in (float,int) and math.isfinite(x) and x>=0 and (maximum is None or x<=maximum) else None
    def collect(self):
        if not self.guard.acquire(blocking=False): return {"error":"Collection already running"}
        try:
            ts=int(self.clock())
            devices=rows(self.devices())
            if len(devices)>50: raise ValueError("Device safety cap exceeded")
            clients=rows(self.clients())
            radios=[]; metrics=[]; configs=[]; associations=[]; errors=0
            aps={d["id"] for d in devices if valid_id(d.get("id")) and "accessPoint" in d.get("features",[]) and d.get("state")=="ONLINE"}
            for c in clients:
                if c.get("type")=="WIRELESS" and valid_id(c.get("id")) and c.get("uplinkDeviceId") in aps:
                    associations.append((ts,c["id"],c["uplinkDeviceId"]))
            for ap in sorted(aps):
                try:
                    s=self.stats(ap)
                    if "error" in s: raise ValueError("Statistics error")
                    u=s.get("uplink",{})
                    metrics.append((ts,ap,self.number(s.get("cpuUtilizationPct"),100),self.number(s.get("memoryUtilizationPct"),100),self.number(u.get("txRateBps")),self.number(u.get("rxRateBps"))))
                    for r in s.get("interfaces",{}).get("radios",[]):
                        band=self.number(r.get("frequencyGHz"))
                        retry=self.number(r.get("txRetriesPct"),100)
                        if band in (2.4,5,6) and retry is not None: radios.append((ts,ap,band,retry))
                except Exception:
                    errors+=1
                if self.details:
                    try:
                        d=self.details(ap)
                        if "error" in d: raise ValueError("Details error")
                        configs.append((ts,ap,json.dumps(d.get("interfaces",{}).get("radios",[]),sort_keys=True)))
                    except Exception: errors+=1
            with self.db() as db:
                db.execute("INSERT OR REPLACE INTO cycles VALUES(?,?,?,?,?)",(ts,len(devices),len(clients),errors,sum(d.get("state")!="ONLINE" for d in devices)))
                for table,data,n in (("radios",radios,4),("associations",associations,3),("device_metrics",metrics,6),("radio_config",configs,3)):
                    db.executemany("INSERT OR REPLACE INTO "+table+" VALUES("+",".join("?"*n)+")",data)
                for table in ("cycles","radios","associations","device_metrics","radio_config"):
                    db.execute("DELETE FROM "+table+" WHERE ts < ?",(ts-90*DAY,))
            # Client telemetry is independent; failures cannot invalidate radio history.
            if self.client_history is not None:
                try:self.client_history.collect(devices,clients)
                except Exception:pass
            return {"timestamp":ts,"aps":len(aps),"errors":errors}
        finally:
            self.guard.release()
    def summary(self,hours=24):
        if type(hours)!=int or not 1<=hours<=168: return {"error":"Hours must be 1..168"}
        since=int(self.clock())-hours*3600
        with self.db() as db:
            cycles=db.execute("SELECT COUNT(*),MIN(ts),MAX(ts),COALESCE(SUM(errors),0),MAX(offline) FROM cycles WHERE ts>=?",(since,)).fetchone()
            radios=db.execute("SELECT ap,band,COUNT(*),AVG(retry),MAX(retry) FROM radios WHERE ts>=? GROUP BY ap,band ORDER BY AVG(retry) DESC",(since,)).fetchall()
            transitions=db.execute("""WITH t AS (SELECT client,ap,ts,LAG(ap) OVER(PARTITION BY client ORDER BY ts) AS previous,LAG(ts) OVER(PARTITION BY client ORDER BY ts) AS previous_ts FROM associations WHERE ts>=?) SELECT COUNT(*) FROM t WHERE previous!=ap AND ts-previous_ts<=900""",(since,)).fetchone()[0]
        return {"hours":hours,"cycles":cycles[0],"first":cycles[1],"last":cycles[2],"sample_errors":cycles[3],"max_offline":cycles[4],"observed_ap_transitions":transitions,"radios":[{"ap":a,"band":b,"samples":n,"mean_retry_pct":round(m,2),"max_retry_pct":p,"review":n>=12 and m>=15} for a,b,n,m,p in radios],"limitations":"Sampled associations are not actual roaming events; retries alone do not prove interference. No settings changed."}
