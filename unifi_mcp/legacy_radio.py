"""Candidate local UniFi OS transport. Not attached to the MCP server."""
import copy
import ipaddress
import re
import ssl
import httpx
from history import valid_id
from admin import canonical, validate_change

class LegacyRadioTransport:
    def __init__(self,host,site,site_id,api_key,allowed,official_reader,ca_file=None,*,write_enabled=False,transport=None):
        ip=ipaddress.ip_address(host)
        if ip.version!=4 or not any(ip in ipaddress.ip_network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')):
            raise ValueError("Private IPv4 controller required")
        if not valid_id(site) or not valid_id(site_id) or not api_key or not allowed:
            raise ValueError("Explicit local site, key and device mappings required")
        self.base=f"https://{ip}/proxy/network/api/s/{site}"
        self.site_id=site_id
        self.allowed=dict(allowed)
        for uuid,mac in self.allowed.items():
            if not valid_id(uuid) or not isinstance(mac,str) or not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}",mac):
                raise ValueError("Invalid device mapping")
        self.official_reader=official_reader
        self.write_enabled=write_enabled is True
        self.client=httpx.Client(verify=ssl.create_default_context(cafile=ca_file),headers={"X-API-KEY":api_key,"Accept":"application/json"},timeout=10,follow_redirects=False,trust_env=False,transport=transport)

    def close(self):
        self.client.close()

    def _result(self,response):
        if response.status_code!=200:
            raise RuntimeError("Local UniFi HTTP "+str(response.status_code))
        body=response.json()
        if not isinstance(body,dict) or body.get("meta",{}).get("rc")!="ok" or not isinstance(body.get("data"),list):
            raise RuntimeError("Invalid legacy API response")
        return body["data"]

    def _device(self,device):
        if device not in self.allowed:
            raise PermissionError("Device not allowed")
        mac=self.allowed[device]
        public=self.official_reader(device)
        if public.get("id")!=device or public.get("macAddress","").lower()!=mac or public.get("state")!="ONLINE" or "accessPoint" not in public.get("features",{}):
            raise PermissionError("Official device identity or state mismatch")
        entries=self._result(self.client.get(self.base+"/stat/device"))
        matches=[d for d in entries if isinstance(d,dict) and d.get("mac","").lower()==mac]
        if len(matches)!=1:
            raise PermissionError("Legacy device identity ambiguous")
        d=matches[0]
        if d.get("site_id")!=self.site_id or d.get("type")!="uap" or d.get("adopted") is not True or d.get("disabled") is True or d.get("state")!=1:
            raise PermissionError("Legacy device outside scope or not online")
        if not re.fullmatch(r"[0-9a-f]{24}",str(d.get("_id",""))):
            raise ValueError("Invalid legacy ID")
        table=d.get("radio_table")
        if not isinstance(table,list) or not table or not all(isinstance(r,dict) and isinstance(r.get("radio"),str) for r in table):
            raise ValueError("Missing complete radio table")
        if len({r["radio"] for r in table})!=len(table):
            raise ValueError("Ambiguous radio table")
        return d

    def read(self,device):
        return copy.deepcopy(self._device(device)["radio_table"])

    validate_change = staticmethod(validate_change)

    def write(self,device,before,after,approval_check):
        if not self.write_enabled:
            raise PermissionError("Live write disabled")
        self.validate_change(before,after)
        self.validate_change(after,before)
        current=self._device(device)
        if canonical(current["radio_table"])!=canonical(before):
            raise PermissionError("Configuration changed; new plan required")
        if approval_check() is not True:
            raise PermissionError("Operator approval not valid")
        # No retries, no alternate endpoints, no other mutable fields.
        result=self._result(self.client.put(self.base+"/rest/device/"+current["_id"],json={"radio_table":after}))
        return {"accepted":True,"response_rows":len(result)}
