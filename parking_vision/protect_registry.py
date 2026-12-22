"""Read-only local Protect vehicle registry, optional and fail-safe."""
import hashlib
import http.client
import json
import re
import ssl
import unicodedata
from http.cookies import SimpleCookie
from urllib.parse import urlencode

ALIASES = {
    "abarth": "abarth",
    "tesla model y": "tesla_model_y",
    "rsq3": "audi_rsq3",
    "audi rsq3": "audi_rsq3",
    "audi rs q3": "audi_rsq3",
    "mini nany": "mini_nany",
    "chantal clio": "clio_chantal",
    "clio chantal": "clio_chantal",
}

def normalize_name(value):
    return " ".join(re.sub(r"[^a-z0-9]+", " ", unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode().lower()).split())

def normalize_plate(value):
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())

def parse_groups(groups):
    """Only labelled groups; a conflict remains unresolved rather than guessed."""
    result = {}
    conflicts = set()
    for row in groups:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        plate = normalize_plate(row.get("matchedName") or row.get("matched_name"))
        if not name or not (4 <= len(plate) <= 12):
            continue
        key = normalize_name(name)
        if not key or key.replace(" ", "").upper() == plate:
            continue
        # Unmapped vehicles keep distinct opaque IDs; dashboard uses generic asset.
        model = ALIASES.get(key) or "protect_" + hashlib.sha256(plate.encode()).hexdigest()[:16]
        if plate in result and result[plate] != model:
            conflicts.add(plate)
        result[plate] = model
    return {p: m for p, m in result.items() if p not in conflicts}

class ProtectRegistry:
    def __init__(self, host, username, password, fingerprint=""):
        self.host = host.strip()
        if not re.fullmatch(r"[a-zA-Z0-9.-]+", self.host):
            raise ValueError("Host must be a hostname or IPv4, without URL or port")
        self.username = username
        self.password = password
        self.pin = fingerprint.lower().replace(":", "").strip()
        if self.pin and not re.fullmatch(r"[a-f0-9]{64}", self.pin):
            raise ValueError("Invalid SHA256 certificate fingerprint")
        self.context = ssl.create_default_context()
        if self.pin:
            # Certificate pin substitutes for CA validation; checked before any request.
            self.context.check_hostname = False
            self.context.verify_mode = ssl.CERT_NONE
        self.cookies = {}
        self.csrf = ""

    def request(self, method, path, body=None):
        connection = http.client.HTTPSConnection(self.host, 443, timeout=8, context=self.context)
        try:
            connection.connect()
            if self.pin:
                cert = connection.sock.getpeercert(binary_form=True)
                if hashlib.sha256(cert).hexdigest() != self.pin:
                    raise ssl.SSLError("Protect certificate pin mismatch")
            headers = {"Accept":"application/json"}
            if self.cookies:
                headers["Cookie"] = "; ".join(k+"="+v for k,v in self.cookies.items())
            if self.csrf:
                headers["X-CSRF-Token"] = self.csrf
            if body is not None:
                headers["Content-Type"] = "application/json"
                body = json.dumps(body).encode()
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            for header, value in response.getheaders():
                if header.lower() == "set-cookie":
                    cookie = SimpleCookie()
                    cookie.load(value)
                    self.cookies.update({k:v.value for k,v in cookie.items()})
                if header.lower() == "x-csrf-token":
                    self.csrf = value
            data = response.read(4*1024*1024+1)
            if response.status != 200:
                raise RuntimeError("Protect HTTP "+str(response.status))
            if len(data)>4*1024*1024:
                raise ValueError("Protect response too large")
            return json.loads(data) if method == "GET" else None
        finally:
            connection.close()

    def refresh(self):
        # No retry of rejected authentication; next scheduled attempt at least 5 min away.
        if not self.cookies:
            self.request("POST", "/api/auth/login", {"username":self.username,"password":self.password,"rememberMe":False})
            if not self.cookies:
                raise RuntimeError("Protect session missing")
        groups = []
        try:
            for page in range(1,21):
                params = urlencode({"labels":"groupType:known","minConfidence":30,"orderBy":"name","orderDirection":"asc","pageSize":100,"page":page})
                data = self.request("GET", "/proxy/protect/api/recognition/vehicle/groups?"+params)
                if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
                    raise ValueError("Unexpected Protect registry format")
                groups.extend(data["groups"])
                links = data.get("links") or {}
                if not links.get("next") and len(data["groups"]) < 100:
                    return parse_groups(groups)
                if not data["groups"]:
                    return parse_groups(groups)
            raise ValueError("Protect registry pagination limit")
        except Exception:
            self.cookies.clear()
            self.csrf = ""
            raise
