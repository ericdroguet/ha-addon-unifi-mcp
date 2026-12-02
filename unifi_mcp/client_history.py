"""Local-only Wi-Fi telemetry. No writes to UniFi; no raw payload persistence."""
import ipaddress
import math
import re
import sqlite3
import ssl
import time
from contextlib import contextmanager
from collections import Counter

MAC = re.compile(r'[0-9a-f]{2}(?::[0-9a-f]{2}){5}')
SITE = re.compile(r'[A-Za-z0-9_-]+')
PRIVATE = tuple(ipaddress.ip_network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))
COUNTERS = ('tx_retries','wifi_tx_attempts','tx_packets','tx_bytes','rx_bytes')
BANDS = {'ng':2.4,'na':5.,'6e':6.}
RETENTION = 90*86400
MAX_GAP = 900


def mac(v):
    return v.lower() if isinstance(v,str) and MAC.fullmatch(v.lower()) else None


def integer(v):
    return v if type(v) is int and 0 <= v < 2**63 else None


def metric(v,lo,hi):
    return float(v) if type(v) in (int,float) and math.isfinite(v) and lo<=v<=hi else None


def normalize(raw, aps, clients, site_id):
    """Use official inventory for identities. Exclude mismatched AP/site/client.
    Only explicit legacy radio codes identify band; channel alone is ambiguous.
    """
    if not isinstance(raw,list) or len(raw)>1000:
        raise ValueError('Invalid or oversized station response')
    expected={mac(c.get('macAddress')):c for c in clients if c.get('type')=='WIRELESS' and mac(c.get('macAddress'))}
    mapped={mac(a.get('macAddress')):a for a in aps if a.get('state')=='ONLINE' and 'accessPoint' in a.get('features',{}) and mac(a.get('macAddress'))}
    records=[];skipped=0
    multiplicity=Counter(mac(s.get('mac')) for s in raw if isinstance(s,dict))
    for s in raw:
        if not isinstance(s,dict) or s.get('is_wired') is not False:
            continue
        m=mac(s.get('mac')); ap=mapped.get(mac(s.get('ap_mac')))
        c=expected.get(m)
        if not m or multiplicity[m]!=1 or not ap or not c or s.get('site_id')!=site_id or c.get('uplinkDeviceId')!=ap.get('id'):
            skipped+=1;continue
        band=BANDS.get(s.get('radio'))
        uptime=integer(s.get('uptime'))
        records.append(dict(client=m,name=str(c.get('name') or m)[0:120],ap=ap['id'],ap_name=str(ap.get('name') or ap['id'])[0:120],band=band,
            channel=integer(s.get('channel')),rssi=metric(s.get('signal'),-120,-1),noise=metric(s.get('noise'),-130,-1),uptime=uptime,
            association=str(c.get('connectedAt') or ''),**{k:integer(s.get(k)) for k in COUNTERS}))
    return records, len(expected), skipped


def interval(a,b,dt):
    """Never bridge association changes, gaps, resets or missing counters."""
    if not 0<dt<=MAX_GAP or a['ap']!=b['ap'] or a['band']!=b['band'] or a['channel']!=b['channel'] or b['band'] is None or b['channel'] is None:
        return None
    if not a['association'] or a['association']!=b['association'] or a['uptime'] is None or b['uptime'] is None or b['uptime']<a['uptime'] or abs((b['uptime']-a['uptime'])-dt)>90:
        return None
    deltas={}
    for k in COUNTERS:
        x,y=a[k],b[k]
        if x is not None and y is not None:
            if y<x:return None
            deltas[k]=y-x
        else:deltas[k]=None
    if deltas['tx_retries'] is None:return None
    # Do NOT infer UniFi's percentage from tx_packets. Explicit attempts only.
    # This ratio is an experimental proxy, not the dashboard TX retries metric.
    attempts=deltas['wifi_tx_attempts']; retries=deltas['tx_retries']
    ratio_valid=attempts is not None and attempts>0 and retries<=attempts
    return dict(seconds=dt,retries=retries,attempts=attempts if ratio_valid else None,ratio_retries=retries if ratio_valid else None,tx_packets=deltas['tx_packets'],tx_bytes=deltas['tx_bytes'],rx_bytes=deltas['rx_bytes'])


class LocalReader:
    def __init__(self,host,site,key,ca=None,transport=None):
        import httpx
        ip=ipaddress.ip_address(host)
        if ip.version!=4 or not any(ip in n for n in PRIVATE) or not SITE.fullmatch(site) or not key:
            raise ValueError('Private IPv4, explicit site and read-only key required')
        if ca and ca!='/ssl/unifi-ca.pem':raise ValueError('Unsupported CA path')
        self.url=f'https://{ip}/proxy/network/api/s/{site}/stat/sta'
        self.http=httpx.Client(verify=ssl.create_default_context(cafile=ca or None),headers={'X-API-KEY':key,'Accept':'application/json'},timeout=10,follow_redirects=False,trust_env=False,transport=transport)
        self.cooldown=0
    def read(self):
        if time.monotonic()<self.cooldown:raise RuntimeError('Local API cooldown')
        r=self.http.get(self.url)
        if r.status_code in (401,403,429):self.cooldown=time.monotonic()+300
        if r.status_code!=200:raise RuntimeError('Local API HTTP '+str(r.status_code))
        if len(r.content)>5_000_000:raise ValueError('Oversized response')
        p=r.json()
        if not isinstance(p,dict) or p.get('meta',{}).get('rc')!='ok' or not isinstance(p.get('data'),list):raise ValueError('Invalid station response')
        return p['data']


class ClientHistory:
    FIELDS=('client','name','ap','ap_name','band','channel','rssi','noise','uptime','association',*COUNTERS)
    def __init__(self,path,reader,site_id,clock=time.time):
        if not isinstance(site_id,str) or not re.fullmatch(r'[0-9a-f]{24}',site_id):raise ValueError('Explicit legacy site ID required')
        self.path=path;self.reader=reader;self.site_id=site_id;self.clock=clock
        self.state={'last_attempt':None,'last_success':None,'error':None,'matched':0,'expected':0,'with_retry_counter':0,'with_attempt_counter':0}
        with self.db() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS samples(ts INTEGER, client TEXT, name TEXT, ap TEXT, ap_name TEXT, band REAL, channel INTEGER, rssi REAL, noise REAL, uptime INTEGER, association TEXT, tx_retries INTEGER,wifi_tx_attempts INTEGER,tx_packets INTEGER,tx_bytes INTEGER,rx_bytes INTEGER, PRIMARY KEY(ts,client));
            CREATE TABLE IF NOT EXISTS intervals(ts INTEGER,client TEXT,name TEXT,ap TEXT,ap_name TEXT,band REAL,channel INTEGER,seconds INTEGER,retries INTEGER,attempts INTEGER,ratio_retries INTEGER,tx_packets INTEGER,tx_bytes INTEGER,rx_bytes INTEGER,rssi REAL,PRIMARY KEY(ts,client));
            CREATE INDEX IF NOT EXISTS intervals_client ON intervals(client,ts);
            CREATE INDEX IF NOT EXISTS samples_client ON samples(client,ts);''')
    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=5);db.row_factory=sqlite3.Row
        try:
            db.execute('PRAGMA journal_mode=WAL')
            with db:yield db
        finally:db.close()
    def collect(self,devices,clients):
        ts=int(self.clock()); self.state['last_attempt']=ts
        try:
            data,expected,skipped=normalize(self.reader(),devices,clients,self.site_id)
            if expected and not data:raise ValueError('No verified station matches; inspect permissions/site/schema')
            with self.db() as db:
                for b in data:
                    p=db.execute('SELECT * FROM samples WHERE client=? AND ts<? ORDER BY ts DESC LIMIT 1',(b['client'],ts)).fetchone()
                    if p:
                        v=interval(p,b,ts-p['ts'])
                        if v:
                            db.execute('INSERT OR REPLACE INTO intervals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(ts,b['client'],b['name'],b['ap'],b['ap_name'],b['band'],b['channel'],v['seconds'],v['retries'],v['attempts'],v['ratio_retries'],v['tx_packets'],v['tx_bytes'],v['rx_bytes'],b['rssi']))
                    db.execute('INSERT OR REPLACE INTO samples VALUES('+','.join('?' for _ in range(1+len(self.FIELDS)))+')',(ts,*(b[k] for k in self.FIELDS)))
                for t in ('samples','intervals'):db.execute('DELETE FROM '+t+' WHERE ts<?',(ts-RETENTION,))
            self.state.update(last_success=ts,error=None,matched=len(data),expected=expected,skipped=skipped,with_retry_counter=sum(x['tx_retries'] is not None for x in data),with_attempt_counter=sum(x['wifi_tx_attempts'] is not None for x in data))
        except Exception as e:
            self.state['error']=type(e).__name__
        return dict(self.state)
    def summary(self,hours=24,band=None,limit=30):
        if type(hours) is not int or not 1<=hours<=168 or band not in (None,2.4,5,6) or type(limit) is not int or not 1<=limit<=100:raise ValueError('Invalid window, band or limit')
        now=int(self.clock()); since=now-hours*3600
        with self.db() as db:
            where='ts-seconds>=? AND ts<=?';args=[since,now]
            if band is not None:where+=' AND band=?';args.append(band)
            rr=db.execute('SELECT client,ap,band,channel,MAX(name) name,MAX(ap_name) ap_name,COUNT(*) n,SUM(seconds) sec,SUM(retries) retries,SUM(attempts) attempts,SUM(ratio_retries) ratio_retries,COUNT(attempts) ratio_n,SUM(tx_packets) packets,AVG(rssi) rssi FROM intervals WHERE '+where+' GROUP BY client,ap,band,channel ORDER BY SUM(retries) DESC',args).fetchall()
        results=[]
        for r in rr:
            v=dict(r);a=v['attempts'];v['retry_proxy_pct']=round(100*v['ratio_retries']/a,2) if a and a>=200 and v['ratio_n']>=3 else None
            v['observed_minutes']=round(v['sec']/60,1);v['retry_count_per_observed_hour']=round(v['retries']*3600/v['sec'],1);v['window_coverage']=round(v['sec']/(hours*3600),3)
            v['review']=v['n']>=3 and v['retries']>=100
            results.append(v)
        return {'hours':hours,'band':band,'status':dict(self.state),'ranked_by':'observed retry counter deltas, per client/AP/band/channel','total_groups':len(results),'clients':results[:limit],'limitations':'Local legacy counters require live validation. Retry proxy uses paired attempt deltas only; not UniFi dashboard percentage or airtime. Missing or reset counters excluded; low traffic and partial coverage can bias rankings. No causality or network writes.'}
