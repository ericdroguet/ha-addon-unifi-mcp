import json, re, secrets, threading, time, logging, os, subprocess
from urllib.parse import quote
import httpx
from mcp.server.fastmcp import FastMCP
from starlette.responses import PlainTextResponse
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
import uvicorn
from history import History
from client_history import ClientHistory, LocalReader

cfg=json.load(open('/data/options.json'))
if cfg['base_url'].rstrip('/')!='https://api.ui.com':
    raise ValueError('Only official cloud API origin supported')
for field in ('console_id','site_id'):
    if not re.fullmatch(r'[A-Za-z0-9_-]+(?::[0-9]+)?' if field=='console_id' else r'[A-Za-z0-9_-]+',cfg[field]):
        raise ValueError('Missing or invalid identifier: '+field)
if not cfg['api_key'] or len(cfg['mcp_token'])<32:
    raise ValueError('Configure API key and a random MCP token of at least 32 characters')
mcp=FastMCP('UniFi read-only',host='0.0.0.0',port=8765,stateless_http=True,json_response=True)
prefix='https://api.ui.com/v1/connector/consoles/'+quote(cfg['console_id'],safe='')+'/network/integration/v1'
logging.getLogger('httpx').setLevel(logging.WARNING)
lock=threading.Lock()
last_request=0.0
cooldown_until=0.0
protect_prefix=prefix.replace('/network/integration/v1','/protect/integration/v1')
def read(path, protect=False):
    global last_request, cooldown_until
    with lock:
        if time.monotonic()<cooldown_until:
            return {'error':'UniFi API cooldown active'}
        time.sleep(max(0, 1.0-(time.monotonic()-last_request)))
        last_request=time.monotonic()
        try:
            result=request(path, protect)
        except (httpx.HTTPError, ValueError):
            return {'error':'UniFi request failed'}
        if result.get('error')=='UniFi HTTP 429':
            cooldown_until=time.monotonic()+300
        return result
def request(path, protect=False):
    with httpx.Client(timeout=15,follow_redirects=False,trust_env=False) as client:
        response=client.get((protect_prefix if protect else prefix)+path,headers={'X-API-KEY':cfg['api_key'],'Accept':'application/json'})
        if response.status_code!=200:
            return {'error':'UniFi HTTP '+str(response.status_code)}
        return response.json()
@mcp.tool()
def network_sites()->dict:
    """List network sites on the configured console."""
    return read('/sites')
@mcp.tool()
def network_devices()->dict:
    """Read first page of devices for the configured site."""
    return read('/sites/'+cfg['site_id']+'/devices?limit=100')
@mcp.tool()
def network_clients()->dict:
    """Read first page of clients for the configured site."""
    return read('/sites/'+cfg['site_id']+'/clients?limit=100')
@mcp.tool()
def network_device_details(device_id: str)->dict:
    """Read details of one device, including port information when returned by UniFi."""
    if not re.fullmatch(r'[A-Za-z0-9_-]+',device_id):
        return {'error':'Invalid device ID'}
    return read('/sites/'+cfg['site_id']+'/devices/'+device_id)
@mcp.tool()
def network_device_statistics(device_id: str)->dict:
    """Read latest device statistics when supported by the Network API."""
    if not re.fullmatch(r'[A-Za-z0-9_-]+',device_id):
        return {'error':'Invalid device ID'}
    return read('/sites/'+cfg['site_id']+'/devices/'+device_id+'/statistics/latest')
@mcp.tool()
def protect_application_info()->dict:
    """Read Protect application metadata only; no footage or camera control."""
    return read('/meta/info',protect=True)
@mcp.tool()
def network_health_summary()->dict:
    """Summarize reported device states from first page; unknown states remain unknown."""
    result=network_devices()
    if 'error' in result:
        return result
    counts={}
    for device in result.get('data',[]):
        state=str(device.get('state','UNKNOWN'))
        counts[state]=counts.get(state,0)+1
    return {'states':counts,'sample_count':sum(counts.values()),'totalCount':result.get('totalCount')}
class Auth(BaseHTTPMiddleware):
    async def dispatch(self,request,call_next):
        if not secrets.compare_digest(request.headers.get('authorization',''),'Bearer '+cfg['mcp_token']):
            return PlainTextResponse('Unauthorized',status_code=401)
        return await call_next(request)
def diagnose():
    try:
        sites=read('/sites')
        if 'error' in sites:
            print('UniFi diagnostic: '+sites['error'],flush=True)
            return
        rows=sites.get('data',[])
        matches=[s for s in rows if cfg['site_id'] in (s.get('id'),s.get('internalReference'))]
        if not matches and cfg['site_id']=='default' and len(rows)==1:
            matches=rows
        if len(matches)!=1:
            print('UniFi diagnostic: site selection ambiguous; configure exact site ID',flush=True)
            return
        sid=matches[0].get('id','')
        if not re.fullmatch(r'[A-Za-z0-9_-]+',sid):
            print('UniFi diagnostic: invalid site ID',flush=True)
            return
        cfg['site_id']=sid
        print('UniFi API OK; resolved site ID: '+sid,flush=True)
        for label in ('devices','clients'):
            result=read('/sites/'+sid+'/'+label+'?limit=100')
            if 'error' in result:
                print(label+': '+result['error'],flush=True)
            else:
                print(label+': '+str(result.get('totalCount',len(result.get('data',[]))))+' (reported total or first page)',flush=True)
        return True
    except Exception as exc:
        print('UniFi diagnostic failed: '+type(exc).__name__,flush=True)
site_verified=diagnose() is True
history=None
history_state={'enabled':False,'last_attempt':None,'last_success':None,'last_error':None}
if cfg.get('history_enabled',True) and site_verified:
    try:
        history=History('/data/unifi_history.sqlite3',network_devices,network_clients,network_device_statistics,network_device_details)
        history_state['enabled']=True
    except Exception as exc:
        history_state['last_error']=type(exc).__name__
        print('History unavailable: '+type(exc).__name__,flush=True)

# Separate local GET-only collector. Never enables local administration.
client_history=None
client_history_error=None
if history is not None and cfg.get('client_stats_enabled',False):
    try:
        ca=cfg.get('client_stats_ca_file') or None
        client_reader=LocalReader(cfg['client_stats_host'],cfg['client_stats_site'],cfg['client_stats_api_key'],ca)
        client_history=ClientHistory('/data/unifi_client_history.sqlite3',client_reader.read,cfg['client_stats_site_id'])
        history.client_history=client_history
    except Exception as exc:
        client_history_error=type(exc).__name__

@mcp.tool()
def network_client_retry_status()->dict:
    """Status of the read-only local station collector; no live request."""
    return {'configured':cfg.get('client_stats_enabled',False),'active':client_history is not None,
            'configuration_error':client_history_error,'collection':dict(client_history.state) if client_history else None,
            'interval_seconds':300,'retention_days':90,'network_writes':False}

@mcp.tool()
def network_client_retry_summary(hours:int=24,band:float|None=None,limit:int=30)->dict:
    """Rank observed client retry counter deltas by client, AP, band and channel. No writes."""
    if client_history is None:return {'error':'Local client history not configured',**network_client_retry_status()}
    try:return client_history.summary(hours,band,limit)
    except (ValueError,TypeError) as exc:return {'error':str(exc)}
    except Exception as exc:return {'error':'Client history query failed: '+type(exc).__name__}


def history_worker():
    while True:
        start=time.monotonic()
        history_state['last_attempt']=int(time.time())
        try:
            result=history.collect()
            if 'error' in result:
                history_state['last_error']=result['error']
            else:
                history_state['last_success']=result['timestamp']
                history_state['last_error']=None if not result['errors'] else 'Partial collection'
        except Exception as exc:
            history_state['last_error']=type(exc).__name__
            print('History collection failed: '+type(exc).__name__,flush=True)
        time.sleep(max(60,300-(time.monotonic()-start)))

@mcp.tool()
def network_history_status()->dict:
    """Report local collection status; no live UniFi request and no network writes."""
    return dict(history_state,interval_seconds=300,retention_days=90,site_verified=site_verified,network_writes_enabled=bool(admin and admin.writer))

@mcp.tool()
def network_history_summary(hours:int=24)->dict:
    """Analyze locally sampled Wi-Fi retries and observed AP transitions for 1 to 168 hours. No network writes."""
    if history is None:
        return {'error':'History unavailable',**network_history_status()}
    try:
        return history.summary(hours)
    except Exception as exc:
        return {'error':'History query failed: '+type(exc).__name__}


# Official advisory previews by default; local transport is explicit opt-in.
# No MCP call can set or grant operator approval.
from admin import Admin
from history import valid_id
from legacy_radio import LegacyRadioTransport
admin=None
admin_error=None
local_transport=None
local_error=None

def local_approval():
    # Only the local add-on administrator can set this value. Never exposed by MCP.
    try:
        with open('/data/options.json') as f:
            current=json.load(f)
        if current.get('local_write_enabled') is not True:
            return ''
        if any(current.get(k)!=cfg.get(k) for k in ('local_host','local_site','local_site_id','local_api_key','local_device_map','local_ca_file','console_id')):
            return ''
        value=current.get('local_approval_id','')
        return value if isinstance(value,str) and re.fullmatch(r'[0-9a-f]{64}',value) else ''
    except Exception:
        return ''

def radio_preview_reader(device_id):
    detail=network_device_details(device_id)
    if detail.get('error') or detail.get('id')!=device_id or detail.get('state')!='ONLINE':
        raise ValueError('Device unavailable or identity mismatch')
    features=detail.get('features',{})
    if not isinstance(features,dict) or 'accessPoint' not in features:
        raise ValueError('Not an access point')
    radios=detail.get('interfaces',{}).get('radios')
    if not isinstance(radios,list) or not radios:
        raise ValueError('No verified radio data')
    bands={2.4:'ng',5:'na',6:'6e'}
    output=[]
    for radio in radios:
        if radio.get('frequencyGHz') not in bands:
            raise ValueError('Unknown radio band')
        power=radio.get('txPowerMode')
        if not isinstance(power,str):
            raise ValueError('Unknown radio power')
        output.append(dict(radio=bands[radio['frequencyGHz']],channel=radio.get('channel'),ht=radio.get('channelWidthMHz'),tx_power_mode=power.lower(),source=radio))
    return output

if site_verified:
    try:
        # Explicit, locally configured device allowlist, empty by default.
        allowed=cfg.get('admin_preview_devices','').split(',')
        allowed=[x.strip() for x in allowed if x.strip()]
        if any(not valid_id(x) for x in allowed):
            raise ValueError('Invalid preview allowlist')
        admin=Admin('/data/unifi_admin.sqlite3',cfg['site_id'],allowed,radio_preview_reader)
        if cfg.get('local_host'):
            try:
                mapping=json.loads(cfg.get('local_device_map','{}'))
                if not isinstance(mapping,dict) or not mapping or not set(mapping)<=set(allowed):
                    raise ValueError('Local device mapping must be in explicit preview allowlist')
                ca=cfg.get('local_ca_file') or None
                if ca and ca!='/ssl/unifi-ca.pem':
                    raise ValueError('Unsupported CA path')
                local_transport=LegacyRadioTransport(cfg['local_host'],cfg['local_site'],cfg['local_site_id'],cfg['local_api_key'],mapping,network_device_details,ca_file=ca,write_enabled=cfg.get('local_write_enabled') is True)
                admin=Admin('/data/unifi_admin_live.sqlite3',cfg['site_id'],mapping,local_transport.read,writer=local_transport.write if local_transport.write_enabled else None,approval=local_approval)
            except Exception as exc:
                if local_transport is not None:
                    local_transport.close()
                local_transport=None
                local_error=type(exc).__name__
    except Exception as exc:
        admin_error=type(exc).__name__

@mcp.tool()
def network_admin_status()->dict:
    """Read administration capability. No writes or approval actions."""
    return dict(preview_available=admin is not None,allowed_devices=sorted(admin.allowed) if admin else [],live_writes_enabled=bool(admin and admin.writer),local_transport_configured=local_transport is not None,approval_required=True,error=admin_error,local_error=local_error)

@mcp.tool()
def network_admin_prepare_radio(device_id:str,band:str,channel:int|None=None,width:int|None=None,power:str|None=None)->dict:
    """Prepare an exact radio plan or advisory preview. Never applies or authorizes changes."""
    if admin is None:
        return {'error':'Administration preview unavailable'}
    try:
        result=admin.prepare(device_id,band,channel,width,power)
        return dict(result,advisory_only=not bool(admin.writer),live_writes_enabled=bool(admin.writer))
    except (ValueError,PermissionError) as exc:
        return {'error':str(exc)}
    except Exception as exc:
        return {'error':'Preview failed: '+type(exc).__name__}

@mcp.tool()
def network_admin_plan_status(approval_id:str)->dict:
    """Read previously saved advisory preview, expiration and state."""
    if admin is None:
        return {'error':'Administration preview unavailable'}
    try:
        return dict(admin.status(approval_id),advisory_only=not bool(admin.writer))
    except (ValueError,PermissionError) as exc:
        return {'error':str(exc)}
    except Exception as exc:
        return {'error':'Plan lookup failed: '+type(exc).__name__}



@mcp.tool()
def network_admin_probe(device_id:str)->dict:
    """Read-only check of local legacy API and device identity; never writes."""
    if local_transport is None:
        return {'error':'Local transport not configured'}
    try:
        table=local_transport.read(device_id)
        return {'verified':True,'device_id':device_id,'radio_count':len(table)}
    except Exception as exc:
        return {'verified':False,'error':type(exc).__name__}

@mcp.tool()
def network_admin_execute(approval_id:str)->dict:
    """Apply one exact plan only after independent local administrator approval. Never approves a plan."""
    if admin is None or admin.writer is None:
        return {'error':'Live writes disabled'}
    try:
        return admin.execute(approval_id)
    except (ValueError,PermissionError) as exc:
        return {'error':str(exc)}
    except Exception as exc:
        return {'error':'Execution failed: '+type(exc).__name__}

@mcp.tool()
def network_admin_prepare_rollback(approval_id:str)->dict:
    """Prepare a separate restoration plan; requires independent local approval to execute."""
    if admin is None or admin.writer is None:
        return {'error':'Live writes disabled'}
    try:
        return admin.prepare_rollback(approval_id)
    except (ValueError,PermissionError) as exc:
        return {'error':str(exc)}
    except Exception as exc:
        return {'error':'Rollback planning failed: '+type(exc).__name__}


try:
    result=protect_application_info()
    print('Protect diagnostic: '+result.get('error','API OK'),flush=True)
except Exception as exc:
    print('Protect diagnostic failed: '+type(exc).__name__,flush=True)
app=mcp.streamable_http_app()
app.add_middleware(Auth)
def tunnel_worker():
    tid=re.sub(r'\s+', '', cfg.get('tunnel_id') or '')
    key=re.sub(r'\s+', '', cfg.get('openai_api_key') or '')
    if not tid or not key:
        print('OpenAI tunnel disabled: configure both fields',flush=True)
        return
    if not re.fullmatch(r'tunnel_[A-Za-z0-9_-]+',tid) or not key.startswith('sk-'):
        print('OpenAI tunnel: invalid tunnel ID or API key format; check configuration',flush=True)
        return
    env=dict(os.environ, CONTROL_PLANE_TUNNEL_ID=tid,
             CONTROL_PLANE_API_KEY=key, MCP_SERVER_URL='http://127.0.0.1:8765/mcp',
             MCP_EXTRA_HEADERS='Authorization: Bearer '+cfg['mcp_token'],
             MCP_OAUTH_DISCOVERY='disabled', MCP_STARTUP_WAIT_TIMEOUT='2m')
    while True:
        try:
            print('Starting OpenAI tunnel client',flush=True)
            subprocess.run(['/usr/local/bin/tunnel-client-runtime','run','--health.listen-addr','127.0.0.1:8080'],env=env,check=False)
        except Exception as exc:
            print('Tunnel launch failed: '+type(exc).__name__,flush=True)
        time.sleep(30)
threading.Thread(target=tunnel_worker,daemon=True).start()
if history is not None:
    threading.Thread(target=history_worker,daemon=True,name='unifi-history').start()
uvicorn.run(app,host='0.0.0.0',port=8765,access_log=False)
