# -*- coding: utf-8 -*-
"""
bildirim.py - Alarm olaylarini e-posta ile bildirir.

Ayarlar bildirim.json dosyasindadir (arayuzde: Bildirimler). Olaylar hemen
gonderilmez; kisa bir bekleme suresi (varsayilan 60 sn) icinde gelenler tek bir
e-postada toplanir, boylece ayni anda dusen 10 alarm 10 ayri e-posta olmaz.
Sadece Python'un kendi smtplib'i kullanilir; Mac ve Windows'ta ayni calisir.
"""

import json
import os
import smtplib
import socket
import ssl
import sys
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.environ.get("BILDIRIM_DOSYASI") or os.path.join(HERE, "bildirim.json")

DEFAULTS = {
    "email_enabled": False,
    "smtp_host": "",
    "smtp_port": 587,
    "security": "starttls",          # starttls | ssl | none
    "username": "",
    "password": "",
    "sender": "",
    "recipients": [],
    "on_alarm": True,                # yeni alarm
    "on_clear": True,                # alarm bitti / iletisim geri geldi
    "on_comm": True,                 # iletisim kesildi
    "batch_seconds": 60,             # bu sure icindeki olaylar tek e-postada
    "subject_prefix": "[UPS İzleme]",
    "verify_cert": True,             # sunucu sertifikasini dogrula (kapatmak guvenligi azaltir)
}
SECRET = "********"
_lock = threading.Lock()


def load():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    if isinstance(cfg.get("recipients"), str):
        cfg["recipients"] = split_addrs(cfg["recipients"])
    return cfg


def split_addrs(text):
    return [a.strip() for a in str(text).replace(";", ",").replace("\n", ",").split(",") if a.strip()]


def public(cfg=None):
    """Arayuze giden kopya: parola gosterilmez."""
    cfg = dict(cfg or load())
    cfg["password_set"] = bool(cfg.get("password"))
    cfg["password"] = SECRET if cfg.get("password") else ""
    cfg["file"] = CONFIG_FILE
    return cfg


def save(new):
    cfg = load()
    for k in DEFAULTS:
        if k not in new:
            continue
        v = new[k]
        if k == "password" and v == SECRET:
            continue                                  # degismedi
        if k == "recipients":
            v = split_addrs(v) if isinstance(v, str) else [str(x).strip() for x in v if str(x).strip()]
        elif k in ("smtp_port", "batch_seconds"):
            v = int(v or DEFAULTS[k])
        elif isinstance(DEFAULTS[k], bool):
            v = bool(v)
        else:
            v = str(v).strip() if k != "password" else str(v)
        cfg[k] = v
    if cfg["security"] not in ("starttls", "ssl", "none"):
        cfg["security"] = "starttls"
    cfg["batch_seconds"] = max(5, min(3600, cfg["batch_seconds"]))
    with _lock:
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({k: cfg[k] for k in DEFAULTS}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CONFIG_FILE)
    return cfg


_ca_cache = {}


def _system_roots_pem():
    """Python'un kendi sertifika listesi bos olabilir (Mac'te python.org kurulumu). Isletim sisteminin
    guvenilir kok sertifikalarini PEM olarak dondurur."""
    if "pem" in _ca_cache:
        return _ca_cache["pem"]
    pem = ""
    try:
        import certifi                                    # kuruluysa
        with open(certifi.where(), "r", encoding="ascii", errors="ignore") as f:
            pem = f.read()
    except Exception:
        pass
    if not pem and sys.platform == "darwin":
        import subprocess
        for kc in ("/System/Library/Keychains/SystemRootCertificates.keychain", "/Library/Keychains/System.keychain"):
            try:
                pem += subprocess.run(["security", "find-certificate", "-a", "-p", kc], capture_output=True,
                                      text=True, timeout=15).stdout
            except Exception:
                pass
    _ca_cache["pem"] = pem
    return pem


def ssl_context(cfg):
    ctx = ssl.create_default_context()
    if not cfg.get("verify_cert", True):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    pem = _system_roots_pem()
    if pem:
        try:
            ctx.load_verify_locations(cadata=pem)
        except (ssl.SSLError, ValueError):
            pass
    return ctx


def send_mail(cfg, subject, body, timeout=20):
    if not cfg.get("smtp_host"):
        raise ValueError("SMTP sunucusu yazılmamış.")
    to = cfg.get("recipients") or []
    if not to:
        raise ValueError("Alıcı e-posta adresi yazılmamış.")
    sender = cfg.get("sender") or cfg.get("username")
    if not sender:
        raise ValueError("Gönderen adresi yazılmamış.")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    msg.set_content(body, charset="utf-8", cte="quoted-printable")
    host, port, sec = cfg["smtp_host"], int(cfg.get("smtp_port") or 587), cfg.get("security", "starttls")
    stage = "%s:%d sunucusuna bağlanırken" % (host, port)
    try:
        if sec == "ssl":
            s = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ssl_context(cfg))
        else:
            s = smtplib.SMTP(host, port, timeout=timeout)
    except Exception as e:
        e.stage = stage
        raise
    try:
        s.ehlo()
        if sec == "starttls":
            stage = "şifreli bağlantıya (STARTTLS) geçerken"
            s.starttls(context=ssl_context(cfg))
            s.ehlo()
        if cfg.get("username"):
            stage = "oturum açarken (%s)" % cfg["username"]
            s.login(cfg["username"], cfg.get("password", ""))
        stage = "e-postayı gönderirken"
        s.send_message(msg)
    except Exception as e:
        e.stage = stage
        raise
    finally:
        try:
            s.quit()
        except Exception:
            pass


def explain(e):
    """SMTP hatasini Turkce, ne yapilacagini soyleyen bir cumleye cevirir."""
    stage = getattr(e, "stage", "")
    msg = _explain(e)
    return ("%s: %s" % (stage[:1].upper() + stage[1:], msg)) if stage else msg


def log_line(text):
    try:
        d = os.path.join(HERE, "kayitlar")
        os.makedirs(d, exist_ok=True)
        with open(os.environ.get("EPOSTA_GUNLUGU") or os.path.join(d, "eposta_gunlugu.txt"), "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), text))
    except OSError:
        pass


def _explain(e):
    t = "%s %s" % (type(e).__name__, e)
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return "Kullanıcı adı veya parola kabul edilmedi (%s). Gmail/Outlook'ta normal parola yerine 'uygulama parolası' gerekir." % t
    if isinstance(e, (ConnectionRefusedError, TimeoutError)) or "timed out" in t:
        return "Sunucuya bağlanılamadı (%s). Sunucu adı/port doğru mu, bu bilgisayardan dışarıya bu porta izin var mı?" % t
    if "local issuer" in t or "self-signed" in t or "self signed" in t:
        return ("Sunucunun sertifikası doğrulanamadı (%s). Sunucu kendi imzaladığı ya da eksik zincirli bir sertifika "
                "kullanıyor olabilir. Hosting panelindeki SMTP sunucu adını (çoğu zaman hosting firmasının sunucu adı) "
                "deneyin; olmazsa 'Sertifikayı doğrula' anahtarını kapatıp tekrar deneyin." % t)
    if isinstance(e, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in t:
        return ("Sunucunun güvenlik sertifikası bu sunucu adına değil (%s). Sunucu adına hosting firmasının "
                "verdiği giden posta (SMTP) adresini yazın; çoğu zaman mail.alanadi ya da hosting firmasının kendi sunucu adıdır." % t)
    if isinstance(e, smtplib.SMTPServerDisconnected):
        return "Sunucu bağlantıyı kapattı (%s). Port/güvenlik eşleşmesini değiştirip deneyin: 587 + STARTTLS ya da 465 + SSL." % t
    if isinstance(e, ssl.SSLError):
        return "Şifreli bağlantı kurulamadı (%s). Port 465 ise 'SSL', 587 ise 'STARTTLS' seçin." % t
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return "Alıcı adresi reddedildi: %s" % t
    if "getaddrinfo" in t or "Name or service" in t or "nodename" in t:
        return "Sunucu adı bulunamadı (%s)." % t
    return t


LEVEL_TXT = {"alarm": "ALARM", "ok": "DÜZELDİ", "info": "BİLGİ"}


class Notifier:
    """Fleet olaylarini toplar ve e-posta olarak gonderir."""

    def __init__(self):
        self.lock = threading.Lock()
        self.queue = []
        self.first = None
        self.last = {"time": None, "ok": None, "error": None, "count": 0}
        self.thread = None

    def wants(self, cfg, e):
        if not cfg.get("email_enabled"):
            return False
        txt = e.get("text", "")
        if e.get("level") == "alarm":
            return cfg.get("on_comm", True) if txt.startswith("İletişim yok") else cfg.get("on_alarm", True)
        if e.get("level") == "ok":
            return cfg.get("on_clear", True)
        return False

    def add(self, e):
        cfg = load()
        if not self.wants(cfg, e):
            return
        with self.lock:
            self.queue.append(e)
            if self.first is None:
                self.first = time.time()
            if not (self.thread and self.thread.is_alive()):
                self.thread = threading.Thread(target=self.run, daemon=True)
                self.thread.start()

    def run(self):
        while True:
            cfg = load()
            with self.lock:
                if not self.queue:
                    self.first = None
                    return
                wait = self.first + cfg.get("batch_seconds", 60) - time.time()
            if wait > 0:
                time.sleep(min(wait, 5))
                continue
            with self.lock:
                batch, self.queue, self.first = self.queue, [], None
            subject, body = self.compose(cfg, batch)
            try:
                send_mail(cfg, subject, body)
                self.set_last(True, None, len(batch))
                log_line("GÖNDERİLDİ  %s -> %s" % (subject, ", ".join(cfg.get("recipients") or [])))
            except Exception as ex:
                self.set_last(False, explain(ex), len(batch))
                log_line("HATA  %s  (%s)" % (explain(ex), subject))

    def set_last(self, ok, err, n):
        with self.lock:
            self.last = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ok": ok, "error": err, "count": n}

    def compose(self, cfg, batch):
        nal = sum(1 for e in batch if e.get("level") == "alarm")
        nok = len(batch) - nal
        first = batch[0]
        if len(batch) == 1:
            what = "%s: %s" % (first.get("device", ""), first.get("text", ""))
            subject = "%s %s %s" % (cfg.get("subject_prefix", ""), LEVEL_TXT.get(first.get("level"), ""), what)
        else:
            parts = []
            if nal:
                parts.append("%d alarm" % nal)
            if nok:
                parts.append("%d düzelme" % nok)
            devs = sorted({e.get("device", "") for e in batch})
            subject = "%s %s (%s)" % (cfg.get("subject_prefix", ""), " · ".join(parts),
                                       ", ".join(devs[:3]) + (" +%d" % (len(devs) - 3) if len(devs) > 3 else ""))
        lines = ["Veri merkezi izleme sisteminden otomatik bildirim.", ""]
        for e in sorted(batch, key=lambda x: x.get("time", "")):
            lines.append("%s  %-8s  %s (%s)" % (e.get("time", ""), LEVEL_TXT.get(e.get("level"), ""),
                                              e.get("device", ""), e.get("host", "")))
            lines.append("    %s" % e.get("text", ""))
        lines += ["", "Bu e-posta %s bilgisayarındaki UPS izleme aracından gönderildi." % socket.gethostname(),
                  "Ayarlar: arayüzde Bildirimler bölümü."]
        return subject.strip()[:250], "\n".join(lines)

    def status(self):
        with self.lock:
            return {"queued": len(self.queue), "last": dict(self.last)}


NOTIFIER = Notifier()


def send_test(cfg=None):
    cfg = cfg or load()
    try:
        send_mail(cfg, "%s Deneme e-postası" % cfg.get("subject_prefix", ""),
                  "Bu bir deneme e-postasıdır. UPS izleme aracının e-posta ayarları çalışıyor.\n\n%s" %
                  datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        NOTIFIER.set_last(True, None, 0)
        log_line("DENEME GÖNDERİLDİ -> %s" % ", ".join(cfg.get("recipients") or []))
        return {"ok": True}
    except Exception as e:
        err = explain(e)
        NOTIFIER.set_last(False, err, 0)
        log_line("DENEME HATASI  %s" % err)
        return {"ok": False, "error": err}
