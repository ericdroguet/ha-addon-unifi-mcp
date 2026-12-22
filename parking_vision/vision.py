"""Local-only snapshot detector. No snapshots or identifiers are persisted."""
import cv2, numpy as np, json, os, time, urllib.request, datetime, logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
cv2.setNumThreads(2)
cfg=json.loads(json.load(open("/data/options.json"))["configuration"])
cams=cfg.get("cameras",{})
if not cams: raise SystemExit("Configure cameras before starting")
period=max(90,int(cfg.get("interval",300)))
base="http://supervisor/core/api/"
token=os.environ["SUPERVISOR_TOKEN"]
def api(path,data=None):
    req=urllib.request.Request(base+path,data=None if data is None else json.dumps(data).encode(),headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=18) as res: return res.read()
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
