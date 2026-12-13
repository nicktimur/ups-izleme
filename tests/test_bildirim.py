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
for i, (lvl, txt) in enumerate([("alarm", "Aküde çalışıyor"), ("alarm", "İletişim yok: zaman aşımı"), ("ok", "Bitti: Bypass'ta")]):
    bildirim.NOTIFIER.add({"time": "2026-12-13 10:0%d:00" % i, "level": lvl, "device": "UPS-%d" % i, "host": "10.0.0.%d" % i, "text": txt})
check(len(MAILS) == 1, "olaylar hemen gonderilmiyor (toplaniyor)")
for _ in range(40):
    if len(MAILS) == 2:
        break
    time.sleep(0.5)
check(len(MAILS) == 2, "3 olay tek e-postada")
import email, email.policy
m = email.message_from_string(MAILS[1], policy=email.policy.default)
check(m["Subject"].startswith("[UPS İzleme] 2 alarm · 1 düzelme"), "konu satiri ozet veriyor: " + m["Subject"])
check("Aküde çalışıyor" in m.get_content() and m["To"] == "a@test, b@test", "govde ve alicilar")
bildirim.save({"on_clear": False})
bildirim.NOTIFIER.add({"time": "x", "level": "ok", "device": "UPS-1", "host": "", "text": "Bitti: x"})
check(bildirim.NOTIFIER.status()["queued"] == 0, "duzelme bildirimi kapatilabiliyor")
bildirim.save({"email_enabled": True, "smtp_port": 1})
r = bildirim.send_test()
check(not r["ok"] and "bağlanılamadı" in r["error"], "erisilemeyen sunucu hatasi anlasilir: " + r["error"][:60])
print("bildirim: tamam")
