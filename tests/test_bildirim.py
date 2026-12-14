# -*- coding: utf-8 -*-
"""E-posta bildirimi: sahte SMTP sunucusuna toplu alarm e-postasi ve deneme e-postasi."""
import os, socketserver, sys, tempfile, threading, time
HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["BILDIRIM_DOSYASI"] = os.path.join(tempfile.mkdtemp(), "bildirim.json")
sys.path.insert(0, os.path.join(HERE, ".."))
import bildirim

MAILS = []


class H(socketserver.StreamRequestHandler):
    def handle(self):
        w = lambda t: self.wfile.write((t + "\r\n").encode())
        w("220 sahte smtp")
        data, buf = False, []
        for raw in self.rfile:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if data:
                if line == ".":
                    MAILS.append("\n".join(buf)); buf = []; data = False; w("250 tamam")
                else:
                    buf.append(line)
                continue
            cmd = line.split(" ")[0].upper()
            if cmd == "EHLO":
                self.wfile.write(b"250-sahte\r\n250 8BITMIME\r\n")
            elif cmd == "DATA":
                data = True; w("354 devam")
            elif cmd == "QUIT":
                w("221 hosca kal"); return
            else:
                w("250 tamam")


srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]

def check(c, m):
    print(("OK  " if c else "HATA ") + m)
    if not c:
        sys.exit(1)

cfg = bildirim.save({"email_enabled": True, "smtp_host": "127.0.0.1", "smtp_port": port, "security": "none",
                     "sender": "izleme@test", "recipients": "a@test; b@test", "batch_seconds": 5, "settle_minutes": 0, "password": "gizli"})
check(cfg["recipients"] == ["a@test", "b@test"], "alici listesi ayrildi")
check(bildirim.public()["password"] == bildirim.SECRET, "parola arayuze gonderilmiyor")
bildirim.save({"password": bildirim.SECRET})
check(bildirim.load()["password"] == "gizli", "maskeli parola kaydedilince eski parola korunuyor")
check(bildirim.send_test()["ok"] and len(MAILS) == 1, "deneme e-postasi")
# --- Olay (incident) mantigi: sahte saatle ---
import email, email.policy
NOW = [1000000.0]
N = bildirim.Notifier(clock=lambda: NOW[0]); N.manual = True
STATE = {"UPS-1": "normal", "UPS-2": "normal"}
ALM = {"UPS-1": [], "UPS-2": []}
N.state_fn = lambda: [{"name": n, "type": "ups", "host": "", "ok": True, "error": None, "mode": m, "charge": 99,
                       "runtime": 100, "load": 3, "alarms": list(ALM[n])} for n, m in STATE.items()]
def tick(sec):
    for _ in range(sec):
        NOW[0] += 1
        N.step()
base = len(MAILS)
STATE.update({"UPS-1": "battery", "UPS-2": "battery"})
ALM.update({"UPS-1": ["Aküde çalışıyor", "Şebeke yok"], "UPS-2": ["Aküde çalışıyor", "Şebeke yok"]})
for d in ("UPS-1", "UPS-2"):
    N.add({"time": "t", "level": "alarm", "device": d, "host": "", "text": "Aküde çalışıyor", "key": "aküde çalışıyor"})
    N.add({"time": "t", "level": "alarm", "device": d, "host": "", "text": "Aküde geçen süre: 5 sn", "key": "aküde geçen süre"})
tick(3)
check(len(MAILS) == base, "olaylar hemen gonderilmiyor (toplaniyor)")
tick(5)
check(len(MAILS) == base + 1, "toplama suresi sonunda tek olay e-postasi")
m = email.message_from_string(MAILS[-1], policy=email.policy.default)
check("Şebeke kesintisi: 2/2 UPS aküde" in m["Subject"], "konu satiri durumu soyluyor: " + m["Subject"])
check(m.get_body(("html",)) is not None and "Aküde" in m.get_body(("html",)).get_content(), "HTML govde var")
check("Aküde çalışıyor" in m.get_body(("plain",)).get_content() and m["To"] == "a@test, b@test", "duz metin govde ve alicilar")
# ayni alarm tekrar gelse (deger degisimi) e-posta yok
N.add({"time": "t", "level": "alarm", "device": "UPS-1", "host": "", "text": "Aküde geçen süre: 60 sn", "key": "aküde geçen süre"})
tick(120)
check(len(MAILS) == base + 1, "deger degisimi yeni e-posta uretmiyor")
STATE.update({"UPS-1": "normal", "UPS-2": "normal"})
ALM.update({"UPS-1": [], "UPS-2": []})
for d in ("UPS-1", "UPS-2"):
    for k in ("aküde çalışıyor", "aküde geçen süre"):
        N.add({"time": "t", "level": "ok", "device": d, "host": "", "text": "Bitti: " + k, "key": k})
tick(3)
check(len(MAILS) == base + 1, "duzelme hemen gonderilmiyor (geri gelme ihtimali)")
tick(10)
check(len(MAILS) == base + 2, "normale donunce tek ozet e-postasi")
m = email.message_from_string(MAILS[-1], policy=email.policy.default)
check("Normale döndü" in m["Subject"] and "Zaman çizelgesi" in m.get_body(("html",)).get_content(), "ozet: " + m["Subject"])
check(N.inc is None and not N.active, "olay kapandi")
# kisa, kendiliginden gecen alarm: tek e-posta
ALM["UPS-2"] = ["Fan arızası"]
N.add({"time": "t", "level": "alarm", "device": "UPS-2", "host": "", "text": "Fan arızası", "key": "fan arızası"})
tick(2)
ALM["UPS-2"] = []
N.add({"time": "t", "level": "ok", "device": "UPS-2", "host": "", "text": "Bitti: Fan arızası", "key": "fan arızası"})
tick(20)
check(len(MAILS) == base + 3 and "Kısa süreli" in email.message_from_string(MAILS[-1], policy=email.policy.default)["Subject"], "kisa alarm tek e-posta")
bildirim.save({"on_clear": False})
bildirim.NOTIFIER.add({"time": "x", "level": "ok", "device": "UPS-1", "host": "", "text": "Bitti: x"})
check(bildirim.NOTIFIER.status()["queued"] == 0, "duzelme tek basina olay baslatmiyor")
# --- Gercek senaryo: 13.12.2026 jenerator kesintisi (senaryo.py) ---
mails = bildirim.scenario_mails(bildirim.load())
check(len(mails) == 2, "senaryo: 94 olaydan sadece 2 e-posta (eskiden 4 e-posta, 338 olay)")
check("Şebeke kesintisi: 8/8 UPS aküde" in mails[0][0], "senaryo 1. e-posta: " + mails[0][0])
check("Normale döndü" in mails[1][0] and "4 dk 43 sn" in mails[1][0], "senaryo 2. e-posta: " + mails[1][0])
check("Zaman çizelgesi" in mails[1][2] and "UPS 8" in mails[1][2], "ozet e-postasinda zaman cizelgesi")
n0 = len(MAILS)
check(bildirim.send_test(kind="end")["ok"] and len(MAILS) == n0 + 1, "senaryolu deneme e-postasi gonderildi")
m = email.message_from_string(MAILS[-1], policy=email.policy.default)
check("[DENEME]" in m["Subject"] and "Normale döndü" in m["Subject"], "deneme konusu: " + m["Subject"])
# --- Galaxy PW: alarm sayfasi bos, olay kaydindan suren alarmlar ---
import galaxy7000 as g
log = ("2026/12/13 12:20:00\nDate, Time ,Description\n2026/12/13,07:15:00,Utility failure\n2026/12/13,07:15:00,Output on battery\n"
       "2026/12/13,07:20:04,Return on UPS\n2026/12/13,07:20:21,Utility restored\n2024/10/31,11:36:04,Output not protected\n"
       "2026/12/13,12:18:15,Utility failure\n2026/12/13,12:18:16,UPS off sequence started\n2026/12/13,12:18:16,Output on battery\n")
check([a["name"] for a in g.active_from_event_log(log)] == ["Kapanma sırası başladı (sunuculara)", "Aküde çalışıyor", "Şebeke arızası"],
      "olay kaydindan suren alarmlar")
check(g.active_from_event_log(log + "2026/12/13,12:22:07,Utility restored\n2026/12/13,12:22:08,Return on UPS\n") == [],
      "kesinti bitince olay kaydinda suren alarm yok")
bildirim.save({"email_enabled": True, "smtp_port": 1})
r = bildirim.send_test()
check(not r["ok"] and "bağlanılamadı" in r["error"], "erisilemeyen sunucu hatasi anlasilir: " + r["error"][:60])
import fleet
check(fleet.alarm_key("Aküde geçen süre: 60 sn") == fleet.alarm_key("Aküde geçen süre: 87 sn"), "sayac satiri tek alarm")
check(fleet.alarm_key("Aküde çalışıyor: EVET") == fleet.alarm_key("Aküde çalışıyor"), "EVET kopyasi ayni alarm")
check(fleet.alarm_key("3 alarm bildiriliyor — x") == fleet.alarm_key("2 alarm bildiriliyor — y"), "alarm sayisi degisince ayni alarm")
check(fleet.alarm_key("Fan 1 arızası") != fleet.alarm_key("Fan 2 arızası"), "farkli alarmlar ayri kalir")
m = fleet.merge_alarms([{"name": "Aküde çalışıyor"}], [fleet.flag_alarm("Aküde çalışıyor", "EVET"), fleet.flag_alarm("Şebeke yok", "EVET")])
check([a["name"] for a in m] == ["Aküde çalışıyor", "Şebeke yok"], "iki kaynaktan gelen ayni alarm bir kez")
w = fleet.Worker({"id": "x", "name": "UPS-X", "type": "ups", "host": "127.0.0.1", "protocol": "snmp"}, 10)
evs = []; w.on_event = lambda wk, lvl, txt, key=None: evs.append(txt)
w.good(alarms=[]); w.fail("zaman aşımı"); w.fail("zaman aşımı")
check(w.state["ok"] is True and not evs, "iki cevapsiz okuma alarm degil")
w.fail("zaman aşımı")
check(w.state["ok"] is False and evs and evs[-1].startswith("İletişim yok"), "ucuncu cevapsiz okuma 'İletişim yok'")
w.good(alarms=[]); check(evs[-1] == "İletişim geri geldi", "iletisim geri geldi")
log2 = "2026/12/13 12:20:00\nDate, Time ,Description\n2026/12/13,12:00:00,Output not protected\n2026/12/13,12:10:00,Output on battery\n"
check("Çıkış korumasız" in [a["name"] for a in g.active_from_event_log(log2)], "'Output on battery' korumasiz alarmini kapatmiyor")
rows = [{"now": {"state": "battery", "alarms": ["Aküde çalışıyor"]}, "type": "ups"}]
check("akü testi" in bildirim._headline(rows, 1)[0], "sebeke arizasi yoksa aku testi ihtimali")
rows = [{"now": {"state": "down", "alarms": []}, "type": "ups"}] * 3
check("Hiçbir cihaza" in bildirim._headline(rows, 3)[0], "hicbir cihaza ulasilamiyor basligi")
# --- Kapat-ac: suren olay ve alarm durumu diskten geri yukleniyor ---
import tempfile as _tf, os as _os
pth = _os.path.join(_tf.mkdtemp(), "olay_durumu.json")
NOW[0] += 10000
N1 = bildirim.Notifier(clock=lambda: NOW[0]); N1.manual = True; N1.state_fn = N.state_fn; N1.persist_path = pth
STATE.update({"UPS-1": "battery"}); ALM["UPS-1"] = ["Aküde çalışıyor", "Şebeke yok"]
N1.add({"time": "t", "level": "alarm", "device": "UPS-1", "host": "", "text": "Aküde çalışıyor", "key": "aküde çalışıyor"})
N1.manual = False; N1._dump(); N1.manual = True               # program kapanmadan once diske yazilmis olay
check(_os.path.exists(pth), "suren olay diske yazildi")
CAP = []
N2 = bildirim.Notifier(clock=lambda: NOW[0], sender=lambda cfg, sj, tx, html_body=None: CAP.append(sj)); N2.manual = True; N2.state_fn = N.state_fn
N2.restore(pth)
check(N2.inc is not None and ("UPS-1", "aküde çalışıyor") in N2.active, "acilista suren olay geri yuklendi")
base2 = len(MAILS)
STATE.update({"UPS-1": "normal"}); ALM["UPS-1"] = []      # kapaliyken bitti: "Bitti" olayi hic gelmese de olay kapanir
for _ in range(80):
    NOW[0] += 1; N2.step()
check(N2.inc is None and len(CAP) == 1, "geri yuklenen olay kapanınca tek e-posta: %s" % CAP)
f = fleet.Fleet(); fleet.STATE_FILE = _os.path.join(_tf.mkdtemp(), "durum.json")
w = fleet.Worker({"id": "u1", "name": "UPS-1", "type": "ups", "host": "127.0.0.1", "protocol": "snmp"}, 10)
w._last_ok, w._last_alarms = True, {"aküde çalışıyor": "Aküde çalışıyor"}
f.workers = {"u1": w}; f.save_state(); f.workers = {}
check(f.load_state().get("u1") == (True, {"aküde çalışıyor": "Aküde çalışıyor"}), "alarm durumu kaydedilip geri okunuyor")
w2 = fleet.Worker(w.dev, 10); evs2 = []; w2.on_event = lambda wk, lvl, txt, key=None: evs2.append(txt)
w2._last_ok, w2._last_alarms = f.load_state()["u1"]
w2.good(alarms=[{"name": "Aküde çalışıyor"}])
check(evs2 == [], "yeniden acilista suren alarm tekrar 'yeni alarm' sayilmiyor")

# --- esik alarmlari ---
fleet.THRESH_FILE = _os.path.join(_tf.mkdtemp(), "esikler.json")
cfg = fleet.load_thresholds()
check(cfg["load_high"] == 80 and cfg["charge_low"] == 50 and cfg["enabled"], "esik varsayilanlari: %s" % cfg)
U = {"mode": "normal", "load": 60, "load_max": 85, "charge": 99, "runtime": 120, "batt_temp": 0,
     "in_v": [396, 397, 396], "out_v": [398, 398, 397]}
mem = {}
check(fleet.threshold_alarms(U, mem, now=0) == [], "esik: bekleme suresi dolmadan alarm yok")
al = fleet.threshold_alarms(U, mem, now=31)
check([a["key"] for a in al] == ["yük yüksek"] and al[0]["kind"] == "esik" and "%85" in al[0]["name"], "esik: 30 sn sonra yuk alarmi %s" % al)
check(fleet.alarm_key("Yük yüksek: %86 (sınır %80)") == "yük yüksek", "esik: deger degisince ayni alarm kimligi")
U["load_max"] = 79
check(len(fleet.threshold_alarms(U, mem, now=40)) == 1, "esik: sinirin hemen altinda alarm surer (pay)")
U["load_max"] = 76
check(fleet.threshold_alarms(U, mem, now=50) == [], "esik: pay kadar dusunce alarm biter")
U2 = {"mode": "battery", "load": 5, "charge": 99, "runtime": 120, "batt_temp": 0, "in_v": [0, 0, 0], "out_v": [230.3, 230, 230]}
check(fleet.threshold_alarms(U2, {}, now=0, cfg=dict(cfg, delay=0)) == [], "esik: 230 V faz-notr ve aküdeyken 0 V giris alarm degil")
U2["out_v"] = [398, 350, 398]
al = fleet.threshold_alarms(U2, {}, now=0, cfg=dict(cfg, delay=0))
check(len(al) == 1 and al[0]["key"] == "çıkış gerilimi sapması", "esik: 400 V sistemde yuzde 12 cikis sapmasi %s" % al)
fleet.save_thresholds({"enabled": False, "load_high": 70})
check(fleet.load_thresholds()["enabled"] is False and fleet.threshold_alarms(U, {}, now=99) == [], "esik: kapatilinca alarm yok")

# --- 13.12 aksami: elektrik gidip geldi (3 kesinti, 21:26-21:47) -> tek olay ---
GG = []
NOWg = [2000000.0]
real = dict(bildirim.load(), on_clear=True, settle_minutes=5, batch_seconds=60, update_minutes=10)
Ng = bildirim.Notifier(clock=lambda: NOWg[0], sender=lambda cfg, sj, tx, html_body=None: GG.append((NOWg[0], sj)))
Ng.manual = True; Ng.cfg_fn = lambda: real
UP = ["Apc Ups 1", "Apc Ups 2", "Apc Ups 3", "Vertiv Ups 1", "Vertiv Ups 2", "Merlin Gerin Ups 1", "Merlin Gerin Ups 2", "Merlin Gerin Ups 3"]
BAT = {n: False for n in UP}
Ng.state_fn = lambda: [{"name": n, "type": "ups", "host": "", "ok": True, "error": None, "mode": "battery" if BAT[n] else "normal",
                        "charge": 99, "runtime": 100, "load": 5, "alarms": ["Aküde çalışıyor", "Şebeke yok"] if BAT[n] else []} for n in UP]
def gset(names, on):
    for n in names:
        BAT[n] = on
        for k, t in (("aküde çalışıyor", "Aküde çalışıyor"), ("şebeke yok", "Şebeke yok")):
            Ng.add({"time": "t", "level": "alarm" if on else "ok", "device": n, "host": "", "text": t if on else "Bitti: " + t, "key": k})
def grun(sec):
    for _ in range(sec):
        NOWg[0] += 1; Ng.step()
t0 = NOWg[0]
gset(UP[:7], True); grun(8); gset(UP[:3], False); grun(80); gset(UP[3:7], False)        # 1. kesinti ~1,5 dk
grun(284); gset(UP[:5], True); grun(44); gset(UP[:5], False)                            # 2. kesinti 44 sn
grun(142); gset(UP[:3] + UP[5:], True); grun(30); gset(UP[:3], False); grun(648); gset(UP[5:], False)   # 3. kesinti ~11 dk
grun(400)
subs = [x[1] for x in GG]
check(Ng.inc is None and len(GG) == 4, "gel-git: 3 kesinti tek olay, her kesinti icin e-posta + ozet = 4 (eskiden 5): %s" % subs)
check("2. kez" in subs[1] and "3. kez" in subs[2], "her yeni kesinti ayri e-posta: " + str(subs))
check("aküye geçti" in subs[0] and "7/8" in subs[0], "ilk e-posta akuye gecen cihaz sayisini veriyor: " + subs[0])
check("3 kez kesildi" in subs[-1] and "Normale döndü" in subs[-1], "ozet kac kez kesildigini soyluyor: " + subs[-1])
check(GG[0][0] - t0 >= 60, "ilk e-posta toplama suresinden once gitmiyor")

# Galaxy PW: alarm sayfasi bos / yavas / 404 ya da olay kaydi parola isterse de adlar olay kaydindan okunur
import http.server as _hs
_LOGW = "2026/12/13 21:10:00\nDate, Time ,Description\n2026/12/13,21:02:52,Utility failure\n2026/12/13,21:02:53,Output on battery\n"
_MW = {}
class _HW(_hs.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path.startswith("/ups_propAlarms"):
            if _MW["page"] == "slow": time.sleep(1.5)
            if _MW["page"] == "404": self.send_response(404); self.end_headers(); return
            self.send_response(200); self.end_headers(); self.wfile.write(b"<html></html>"); return
        if _MW.get("auth") and "Authorization" not in self.headers:
            self.send_response(401); self.end_headers(); return
        self.send_response(200); self.end_headers(); self.wfile.write(_LOGW.encode())
_sw = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _HW); threading.Thread(target=_sw.serve_forever, daemon=True).start()
_hw = "127.0.0.1:%d" % _sw.server_port
for _m in ({"page": "blank"}, {"page": "slow"}, {"page": "404"}, {"page": "blank", "auth": 1}):
    _MW.clear(); _MW.update(_m); g.EVENT_LOG_HOSTS.clear()
    _r = g.fetch_mge_web_alarms(_hw, timeout=0.5)
    check(_r and [x["text"] for x in _r] == ["Aküde çalışıyor", "Şebeke arızası"], "Galaxy PW olay kaydi okunuyor (%s): %s" % (_m, _r or g.WEB_ERR.get(_hw)))
_sw.shutdown()
print("bildirim: tamam")
