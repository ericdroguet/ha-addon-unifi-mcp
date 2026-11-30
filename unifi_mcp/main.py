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
    if not re.fullmatch(r'[A-Za-z0-9_-]+',cfg[field]):
        raise ValueError('Missing or invalid identifier: '+field)
if not cfg['api_key'] or len(cfg['mcp_token'])<32:
    raise ValueError('Configure API key and a random MCP token of at least 32 characters')
mcp=FastMCP('UniFi read-only',host='0.0.0.0',port=8765,stateless_http=True,json_response=True)
prefix='https://api.ui.com/v1/connector/consoles/'+quote(cfg['console_id'],safe='')+'/proxy/network/integration/v1'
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
app=mcp.streamable_http_app()
app.add_middleware(Auth)
uvicorn.run(app,host='0.0.0.0',port=8765,access_log=False)
