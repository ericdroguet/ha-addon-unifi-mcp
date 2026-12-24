"""Local-only snapshot detector. No snapshots or license plates are persisted by the detector; model labels only."""
import cv2, numpy as np, json, os, time, urllib.request, datetime, logging, threading
from protect_registry import ProtectRegistry, normalize_plate, parse_groups
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
cv2.setNumThreads(2)
options=json.load(open("/data/options.json"))
cfg=json.loads(options["configuration"])
cams=cfg.get("cameras",{})
if not cams: raise SystemExit("Configure cameras before starting")
period=max(90,int(cfg.get("interval",300)))
base="http://supervisor/core/api/"
token=os.environ["SUPERVISOR_TOKEN"]
def api(path,data=None,timeout=18):
    req=urllib.request.Request(base+path,data=None if data is None else json.dumps(data).encode(),headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=timeout) as res: return res.read()
# Optional full registry sync: isolated from camera scanning; never log or persist plates.
registry_models={}
def registry_status(state):
    try:
        api("states/sensor.parking_vision_registry",{"state":state,"attributes":{"friendly_name":"Parking Vision - Registre Protect","icon":"mdi:car-connected","known_count":len(registry_models)}})
    except Exception:
        pass
def sync_registry():
    global registry_models
    host=options.get("protect_host","").strip()
    username=options.get("protect_username","")
    password=options.get("protect_password","")
    client=None
    if host and username and password:
        try:
            client=ProtectRegistry(host,username,password,options.get("protect_tls_sha256",""))
        except ValueError:
            logging.warning("Invalid optional Protect settings; trying HA bridge")
    delay=300
    while True:
        try:
            if client:
                fresh=client.refresh()
            else:
                data=json.loads(api("services/parking_vision_bridge/read_registry?return_response",{},timeout=35))
                groups=data.get("service_response",{}).get("groups")
                if not isinstance(groups,list): raise ValueError("Invalid registry bridge response")
                fresh=parse_groups(groups)
            registry_models=fresh
            registry_status("synced")
            delay=300
            logging.info("Protect registry synced: %d named vehicles",len(registry_models))
        except Exception as exc:
            # Do not log controller responses, raw URLs, credentials or plates.
            registry_status("retry" if client or registry_models else "waiting_bridge")
            logging.warning("Protect registry sync failed (%s); previous mappings retained",type(exc).__name__)
            delay=min(3600,delay*2)
        time.sleep(delay)
threading.Thread(target=sync_registry,daemon=True,name="protect-registry").start()
net=cv2.dnn.readNetFromCaffe("/app/model.prototxt","/app/model.caffemodel")
classes={7:"car",6:"bus",14:"motorbike"}
def detect(frame, threshold=.35):
    h,w=frame.shape[:2]
    net.setInput(cv2.dnn.blobFromImage(frame,0.007843,(300,300),127.5,swapRB=False))
    result=net.forward()[0,0]
    boxes=[]; conf=[]; kinds=[]
    for _,cls,score,x1,y1,x2,y2 in result:
        if int(cls) not in classes or score<threshold: continue
        x1,y1,x2,y2=np.clip([x1,y1,x2,y2],0,1)
        if x2-x1<.04 or y2-y1<.05: continue
        boxes.append([int(x1*w),int(y1*h),int((x2-x1)*w),int((y2-y1)*h)])
        conf.append(float(score)); kinds.append(classes[int(cls)])
    out=[]
    for i in np.asarray(cv2.dnn.NMSBoxes(boxes,conf,threshold,.4)).reshape(-1):
        x,y,bw,bh=boxes[i]
        out.append({"kind":kinds[i],"confidence":round(conf[i],2),"box":[round(x/w,3),round(y/h,3),round((x+bw)/w,3),round((y+bh)/h,3)]})
    return out
def zone_for(obj,zones):
    x1,y1,x2,y2=obj["box"]
    # overlap with calibrated image-space regions; one object gets one slot.
    matches=[]
    for name,(l,t,r,b) in zones.items():
        overlap=max(0,min(r,x2)-max(l,x1))*max(0,min(b,y2)-max(t,y1))
        fraction=overlap/((x2-x1)*(y2-y1))
        if fraction>.22: matches.append((fraction,name))
    return max(matches)[1] if matches else None
misses={}
def plausible(obj,z,c):
    # Reject tiny false positives relative to the calibrated parking slot.
    threshold=float(c.get("min_coverage",{}).get(z,0))
    if not threshold: return True
    l,t,r,b=c["zones"][z]
    x1,y1,x2,y2=obj["box"]
    overlap=max(0,min(r,x2)-max(l,x1))*max(0,min(b,y2)-max(t,y1))
    return overlap/((r-l)*(b-t))>=threshold
# Identity association: exact UniFi plate match plus a newly occupied slot.
# Keep only model labels and bounding boxes in local state, never plate strings.
identity_path="/data/parking_models.json"
try:
    with open(identity_path) as f: identity_memory=json.load(f)
except (OSError,ValueError): identity_memory={}
def box_iou(a,b):
    if not a or not b: return 0
    x1,y1,x2,y2=a; l,t,r,bb=b
    area=max(0,min(r,x2)-max(l,x1))*max(0,min(bb,y2)-max(t,y1))
    union=(x2-x1)*(y2-y1)+(r-l)*(bb-t)-area
    return area/union if union>0 else 0
def merge_identity(name,c,result):
    if not c.get("identity_events"): return
    now=time.time()
    old=identity_memory.get(name,{})
    current={}
    used=set(old.get("used",[]))
    old_slots=old.get("slots",{})
    # Only an arrival can acquire an identity. A departing car must not
    # lend its plate to a stationary, unidentified neighbour.
    recent=0 <= now-old.get("last_scan",0) <= max(660,period*2+30)
    for z,o in result.items():
        prev=old_slots.get(z,{}) if recent else {}
        if o["status"]!="detected":
            # Remember the track during one prompt recheck, never publish a car here.
            if prev and o["status"]=="not_detected" and not prev.get("missed"):
                current[z]={**prev,"missed":True}
            continue
        if box_iou(prev.get("box"),o.get("box"))>.35:
            current[z]={**prev,"box":o["box"]}
            current[z].pop("missed",None)
            if prev.get("model"):
                o.update(model=prev["model"],identity_source=prev.get("source","unifi_plate"))
        else:
            current[z]={"box":o["box"],"first":now}
    # A verified correction is scoped to the original track, not to the bay.
    fix=c.get("identity_correction") or {}
    z=fix.get("zone")
    track=current.get(z,{})
    if (fix and track.get("model")==fix.get("previous") and not track.get("missed")
            and abs(track.get("first",0)-fix["first"])<2 and now<fix["expires"]
            and box_iou(track.get("box"),fix["box"])>.85
            and fix["model"] in cfg.get("known_plates",{}).values()):
        track.update(model=fix["model"],source="verified_track")
        result[z].update(model=fix["model"],identity_source="verified_track")
    departed={v.get("model") for key,v in old_slots.items()
              if current.get(key,{}).get("model")!=v.get("model") or current.get(key,{}).get("missed")}
    blocked={k:t for k,t in old.get("departures",{}).items() if now-t<900}
    for model in departed:
        if model: blocked[model]=now
    unknown=[z for z,v in current.items() if not v.get("model") and not v.get("missed")
             and now-v["first"]<=90]
    # Do not guess if multiple previously unidentified cars are standing here.
    if len(unknown)==1:
        z=unknown[0]
        first=current[z]["first"]
        models={}
        for eid in c["identity_events"]:
            try:
                e=json.loads(api("states/"+eid))
                a=e.get("attributes",{})
                plate=normalize_plate(a.get("license_plate"))
                model=cfg.get("known_plates",{}).get(plate) or registry_models.get(plate)
                stamp=datetime.datetime.fromisoformat(e["state"].replace("Z","+00:00")).timestamp()
                key=eid+":"+e["state"]
                if model and stamp<=blocked.get(model,0)+60:
                    used.add(key)
                    continue
                if model and key not in used and 0<=now-stamp<=450 and first-360<=stamp<=first+90:
                    models.setdefault(model,[]).append((key,stamp))
            except Exception:
                continue
        if len(models)==1:
            model,events=next(iter(models.items()))
            guard=cfg.get("identity_guards",{}).get(model)
            allowed=True
            if guard:
                try:
                    ss=json.loads(api("states/"+guard["entity"]))
                    allowed=ss.get("attributes",{}).get("positions",{}).get(guard["zone"],{}).get("status")=="confirmed_empty"
                except Exception: allowed=False
            if allowed and not any(v.get("model")==model for v in current.values()):
                current[z]["model"]=model
                result[z].update(model=model,identity_source="unifi_plate")
                used.update(key for key,_ in events)
    # Once a slot is empty its identity is forgotten; consume old events to avoid reuse.
    identity_memory[name]={"slots":current,"departures":blocked,"used":sorted(used,key=lambda k:k.split(":",1)[-1])[-80:],"last_scan":now}
    try:
        with open(identity_path+".tmp","w") as f: json.dump(identity_memory,f)
        os.replace(identity_path+".tmp",identity_path)
    except OSError: logging.warning("Model state could not be saved")

def scan(name,c):
    raw=api("camera_proxy/"+c["entity"]+"?width=960&height=540")
    img=cv2.imdecode(np.frombuffer(raw,np.uint8),cv2.IMREAD_COLOR)
    if img is None: raise ValueError("Invalid snapshot")
    objects=detect(img)
    result={k:{"status":"not_detected"} for k in c["zones"]}
    for obj in objects:
        z=zone_for(obj,c["zones"])
        if z and plausible(obj,z,c) and obj["confidence"]>result[z].get("confidence",0):
            result[z]={"status":"detected",**obj}
    # Close-up views help the small or partly occluded objects in a fixed camera.
    if c.get("detail",False):
        h,w=img.shape[:2]
        for z,(l,t,r,b) in c["zones"].items():
            if result[z].get("confidence",0)>=.85: continue
            x0,y0,x3,y3=int(l*w),int(t*h),int(r*w),int(b*h)
            crop=img[y0:y3,x0:x3]
            if crop.size==0: continue
            expected="motorbike" if z in ("ce04","quad") else "car"
            candidates=[o for o in detect(crop,.28) if o["kind"]==expected and (o["box"][2]-o["box"][0])*(o["box"][3]-o["box"][1])>=float(c.get("min_coverage",{}).get(z,0))]
            if not candidates: continue
            obj=max(candidates,key=lambda o:o["confidence"])
            if obj["confidence"] > result[z].get("confidence",0):
                a,bb,cc,dd=obj["box"]
                obj["box"]=[round(l+a*(r-l),3),round(t+bb*(b-t),3),round(l+cc*(r-l),3),round(t+dd*(b-t),3)]
                result[z]={"status":"detected","method":"crop",**obj}
                objects.append(obj)
    confirm_again=False
    for z in c.get("confirm_empty",[]):
        key=(name,z)
        if result[z]["status"]=="detected":
            misses[key]=0
        else:
            misses[key]=misses.get(key,0)+1
            if misses[key]>=2:
                result[z]={"status":"confirmed_empty","checks":misses[key]}
            else:
                confirm_again=True
    merge_identity(name,c,result)
    attributes={"friendly_name":"Vision locale "+name,"icon":"mdi:car-search","positions":result,"objects":objects,"updated_at":datetime.datetime.now(datetime.timezone.utc).isoformat(),"source":c["entity"]}
    api("states/sensor.parking_vision_"+name,{"state":str(sum(v["status"]=="detected" for v in result.values())),"attributes":attributes})
    logging.info("%s: %s",name,{k:v["status"] for k,v in result.items()})
    return confirm_again
seen={}; due={n:0 for n in cams}
while True:
    for name,c in cams.items():
        now=time.monotonic()
        try:
            for eid in c.get("events",[]):
                s=json.loads(api("states/"+eid))
                value=s["state"]
                if value not in ("unknown","unavailable") and eid in seen and seen[eid]!=value:
                    due[name]=min(due[name],now+20)
                seen[eid]=value
            if now>=due[name]:
                due[name]=now+period
                try:
                    if scan(name,c): due[name]=min(due[name],time.monotonic()+20)
                except Exception:
                    for z in c.get("confirm_empty",[]): misses[(name,z)]=0
                    logging.exception("Snapshot failed: %s",name)
                    try: api("states/sensor.parking_vision_"+name,{"state":"unavailable","attributes":{"friendly_name":"Vision locale "+name}})
                    except Exception: pass
        except Exception:
            logging.exception("HA event read failed: %s",name)
    time.sleep(10)

