"""Local-operator approval gate. No UniFi transport or automatic writes."""
import sqlite3, json, hashlib, time, threading, secrets
from contextlib import closing
from history import plan_radio, valid_id

def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False)

def validate_change(before,after):
    if not isinstance(before,list) or not isinstance(after,list) or len(before)!=len(after):
        raise ValueError("Radio table shape changed")
    changed=0
    for old,new in zip(before,after):
        if not isinstance(old,dict) or not isinstance(new,dict) or old.keys()!=new.keys() or old.get("radio")!=new.get("radio"):
            raise ValueError("Radio structure changed")
        diff={k for k in old if canonical(old[k])!=canonical(new[k])}
        if not diff:
            continue
        changed+=1
        band=old.get("radio")
        if band not in ("ng","na") or old.get("tx_power_mode") not in ("low","medium","high","auto") or not diff <= {"channel","ht","tx_power_mode"}:
            raise PermissionError("Unsupported change")
        if "channel" in diff and (band!="ng" or type(new["channel"])!=int or new["channel"] not in (1,6,11)):
            raise PermissionError("Only 2.4 GHz channels 1, 6, 11 initially")
        if "ht" in diff and (type(new["ht"])!=int or new["ht"] not in ((20,) if band=="ng" else (20,40,80))):
            raise PermissionError("Unsupported width")
        if "tx_power_mode" in diff and new["tx_power_mode"] not in ("low","medium","high","auto"):
            raise PermissionError("Unsupported power")
    if changed!=1:
        raise PermissionError("Exactly one radio must change")


class Admin:
    def __init__(self,path,site,allowed_devices,reader,writer=None,approval=lambda: "",clock=time.time):
        self.path=path
        self.site=site
        self.allowed=frozenset(allowed_devices)
        self.reader=reader
        self.writer=writer
        self.approval=approval
        self.clock=clock
        self.lock=threading.Lock()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS changes (id TEXT PRIMARY KEY, payload TEXT NOT NULL, state TEXT NOT NULL, outcome TEXT)")
    def prepare(self,device,band,channel=None,width=None,power=None):
        if not valid_id(device) or device not in self.allowed:
            raise ValueError("Device not explicitly allowed")
        before,after=plan_radio(self.reader(device),band,channel,width,power)
        validate_change(before,after)
        validate_change(after,before)
        payload={"site":self.site,"device":device,"before":before,"after":after,"expires":int(self.clock())+900,"nonce":secrets.token_hex(16)}
        raw=canonical(payload)
        key=hashlib.sha256(raw.encode()).hexdigest()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO changes VALUES(?,?,?,NULL)",(key,raw,"pending"))
        return {"approval_id":key,**payload,"state":"pending","requires_local_operator_approval":True}
    def status(self,key):
        if not isinstance(key,str) or len(key)!=64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("Invalid approval ID")
        with closing(sqlite3.connect(self.path,timeout=5)) as db:
            row=db.execute("SELECT payload,state,outcome FROM changes WHERE id=?",(key,)).fetchone()
        if not row:
            raise ValueError("Unknown plan")
        if not secrets.compare_digest(hashlib.sha256(row[0].encode()).hexdigest(),key):
            raise PermissionError("Plan integrity failure")
        p=json.loads(row[0])
        if p["site"]!=self.site or p["device"] not in self.allowed:
            raise PermissionError("Plan out of scope")
        state="expired" if row[1]=="pending" and self.clock()>=p["expires"] else row[1]
        return {"approval_id":key,**p,"state":state,"outcome":row[2],"live_writer_configured":self.writer is not None}

    def prepare_rollback(self,key):
        """Create a new, independently approved plan to restore a verified write."""
        with self.lock:
            if self.writer is None:
                raise PermissionError("Live write transport disabled")
            original=self.status(key)
            if original["state"]!="finished" or original["outcome"]!="verified":
                raise PermissionError("Original write not verified; manual review required")
            if original.get("rollback_of"):
                raise PermissionError("Rollback of rollback requires a new normal plan")
            device=original["device"]
            current=self.reader(device)
            if canonical(current)!=canonical(original["after"]):
                raise PermissionError("Configuration differs from verified post-write state")
            validate_change(original["after"],original["before"])
            payload={"site":self.site,"device":device,"before":original["after"],
                     "after":original["before"],"expires":int(self.clock())+900,
                     "nonce":secrets.token_hex(16),"rollback_of":key}
            raw=canonical(payload)
            rollback_id=hashlib.sha256(raw.encode()).hexdigest()
            with closing(sqlite3.connect(self.path,timeout=5)) as db, db:
                db.execute("INSERT INTO changes VALUES(?,?,?,NULL)",(rollback_id,raw,"pending"))
            return {"approval_id":rollback_id,**payload,"state":"pending",
                    "requires_local_operator_approval":True}

    def execute(self,key):
        if not isinstance(key,str) or len(key)!=64:
            raise ValueError("Invalid approval ID")
        with self.lock:
            if self.writer is None:
                raise PermissionError("Live write transport disabled")
            approved=self.approval()
            if not isinstance(approved,str) or not secrets.compare_digest(key,approved):
                raise PermissionError("Explicit local operator approval missing")
            with closing(sqlite3.connect(self.path,timeout=5)) as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM changes WHERE state='attempted' OR (state='finished' AND outcome!='verified') LIMIT 1").fetchone():
                    raise PermissionError("Unresolved earlier write; manual review required")
                row=db.execute("SELECT payload,state FROM changes WHERE id=?",(key,)).fetchone()
                if not row or row[1]!="pending":
                    raise PermissionError("Unknown or already consumed approval")
                raw=row[0]
                if not secrets.compare_digest(hashlib.sha256(raw.encode()).hexdigest(),key):
                    raise PermissionError("Plan integrity failure")
                p=json.loads(raw)
                if p["site"]!=self.site or p["device"] not in self.allowed or self.clock()>=p["expires"]:
                    raise PermissionError("Scope changed or approval expired")
                validate_change(p["before"],p["after"])
                validate_change(p["after"],p["before"])
                if canonical(self.reader(p["device"]))!=canonical(p["before"]):
                    raise PermissionError("Configuration changed; prepare a new plan")
                approved=self.approval()
                if self.clock()>=p["expires"] or not isinstance(approved,str) or not secrets.compare_digest(key,approved):
                    raise PermissionError("Approval expired or revoked during verification")
                # Commit consumption and backup before the only possible write.
                db.execute("UPDATE changes SET state='attempted' WHERE id=?",(key,))
                db.commit()
            outcome="unknown: verify manually; do not retry automatically"
            try:
                def still_approved():
                    approved=self.approval()
                    return self.clock()<p["expires"] and isinstance(approved,str) and secrets.compare_digest(key,approved)
                self.writer(p["device"],p["before"],p["after"],still_approved)
                if canonical(self.reader(p["device"]))==canonical(p["after"]):
                    outcome="verified"
                else:
                    outcome="verification mismatch; manual review required"
            except Exception:
                pass
            finally:
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE changes SET state='finished',outcome=? WHERE id=?",(outcome,key))
            return {"approval_id":key,"outcome":outcome,"automatic_rollback":False}
