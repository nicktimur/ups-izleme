# -*- coding: utf-8 -*-
"""Tum cihazlar: liste kaydi, SNMP+BACnet tarama, coklu izleme API testi.
Calismasi icin fake_agent (16161), fake_vertiv (16162), fake_bacnet crah (47809)
ve fake_bacnet chiller (47810) acik olmali (run_tests.sh baslatir)."""
import json, os, sys, tempfile, threading, time, urllib.request
HERE = os.path.dirname(os.path.abspath(__file__))
_tmp = tempfile.mkdtemp()
os.environ["CIHAZ_DOSYASI"] = os.path.join(_tmp, "cihazlar.json")
os.environ["KESIF_DOSYASI"] = os.path.join(_tmp, "kesif.json")
os.environ["ILETISIM_HATA_SAYISI"] = "1"   # testte tek cevapsiz okuma yeterli (normalde 3)
sys.path.insert(0, os.path.join(HERE, ".."))
import galaxy_gui as gui
from http.server import ThreadingHTTPServer
port = int(os.environ.get("GUI_PORT", "18766"))
srv = ThreadingHTTPServer(("127.0.0.1", port), gui.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = "http://127.0.0.1:%d" % port
def post(p, body):
    req = urllib.request.Request(B + p, json.dumps(body).encode(), {"Content-Type": "application/json", "X-Galaxy": "1"})
    return json.loads(urllib.request.urlopen(req).read())
get = lambda p: json.loads(urllib.request.urlopen(B + p).read())
def check(c, msg):
    print(("OK  " if c else "HATA ") + msg)
    if not c: sys.exit(1)

check(get("/api/devices")["devices"] == [], "bos liste")
check(not post("/api/devices", {"devices": [{"name": "x", "host": "999.1.1.1"}]})["ok"], "gecersiz IP reddedildi")
for sp, bp, want in ((16161, 47809, ("snmp", "ups", "bacnet", "crah")), (16162, 47810, ("snmp", "ups", "bacnet", "chiller"))):
    r = post("/api/scan", {"ips": "127.0.0.1", "snmp_port": sp, "bacnet_port": bp})
    for _ in range(60):
        j = get("/api/job/%s?since=0" % r["job"])
        if j["done"]: break
        time.sleep(0.3)
    res = j["result"]
    check(len(res["snmp"]) == 1 and res["snmp"][0]["type"] == want[1], "tarama SNMP %d -> %s" % (sp, res["snmp"][0]["type"]))
    check(len(res["bacnet"]) == 1 and res["bacnet"][0]["type"] == want[3], "tarama BACnet %d -> %s (%s)" % (bp, res["bacnet"][0]["type"], res["bacnet"][0]["name"]))
devs = [
    {"name": "UPS-1 Galaxy 7000", "type": "ups", "protocol": "snmp", "host": "127.0.0.1", "port": 16161, "location": "UPS odası"},
    {"name": "UPS-4 APM Plus", "type": "ups", "protocol": "snmp", "host": "127.0.0.1", "port": 16162, "location": "UPS odası"},
    {"name": "CRAH-1", "type": "crah", "protocol": "bacnet", "host": "127.0.0.1", "port": 47809, "location": "Salon A"},
    {"name": "CRAH-2", "type": "crah", "protocol": "bacnet", "host": "127.0.0.3", "port": 47809, "location": "Salon A"},
    {"name": "Chiller-1", "type": "chiller", "protocol": "bacnet", "host": "127.0.0.1", "port": 47810, "bacnet_instance": 2001, "location": "Çatı"},
]
r = post("/api/devices", {"devices": devs}); check(r["ok"] and len(r["devices"]) == 5, "liste kaydedildi")
check(not post("/api/devices", {"devices": devs + [devs[0]]})["ok"], "ayni cihaz iki kez reddedildi")
check(post("/api/fleet/start", {"interval": 2})["count"] == 5, "izleme basladi")
time.sleep(4.5)
s = get("/api/fleet")
by = {d["device"]["name"]: d for d in s["devices"]}
for n, d in by.items():
    print("    %-18s ok=%-5s %s | %s" % (n, d["ok"], ", ".join(k["label"] + "=" + k["text"] for k in d["kpis"])[:90], [a["name"] for a in d["alarms"]]))
check(by["UPS-1 Galaxy 7000"]["ok"] and by["UPS-1 Galaxy 7000"]["alarms"], "UPS-1 veri + alarm")
check(by["CRAH-1"]["ok"] and any(k["label"] == "Dönüş sıcaklığı" for k in by["CRAH-1"]["kpis"]), "CRAH-1 donus sicakligi")
check(any("Water" in a["name"] for a in by["CRAH-1"]["alarms"]), "CRAH-1 su alarmi")
check(by["Chiller-1"]["ok"] and any(k["label"] == "Çıkış suyu" for k in by["Chiller-1"]["kpis"]), "Chiller cikis suyu")
check(by["CRAH-2"]["ok"] is False, "cevapsiz cihaz isaretlendi")
check(s["summary"]["crah"] == {"total": 2, "ok": 1, "down": 1, "alarm": 1}, "ozet sayilari")
u1 = get("/api/fleet/" + by["UPS-1 Galaxy 7000"]["device"]["id"])
print("    UPS-1 kesif:", u1["discovery"])
check(u1["discovery"] and u1["discovery"]["count"] > 20, "UPS-1 kesif")
check(os.path.exists(os.environ["KESIF_DOSYASI"]), "kesif dosyaya kaydedildi")
check(post("/api/fleet/rediscover", {"id": by["UPS-1 Galaxy 7000"]["device"]["id"]})["ok"], "yeniden kesif")
time.sleep(3)
check(get("/api/fleet/" + by["UPS-1 Galaxy 7000"]["device"]["id"])["ok"], "yeniden kesiften sonra veri var")
det = get("/api/fleet/" + by["CRAH-1"]["device"]["id"])
check(len(det["detail"]) == 10, "CRAH detay 10 nokta")
def job(r):
    for _ in range(80):
        j = get("/api/job/%s?since=0" % r["job"])
        if j["done"]: return j
        time.sleep(0.3)
j = job(post("/api/probe", {"ip": "127.0.0.1", "snmp_port": 16161, "bacnet_port": 47809}))
check(j["ok"] and j["result"]["snmp"] and j["result"]["bacnet"]["instance"] == "1001", "yoklama: SNMP + BACnet acik")
j = job(post("/api/probe", {"ip": "127.0.0.3", "bacnet_port": 47809}))
check(j["ok"] is False and not j["result"]["alive"], "yoklama: bos IP cevapsiz")
check(not post("/api/probe", {"ip": "1.2.3"})["ok"], "yoklama: gecersiz IP")
if len(sys.argv) > 1:
    print("Arayuz acik: " + B); time.sleep(float(sys.argv[1]))
post("/api/fleet/stop", {})
check(not get("/api/fleet")["running"], "izleme durdu")
