"""Adlari walk ile okunamayan alarmlarin yedek yollarla okunmasi."""
import os, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import galaxy7000 as g

p = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_broken_alarm.py"), "16164"])
try:
    time.sleep(0.8)
    c = g.SnmpClient("127.0.0.1", "public", "1", 16164, 1.0, 1)
    assert c.walk("1.3.6.1.2.1.33.1.6.2.1") == [], "sahte kart walk ile tablo vermemeli"
    names = [a["name"] for a in g.read_alarms(c)]
    print(names)
    assert "Çıkış istekle kapatıldı" not in names
    assert "Fan arızası" in names and "Genel arıza" not in names, names
    assert "Şarj cihazı arızalı" in names, names
    assert "Akü bağlı değil" in names and "Anormal durum var" in names, names
    assert not any("okunamadı" in n for n in names), names
    res = g.alarm_dump("127.0.0.1", port=16164, timeout=1.0, log=lambda *a: None)
    assert res["v1"]["1.3.6.1.2.1.33.1.6.2.1.2.7"].endswith(".13")
    b = {"v1": dict(res["v1"])}; b["v1"]["1.3.6.1.2.1.33.1.6.1.0"] = 1
    assert any("33.1.6.1.0" in l for l in g.diff_dumps(res, b))
    print("alarm yedek yollari: tamam")
finally:
    p.kill()

# MGE web arayuzundeki alarm tablosu (10.50.12.6'dan kaydedilmis gercek sayfa)
import http.server, threading
html = open(os.path.join(HERE, "mge_alarms_sample.htm"), encoding="latin-1").read()
rows = g.parse_mge_web_alarms(html)
assert len(rows) == 8 and rows[-1]["text"] == "Fan fault" and rows[-1]["severity"] == "kritik", rows
items = g._web_alarm_items(rows)
names = [a["name"] for a in items]
print(names)
assert names[0].startswith("Koruma kaybı") or names[0].startswith("Fan arızası"), names
assert "Teknik kontrol önerilir (×4)" in names, names

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = html.encode("latin-1") if self.path == "/ups_propAlarms.htm" else b""
        self.send_response(200 if body else 404); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
web = http.server.HTTPServer(("127.0.0.1", 18080), H)
threading.Thread(target=web.serve_forever, daemon=True).start()
p = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_broken_alarm.py"), "16165", "8"])
try:
    time.sleep(0.8)
    c = g.SnmpClient("127.0.0.1", "public", "1", 16165, 1.0, 1)
    c.web_port = 18080
    names = [a["name"] for a in g.read_alarms(c)]
    print(names)
    assert "Fan arızası · kritik" in names and not any("okunamadı" in n for n in names), names
    c.web_port = 18081                       # web yok: eski uyari geri gelir
    c._no_web_at = None
    names = [a["name"] for a in g.read_alarms(c)]
    assert any("okunamadı" in n for n in names), names
    print("web alarm tablosu: tamam")
finally:
    p.kill(); web.shutdown()
