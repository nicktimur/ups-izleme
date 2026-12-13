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
                     "sender": "izleme@test", "recipients": "a@test; b@test", "batch_seconds": 5, "password": "gizli"})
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
N.state_fn = lambda: [{"name": n, "type": "ups", "host": "", "ok": True, "error": None, "mode": m, "charge": 99,
                       "runtime": 100, "load": 3, "alarms": []} for n, m in STATE.items()]
def tick(sec):
    for _ in range(sec):
        NOW[0] += 1
        N.step()
base = len(MAILS)
STATE.update({"UPS-1": "battery", "UPS-2": "battery"})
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
N.add({"time": "t", "level": "alarm", "device": "UPS-2", "host": "", "text": "Fan arızası", "key": "fan arızası"})
tick(2)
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
print("bildirim: tamam")
