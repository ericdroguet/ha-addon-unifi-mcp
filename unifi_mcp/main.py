import json, re, secrets, threading, time, logging, os, subprocess
from urllib.parse import quote
import httpx
from mcp.server.fastmcp import FastMCP
from starlette.responses import PlainTextResponse
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
import uvicorn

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
protect_prefix=prefix.replace('/network/integration/v1','/protect/integration/v1')
def read(path, protect=False):
    global last_request
    with lock:
        time.sleep(max(0, 1.0-(time.monotonic()-last_request)))
        last_request=time.monotonic()
        return request(path, protect)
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
    except Exception as exc:
        print('UniFi diagnostic failed: '+type(exc).__name__,flush=True)
diagnose()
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
uvicorn.run(app,host='0.0.0.0',port=8765,access_log=False)
