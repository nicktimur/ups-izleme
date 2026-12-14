# -*- coding: utf-8 -*-
"""
bildirim.py - Alarm olaylarini e-posta ile bildirir.

Ayarlar bildirim.json dosyasindadir (arayuzde: Bildirimler). Olaylar hemen
gonderilmez; kisa bir bekleme suresi (varsayilan 60 sn) icinde gelenler tek bir
e-postada toplanir, boylece ayni anda dusen 10 alarm 10 ayri e-posta olmaz.
Sadece Python'un kendi smtplib'i kullanilir; Mac ve Windows'ta ayni calisir.
"""

import html
import json
import os
import re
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
    "batch_seconds": 60,             # ilk alarmdan sonra bu kadar beklenir, ayni anda dusenler tek e-postada
    "update_minutes": 10,            # olay surerken yeni cihaz/alarm eklenirse en sik bu aralikla guncelleme
    "settle_minutes": 5,             # her sey normale donunce bu kadar beklenir; elektrik gidip gelirse olay surer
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
        elif k in ("smtp_port", "batch_seconds", "update_minutes", "settle_minutes"):
            v = int(v if v not in (None, "") else DEFAULTS[k])
        elif isinstance(DEFAULTS[k], bool):
            v = bool(v)
        else:
            v = str(v).strip() if k != "password" else str(v)
        cfg[k] = v
    if cfg["security"] not in ("starttls", "ssl", "none"):
        cfg["security"] = "starttls"
    cfg["batch_seconds"] = max(5, min(3600, cfg["batch_seconds"]))
    cfg["update_minutes"] = max(1, min(720, cfg["update_minutes"]))
    cfg["settle_minutes"] = max(0, min(60, int(cfg.get("settle_minutes", 5))))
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


def send_mail(cfg, subject, body, timeout=20, html_body=None):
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
    if html_body:
        msg.add_alternative(html_body, subtype="html", charset="utf-8", cte="quoted-printable")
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
COMM_KEY = "__iletisim__"
RETRY_SECONDS, RETRY_TIMES = 60, 30          # gonderilemeyen e-posta: 30 dk boyunca dakikada bir tekrar

# Renkler arayuzun acik temasiyla ayni (durum renkleri: iyi / uyari / ciddi / kritik)
C = {"ok": "#0a8f1f", "okbg": "#e6f4ea", "bad": "#d33a3b", "badbg": "#fdecec", "warn": "#a86b00", "warnbg": "#fff4d6",
     "warnfill": "#fbb315", "ser": "#c7561f", "serbg": "#fdeee5", "serfill": "#f18a59", "ink": "#1d2433", "dim": "#667085",
     "line": "#e4e7ec", "bg": "#f2f4f7", "card": "#ffffff", "track": "#eef1f5", "acc": "#257de0"}
STATE = {   # durum: (etiket, yazi rengi, zemin, cubuk rengi, oncelik)
    "down": ("Bağlantı yok", C["bad"], C["badbg"], "#d33a3b", 5),
    "off": ("Çıkış kapalı", C["bad"], C["badbg"], "#d33a3b", 5),
    "battery": ("Aküde", C["ser"], C["serbg"], C["serfill"], 4),
    "bypass": ("Bypass", C["warn"], C["warnbg"], C["warnfill"], 3),
    "alarm": ("Alarm", C["bad"], C["badbg"], "#e98a8b", 2),
    "normal": ("Normal", C["ok"], C["okbg"], "#9fd8a9", 1),
    "unknown": ("Bilinmiyor", C["dim"], C["track"], "#d0d5dd", 0),
}
_MAINS_WORDS = ("şebeke", "giriş hatalı", "giriş arızası", "utility", "input", "normal ac")
_BATT_WORDS = ("aküde çalışıyor", "çıkış kaynağı", "aküde geçen süre", "on battery", "aküden besleniyor")


def _fold(t):
    return str(t).replace("İ", "i").replace("I", "ı").casefold()


def pretty_alarm(name):
    """E-postada gosterilecek kisa alarm adi."""
    n = str(name)
    m = re.match(r"^(\d+) alarm bildiriliyor", n)
    if m:
        return "Kartta %s alarm (adları okunamadı)" % m.group(1)
    n = re.sub(r"\s*\((izleme başladığında aktifti|sıfırlamada hâlâ aktifti)\)$", "", n)
    n = re.sub(r":\s*EVET$", "", n)
    n = re.sub(r"^(Aküde geçen süre|Kalan süre):.*$", r"\1", n)
    return n


def _ev_key(e):
    if e.get("key"):
        return e["key"]
    t = e.get("text", "")
    if t.startswith("İletişim yok") or t.startswith("İletişim geri geldi"):
        return COMM_KEY
    if t.startswith("Bitti: "):
        t = t[7:]
    return _fold(pretty_alarm(t)).strip()


def fmt_dur(sec):
    sec = int(round(max(0, sec)))
    if sec < 60:
        return "%d sn" % sec
    m, s = divmod(sec, 60)
    if m < 60:
        return "%d dk %d sn" % (m, s) if s else "%d dk" % m
    h, m = divmod(m, 60)
    return "%d sa %d dk" % (h, m)


def _hm(t, sec=True):
    return datetime.fromtimestamp(t).strftime("%H:%M:%S" if sec else "%H:%M")


def _esc(t):
    return html.escape(str(t), quote=True)


def _num(v, nd=0):
    if v is None:
        return "–"
    return ("%%.%df" % nd) % v


QUIET_SECONDS = 60     # kesinti e-postasi: son olaydan / cihaz durum degisiminden sonra bu kadar sessizlik (durum otursun)
MAX_EXTRA = 300        # ... ama toplama suresinden en fazla bu kadar sonra yine de gonderilir (durum hic oturmazsa)
UNSETTLED = ("battery", "bypass", "down", "unknown", "off")   # bitis: akude/bypass'ta cihaz kalmamali; akuye gecmis bir cihaz da okunamiyorsa beklenir


class Notifier:
    """Fleet olaylarini 'olay' (incident) olarak toplar ve e-posta gonderir.

    - Ilk alarmdan sonra batch_seconds kadar beklenir (ayni anda dusen alarmlar toplanir), sonra
      tek bir "olay basladi" e-postasi gider: cihazlarin durum tablosu ile.
    - Olay surerken sadece YENI bir cihaz ya da yeni bir alarm turu eklenirse ve son e-postadan
      en az update_minutes gectiyse "guncelleme" gider. Deger degisimleri e-posta uretmez.
    - "Olay basladi" e-postasi, toplama suresi dolduktan sonra da olaylar QUIET_SECONDS boyunca durulana kadar
      bekler (en fazla MAX_EXTRA saniye daha): kartlarin gec gelen alarmlari (olay kaydi, web sayfasi) da girsin.
    - Butun alarmlar bitip settle_minutes boyunca geri gelmezse "normale dondu" ozeti gider
      (sure, kac kez kesildigi, cihaz zaman cizelgesi, en dusuk aku). Elektrik gidip gelirse (gel-git)
      bu sure icinde donen alarmlar ayni olaya eklenir. Her YENI kesinti (cihazlar yeniden akuye gecince)
      update_minutes beklemeden, bilgi toplaninca (batch_seconds + sessizlik) "Elektrik yeniden kesildi" e-postasi uretir.
    """

    def __init__(self, clock=None, sender=None):
        self.lock = threading.Lock()
        self.clock = clock or time.time
        self.sender = sender or send_mail
        self.state_fn = None                # Fleet baglar: cihazlarin o anki durumu
        self.active = {}                    # (cihaz, anahtar) -> olay
        self.inc = None
        self.last = {"time": None, "ok": None, "error": None, "count": 0}
        self.thread = None
        self.manual = False                 # testler/onizleme step() ile surer
        self.cfg_fn = load

    # --- olaylar ------------------------------------------------------------
    def wants(self, cfg, e):
        if not cfg.get("email_enabled"):
            return False
        if e.get("level") == "alarm":
            return cfg.get("on_comm", True) if _ev_key(e) == COMM_KEY else cfg.get("on_alarm", True)
        return e.get("level") == "ok"

    def add(self, e):
        cfg = self.cfg_fn()
        if not self.wants(cfg, e):
            return
        now = self.clock()
        k = (e.get("device", ""), _ev_key(e))
        with self.lock:
            if e.get("level") == "alarm":
                self.active[k] = e
                if self.inc is None:
                    self.inc = self._new_inc(now)
                if k not in self.inc["seen"]:
                    self.inc["seen"].add(k)
                    self.inc["fresh"].append(k)
                self.inc["names"].setdefault(k[0], {})[k[1]] = pretty_alarm(e.get("text", ""))
                self.inc["hosts"].setdefault(k[0], e.get("host", ""))
            else:
                self.active.pop(k, None)
                if k[1] == COMM_KEY:
                    for kk in [x for x in self.active if x[0] == k[0] and x[1] == COMM_KEY]:
                        self.active.pop(kk, None)
            if self.inc is not None:
                self.inc["events"].append(dict(e, _t=now))
            if not self.manual and not (self.thread and self.thread.is_alive()) and self.inc is not None:
                self.thread = threading.Thread(target=self.run, daemon=True)
                self.thread.start()

    # --- kapat-ac: suren olay diske yazilir, acilista geri yuklenir -----------------
    def _dump(self):
        if not getattr(self, "persist_path", None) or self.manual:
            return
        inc = self.inc
        try:
            if inc is None:
                if os.path.exists(self.persist_path):
                    os.remove(self.persist_path)
                return
            data = dict(inc, seen=[list(k) for k in inc["seen"]], fresh=[list(k) for k in inc["fresh"]],
                        events=inc["events"][-400:], active=[[k[0], k[1], v] for k, v in self.active.items()],
                        saved=time.time())
            tmp = self.persist_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.persist_path)
        except (OSError, TypeError, ValueError):
            pass

    def restore(self, path, max_age=6 * 3600):
        """Program yeniden acildiginda yarim kalan olayi geri yukler: bitince 'normale dondu' ozeti yine gelir,
        olay basladi e-postasi ikinci kez gitmez."""
        self.persist_path = path
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return False
        if time.time() - float(d.get("saved", 0)) > max_age:
            return False
        with self.lock:
            if self.inc is not None:
                return False
            active = d.pop("active", [])
            d.pop("saved", None)
            d["seen"] = {tuple(k) for k in d.get("seen", [])}
            d["fresh"] = [tuple(k) for k in d.get("fresh", [])]
            self.inc = d
            self.active = {(a[0], a[1]): a[2] for a in active}
            self.inc["restored"] = time.time()
            if not self.manual and not (self.thread and self.thread.is_alive()):
                self.thread = threading.Thread(target=self.run, daemon=True)
                self.thread.start()
        log_line("Yarım kalan olay geri yüklendi (%d aktif alarm)" % len(self.active))
        return True

    def _new_inc(self, now):
        return {"start": now, "events": [], "seen": set(), "fresh": [], "names": {}, "hosts": {}, "sent": 0,
                "last_mail": None, "clear_since": None, "devs": {}, "order": [], "end": None, "peak": {}}

    def run(self):
        while True:
            try:
                if not self.step():
                    return
            except Exception as ex:          # bildirim hatasi izlemeyi durdurmasin
                log_line("HATA  bildirim döngüsü: %s" % ex)
            time.sleep(1)

    # --- durum ornekleme ----------------------------------------------------
    def _devices(self):
        try:
            return list(self.state_fn()) if self.state_fn else []
        except Exception:
            return []

    def _sample(self, now):
        inc = self.inc
        devs = self._devices()
        # Guvenlik agi: cihaz cevap veriyor ve alarmi yoksa ona ait "aktif" kayitlari dusur (kapat-ac sonrasi
        # ya da kacirilmis bir "Bitti" olayi yuzunden olay sonsuza kadar acik kalmasin).
        for d in devs:
            if d.get("ok") is True:
                for k in [k for k in self.active if k[0] == d["name"] and (k[1] == COMM_KEY or not d.get("alarms"))]:
                    self.active.pop(k, None)
        act = {}
        for (dname, key) in self.active:
            act.setdefault(dname, set()).add(key)
        names = [d["name"] for d in devs] + [n for n in act if n not in {d["name"] for d in devs}]
        info = {d["name"]: d for d in devs}
        for n in names:
            d = info.get(n, {"name": n, "type": "ups" if "ups" in _fold(n) else "diger", "host": inc["hosts"].get(n, "")})
            keys = act.get(n, set())
            st = "normal"
            if d.get("ok") is False or COMM_KEY in keys:
                st = "down"
            elif d.get("mode") == "off":
                st = "off"
            elif d.get("mode") == "battery" or any(any(w in k for w in _BATT_WORDS) for k in keys):
                st = "battery"
            elif d.get("mode") == "bypass":
                st = "bypass"
            elif keys:
                st = "alarm"
            elif d.get("ok") is None and "ok" in d:
                st = "unknown"
            r = inc["devs"].get(n)
            if r is None:
                r = inc["devs"][n] = {"name": n, "type": d.get("type", ""), "host": d.get("host", ""), "segs": [],
                                      "charge0": d.get("charge"), "min_charge": None, "min_runtime": None,
                                      "batt_secs": 0.0}
                inc["order"].append(n)
            r["now"] = {"state": st, "charge": d.get("charge"), "runtime": d.get("runtime"), "load": d.get("load"),
                        "alarms": [pretty_alarm(a) for a in d.get("alarms", [])] if "alarms" in d
                        else sorted(inc["names"].get(n, {}).get(k, k) for k in keys if k != COMM_KEY),
                        "error": d.get("error")}
            if r["segs"] and r["segs"][-1][2] == st:
                if st == "battery":
                    r["batt_secs"] += now - r["segs"][-1][1]
                r["segs"][-1][1] = now
            else:
                if r["segs"]:
                    inc["last_change"] = now                # cihaz durumu degisti (akuye gecti / dondu ...)
                    if r["segs"][-1][2] == "battery":
                        r["batt_secs"] += now - r["segs"][-1][1]
                    r["segs"][-1][1] = now
                r["segs"].append([now, now, st])
            if st != "normal":
                for f, v in (("min_charge", d.get("charge")), ("min_runtime", d.get("runtime"))):
                    if v is not None and (r[f] is None or v < r[f]):
                        r[f] = v
        nb = sum(1 for r in inc["devs"].values() if r["now"]["state"] == "battery")
        if nb > inc["peak"].get("battery", 0):
            inc["peak"]["battery"] = nb
        if nb and not inc.get("_nb_prev"):              # akuye yeni bir gecis: gel-git sayaci
            inc["waves"] = inc.get("waves", 0) + 1
            inc["wave_at"] = now
            if inc["waves"] > 1 and inc["sent"]:
                inc["fresh"].append(("__dalga__", str(inc["waves"])))
        inc["_nb_prev"] = nb

    # --- adim ---------------------------------------------------------------
    def step(self, now=None):
        """Bir zaman adimi: ornekle, gerekiyorsa e-posta gonder. Olay bittiyse False dondurur."""
        cfg = self.cfg_fn()
        now = self.clock() if now is None else now
        with self.lock:
            inc = self.inc
            if inc is None:
                return False
            self._sample(now)
            gather = max(5, int(cfg.get("batch_seconds", 60)))
            upd = max(1, int(cfg.get("update_minutes", 10))) * 60
            settle = int(cfg.get("settle_minutes", 5)) * 60 or min(gather, 60)
            quiet = min(QUIET_SECONDS, gather)
            last_ev = max([e["_t"] for e in inc["events"][-50:]] + [inc.get("last_change", 0), inc["start"]])
            # Bitis icin kesinlik: alarm kalmamali VE olaydaki hicbir cihaz akude/bypass'ta/iletisimsiz/okunmamis olmamali
            unsettled = [r["name"] for r in inc["devs"].values() if r.get("now", {}).get("state") in ("battery", "bypass")
                         or (r.get("now", {}).get("state") in UNSETTLED and any(g[2] in ("battery", "bypass") for g in r["segs"]))]
            mail = None
            # Yeni kesinti (elektrik yeniden gitti): update_minutes beklemeden, bilgi toplaninca e-posta.
            # Kisa surup donmus olsa da (alarm yokken de) gider.
            wa = inc.get("wave_at", now)
            wave_due = bool(inc["sent"] and any(k[0] == "__dalga__" for k in inc["fresh"]) and now - wa >= gather
                            and (now - last_ev >= quiet or now - wa >= gather + MAX_EXTRA))
            if self.active or unsettled:
                inc["clear_since"] = None
                if not inc["sent"] and now - inc["start"] >= gather and \
                        (now - last_ev >= quiet or now - inc["start"] >= gather + MAX_EXTRA):
                    mail = "start"
                elif wave_due:
                    mail = "update"
                elif inc["sent"] and inc["fresh"] and now - inc["last_mail"] >= upd:
                    mail = "update"
            else:
                inc["clear_since"] = inc["clear_since"] or now
                if wave_due:
                    mail = "update"
                elif now - inc["clear_since"] >= settle:
                    inc["end"] = inc["clear_since"]
                    mail = "end" if inc["sent"] else "short"
                    if mail == "end" and not cfg.get("on_clear", True):
                        mail = None
            done = inc["end"] is not None
            if mail or done or now - inc.get("_dumped", 0) >= 30:
                inc["_dumped"] = now
                dump = True
            else:
                dump = False
            if mail:
                subject, text, htm = compose(mail, inc, now, cfg)
                n = len(inc["events"])
                inc["sent"] += 1
                inc["last_mail"] = now
                inc["fresh"] = []
            if done:
                self.inc = None
            if dump:
                self._dump()
        if mail:
            self._send(cfg, subject, text, htm, n)
        return not done

    def _send(self, cfg, subject, text, htm, n, tries=0):
        try:
            self.sender(cfg, subject, text, html_body=htm)
            self.set_last(True, None, n)
            log_line("GÖNDERİLDİ  %s -> %s%s" % (subject, ", ".join(cfg.get("recipients") or []),
                                                  " (%d. denemede)" % (tries + 1) if tries else ""))
        except Exception as ex:
            self.set_last(False, explain(ex), n)
            log_line("HATA  %s  (%s)" % (explain(ex), subject))
            if not self.manual and tries < RETRY_TIMES:      # kesintide modem/internet gidip gelebilir
                t = threading.Timer(RETRY_SECONDS, self._send, (cfg, subject, text, htm, n, tries + 1))
                t.daemon = True
                t.start()

    def set_last(self, ok, err, n):
        with self.lock:
            self.last = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ok": ok, "error": err, "count": n}

    def status(self):
        with self.lock:
            inc = self.inc
            return {"queued": len(inc["events"]) if inc and not inc["sent"] else 0,
                    "incident": bool(inc), "last": dict(self.last)}


# ---------------------------------------------------------------------------
#  E-posta icerigi
# ---------------------------------------------------------------------------

def _was_batt(r):
    """Cihaz aküye gecti mi? Yeni kesinti e-postasinda (r["_since"]) yalnizca o kesintiden beri sayilir."""
    since = r.get("_since", 0)
    return any(sg[2] == "battery" and sg[1] >= since for sg in r.get("segs", []))


def _headline(rows, nups, inc=None):
    cnt = {}
    for r in rows:
        cnt[r["now"]["state"]] = cnt.get(r["now"]["state"], 0) + 1
    nb, nd, ny, na, no = (cnt.get(x, 0) for x in ("battery", "down", "bypass", "alarm", "off"))
    ever = [r for r in rows if r["now"]["state"] == "battery" or _was_batt(r)]
    if rows and nd == len(rows) and len(rows) > 1:
        return "Hiçbir cihaza ulaşılamıyor: izleme bilgisayarının ağ bağlantısını kontrol edin", "down"
    if nb or ever:
        names = (inc or {}).get("names", {})
        mains = [r for r in ever if any(w in _fold(a) for a in list(r["now"]["alarms"]) +
                                        list(names.get(r.get("name"), {}).values()) for w in _MAINS_WORDS)]
        if not mains:
            return ("%d UPS aküde, şebeke arızası bildirilmedi (akü testi olabilir)" % max(nb, len(ever))), "battery"
        tot = "/%d" % nups if nups else ""
        if len(ever) > nb:              # bazilari aküye gecip donmus (gel-git ya da kisa kesinti)
            now_txt = "şu an %d tanesi aküde" % nb if nb else "şu an hepsi şebekede"
            return "Şebeke kesintisi: %d%s UPS aküye geçti, %s" % (len(ever), tot, now_txt), "battery"
        return "Şebeke kesintisi: %d%s UPS aküde" % (nb, tot), "battery"
    if no:
        return "%d UPS çıkışı kapalı" % no, "off"
    if nd:
        return "%d cihazla iletişim kesildi" % nd, "down"
    if ny:
        return "%d UPS bypass'ta" % ny, "bypass"
    if na:
        return "%d cihazda alarm" % na, "alarm"
    return "Alarm durumu değişti", "alarm"


def _cause(inc):
    """Olayin genel adi (ozet e-postasi icin): en agir durum."""
    worst = "alarm"
    for r in inc["devs"].values():
        for s in r["segs"]:
            if STATE[s[2]][4] > STATE[worst][4]:
                worst = s[2]
    return {"battery": "Şebeke kesintisi", "down": "İletişim kesintisi", "off": "UPS çıkışı kapandı",
            "bypass": "Bypass'a geçiş", "alarm": "Alarm"}.get(worst, "Alarm"), worst


def _flow(inc, limit=14):
    """Olay akisi: ayni alarm birden cok cihazda dustuyse tek satir."""
    groups = []
    idx = {}
    for e in sorted(inc["events"], key=lambda x: x["_t"]):
        lvl = e.get("level")
        key = (lvl, _ev_key(e))
        g = idx.get(key)
        if g is None or e["_t"] - g["t"] > 120:
            txt = e.get("text", "")
            if txt.startswith("Bitti: "):
                txt = txt[7:]
            if key[1] == COMM_KEY:
                txt = "İletişim yok" if lvl == "alarm" else "İletişim geri geldi"
            g = {"t": e["_t"], "level": lvl, "text": pretty_alarm(txt), "devs": []}
            idx[key] = g
            groups.append(g)
        if e.get("device") not in g["devs"]:
            g["devs"].append(e.get("device"))
    more = max(0, len(groups) - limit)
    if more:
        groups = groups[:limit // 2] + groups[-(limit - limit // 2):]
    return groups, more


def _devlist(devs, total):
    if total and len(devs) == total and total > 2:
        return "tüm cihazlar (%d)" % total
    if len(devs) > 4:
        return "%s +%d" % (", ".join(devs[:3]), len(devs) - 3)
    return ", ".join(devs)


def _rows(inc):
    rows = [inc["devs"][n] for n in inc["order"]]
    show = [r for r in rows if r["type"] == "ups" or any(s[2] != "normal" for s in r["segs"])]
    return show


def compose(kind, inc, now, cfg):
    prefix = cfg.get("subject_prefix", "[UPS İzleme]")
    rows = _rows(inc)
    if kind == "update" and any(k[0] == "__dalga__" for k in inc.get("fresh", [])) and inc.get("wave_at"):
        rows = [dict(r, _since=inc["wave_at"] - 1) for r in rows]    # bu kesintide akuye gecenler
    nups = sum(1 for r in rows if r["type"] == "ups")
    host = socket.gethostname()
    if kind in ("start", "update", "test"):
        head, st = _headline(rows, nups, inc) if kind != "test" else ("Deneme: e-posta ayarları çalışıyor", "normal")
        if kind == "update":
            w = inc.get("waves", 0)
            head = ("Elektrik yeniden kesildi (%d. kez) · " % w if any(k[0] == "__dalga__" for k in inc.get("fresh", []))
                    else "Devam ediyor · ") + head
        sym = "⚠" if kind != "test" else "✉"
        subject = "%s %s %s" % (prefix, sym, head)
        sub = ("Başlangıç %s · %s sürüyor" % (_hm(inc["start"]), fmt_dur(now - inc["start"]))) if kind != "test" else \
            datetime.fromtimestamp(now).strftime("%d.%m.%Y %H:%M:%S")
    else:
        cause, st = _cause(inc)
        dur = (inc["end"] or now) - inc["start"]
        w = inc.get("waves", 0)
        what = cause.lower() if cause != "Alarm" else "alarm"
        if w > 1 and st == "battery":
            what = "şebeke gidip geldi (%d kez kesildi)," % w
        head = "Normale döndü · %s %s" % (what, fmt_dur(dur))
        if kind == "short":
            head = "Kısa süreli %s · %s, kendiliğinden düzeldi" % (what, fmt_dur(dur))
        subject = "%s ✅ %s" % (prefix, head)
        sub = "%s – %s" % (_hm(inc["start"]), _hm(inc["end"] or now))
        st = "normal"
    text = _text(kind, inc, rows, head, sub, now, host)
    htm = _html(kind, inc, rows, head, sub, st, now, host)
    return subject.strip()[:250], text, htm


def _text(kind, inc, rows, head, sub, now, host):
    L = [head, sub, ""]
    if kind in ("start", "update", "test"):
        L.append("CİHAZLARIN ŞU ANKİ DURUMU")
        for r in rows:
            n = r["now"]
            lab = "Şebekeye döndü" if n["state"] == "normal" and _was_batt(r) else STATE[n["state"]][0]
            L.append("  %-22s %-15s akü %%%s  kalan %s dk  yük %%%s" % (
                r["name"], lab, _num(n["charge"]), _num(n["runtime"]), _num(n["load"])))
            for a in n["alarms"][:6]:
                L.append("      · %s" % a)
    else:
        L.append("CİHAZ ÖZETİ")
        for r in rows:
            L.append("  %-22s aküde %-10s en düşük akü %%%s  %s" % (
                r["name"], fmt_dur(r["batt_secs"]) if r["batt_secs"] else "–", _num(r["min_charge"]),
                ", ".join(sorted(inc["names"].get(r["name"], {}).values()))[:120]))
    if kind != "test":
        L += ["", "OLAY AKIŞI"]
        groups, more = _flow(inc)
        for g in groups:
            L.append("  %s  %s %s — %s" % (_hm(g["t"]), "▲" if g["level"] == "alarm" else "✓", g["text"],
                                          _devlist(g["devs"], len(rows))))
        if more:
            L.append("  (%d satır daha, tamamı arayüzde: Alarmlar ve kayıtlar)" % more)
    L += ["", "Bu e-posta %s bilgisayarındaki UPS izleme aracından gönderildi." % host]
    return "\n".join(L)


def _pill(st, label=None):
    lab, fg, bg = STATE[st][0], STATE[st][1], STATE[st][2]
    return ('<span style="display:inline-block;padding:3px 9px;border-radius:999px;background:%s;color:%s;'
            'font-size:12px;font-weight:600;white-space:nowrap">%s</span>' % (bg, fg, _esc(label or lab)))


def _pctbar(v, color, h=8):
    """Yuzde cubugu: tablo hucreleriyle (Outlook dahil her istemcide gorunur), genisligi kaba gore akar."""
    p = max(0, min(100, v or 0))
    a = max(1, int(round(p)))
    cells = '<td width="%d%%" height="%d" style="width:%d%%;background:%s;font-size:0;line-height:0">&nbsp;</td>' % (a, h, a, color)
    if a < 100:
        cells += '<td width="%d%%" height="%d" style="width:%d%%;background:%s;font-size:0;line-height:0">&nbsp;</td>' % (100 - a, h, 100 - a, C["track"])
    return ('<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="width:100%%;border-collapse:collapse;'
            'border-radius:%dpx;overflow:hidden"><tr>%s</tr></table>' % (h // 2, cells))


def _tile(label, value, note="", color=None):
    return ('<td class="tl" valign="top" width="25%%" style="padding:5px;width:25%%"><div style="background:%s;border:1px solid %s;border-radius:12px;padding:11px 13px">'
            '<div style="font-size:11px;letter-spacing:.04em;text-transform:uppercase;color:%s;white-space:nowrap">%s</div>'
            '<div style="font-size:21px;font-weight:700;color:%s;margin-top:3px;white-space:nowrap">%s</div>'
            '<div style="font-size:12px;color:%s;margin-top:1px;white-space:nowrap">%s</div></div></td>'
            % (C["card"], C["line"], C["dim"], _esc(label), color or C["ink"], value, C["dim"], _esc(note)))


def _segments(inc, r, a, b, now):
    segs, cur = [], a
    for s0, s1, st in r["segs"]:
        s0, s1 = max(a, s0), min(b, max(s1, s0))
        if s0 > cur:
            segs.append((cur, s0, "normal"))
        segs.append((s0, s1, st))
        cur = max(cur, s1)
    if cur < b:
        last = r["segs"][-1][2] if r["segs"] else "normal"
        segs.append((cur, b, last if inc["end"] is None else "normal"))
    span = max(1.0, b - a)
    cells = []
    for s0, s1, st in segs:
        p = (s1 - s0) / span * 100
        if p <= 0:
            continue
        if cells and cells[-1][1] == st:
            cells[-1][0] += p
        else:
            cells.append([p, st])
    cells = [[max(1, int(round(c[0]))), c[1]] for c in cells if c[0] >= 0.3]
    if cells:
        big = max(range(len(cells)), key=lambda i: cells[i][0])
        cells[big][0] += 100 - sum(c[0] for c in cells)
    return cells


def _gantt(inc, rows, now):
    """Zaman cizelgesi: her cihaz icin ad + sure ustte, tam genislikte cubuk altta (telefonda da sigar)."""
    t0, t1 = inc["start"], (inc["end"] or now)
    pad = max(10.0, (t1 - t0) * 0.04)
    a, b = t0 - pad, t1 + pad
    out = []
    for r in rows:
        tds = "".join('<td width="%d%%" height="12" style="width:%d%%;background:%s;font-size:0;line-height:0">&nbsp;</td>'
                      % (w, w, STATE[st][3] if st != "normal" else "#e3e8ef") for w, st in _segments(inc, r, a, b, now))
        note = ("aküde " + fmt_dur(r["batt_secs"])) if r["batt_secs"] >= 1 else ""
        out.append('<tr><td style="padding:7px 0 0"><table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr>'
                   '<td style="font-size:13px;color:%s;font-weight:600">%s</td><td align="right" style="font-size:12px;color:%s;white-space:nowrap">%s</td></tr></table>'
                   '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="width:100%%;border-collapse:collapse;margin-top:4px;border-radius:6px;overflow:hidden"><tr>%s</tr></table></td></tr>'
                   % (C["ink"], _esc(r["name"]), C["dim"], note, tds))
    ticks = [a + (b - a) * i / 3 for i in range(4)]
    axis = ('<tr><td style="padding-top:6px"><table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr>%s</tr></table></td></tr>'
            % "".join('<td width="25%%" align="%s" style="font-size:11px;color:%s">%s</td>' % (
                ("left", "center", "center", "right")[i], C["dim"], _hm(t)) for i, t in enumerate(ticks)))
    used = []
    for r in rows:
        for s in r["segs"]:
            if s[2] not in used and s[2] != "normal":
                used.append(s[2])
    legend = "".join('<span style="display:inline-block;margin:0 14px 4px 0;font-size:12px;color:%s;white-space:nowrap">'
                     '<span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:%s;'
                     'vertical-align:-1px;margin-right:5px"></span>%s</span>' % (C["dim"], STATE[s][3] if s != "normal" else "#e3e8ef", STATE[s][0])
                     for s in sorted(used, key=lambda x: -STATE[x][4]) + ["normal"])
    return ('<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">%s%s</table>'
            '<div style="margin-top:10px">%s</div>' % ("".join(out), axis, legend))


def _devcard(name, pill, mid, alarms, dot):
    """Bir cihaz satiri: ad + durum ustte, olcumler ortada, alarmlar altta. Sutun yok, her genislikte okunur."""
    return ('<tr><td style="padding:12px 0;border-bottom:1px solid %s">'
            '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr>'
            '<td style="font-size:14px;color:%s"><span style="display:inline-block;width:9px;height:9px;border-radius:50%%;background:%s;'
            'margin-right:8px;vertical-align:1px"></span><b style="font-weight:600">%s</b></td><td align="right">%s</td></tr></table>'
            '%s%s</td></tr>' % (C["line"], C["ink"], dot, _esc(name), pill, mid,
                                ('<div style="font-size:12px;line-height:1.55;color:%s;margin-top:6px">%s</div>' % (C["dim"], alarms)) if alarms else ""))


def _meas(charge, color, parts):
    bar = ""
    if charge is not None:
        bar = ('<td width="38%%" style="width:38%%;padding-right:10px">%s</td>' % _pctbar(charge, color))
    txt = " &nbsp;&middot;&nbsp; ".join(p for p in parts if p)
    return ('<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="margin-top:8px"><tr>%s'
            '<td style="font-size:13px;color:%s">%s</td></tr></table>' % (bar, C["ink"], txt))


def _html(kind, inc, rows, head, sub, st, now, host):
    banner_fg = "#3d2a00" if st == "bypass" else "#ffffff"
    banner_bg = {"battery": "#c7561f", "down": "#c0392b", "off": "#c0392b", "alarm": "#c0392b", "bypass": "#fbb315",
                 "normal": "#0a8f1f"}[st]
    if kind == "test":
        banner_bg = C["acc"]
    icon = {"start": "&#9888;", "update": "&#9888;", "end": "&#10004;", "short": "&#10004;", "test": "&#9993;"}[kind]
    live = [r["now"] for r in rows]
    charges = [n["charge"] for n in live if n["charge"] is not None]
    runs = [n["runtime"] for n in live if n["runtime"] is not None]
    nups = sum(1 for r in rows if r["type"] == "ups") or len(rows)
    tiles = []
    if kind in ("start", "update", "test"):
        nb = sum(1 for n in live if n["state"] == "battery")
        nd = sum(1 for n in live if n["state"] == "down")
        nal = sum(1 for n in live if n["state"] not in ("normal", "unknown"))
        if kind == "test":
            tiles.append(_tile("Cihaz", "%d" % len(rows), "izleniyor"))
            tiles.append(_tile("Alarmda", "%d" % nal, "cihaz", C["bad"] if nal else C["ok"]))
        else:
            tiles.append(_tile("Başladı", _hm(inc["start"], False), fmt_dur(now - inc["start"]) + " önce"))
            nev = sum(1 for r in rows if r["now"]["state"] == "battery" or _was_batt(r))
            if nev > nb:
                tiles.append(_tile("Aküye geçen", "%d/%d" % (nev, nups), "şu an %d aküde" % nb, C["ser"]))
            else:
                tiles.append(_tile("Aküde", "%d/%d" % (nb, nups), "UPS", C["ser"]) if nb else
                             _tile("Alarmda", "%d/%d" % (nal, len(rows)), "cihaz", C["bad"]))
        tiles.append(_tile("En düşük akü", "%%%s" % _num(min(charges)) if charges else "–", "şarj",
                           C["ser"] if charges and min(charges) < 50 else None))
        tiles.append(_tile("Bağlantı yok", "%d" % nd, "cihaz", C["bad"]) if nd else
                     _tile("Kalan süre", "%s dk" % _num(min(runs)) if runs else "–", "en kısası"))
    else:
        dur = (inc["end"] or now) - inc["start"]
        mins = [r["min_charge"] for r in rows if r["min_charge"] is not None]
        mrun = [r["min_runtime"] for r in rows if r["min_runtime"] is not None]
        aff = sum(1 for r in rows if any(s[2] != "normal" for s in r["segs"]))
        tiles.append(_tile("Süre", fmt_dur(dur), "%s – %s" % (_hm(inc["start"], False), _hm(inc["end"] or now, False))))
        tiles.append(_tile("Etkilenen", "%d/%d" % (aff, len(rows)), "cihaz"))
        tiles.append(_tile("En düşük akü", "%%%s" % _num(min(mins)) if mins else "–", "olay boyunca"))
        tiles.append(_tile("Kalan süre", "%s dk" % _num(min(mrun)) if mrun else "–", "en kısası"))
    tiles_html = ('<table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr>%s</tr><tr>%s</tr></table>'
                  % ("".join(tiles[:2]), "".join(tiles[2:]))) if False else \
                 ('<table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr>%s</tr></table>' % "".join(tiles))
    body = []
    if kind in ("start", "update", "test"):
        cards = []
        for r in sorted(rows, key=lambda r: (-STATE[r["now"]["state"]][4], not _was_batt(r), inc["order"].index(r["name"]))):
            n = r["now"]
            al = n["alarms"]
            if n["state"] == "down" and n.get("error"):
                al = [str(n["error"])[:90]]
            col = C["ser"] if n["state"] == "battery" else ("#0a8f1f" if (n["charge"] or 0) >= 50 else C["ser"])
            parts = []
            if n["charge"] is not None:
                parts.append("<b>%%%s</b>" % _num(n["charge"]))
            if n["runtime"] is not None:
                parts.append("%s&nbsp;dk kalan" % _num(n["runtime"]))
            if n["load"] is not None:
                parts.append("yük&nbsp;%%%s" % _num(n["load"]))
            pill = _pill(n["state"])
            if n["state"] == "normal" and _was_batt(r):
                pill = _pill("normal", "Şebekeye döndü")
                al = ["%s aküde kaldı" % fmt_dur(r["batt_secs"])] + list(al)
            cards.append(_devcard(r["name"], pill, _meas(n["charge"], col, parts) if parts else "",
                                  " &middot; ".join(_esc(a) for a in al), STATE[n["state"]][3] if n["state"] != "normal" else C["ok"]))
        body.append(_section("Cihazların şu anki durumu",
                             '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;border-top:1px solid %s">%s</table>'
                             % (C["line"], "".join(cards))))
    else:
        body.append(_section("Zaman çizelgesi", _gantt(inc, rows, now)))
        cards = []
        for r in rows:
            seen = sorted(inc["names"].get(r["name"], {}).values())
            worst = max((s[2] for s in r["segs"]), key=lambda x: STATE[x][4], default="normal")
            parts = []
            if r["min_charge"] is not None:
                parts.append("en düşük akü <b>%%%s</b>" % _num(r["min_charge"]))
            if r["batt_secs"] >= 1:
                parts.append("aküde %s" % fmt_dur(r["batt_secs"]))
            mid = ('<div style="font-size:13px;color:%s;margin-top:6px">%s</div>' % (C["ink"], " &nbsp;&middot;&nbsp; ".join(parts))) if parts else ""
            cards.append(_devcard(r["name"], _pill(worst) if worst != "normal" else _pill("normal", "Etkilenmedi"), mid,
                                  " &middot; ".join(_esc(a) for a in seen), STATE[worst][3] if worst != "normal" else C["ok"]))
        body.append(_section("Cihaz özeti",
                             '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;border-top:1px solid %s">%s</table>'
                             % (C["line"], "".join(cards))))
    if kind != "test":
        groups, more = _flow(inc)
        li = []
        for g in groups:
            ok = g["level"] != "alarm"
            li.append('<tr><td valign="top" style="padding:5px 10px 5px 0;font-size:12px;color:%s;white-space:nowrap;font-family:Consolas,Menlo,monospace">%s</td>'
                      '<td valign="top" style="padding:9px 8px 5px 0"><div style="width:8px;height:8px;border-radius:50%%;background:%s;font-size:0;line-height:0">&nbsp;</div></td>'
                      '<td valign="top" style="padding:5px 0;font-size:13px;color:%s;line-height:1.45"><b style="font-weight:600">%s</b>'
                      '<br><span style="font-size:12px;color:%s">%s</span></td></tr>' % (
                          C["dim"], _hm(g["t"]), C["ok"] if ok else C["bad"], C["ink"],
                          ("Düzeldi: " if ok else "") + _esc(g["text"]), C["dim"], _esc(_devlist(g["devs"], len(rows)))))
        if more:
            li.append('<tr><td></td><td></td><td style="font-size:12px;color:%s;padding:4px 0">… %d satır daha (tamamı arayüzde: Alarmlar ve kayıtlar)</td></tr>' % (C["dim"], more))
        body.append(_section("Olay akışı", '<table role="presentation" cellpadding="0" cellspacing="0" style="border-collapse:collapse">%s</table>' % "".join(li)))
    if kind == "start":
        note = ("Olay sürerken yalnızca yeni bir cihaz ya da yeni bir alarm eklenirse güncelleme gelir. "
                "Her şey normale dönünce süre ve zaman çizelgesiyle özet gönderilir.")
    elif kind == "update":
        note = "Olay hâlâ sürüyor. Normale dönünce özet gönderilecek."
    elif kind == "test":
        note = "Bu bir deneme e-postasıdır. Gerçek alarmlarda bu tasarımda bildirim gelir."
    else:
        note = "Bütün alarmlar bitti. Ayrıntılı kayıt arayüzde: Alarmlar ve kayıtlar."
    return """<!DOCTYPE html><html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><meta name="supported-color-schemes" content="light"><title>%(title)s</title>
<style>
@media only screen and (max-width:620px){
 .wrap{padding:0!important}
 .card{border-radius:0!important;border-left:0!important;border-right:0!important}
 .pad{padding-left:16px!important;padding-right:16px!important}
 .tl{display:inline-block!important;width:50%%!important;box-sizing:border-box}
 .hd{font-size:18px!important}
}
</style></head>
<body style="margin:0;padding:0;background:%(bg)s;font-family:'Segoe UI',-apple-system,BlinkMacSystemFont,Roboto,Helvetica,Arial,sans-serif;color:%(ink)s;-webkit-text-size-adjust:100%%">
<div style="display:none;max-height:0;overflow:hidden">%(pre)s</div>
<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="background:%(bg)s"><tr><td class="wrap" align="center" style="padding:24px 12px">
<table class="card" role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="width:100%%;max-width:680px;background:%(card)s;border-radius:16px;overflow:hidden;border:1px solid %(line)s">
<tr><td class="pad" style="background:%(bbg)s;padding:20px 26px;color:%(bfg)s">
 <table role="presentation" cellpadding="0" cellspacing="0"><tr>
 <td style="vertical-align:middle;padding-right:14px"><div style="width:42px;height:42px;border-radius:12px;background:rgba(255,255,255,.18);text-align:center;line-height:42px;font-size:22px;color:%(bfg)s">%(icon)s</div></td>
 <td style="vertical-align:middle"><div style="font-size:11px;letter-spacing:.06em;text-transform:uppercase;opacity:.85">UPS İzleme · Veri merkezi</div>
 <div class="hd" style="font-size:21px;font-weight:700;line-height:1.25;margin-top:2px">%(head)s</div>
 <div style="font-size:13px;opacity:.9;margin-top:3px">%(sub)s</div></td></tr></table>
</td></tr>
<tr><td class="pad" style="padding:14px 21px 4px">%(tiles)s</td></tr>
%(body)s
<tr><td class="pad" style="padding:8px 26px 22px"><div style="font-size:12px;color:%(dim)s;line-height:1.5;border-top:1px solid %(line)s;padding-top:14px">%(note)s<br>
Gönderen: %(host)s bilgisayarındaki UPS izleme aracı · Ayarlar: arayüzde <b>Bildirimler</b>.</div></td></tr>
</table></td></tr></table></body></html>""" % {
        "title": _esc(head), "bg": C["bg"], "ink": C["ink"], "card": C["card"], "line": C["line"], "bbg": banner_bg,
        "bfg": banner_fg, "icon": icon, "head": _esc(head), "sub": _esc(sub), "tiles": tiles_html, "body": "".join(body),
        "dim": C["dim"], "note": _esc(note), "host": _esc(host), "pre": _esc(sub)}


def _section(title, inner):
    return ('<tr><td class="pad" style="padding:10px 26px 6px"><div style="font-size:13px;font-weight:700;color:%s;margin:6px 0 8px">%s</div>%s</td></tr>'
            % (C["ink"], _esc(title), inner))



NOTIFIER = Notifier()


def scenario_mails(cfg=None, names=None):
    """13.12.2026 jenerator senaryosunu bugunku tasarimla uretir: [(konu, duz_metin, html)] (gondermez)."""
    import senaryo
    base = dict(cfg or load())
    fixed = dict(base, email_enabled=True, on_alarm=True, on_clear=True, batch_seconds=60, update_minutes=10, settle_minutes=5)

    class N(Notifier):
        def __init__(self, **kw):
            Notifier.__init__(self, **kw)
            self.cfg_fn = lambda: fixed
    return [(s, t, h) for _, s, t, h in senaryo.replay(N, names=names)]


TEST_KINDS = {"start": 0, "end": 1}


def send_test(cfg=None, kind="start"):
    """Deneme e-postasi. kind: 'start' (kesinti basladi) / 'end' (normale dondu) senaryo e-postasi,
    'basic' kisa durum e-postasi."""
    cfg = cfg or load()
    try:
        if kind in TEST_KINDS:
            names = [d["name"] for d in NOTIFIER._devices() if d.get("type") == "ups"]
            mails = scenario_mails(cfg, names if len(names) >= 8 else None)
            subject, text, htm = mails[TEST_KINDS[kind]]
            subject = subject.replace(cfg.get("subject_prefix", "[UPS İzleme]"),
                                      cfg.get("subject_prefix", "[UPS İzleme]") + " [DENEME]", 1)
            note = "DENEME E-POSTASI · 13.12.2026 jeneratör kesintisi senaryosu"
            htm = htm.replace("UPS İzleme · Veri merkezi", note, 1)
            text = "*** %s ***\n\n%s" % (note, text)
        else:
            n = NOTIFIER
            tmp = n._new_inc(time.time())
            saved, n.inc = n.inc, tmp
            try:
                n._sample(time.time())
            finally:
                n.inc = saved
            subject, text, htm = compose("test", tmp, time.time(), cfg)
            text = "Bu bir deneme e-postasıdır. UPS izleme aracının e-posta ayarları çalışıyor.\n\n" + text
        send_mail(cfg, subject, text, html_body=htm)
        NOTIFIER.set_last(True, None, 0)
        log_line("DENEME GÖNDERİLDİ (%s) -> %s" % (kind, ", ".join(cfg.get("recipients") or [])))
        return {"ok": True}
    except Exception as e:
        err = explain(e)
        NOTIFIER.set_last(False, err, 0)
        log_line("DENEME HATASI  %s" % err)
        return {"ok": False, "error": err}
