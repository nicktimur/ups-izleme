import os
import sys, threading, time, json, urllib.request
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import galaxy_gui as gui
from fakecard import FakeCard
from http.server import ThreadingHTTPServer
CARD = FakeCard()
gui.SERIAL_FACTORY = lambda port: CARD
CARD.close = lambda: None
srv = ThreadingHTTPServer(("127.0.0.1", 18765), gui.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = "http://127.0.0.1:18765"
def post(p, body, hdr=True):
    req = urllib.request.Request(B+p, json.dumps(body).encode(), {"Content-Type":"application/json", **({"X-Galaxy":"1"} if hdr else {})})
    try: return json.loads(urllib.request.urlopen(req).read())
    except urllib.error.HTTPError as e: return {"http": e.code}
get = lambda p: json.loads(urllib.request.urlopen(B+p).read())
print("sysinfo:", {k: v for k, v in get("/api/sysinfo").items() if k in ("os","admin","pyserial","interfaces")})
print("csrf:", post("/api/find", {}, hdr=False))
print("find:", post("/api/find", {"ips":"127.0.0.1 127.0.0.2","communities":"yanlis public","port":16161}))
print("find bad:", post("/api/find", {"ips":"999.1.1.1"}))
print("pcip invalid:", post("/api/pcip", {"ip":"abc","mask":"255.0.0.0"}))
r = post("/api/serial", {"port":"/dev/fake","action":"set","ip":"192.168.10.2","mask":"255.255.255.0","gw":"0.0.0.0","restart":True})
for _ in range(120):
    v = get("/api/job/%s?since=0" % r["job"])
    if v["done"]: break
    time.sleep(0.3)
print("serial job ok:", v["ok"], "answers:", CARD.answers, "restarted:", CARD.restarted)
print(v["text"][-160:])
print("walk:", len(post("/api/walk", {"host":"127.0.0.1","port":16161,"oid":"1.3.6.1.4.1.705.1.5"})["rows"]))
print("mon:", post("/api/monitor/start", {"host":"127.0.0.1","port":16161,"interval":1,"csv":True}))
time.sleep(3.5)
s = get("/api/monitor"); print("mon snap:", s["ok"], len(s["rows"]), s["polls"], s["csv"], [e["text"] for e in s["events"]][:4])
print("csv bytes:", len(urllib.request.urlopen(B+"/api/csv").read()))
# dhcp on high port to verify thread start/stop logic (admin may be root here)
r = post("/api/dhcp/start", {"server_ip":"127.0.0.1","offer_ip":"127.0.0.2","mask":"255.0.0.0","port":16767})
print("dhcp start:", r); time.sleep(1.2); post("/api/dhcp/stop", {}); time.sleep(1.5)
print("dhcp job:", get("/api/job/%s?since=0" % r["job"])["done"] if r.get("job") else None)
if len(sys.argv) > 1:
    time.sleep(float(sys.argv[1]))
