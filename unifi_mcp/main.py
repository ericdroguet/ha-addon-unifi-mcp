import json, re, secrets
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
def read(path):
    with httpx.Client(timeout=15,follow_redirects=False,trust_env=False) as client:
        response=client.get(prefix+path,headers={'X-API-KEY':cfg['api_key'],'Accept':'application/json'})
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
app=mcp.streamable_http_app()
app.add_middleware(Auth)
uvicorn.run(app,host='0.0.0.0',port=8765,access_log=False)
