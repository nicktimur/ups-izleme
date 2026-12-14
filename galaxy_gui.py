#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
galaxy_gui.py - Galaxy 7000 araci icin yerel arayuz.

Calistirinca bilgisayarda kucuk bir sunucu acar (sadece bu bilgisayardan erisilir)
ve tarayicida arayuzu gosterir. Mac, Windows ve Linux'ta ayni sekilde calisir.

  Mac:      sudo python3 galaxy_gui.py
  Windows:  (Yonetici olarak acilmis terminalde)  python galaxy_gui.py

Yonetici yetkisi sadece "PC'ye IP ver" ve "DHCP" islemleri icin gerekir; digerleri
yetkisiz de calisir.
"""

import collections
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import galaxy7000 as g  # noqa: E402
import fleet  # noqa: E402
import bildirim  # noqa: E402
import macbul  # noqa: E402

LOG_DIR = os.path.join(HERE, "kayitlar")
CHART_KEYS = ["batt_charge", "out_load_1", "out_load_2", "out_load_3"]
HISTORY_POINTS = 720            # 5 sn aralikla ~1 saat


# ============================================================================
#  Yardimcilar
# ============================================================================

def is_admin():
    try:
        if os.name == "nt":
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        return os.geteuid() == 0
    except Exception:
        return False


def run_cmd(cmd, timeout=15):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return 127, "Komut bulunamadi: %s" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "Komut zaman asimina ugradi."
    enc = "oem" if os.name == "nt" else "utf-8"
    out = (r.stdout + r.stderr).decode(enc, "replace")
    return r.returncode, out.strip()


def list_interfaces():
    kind = g.os_kind()
    items = []
    if kind == "mac":
        for x in g.mac_services():
            if not x["device"].startswith("en"):
                continue
            items.append({"name": x["service"], "device": x["device"], "ip": g.mac_current_ip(x["device"]),
                          "state": "" if x.get("enabled", True) else "devre disi",
                          "wifi": "wi-fi" in x["port"].lower()})
    elif kind == "windows":
        code, out = run_cmd(["netsh", "interface", "ipv4", "show", "interfaces"])
        if code != 0:
            return []
        for line in out.splitlines():
            m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(.+?)\s*$", line)
            if m and "loopback" not in m.group(5).lower():
                items.append({"name": m.group(5), "device": m.group(1), "ip": "",
                              "state": m.group(4), "wifi": "wi-fi" in m.group(5).lower()})
    else:
        code, out = run_cmd(["ip", "-br", "addr"])
        if code != 0:
            return []
        for line in out.splitlines():
            parts = line.split()
            if parts and parts[0] != "lo":
                ip = next((p.split("/")[0] for p in parts[2:] if "." in p), "")
                items.append({"name": parts[0], "device": parts[0], "ip": ip,
                              "state": parts[1] if len(parts) > 1 else "", "wifi": parts[0].startswith("wl")})
    return items


def list_serial_ports():
    try:
        from serial.tools import list_ports
    except ImportError:
        return None
    return [{"device": p.device, "desc": p.description or ""} for p in list_ports.comports()]


def valid_ip(s):
    try:
        ipaddress.IPv4Address(s)
        return True
    except Exception:
        return False


# ============================================================================
#  Arka plan isleri (seri konsol, DHCP)
# ============================================================================

class Job:
    def __init__(self, kind):
        self.id = uuid.uuid4().hex[:10]
        self.kind = kind
        self.text = ""
        self.done = False
        self.ok = None
        self.stop = threading.Event()
        self.lock = threading.Lock()

    def add(self, t):
        with self.lock:
            self.text += t
            if len(self.text) > 200000:
                self.text = self.text[-150000:]

    def line(self, t):
        self.add(t.rstrip("\n") + "\n")

    def view(self, since):
        with self.lock:
            return {"id": self.id, "kind": self.kind, "text": self.text[since:],
                    "len": len(self.text), "done": self.done, "ok": self.ok,
                    "result": getattr(self, "result", None) if self.done else None}


JOBS = {}
DHCP_JOB = {"job": None}
SERIAL_FACTORY = None
LISTEN_CMD = None                           # testler icin sahte tcpdump


def start_job(kind, fn):
    job = Job(kind)
    JOBS[job.id] = job

    def wrap():
        try:
            job.ok = bool(fn(job))
        except Exception as e:
            job.line("\nHATA: %s" % e)
            job.ok = False
        finally:
            job.done = True
    threading.Thread(target=wrap, daemon=True).start()
    return job


def serial_job(port, action, ip=None, mask=None, gw=None, restart=False):
    def fn(job):
        if SERIAL_FACTORY:                      # testler icin sahte seri port
            ser = SERIAL_FACTORY(port)
        else:
            try:
                import serial
            except ImportError:
                raise RuntimeError("pyserial kurulu degil. Terminalde:  pip install pyserial")
            ser = serial.Serial(port, 9600, bytesize=8, parity="N", stopbits=1,
                                xonxoff=False, rtscts=False, timeout=0.1)
        try:
            s = g.ConsoleSession(ser, echo=job.add)
            job.line(">>> %s acildi (9600-8N1). Menuye giriliyor..." % port)
            if not s.open_menu():
                raise RuntimeError("Menu acilamadi. Kablo, port ve kartin Settings portunu kontrol edin.")
            job.line("\n>>> Mevcut ag ayarlari okunuyor")
            s.read_network()
            if action == "factory":
                job.line("\n>>> Fabrika ayarlarina donus istegi gonderiliyor")
                s.factory_defaults()
                job.line("\n>>> Istek gonderildi.")
            elif action == "set":
                job.line("\n>>> Statik IP yaziliyor: %s / %s / gw %s" % (ip, mask, gw))
                s.modify_network(ip, mask, gw)
                job.line("\n>>> Ayarlar kaydedildi.")
                if restart:
                    job.line(">>> Ag karti yeniden baslatiliyor (UPS etkilenmez)")
                    s.restart()
                    job.line("\n>>> Kart ~1 dakika icinde %s adresiyle acilacak." % ip)
                else:
                    job.line(">>> Yeni ayar kart yeniden baslatilinca gecerli olur.")
            job.line("\n>>> Tamamlandi.")
            return True
        finally:
            ser.close()
    return start_job("serial", fn)


# ============================================================================
#  Canli izleme
# ============================================================================

class Monitor:
    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.stop = threading.Event()
        self.reset()

    def reset(self):
        self.cfg = None
        self.rows = []
        self.ok = False
        self.error = None
        self.time = None
        self.history = {k: collections.deque(maxlen=HISTORY_POINTS) for k in CHART_KEYS}
        self.events = collections.deque(maxlen=300)
        self.alarm_state = {}
        self.csv_path = None
        self.polls = 0
        self.unsupported = 0
        self.profile = None
        self.kpi = []
        self.alarms = []
        self.alarm_time = None

    def event(self, level, text):
        self.events.appendleft({"time": datetime.now().strftime("%H:%M:%S"), "level": level, "text": text})

    def start(self, cfg):
        self.stop_monitor()
        with self.lock:
            self.reset()
            self.cfg = cfg
            self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def stop_monitor(self):
        if self.thread and self.thread.is_alive():
            self.stop.set()
            self.thread.join(timeout=5)
        self.thread = None

    def loop(self):
        cfg = self.cfg
        client = g.SnmpClient(cfg["host"], cfg["community"], cfg["version"], cfg.get("port", 161), 2.0, 1)
        prof = None
        while prof is None and not self.stop.is_set():
            try:
                path, sys_oid, descr, why = g.detect_profile(client)
                prof = g.load_profile(path)
                with self.lock:
                    self.profile = {"name": prof.get("name", ""), "why": why, "vendor": g.vendor_of(sys_oid)}
                    self.kpi = prof.get("kpi", [])
                self.event("info", "Profil: %s (%s)" % (prof.get("name", ""), why))
            except g.SnmpError as e:
                with self.lock:
                    self.ok, self.error = False, str(e)
                self.stop.wait(3)
        if prof is None:
            client.close()
            return
        unsupported = set()
        csv_f = None
        csv_keys = None
        self.event("info", "İzleme başladı: %s (community %s, v%s)" % (cfg["host"], cfg["community"], cfg["version"]))
        was_ok = None
        try:
            while not self.stop.is_set():
                t0 = time.time()
                if self.polls and self.polls % fleet.RECHECK_EVERY == 0:
                    unsupported.clear()             # kart yeniden baslarken "yok" dediyse tekrar sor
                try:
                    rows = g.poll(client, prof, unsupported)
                    err = None
                except g.SnmpError as e:
                    rows, err = None, str(e)
                    unsupported.clear()
                with self.lock:
                    self.polls += 1
                    self.unsupported = len(unsupported)
                    if err:
                        self.ok, self.error = False, err
                        if was_ok is not False:
                            self.event("alarm", "İLETİŞİM YOK: %s" % err)
                        was_ok = False
                    else:
                        if was_ok is False:
                            self.event("ok", "İletişim geri geldi")
                        was_ok = True
                        if not rows:
                            self.event("alarm", "Kart cevap veriyor ama profildeki OID'lerin hiçbiri yok. "
                                                "'Ham veri' sekmesinden dalı okuyun.")
                        self.ok, self.error, self.rows = True, None, rows
                        self.time = datetime.now().strftime("%H:%M:%S")
                        now = int(time.time() * 1000)
                        for r in rows:
                            if r["key"] in self.history and isinstance(r["value"], (int, float)):
                                self.history[r["key"]].append((now, r["value"]))
                            prev = self.alarm_state.get(r["key"])
                            if prev is not None and prev != r["alarm"]:
                                if r["alarm"]:
                                    self.event("alarm", "%s: %s" % (r["label"], r["text"]))
                                else:
                                    self.event("ok", "%s normale döndü: %s" % (r["label"], r["text"]))
                            elif prev is None and r["alarm"]:
                                self.event("alarm", "%s: %s" % (r["label"], r["text"]))
                            self.alarm_state[r["key"]] = r["alarm"]
                if rows is not None and (self.polls == 1 or self.polls % 3 == 0):
                    try:
                        al = g.read_alarms(client)
                    except g.SnmpError:
                        al = None
                    if al is not None:
                        al = getattr(fleet, "drop_ignored", lambda x: x)(al)
                        with self.lock:
                            old = {a["name"] for a in self.alarms}
                            new = {a["name"] for a in al}
                            for a in al:
                                if a["name"] not in old:
                                    self.event("alarm", "UPS alarmı: %s%s" % (a["name"], " (%s'dir)" % a["since"] if a["since"] else ""))
                            for n in old - new:
                                self.event("ok", "UPS alarmı kalktı: %s" % n)
                            self.alarms = al
                            self.alarm_time = datetime.now().strftime("%H:%M:%S")
                if cfg.get("csv") and rows:
                    if csv_f is None:
                        os.makedirs(LOG_DIR, exist_ok=True)
                        path = os.path.join(LOG_DIR, "ups_%s_%s.csv" % (
                            cfg["host"].replace(".", "-"), datetime.now().strftime("%Y%m%d_%H%M%S")))
                        csv_f = open(path, "w", encoding="utf-8", newline="")
                        csv_keys = [r["key"] for r in rows if isinstance(r["value"], (int, float))]
                        csv_f.write("zaman;" + ";".join(csv_keys) + "\n")
                        with self.lock:
                            self.csv_path = path
                        self.event("info", "CSV kaydı: %s" % path)
                    d = {r["key"]: r["value"] for r in rows}
                    csv_f.write(datetime.now().isoformat(timespec="seconds") + ";" +
                                ";".join("" if d.get(k) is None else str(d.get(k)) for k in csv_keys) + "\n")
                    csv_f.flush()
                self.stop.wait(max(0.5, cfg["interval"] - (time.time() - t0)))
        finally:
            client.close()
            if csv_f:
                csv_f.close()
            self.event("info", "İzleme durdu")

    def snapshot(self):
        with self.lock:
            return {
                "running": bool(self.thread and self.thread.is_alive()),
                "cfg": self.cfg, "ok": self.ok, "error": self.error, "time": self.time,
                "rows": self.rows, "events": list(self.events)[:100],
                "history": {k: list(v) for k, v in self.history.items()},
                "csv": os.path.basename(self.csv_path) if self.csv_path else None,
                "polls": self.polls, "unsupported": self.unsupported,
                "profile": self.profile, "kpi": self.kpi,
                "alarms": self.alarms, "alarm_time": self.alarm_time,
            }


MON = Monitor()


# ============================================================================
#  API
# ============================================================================

def api_sysinfo(_):
    prof = g.load_profile(g.DEFAULT_PROFILE)
    return {"os": g.os_kind(), "admin": is_admin(), "python": sys.version.split()[0],
            "pyserial": list_serial_ports() is not None, "serial_ports": list_serial_ports() or [],
            "interfaces": list_interfaces(), "kpi": prof.get("kpi", []),
            "dhcp_running": bool(DHCP_JOB["job"] and not DHCP_JOB["job"].done),
            "dhcp_job": DHCP_JOB["job"].id if DHCP_JOB["job"] and not DHCP_JOB["job"].done else None}


def api_pcip(b):
    if b.get("revert"):
        kind = g.os_kind()
        name = b.get("iface") or ""
        if kind == "windows":
            cmd = ["netsh", "interface", "ipv4", "set", "address", "name=%s" % (name or "Ethernet"), "source=dhcp"]
        elif kind == "mac":
            cmd = ["networksetup", "-setdhcp", g.resolve_mac_service(name or None)]
        else:
            return {"ok": False, "output": "Linux'ta geri almak icin: sudo ip addr del <ip>/<prefix> dev %s" % name}
    else:
        if not (valid_ip(b.get("ip", "")) and valid_ip(b.get("mask", ""))):
            return {"ok": False, "output": "IP veya maske gecersiz."}
        cmd, _, _ = g.pc_ip_commands(g.os_kind(), b["ip"], b["mask"], b.get("iface") or None)
    if not is_admin():
        return {"ok": False, "output": "Bu islem yonetici yetkisi ister. Arayuzu yonetici olarak (Mac: sudo) "
                                       "yeniden baslatin ya da su komutu kendiniz calistirin:\n  " + " ".join(cmd)}
    code, out = run_cmd(cmd)
    text = "$ " + " ".join('"%s"' % x if " " in x else x for x in cmd) + "\n" + (out or ("Komut tamam." if code == 0 else "Başarısız."))
    ok = code == 0
    if ok and g.os_kind() == "mac":
        dev = g.mac_device_of(cmd[2])
        time.sleep(2)
        got = g.mac_current_ip(dev) if dev else ""
        want = b.get("ip") if not b.get("revert") else None
        if want:
            if got == want:
                text += "\n✔ Doğrulandı: %s arayüzünün IP'si %s" % (dev, got)
            else:
                ok = False
                text += ("\n✖ %s arayüzünde IP %s görünüyor, beklenen %s. Listeden doğru arayüzü "
                         "seçtiğinizden emin olun." % (dev or "?", got or "-", want))
        else:
            text += "\n%s arayüzünün şu anki IP'si: %s" % (dev or "?", got or "-")
    return {"ok": ok, "output": text}


def api_find(b):
    hosts = []
    for ip in re.split(r"[\s,;]+", b.get("ips", "").strip()):
        if ip:
            if not valid_ip(ip):
                return {"ok": False, "error": "Gecersiz IP: %s" % ip}
            hosts.append(ip)
    if b.get("subnet"):
        try:
            net = ipaddress.ip_network(b["subnet"].strip(), strict=False)
        except ValueError:
            return {"ok": False, "error": "Gecersiz subnet: %s" % b["subnet"]}
        if net.num_addresses > 4096:
            return {"ok": False, "error": "Subnet cok buyuk (en fazla /20)."}
        hosts += [str(h) for h in net.hosts()]
    if not hosts:
        hosts = list(g.DEFAULT_CANDIDATES)
    comms = [c for c in re.split(r"[\s,;]+", b.get("communities", "public")) if c] or ["public"]
    port = int(b.get("port", 161))
    found = {}
    for comm in comms:
        for ver in ("1", "2c"):
            for ip, descr in g.snmp_sweep(hosts, comm, ver, port=port).items():
                found.setdefault(ip, {"ip": ip, "community": comm, "version": ver, "descr": descr})
        if found:
            break
    for f in found.values():
        f["vendor"] = g.identify(f["ip"], f["community"], f["version"], port)
    return {"ok": True, "tried": len(hosts), "found": sorted(found.values(), key=lambda x: socket.inet_aton(x["ip"]))}


def api_dhcp_start(b):
    if DHCP_JOB["job"] and not DHCP_JOB["job"].done:
        return {"ok": False, "error": "DHCP zaten calisiyor.", "job": DHCP_JOB["job"].id}
    only = None
    if b.get("only_macs"):
        only = [m for m, _ in macbul.parse_macs(b["only_macs"])]
        if not only:
            return {"ok": False, "error": "MAC listesinde geçerli adres yok."}
    if not b.get("server_ip") and valid_ip(b.get("offer_ip", "")) and valid_ip(b.get("mask", "")):
        net = ipaddress.ip_interface("%s/%s" % (b["offer_ip"], b["mask"])).network
        mine = [x for x in g.own_ips(b.get("iface") or "") if ipaddress.ip_address(x) in net] if b.get("iface") else []
        if not mine:
            return {"ok": False, "error": "Bilgisayarın %s ağında IP'si yok. Önce Bilgisayar ve ağ ayarı bölümünden bu ağdan bir IP verin." % net}
        b["server_ip"] = mine[0]
    for k in ("server_ip", "offer_ip", "mask"):
        if not valid_ip(b.get(k, "")):
            return {"ok": False, "error": "Gecersiz deger: %s" % k}
    if not is_admin():
        return {"ok": False, "error": "DHCP icin yonetici yetkisi gerekli (port 67). Arayuzu yonetici olarak baslatin."}

    def fn(job):
        return g.run_dhcp(b["server_ip"], b["offer_ip"], b["mask"], b.get("iface") or None,
                          log=job.line, stop=job.stop, port=int(b.get("port", 67)), only_macs=only)
    job = start_job("dhcp", fn)
    DHCP_JOB["job"] = job
    return {"ok": True, "job": job.id}


def api_dhcp_stop(_):
    j = DHCP_JOB["job"]
    if j:
        j.stop.set()
    return {"ok": True}


def api_serial(b):
    port = b.get("port", "").strip()
    if not port:
        return {"ok": False, "error": "Seri port secin."}
    action = b.get("action", "read")
    if action == "set":
        for k in ("ip", "mask", "gw"):
            if not valid_ip(b.get(k, "")):
                return {"ok": False, "error": "Gecersiz deger: %s" % k}
    job = serial_job(port, action, b.get("ip"), b.get("mask"), b.get("gw"), bool(b.get("restart")))
    return {"ok": True, "job": job.id}


def api_monitor_start(b):
    if not valid_ip(b.get("host", "")):
        return {"ok": False, "error": "Gecersiz IP."}
    cfg = {"host": b["host"], "community": b.get("community") or "public",
           "version": "2c" if b.get("version") == "2c" else "1",
           "interval": max(1.0, float(b.get("interval", 5))), "csv": bool(b.get("csv")),
           "port": int(b.get("port", 161))}
    MON.start(cfg)
    return {"ok": True}


def api_monitor_stop(_):
    MON.stop_monitor()
    return {"ok": True}


LISTEN = {"job": None, "watcher": None}


def api_listen_start(b):
    j = LISTEN["job"]
    if j and not j.done:
        return {"ok": True, "job": j.id}
    dev = (b.get("device") or "").strip()
    if not re.match(r"^[A-Za-z0-9_.-]+$", dev):
        return {"ok": False, "error": "Arayüz seçin (Mac'te en7 gibi)."}
    if g.os_kind() != "windows" and not is_admin():
        return {"ok": False, "error": "Dinleme için yönetici yetkisi gerekli. Arayüzü sudo ile başlatın."}
    seconds = max(10, min(600, int(b.get("seconds", 120))))
    LISTEN["watcher"] = None

    def fn(job):
        def upd(w):
            LISTEN["watcher"] = w
        w = g.listen_link(dev, seconds, log=job.line, stop=job.stop, on_update=upd,
                          cmd=LISTEN_CMD(dev) if LISTEN_CMD else None)
        LISTEN["watcher"] = w
        job.line("Dinleme bitti.")
        return True
    job = start_job("listen", fn)
    LISTEN["job"] = job
    return {"ok": True, "job": job.id}


def api_listen_stop(_):
    if LISTEN["job"]:
        LISTEN["job"].stop.set()
    return {"ok": True}


def api_listen_get(_):
    w = LISTEN["watcher"]
    j = LISTEN["job"]
    return {"running": bool(j and not j.done), "job": j.id if j else None,
            "devices": g.summarize_devices(w) if w else []}


def api_connect(b):
    """Bilgisayari kartin agina al ve SNMP ile bul. Kartin ayarlarina dokunmaz."""
    for k in ("card_ip", "pc_ip", "mask"):
        if not valid_ip(b.get(k, "")):
            return {"ok": False, "error": "Gecersiz deger: %s" % k}
    steps = []
    dev = b.get("device") or ""
    if not b.get("skip_pcip") and dev and g.os_kind() != "windows":
        net = ipaddress.ip_interface("%s/%s" % (b["card_ip"], b["mask"])).network
        mine = [ip for ip in g.own_ips(dev) if ipaddress.ip_address(ip) in net]
        if mine:
            steps.append("Bilgisayar zaten kartın ağında (%s), IP değiştirilmedi." % mine[0])
            b = dict(b, skip_pcip=True)
    if not b.get("skip_pcip"):
        r = api_pcip({"ip": b["pc_ip"], "mask": b["mask"], "iface": b.get("iface")})
        steps.append(r.get("output", ""))
        if not r.get("ok"):
            return {"ok": False, "error": "Bilgisayara IP verilemedi.", "log": "\n".join(steps)}
        time.sleep(2)
    comms = [c for c in re.split(r"[\s,;]+", b.get("communities", "public private")) if c] or ["public"]
    port = int(b.get("port", 161))
    for comm in comms:
        for ver in ("1", "2c"):
            hit = g.snmp_sweep([b["card_ip"]], comm, ver, port=port)
            if hit:
                vendor = g.identify(b["card_ip"], comm, ver, port)
                return {"ok": True, "found": {"ip": b["card_ip"], "community": comm, "version": ver,
                                              "descr": hit[b["card_ip"]], "vendor": vendor},
                        "log": "\n".join(steps)}
    return {"ok": False, "snmp": False, "log": "\n".join(steps),
            "error": "Bilgisayar kartın ağına alındı ama kart SNMP'ye cevap vermedi. Kartın web arayüzünü "
                     "açıp SNMP'nin açık olduğunu ve community adını kontrol edin."}


def api_walk(b):
    if not valid_ip(b.get("host", "")):
        return {"ok": False, "error": "Gecersiz IP."}
    oid = (b.get("oid") or "1.3.6.1.4.1.705.1").strip().strip(".")
    if not re.match(r"^\d+(\.\d+)+$", oid):
        return {"ok": False, "error": "Gecersiz OID."}
    c = g.SnmpClient(b["host"], b.get("community") or "public",
                     "2c" if b.get("version") == "2c" else "1", int(b.get("port", 161)), 2.0, 1)
    try:
        rows = c.walk(oid, int(b.get("max", 5000)))
    except g.SnmpError as e:
        return {"ok": False, "error": str(e)}
    finally:
        c.close()
    names = {}
    for pf in g.list_profiles():
        for m in g.load_profile(pf["path"])["expanded"]:
            names.setdefault(m["oid"], m["label"])
    return {"ok": True, "rows": [{"oid": o, "value": str(v), "label": names.get(o, "")} for o, v in rows]}


# ---------------------------------------------------------------------------
#  Tum cihazlar (liste, tarama, coklu izleme)
# ---------------------------------------------------------------------------

def api_devices_get(_):
    try:
        devs = fleet.load_devices()
        err = None
    except Exception as e:
        devs, err = [], "cihazlar.json okunamadı: %s" % e
    return {"ok": err is None, "error": err, "devices": devs, "file": fleet.DEVICES_FILE,
            "type_names": fleet.TYPE_NAMES}


def api_devices_save(b):
    try:
        devs = fleet.save_devices(b.get("devices") or [])
    except (ValueError, TypeError) as e:
        return {"ok": False, "error": str(e)}
    restarted = False
    if fleet.FLEET.running():
        fleet.FLEET.start(fleet.FLEET.interval, devs)
        restarted = True
    return {"ok": True, "devices": devs, "restarted": restarted}


def api_scan(b):
    subnet = (b.get("subnet") or "").strip() or None
    ips = [x for x in re.split(r"[\s,;]+", b.get("ips", "").strip()) if x]
    for ip in ips:
        if not valid_ip(ip):
            return {"ok": False, "error": "Geçersiz IP: %s" % ip}
    if subnet:
        try:
            ipaddress.ip_network(subnet, strict=False)
        except ValueError:
            return {"ok": False, "error": "Geçersiz alt ağ: %s" % subnet}
    comms = [c for c in re.split(r"[\s,;]+", b.get("communities", "public")) if c] or ["public"]
    snmp_port = int(b.get("snmp_port", 161))
    bacnet_port = int(b.get("bacnet_port", 47808))

    def fn(job):
        job.result = fleet.scan(subnet, ips, comms, bool(b.get("snmp", True)), bool(b.get("bacnet", True)),
                                snmp_port, bacnet_port, log=job.line, mb=bool(b.get("modbus", False)), modbus_port=int(b.get("modbus_port", 502)), unit=int(b.get("unit", 1)))
        return True
    return {"ok": True, "job": start_job("scan", fn).id}


def api_probe(b):
    """Bir IP'yi yoklar. Istenirse once bilgisayari o aga alir ve kart acilana kadar bekler.
    Unity kartlari (CRAH, Vertiv UPS) DHCP bulamazsa ~1 dk sonra 169.254.24.7'ye gecer."""
    ip = (b.get("ip") or "").strip()
    if not valid_ip(ip):
        return {"ok": False, "error": "Geçersiz IP."}
    wait = max(0, min(240, int(b.get("wait", 0))))
    comms = [c for c in re.split(r"[\s,;]+", b.get("communities", "public")) if c] or ["public"]

    def fn(job):
        if b.get("pc_ip"):
            if not (valid_ip(b["pc_ip"]) and valid_ip(b.get("mask", ""))):
                job.line("Bilgisayar IP'si veya maske geçersiz.")
                return False
            net = ipaddress.ip_interface("%s/%s" % (ip, b["mask"])).network
            dev = b.get("device") or ""
            mine = [x for x in (g.own_ips(dev) if dev and g.os_kind() != "windows" else []) if ipaddress.ip_address(x) in net]
            if mine:
                job.line("Bilgisayar zaten bu ağda (%s), IP değiştirilmedi." % mine[0])
            else:
                job.line("Bilgisayara %s / %s veriliyor..." % (b["pc_ip"], b["mask"]))
                r = api_pcip({"ip": b["pc_ip"], "mask": b["mask"], "iface": b.get("iface")})
                job.line(r.get("output", ""))
                if not r.get("ok"):
                    return False
                time.sleep(2)
        end = time.time() + wait
        n = 0
        while True:
            n += 1
            job.line("%s yoklanıyor (deneme %d)..." % (ip, n))
            r = fleet.probe(ip, comms, int(b.get("snmp_port", 161)), int(b.get("bacnet_port", 47808)))
            if r["alive"] or time.time() >= end or job.stop.is_set():
                break
            job.line("  cevap yok, 10 sn sonra tekrar (kart açılıyor olabilir).")
            job.stop.wait(10)
        job.line(fleet.probe_text(r))
        job.result = r
        if r["alive"]:
            job.line("\n✔ Cihaz cevap veriyor.")
            if r["https"] or r["http"]:
                job.line("Web arayüzü: %s://%s/  (Unity: Liebert / Liebert)" % ("https" if r["https"] else "http", ip))
        else:
            job.line("\n✖ Bu IP'de hiçbir şey cevap vermedi.")
            if ip == "169.254.24.7":
                job.line("Olası nedenler:\n"
                         "  1. Unity kapalı: iCOM'da BMS Setup → IntelliSlot Card Settings → Monitoring Protocol 'Embedded' mi?\n"
                         "  2. Kart zaten başka bir IP'de (eskiden verilmiş statik IP ya da DHCP): Kartı bul → Dinleme ile\n"
                         "     kartın kendi gönderdiği paketlerden IP'sini bulun. iCOM'da IS-Unity Setup → Support → Active Networking\n"
                         "     ekranı da mevcut IP'yi gösterir.\n"
                         "  3. Kablo yanlış portta: iCOM kartındaki P74 olmalı, teamwork (U2U) portu değil. Link ışığı yanıyor mu?\n"
                         "  4. Kart yeni açıldıysa 1-3 dakika bekleyip tekrar deneyin.")
        return r["alive"]
    return {"ok": True, "job": start_job("probe", fn).id}


MAC_FILE = os.path.join(HERE, "mac_listesi.txt")


def api_macs_get(q=None):
    try:
        with open(MAC_FILE, encoding="utf-8") as f:
            return {"ok": True, "text": f.read()}
    except OSError:
        return {"ok": True, "text": ""}


def api_macfind(b):
    """MAC adresi bilinen cihazlari agda bulur (salt okunur). Liste mac_listesi.txt'ye kaydedilir."""
    text = b.get("macs", "")
    wanted = macbul.parse_macs(text)
    if not wanted:
        return {"ok": False, "error": "Geçerli MAC adresi yok. Her satıra bir MAC yazın (yanına ad yazabilirsiniz)."}
    try:
        with open(MAC_FILE, "w", encoding="utf-8") as f:
            f.write(text.strip() + "\n")
    except OSError:
        pass
    subnets = [x for x in re.split(r"[\s,;]+", b.get("subnets", "")) if x]
    try:
        for x in subnets:
            ipaddress.ip_network(x, strict=False)
    except ValueError:
        return {"ok": False, "error": "Alt ağ biçimi hatalı (ör. 10.50.12.0/22)."}
    dev = (b.get("device") or "").strip() or None
    listen = max(0, min(300, int(b.get("listen", 0) or 0)))

    def fn(job):
        res = macbul.find_macs(wanted, subnets, dev, listen, log=job.line)
        job.line("")
        job.line(macbul.report_text(res))
        job.result = res
        return any(r["ips"] for r in res["rows"])
    return {"ok": True, "job": start_job("macfind", fn).id}


def api_job_stop(b):
    j = JOBS.get(b.get("id", ""))
    if j:
        j.stop.set()
    return {"ok": bool(j)}


def api_fleet_start(b):
    try:
        n = fleet.FLEET.start(float(b.get("interval", 10)))
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if not n:
        return {"ok": False, "error": "Listede izlenecek cihaz yok. Önce tarayıp ekleyin veya elle ekleyin."}
    return {"ok": True, "count": n}


def api_fleet_rediscover(b):
    ok = fleet.FLEET.rediscover(str(b.get("id", "")))
    return {"ok": ok, "error": None if ok else "Cihaz izlenmiyor. Önce izlemeyi başlatın."}


def api_ignore_get(_):
    return {"ok": True, "items": fleet.read_ignored(), "file": fleet.IGNORE_FILE}


def api_ignore_save(b):
    items = b.get("items")
    if items is None:
        items = str(b.get("text", "")).splitlines()
    if b.get("add"):
        items = fleet.read_ignored() + [str(b["add"]).strip()]
    seen, out = set(), []
    for x in items:
        k = str(x).strip()
        if k and k.casefold() not in seen:
            seen.add(k.casefold())
            out.append(k)
    return {"ok": True, "items": fleet.save_ignored(out), "file": fleet.IGNORE_FILE}


def api_events_reset(_):
    return fleet.FLEET.reset_events()


def api_archives(_):
    return {"ok": True, "archives": fleet.list_archives(), "current": fleet.EVENTS_FILE}


SOUND_EXT = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".m4a": "audio/mp4"}


def alarm_sound_path():
    for ext in SOUND_EXT:
        p = os.path.join(HERE, "alarm_sesi" + ext)
        if os.path.exists(p):
            return p
    return None


def api_sound_info(_):
    p = alarm_sound_path()
    return {"ok": True, "file": os.path.basename(p) if p else None, "size": os.path.getsize(p) if p else 0,
            "folder": HERE}


def api_sound_upload(b):
    import base64
    name = str(b.get("name", ""))
    ext = os.path.splitext(name)[1].lower()
    if ext not in SOUND_EXT:
        return {"ok": False, "error": "Sadece MP3, WAV, OGG veya M4A dosyası seçin."}
    try:
        data = base64.b64decode(b.get("data", ""), validate=True)
    except Exception:
        return {"ok": False, "error": "Dosya okunamadı."}
    if not data or len(data) > 15 * 1024 * 1024:
        return {"ok": False, "error": "Dosya boş ya da 15 MB'tan büyük."}
    for e in SOUND_EXT:
        old = os.path.join(HERE, "alarm_sesi" + e)
        if os.path.exists(old):
            os.remove(old)
    with open(os.path.join(HERE, "alarm_sesi" + ext), "wb") as f:
        f.write(data)
    return api_sound_info(None)


def api_thresh_get(_):
    return {"ok": True, "cfg": fleet.load_thresholds(), "defaults": fleet.THRESH_DEFAULTS,
            "file": os.path.basename(fleet.THRESH_FILE)}


def api_thresh_save(b):
    try:
        cfg = fleet.save_thresholds(b.get("cfg") or {})
    except (ValueError, OSError) as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "cfg": cfg}


def api_notify_get(_):
    return {"ok": True, "cfg": bildirim.public(), "status": bildirim.NOTIFIER.status()}


def api_notify_save(b):
    try:
        cfg = bildirim.save(b.get("cfg") or {})
    except (ValueError, OSError) as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "cfg": bildirim.public(cfg)}


def api_notify_test(b):
    if b.get("cfg"):
        try:
            bildirim.save(b["cfg"])
        except (ValueError, OSError) as e:
            return {"ok": False, "error": str(e)}
    kind = b.get("kind") if b.get("kind") in ("start", "end", "basic") else "start"
    return bildirim.send_test(kind=kind)


def api_fleet_stop(_):
    fleet.FLEET.stop()
    return {"ok": True}


GET_ROUTES = {"/api/sound/info": api_sound_info, "/api/thresholds": api_thresh_get, "/api/notify": api_notify_get, "/api/ignore": api_ignore_get, "/api/events/archives": api_archives, "/api/sysinfo": api_sysinfo, "/api/macs": api_macs_get, "/api/listen": api_listen_get, "/api/devices": api_devices_get}
POST_ROUTES = {"/api/sound": api_sound_upload, "/api/pcip": api_pcip, "/api/find": api_find, "/api/dhcp/start": api_dhcp_start,
               "/api/dhcp/stop": api_dhcp_stop, "/api/serial": api_serial,
               "/api/monitor/start": api_monitor_start, "/api/monitor/stop": api_monitor_stop,
               "/api/walk": api_walk, "/api/listen/start": api_listen_start,
               "/api/listen/stop": api_listen_stop, "/api/connect": api_connect,
               "/api/devices": api_devices_save, "/api/scan": api_scan, "/api/probe": api_probe, "/api/macfind": api_macfind, "/api/job/stop": api_job_stop,
               "/api/fleet/start": api_fleet_start, "/api/fleet/rediscover": api_fleet_rediscover, "/api/fleet/stop": api_fleet_stop,
               "/api/ignore": api_ignore_save, "/api/thresholds": api_thresh_save, "/api/notify": api_notify_save, "/api/notify/test": api_notify_test, "/api/events/reset": api_events_reset}


class Handler(BaseHTTPRequestHandler):
    server_version = "GalaxyGUI"

    def log_message(self, *a):
        pass

    def _send(self, code, ctype, body, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path in ("/", "/index.html"):
            return self._send(200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
        if path == "/alarm-sesi":
            p = alarm_sound_path()
            if not p:
                return self._send(404, "text/plain", b"yok")
            with open(p, "rb") as fh:
                return self._send(200, SOUND_EXT[os.path.splitext(p)[1].lower()], fh.read())
        if path == "/favicon.ico":
            return self._send(204, "image/x-icon", b"")
        if path in GET_ROUTES:
            return self._json(GET_ROUTES[path]({}))
        if path == "/api/monitor":
            return self._json(MON.snapshot())
        if path == "/api/fleet":
            return self._json(fleet.FLEET.snapshot())
        if path.startswith("/api/fleet/"):
            d = fleet.FLEET.detail(path.rsplit("/", 1)[-1])
            return self._json(d if d else {"error": "yok"}, 200 if d else 404)
        if path.startswith("/api/job/"):
            job = JOBS.get(path.rsplit("/", 1)[-1])
            since = int((re.search(r"since=(\d+)", query) or [0, 0])[1])
            return self._json(job.view(since) if job else {"error": "yok"}, 200 if job else 404)
        if path == "/api/events/archive":
            name = (re.search(r"name=([A-Za-z0-9_.]+)", query) or [None, None])[1]
            ap = fleet.archive_path(name)
            if not ap:
                return self._json({"ok": False, "error": "Arşiv dosyası yok"}, 404)
            if "download=1" in query:
                with open(ap, "rb") as fh:
                    return self._send(200, "text/csv; charset=utf-8", fh.read(),
                                      {"Content-Disposition": 'attachment; filename="%s"' % name})
            return self._json({"ok": True, "name": name, "events": fleet.read_event_file(ap)})
        if path == "/api/notify/preview":
            kind = "end" if "kind=end" in query else "start"
            mails = bildirim.scenario_mails(names=[d["name"] for d in bildirim.NOTIFIER._devices() if d.get("type") == "ups"] or None)
            htm = mails[1 if kind == "end" else 0][2]
            return self._send(200, "text/html; charset=utf-8", htm.encode("utf-8"))
        if path == "/api/events.csv":
            f = fleet.EVENTS_FILE
            if os.path.exists(f):
                with open(f, "rb") as fh:
                    data = fh.read()
                return self._send(200, "text/csv; charset=utf-8", data,
                                  {"Content-Disposition": 'attachment; filename="alarm_gecmisi.csv"'})
            return self._send(404, "text/plain; charset=utf-8", "Henüz alarm kaydı yok.".encode("utf-8"))
        if path == "/api/csv":
            snap = MON.snapshot()
            if MON.csv_path and os.path.exists(MON.csv_path):
                with open(MON.csv_path, "rb") as f:
                    data = f.read()
                return self._send(200, "text/csv; charset=utf-8", data,
                                  {"Content-Disposition": 'attachment; filename="%s"' % snap["csv"]})
            return self._send(404, "text/plain", b"CSV yok")
        self._send(404, "text/plain", b"not found")

    def do_POST(self):
        # Baska sitelerin bu yerel sunucuya istek atmasini engeller (ozel baslik CORS on kontrolu ister)
        if self.headers.get("X-Galaxy") != "1":
            return self._send(403, "text/plain", b"forbidden")
        fn = POST_ROUTES.get(self.path)
        if not fn:
            return self._send(404, "text/plain", b"not found")
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json({"ok": False, "error": "Gecersiz istek"}, 400)
        try:
            self._json(fn(body))
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 500)


# ============================================================================
#  Sayfa
# ============================================================================

PAGE = r"""<!DOCTYPE html>
<html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Veri Merkezi Cihaz Aracı · UPS · CRAH · Chiller</title>
<style>
:root{color-scheme:dark;
--bg:#0b0d11;--bg2:#0f1217;--panel:#151920;--panel2:#1b2029;--line:#262c37;--line2:#323a47;--txt:#eef1f5;--dim:#8f99a8;--dim2:#667080;
--acc:#338ced;--acc2:#132539;--ok:#0aac23;--okbg:#0c2414;--bad:#eb4b4c;--badbg:#2c1416;--warn:#fbb315;--warnbg:#2b2310;--ser:#f18a59;--serbg:#2d1a10;
--s1:#338ced;--s2:#e76624;--s3:#00a888;--grid:#262c37;--shadow:0 1px 0 rgba(255,255,255,.03) inset,0 8px 24px rgba(0,0,0,.35);
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;--side:248px;--rail:68px}
:root[data-theme="light"]{color-scheme:light;
--bg:#f3f5f8;--bg2:#eef1f5;--panel:#ffffff;--panel2:#f7f9fb;--line:#e3e7ed;--line2:#d3d9e1;--txt:#18202a;--dim:#5f6b7a;--dim2:#8a95a3;
--acc:#257de0;--acc2:#e6f0fc;--ok:#0a8f1f;--okbg:#e6f4ea;--bad:#d33a3b;--badbg:#fdecec;--warn:#a86b00;--warnbg:#fff4d6;--ser:#c7561f;--serbg:#fdeee5;
--s1:#257de0;--s2:#f47230;--s3:#00b894;--grid:#e7e7e7;--shadow:0 1px 2px rgba(16,24,40,.05),0 4px 14px rgba(16,24,40,.05)}
*{box-sizing:border-box}html,body{margin:0;height:100%}
body{background:var(--bg);color:var(--txt);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
a{color:var(--acc)}code{font-family:var(--mono);font-size:12px;background:var(--bg2);padding:1px 5px;border-radius:4px}
::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-thumb{background:var(--line2);border-radius:10px;border:2px solid var(--bg)}

/* ---------- Kabuk: sol menu + ust cubuk ---------- */
.app{display:flex;min-height:100vh}
.side{position:fixed;inset:0 auto 0 0;width:var(--rail);background:var(--bg2);border-right:1px solid var(--line);display:flex;flex-direction:column;z-index:40;transition:width .22s ease;overflow:hidden}
.app.open .side{width:var(--side)}
.brand{display:flex;align-items:center;gap:12px;height:64px;padding:0 16px;border-bottom:1px solid var(--line);white-space:nowrap}
.logo{flex:0 0 36px;height:36px;border-radius:10px;background:linear-gradient(135deg,#338ced,#00a888);display:grid;place-items:center;box-shadow:0 6px 18px rgba(51,140,237,.35)}
.brand b{display:block;font-size:14px;letter-spacing:.2px}.brand small{color:var(--dim);font-size:11px}
#nav{flex:1;overflow-y:auto;overflow-x:hidden;padding:10px 10px}
#nav button{display:flex;align-items:center;gap:12px;width:100%;border:0;background:none;color:var(--dim);padding:10px 12px;margin:2px 0;border-radius:10px;font:inherit;font-size:13.5px;cursor:pointer;white-space:nowrap;position:relative;text-align:left}
#nav button svg{flex:0 0 20px;width:20px;height:20px;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
#nav button:hover{background:var(--panel);color:var(--txt)}
#nav button.on{background:var(--acc2);color:var(--txt)}#nav button.on svg{stroke:var(--acc)}
#nav button.on::before{content:"";position:absolute;left:-10px;top:8px;bottom:8px;width:3px;border-radius:3px;background:var(--acc)}
#nav .lbl{transition:opacity .15s}.app:not(.open) #nav .lbl,.app:not(.open) .navsec,.app:not(.open) .brand div,.app:not(.open) .sidefoot{opacity:0;pointer-events:none}
.navsec{font-size:10.5px;letter-spacing:.9px;text-transform:uppercase;color:var(--dim2);padding:14px 12px 4px;white-space:nowrap}
.cnt{margin-left:auto;min-width:20px;height:20px;padding:0 6px;border-radius:10px;background:var(--bad);color:#fff;font-size:11px;font-weight:700;display:none;align-items:center;justify-content:center}
.cnt.on{display:inline-flex}.app:not(.open) .cnt.on{position:absolute;top:3px;right:6px;display:inline-flex;min-width:16px;height:16px;font-size:10px;padding:0 4px}
.sidefoot{padding:12px 14px;border-top:1px solid var(--line);display:flex;flex-direction:column;gap:6px;min-width:var(--side)}
.mainwrap{flex:1;margin-left:var(--rail);min-width:0;transition:margin .22s ease}.app.open .mainwrap{margin-left:var(--side)}
.top{position:sticky;top:0;z-index:30;height:64px;display:flex;align-items:center;gap:14px;padding:0 24px;background:color-mix(in srgb,var(--bg) 82%,transparent);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);border-bottom:1px solid var(--line)}
.top h1{font-size:18px;margin:0;font-weight:650;letter-spacing:.1px}.top .crumb{color:var(--dim);font-size:13px}
.iconbtn{width:38px;height:38px;border-radius:10px;border:1px solid var(--line);background:var(--panel);color:var(--txt);display:grid;place-items:center;cursor:pointer;flex:0 0 auto}
.iconbtn:hover{border-color:var(--line2)}.iconbtn svg{width:18px;height:18px;stroke:currentColor;fill:none;stroke-width:1.9;stroke-linecap:round}
.topr{margin-left:auto;display:flex;align-items:center;gap:10px}
.clock{font-variant-numeric:tabular-nums;color:var(--dim);font-size:13px;text-align:right;line-height:1.2}.clock b{display:block;color:var(--txt);font-size:15px}
.scrim{display:none}
@media (max-width:900px){.mainwrap,.app.open .mainwrap{margin-left:0}.side{width:0;border:0}.app.open .side{width:var(--side);border-right:1px solid var(--line)}
 .app.open .scrim{display:block;position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:35}.top{padding:0 14px}.clock{display:none}}
main{padding:clamp(14px,1.6vw,28px) clamp(14px,1.8vw,32px) 48px}.tab{display:none;animation:fade .25s ease}.tab.on{display:block}
@keyframes fade{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}

/* ---------- Eski bolumlerin bilesenleri (yeni tema) ---------- */
.badge{font-size:11.5px;padding:4px 10px;border-radius:999px;background:var(--acc2);color:var(--acc);white-space:nowrap;display:inline-block}
.badge.ok{background:var(--okbg);color:var(--ok)}.badge.bad{background:var(--badbg);color:var(--bad)}.badge.warn{background:var(--warnbg);color:var(--warn)}
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(340px,1fr))}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px 20px;box-shadow:var(--shadow)}
.card h2{font-size:14.5px;margin:0 0 4px;font-weight:650}.card p.sub{margin:0 0 12px;color:var(--dim);font-size:13px}
label{display:block;font-size:12px;color:var(--dim);margin:10px 0 4px}
input,select,textarea{width:100%;padding:8px 10px;border:1px solid var(--line2);border-radius:8px;background:var(--bg2);color:var(--txt);font:inherit;outline:none}
input:focus,select:focus,textarea:focus{border-color:var(--acc);box-shadow:0 0 0 3px color-mix(in srgb,var(--acc) 22%,transparent)}
textarea{font-family:var(--mono);font-size:13px;min-height:56px;resize:vertical}
.row{display:flex;gap:10px}.row>*{flex:1}.row.tight>*{flex:0 0 auto}
button.b{border:1px solid var(--line2);background:var(--panel2);color:var(--txt);padding:8px 14px;border-radius:9px;font:inherit;font-weight:550;cursor:pointer;margin:12px 6px 0 0;transition:border-color .15s,transform .05s}
button.b:hover{border-color:var(--acc)}button.b:active{transform:translateY(1px)}button.b.pri{background:var(--acc);border-color:var(--acc);color:#fff}button.b.danger{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 60%,transparent)}
button.b:disabled{opacity:.5;cursor:default}button.link{border:0;background:none;color:var(--acc);cursor:pointer;padding:0;font:inherit;font-size:12.5px;margin-right:10px}
pre.out{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;font:12px/1.5 var(--mono);white-space:pre-wrap;max-height:320px;overflow:auto;margin:12px 0 0;min-height:42px}
.note{border-radius:10px;padding:11px 14px;font-size:13px;margin:0 0 14px;border:1px solid transparent}.note.warn{background:var(--warnbg);color:var(--warn);border-color:color-mix(in srgb,var(--warn) 25%,transparent)}
.note.info{background:var(--acc2);border-color:color-mix(in srgb,var(--acc) 25%,transparent)}.note.bad{background:var(--badbg);color:var(--bad);border-color:color-mix(in srgb,var(--bad) 25%,transparent)}
.note b{font-weight:650}ol.steps{margin:6px 0 0;padding-left:20px}ol.steps li{margin:3px 0}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line)}th{color:var(--dim);font-weight:550;font-size:11.5px;text-transform:uppercase;letter-spacing:.5px}
td.mono,.mono{font-family:var(--mono);font-size:12px}.alarm{color:var(--bad);font-weight:600}
.kpis{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));margin:14px 0}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px 14px}.kpi .l{font-size:12px;color:var(--dim)}.kpi .v{font-size:24px;font-weight:650;margin-top:2px}
.kpi.alarm{border-color:var(--bad)}.kpi.alarm .v{color:var(--bad)}
.statusbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:13px}.dot{width:10px;height:10px;border-radius:50%;background:var(--dim2);flex:0 0 10px}.dot.ok{background:var(--ok);box-shadow:0 0 0 4px color-mix(in srgb,var(--ok) 20%,transparent)}.dot.bad{background:var(--bad);box-shadow:0 0 0 4px color-mix(in srgb,var(--bad) 22%,transparent)}
.groups{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(320px,1fr))}.groups td:last-child{text-align:right;font-variant-numeric:tabular-nums}
canvas{width:100%;height:220px;display:block}.legend{display:flex;gap:14px;font-size:12px;color:var(--dim);flex-wrap:wrap;margin-top:6px}.legend i{display:inline-block;width:10px;height:3px;margin-right:5px;vertical-align:middle;border-radius:2px}
.ev{font-size:13px;max-height:260px;overflow:auto}.ev div{padding:4px 0;border-bottom:1px solid var(--line)}.ev .t{color:var(--dim);font-family:var(--mono);font-size:12px;margin-right:8px}
.ev .alarm{color:var(--bad)}.ev .ok{color:var(--ok)}.muted{color:var(--dim)}.chk{display:flex;align-items:center;gap:6px;margin-top:10px;font-size:13px}.chk input{width:auto}
.preset{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}.preset button{border:1px solid var(--line2);background:var(--bg2);color:var(--txt);border-radius:999px;padding:4px 11px;font-size:12px;cursor:pointer}

/* ---------- Izleme ekrani ---------- */
.hero{display:flex;align-items:center;gap:18px;flex-wrap:wrap;margin-bottom:18px}
.hstate{display:flex;align-items:center;gap:14px;flex:1;min-width:280px}
.hicon{width:52px;height:52px;border-radius:16px;display:grid;place-items:center;flex:0 0 52px;background:var(--okbg);color:var(--ok)}
.hicon svg{width:28px;height:28px;stroke:currentColor;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.hicon.bad{background:var(--badbg);color:var(--bad);animation:pulse 1.6s ease-in-out infinite}.hicon.warn{background:var(--warnbg);color:var(--warn)}.hicon.idle{background:var(--panel2);color:var(--dim)}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 color-mix(in srgb,var(--bad) 45%,transparent)}50%{box-shadow:0 0 0 10px transparent}}
.hstate h2{margin:0;font-size:22px;font-weight:700;letter-spacing:-.2px}.hstate p{margin:2px 0 0;color:var(--dim);font-size:13px}
.ctl{display:flex;align-items:center;gap:8px;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:6px 6px 6px 12px}
.ctl .live{display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--dim);margin-right:4px;white-space:nowrap}
.ctl input{width:64px;padding:6px 8px}.ctl button.b{margin:0}
.live .dot.ok{animation:blink 2s ease-in-out infinite}@keyframes blink{50%{opacity:.45}}

.tiles{display:grid;gap:14px;grid-template-columns:repeat(5,minmax(0,1fr));margin-bottom:18px}
@media (max-width:1180px){.tiles{grid-template-columns:repeat(3,minmax(0,1fr))}}@media (max-width:700px){.tiles{grid-template-columns:repeat(2,minmax(0,1fr))}}@media (max-width:460px){.tiles{grid-template-columns:1fr}}
#t-alarms .tiles{grid-template-columns:repeat(auto-fit,minmax(200px,1fr))}
.tile{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:16px 18px;display:flex;align-items:center;gap:14px;box-shadow:var(--shadow);position:relative;overflow:hidden}
.tile .tl{font-size:12px;color:var(--dim);font-weight:550}.tile .tv{font-size:28px;font-weight:700;letter-spacing:-.5px;line-height:1.15}.tile .tv small{font-size:14px;color:var(--dim);font-weight:550;margin-left:2px}
.tile .ts{font-size:12px;color:var(--dim);margin-top:2px}
.tile.bad{border-color:color-mix(in srgb,var(--bad) 55%,var(--line))}.tile.warn{border-color:color-mix(in srgb,var(--warn) 50%,var(--line))}
.ring{flex:0 0 58px;height:58px}
.tico{flex:0 0 46px;height:46px;border-radius:13px;display:grid;place-items:center;background:var(--acc2);color:var(--acc)}
.tico svg{width:24px;height:24px;stroke:currentColor;fill:none;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round}
.tico.bad{background:var(--badbg);color:var(--bad)}.tico.ok{background:var(--okbg);color:var(--ok)}.tico.warn{background:var(--warnbg);color:var(--warn)}

.dlayout{display:grid;gap:18px;grid-template-columns:minmax(0,1fr) clamp(300px,21vw,420px);align-items:start}
@media (max-width:1700px){.dlayout{grid-template-columns:1fr}.dside{display:grid;grid-template-columns:1fr 1fr;gap:18px}.dside .panel+.panel{margin-top:0}}
@media (max-width:900px){.dside{grid-template-columns:1fr}.dside .panel+.panel{margin-top:18px}}
.dmain{container-type:inline-size;min-width:0}
.upsgrid{display:grid;gap:16px;grid-template-columns:repeat(4,minmax(0,1fr))}
/* Sutun sayisi JS'te (fitGrid): UPS sayisina ve genislige gore en az satir, satirlar dengeli (9 UPS -> 5+4). */
.upsgrid.dense .ubody{grid-template-columns:100px 1fr;gap:6px}.upsgrid.dense .gauge,.upsgrid.dense .gauge svg{width:100px;height:85px}
.upsgrid.dense .gauge .gv{top:29px;font-size:21px}.upsgrid.dense .gauge .gl{top:53px;font-size:9.5px}.upsgrid.dense .bicon{width:38px}
.upsgrid.dense .bval{font-size:17px}.upsgrid.dense .ups{padding:12px 12px 10px}.upsgrid.dense .umet{gap:4px}.upsgrid.dense .umet b{font-size:12px}
.upsgrid.dense .umet div{font-size:9.5px;letter-spacing:.3px}.upsgrid.dense .uh .nm{font-size:14px}.upsgrid.dense .ph{grid-template-columns:18px 1fr 36px;gap:6px}
.upsgrid.dense .uh .pill{padding:3px 8px 3px 6px;font-size:11px}
@media (max-height:800px) and (min-width:901px){.upsgrid .phases,.upsgrid .uh .sub{display:none}.upsgrid .ubody{margin:4px 0 0}.upsgrid .umet{margin-top:6px;padding-top:6px}}
@media (max-height:640px) and (min-width:901px){.upsgrid .umet{display:none}}
.ups{background:linear-gradient(180deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:18px;padding:16px 16px 12px;cursor:pointer;position:relative;box-shadow:var(--shadow);transition:transform .15s ease,border-color .15s ease;overflow:hidden}
.ups:hover{transform:translateY(-2px);border-color:var(--line2)}
.ups::after{content:"";position:absolute;left:0;right:0;top:0;height:3px;background:var(--st,var(--dim2))}
.ups.s-ok{--st:var(--ok)}.ups.s-warn{--st:var(--warn)}.ups.s-ser{--st:var(--ser)}.ups.s-bad{--st:var(--bad);border-color:color-mix(in srgb,var(--bad) 55%,var(--line))}.ups.s-idle{--st:var(--dim2)}
.ups.s-bad{box-shadow:0 0 0 1px color-mix(in srgb,var(--bad) 25%,transparent),0 10px 30px color-mix(in srgb,var(--bad) 14%,transparent)}
.uh{display:flex;align-items:flex-start;gap:10px}.uh .nm{font-weight:700;font-size:15px;line-height:1.2}.uh .sub{color:var(--dim);font-size:11.5px;margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.uh>div:first-child{min-width:0;flex:1}
.pill{display:inline-flex;align-items:center;gap:6px;font-size:11.5px;font-weight:650;padding:4px 10px 4px 8px;border-radius:999px;white-space:nowrap;background:var(--panel2);color:var(--dim);border:1px solid var(--line)}
.pill svg{width:13px;height:13px;stroke:currentColor;fill:none;stroke-width:2.4;stroke-linecap:round;stroke-linejoin:round}
.pill.ok{background:var(--okbg);color:var(--ok);border-color:transparent}.pill.warn{background:var(--warnbg);color:var(--warn);border-color:transparent}.pill.ser{background:var(--serbg);color:var(--ser);border-color:transparent}.pill.bad{background:var(--badbg);color:var(--bad);border-color:transparent}
.ubody{display:grid;grid-template-columns:132px 1fr;gap:8px;align-items:center;margin:10px 0 4px}
.gauge{position:relative;width:132px;height:112px}.gauge svg{width:132px;height:112px;display:block}
.gauge .gv{position:absolute;left:0;right:0;top:40px;text-align:center;font-size:28px;font-weight:750;letter-spacing:-.8px;line-height:1}
.gauge .gv small{font-size:14px;font-weight:600;color:var(--dim)}.gauge .gl{position:absolute;left:0;right:0;top:72px;text-align:center;font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:.8px}
.batt{display:flex;align-items:center;gap:10px}.bicon{position:relative;width:46px;height:22px;border:2px solid var(--line2);border-radius:5px;padding:2px}
.bicon::after{content:"";position:absolute;right:-6px;top:5px;width:3px;height:8px;border-radius:0 2px 2px 0;background:var(--line2)}
.bicon i{display:block;height:100%;border-radius:2px;background:var(--ok);transition:width .6s ease}
.bval{font-size:20px;font-weight:700;line-height:1}.bval small{font-size:12px;color:var(--dim);font-weight:550}
.bsub{font-size:12px;color:var(--dim);margin-top:3px}
.phases{margin-top:10px;display:grid;gap:5px}
.ph{display:grid;grid-template-columns:22px 1fr 40px;gap:8px;align-items:center;font-size:11.5px;color:var(--dim)}
.ph .bar{height:7px;background:var(--bg2);border-radius:4px;overflow:hidden;border:1px solid var(--line)}.ph .bar i{display:block;height:100%;border-radius:4px;transition:width .6s ease}
.ph b{color:var(--txt);font-weight:600;text-align:right;font-variant-numeric:tabular-nums}
.umet{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin-top:12px;padding-top:10px;border-top:1px solid var(--line)}
.umet div{font-size:10.5px;color:var(--dim);text-transform:uppercase;letter-spacing:.5px}.umet b{display:block;font-size:13.5px;color:var(--txt);text-transform:none;letter-spacing:0;font-weight:650;margin-top:1px;white-space:nowrap}
.spark{height:38px;margin:10px -4px 0;display:block;width:calc(100% + 8px)}
.ufoot{display:flex;align-items:center;gap:6px;font-size:12px;margin-top:8px;min-height:18px;color:var(--dim)}
.ufoot svg{width:14px;height:14px;stroke:currentColor;fill:none;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round;flex:0 0 14px}
.ufoot.bad{color:var(--bad);font-weight:600}.ufoot.warn{color:var(--warn);font-weight:600}.ufoot.ok{color:var(--ok)}.ufoot span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.down{display:flex;flex-direction:column;align-items:center;justify-content:center;height:196px;gap:8px;color:var(--dim);text-align:center;font-size:12.5px}
.down svg{width:40px;height:40px;stroke:var(--bad);fill:none;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round;opacity:.9}
.down b{color:var(--bad);font-size:14px}.down{max-width:100%;overflow:hidden}.uh .nm{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.skel{height:196px;border-radius:12px;background:linear-gradient(90deg,var(--panel2) 25%,var(--line) 50%,var(--panel2) 75%);background-size:200% 100%;animation:sk 1.4s infinite linear;opacity:.5;margin-top:10px}
@keyframes sk{to{background-position:-200% 0}}

.panel{background:var(--panel);border:1px solid var(--line);border-radius:16px;box-shadow:var(--shadow);overflow:hidden}
.panel+.panel{margin-top:18px}.panel h3{margin:0;font-size:14px;font-weight:650;padding:14px 16px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:8px}
.panel h3 .c{margin-left:auto;font-size:12px;color:var(--dim);font-weight:500}
.alist{max-height:340px;overflow:auto}.aitem{display:flex;gap:10px;padding:11px 16px;border-bottom:1px solid var(--line);align-items:flex-start}.aitem:last-child{border-bottom:0}
.aitem .ai{width:28px;height:28px;border-radius:8px;display:grid;place-items:center;flex:0 0 28px;background:var(--badbg);color:var(--bad)}
.aitem .ai svg{width:15px;height:15px;stroke:currentColor;fill:none;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round}
.aitem .ai.warn{background:var(--warnbg);color:var(--warn)}.chip.warn{background:var(--warnbg);color:var(--warn);border-color:transparent}
.aitem .ign{margin:0 0 0 8px;font-size:11.5px;color:var(--dim);white-space:nowrap;padding-top:2px}.aitem .ign:hover{color:var(--acc)}
.sndt{display:grid;gap:8px;margin-top:6px}.sndr{display:grid;grid-template-columns:minmax(0,1fr) 210px 38px;gap:8px;align-items:center;padding:8px 10px;border:1px solid var(--line);border-radius:10px;background:var(--bg2)}
.sndr b{font-size:13px}.sndr small{display:block;color:var(--dim);font-size:11.5px;margin-top:1px}.sndr select{margin:0}.sndr button.b{margin:0;padding:7px 0}
.sndr i.sv{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;vertical-align:1px}
.thg{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:4px 12px}.thg label{margin-top:8px}
@media (max-width:600px){.sndr{grid-template-columns:1fr 38px}.sndr>div:first-child{grid-column:1/-1}.thg{grid-template-columns:1fr}}.aitem .ai.info{background:var(--acc2);color:var(--acc)}
.chips{display:flex;flex-wrap:wrap;gap:4px;margin-top:6px}.chip{font-size:11px;line-height:1.3;padding:2px 8px;border-radius:999px;background:var(--panel2);border:1px solid var(--line);color:var(--txt);cursor:pointer;white-space:nowrap}
.chip:hover{border-color:var(--acc)}.chip.ser{background:var(--serbg);color:var(--ser);border-color:transparent}.chip.bad{background:var(--badbg);color:var(--bad);border-color:transparent}
.agrp .cnt{margin-left:auto;font-size:11px;color:var(--dim);white-space:nowrap;padding-top:2px}.aitem .ai.ser{background:var(--serbg);color:var(--ser)}
.tli .tx .chips{margin-top:3px}.tli .tx .chip{cursor:default;font-size:10.5px;padding:1px 7px}.tli .n{color:var(--dim);font-size:11.5px}
.incb{display:flex;gap:10px;flex-wrap:wrap;margin-top:8px}.incb span{font-size:12px;padding:3px 10px;border-radius:999px;background:color-mix(in srgb,currentColor 10%,transparent)}
.aitem .at{font-size:13px;font-weight:600;line-height:1.3}.aitem .ad{font-size:11.5px;color:var(--dim);margin-top:2px}
.empty{padding:26px 16px;text-align:center;color:var(--dim);font-size:13px}.empty svg{width:34px;height:34px;stroke:var(--ok);fill:none;stroke-width:1.8;display:block;margin:0 auto 8px}
.tl{position:relative;max-height:420px;overflow:auto;padding:6px 0}
.tli{display:grid;grid-template-columns:62px 14px 1fr;gap:8px;padding:6px 16px;font-size:12.5px;align-items:start}
.tli .tt{color:var(--dim);font-family:var(--mono);font-size:11px;padding-top:1px}.tli .td{width:9px;height:9px;border-radius:50%;margin-top:4px;background:var(--dim2)}
.tli .td.alarm{background:var(--bad)}.tli .td.ok{background:var(--ok)}.tli .tx b{font-weight:600}.tli .tx span{color:var(--dim)}
.other{margin-top:22px}.other h4{margin:0 0 10px;font-size:13px;color:var(--dim);font-weight:600;text-transform:uppercase;letter-spacing:.7px}
.ogrid{display:grid;gap:12px;grid-template-columns:repeat(auto-fill,minmax(230px,1fr))}
.oc{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:12px 14px;cursor:pointer}.oc:hover{border-color:var(--line2)}
.oc .ok2{display:grid;grid-template-columns:1fr 1fr;gap:4px 10px;margin-top:8px;font-size:12px;color:var(--dim)}.oc .ok2 b{color:var(--txt);font-weight:600;display:block;font-size:13px}
.firstrun{text-align:center;padding:60px 20px;border:1px dashed var(--line2);border-radius:18px;color:var(--dim)}
.firstrun h2{color:var(--txt);margin:10px 0 6px}

/* ---------- Ayrinti cekmecesi ---------- */
.drawer{position:fixed;top:0;right:0;bottom:0;width:min(720px,100vw);background:var(--bg2);border-left:1px solid var(--line);z-index:60;transform:translateX(102%);transition:transform .25s ease;display:flex;flex-direction:column;box-shadow:-20px 0 50px rgba(0,0,0,.35)}
.drawer.on{transform:none}.dscrim{position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:55;display:none}.dscrim.on{display:block}
.dhd{display:flex;align-items:center;gap:12px;padding:16px 20px;border-bottom:1px solid var(--line)}.dhd h2{margin:0;font-size:18px}.dhd .sub{color:var(--dim);font-size:12px}
.dbd{flex:1;overflow:auto;padding:18px 20px 30px}
.dstats{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px;margin-bottom:16px}
.dstat{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px 12px}.dstat .l{font-size:11px;color:var(--dim);text-transform:uppercase;letter-spacing:.5px}.dstat .v{font-size:20px;font-weight:700;margin-top:2px}
.chart{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:12px 14px 8px;margin-bottom:14px;position:relative}
.chart h4{margin:0 0 4px;font-size:13px;font-weight:650;display:flex;gap:12px;align-items:center;flex-wrap:wrap}.chart h4 .lg{font-weight:500;color:var(--dim);font-size:12px;display:flex;gap:12px}
.chart h4 .lg i{display:inline-block;width:12px;height:3px;border-radius:2px;margin-right:5px;vertical-align:middle}
.chart svg{display:block;width:100%;height:170px;overflow:visible}.chart text{fill:var(--dim);font-size:10.5px;font-family:system-ui,sans-serif}
.tip{position:absolute;pointer-events:none;background:var(--panel2);border:1px solid var(--line2);border-radius:8px;padding:6px 9px;font-size:12px;box-shadow:0 6px 18px rgba(0,0,0,.3);display:none;white-space:nowrap;z-index:2}
.tip .tt{color:var(--dim);font-size:11px;margin-bottom:2px}.tip i{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}
.dgroups{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(280px,1fr))}.dgroups h5{margin:0 0 6px;font-size:12px;color:var(--dim);text-transform:uppercase;letter-spacing:.6px}
.dgroups td:last-child{text-align:right;font-variant-numeric:tabular-nums}.dgroups td{padding:5px 4px}

/* ---------- Bildirimler ---------- */
.mute{display:none;align-items:center;gap:8px;height:38px;padding:0 14px;border-radius:10px;border:0;background:var(--bad);color:#fff;font:inherit;font-weight:650;cursor:pointer;animation:pulse 1.6s ease-in-out infinite}
.mute.on{display:inline-flex}.mute svg{width:18px;height:18px;stroke:currentColor;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.mute.warnb{background:var(--warnbg);color:var(--warn);border:1px solid color-mix(in srgb,var(--warn) 40%,transparent);animation:none}
.ngrid{display:grid;gap:18px;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));align-items:start}
.sw{display:flex;align-items:center;gap:12px;padding:10px 0;border-bottom:1px solid var(--line);cursor:pointer;font-size:13.5px}.sw:last-child{border-bottom:0}
.sw input{display:none}.sw i{position:relative;flex:0 0 38px;height:22px;border-radius:11px;background:var(--line2);transition:background .15s}
.sw i::after{content:"";position:absolute;top:3px;left:3px;width:16px;height:16px;border-radius:50%;background:#fff;transition:transform .15s}
.sw input:checked+i{background:var(--acc)}.sw input:checked+i::after{transform:translateX(16px)}.sw small{display:block;color:var(--dim);font-size:12px}
.nst{display:flex;align-items:center;gap:8px;font-size:13px;margin-top:12px;padding:10px 12px;border-radius:10px;background:var(--bg2);border:1px solid var(--line)}
input[type=range]{padding:0;accent-color:var(--acc)}

/* ---------- Alarmlar ---------- */
.filters{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:12px}.filters input{max-width:280px}.filters select{width:auto}
.seg{display:inline-flex;border:1px solid var(--line2);border-radius:9px;overflow:hidden}.seg button{border:0;background:var(--panel2);color:var(--dim);padding:7px 12px;font:inherit;font-size:12.5px;cursor:pointer}.seg button.on{background:var(--acc);color:#fff}
.lvl{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:600}.lvl i{width:8px;height:8px;border-radius:50%;background:var(--dim2)}.lvl.alarm{color:var(--bad)}.lvl.alarm i{background:var(--bad)}.lvl.ok{color:var(--ok)}.lvl.ok i{background:var(--ok)}
@media (min-width:2200px){.upsgrid{gap:20px}.ubody{grid-template-columns:150px 1fr}.gauge,.gauge svg{width:150px;height:127px}.gauge .gv{top:46px;font-size:32px}.gauge .gl{top:82px}}
@media (max-height:1000px) and (min-width:901px){
 .hero{margin-bottom:12px}.hicon{width:44px;height:44px;flex-basis:44px;border-radius:13px}.hstate h2{font-size:19px}
 .tiles{margin-bottom:12px;gap:12px}.tile{padding:10px 14px;gap:12px}.tile .tv{font-size:24px}.ring{flex-basis:48px;height:48px}.tico{flex-basis:40px;height:40px}
 .upsgrid{gap:12px}.ups{padding:12px 14px 10px}.spark{display:none}
 .ubody{grid-template-columns:116px 1fr;margin:6px 0 2px}.gauge,.gauge svg{width:116px;height:99px}.gauge .gv{top:35px;font-size:25px}.gauge .gl{top:63px}
 .umet{margin-top:8px;padding-top:7px}.phases{margin-top:6px;gap:4px}.ufoot{margin-top:6px}.down{height:170px}.skel{height:170px}.dlayout{gap:12px}}
@media (max-height:800px) and (min-width:901px){
 main{padding-top:12px}.hero{margin-bottom:10px}.hstate p{display:none}.hicon{width:38px;height:38px;flex-basis:38px}.hstate h2{font-size:17px}.ctl{padding:3px 3px 3px 10px}
 .tile .ts{display:none}.tile{padding:8px 12px}.tile .tv{font-size:21px}.ring{flex-basis:40px;height:40px}.tico{flex-basis:34px;height:34px}.tico svg{width:19px;height:19px}
 .ubody{grid-template-columns:100px 1fr}.gauge,.gauge svg{width:100px;height:85px}.gauge .gv{top:29px;font-size:21px}.gauge .gl{top:53px;font-size:9.5px}
 .bval{font-size:17px}.umet b{font-size:12.5px}.uh .nm{font-size:14px}.down{height:150px}.skel{height:150px}}
#toasts{position:fixed;top:74px;right:16px;width:370px;max-width:calc(100vw - 24px);z-index:1000;display:none;flex-direction:column;gap:8px;pointer-events:none}
#toasts.on{display:flex}#toasts>*{pointer-events:auto}
.tbar{display:flex;gap:6px;align-items:center;padding:6px 8px;border-radius:12px;background:linear-gradient(var(--panel),var(--panel)),var(--bg);border:1px solid var(--line2);box-shadow:0 8px 24px rgba(0,0,0,.35);font-size:12px}
.tbar b{flex:1;font-size:12.5px;padding-left:4px}.tbar button{border:1px solid var(--line2);background:var(--panel2);color:var(--txt);border-radius:8px;padding:5px 9px;font:inherit;font-size:12px;font-weight:600;cursor:pointer;white-space:nowrap}
.tbar button:hover{border-color:var(--acc)}.tbar button.on{background:var(--badbg);color:var(--bad);border-color:transparent}
.toast.new{animation:tin .25s ease-out}.toast{position:relative;display:flex;gap:10px;padding:11px 34px 11px 12px;border-radius:12px;background:linear-gradient(var(--panel),var(--panel)),var(--bg);border:1px solid var(--line2);border-left:4px solid var(--st,var(--bad));box-shadow:0 10px 30px rgba(0,0,0,.4);cursor:pointer}
@keyframes tin{from{transform:translateX(24px);opacity:0}to{transform:none;opacity:1}}
.toast .ti{width:30px;height:30px;flex:0 0 30px;border-radius:9px;display:grid;place-items:center;background:color-mix(in srgb,var(--st) 18%,transparent);color:var(--st)}
.toast .ti svg{width:16px;height:16px;stroke:currentColor;fill:none;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round}
.toast .tt{font-size:13.5px;font-weight:700;line-height:1.3}.toast .tm{font-size:12px;color:var(--dim);margin-top:3px;line-height:1.4}
.toast .tx{position:absolute;top:6px;right:6px;border:0;background:none;color:var(--dim);font-size:17px;line-height:1;cursor:pointer;padding:4px 6px;border-radius:6px}.toast .tx:hover{color:var(--txt);background:var(--panel2)}
.toast .tc{font-size:11px;color:var(--dim2);margin-top:4px}.tmore{font-size:11.5px;color:var(--dim);text-align:center}
@media (max-width:900px){#toasts{right:12px;top:64px}}
</style></head><body>
<div id="toasts"><div class="tbar"><b id="tTitle">Uyarılar</b><button id="tSnd" title="Sesli uyarıyı kalıcı olarak kapat/aç (Bildirimler sayfasındaki ayarla aynı)">Sesi kapat</button><button id="tSnooze" title="5 dakika boyunca yeni açılır uyarı gösterme ve ses çalma">5 dk sustur</button><button id="tClr" title="Uyarıları kapat">×</button></div><div id="tList" style="display:flex;flex-direction:column;gap:8px"></div></div>
<div class="app" id="app">
<aside class="side" id="side">
 <div class="brand"><div class="logo"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg></div><div><b>Veri Merkezi</b><small>UPS · CRAH · Chiller izleme</small></div></div>
 <nav id="nav">
  <button data-t="dash" class="on" title="İzleme"><svg viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/></svg><span class="lbl">İzleme</span></button>
  <button data-t="alarms" title="Alarmlar ve kayıtlar"><svg viewBox="0 0 24 24"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg><span class="lbl">Alarmlar ve kayıtlar</span><span class="cnt" id="navAl"></span></button>
  <button data-t="notify" title="Bildirimler (ses ve e-posta)"><svg viewBox="0 0 24 24"><path d="M4 4h16v12H5.2L4 17.2z"/><path d="m4 6 8 5 8-5"/></svg><span class="lbl">Bildirimler</span></button>
  <div class="navsec">Cihazlar</div>
  <button data-t="all" title="Cihaz listesi ve ağ taraması"><svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="6" rx="1.5"/><rect x="3" y="14" width="18" height="6" rx="1.5"/><path d="M7 7h.01M7 17h.01"/></svg><span class="lbl">Cihaz listesi ve tarama</span></button>
  <button data-t="live" title="Tek UPS canlı izleme"><svg viewBox="0 0 24 24"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg><span class="lbl">Tek UPS canlı izleme</span></button>
  <button data-t="raw" title="Ham veri (SNMP)"><svg viewBox="0 0 24 24"><path d="m16 18 6-6-6-6M8 6l-6 6 6 6"/></svg><span class="lbl">Ham veri (SNMP)</span></button>
  <div class="navsec">Kurulum</div>
  <button data-t="find" title="Kartı bul"><svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/></svg><span class="lbl">Kartı bul</span></button>
  <button data-t="ipset" title="Cihaza IP ver"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg><span class="lbl">Cihaza IP ver</span></button>
  <button data-t="pc" title="Bilgisayar ve ağ ayarı"><svg viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="13" rx="2"/><path d="M8 21h8M12 17v4"/></svg><span class="lbl">Bilgisayar ve ağ ayarı</span></button>
 </nav>
 <div class="sidefoot" id="badges"></div>
</aside>
<div class="scrim" id="scrim"></div>
<div class="mainwrap">
<header class="top">
 <button class="iconbtn" id="menuBtn" title="Menüyü aç/kapat"><svg viewBox="0 0 24 24"><path d="M4 6h16M4 12h16M4 18h16"/></svg></button>
 <div><h1 id="pageTitle">İzleme</h1></div>
 <div class="topr">
  <button class="mute" id="muteBtn" title="Alarm sesini sustur"><svg viewBox="0 0 24 24"><path d="M11 5 6 9H2v6h4l5 4z"/><path d="m23 9-6 6M17 9l6 6"/></svg><span>Sesi sustur</span></button>
  <button class="mute warnb" id="unlockBtn" title="Tarayıcı sesi engelledi"><svg viewBox="0 0 24 24"><path d="M11 5 6 9H2v6h4l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M19 5a10 10 0 0 1 0 14"/></svg><span>Sesli uyarıyı aç</span></button>
  <div class="clock" id="clock"></div>
  <button class="iconbtn" id="themeBtn" title="Açık / koyu tema"><svg viewBox="0 0 24 24"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg></button>
 </div>
</header>
<main>

<!-- IZLEME -->
<section class="tab on" id="t-dash">
 <div class="hero">
  <div class="hstate"><div class="hicon idle" id="hIcon"></div><div><h2 id="hTitle">Yükleniyor…</h2><p id="hSub"></p></div></div>
  <div class="ctl"><span class="live"><span class="dot" id="dDot"></span><span id="dLive">Kapalı</span></span>
   <span class="muted" style="font-size:12px">Aralık</span><input id="dInt" type="number" min="2" value="10" title="Okuma aralığı (sn)"><span class="muted" style="font-size:12px">sn</span>
   <button class="b pri" id="dStart">Başlat</button><button class="b" id="dStop">Durdur</button></div>
 </div>
 <div class="tiles" id="dTiles"></div>
 <div class="dlayout">
  <div class="dmain"><div class="upsgrid" id="dUps"></div><div class="other" id="dOther"></div></div>
  <div class="dside">
   <div class="panel"><h3>Aktif alarmlar <span class="c" id="dAlC"></span></h3><div class="alist" id="dAl"></div></div>
   <div class="panel"><h3>Son olaylar <span class="c"><button class="link" data-go="alarms">Tümü →</button></span></h3><div class="tl" id="dEv"></div></div>
  </div>
 </div>
</section>

<!-- BILDIRIMLER -->
<section class="tab" id="t-notify">
 <div class="ngrid">
  <div class="card">
   <h2>Sesli uyarı</h2>
   <p class="sub">Yeni bir alarm geldiğinde veya bir cihaz cevap vermeyi kestiğinde bu bilgisayarda siren çalar. Üst çubuktaki <b>Sesi sustur</b> ile susturulur; sonra yeni bir alarm gelirse tekrar çalar. Arayüz bir tarayıcı sekmesinde açık olmalıdır (Mac ve Windows'ta aynı çalışır). Yok sayılan alarmlar ses çıkarmaz.</p>
   <label class="sw"><input type="checkbox" id="snOn"><i></i><span>Sesli uyarı açık</span></label>
   <label>Hangi durumda hangi ses <span class="muted">(▶ ile dinleyin)</span></label>
   <div class="sndt">
    <div class="sndr"><div><b><i class="sv" style="background:var(--bad)"></i>Kritik</b><small>Aküde, şebeke yok, bypass, çıkış kapalı, cihaz cevap vermiyor</small></div><select id="snT3" data-sev="3"></select><button class="b" data-try="3" title="Dinle">▶</button></div>
    <div class="sndr"><div><b><i class="sv" style="background:var(--ser)"></i>Diğer alarmlar</b><small>Kartın bildirdiği öteki alarmlar</small></div><select id="snT2" data-sev="2"></select><button class="b" data-try="2" title="Dinle">▶</button></div>
    <div class="sndr"><div><b><i class="sv" style="background:var(--warn)"></i>Eşik uyarıları</b><small>Yük, akü, kalan süre, sıcaklık, gerilim sınırları</small></div><select id="snT1" data-sev="1"></select><button class="b" data-try="1" title="Dinle">▶</button></div>
    <div class="sndr"><div><b><i class="sv" style="background:var(--ok)"></i>Alarm bitince</b><small>Bütün alarmlar bitince bir kez</small></div><select id="snT0" data-sev="0"></select><button class="b" data-try="0" title="Dinle">▶</button></div>
   </div>
   <p class="sub" style="margin:8px 0 0">Aynı anda birkaç türden alarm varsa en önemlisinin sesi çalar. Eşik uyarısındaki bir cihaz sonra aküye geçerse kritik ses yeniden çalar.</p>
   <div id="snFileBox" class="nst" style="flex-wrap:wrap"><span id="snFileInfo" class="muted">Dosya yok.</span>
    <label class="b" style="margin:0 0 0 auto;display:inline-block;cursor:pointer;color:var(--txt);font-size:13px">Dosya seç…<input type="file" id="snFile" accept=".mp3,.wav,.ogg,.m4a,audio/*" style="display:none"></label></div>
   <div class="row"><div><label>Susturulana kadar tekrar</label><select id="snRep"><option value="0">Tekrar etme (bir kez çal)</option><option value="15">15 saniyede bir</option><option value="30">30 saniyede bir</option><option value="60">Dakikada bir</option><option value="300">5 dakikada bir</option></select></div>
    <div><label>Ses düzeyi <span id="snVolT"></span></label><input type="range" id="snVol" min="5" max="100" step="5" style="margin-top:8px"></div></div>
   <button class="b pri" id="snTest">Kritik sesi dene</button><button class="b" id="snStop">Durdur</button><button class="b" id="snDef">Varsayılan seslere dön</button>
  </div>
  <div class="card">
   <h2>Eşik alarmları</h2>
   <p class="sub">UPS ölçümleri bu sınırları geçince alarm üretilir: ekranda sarı görünür, kendi sesi çalar, alarm geçmişine ve e-postaya yazılır. <b>0</b> yazılan eşik kapalıdır. Değer sınırı en az <b>bekleme süresi</b> kadar aşmalı; sınırın biraz iyi tarafına dönünce alarm biter (sınırda gidip gelen değer sürekli alarm üretmesin). Ayarlar <span class="mono" id="thFile">esikler.json</span> dosyasına kaydedilir.</p>
   <label class="sw"><input type="checkbox" id="thOn"><i></i><span>Eşik alarmları açık</span></label>
   <div class="thg">
    <div><label>Yük üst sınırı (%)<small class="muted"> · en yüklü faz</small></label><input id="th_load_high" type="number" min="0" max="150" step="1"></div>
    <div><label>Akü doluluğu alt sınırı (%)</label><input id="th_charge_low" type="number" min="0" max="100" step="1"></div>
    <div><label>Kalan akü süresi alt sınırı (dk)</label><input id="th_runtime_low" type="number" min="0" max="600" step="1"></div>
    <div><label>Akü sıcaklığı üst sınırı (°C)</label><input id="th_batt_temp_high" type="number" min="0" max="80" step="1"></div>
    <div><label>Çıkış gerilimi sapması (%)<small class="muted"> · 230/400 V'a göre</small></label><input id="th_out_v_dev" type="number" min="0" max="50" step="1"></div>
    <div><label>Giriş gerilimi sapması (%)<small class="muted"> · aküdeyken bakılmaz</small></label><input id="th_in_v_dev" type="number" min="0" max="50" step="1"></div>
    <div><label>Bekleme süresi (sn)</label><input id="th_delay" type="number" min="0" max="3600" step="5"></div>
   </div>
   <button class="b pri" id="thSave">Kaydet</button><button class="b" id="thDef">Varsayılan değerler</button>
   <div class="nst" id="thStat"><span class="muted">Değişiklik bir sonraki okumada geçerli olur.</span></div>
  </div>
  <div class="card">
   <h2>E-posta</h2>
   <p class="sub">Alarmlar seçilen adreslere e-postayla gönderilir. Aynı anda düşen alarmlar tek bir "olay" e-postasında toplanır; olay bitince özet gelir. Bu bilgisayarın internete (ya da şirketin e-posta sunucusuna) çıkabilmesi gerekir. Ayarlar <span class="mono" id="emFile">bildirim.json</span> dosyasına kaydedilir.</p>
   <label class="sw"><input type="checkbox" id="emOn"><i></i><span>E-posta bildirimi açık</span></label>
   <div class="preset" style="margin:10px 0 0"><span class="muted" style="font-size:12px;align-self:center">Hazır ayar:</span>
    <button data-p="mail.timurkarakas.com.tr,587,starttls">timurkarakas.com.tr</button><button data-p="smtp.office365.com,587,starttls">Outlook / Microsoft 365</button><button data-p="smtp.gmail.com,587,starttls">Gmail</button><button data-p="smtp.yandex.com.tr,465,ssl">Yandex</button></div>
   <div class="row"><div style="flex:2"><label>SMTP sunucusu</label><input id="emHost" placeholder="smtp.sirket.com.tr"></div><div><label>Port</label><input id="emPort" type="number" value="587"></div>
    <div><label>Güvenlik</label><select id="emSec"><option value="starttls">STARTTLS (587)</option><option value="ssl">SSL/TLS (465)</option><option value="none">Yok (25)</option></select></div></div>
   <div class="row"><div><label>Kullanıcı adı</label><input id="emUser" autocomplete="off" placeholder="izleme@sirket.com.tr"></div><div><label>Parola</label><input id="emPass" type="password" autocomplete="new-password" placeholder="(uygulama parolası)"></div></div>
   <label>Gönderen adresi <span class="muted">(boşsa kullanıcı adı)</span></label><input id="emFrom" placeholder="izleme@sirket.com.tr">
   <label>Alıcılar <span class="muted">(virgülle veya alt alta)</span></label><textarea id="emTo" rows="2" placeholder="ad.soyad@sirket.com.tr, nobetci@sirket.com.tr"></textarea>
   <label class="sw" style="margin-top:8px"><input type="checkbox" id="emAl"><i></i><span>Olay başladı<small>İlk alarmdan sonra toplama süresi kadar beklenir; o arada düşen bütün alarmlar tek e-postada, cihaz durum tablosuyla gelir.</small></span></label>
   <label class="sw"><input type="checkbox" id="emComm"><i></i><span>Cihaz cevap vermiyor (iletişim kesildi)</span></label>
   <label class="sw"><input type="checkbox" id="emClr"><i></i><span>Normale döndü özeti<small>Bütün alarmlar bitince süre, zaman çizelgesi ve en düşük akü ile tek özet e-postası.</small></span></label>
   <label class="sw"><input type="checkbox" id="emVer"><i></i><span>Sunucu sertifikasını doğrula<small>Kapatmak bağlantıyı yine şifreler ama sunucunun kimliği kontrol edilmez. Sadece sertifika hatası alıyorsanız kapatın.</small></span></label>
   <div class="row"><div style="max-width:220px"><label>Toplama süresi (sn)</label><input id="emBatch" type="number" min="5" max="3600" value="60"></div><div style="max-width:260px"><label>Güncelleme aralığı (dk)</label><input id="emUpd" type="number" min="1" max="720" value="10"></div><div style="max-width:260px"><label>Normale dönüş bekleme (dk)</label><input id="emSettle" type="number" min="0" max="60" value="5"></div><div></div></div>
   <p class="sub" style="margin-top:4px">Olay sürerken yalnızca yeni bir cihaz ya da yeni bir alarm türü eklenirse, en sık bu aralıkla güncelleme gönderilir. Değeri değişen satırlar (ör. aküde geçen süre) e-posta üretmez.</p>
   <div class="row" style="margin-top:10px;align-items:flex-end"><div style="max-width:340px"><label>Deneme e-postası türü</label><select id="emKind">
    <option value="start">Senaryo: kesinti başladı (8 UPS aküde)</option><option value="end">Senaryo: normale döndü (özet)</option><option value="basic">Kısa durum e-postası</option></select></div>
    <div style="padding-bottom:9px;font-size:13px"><a href="/api/notify/preview?kind=start" target="_blank" id="emPrev">Tarayıcıda önizle ↗</a></div></div>
   <p class="sub" style="margin-top:4px">Senaryo e-postaları 13 Aralık'taki jeneratör kesintisinin gerçek alarm akışından üretilir; konu satırında [DENEME] yazar.</p>
   <button class="b pri" id="emSave">Kaydet</button><button class="b" id="emTest">Kaydet ve deneme e-postası gönder</button>
   <div class="nst" id="emStat"><span class="muted">Henüz e-posta gönderilmedi.</span></div>
  </div>
 </div>
</section>

<!-- ALARMLAR VE KAYITLAR -->
<section class="tab" id="t-alarms">
 <div class="tiles" id="alTiles"></div>
 <div class="panel" style="margin-bottom:18px"><h3>Şu an aktif alarmlar <span class="c" style="display:flex;gap:12px;align-items:center"><span id="alActC"></span><span class="seg" id="alView"><button data-v="grp">Alarma göre</button><button data-v="dev">Cihaza göre</button></span></span></h3><div id="alAct"></div></div>
 <div class="panel"><h3>Alarm geçmişi <span class="c" style="display:flex;gap:14px;align-items:center"><a href="/api/events.csv" id="alCsv">CSV indir</a><button class="link" id="alReset" style="margin:0;color:var(--bad)">Geçmişi sıfırla (arşive al)</button></span></h3>
  <div style="padding:14px 16px 0"><div class="filters">
   <select id="alSrc" title="Hangi kayıt gösterilsin"><option value="">Güncel kayıt</option></select>
   <input id="alQ" placeholder="Cihaz veya alarm adı ara">
   <div class="seg" id="alLvl"><button data-l="" class="on">Hepsi</button><button data-l="alarm">Alarm</button><button data-l="ok">Düzelen</button></div>
   <select id="alDev"><option value="">Tüm cihazlar</option></select>
   <label class="chk" style="margin:0"><input type="checkbox" id="alGrp"> Aynı anda düşenleri grupla</label>
   <span class="muted" style="font-size:12px" id="alFile"></span>
  </div></div>
  <div style="max-height:560px;overflow:auto" id="alHist"></div>
 </div>
 <div class="panel" style="margin-top:18px"><h3>Yok sayılan alarmlar <span class="c" id="igFile"></span></h3>
  <div style="padding:14px 16px">
   <p class="muted" style="margin:0 0 10px;font-size:13px">Buradaki satırlardan birini adında içeren alarmlar ekranda, alarm sayısında ve geçmişte gösterilmez; cihazdan okunmaya devam eder. Her satıra bir alarm adı ya da adın bir parçası yazın. Aktif alarmlar listesindeki <b>Yok say</b> ile de eklenebilir.</p>
   <div class="row" style="align-items:flex-end;margin-bottom:10px"><div style="flex:3"><label style="margin-top:0">Alarm seç <span class="muted">(şu an aktif olanlar ve geçmişte görülenler)</span></label><select id="igPick"><option value="">Alarm seçin…</option></select></div>
    <div style="flex:0 0 auto"><button class="b pri" id="igAdd" style="margin:0" disabled>Yok saymaya ekle</button></div></div>
   <textarea id="igText" rows="4" placeholder="Teknik kontrol önerilir"></textarea>
   <button class="b pri" id="igSave">Kaydet</button><span class="muted" id="igMsg" style="margin-left:8px;font-size:13px"></span>
  </div>
 </div>
</section>

<!-- 1 BILGISAYAR -->
<section class="tab" id="t-pc">
 <div id="adminNote"></div>
 <div class="note info"><b>En kolay yol:</b> Kartın IP'sini bilmiyorsanız doğrudan <b>Kartı bul</b> sekmesindeki <b>dinleme</b> özelliğini kullanın. Araç kartın mevcut IP'sini bulur ve bilgisayarı kendisi o ağa alır. Bu sekmeyi sadece IP'yi elle vermek isterseniz kullanın.</div>
 <div class="card" style="margin-bottom:14px">
  <h2>Hangi UPS, hangi kart?</h2>
  <p class="sub">Önce UPS'teki ağ kartının türünü belirleyin. Kartın üzerindeki etiket ya da MAC adresi ipucu verir. Bağlanınca araç kartı kendisi tanır ve uygun veri listesini seçer.</p>
  <table>
   <tr><th>UPS</th><th>Ağ kartı</th><th>Bilgisayara verilecek IP</th><th>Kartın adresi</th><th>Web girişi</th></tr>
   <tr><td>MGE Galaxy 7000</td><td>MGE 66123 (MAC 00:06:23…)</td><td class="mono">172.17.16.1 /16</td><td class="mono">172.17.16.16</td><td>MGEUPS / MGEUPS</td></tr>
   <tr><td>MGE Galaxy 5000</td><td>MGE 66074 SNMP/Web (MAC 00:06:23…)</td><td class="mono">172.17.16.1 /16</td><td class="mono">172.17.16.16</td><td>MGEUPS / MGEUPS</td></tr>
   <tr><td>Galaxy 5000 (kitli) · 2012 sonrası Galaxy 7000</td><td>APC NMC2 AP9630/31/35 (MAC 00:C0:B7…)</td><td class="mono">192.168.10.1 /24</td><td>Yedek IP yok, <b>DHCP</b> ile verin (3. sekme)</td><td>apc / apc</td></tr>
   <tr><td>Vertiv Liebert APM Plus</td><td>IntelliSlot Unity</td><td class="mono">169.254.24.1 /16</td><td class="mono">169.254.24.7</td><td>Liebert / Liebert</td></tr>
  </table>
  <p class="muted" style="margin:10px 0 0">Kart daha önce ayarlanmışsa tablodaki adreste olmaz. O durumda 3. sekmedeki DHCP ile karta IP verin ya da kartın mevcut IP'sini web arayüzünden ve kayıtlardan öğrenin. Kart DHCP bekliyorsa kayıtta MAC adresi görünür.</p>
 </div>
 <div class="grid">
  <div class="card">
   <h2>Bilgisayarın Ethernet ayarı</h2>
   <p class="sub">Kart ile bilgisayar aynı ağda olmalı. Ortada DHCP sunucusu olmadığı için bilgisayara elle IP verilir.</p>
   <label>Ethernet arayüzü</label>
   <select id="pcIface"></select>
   <label>veya arayüz adını elle yazın</label>
   <input id="pcIfaceManual" placeholder="örnek: Ethernet  /  USB 10/100/1000 LAN">
   <div class="row"><div><label>Bilgisayarın IP'si</label><input id="pcIp" value="172.17.16.1"></div>
   <div><label>Maske</label><input id="pcMask" value="255.255.0.0"></div></div>
   <div class="preset">
    <button data-ip="172.17.16.1" data-m="255.255.0.0">MGE Galaxy varsayılanı (172.17.16.1/16)</button>
    <button data-ip="169.254.24.1" data-m="255.255.0.0">Vertiv Unity varsayılanı (169.254.24.1/16)</button>
    <button data-ip="192.168.10.1" data-m="255.255.255.0">APC NMC2 / DHCP ile (192.168.10.1/24)</button>
    <button data-ip="192.168.10.1" data-m="255.255.255.0">Kalıcı kurulum (192.168.10.1/24)</button>
   </div>
   <button class="b pri" id="pcApply">IP'yi uygula</button><button class="b" id="pcRevert">Otomatiğe (DHCP) geri al</button>
   <pre class="out" id="pcOut">Henüz işlem yapılmadı.</pre>
  </div>
  <div class="card">
   <h2>Bağlantı kontrol listesi</h2>
   <ol class="steps">
    <li>Kartın Ethernet portunu bilgisayara normal bir ağ kablosuyla bağlayın. Link ışığı yanmalı.</li>
    <li>Deneme sırasında <b>Wi-Fi'yi kapatın</b>. Docker çalışıyorsa durdurun.</li>
    <li>Soldan Ethernet arayüzünü seçin ve UPS markasına göre IP verin:
     <ul style="margin:4px 0 0;padding-left:18px">
      <li><b>MGE / APC Galaxy</b> (66123 kartı): <b>172.17.16.1 / 255.255.0.0</b>. Kart 172.17.16.16'da olur.</li>
      <li><b>Vertiv Liebert</b> (Unity kartı): <b>169.254.24.1 / 255.255.0.0</b>. Kart 169.254.24.7'de olur.</li>
      <li><b>APC NMC2</b> kartlı Galaxy: <b>192.168.10.1 / 255.255.255.0</b>, sonra 3. sekmeden DHCP ile karta IP verin.</li>
     </ul></li>
    <li>“IP'yi uygula”dan sonra çıktıda <b>✔ Doğrulandı</b> satırını görün. Görmüyorsanız arayüz yanlış seçilmiştir.</li>
    <li>“Kartı bul” sekmesinde aramayı başlatın. Kart açılırken ilk 1-2 dakika cevap vermeyebilir.</li>
    <li>Vertiv'de SNMP kartta açık değilse cevap gelmez; “Cihaza IP ver” sekmesindeki Vertiv adımlarına bakın.</li>
    <li>Kart bulununca “Canlı izleme” ile değerleri görün ve UPS panelindeki değerlerle karşılaştırın.</li>
   </ol>
   <p class="muted" style="margin-top:12px">Kartı ya da kabloyu takıp çıkarmak UPS çıkışını etkilemez. Bu araç UPS'e hiçbir komut yazmaz.</p>
   <div id="ifaceTable"></div>
  </div>
 </div>
</section>

<!-- 2 KARTI BUL -->
<section class="tab" id="t-find">
 <div class="card" style="margin-bottom:14px">
  <h2>Kartın mevcut IP'sini bul (kartın ayarına dokunmadan)</h2>
  <p class="sub">Bilgisayar kablodan geçen paketleri dinler. Kartın kullandığı IP'yi ya da DHCP beklediğini görür. Ardından tek tıkla bilgisayarı kartın ağına alıp bağlanır. Kartta hiçbir ayar değişmez.</p>
  <div id="lNote"></div>
  <div class="row" style="align-items:flex-end;flex-wrap:wrap">
   <div style="flex:2;min-width:220px"><label>Kartın bağlı olduğu Ethernet arayüzü</label><select id="lIface"></select></div>
   <div style="min-width:120px"><label>Süre</label><select id="lSec"><option value="60">1 dakika</option><option value="120" selected>2 dakika</option><option value="240">4 dakika</option></select></div>
   <div style="min-width:150px"><label>Community adları</label><input id="lComm" value="public private"></div>
   <div style="flex:0 0 auto"><button class="b pri" id="lStart" style="margin-top:0">Dinlemeyi başlat</button><button class="b" id="lStop" style="margin-top:0" disabled>Durdur</button></div>
  </div>
  <div class="note warn" style="margin:12px 0 0"><b>Dinleme başlayınca kartın Ethernet kablosunu çıkarıp 5 saniye sonra yeniden takın.</b> Kartlar açılırken kendilerini ağa duyurur; sessiz bir kart başka türlü görünmeyebilir.</div>
  <div id="lRes" style="margin-top:12px"></div>
  <pre class="out" id="lOut">Dinleme kaydı burada görünecek.</pre>
 </div>
 <div class="grid">
  <div class="card">
   <h2>IP'yi biliyorsanız: SNMP ile ara</h2>
   <p class="sub">Verilen IP'lere ve/veya subnet'e SNMP sorusu gönderir; v1 ve v2c denenir. Bilgisayarın IP'si kartla aynı ağda olmalı.</p>
   <label>Denenecek IP'ler (boşluk veya virgülle)</label>
   <textarea id="fIps">172.17.16.16 169.254.24.7</textarea>
   <label>Subnet taraması (isteğe bağlı, en fazla /20)</label>
   <input id="fSubnet" placeholder="örnek 192.168.10.0/24">
   <label>Community adları</label>
   <input id="fComm" value="public private">
   <button class="b pri" id="fGo">Ara</button><span class="muted" id="fStat"></span>
  </div>
  <div class="card">
   <h2>Sonuçlar</h2>
   <div id="fRes" class="muted">Henüz arama yapılmadı.</div>
  </div>
 </div>
</section>

<!-- 3 KARTA IP VER -->
<section class="tab" id="t-ipset">
 <div class="card" style="margin-bottom:14px">
  <h2>CRAH · Carel pCOWeb kartı (MAC <span class="mono">00:0A:5C</span> ile başlıyorsa)</h2>
  <p class="sub">Bazı CRAH ve chiller'lar Carel pCO kontrolörü ve <b>pCOWeb</b> ağ kartıyla gelir. Kart fabrikadan <b>DHCP</b> ile gelir; IP verilmezse ağda sessiz kalabilir. Web arayüzü yönetici girişi <b>httpadmin / fhttpadmin</b>. BACnet IP, SNMP ve Modbus TCP aynı karttan açılır.</p>
  <ol class="steps">
   <li><b>Kartı bulmak (ayara dokunmadan):</b> Kartı bul → <b>Dinleme</b>. Kart DHCP istiyorsa “DHCP bekliyor” görünür; <b>Geçici IP ver ve bağlan</b> ile 192.168.10.2 verilir, sonra <a href="http://192.168.10.2/config/adminpage.html" target="_blank" rel="noopener">http://192.168.10.2/config/adminpage.html</a>.</li>
   <li><b>Fabrika IP'si ile açmak:</b> Kartın üzerindeki düğmeye basılı tutarken kontrolörü (pCO) yeniden enerjilendirin; LED'ler yanıp söndükten sonra bırakın. Kart o açılışta <b>172.16.0.1 / 255.255.0.0</b> ile açılır. Bilgisayara 1. sekmeden <b>172.16.0.2 / 255.255.0.0</b> verip <a href="http://172.16.0.1/config/adminpage.html" target="_blank" rel="noopener">http://172.16.0.1/config/adminpage.html</a> açın. Kontrolörü yeniden enerjilendirmek CRAH'ı kısa süre durdurur: yedek ünite çalışırken yapın.</li>
   <li><b>Statik IP:</b> yönetici sayfası → <b>Configuration → Network</b>: IP <b>10.50.15.x</b>, maske <b>255.255.252.0</b>, ağ geçidi <b>10.50.12.1</b>. Kaydedip kartı yeniden başlatın (düğmeye basmadan).</li>
   <li><b>Protokol:</b> yönetici sayfasında <b>BACnet</b> ayarlarından BACnet/IP'yi etkinleştirin. Sonra aşağıdaki <b>Bu IP'yi kontrol et</b> ile doğrulayın.</li>
  </ol>
  <p class="muted" style="margin:8px 0 0">Menü adları pCOWeb yazılım sürümüne göre değişebilir.</p>
 </div>
 <div class="card" style="margin-bottom:14px" id="macCard">
  <h2>MAC adresinden cihaz bul (CRAH, UPS kartı, gateway)</h2>
  <p class="sub">MAC'ini bildiğiniz cihazın şu an hangi IP'de olduğunu bulur. Alt ağdaki her adrese SNMP ve BACnet sorar, sonra bilgisayarın ARP tablosundan MAC'leri eşler; cihaz SNMP/BACnet'e cevap vermese bile ağdaysa bulunur. <b>Hiçbir ayar değiştirmez.</b> Aynı IP'yi kullanan kartları (ör. hepsi 169.254.24.7'de duran Unity kartları) ve DHCP bekleyenleri görmek için dinleme süresi verin (yönetici yetkisi gerekir; <code>baslat_mac.command</code> bunu sağlar).</p>
  <div class="row" style="align-items:flex-start;flex-wrap:wrap">
   <div style="flex:2;min-width:260px"><label>MAC listesi (her satıra bir tane, yanına ad yazılabilir)</label><textarea id="macList" rows="5" placeholder="CRAH-1 00:09:f5:12:34:56&#10;CRAH-2 00-09-F5-AB-CD-EF"></textarea></div>
   <div style="flex:1;min-width:180px"><label>Alt ağ(lar)</label><input id="macNet" value="10.50.12.0/22">
    <label style="margin-top:8px">Dinleme süresi (sn, 0 = kapalı)</label><input id="macListen" value="0">
    <p class="muted" style="margin:6px 0 0">Arayüz: Kartı bul'da seçili olan kullanılır.</p></div>
  </div>
  <div class="row" style="margin-top:6px"><div style="flex:0 0 auto"><button class="b pri" id="macGo">Ağda ara</button><button class="b" id="macStop">Durdur</button></div></div>
  <pre class="out" id="macOut">Sonuç burada görünecek.</pre>
  <h2 style="font-size:13px;margin-top:14px">IP'si olmayan karta DHCP ile IP ver (sadece listedeki MAC'ler)</h2>
  <p class="sub">Kart DHCP bekliyorsa (pCOWeb ve Unity fabrikadan böyle gelir) bilgisayar kısa süreliğine DHCP sunucusu olur ve <b>sadece yukarıdaki listedeki MAC'lere</b> IP verir; switch'teki diğer cihazlara cevap vermez. Bilgisayarın bu ağda bir IP'si olmalı (ör. 10.50.12.x / 255.255.252.0). Kart IP alınca web arayüzünden aynı IP'yi <b>statik</b> olarak kaydedin; DHCP kapanınca kalıcı olur. İstek 2 dakikada gelmezse kartın Ethernet kablosunu çıkarıp takın.</p>
  <div class="row" style="align-items:flex-end;flex-wrap:wrap">
   <div style="min-width:150px"><label>Verilecek ilk IP</label><input id="macOffer" value="10.50.15.21"></div>
   <div style="min-width:150px"><label>Maske</label><input id="macMask" value="255.255.252.0"></div>
   <div style="flex:0 0 auto"><button class="b pri" id="macDhcp">DHCP'yi başlat</button><button class="b" id="macDhcpStop">Durdur</button></div>
  </div>
  <pre class="out" id="macDhcpOut">DHCP kapalı.</pre>
 </div>
 <div class="card" style="margin-bottom:14px" id="crahCard">
  <h2>CRAH · Liebert PCW / iCOM (Unity ağ kartı)</h2>
  <p class="sub">CRAH'ın ağ tarafı iCOM kontrol kartının içindeki <b>Embedded Unity</b>'dir (Vertiv APM'deki Unity kartıyla aynı yazılım). Fabrikada kapalı gelebilir; açıksa DHCP bekler, DHCP bulamazsa yaklaşık 1 dakika sonra <b>169.254.24.7</b> adresine geçer. SNMP fabrikadan kapalı olduğu için “Kartı bul” onu göremez; aşağıdaki kontrol web ve BACnet'e de bakar.</p>
  <div class="note warn"><b>Önce bakın, sonra değiştirin.</b> iCOM ekranında <b>Service</b> menüsünü açın (servis parolası <b>5010</b>) → <b>BMS &amp; Teamwork Setup → BMS Setup → IntelliSlot Card Settings</b> → <b>Monitoring Protocol</b>. “Embedded” (ya da “Embedded &amp; IS V4”) yazıyorsa Unity açıktır, dokunmadan devam edin. Değilse ve değiştirecekseniz: <b>bu değişiklik iCOM'u yeniden başlatır ve ünite birkaç dakika soğutma yapmaz.</b> CRAH'ları tek tek, yedek üniteler çalışırken ve salon sorumlusuyla konuşarak yapın.</div>
  <div class="grid">
   <div>
    <h2 style="font-size:13px">Yol A · iCOM ekranından (bilgisayar gerekmez, önerilen)</h2>
    <ol class="steps">
     <li><b>Service</b> (5010) → <b>BMS &amp; Teamwork Setup → IS-Unity Setup → Configuration → Network → IPv4</b></li>
     <li>Mod: <b>Static</b>. IP: <b id="crahIpShow">10.50.15.x</b>, maske <b>255.255.252.0</b>, ağ geçidi <b>10.50.12.1</b></li>
     <li><b>Save → Close → Restart IS-Unity</b>. Kartın açılması ~3 dakika sürer.</li>
     <li>Kontrol: <b>IS-Unity Setup → Support → Active Networking</b> ekranında yeni IP görünmeli.</li>
     <li>BACnet: aynı <b>Configuration</b> altında <b>Protocols</b> (sürüme göre <b>BMS</b>) → <b>BACnet IP</b>'yi etkinleştirin. Menüde yoksa Yol B'deki web arayüzünden açın.</li>
    </ol>
   </div>
   <div>
    <h2 style="font-size:13px">Yol B · Bilgisayarı karta bağlayıp web arayüzünden</h2>
    <ol class="steps">
     <li>Bilgisayarı CRAH'ın ağ kablosuna <b>tek başına</b> bağlayın (switch üzerinden değil: switch'teki bütün CRAH'lar aynı 169.254.24.7'yi kullanır ve çakışır). Kablo iCOM kontrol kartındaki <b>P74</b> portuna gider; teamwork (U2U) kablosuna değil.</li>
     <li>Aşağıdaki <b>Bilgisayarı al ve CRAH'ı bul</b>'a basın: bilgisayar 169.254.24.1/16 olur, kart açılana kadar 2 dakika beklenir.</li>
     <li>Web arayüzü açılınca: <b>Liebert / Liebert</b> → <b>Communications → Network → IPv4</b> statik IP; <b>Protocols</b> → <b>BACnet IP</b> (isterseniz SNMP de) → kaydet, kartı yeniden başlat.</li>
    </ol>
    <p class="muted" style="margin:6px 0 0">Switch üzerinden yapmak isterseniz: aşağıdaki DHCP bölümü her karta ayrı geçici IP verir (192.168.10.2, .3, …). Liste <b>Kartı bul → dinleme</b> sekmesinde de MAC'leriyle görünür.</p>
   </div>
  </div>
  <div class="row" style="align-items:flex-end;flex-wrap:wrap;margin-top:6px">
   <div style="flex:0 0 auto"><button class="b pri" id="crahLink">Bilgisayarı al ve CRAH'ı bul (169.254.24.7)</button></div>
   <div style="min-width:160px"><label>Verilen statik IP (CRAH, chiller gateway'i, herhangi bir cihaz)</label><input id="crahIp" placeholder="10.50.15.x"></div>
   <div style="flex:0 0 auto"><button class="b" id="crahCheck">Bu IP'yi kontrol et</button><button class="b" id="crahStop">Durdur</button></div>
  </div>
  <p class="muted" style="margin:8px 0 0">“Bu IP'yi kontrol et” bilgisayarın IP'sine dokunmaz: statik IP verdikten sonra bilgisayar 10.50.x ağındayken kullanın. Web, SNMP, BACnet ve Modbus'tan hangisinin açık olduğunu gösterir.</p>
  <pre class="out" id="crahOut">Sonuç burada görünecek.</pre>
  <div id="crahLinks"></div>
 </div>
 <div class="card" style="margin-bottom:14px">
  <h2>Chiller · York / Johnson Controls (vidalı VSD chiller panosu)</h2>
  <p class="sub">Ekrandaki “FAULT HIST 01 … SYS 2 FAULT: SENSOR FAIL: LEVEL SENSOR” biçimi York'un YVAA / YCIV / YCAV / YVWA ailesinin kontrol paneline uyuyor. Model kesinleşince (kapak içindeki etiket) burası netleşir.</p>
  <div class="note warn"><b>Bu panelde Ethernet yok.</b> York kontrol kartının BMS bağlantısı <b>Port 1 (TB3), RS-485</b>'tir: BACnet MS/TP, Modbus RTU, N2 ya da YorkTalk. Yani IP <b>chiller'a değil</b>, panoya takılı ya da takılacak <b>ağ geçidine (gateway)</b> verilir. Chiller'a çekilen Ethernet kablosu panoda nereye giriyor, ona bakın.</div>
  <ol class="steps">
   <li><b>Panoda ne var?</b> TB3'e bağlı bir kart arayın: York <b>SC-EQ</b> haberleşme kartı, York <b>E-Link</b> gateway ya da RJ45 portlu üçüncü parti bir RS-485 → Ethernet dönüştürücü (Modbus gateway veya BACnet router). Fotoğrafını çekin.</li>
   <li><b>Gateway varsa:</b> IP'si gateway'in kendi web arayüzünden ya da ayar yazılımından verilir (marka belli olunca adımları yazarım). Sonra yukarıdaki <b>Bu IP'yi kontrol et</b> ile bakın: <b>BACnet</b> açık çıkarsa 6. sekmede taratıp ekleyin; <b>Modbus TCP 502</b> açık çıkarsa <code>python3 modbus.py &lt;IP&gt; --find-unit</code> ile chiller'ın adresini bulun.</li>
   <li><b>Hiçbir şey yoksa:</b> bir RS-485 → Ethernet gateway gerekir. Chiller'ın Port 1 protokolü panelden seçilir (York YVAA'da <b>PROGRAM</b> tuşu, parola <b>5255</b>, sonra Port 1 ayarları): Modbus RTU seçilirse Modbus TCP gateway, BACnet MS/TP seçilirse BACnet IP router kullanılır.</li>
  </ol>
  <p class="muted" style="margin:10px 0 0">Chiller panelinde ağ/haberleşme dışındaki hiçbir ayara dokunmayın; port ayarını da mümkünse chiller'ın servis firmasıyla birlikte değiştirin.</p>
 </div>
 <div class="card" style="margin-bottom:14px">
  <h2>Vertiv Liebert (IntelliSlot Unity kartı)</h2>
  <p class="sub">Unity kartının IP ve SNMP ayarları web arayüzünden yapılır. Seri konsol ve DHCP bölümleri MGE Galaxy kartı içindir.</p>
  <ol class="steps">
   <li>1. sekmede bilgisayara <b>169.254.24.1 / 255.255.0.0</b> verin ve kartın açılması için yaklaşık 1 dakika bekleyin.</li>
   <li>Kartın web arayüzünü <b>https</b> ile açın: <a href="https://169.254.24.7/" target="_blank" rel="noopener">https://169.254.24.7</a> (DHCP ile IP verdiyseniz o IP). Yeni firmware'lerde web arayüzü sadece HTTPS'dir; sertifika uyarısında "Gelişmiş → Devam et" deyin. Ayar değiştirmek için <b>Edit</b>'e basınca varsayılan kullanıcı ve parola <b>Liebert / Liebert</b>.</li>
   <li><b>Communications → Protocols</b> bölümünden <b>SNMP</b>'yi etkinleştirin (DP kartında aynı anda iki protokol seçilebilir).</li>
   <li><b>SNMP → SNMPv1 Access</b> (v1/v2c erişim listesi) bölümüne bilgisayarınızın IP'sini (<b>169.254.24.1</b>) ekleyin ve community adını (örneğin <b>public</b>) okuma yetkisiyle tanımlayın.</li>
   <li>Kartın IP ayarını değiştirmeniz gerekmez. Kalıcı statik IP, asıl sistem kurulurken ağ planına göre verilebilir.</li>
   <li>Kaydedip 2. sekmede <b>169.254.24.7</b> için aramayı tekrarlayın. Kart bulununca izleme otomatik olarak standart UPS-MIB profiliyle çalışır.</li>
  </ol>
  <p class="muted" style="margin:10px 0 0">Menü adları kartın firmware sürümüne göre biraz farklı olabilir. Varsayılan parolayı ilk girişte değiştirmeniz önerilir.</p>
 </div>
 <div class="note info"><b>APC NMC2 kartı (AP9630/31/35):</b> Bu kartın yedek IP'si yoktur, varsayılan olarak sadece DHCP ile IP alır. Bilgisayara 192.168.10.1/24 verip aşağıdaki <b>DHCP</b> bölümünü başlatın; kayıtta "(APC NMC kartı)" yazan satırı görünce kart IP almıştır. Web girişi <b>apc / apc</b>. SNMP, kartın web arayüzünde Configuration → Network → SNMPv1 altında açılır ve community tanımlanır.</div>
 <div class="note info"><b>Kartın ayarlarına dokunmak istemiyorsanız</b> seri konsolda sadece <b>Mevcut ayarları oku</b>'yu kullanın; kartın IP'sini gösterir ve hiçbir şey yazmaz. DHCP ile verilen IP de geçicidir, kartın kayıtlı ayarını değiştirmez.</div>
 <div class="note info"><b>MGE Galaxy 5000 / 7000 (MGE kartı) için hangisini seçmeliyim?</b> Kartın seri kablosu ve bir USB-RS232 adaptörünüz varsa <b>seri konsol</b> en güvenilir yoldur: mevcut ayarı okur ve kalıcı statik IP yazar. Seri kablo yoksa <b>DHCP</b> ile karta geçici bir IP verip ardından web arayüzünden (kullanıcı ve parola MGEUPS) kalıcı IP girebilirsiniz.</div>
 <div class="grid">
  <div class="card">
   <h2>Seri konsol (RS232, 9600-8N1)</h2>
   <p class="sub">Kartın <b>Settings/Sensor</b> portuna bağlanın. “UPS data” portuna değil.</p>
   <div id="serNote"></div>
   <label>Seri port <button class="link" id="serRefresh">yenile</button></label>
   <select id="serPort"></select>
   <button class="b" id="serRead">Mevcut ayarları oku</button>
   <div class="row"><div><label>Kartın yeni IP'si</label><input id="serIp" value="192.168.10.2"></div>
   <div><label>Maske</label><input id="serMask" value="255.255.255.0"></div>
   <div><label>Gateway</label><input id="serGw" value="0.0.0.0"></div></div>
   <label class="chk"><input type="checkbox" id="serRestart" checked> Yazdıktan sonra ağ kartını yeniden başlat (UPS etkilenmez)</label>
   <button class="b pri" id="serSet">Statik IP yaz</button><button class="b danger" id="serFactory">Fabrika ayarlarına döndür</button>
   <pre class="out" id="serOut">Konsol çıktısı burada görünecek.</pre>
  </div>
  <div class="card">
   <h2>DHCP ile geçici IP ver</h2>
   <p class="sub">Kart varsayılan olarak DHCP modundadır. Bilgisayar kısa süreliğine DHCP sunucusu olur ve karta IP verir.</p>
   <div class="row"><div><label>Bilgisayarın IP'si (1. sekmede verilen)</label><input id="dServer" value="192.168.10.1"></div>
   <div><label>Karta verilecek IP</label><input id="dOffer" value="192.168.10.2"></div></div>
   <div class="row"><div><label>Maske</label><input id="dMask" value="255.255.255.0"></div>
   <div><label>Arayüz (Mac/Linux, örnek en7)</label><input id="dIface" placeholder="isteğe bağlı"></div></div>
   <button class="b pri" id="dStart">DHCP'yi başlat</button><button class="b" id="dStop" disabled>Durdur</button>
   <p class="muted" style="margin:10px 0 0">İsteği hızlandırmak için kartın Ethernet kablosunu çıkarıp yeniden takın. MGE kartlarının MAC adresi 00:06:23 ile başlar.</p>
   <pre class="out" id="dOut">Kayıt burada görünecek.</pre>
  </div>
 </div>
</section>

<!-- 4 CANLI IZLEME -->
<section class="tab" id="t-live">
 <div class="card">
  <div class="row" style="align-items:flex-end;flex-wrap:wrap">
   <div style="flex:2;min-width:150px"><label>Kartın IP'si</label><input id="mHost" placeholder="örnek 192.168.10.2"></div>
   <div style="min-width:110px"><label>Community</label><input id="mComm" value="public"></div>
   <div style="min-width:90px"><label>SNMP sürümü</label><select id="mVer"><option value="1">v1</option><option value="2c">v2c</option></select></div>
   <div style="min-width:90px"><label>Aralık (sn)</label><input id="mInt" type="number" min="1" value="5"></div>
   <div style="flex:0 0 auto"><label class="chk" style="margin-bottom:8px"><input type="checkbox" id="mCsv" checked> CSV kaydet</label></div>
   <div style="flex:0 0 auto"><button class="b pri" id="mStart" style="margin-top:0">Başlat</button><button class="b" id="mStop" style="margin-top:0">Durdur</button></div>
  </div>
  <div class="statusbar" style="margin-top:12px"><div class="dot" id="mDot"></div><span id="mStat">İzleme kapalı.</span><span class="muted" id="mMeta"></span><a id="mCsvLink" href="/api/csv" style="display:none">CSV indir</a></div>
 </div>
 <div class="kpis" id="mKpi"></div>
 <div class="card" style="margin-bottom:14px"><h2>Aktif alarmlar <span class="muted" id="mAlT" style="font-weight:400"></span></h2><div id="mAl"><span class="muted">İzleme başlayınca UPS'in bildirdiği alarmlar burada adlarıyla görünür.</span></div></div>
 <div class="grid" style="margin-bottom:14px">
  <div class="card"><h2>Son 1 saat</h2><canvas id="mChart"></canvas><div class="legend" id="mLegend"></div></div>
  <div class="card"><h2>Olaylar</h2><div class="ev" id="mEv"><span class="muted">Olay yok.</span></div></div>
 </div>
 <div class="groups" id="mGroups"></div>
</section>

<!-- 5 HAM VERI -->
<section class="tab" id="t-raw">
 <div class="card">
  <div class="row" style="align-items:flex-end;flex-wrap:wrap">
   <div style="min-width:150px"><label>Kartın IP'si</label><input id="wHost"></div>
   <div style="min-width:110px"><label>Community</label><input id="wComm" value="public"></div>
   <div style="min-width:90px"><label>Sürüm</label><select id="wVer"><option value="1">v1</option><option value="2c">v2c</option></select></div>
   <div style="flex:2;min-width:220px"><label>OID dalı</label><input id="wOid" value="1.3.6.1.4.1.705.1"></div>
   <div style="flex:0 0 auto"><button class="b pri" id="wGo" style="margin-top:0">Oku</button><button class="b" id="wSave" style="margin-top:0" disabled>TXT indir</button></div>
  </div>
  <div class="preset" id="wPresets">
   <button data-o="1.3.6.1.4.1.705.1">MGE UPS (tümü)</button><button data-o="1.3.6.1.4.1.705.1.1">Kimlik</button>
   <button data-o="1.3.6.1.4.1.705.1.5">Akü</button><button data-o="1.3.6.1.4.1.705.1.6">Giriş</button>
   <button data-o="1.3.6.1.4.1.705.1.7">Çıkış</button><button data-o="1.3.6.1.4.1.705.1.8">Ortam</button>
   <button data-o="1.3.6.1.2.1.1">Sistem (MIB-II)</button><button data-o="1.3.6.1.2.1.33">Standart UPS-MIB</button>
   <button data-o="1.3.6.1.4.1.476">Vertiv / Liebert (LGP)</button>
   <button data-o="1.3.6.1.4.1.318.1.1.1">APC PowerNet UPS</button><button data-o="1.3.6.1.4.1.318.1.1.1.9">APC 3 faz tabloları</button>
  </div>
  <label>Filtre</label><input id="wFilter" placeholder="OID, değer veya etiket içinde ara">
  <p class="muted" id="wStat" style="margin:10px 0 0">Profil dosyasında karşılığı olan OID'ler etiketle gösterilir. Profilde olmayan ama işe yarayan değerleri buradan bulabilirsiniz.</p>
  <div id="wRes" style="margin-top:10px;max-height:560px;overflow:auto"></div>
 </div>
</section>
<!-- 6 TUM CIHAZLAR -->
<section class="tab" id="t-all">
 <div class="card" style="margin-bottom:14px">
  <div class="row" style="align-items:flex-end;flex-wrap:wrap">
   <div style="flex:0 0 auto"><button class="b pri" id="aStart" style="margin-top:0">İzlemeyi başlat</button><button class="b" id="aStop" style="margin-top:0">Durdur</button></div>
   <div style="flex:0 0 110px"><label>Aralık (sn)</label><input id="aInt" type="number" min="2" value="10"></div>
   <div class="statusbar" style="flex:3"><div class="dot" id="aDot"></div><span id="aStat">İzleme kapalı.</span></div>
  </div>
  <div class="kpis" id="aSum" style="margin-bottom:0"></div>
 </div>
 <div id="aCards"></div>
 <div class="card" id="aDetail" style="display:none;margin-bottom:14px"></div>

 <div class="grid" style="margin-bottom:14px">
  <div class="card">
   <h2>Ağ taraması</h2>
   <p class="sub">Seçilen protokollerle SNMP, BACnet veya Modbus TCP sorgulanır. Hiçbir cihazın ayarı değişmez. Bulunanları işaretleyip listeye ekleyin.</p>
   <div class="row"><div style="flex:2"><label>Alt ağ</label><input id="sNet" value="10.50.12.0/22"></div><div><label>SNMP community</label><input id="sComm" value="public"></div></div>
   <label>Ek IP'ler (isteğe bağlı)</label><input id="sIps" placeholder="10.50.15.30, 10.50.15.31">
   <div class="row tight"><label class="chk"><input type="checkbox" id="sSnmp" checked> SNMP (UPS, bazı CRAH)</label><label class="chk"><input type="checkbox" id="sBac" checked> BACnet (CRAH, chiller)</label><label class="chk"><input type="checkbox" id="sMod"> Modbus TCP (502)</label></div>
   <button class="b pri" id="sGo">Tara</button>
   <pre class="out" id="sOut" style="min-height:0;max-height:120px"></pre>
  </div>
  <div class="card">
   <h2>Bilgisayar bu ağda mı?</h2>
   <p class="sub">Tarama ve izleme için bilgisayarın cihazlarla aynı ağda olması gerekir. Sizin planınızda: IP <b>10.50.12.x</b> ya da <b>10.50.15.x</b> (cihazlara verilmemiş bir adres), maske <b>255.255.252.0</b>, ağ geçidi <b>10.50.12.1</b>. 1. sekmeden verebilirsiniz.</p>
   <p class="sub"><b>Hangi protokol?</b> UPS'ler SNMP ile, Liebert PCW (iCOM) CRAH'lar ve chiller'lar BACnet ile eklenir. CRAH'ta BACnet'in açılması gerekir: iCOM servis menüsü → BMS / Network ayarı, ya da Unity kartın web arayüzü → Protocols → BACnet IP.</p>
  </div>
 </div>
 <div class="card" id="sResCard" style="display:none;margin-bottom:14px"><h2>Bulunan cihazlar</h2><div id="sRes"></div></div>

 <div class="card">
  <h2>Cihaz listesi <span class="muted" id="dlFile" style="font-weight:400;font-size:12px"></span></h2>
  <p class="sub">Ad, tür ve konum serbestçe düzenlenebilir. Değişiklikler <b>Kaydet</b>'e basınca dosyaya yazılır; izleme açıksa yeni listeyle yeniden başlar.</p>
  <div id="dlTable" style="overflow-x:auto"></div>
  <button class="b" id="dlAddS">+ SNMP cihazı ekle</button><button class="b" id="dlAddB">+ BACnet cihazı ekle</button><button class="b" id="dlAddM">+ Modbus cihazı ekle</button><button class="b pri" id="dlSave">Kaydet</button><span class="muted" id="dlMsg"></span>
 </div>
</section>
</main></div></div>
<div class="dscrim" id="dScrim"></div>
<aside class="drawer" id="drawer"><div class="dhd"><div style="flex:1;min-width:0"><h2 id="drT"></h2><div class="sub" id="drS"></div></div><span id="drP"></span><button class="iconbtn" id="drX" title="Kapat"><svg viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></svg></button></div><div class="dbd" id="drB"></div></aside>

<script>
let AL_VIEW=localStorage.getItem('alView')||'grp', AL_GRP=localStorage.getItem('alGrp')!=='0';

const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
async function api(path,body){
  const o=body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-Galaxy':'1'},body:JSON.stringify(body)};
  const r=await fetch(path,o); try{return await r.json()}catch(e){return {ok:false,error:'Sunucu cevabı okunamadı ('+r.status+')'}}
}
let SYS=null, KPI=[];
$$('#nav button').forEach(b=>b.onclick=()=>show(b.dataset.t));
const TITLES={notify:'Bildirimler',dash:'İzleme',alarms:'Alarmlar ve kayıtlar',all:'Cihaz listesi ve tarama',live:'Tek UPS canlı izleme',raw:'Ham veri (SNMP)',find:'Kartı bul',ipset:'Cihaza IP ver',pc:'Bilgisayar ve ağ ayarı'};
function show(t){$$('#nav button').forEach(b=>b.classList.toggle('on',b.dataset.t===t));$$('.tab').forEach(x=>x.classList.toggle('on',x.id==='t-'+t));
  $('#pageTitle').textContent=TITLES[t]||''; if(innerWidth<=900)$('#app').classList.remove('open'); scrollTo(0,0);
  if(t==='notify'&&typeof loadNotify==='function')loadNotify(); if(t==='dash'&&typeof renderDash==='function')renderDash(); if(t==='alarms'&&typeof renderAlarms==='function')renderAlarms(); if(t==='all'&&typeof tickFleet==='function')tickFleet()}

async function loadSys(){
  SYS=await api('/api/sysinfo'); KPI=SYS.kpi||[];
  const osName={mac:'macOS',windows:'Windows',linux:'Linux'}[SYS.os]||SYS.os;
  $('#badges').innerHTML=`<span class="badge">${osName} · Python ${esc(SYS.python)}</span>`+
   `<span class="badge ${SYS.admin?'ok':'warn'}">${SYS.admin?'Yönetici yetkisi var':'Yönetici yetkisi yok'}</span>`+
   `<span class="badge ${SYS.pyserial?'ok':'warn'}">${SYS.pyserial?'Seri port desteği hazır':'pyserial kurulu değil'}</span>`;
  $('#adminNote').innerHTML=SYS.admin?'':`<div class="note warn"><b>Yönetici yetkisi yok.</b> “IP'yi uygula” ve “DHCP” çalışmaz; arama, seri konsol ve izleme çalışır. Yetkiyle açmak için ${SYS.os==='windows'?'terminali <b>Yönetici olarak çalıştır</b> ile açıp <code>python galaxy_gui.py</code>':'<code>sudo python3 galaxy_gui.py</code>'} kullanın. İsterseniz bilgisayarın IP'sini işletim sisteminin ağ ayarlarından elle de verebilirsiniz.</div>`;
  const ifs=SYS.interfaces||[];
  $('#pcIface').innerHTML=ifs.length?ifs.map(i=>{
    const val=SYS.os==='mac'?i.name:i.name; const extra=[i.device!==i.name?i.device:'',i.ip,i.state,i.wifi?'Wi-Fi':''].filter(Boolean).join(' · ');
    return `<option value="${esc(val)}" data-dev="${esc(i.device)}">${esc(i.name)}${extra?' ('+esc(extra)+')':''}</option>`}).join(''):'<option value="">Arayüz bulunamadı, elle yazın</option>';
  const eth=ifs.find(i=>!i.wifi && /ethernet|lan|usb|thunderbolt|en\d|eth|enp/i.test(i.name+' '+i.device));
  if(eth){$('#pcIface').value=eth.name; if(SYS.os!=='windows')$('#dIface').placeholder='örnek '+eth.device;}
  $('#ifaceTable').innerHTML=ifs.length?`<h2 style="margin-top:16px">Bulunan arayüzler</h2><table><tr><th>Ad</th><th>Cihaz</th><th>IP</th></tr>${ifs.map(i=>`<tr><td>${esc(i.name)}${i.wifi?' <span class="muted">(Wi-Fi)</span>':''}</td><td class="mono">${esc(i.device)}</td><td class="mono">${esc(i.ip||'-')}</td></tr>`).join('')}</table>`:'';
  fillSerial(); fillListenIfaces(); if(SYS.dhcp_job){dhcpOn(true);follow(SYS.dhcp_job,'#dOut',()=>dhcpOn(false))}
}
function fillSerial(){
  $('#serNote').innerHTML=SYS.pyserial?'':`<div class="note warn">Seri port için <b>pyserial</b> gerekli. Terminalde <code>${SYS.os==='windows'?'pip install pyserial':'pip3 install pyserial'}</code> çalıştırıp arayüzü yeniden başlatın.</div>`;
  const ps=SYS.serial_ports||[];
  $('#serPort').innerHTML=ps.length?ps.map(p=>`<option value="${esc(p.device)}">${esc(p.device)} ${p.desc?'— '+esc(p.desc):''}</option>`).join(''):'<option value="">Seri port bulunamadı</option>';
  const usb=ps.find(p=>/usb|serial|uart|ftdi|ch34|pl2303/i.test(p.device+p.desc)); if(usb)$('#serPort').value=usb.device;
}
$('#serRefresh').onclick=async()=>{SYS=await api('/api/sysinfo');fillSerial()};

// 1 - PC IP
$$('#t-pc .preset button').forEach(b=>b.onclick=()=>{$('#pcIp').value=b.dataset.ip;$('#pcMask').value=b.dataset.m});
const iface=()=>$('#pcIfaceManual').value.trim()||$('#pcIface').value;
$('#pcApply').onclick=async()=>{ $('#pcOut').textContent='Uygulanıyor...'; const r=await api('/api/pcip',{ip:$('#pcIp').value.trim(),mask:$('#pcMask').value.trim(),iface:iface()});
  $('#pcOut').textContent=r.output||r.error; if(r.ok){$('#dServer').value=$('#pcIp').value.trim(); setTimeout(loadSys,1500)}};
$('#pcRevert').onclick=async()=>{ const r=await api('/api/pcip',{revert:true,iface:iface()}); $('#pcOut').textContent=r.output||r.error; setTimeout(loadSys,1500)};

// 2 - FIND
$('#fGo').onclick=async()=>{
  $('#fGo').disabled=true; $('#fStat').textContent='  aranıyor...'; $('#fRes').innerHTML='<span class="muted">Aranıyor...</span>';
  const r=await api('/api/find',{ips:$('#fIps').value,subnet:$('#fSubnet').value,communities:$('#fComm').value});
  $('#fGo').disabled=false; $('#fStat').textContent='';
  if(!r.ok){$('#fRes').innerHTML=`<div class="note bad">${esc(r.error)}</div>`;return}
  if(!r.found.length){$('#fRes').innerHTML=`<div class="note warn"><b>${r.tried} adres denendi, cevap gelmedi.</b><ol class="steps"><li>Bilgisayarın IP'si kartla aynı subnet'te mi? (1. sekme)</li><li>Kartın Ethernet ışığı yanıyor mu?</li><li>Community adı doğru mu? Vertiv'de kartın SNMP erişim listesinde bilgisayarınızın IP'si var mı?</li><li>Kart DHCP bekliyor olabilir: 1-2 dakika bekleyip tekrar deneyin ya da 3. sekmeden DHCP ile IP verin.</li></ol></div>`;return}
  $('#fRes').innerHTML=`<table><tr><th>IP</th><th>Üretici</th><th>Community</th><th>Sürüm</th><th>Kart</th><th></th></tr>`+r.found.map(f=>`<tr><td class="mono">${esc(f.ip)}</td><td>${esc(f.vendor||'-')}</td><td>${esc(f.community)}</td><td>v${esc(f.version)}</td><td>${esc(f.descr)}</td><td><button class="b pri" style="margin:0" data-ip="${esc(f.ip)}" data-c="${esc(f.community)}" data-v="${esc(f.version)}">İzle</button></td></tr>`).join('')+'</table>';
  $$('#fRes button').forEach(b=>b.onclick=()=>{ $('#mHost').value=b.dataset.ip;$('#mComm').value=b.dataset.c;$('#mVer').value=b.dataset.v;
    $('#wHost').value=b.dataset.ip;$('#wComm').value=b.dataset.c;$('#wVer').value=b.dataset.v; show('live'); startMon()});
};

// DINLEME
function fillListenIfaces(){ const ifs=(SYS&&SYS.interfaces)||[];
  $('#lIface').innerHTML=ifs.length?ifs.map(i=>`<option value="${esc(i.device)}" data-svc="${esc(i.name)}">${esc(i.name)} (${esc(i.device)})${i.ip?' · '+esc(i.ip):''}${i.wifi?' · Wi-Fi':''}</option>`).join(''):'<option value="">Arayüz bulunamadı</option>';
  const eth=ifs.find(i=>!i.wifi && /ethernet|lan|usb|thunderbolt|en\d|eth|enp/i.test(i.name+' '+i.device)); if(eth)$('#lIface').value=eth.device;
  $('#lNote').innerHTML=SYS.os==='windows'?'<div class="note warn">Windows\'ta dinleme için Wireshark (Npcap) gerekir. Bunun yerine 3. sekmedeki DHCP\'yi başlatın; DHCP bekleyen kartlar orada görünür. IP\'si olan kartlar için kartın IP\'sini web arayüzünden ya da etiketinden öğrenin.</div>':'';
  if(SYS.os==='windows'){$('#lStart').disabled=true}}
let lTimer=null;
$('#lStart').onclick=async()=>{ $('#lOut').textContent='Başlatılıyor...'; $('#lRes').innerHTML='';
  const r=await api('/api/listen/start',{device:$('#lIface').value,seconds:+$('#lSec').value});
  if(!r.ok){$('#lOut').textContent=r.error;return}
  $('#lStart').disabled=true;$('#lStop').disabled=false;
  follow(r.job,'#lOut',()=>{$('#lStart').disabled=false;$('#lStop').disabled=true;clearInterval(lTimer);renderListen()});
  clearInterval(lTimer); lTimer=setInterval(renderListen,1500)};
$('#lStop').onclick=()=>api('/api/listen/stop',{});
async function renderListen(){ const d=await api('/api/listen'); const ds=d.devices||[];
  if(!ds.length){$('#lRes').innerHTML=d.running?'<span class="muted">Henüz karttan paket gelmedi...</span>':'<div class="note warn"><b>Dinleme süresince karttan hiç paket gelmedi.</b> Kart büyük ihtimalle statik IP\'li ve sessiz duruyor ya da kartın ağ tarafı çalışmıyor. MGE kartlarında 3. sekmedeki seri konsoldan <b>Mevcut ayarları oku</b> kartın IP\'sini hiçbir şey yazmadan gösterir. Kart daha önce bir switch\'e bağlıysa, IP\'si switch\'in ARP/MAC tablosunda ya da IP planında da bulunabilir.</div>';return}
  $('#lRes').innerHTML=`<table><tr><th>MAC</th><th>Üretici</th><th>Durum</th><th>Kartın IP'si</th><th>Bilgisayara verilecek</th><th></th></tr>`+ds.map((x,i)=>{
    let st, act='';
    if(x.state==='ip'){st='IP\'si var'; act=`<button class="b pri" style="margin:0" data-i="${i}" data-a="connect">Bu ağa geç ve bağlan</button>`}
    else if(x.state==='dhcp'){st='<b>DHCP bekliyor</b> (kayıtlı IP yok)'; act=`<button class="b pri" style="margin:0" data-i="${i}" data-a="dhcp">Geçici IP ver ve bağlan</button>`}
    else st='<span class="muted">IPv4 trafiği yok</span>';
    return `<tr><td class="mono">${esc(x.mac)}</td><td>${esc(x.vendor||'-')}</td><td>${st}</td><td class="mono">${esc(x.card_ip||'-')}</td><td class="mono">${x.pc_ip?esc(x.pc_ip+' / '+x.pc_mask):'-'}</td><td>${act}</td></tr>`}).join('')+'</table>';
  $$('#lRes button').forEach(b=>b.onclick=()=>{const x=ds[+b.dataset.i]; b.dataset.a==='connect'?connectTo(x):dhcpTo(x)})}
function svcName(){const o=$('#lIface').selectedOptions[0]; return o?o.dataset.svc:''}
async function connectTo(x){ $('#lOut').textContent=`Bilgisayar ${x.pc_ip}/${x.pc_mask} adresine alınıyor ve ${x.card_ip} aranıyor...`;
  const r=await api('/api/connect',{card_ip:x.card_ip,pc_ip:x.pc_ip,mask:x.pc_mask,iface:svcName(),device:$('#lIface').value,communities:$('#lComm').value});
  $('#lOut').textContent=(r.log?r.log+'\n\n':'')+(r.ok?`✔ Kart bulundu: ${r.found.ip} · ${r.found.vendor||''} · community ${r.found.community} · v${r.found.version}`:'✖ '+r.error+`\nWeb arayüzü: https://${x.card_ip}/  (açılmazsa http://${x.card_ip}/)\nVertiv Unity kartlarında web arayüzü varsayılan olarak sadece HTTPS'dir; tarayıcının sertifika uyarısında "Gelişmiş → Devam et" deyin.`);
  if(r.ok)goMonitor(r.found)}
function goMonitor(f){ $('#mHost').value=f.ip;$('#mComm').value=f.community;$('#mVer').value=f.version;
  $('#wHost').value=f.ip;$('#wComm').value=f.community;$('#wVer').value=f.version; show('live'); startMon()}
async function dhcpTo(x){
  if(!confirm('Kart DHCP bekliyor. Bilgisayar 192.168.10.1/24 adresine alınacak ve karta geçici olarak 192.168.10.2 verilecek.\n\nKartın kayıtlı ayarları değişmez; kablo çekilince geçici IP biter.\n\nDevam edilsin mi?'))return;
  $('#lOut').textContent='Bilgisayara 192.168.10.1 veriliyor...';
  const p=await api('/api/pcip',{ip:'192.168.10.1',mask:'255.255.255.0',iface:svcName()});
  $('#lOut').textContent=p.output||p.error; if(!p.ok)return;
  const r=await api('/api/dhcp/start',{server_ip:'192.168.10.1',offer_ip:'192.168.10.2',mask:'255.255.255.0',iface:$('#lIface').value});
  if(!r.ok&&!/zaten/.test(r.error||'')){$('#lOut').textContent+='\n'+r.error;return}
  dhcpOn(true); $('#lOut').textContent+='\nDHCP başladı. Kart IP alınca otomatik bağlanılacak (kablo çıkarıp takmak hızlandırır)...\n';
  const jid=r.job||SYS.dhcp_job; let since=0; const t=setInterval(async()=>{ const j=await api('/api/job/'+jid+'?since='+since); since=j.len||since;
    if(j.text)$('#lOut').textContent+=j.text;
    if(/Kart IP aldi/.test($('#lOut').textContent)){clearInterval(t);
      const c=await api('/api/connect',{card_ip:'192.168.10.2',pc_ip:'192.168.10.1',mask:'255.255.255.0',skip_pcip:true,communities:$('#lComm').value});
      $('#lOut').textContent+='\n'+(c.ok?`✔ Kart bulundu: ${c.found.vendor||''} · community ${c.found.community}`:'✖ '+c.error+'\nWeb arayüzü: https://192.168.10.2/  (açılmazsa http://192.168.10.2/)\nVertiv Unity kartlarında web arayüzü varsayılan olarak sadece HTTPS\'dir.');
      if(c.ok)goMonitor(c.found)}
    if(j.done)clearInterval(t)},1000)}

// iş takibi (seri, dhcp)
function follow(id,sel,onDone){ let since=0, first=true; const el=$(sel);
  const t=setInterval(async()=>{ const r=await api('/api/job/'+id+'?since='+since); if(r.error){clearInterval(t);return}
    if(first){el.textContent='';first=false} if(r.text){el.textContent+=r.text; el.scrollTop=el.scrollHeight} since=r.len;
    if(r.done){clearInterval(t); el.textContent+=(r.ok?'\n✔ Bitti.':'\n✖ İşlem başarısız.'); el.scrollTop=el.scrollHeight; onDone&&onDone(r)}},600)}

// 3 - SERIAL
function serBusy(b){['#serRead','#serSet','#serFactory'].forEach(s=>$(s).disabled=b)}
async function serial(action,extra){ serBusy(true); $('#serOut').textContent='Başlatılıyor...';
  const r=await api('/api/serial',Object.assign({port:$('#serPort').value,action},extra||{}));
  if(!r.ok){$('#serOut').textContent=r.error;serBusy(false);return} follow(r.job,'#serOut',()=>serBusy(false))}
$('#serRead').onclick=()=>serial('read');
$('#serSet').onclick=()=>{ const ip=$('#serIp').value.trim(),m=$('#serMask').value.trim(),gw=$('#serGw').value.trim(),rs=$('#serRestart').checked;
  if(!confirm(`Karta şu ayarlar yazılacak:\n\nIP: ${ip}\nMaske: ${m}\nGateway: ${gw}\nDHCP: kapalı\n${rs?'\nArdından ağ kartı yeniden başlatılacak (~1 dk). UPS çalışmaya devam eder.':''}\n\nDevam edilsin mi?`))return;
  serial('set',{ip,mask:m,gw,restart:rs}); $('#mHost').value=ip; $('#wHost').value=ip};
$('#serFactory').onclick=()=>{ if(!confirm('Kart fabrika ayarlarına döndürülecek.\n\nAğ ayarları ve kartın diğer ayarları (SNMP, kullanıcılar vb.) sıfırlanabilir. Kart yeniden DHCP moduna geçer.\n\nEmin misiniz?'))return; serial('factory')};

// 3 - DHCP
function dhcpOn(on){$('#dStart').disabled=on;$('#dStop').disabled=!on}
$('#dStart').onclick=async()=>{ $('#dOut').textContent='Başlatılıyor...';
  const r=await api('/api/dhcp/start',{server_ip:$('#dServer').value.trim(),offer_ip:$('#dOffer').value.trim(),mask:$('#dMask').value.trim(),iface:$('#dIface').value.trim()});
  if(!r.ok){$('#dOut').textContent=r.error;return} dhcpOn(true); $('#mHost').value=$('#dOffer').value.trim(); $('#wHost').value=$('#dOffer').value.trim();
  follow(r.job,'#dOut',()=>dhcpOn(false))};
$('#dStop').onclick=()=>api('/api/dhcp/stop',{});

// 4 - LIVE
const COLORS=['#0a66c2','#e36209','#8250df','#1a7f37'];
async function startMon(){ const host=$('#mHost').value.trim(); if(!host){alert('Kartın IP adresini yazın.');return}
  const r=await api('/api/monitor/start',{host,community:$('#mComm').value.trim(),version:$('#mVer').value,interval:+$('#mInt').value||5,csv:$('#mCsv').checked});
  if(!r.ok)alert(r.error); $('#wHost').value||($('#wHost').value=host)}
$('#mStart').onclick=startMon; $('#mStop').onclick=()=>api('/api/monitor/stop',{});
async function tickMon(){ const d=await api('/api/monitor');
  $('#mDot').className='dot '+(!d.running?'':d.ok?'ok':'bad');
  $('#mStat').textContent=!d.running?(d.cfg?'İzleme durdu.':'İzleme kapalı.'):d.ok?`Bağlı · ${d.cfg.host} · son okuma ${d.time}`:(d.error?'İLETİŞİM YOK: '+d.error:'Bağlanıyor...');
  $('#mMeta').textContent=d.cfg?`  ${d.profile?'Profil: '+d.profile.name+(d.profile.vendor?' · '+d.profile.vendor:'')+' · ':''}${d.polls} okuma · her ${d.cfg.interval} sn${d.unsupported?' · '+d.unsupported+' OID desteklenmiyor':''}`:'';
  KPI=d.kpi&&d.kpi.length?d.kpi:KPI;
  $('#mCsvLink').style.display=d.csv?'':'none';
  const rows=d.rows||[];
  const al=d.alarms||[];
  $('#mAlT').textContent=d.alarm_time?'· son kontrol '+d.alarm_time:'';
  $('#mAl').innerHTML=!d.alarm_time?'<span class="muted">İzleme başlayınca UPS\'in bildirdiği alarmlar burada adlarıyla görünür.</span>':
    al.length?`<table><tr><th>Alarm</th><th>Ne zamandır</th><th>Kaynak</th></tr>${al.map(a=>`<tr><td class="alarm">${esc(a.name)}</td><td>${esc(a.since||'-')}</td><td class="muted" title="${esc(a.oid)}">${esc(a.source)}</td></tr>`).join('')}</table>`:
    '<span style="color:var(--ok)">✔ Aktif alarm yok.</span>';
  $('#mKpi').innerHTML=KPI.map(k=>{const x=rows.find(r=>r.key===k); return x?`<div class="kpi ${x.alarm?'alarm':''}"><div class="l">${esc(x.label)}</div><div class="v">${esc(x.text)}</div></div>`:''}).join('');
  const by={}; rows.forEach(r=>(by[r.group]=by[r.group]||[]).push(r));
  $('#mGroups').innerHTML=Object.keys(by).map(gname=>`<div class="card"><h2>${esc(gname)}</h2><table>${by[gname].map(r=>`<tr title="${esc(r.oid)}"><td>${esc(r.label)}</td><td class="${r.alarm?'alarm':''}">${esc(r.text)}</td></tr>`).join('')}</table></div>`).join('');
  $('#mEv').innerHTML=(d.events&&d.events.length)?d.events.map(e=>`<div><span class="t">${esc(e.time)}</span><span class="${e.level==='alarm'?'alarm':e.level==='ok'?'ok':''}">${esc(e.text)}</span></div>`).join(''):'<span class="muted">Olay yok.</span>';
  drawChart(d.history||{}, rows);
}
function drawChart(h,rows){ const c=$('#mChart'), dpr=window.devicePixelRatio||1, W=c.clientWidth, H=c.clientHeight;
  c.width=W*dpr; c.height=H*dpr; const x=c.getContext('2d'); x.scale(dpr,dpr); x.clearRect(0,0,W,H);
  const css=getComputedStyle(document.documentElement), line=css.getPropertyValue('--line'), dim=css.getPropertyValue('--dim');
  const L=34,R=8,T=8,B=20, pw=W-L-R, ph=H-T-B; x.font='11px system-ui'; x.fillStyle=dim; x.strokeStyle=line; x.lineWidth=1;
  for(let v=0;v<=100;v+=25){const y=T+ph-(v/100)*ph; x.beginPath();x.moveTo(L,y);x.lineTo(W-R,y);x.stroke(); x.fillText(v+'%',4,y+4)}
  const keys=Object.keys(h).filter(k=>h[k].length); const all=keys.flatMap(k=>h[k].map(p=>p[0]));
  const leg=[]; if(!all.length){x.fillText('Veri bekleniyor...',L+8,T+20);$('#mLegend').innerHTML='';return}
  const t0=Math.min(...all), t1=Math.max(...all, t0+1000);
  keys.forEach((k,i)=>{ x.strokeStyle=COLORS[i%COLORS.length]; x.lineWidth=2; x.beginPath();
    h[k].forEach((p,j)=>{const px=L+(p[0]-t0)/(t1-t0)*pw, py=T+ph-Math.max(0,Math.min(100,p[1]))/100*ph; j?x.lineTo(px,py):x.moveTo(px,py)}); x.stroke();
    const r=rows.find(r=>r.key===k); leg.push(`<span><i style="background:${COLORS[i%COLORS.length]}"></i>${esc(r?r.label:k)}</span>`)});
  x.fillStyle=dim; const f=t=>new Date(t).toLocaleTimeString('tr-TR',{hour:'2-digit',minute:'2-digit'}); x.fillText(f(t0),L,H-5); const s=f(t1); x.fillText(s,W-R-x.measureText(s).width,H-5);
  $('#mLegend').innerHTML=leg.join('')}
setInterval(tickMon,2000); window.addEventListener('resize',tickMon);

// 5 - RAW
let RAW=[];
$$('#wPresets button').forEach(b=>b.onclick=()=>{$('#wOid').value=b.dataset.o});
$('#wGo').onclick=async()=>{ const host=$('#wHost').value.trim(); if(!host){alert('Kartın IP adresini yazın.');return}
  $('#wGo').disabled=true; $('#wStat').textContent='Okunuyor...'; $('#wRes').innerHTML='';
  const r=await api('/api/walk',{host,community:$('#wComm').value.trim(),version:$('#wVer').value,oid:$('#wOid').value.trim()});
  $('#wGo').disabled=false; if(!r.ok){$('#wStat').textContent=r.error;return}
  RAW=r.rows; $('#wSave').disabled=!RAW.length; $('#wStat').textContent=RAW.length+' satır okundu.'+(RAW.length?'':' Bu dalda veri yok.'); renderRaw()};
function renderRaw(){ const f=$('#wFilter').value.toLowerCase(); const rows=RAW.filter(r=>!f||(r.oid+' '+r.value+' '+r.label).toLowerCase().includes(f));
  $('#wRes').innerHTML=rows.length?`<table><tr><th>OID</th><th>Değer</th><th>Profildeki karşılığı</th></tr>${rows.map(r=>`<tr><td class="mono">${esc(r.oid)}</td><td class="mono">${esc(r.value)}</td><td>${esc(r.label)}</td></tr>`).join('')}</table>`:''}
$('#wFilter').oninput=renderRaw;
$('#wSave').onclick=()=>{ const blob=new Blob([RAW.map(r=>r.oid+' = '+r.value).join('\n')+'\n'],{type:'text/plain'});
  const a=document.createElement('a'); a.href=URL.createObjectURL(blob); a.download='walk_'+$('#wHost').value.trim()+'.txt'; a.click()};

// 6 - TUM CIHAZLAR
let DEVS=[], TN={ups:'UPS',crah:'CRAH / CRAC',chiller:'Chiller',diger:'Diğer'}, DETAIL=null, DIRTY=false;
const TYPES=['ups','crah','chiller','diger'];
async function loadDevs(){ const r=await api('/api/devices'); DEVS=r.devices||[]; TN=r.type_names||TN; DIRTY=false;
  $('#dlFile').textContent=r.file?'· '+r.file:''; if(r.error)$('#dlMsg').textContent=r.error; renderDevs()}
function sel(opts,v,attr){return `<select ${attr}>${opts.map(o=>`<option value="${esc(o[0])}"${o[0]===v?' selected':''}>${esc(o[1])}</option>`).join('')}</select>`}
function renderDevs(){
  if(!DEVS.length){$('#dlTable').innerHTML='<p class="muted">Liste boş. Ağı tarayıp ekleyin ya da aşağıdan elle ekleyin.</p>';return}
  $('#dlTable').innerHTML=`<table><tr><th>Ad</th><th>Tür</th><th>Protokol</th><th>IP</th><th>Community / BACnet no / Unit ID</th><th>Konum</th><th>Açık</th><th></th></tr>`+
   DEVS.map((d,i)=>`<tr>
    <td><input data-i="${i}" data-k="name" value="${esc(d.name)}"></td>
    <td>${sel(TYPES.map(t=>[t,TN[t]]),d.type,`data-i="${i}" data-k="type"`)}</td>
    <td>${d.protocol==='modbus'?'Modbus TCP':d.protocol==='bacnet'?'BACnet':'SNMP v'+esc(d.version||'1')}</td>
    <td><input data-i="${i}" data-k="host" value="${esc(d.host)}" style="min-width:120px"></td>
    <td>${d.protocol==='modbus'?`<input type="number" min="0" max="255" data-i="${i}" data-k="unit" value="${esc(d.unit??1)}">`:d.protocol==='bacnet'?`<input data-i="${i}" data-k="bacnet_instance" value="${esc(d.bacnet_instance??'')}" placeholder="otomatik">`:`<input data-i="${i}" data-k="community" value="${esc(d.community||'public')}">`}</td>
    <td><input data-i="${i}" data-k="location" value="${esc(d.location||'')}"></td>
    <td><input type="checkbox" data-i="${i}" data-k="enabled" ${d.enabled!==false?'checked':''} style="width:auto"></td>
    <td><button class="link" data-del="${i}">Sil</button></td></tr>`).join('')+'</table>';
  $$('#dlTable [data-k]').forEach(el=>el.onchange=()=>{const d=DEVS[+el.dataset.i]; const k=el.dataset.k;
    d[k]=el.type==='checkbox'?el.checked:(k==='bacnet_instance'?(el.value.trim()===''?null:+el.value):el.value.trim()); dirty()});
  $$('#dlTable [data-del]').forEach(b=>b.onclick=()=>{DEVS.splice(+b.dataset.del,1);dirty();renderDevs()})}
function dirty(){DIRTY=true;$('#dlMsg').textContent='  Kaydedilmemiş değişiklik var.'}
function nextName(t){const n=DEVS.filter(d=>d.type===t).length+1; return ({ups:'UPS',crah:'CRAH',chiller:'Chiller',diger:'Cihaz'}[t]||'Cihaz')+'-'+n}
$('#dlAddS').onclick=()=>{DEVS.push({name:nextName('ups'),type:'ups',protocol:'snmp',host:'10.50.15.',community:'public',version:'1',port:161,location:'',enabled:true});dirty();renderDevs()};
$('#dlAddB').onclick=()=>{DEVS.push({name:nextName('crah'),type:'crah',protocol:'bacnet',host:'10.50.15.',bacnet_instance:null,port:47808,location:'',enabled:true});dirty();renderDevs()};
$('#dlAddM').onclick=()=>{DEVS.push({name:nextName('crah'),type:'crah',protocol:'modbus',host:'10.50.12.18',unit:1,port:502,location:'',enabled:true});dirty();renderDevs()};
$('#dlSave').onclick=async()=>{ const r=await api('/api/devices',{devices:DEVS});
  if(!r.ok){$('#dlMsg').textContent='  ✖ '+r.error;return}
  DEVS=r.devices; DIRTY=false; renderDevs(); $('#dlMsg').textContent='  ✔ Kaydedildi'+(r.restarted?', izleme yeni listeyle yeniden başladı.':'.')};

let SCAN=null;
$('#sGo').onclick=async()=>{ $('#sGo').disabled=true; $('#sOut').textContent='Başlatılıyor...';
  const r=await api('/api/scan',{subnet:$('#sNet').value,ips:$('#sIps').value,communities:$('#sComm').value,snmp:$('#sSnmp').checked,bacnet:$('#sBac').checked,modbus:$('#sMod').checked});
  if(!r.ok){$('#sOut').textContent=r.error;$('#sGo').disabled=false;return}
  follow(r.job,'#sOut',j=>{$('#sGo').disabled=false; if(j.result){SCAN=j.result;renderScan()}})};
function renderScan(){ const items=[...SCAN.snmp,...SCAN.bacnet,...(SCAN.modbus||[])]; $('#sResCard').style.display='';
  if(!items.length){$('#sRes').innerHTML=`<div class="note warn"><b>${SCAN.tried} adres denendi, cihaz bulunamadı.</b><ol class="steps"><li>Bilgisayarın IP'si ve maskesi cihazlarla aynı ağda mı? (255.255.252.0)</li><li>SNMP için community adı doğru mu? Vertiv kartlarında bilgisayarın IP'si SNMP erişim listesinde olmalı.</li><li>BACnet cihazda açık mı? Bazı cihazlar sadece kendi alt ağlarına cevap verir.</li><li>Mac'te güvenlik duvarı açıksa gelen UDP cevaplarını engelleyebilir.</li></ol></div>`;return}
  $('#sRes').innerHTML=`<table><tr><th></th><th>IP</th><th>Protokol</th><th>Ne olduğu</th><th>Tür</th><th>Ad</th></tr>`+items.map((x,i)=>{
    const what=x.protocol==='modbus'?'FC03 yanıtı · Unit '+x.unit:x.protocol==='snmp'?[x.vendor,x.descr].filter(Boolean).join(' · '):[x.vendor,x.model,'BACnet no '+x.bacnet_instance].filter(Boolean).join(' · ');
    const nm=x.protocol==='snmp'?(x.sys_name||''):(x.name||'');
    return `<tr><td><input type="checkbox" data-s="${i}" ${x.known?'disabled':'checked'} style="width:auto"></td><td class="mono">${esc(x.host)}</td><td>${x.protocol==='modbus'?'Modbus TCP':x.protocol==='snmp'?'SNMP v'+esc(x.version):'BACnet'}</td>
     <td>${esc(what)}${x.known?' <span class="badge ok">listede</span>':''}${x.routed?' <span class="badge warn">yönlendirici arkasında</span>':''}</td>
     <td>${sel(TYPES.map(t=>[t,TN[t]]),x.type,`data-st="${i}"`)}</td><td><input data-sn="${i}" value="${esc(nm)}" placeholder="ad verin"></td></tr>`}).join('')+
   '</table><button class="b pri" id="sAdd">Seçilenleri listeye ekle</button><span class="muted"> Ekledikten sonra Kaydet\'e basın.</span>';
  $('#sAdd').onclick=()=>{ let n=0; items.forEach((x,i)=>{ if(!$(`[data-s="${i}"]`).checked)return;
      const t=$(`[data-st="${i}"]`).value; const nm=$(`[data-sn="${i}"]`).value.trim()||nextName(t);
      const d={name:nm,type:t,protocol:x.protocol,host:x.host,port:x.port,location:'',enabled:true};
      if(x.protocol==='snmp'){d.community=x.community;d.version=x.version}else if(x.protocol==='modbus'){d.unit=x.unit}else{d.bacnet_instance=x.bacnet_instance}
      if(!DEVS.some(e=>e.host===d.host&&e.protocol===d.protocol)){DEVS.push(d);n++} });
    if(n){dirty();renderDevs()} $('#dlMsg').textContent=`  ${n} cihaz eklendi, Kaydet'e basın.`; $('#dlSave').scrollIntoView({behavior:'smooth',block:'center'})}}

$('#aStart').onclick=async()=>{ if(DIRTY&&!confirm('Listede kaydedilmemiş değişiklik var. Kaydedilmiş liste izlenecek. Devam edilsin mi?'))return;
  const r=await api('/api/fleet/start',{interval:+$('#aInt').value}); if(!r.ok){$('#aStat').textContent=r.error}; tickFleet()};
$('#aStop').onclick=async()=>{await api('/api/fleet/stop',{}); tickFleet()};
async function tickFleet(){ const s=await api('/api/fleet');
  const ds=s.devices||[]; const down=ds.filter(d=>d.ok===false).length, al=ds.filter(d=>d.alarms&&d.alarms.length).length;
  $('#aDot').className='dot '+(s.running?(down?'bad':'ok'):'');
  $('#aStat').textContent=s.running?`${ds.length} cihaz izleniyor (${s.started}'dan beri, ${s.interval} sn aralıkla) · ${down} cevapsız · ${al} cihazda alarm`:'İzleme kapalı.';
  const sm=s.summary||{};
  $('#aSum').innerHTML=s.running?TYPES.filter(t=>sm[t]&&sm[t].total).map(t=>{const x=sm[t];
    return `<div class="kpi ${x.down||x.alarm?'alarm':''}"><div class="l">${esc(TN[t])}</div><div class="v">${x.ok}/${x.total}</div><div class="l">${x.down?x.down+' cevapsız':'hepsi cevap veriyor'}${x.alarm?' · '+x.alarm+' alarmlı':''}</div></div>`}).join(''):'';
  $('#aCards').innerHTML=TYPES.map(t=>{const g=ds.filter(d=>d.device.type===t); if(!g.length)return '';
    return `<h2 style="font-size:14px;margin:4px 0 10px">${esc(TN[t])} <span class="muted" style="font-weight:400">(${g.length})</span></h2><div class="grid" style="margin-bottom:16px;grid-template-columns:repeat(auto-fill,minmax(270px,1fr))">`+
     g.map(d=>{const st=d.ok?'ok':(d.ok===false?'bad':''); const nA=(d.alarms||[]).length;
      return `<div class="card" data-dev="${esc(d.device.id)}" style="cursor:pointer;${d.ok===false?'border-color:var(--bad)':nA?'border-color:var(--warn)':''}">
       <div class="statusbar"><div class="dot ${st}"></div><b>${esc(d.device.name)}</b><span class="muted mono" style="margin-left:auto">${esc(d.device.host)}</span></div>
       <div class="muted" style="font-size:12px;margin:2px 0 8px">${esc(d.device.protocol==='modbus'?'Modbus TCP':d.device.protocol==='bacnet'?'BACnet':'SNMP')}${d.profile?' · '+esc(d.profile):''}${d.device.location?' · '+esc(d.device.location):''}</div>
       ${d.ok===false?`<div class="alarm" style="font-size:13px">Cevap yok${d.since_fail?' ('+esc(d.since_fail)+'\'dan beri)':''}</div><div class="muted" style="font-size:12px">${esc(d.error||'')}</div>`:
         d.ok===null?'<div class="muted">Bağlanıyor...</div>':
         `<table style="font-size:13px">${(d.kpis||[]).map(k=>`<tr><td class="muted" style="padding:3px 0">${esc(k.label)}</td><td style="text-align:right;padding:3px 0" class="${k.alarm?'alarm':''}">${esc(k.text)}</td></tr>`).join('')}</table>
          <div style="margin-top:8px;font-size:13px" class="${nA?'alarm':'muted'}">${nA?nA+' aktif alarm: '+esc(d.alarms.slice(0,2).map(a=>a.name).join(', '))+(nA>2?'…':''):d.device.protocol==='modbus'&&!d.alarm_known?'Alarm durumu bilinmiyor':'Alarm yok'}</div>`}
       ${d.note?`<div class="note warn" style="margin:8px 0 0;padding:6px 8px;font-size:12px">${esc(d.note)}</div>`:''}</div>`}).join('')+'</div>'}).join('')||
    (s.running?'':'<div class="note info" style="margin-bottom:14px">Cihazları aşağıdan tarayıp listeye ekleyin, kaydedin, sonra <b>İzlemeyi başlat</b>\'a basın.</div>');
  $$('#aCards [data-dev]').forEach(c=>c.onclick=()=>{DETAIL=c.dataset.dev;tickDetail()});
  if(DETAIL)tickDetail()}
async function tickDetail(){ const d=await api('/api/fleet/'+DETAIL); const el=$('#aDetail');
  if(d.error){el.style.display='none';DETAIL=null;return}
  el.style.display=''; const inf=d.info||{};
  const groups={}; (d.detail||[]).forEach(r=>(groups[r.group]=groups[r.group]||[]).push(r));
  el.innerHTML=`<div class="statusbar"><h2 style="margin:0">${esc(d.device.name)}</h2><span class="muted mono">${esc(d.device.host)}</span><span class="muted">${esc([inf.vendor,inf.model,inf.descr,inf.instance?'BACnet no '+inf.instance:''].filter(Boolean).join(' · '))}</span>${d.device.protocol==='snmp'?'<button class="link" id="aRedisc" style="margin-left:auto">Yeniden keşfet</button>':''}<button class="link" id="aClose" ${d.device.protocol==='snmp'?'':'style="margin-left:auto"'}>Kapat</button></div>
   ${d.discovery?`<div class="muted" style="font-size:12px;margin-top:4px">${esc(d.discovery.count)} değer okunuyor · ${esc(Object.entries(d.discovery.sources||{}).map(([k,v])=>k+': '+v).join(' · '))} · ${esc(d.discovery.how)}</div>`:''}
   ${(d.alarms||[]).length?`<div class="note bad" style="margin:10px 0"><b>Aktif alarmlar:</b> ${d.alarms.map(a=>esc(a.name)+(a.since?' ('+esc(a.since)+')':'')).join(' · ')}</div>`:''}
   <div class="groups" style="margin-top:10px">${Object.keys(groups).map(gk=>`<div><h2 style="font-size:13px">${esc(gk)}</h2><table>${groups[gk].map(r=>`<tr><td>${esc(r.label)}${r.id?' <span class="muted mono">'+esc(r.id)+'</span>':''}</td><td class="${r.alarm?'alarm':''}">${esc(r.text)}</td></tr>`).join('')}</table></div>`).join('')||'<span class="muted">Veri yok.</span>'}</div>`;
  $('#aClose').onclick=()=>{DETAIL=null;el.style.display='none'};
  if($('#aRedisc'))$('#aRedisc').onclick=async()=>{ if(!confirm('Bu cihaz için bilinen bütün OID\'ler yeniden denenecek. Devam edilsin mi?'))return;
    const r=await api('/api/fleet/rediscover',{id:d.device.id}); if(!r.ok)alert(r.error); tickFleet()}}
loadDevs(); tickFleet(); setInterval(()=>{if($('#t-all').classList.contains('on'))tickFleet()},3000);

// CRAH (Unity)
let CRAH_JOB=null;
$('#crahIp').oninput=()=>{$('#crahIpShow').textContent=$('#crahIp').value.trim()||'10.50.15.x'};
function crahDone(j){ const r=j.result; $('#crahLink').disabled=false;$('#crahCheck').disabled=false;
  if(r&&(r.https||r.http)){const u=(r.https?'https://':'http://')+r.ip+'/'; $('#crahLinks').innerHTML=`<p style="margin:10px 0 0">Web arayüzünü açın: <a href="${esc(u)}" target="_blank" rel="noopener">${esc(u)}</a> · kullanıcı/parola <b>Liebert / Liebert</b>. Sertifika uyarısında “Gelişmiş → Devam et”.</p>`}
  if(r&&r.bacnet){$('#crahLinks').innerHTML+=`<p style="margin:6px 0 0">BACnet açık. <b>Cihaz listesi ve tarama</b> sekmesinde taratıp listeye ekleyebilirsiniz.</p>`}}
async function crahProbe(body){ $('#crahLinks').innerHTML=''; $('#crahLink').disabled=true;$('#crahCheck').disabled=true; $('#crahOut').textContent='Başlatılıyor...';
  const r=await api('/api/probe',body); if(!r.ok){$('#crahOut').textContent=r.error;$('#crahLink').disabled=false;$('#crahCheck').disabled=false;return}
  CRAH_JOB=r.job; follow(r.job,'#crahOut',crahDone)}
$('#crahLink').onclick=()=>crahProbe({ip:'169.254.24.7',pc_ip:'169.254.24.1',mask:'255.255.0.0',iface:iface(),device:$('#lIface').value,wait:120});
$('#crahCheck').onclick=()=>{const ip=$('#crahIp').value.trim(); if(!ip){$('#crahOut').textContent='Önce verdiğiniz IP\'yi yazın.';return} crahProbe({ip,wait:0})};
$('#crahStop').onclick=()=>{ if(CRAH_JOB)api('/api/job/stop',{id:CRAH_JOB}) };

// MAC'ten bul
let MAC_JOB=null;
api('/api/macs').then(r=>{ if(r&&r.text&&!$('#macList').value)$('#macList').value=r.text });
$('#macGo').onclick=async()=>{ $('#macGo').disabled=true; $('#macOut').textContent='Başlatılıyor...';
  const r=await api('/api/macfind',{macs:$('#macList').value,subnets:$('#macNet').value,listen:+$('#macListen').value||0,device:$('#lIface').value});
  if(!r.ok){$('#macOut').textContent=r.error;$('#macGo').disabled=false;return}
  MAC_JOB=r.job; follow(r.job,'#macOut',()=>{$('#macGo').disabled=false})};
$('#macStop').onclick=()=>{ if(MAC_JOB)api('/api/job/stop',{id:MAC_JOB}) };
$('#macDhcp').onclick=async()=>{ $('#macDhcpOut').textContent='Başlatılıyor...';
  const r=await api('/api/dhcp/start',{offer_ip:$('#macOffer').value.trim(),mask:$('#macMask').value.trim(),iface:$('#lIface').value,only_macs:$('#macList').value});
  if(!r.ok){$('#macDhcpOut').textContent=r.error;return} follow(r.job,'#macDhcpOut')};
$('#macDhcpStop').onclick=()=>api('/api/dhcp/stop',{});

loadSys(); tickMon();

// ======================================================================
//  Kabuk: sol menu, tema, saat
// ======================================================================
(function(){
  const app=$('#app');
  if(localStorage.getItem('menu')==='open'&&innerWidth>900)app.classList.add('open');
  $('#menuBtn').onclick=()=>{app.classList.toggle('open'); if(innerWidth>900)localStorage.setItem('menu',app.classList.contains('open')?'open':'closed')};
  $('#scrim').onclick=()=>app.classList.remove('open');
  const setTheme=t=>{document.documentElement.dataset.theme=t;localStorage.setItem('theme',t)};
  setTheme(localStorage.getItem('theme')||'dark');
  $('#themeBtn').onclick=()=>{setTheme(document.documentElement.dataset.theme==='light'?'dark':'light'); renderDash(); if(DRAWER)loadDrawer()};
  const tick=()=>{const n=new Date(); $('#clock').innerHTML=`<b>${n.toLocaleTimeString('tr-TR')}</b>${n.toLocaleDateString('tr-TR',{weekday:'long',day:'numeric',month:'long'})}`};
  tick(); setInterval(tick,1000);
  $$('[data-go]').forEach(b=>b.onclick=()=>show(b.dataset.go));
})();

// ======================================================================
//  Izleme ekrani
// ======================================================================
const IC={
 ok:'<svg viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></svg>',
 shield:'<svg viewBox="0 0 24 24"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>',
 alert:'<svg viewBox="0 0 24 24"><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/></svg>',
 off:'<svg viewBox="0 0 24 24"><path d="M2 2l20 20M8.5 16.4a5 5 0 0 1 7 0M5 12.9a10 10 0 0 1 5.2-2.8M19 12.9a10 10 0 0 0-2.2-1.6M2 8.8a15 15 0 0 1 4.2-2.6M22 8.8A15 15 0 0 0 10.7 5M12 20h.01"/></svg>',
 batt:'<svg viewBox="0 0 24 24"><rect x="2" y="7" width="17" height="10" rx="2"/><path d="M22 11v2M6 10v4M10 10v4"/></svg>',
 bolt:'<svg viewBox="0 0 24 24"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg>',
 bell:'<svg viewBox="0 0 24 24"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>',
 load:'<svg viewBox="0 0 24 24"><path d="M3 3v18h18"/><path d="m7 15 4-4 3 3 6-6"/></svg>',
 route:'<svg viewBox="0 0 24 24"><path d="M4 12h6l2-4 2 8 2-4h4"/></svg>',
 pause:'<svg viewBox="0 0 24 24"><rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/></svg>',
 dot:'<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4" fill="currentColor"/></svg>',
};
let FS=null, DRAWER=null;
const css=v=>getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const fmt=(v,d=0)=>v==null||isNaN(v)?'–':Number(v).toLocaleString('tr-TR',{minimumFractionDigits:d,maximumFractionDigits:d});
const avg=a=>{a=(a||[]).filter(x=>x!=null);return a.length?a.reduce((s,x)=>s+x,0)/a.length:null};
function devState(d){
  if(d.ok===false)return {c:'bad',l:'Bağlantı yok',i:IC.off};
  if(d.ok==null)return {c:'idle',l:'Bağlanıyor',i:IC.dot};
  const u=d.ups||{}, nA=(d.alarms||[]).length;
  if(u.mode==='battery')return {c:'ser',l:'Aküde',i:IC.batt};
  if(u.mode==='off')return {c:'bad',l:'Çıkış kapalı',i:IC.alert};
  const nE=(d.alarms||[]).filter(a=>a.kind==='esik').length;
  if(nA>nE)return {c:'bad',l:(nA-nE)+' alarm',i:IC.alert};
  if(u.mode==='bypass')return {c:'warn',l:'Bypass',i:IC.route};
  if(nE)return {c:'warn',l:nE>1?nE+' eşik uyarısı':'Eşik uyarısı',i:IC.alert};
  return {c:'ok',l:'Normal',i:IC.ok};
}
const loadColor=v=>v==null?css('--line2'):v>=90?css('--bad'):v>=75?css('--warn'):css('--s1');
const battColor=v=>v==null?css('--line2'):v<40?css('--bad'):v<80?css('--warn'):css('--ok');
function ring(frac,color,label){ const r=24,c=2*Math.PI*r, f=Math.max(0,Math.min(1,frac||0));
  return `<svg class="ring" viewBox="0 0 58 58"><circle cx="29" cy="29" r="${r}" fill="none" stroke="${css('--line')}" stroke-width="6"/>
   <circle cx="29" cy="29" r="${r}" fill="none" stroke="${color}" stroke-width="6" stroke-linecap="round" stroke-dasharray="${c*f} ${c}" transform="rotate(-90 29 29)" style="transition:stroke-dasharray .6s"/>
   <text x="29" y="33" text-anchor="middle" font-size="12" font-weight="700" fill="${css('--txt')}">${label}</text></svg>`}
function arcPath(cx,cy,r,a0,a1){const p=a=>[cx+r*Math.cos(a*Math.PI/180),cy+r*Math.sin(a*Math.PI/180)];const [x0,y0]=p(a0),[x1,y1]=p(a1);
  return `M${x0.toFixed(2)} ${y0.toFixed(2)} A${r} ${r} 0 ${a1-a0>180?1:0} 1 ${x1.toFixed(2)} ${y1.toFixed(2)}`}
function gauge(v,label){ const f=v==null?0:Math.max(0,Math.min(100,v))/100, A0=150, A1=390, col=loadColor(v);
  const ticks=[0,25,50,75,100].map(t=>{const a=(A0+(A1-A0)*t/100)*Math.PI/180;return `<line x1="${66+60*Math.cos(a)}" y1="${62+60*Math.sin(a)}" x2="${66+64*Math.cos(a)}" y2="${62+64*Math.sin(a)}" stroke="${css('--line2')}" stroke-width="1.5"/>`}).join('');
  return `<div class="gauge"><svg viewBox="0 0 132 112">${ticks}
   <path d="${arcPath(66,62,52,A0,A1)}" fill="none" stroke="${css('--line')}" stroke-width="11" stroke-linecap="round"/>
   ${f>0?`<path d="${arcPath(66,62,52,A0,A0+(A1-A0)*f+0.01)}" fill="none" stroke="${col}" stroke-width="11" stroke-linecap="round" style="filter:drop-shadow(0 0 6px ${col}55)"/>`:''}
   <text x="22" y="110" font-size="9.5" fill="${css('--dim2')}">0</text><text x="101" y="110" font-size="9.5" fill="${css('--dim2')}">100</text></svg>
   <div class="gv">${v==null?'–':fmt(v)}<small>${v==null?'':'%'}</small></div><div class="gl">${label}</div></div>`}
function spark(vals,id){ const v=(vals||[]).map(x=>x==null?null:Math.max(0,Math.min(100,x))); if(v.filter(x=>x!=null).length<2)return '<svg class="spark"></svg>';
  const n=v.length, X=i=>(i/(n-1))*100, Y=x=>30-(x/100)*27-1.5; let d='',a='',first=null,last=null;
  v.forEach((x,i)=>{ if(x==null)return; d+=(d?'L':'M')+X(i).toFixed(2)+' '+Y(x).toFixed(2); if(first==null)first=i; last=i});
  a=d+`L${X(last).toFixed(2)} 30L${X(first).toFixed(2)} 30Z`; const col=css('--s1');
  return `<svg class="spark" viewBox="0 0 100 30" preserveAspectRatio="none"><defs><linearGradient id="${id}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${col}" stop-opacity=".35"/><stop offset="1" stop-color="${col}" stop-opacity="0"/></linearGradient></defs>
   <path d="${a}" fill="url(#${id})"/><path d="${d}" fill="none" stroke="${col}" stroke-width="1.6" vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>`}
function upsCard(d,i){ const st=devState(d), u=d.ups||{}, dev=d.device, inf=d.info||{};
  const model=u.model||inf.vendor||'';
  let body;
  if(d.ok===false) body=`<div class="down">${IC.off}<b>Cevap yok</b><span>${esc(d.since_fail?d.since_fail+'\'dan beri':'')}</span><span class="mono" style="max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(d.error||'')}">${esc(d.error||'')}</span></div>`;
  else if(d.ok==null) body=`<div class="skel"></div>`;
  else { const ch=u.charge, phs=u.phases||[], phCols=[css('--s1'),css('--s2'),css('--s3')];
    const freq=u.out_freq!=null?u.out_freq:u.in_freq;
    body=`<div class="ubody">${gauge(u.load,'Yük')}
      <div><div class="batt"><div class="bicon"><i style="width:${ch==null?0:Math.max(3,Math.min(100,ch))}%;background:${battColor(ch)}"></i></div><div class="bval">${fmt(ch)}<small>%</small></div></div>
       <div class="bsub">${u.runtime!=null?'Kalan <b style="color:var(--txt)">'+fmt(u.runtime)+' dk</b>':'Kalan süre –'}</div>
       ${u.batt_temp!=null?`<div class="bsub">Akü ${fmt(u.batt_temp,0)} °C</div>`:''}
       ${u.out_power!=null?`<div class="bsub">${fmt(u.out_power/1000,1)} kW</div>`:''}</div></div>
     <div class="phases">${phs.length>1?phs.map((p,k)=>`<div class="ph"><span>L${k+1}</span><div class="bar"><i style="width:${Math.max(0,Math.min(100,p))}%;background:${phCols[k]}"></i></div><b class="${p>=90?'alarm':''}">%${fmt(p)}</b></div>`).join(''):''}</div>
     <div class="umet"><div>Giriş<b>${fmt(avg(u.in_v))} V</b></div><div>Çıkış<b>${fmt(avg(u.out_v))} V</b></div><div>Frekans<b>${fmt(freq,1)} Hz</b></div><div>Mod<b>${esc({normal:'Online',battery:'Akü',bypass:'Bypass',off:'Kapalı'}[u.mode]||'–')}</b></div></div>
     ${spark(d.spark,'sp'+i)}`; }
  const al=d.alarms||[];
  const foot=d.ok===false?'':d.ok==null?`<div class="ufoot">${esc(d.note||'Bağlanıyor…')}</div>`:
    al.length?`<div class="ufoot ${al.every(a=>a.kind==='esik')?'warn':'bad'}">${IC.alert}<span title="${esc(al.map(a=>prettyAl(a.name)).join('\n'))}">${esc(prettyAl(al[0].name))}${al.length>1?' +'+(al.length-1):''}</span></div>`:
    `<div class="ufoot ok">${IC.ok}<span>Alarm yok</span><span class="muted" style="margin-left:auto">${esc(d.time||'')}</span></div>`;
  return `<div class="ups s-${st.c}" data-dev="${esc(dev.id)}"><div class="uh"><div><div class="nm">${esc(dev.name)}</div><div class="sub">${esc(dev.host)}${model?' · '+esc(model):''}${dev.location?' · '+esc(dev.location):''}</div></div>
   <span class="pill ${st.c}">${st.i}${esc(st.l)}</span></div>${body}${foot}</div>`}
function placeholderCard(dv){ return `<div class="ups s-idle"><div class="uh"><div><div class="nm">${esc(dv.name)}</div><div class="sub">${esc(dv.host)}</div></div><span class="pill">${IC.pause}İzlenmiyor</span></div>
   <div class="down" style="height:150px">${IC.pause.replace('<svg','<svg style="stroke:var(--dim2)"')}<span>İzleme kapalı</span></div></div>`}
function otherCard(d){ const st=devState(d), dev=d.device;
  return `<div class="oc" data-dev="${esc(dev.id)}"><div class="uh"><div><div class="nm" style="font-size:13.5px">${esc(dev.name)}</div><div class="sub">${esc(dev.host)} · ${esc((FS.type_names||{})[dev.type]||dev.type)}</div></div><span class="pill ${st.c}">${st.i}${esc(st.l)}</span></div>
   <div class="ok2">${(d.kpis||[]).slice(0,4).map(k=>`<div>${esc(k.label)}<b class="${k.alarm?'alarm':''}">${esc(k.text)}</b></div>`).join('')}</div></div>`}
function shortTime(t){ if(!t)return ''; const today=new Date().toISOString().slice(0,10); const [dd,tt]=String(t).split(' '); if(!tt)return t;
  return dd===new Date(Date.now()-new Date().getTimezoneOffset()*60000).toISOString().slice(0,10)?tt.slice(0,5):dd.slice(8,10)+'.'+dd.slice(5,7)+' '+tt.slice(0,5)}
function activeAlarms(ds){ const out=[]; ds.forEach(d=>{ if(d.ok===false)out.push({d,name:'İletişim yok',since:d.since_fail||'',down:true});
  (d.alarms||[]).forEach(a=>out.push({d,name:a.name,key:a.key,kind:a.kind,since:a.since||''}))}); return out}
// Onem: 3 kritik (aku/sebeke/bypass/iletisim), 2 diger alarm, 1 esik uyarisi
const CRIT_WORDS=['akü','şebeke','bypass','baypas','çıkış kapalı','çıkış korumasız','on battery','utility','overload','aşırı yük','low battery','battery low','off sequence','inverter off','ups off'];
function sevOf(a){ if(a.down)return 3; if(a.kind==='esik')return 1; const t=_fold(a.name||''); return CRIT_WORDS.some(w=>t.includes(w))?3:2}
function ignBase(n){ let t=String(n).replace(/^Bitti: /,'').replace(/\s*\(×\d+\)\s*$/,'').replace(/\s*\((izleme başladığında aktifti|sıfırlamada hâlâ aktifti)\)$/,'').replace(/\s*·\s*(kritik|uyarı|alarm)\s*$/,'');
  const i=t.indexOf(':'); if(i>0&&/\d/.test(t.slice(i)))t=t.slice(0,i); return t.replace(/:\s*(EVET|evet)$/,'').trim()}
function esikVal(g,d){ if(!g.esik)return ''; const a=(d.alarms||[]).find(x=>x.key===g.key); const m=a&&String(a.name).match(/:\s*([^(]+)/); return m?' · '+m[1].trim():''}
function canIgnore(name){ return !/^İletişim/.test(name)&&!/^\d+ alarm bildiriliyor|^Kartta \d+ alarm/.test(name)}

// ----- Alarm gruplama: ayni alarm birden cok cihazda ise tek satir (e-postadaki olay akisiyla ayni mantik) -----
const _fold=t=>String(t).replace(/İ/g,'i').replace(/I/g,'ı').toLocaleLowerCase('tr-TR');
const VALUE_LABELS=['son giriş arızası','aküde geçen süre','kalan süre','çıkış kaynağı','giriş kaynağı','yük yüksek','akü doluluğu düşük','kalan akü süresi kısa','akü sıcaklığı yüksek','çıkış gerilimi sapması','giriş gerilimi sapması'];
function akey(n){ let t=_fold(n).trim(); if(t.startsWith('bitti: '))t=t.slice(7);
  t=t.replace(/\s*\(×\d+\)/g,'').replace(/\s*\((izleme başladığında aktifti|sıfırlamada hâlâ aktifti)\)$/,'');
  if(/^\d+ alarm bildiriliyor/.test(t))return 'alarm bildiriliyor'; if(t.startsWith('iletişim yok')||t.startsWith('iletişim geri geldi'))return '__iletisim__';
  for(const l of VALUE_LABELS)if(t.startsWith(l+':'))return l; return t.replace(/:\s*(evet|var|aktif|yes|on|true|açık)$/,'').trim()}
function prettyAl(n){ let t=String(n).replace(/^Bitti: /,''); const m=t.match(/^(\d+) alarm bildiriliyor/); if(m)return 'Kartta '+m[1]+' alarm (adları okunamadı)';
  if(/^İletişim yok/.test(t))return 'İletişim yok'; return t.replace(/\s*\((izleme başladığında aktifti|sıfırlamada hâlâ aktifti)\)$/,'').replace(/:\s*EVET$/,'').replace(/^(Aküde geçen süre|Kalan süre):.*$/,'$1')}
const BATT_KEYS=['aküde çalışıyor','çıkış kaynağı','aküde geçen süre'];
function groupActive(acts){ const m=new Map(); acts.forEach(a=>{ const k=a.down?'__iletisim__':(a.key||akey(a.name)); let g=m.get(k);
    if(!g){g={key:k,name:a.down?'İletişim yok':prettyAl(a.name),raw:a.name,devs:[],down:a.down,batt:BATT_KEYS.includes(k),esik:a.kind==='esik',sev:sevOf(a)};m.set(k,g)} if(!g.devs.includes(a.d))g.devs.push(a.d)});
  return [...m.values()].sort((a,b)=>(b.down-a.down)||(b.batt-a.batt)||(b.sev-a.sev)||(b.devs.length-a.devs.length)||a.name.localeCompare(b.name,'tr'))}
const tsec=t=>{const d=new Date(String(t).replace(' ','T'));return isNaN(d)?0:d.getTime()/1000};
function groupEvents(ev,win=120){ const out=[], open=new Map();
  ev.slice().reverse().forEach(e=>{ const k=e.level+'|'+(e.key||akey(e.text)), t=tsec(e.time); let g=open.get(k);
    if(!g||t-g.t>win){g={t,time:e.time,level:e.level,text:prettyAl(e.text),devs:[],hosts:[]};open.set(k,g);out.push(g)}
    if(!g.devs.includes(e.device)){g.devs.push(e.device);g.hosts.push(e.host)} });
  return out.reverse()}
const devList=(n,total)=>{ const T=total||(FS&&FS.devices||[]).length; return n.length>2&&n.length===T?'tüm cihazlar ('+n.length+')':n.length>4?n.slice(0,3).join(', ')+' +'+(n.length-3):n.join(', ')};
const devChips=(names,cls='',max=8)=>`<div class="chips">${names.slice(0,max).map(n=>`<span class="chip ${cls}">${esc(n)}</span>`).join('')}${names.length>max?`<span class="chip">+${names.length-max}</span>`:''}</div>`;
const fdur=s=>{s=Math.max(0,Math.round(s)); if(s<60)return s+' sn'; const m=Math.floor(s/60); if(m<60)return m+' dk'+(s%60?' '+(s%60)+' sn':''); return Math.floor(m/60)+' sa '+(m%60)+' dk'};
function battSince(devs){ // aküye gecis zamani: her cihazin en son "aküde" alarm olayi, en erkeni
  let best=null; devs.forEach(d=>{ const e=(FS.events||[]).find(e=>e.device===d.device.name&&e.level==='alarm'&&BATT_KEYS.includes(e.key||akey(e.text))); if(e){const t=tsec(e.time); if(best==null||t<best)best=t} }); return best}

function fitGrid(){ const g=$('#dUps'); if(!g||!g.clientWidth)return; const n=Math.max(1,g.children.length);
  const gap=parseFloat(getComputedStyle(g).columnGap)||14, w=g.clientWidth, minW=window.innerWidth>=2200?270:212;
  const maxCols=Math.max(1,Math.floor((w+gap)/(minW+gap))), rows=Math.ceil(n/maxCols), cols=Math.min(maxCols,Math.ceil(n/rows));
  if(g.dataset.cols!==String(cols)){g.style.gridTemplateColumns=`repeat(${cols},minmax(0,1fr))`; g.dataset.cols=cols}
  g.classList.toggle('dense',(w-gap*(cols-1))/cols<262)}
if(window.ResizeObserver)new ResizeObserver(()=>fitGrid()).observe(document.querySelector('#dUps')||document.body); window.addEventListener('resize',fitGrid);

function renderDash(){ if(!FS)return; const ds=FS.devices||[], run=FS.running;
  const ups=ds.filter(d=>d.device.type==='ups'), oth=ds.filter(d=>d.device.type!=='ups');
  const saved=(typeof DEVS!=='undefined'?DEVS:[]).filter(d=>d.enabled!==false);
  const acts=activeAlarms(ds), nDown=ds.filter(d=>d.ok===false).length, nAlDev=ds.filter(d=>(d.alarms||[]).length).length;
  const onBatt=ups.filter(d=>d.ok&&d.ups&&d.ups.mode==='battery'), onByp=ups.filter(d=>d.ok&&d.ups&&d.ups.mode==='bypass');
  // ust durum
  $('#dDot').className='dot '+(run?(nDown?'bad':'ok'):''); $('#dLive').textContent=run?'Canlı · '+fmt(FS.interval)+' sn':'Kapalı';
  $('#dStart').style.display=run?'none':''; $('#dStop').style.display=run?'':'none';
  let hc='ok',ht,hs,hi=IC.shield;
  if(!run){hc='idle';hi=IC.pause;ht='İzleme kapalı';hs=saved.length?`${saved.length} kayıtlı cihaz var. Başlat'a basın.`:'Önce cihaz listesine cihaz ekleyin.'}
  else if(!ds.some(d=>d.ok!=null)){hc='idle';hi=IC.dot;ht='Cihazlara bağlanılıyor…';hs=ds.length+' cihaz'}
  else if(onBatt.length){hc='bad';hi=IC.batt;const t0=battSince(onBatt), mc=onBatt.filter(d=>d.ups.charge!=null).sort((a,b)=>a.ups.charge-b.ups.charge)[0], mr=onBatt.filter(d=>d.ups.runtime!=null).sort((a,b)=>a.ups.runtime-b.ups.runtime)[0];
    ht=(onBatt.length===ups.length?'Şebeke kesintisi: ':'')+onBatt.length+'/'+ups.length+' UPS aküde';
    hs=`<span style="display:block">${onBatt.length===ups.length?'Bütün UPS\'ler aküden besleniyor':esc(devList(onBatt.map(d=>d.device.name),ups.length))}</span><span class="incb">${t0?`<span>${new Date(t0*1000).toLocaleTimeString('tr-TR')}'dan beri · ${fdur(Date.now()/1000-t0)}</span>`:''}${mc?`<span>En düşük akü %${fmt(mc.ups.charge)}</span>`:''}${mr?`<span>En kısa kalan süre ${fmt(mr.ups.runtime)} dk</span>`:''}</span>`}
  else if(nDown||nAlDev){hc='bad';hi=IC.alert;ht=[nAlDev?nAlDev+' cihazda alarm':'',nDown?nDown+' cihaz cevap vermiyor':''].filter(Boolean).join(' · ');hs=`${acts.length} aktif kayıt · ${ds.length} cihaz izleniyor · ${FS.started}'dan beri`}
  else if(onByp.length){hc='warn';hi=IC.route;ht=onByp.length+' UPS bypass\'ta';hs=onByp.map(d=>d.device.name).join(', ')}
  else {ht='Tüm sistemler normal';hs=`${ds.length} cihaz izleniyor · ${FS.started}'dan beri · her ${fmt(FS.interval)} sn`}
  $('#hIcon').className='hicon '+hc; $('#hIcon').innerHTML=hi; $('#hTitle').textContent=ht; if(/^<span/.test(hs))$('#hSub').innerHTML=hs; else $('#hSub').textContent=hs;
  // kutucuklar
  const upsOk=ups.filter(d=>d.ok).length, upsT=run?ups.length:saved.filter(d=>d.type==='ups').length;
  const loads=ups.filter(d=>d.ok&&d.ups&&d.ups.load!=null), la=avg(loads.map(d=>d.ups.load)), lmax=loads.slice().sort((a,b)=>b.ups.load-a.ups.load)[0];
  const ch=ups.filter(d=>d.ok&&d.ups&&d.ups.charge!=null).sort((a,b)=>a.ups.charge-b.ups.charge)[0];
  const tile=(cls,icon,l,v,s)=>`<div class="tile ${cls}">${icon}<div style="min-width:0"><div class="tl">${l}</div><div class="tv">${v}</div><div class="ts">${s}</div></div></div>`;
  $('#dTiles').innerHTML=
    tile(run&&upsOk<upsT?'bad':'',ring(upsT?upsOk/upsT:0,upsOk<upsT?css('--bad'):css('--ok'),run?upsOk+'/'+upsT:'–'),'Çevrimiçi UPS',run?`${upsOk}<small>/ ${upsT}</small>`:'–',run?(upsT-upsOk?(upsT-upsOk)+' UPS cevap vermiyor':'Hepsi cevap veriyor'):'İzleme kapalı')+
    tile(acts.length?'bad':'',`<div class="tico ${acts.length?'bad':'ok'}">${IC.bell}</div>`,'Aktif alarm',run?fmt(acts.length):'–',run?(acts.length?`${groupActive(acts).length} tür · ${nAlDev+nDown} cihazda`:'Alarm yok'):'')+
    tile(la!=null&&la>=75?'warn':'',ring(la==null?0:la/100,loadColor(la),la==null?'–':'%'+fmt(la)),'Ortalama yük',la==null?'–':`%${fmt(la)}`,lmax?`En yüksek: ${esc(lmax.device.name)} %${fmt(lmax.ups.load)}`:'')+
    tile(ch&&ch.ups.charge<80?'warn':'',`<div class="tico ${ch&&ch.ups.charge<40?'bad':'ok'}">${IC.batt}</div>`,'En düşük akü',ch?`%${fmt(ch.ups.charge)}`:'–',ch?`${esc(ch.device.name)}${ch.ups.runtime!=null?' · '+fmt(ch.ups.runtime)+' dk':''}`:'')+
    tile(onBatt.length?'bad':onByp.length?'warn':'',`<div class="tico ${onBatt.length?'bad':onByp.length?'warn':'ok'}">${IC.bolt}</div>`,'Çalışma modu',
      !run?'–':(onBatt.length||onByp.length)?[onBatt.length?`${onBatt.length} <small>aküde</small>`:'',onByp.length?`${onByp.length} <small>bypass</small>`:''].filter(Boolean).join(' · '):`${upsOk}<small>/ ${upsT} online</small>`,
      !run?'':(onBatt.length||onByp.length)?(onBatt.length===ups.length?'Bütün UPS\'ler aküden besleniyor':esc(devList([...onBatt,...onByp].map(d=>d.device.name),ups.length))):'Aküde veya bypass\'ta UPS yok');
  // kartlar
  if(run) $('#dUps').innerHTML=ups.map(upsCard).join('');
  else $('#dUps').innerHTML=saved.filter(d=>d.type==='ups').map(placeholderCard).join('')||`<div class="firstrun" style="grid-column:1/-1">${IC.shield.replace('<svg','<svg width="40" height="40" style="stroke:var(--acc);fill:none;stroke-width:1.6"')}<h2>Henüz izlenecek cihaz yok</h2><p>Sol menüden <b>Cihaz listesi ve tarama</b> bölümüne gidip ağı tarayın, UPS'leri listeye ekleyip kaydedin.</p><button class="b pri" data-go2="all">Cihaz listesine git</button></div>`;
  fitGrid();
  $('#dOther').innerHTML=oth.length?`<h4>Diğer cihazlar</h4><div class="ogrid">${oth.map(otherCard).join('')}</div>`:'';
  $$('#t-dash [data-dev]').forEach(c=>c.onclick=()=>openDrawer(c.dataset.dev));
  $$('[data-go2]').forEach(b=>b.onclick=()=>show(b.dataset.go2));
  // alarmlar ve olaylar
  const grp=groupActive(acts);
  $('#dAlC').textContent=run?(acts.length?grp.length+' tür · '+(nAlDev+nDown)+' cihaz':'0'):'';
  $('#dAl').innerHTML=!run?'<div class="empty">İzleme kapalı.</div>':acts.length?grp.map(g=>{ const c=g.down?'bad':g.batt?'ser':g.esik?'warn':'';
    const nm=g.esik?ignBase(g.name):g.name, val=d=>esikVal(g,d);
    return `<div class="aitem agrp"><div class="ai ${c}">${g.down?IC.off:g.batt?IC.batt:IC.alert}</div><div style="min-width:0;flex:1"><div style="display:flex;gap:8px"><div class="at">${esc(nm)}</div><span class="cnt">${g.devs.length} cihaz</span>${canIgnore(g.raw||g.name)&&!g.down?`<button class="link ign" data-ign="${esc(g.raw||g.name)}" title="Bu alarmı yok say">Yok say</button>`:''}</div>
      <div class="chips">${g.devs.map(d=>`<span class="chip ${c}" data-dev="${esc(d.device.id)}" title="${esc(d.device.host)}">${esc(d.device.name)}${esc(val(d))}</span>`).join('')}</div></div></div>`}).join(''):
    `<div class="empty">${IC.ok}Aktif alarm yok</div>`;
  $$('#dAl [data-dev]').forEach(c=>c.onclick=()=>openDrawer(c.dataset.dev));
  $$('#dAl [data-ign]').forEach(b=>b.onclick=e=>{e.stopPropagation();ignoreAlarm(b.dataset.ign)});
  const ev=groupEvents((FS.events||[]).slice(0,300)).slice(0,30);
  $('#dEv').innerHTML=ev.length?ev.map(e=>`<div class="tli"><span class="tt">${esc(shortTime(e.time))}</span><span class="td ${esc(e.level)}"></span><span class="tx"><b>${e.level==='ok'?'Düzeldi: ':''}${esc(e.text)}</b><br><span class="n">${esc(devList(e.devs))}</span></span></div>`).join(''):'<div class="empty" style="padding:18px">Henüz olay yok.</div>';
  const nav=acts.length; $('#navAl').textContent=nav; $('#navAl').classList.toggle('on',run&&nav>0);
}

async function pollFleet(){ try{FS=await api('/api/fleet')}catch(e){return}
  if($('#t-dash').classList.contains('on')||!$('#navAl').dataset.init){renderDash();$('#navAl').dataset.init=1}
  else { const n=activeAlarms(FS.devices||[]).length; $('#navAl').textContent=n; $('#navAl').classList.toggle('on',FS.running&&n>0) }
  if($('#t-alarms').classList.contains('on'))renderAlarms();
  if(DRAWER)loadDrawer();
  soundCheck();
}
$('#dStart').onclick=async()=>{ $('#dStart').disabled=true; const r=await api('/api/fleet/start',{interval:+$('#dInt').value||10}); $('#dStart').disabled=false;
  if(!r.ok){$('#hTitle').textContent='Başlatılamadı';$('#hSub').textContent=r.error||''} else pollFleet()};
$('#dStop').onclick=async()=>{await api('/api/fleet/stop',{}); pollFleet()};

// ----- Ayrinti cekmecesi -----
function openDrawer(id){DRAWER=id;$('#drawer').classList.add('on');$('#dScrim').classList.add('on');$('#drB').innerHTML='<div class="skel"></div>';loadDrawer()}
function closeDrawer(){DRAWER=null;$('#drawer').classList.remove('on');$('#dScrim').classList.remove('on')}
$('#drX').onclick=closeDrawer; $('#dScrim').onclick=closeDrawer; document.addEventListener('keydown',e=>{if(e.key==='Escape')closeDrawer()});
async function loadDrawer(){ const id=DRAWER; if(document.querySelector('#drB .chart:hover'))return; const d=await api('/api/fleet/'+id); if(id!==DRAWER)return;
  if(d.error){$('#drT').textContent='Cihaz izlenmiyor';$('#drS').textContent='';$('#drP').innerHTML='';$('#drB').innerHTML='<div class="empty">İzleme durdurulmuş olabilir.</div>';return}
  const st=devState(d), u=d.ups, inf=d.info||{}, dev=d.device;
  $('#drT').textContent=dev.name; $('#drS').textContent=[dev.host,u&&u.model,inf.vendor,inf.descr&&inf.descr.slice(0,60)].filter(Boolean).join(' · ');
  $('#drP').innerHTML=`<span class="pill ${st.c}">${st.i}${esc(st.l)}</span>`;
  const keepScroll=$('#drB').scrollTop;
  let h='';
  if(d.ok===false)h+=`<div class="note bad"><b>Cevap yok</b>${d.since_fail?' ('+esc(d.since_fail)+'\'dan beri)':''}: ${esc(d.error||'')}</div>`;
  if((d.alarms||[]).length)h+=`<div class="panel" style="margin-bottom:14px"><h3 style="color:var(--bad)">${IC.alert.replace('<svg','<svg width="16" height="16" style="stroke:currentColor;fill:none;stroke-width:2.2"')} Aktif alarmlar <span class="c">${d.alarms.length}</span></h3>${d.alarms.map(a=>`<div class="aitem"><div class="ai">${IC.alert}</div><div><div class="at">${esc(a.name)}</div>${a.since?`<div class="ad">${esc(a.since)}</div>`:''}</div></div>`).join('')}</div>`;
  if(u){ const st2=(l,v)=>`<div class="dstat"><div class="l">${l}</div><div class="v">${v}</div></div>`;
    h+=`<div class="dstats">${st2('Yük','%'+fmt(u.load))}${st2('Akü','%'+fmt(u.charge))}${st2('Kalan süre',fmt(u.runtime)+' dk')}${st2('Giriş',fmt(avg(u.in_v))+' V')}${st2('Çıkış',fmt(avg(u.out_v))+' V')}${st2('Frekans',fmt(u.out_freq!=null?u.out_freq:u.in_freq,1)+' Hz')}${u.batt_temp!=null?st2('Akü sıcaklığı',fmt(u.batt_temp)+' °C'):''}${u.out_power!=null?st2('Çıkış gücü',fmt(u.out_power/1000,1)+' kW'):''}</div>`;
    h+=`<div class="chart" id="chL"></div><div class="chart" id="chB"></div><div class="chart" id="chV"></div>`;
  }
  const groups={}; (d.detail||[]).forEach(r=>(groups[r.group]=groups[r.group]||[]).push(r));
  h+=`<div class="panel" style="padding:14px 16px"><div style="display:flex;align-items:center;gap:10px;margin-bottom:10px"><b style="font-size:14px">Tüm değerler</b>
     ${d.discovery?`<span class="muted" style="font-size:12px">${esc(d.discovery.count)} değer · ${esc(d.discovery.how)}</span>`:''}
     <span style="margin-left:auto"></span>${dev.protocol==='snmp'?'<button class="link" id="drRe">Yeniden keşfet</button><button class="link" id="drLive">Tek UPS canlı izlemede aç</button>':''}<a href="http://${esc(dev.host)}/" target="_blank" rel="noopener" style="font-size:12.5px">Web arayüzü ↗</a></div>
     <div class="dgroups">${Object.keys(groups).map(g=>`<div><h5>${esc(g)}</h5><table>${groups[g].map(r=>`<tr><td>${esc(r.label)}</td><td class="${r.alarm?'alarm':''}">${esc(r.text)}</td></tr>`).join('')}</table></div>`).join('')||'<span class="muted">Veri yok.</span>'}</div></div>`;
  $('#drB').innerHTML=h; $('#drB').scrollTop=keepScroll;
  if(u){ const H=d.hist||[], col=i=>H.map(p=>[p[0],p[i]]);
    const ph=[2,3,4].filter(i=>H.some(p=>p[i]!=null));
    lineChart($('#chL'),'Yük (%)',ph.length>1?ph.map((i,k)=>({n:'L'+(i-1),c:['--s1','--s2','--s3'][k],p:col(i)})):[{n:'Yük',c:'--s1',p:col(1)}],{min:0,max:100,unit:'%'});
    lineChart($('#chB'),'Akü doluluk (%)',[{n:'Akü',c:'--ok',p:col(5)}],{min:0,max:100,unit:'%'});
    lineChart($('#chV'),'Gerilim (V)',[{n:'Giriş',c:'--s1',p:col(7)},{n:'Çıkış',c:'--s2',p:col(8)}],{unit:' V'});
  }
  if($('#drRe'))$('#drRe').onclick=async()=>{ if(!confirm('Bu cihaz için bilinen bütün OID\'ler yeniden denenecek. Devam edilsin mi?'))return; const r=await api('/api/fleet/rediscover',{id:dev.id}); if(!r.ok)alert(r.error)};
  if($('#drLive'))$('#drLive').onclick=()=>{closeDrawer();$('#mHost').value=dev.host;$('#mComm').value=dev.community||'public';$('#mVer').value=dev.version||'1';show('live')};
}
function lineChart(el,title,series,o){ if(!el)return; o=o||{};
  const pts=series.flatMap(s=>s.p.filter(p=>p[1]!=null)); 
  const legend=series.length>1?`<span class="lg">${series.map(s=>`<span><i style="background:${css(s.c)}"></i>${esc(s.n)}</span>`).join('')}</span>`:'';
  if(pts.length<2){el.innerHTML=`<h4>${esc(title)}${legend}</h4><div class="empty" style="padding:30px">Grafik için veri toplanıyor…</div>`;return}
  const W=Math.max(300,el.clientWidth-28), H=170, L=40, R=12, T=10, B=22, pw=W-L-R, ph=H-T-B;
  const t0=Math.min(...pts.map(p=>p[0])), t1=Math.max(...pts.map(p=>p[0]),t0+1000);
  let lo=o.min, hi=o.max; if(lo==null||hi==null){const vs=pts.map(p=>p[1]); let a=Math.min(...vs), b=Math.max(...vs); const pad=Math.max(2,(b-a)*.2); lo=Math.floor(a-pad); hi=Math.ceil(b+pad)}
  const X=t=>L+(t-t0)/(t1-t0)*pw, Y=v=>T+ph-(v-lo)/(hi-lo)*ph;
  let g=''; for(let k=0;k<=4;k++){const v=lo+(hi-lo)*k/4, y=Y(v); g+=`<line x1="${L}" x2="${W-R}" y1="${y}" y2="${y}" stroke="${css('--grid')}" stroke-width="1"/><text x="${L-6}" y="${y+3.5}" text-anchor="end">${fmt(v,hi-lo<10?1:0)}</text>`}
  const tf=t=>new Date(t).toLocaleTimeString('tr-TR',t1-t0<300000?{hour:'2-digit',minute:'2-digit',second:'2-digit'}:{hour:'2-digit',minute:'2-digit'});
  for(let k=0;k<=3;k++){const t=t0+(t1-t0)*k/3; g+=`<text x="${X(t)}" y="${H-5}" text-anchor="${k==0?'start':k==3?'end':'middle'}">${tf(t)}</text>`}
  const paths=series.map(s=>{let d='',pen=false; s.p.forEach(p=>{ if(p[1]==null){pen=false;return} d+=(pen?'L':'M')+X(p[0]).toFixed(1)+' '+Y(p[1]).toFixed(1); pen=true}); return `<path d="${d}" fill="none" stroke="${css(s.c)}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`}).join('');
  el.innerHTML=`<h4>${esc(title)}${legend}</h4><svg viewBox="0 0 ${W} ${H}" style="height:${H}px">${g}${paths}<g class="hov" style="display:none"><line y1="${T}" y2="${T+ph}" stroke="${css('--dim2')}" stroke-dasharray="3 3"/>${series.map(s=>`<circle r="4.5" fill="${css(s.c)}" stroke="${css('--panel')}" stroke-width="2"/>`).join('')}</g><rect x="${L}" y="${T}" width="${pw}" height="${ph}" fill="transparent"/></svg><div class="tip"></div>`;
  const svg=el.querySelector('svg'), hov=svg.querySelector('.hov'), tip=el.querySelector('.tip'), times=series[0].p.map(p=>p[0]);
  svg.querySelector('rect').onmousemove=e=>{ const r=svg.getBoundingClientRect(), mx=(e.clientX-r.left)*W/r.width; const t=t0+(mx-L)/pw*(t1-t0);
    let i=0,best=1e18; times.forEach((tt,k)=>{const dd=Math.abs(tt-t); if(dd<best){best=dd;i=k}});
    const x=X(times[i]); hov.style.display=''; const ln=hov.querySelector('line'); ln.setAttribute('x1',x); ln.setAttribute('x2',x);
    hov.querySelectorAll('circle').forEach((c,k)=>{const v=series[k].p[i]&&series[k].p[i][1]; c.style.display=v==null?'none':''; if(v!=null){c.setAttribute('cx',x);c.setAttribute('cy',Y(v))}});
    tip.innerHTML=`<div class="tt">${new Date(times[i]).toLocaleTimeString('tr-TR')}</div>`+series.map(s=>{const v=s.p[i]&&s.p[i][1];return `<div><i style="background:${css(s.c)}"></i>${esc(s.n)}: <b>${v==null?'–':fmt(v,1)+(o.unit||'')}</b></div>`}).join('');
    tip.style.display='block'; const px=x*r.width/W+14; tip.style.left=Math.min(px, r.width-tip.offsetWidth)+'px'; tip.style.top='34px'};
  svg.querySelector('rect').onmouseleave=()=>{hov.style.display='none';tip.style.display='none'};
}

// ======================================================================
//  Alarmlar ve kayitlar
// ======================================================================
let AL_LVL='';
$$('#alLvl button').forEach(b=>b.onclick=()=>{AL_LVL=b.dataset.l;$$('#alLvl button').forEach(x=>x.classList.toggle('on',x===b));renderAlarms()});
$$('#alView button').forEach(b=>{b.classList.toggle('on',b.dataset.v===AL_VIEW); b.onclick=()=>{AL_VIEW=b.dataset.v;localStorage.setItem('alView',AL_VIEW);$$('#alView button').forEach(x=>x.classList.toggle('on',x===b));renderAlarms()}});
$('#alGrp').checked=AL_GRP; $('#alGrp').onchange=()=>{AL_GRP=$('#alGrp').checked;localStorage.setItem('alGrp',AL_GRP?'1':'0');renderAlarms()};
$('#alQ').oninput=()=>renderAlarms(); $('#alDev').onchange=()=>renderAlarms();
let AL_SRC='', AL_ARCH=null;
async function loadArchives(){ const r=await api('/api/events/archives'); const sel=$('#alSrc'), cur=sel.value;
  sel.innerHTML='<option value="">Güncel kayıt</option>'+(r.archives||[]).map(a=>`<option value="${esc(a.name)}">Arşiv: ${esc(a.time)} (${a.rows} satır)</option>`).join('');
  sel.value=[...sel.options].some(o=>o.value===cur)?cur:''}
$('#alSrc').onchange=async()=>{ AL_SRC=$('#alSrc').value; AL_ARCH=null;
  if(AL_SRC){const r=await api('/api/events/archive?name='+encodeURIComponent(AL_SRC)); AL_ARCH=r.events||[]}
  $('#alCsv').href=AL_SRC?'/api/events/archive?download=1&name='+encodeURIComponent(AL_SRC):'/api/events.csv'; renderAlarms()};
$('#alReset').onclick=async()=>{ if(!confirm('Alarm geçmişi sıfırlansın mı?\n\nKayıtlar silinmez: dosya kayitlar/arsiv/ klasörüne taşınır ve buradaki "Güncel kayıt / Arşiv" listesinden her zaman açılabilir. Hâlâ aktif olan alarmlar yeni kayda tekrar yazılır.'))return;
  const r=await api('/api/events/reset',{}); if(!r.ok){alert(r.error||'Sıfırlanamadı');return}
  await loadArchives(); $('#alSrc').value=''; AL_SRC='';AL_ARCH=null; $('#alCsv').href='/api/events.csv'; await pollFleet(); renderAlarms();
  $('#alFile').textContent=r.archived?'Önceki kayıt arşivlendi: '+r.archived:'Sıfırlandı.'};
async function loadIgnore(){ const r=await api('/api/ignore'); $('#igText').value=(r.items||[]).join('\n'); $('#igFile').textContent=r.file||''}
$('#igSave').onclick=async()=>{ const r=await api('/api/ignore',{text:$('#igText').value}); $('#igText').value=(r.items||[]).join('\n'); $('#igMsg').textContent=r.ok?'Kaydedildi. Bir sonraki okumada geçerli olur.':(r.error||'Kaydedilemedi'); pollFleet()};
async function ignoreAlarm(name){ const base=ignBase(name); if(!base)return;
  if(!confirm('"'+base+'" yok sayılsın mı?\n\nBu alarm artık ekranda ve alarm sayısında görünmez. İsterseniz sonra "Yok sayılan alarmlar" bölümünden geri alabilirsiniz.'))return;
  const r=await api('/api/ignore',{add:base}); $('#igText').value=(r.items||[]).join('\n'); $('#igMsg').textContent=r.ok?'"'+base+'" eklendi.':(r.error||'Eklenemedi'); pollFleet()}
function fillIgPick(){ const sel=$('#igPick'); if(!sel||document.activeElement===sel||!FS)return;
  const ig=$('#igText').value.split('\n').map(x=>_fold(x.trim())).filter(Boolean), isIg=n=>ig.some(w=>_fold(n).includes(w));
  const act=new Set(), seen=new Map();
  activeAlarms(FS.devices||[]).forEach(a=>{ if(a.down||!canIgnore(a.name))return; const b=ignBase(a.name); act.add(b); seen.set(_fold(b),b)});
  (FS.events||[]).forEach(e=>{ if(e.level!=='alarm'||!canIgnore(e.text))return; const b=ignBase(e.text); if(b&&!seen.has(_fold(b)))seen.set(_fold(b),b)});
  const items=[...seen.values()].filter(b=>!isIg(b)).sort((a,b)=>(act.has(b)-act.has(a))||a.localeCompare(b,'tr'));
  const sig=items.join('|')+[...act].join('|'); if(sel.dataset.sig===sig)return; sel.dataset.sig=sig; const cur=sel.value;
  sel.innerHTML='<option value="">Alarm seçin…</option>'+items.map(b=>`<option value="${esc(b)}">${act.has(b)?'● ':''}${esc(b)}${act.has(b)?' (şu an aktif)':''}</option>`).join('');
  sel.value=items.includes(cur)?cur:''; $('#igAdd').disabled=!sel.value}
$('#igPick').onchange=()=>{$('#igAdd').disabled=!$('#igPick').value};
$('#igAdd').onclick=async()=>{ const v=$('#igPick').value; if(!v)return; await ignoreAlarm(v); $('#igPick').dataset.sig=''; fillIgPick()};
loadArchives(); loadIgnore();
function renderAlarms(){ if(!FS)return; fillIgPick(); const ds=FS.devices||[], acts=activeAlarms(ds), ev=AL_SRC&&AL_ARCH?AL_ARCH:(FS.events||[]);
  const today=new Date(Date.now()-new Date().getTimezoneOffset()*60000).toISOString().slice(0,10);
  const evToday=ev.filter(e=>String(e.time).startsWith(today)), alToday=evToday.filter(e=>e.level==='alarm').length;
  const tile=(cls,ic,l,v,s)=>`<div class="tile ${cls}"><div class="tico ${cls}">${ic}</div><div><div class="tl">${l}</div><div class="tv">${v}</div><div class="ts">${s}</div></div></div>`;
  $('#alTiles').innerHTML=tile(acts.length?'bad':'ok',IC.bell,'Aktif alarm',FS.running?acts.length:'–',FS.running?'Şu an':'İzleme kapalı')+
    tile(ds.filter(d=>(d.alarms||[]).length).length?'warn':'ok',IC.alert,'Alarmlı cihaz',ds.filter(d=>(d.alarms||[]).length).length,ds.length+' cihazdan')+
    tile(ds.filter(d=>d.ok===false).length?'bad':'ok',IC.off,'Cevapsız cihaz',ds.filter(d=>d.ok===false).length,'İletişim yok')+
    tile('',IC.load,'Bugünkü olay',evToday.length,alToday+' yeni alarm');
  $('#alActC').textContent=acts.length+' kayıt';
  if(AL_VIEW==='grp'&&acts.length){ const grp=groupActive(acts);
    $('#alAct').innerHTML=`<table><tr><th>Alarm</th><th>Cihazlar</th><th style="width:90px">Sayı</th><th></th></tr>${grp.map(g=>{const c=g.down?'bad':g.batt?'ser':g.esik?'warn':'bad';
      return `<tr><td class="alarm" style="color:var(--${c})"><b>${esc(g.esik?ignBase(g.name):g.name)}</b>${g.esik?' <span class="muted" style="font-weight:400">'+esc((String(g.name).match(/\((sınır[^)]*)\)/)||['',''])[1])+'</span>':''}</td><td><div class="chips" style="margin:0">${g.devs.map(d=>`<span class="chip" data-dev="${esc(d.device.id)}">${esc(d.device.name)}${esc(esikVal(g,d))}</span>`).join('')}</div></td><td>${g.devs.length} cihaz</td><td style="text-align:right">${g.down||!canIgnore(g.raw||g.name)?'':`<button class="link" data-ign="${esc(g.raw||g.name)}">Yok say</button>`}</td></tr>`}).join('')}</table>`;
  } else
  $('#alAct').innerHTML=acts.length?`<table><tr><th>Cihaz</th><th>Tür</th><th>Alarm</th><th>Ne zamandır</th><th></th></tr>${acts.map(a=>`<tr data-dev="${esc(a.d.device.id)}" style="cursor:pointer"><td><b>${esc(a.d.device.name)}</b> <span class="muted mono">${esc(a.d.device.host)}</span></td><td>${esc((FS.type_names||{})[a.d.device.type]||'')}</td><td class="alarm">${esc(a.name)}</td><td>${esc(a.since||'-')}</td><td style="text-align:right">${a.down||!canIgnore(a.name)?'':`<button class="link" data-ign="${esc(a.name)}">Yok say</button>`}</td></tr>`).join('')}</table>`:`<div class="empty">${IC.ok}${FS.running?'Aktif alarm yok':'İzleme kapalı'}</div>`;
  $$('#alAct [data-dev]').forEach(c=>c.onclick=()=>openDrawer(c.dataset.dev));
  $$('#alAct [data-ign]').forEach(b=>b.onclick=e=>{e.stopPropagation();ignoreAlarm(b.dataset.ign)});
  const sel=$('#alDev'), cur=sel.value, names=[...new Set(ev.map(e=>e.device))].sort();
  if(sel.options.length-1!==names.length){sel.innerHTML='<option value="">Tüm cihazlar</option>'+names.map(n=>`<option>${esc(n)}</option>`).join(''); sel.value=cur}
  const q=$('#alQ').value.toLowerCase(), rows=ev.filter(e=>(!AL_LVL||e.level===AL_LVL)&&(!sel.value||e.device===sel.value)&&(!q||(e.device+' '+e.text+' '+e.host).toLowerCase().includes(q)));
  if(!/arşivlendi/.test($('#alFile').textContent)||AL_SRC)$('#alFile').textContent=AL_SRC?'Arşiv: kayitlar/arsiv/'+AL_SRC:(FS.events_file?'Kayıt dosyası: '+FS.events_file:'');
  if(AL_GRP&&rows.length){ const gr=groupEvents(rows);
    $('#alHist').innerHTML=`<table><tr><th>Zaman</th><th>Durum</th><th>Olay</th><th>Cihazlar</th></tr>${gr.map(e=>`<tr><td class="mono">${esc(e.time)}</td><td><span class="lvl ${esc(e.level)}"><i></i>${e.level==='alarm'?'Alarm':e.level==='ok'?'Düzeldi':'Bilgi'}</span></td><td><b>${esc(e.text)}</b></td><td><div class="chips" style="margin:0">${e.devs.map((n,i)=>`<span class="chip" title="${esc(e.hosts[i]||'')}">${esc(n)}</span>`).join('')}</div></td></tr>`).join('')}</table>`;
    return }
  $('#alHist').innerHTML=rows.length?`<table><tr><th>Zaman</th><th>Durum</th><th>Cihaz</th><th>IP</th><th>Olay</th></tr>${rows.map(e=>`<tr><td class="mono">${esc(e.time)}</td><td><span class="lvl ${esc(e.level)}"><i></i>${e.level==='alarm'?'Alarm':e.level==='ok'?'Düzeldi':'Bilgi'}</span></td><td><b>${esc(e.device)}</b></td><td class="mono">${esc(e.host)}</td><td>${esc(e.text)}</td></tr>`).join('')}</table>`:'<div class="empty">Kayıt yok.</div>';
}
// ======================================================================
//  Sesli uyari
// ======================================================================
const SND_DEF={3:'raid',2:'beep',1:'gong',0:'chime'};
const SND_OPTS=[['raid','Siren (~11 sn)'],['beep','İkili bip (~2 sn)'],['triple','Hızlı üçlü bip (~1 sn)'],['gong','Gong, dıng-dong (~3 sn)'],['chime','Yumuşak iki nota (~1 sn)'],['file','Kendi ses dosyam (MP3)'],['none','Sessiz']];
const SND={on:localStorage.getItem('snOn')!=='0', rep:+(localStorage.getItem('snRep')??30), vol:+(localStorage.getItem('snVol')||70), t:{}};
[3,2,1,0].forEach(k=>{ SND.t[k]=localStorage.getItem('snT'+k)||SND_DEF[k] });
if(!localStorage.getItem('snT3')&&localStorage.getItem('snType'))SND.t[3]=localStorage.getItem('snType');     // eski tek ses ayari
if(!localStorage.getItem('snT0')&&localStorage.getItem('snClear')==='0')SND.t[0]='none';
const usesFile=()=>Object.values(SND.t).includes('file');
let ACX=null, SEEN=null, RINGING=false, LAST_RING=0, RING_TIMER=null, PLAY_END=0;
let MASTER=null;
function master(a){ if(!MASTER){MASTER=a.createGain();MASTER.connect(a.destination)} return MASTER}
function stopSound(){ PLAY_END=0; if(MASTER){try{MASTER.disconnect()}catch(e){} MASTER=null} }
function actx(){ if(!ACX){const C=window.AudioContext||window.webkitAudioContext; if(C)ACX=new C()} return ACX}
function unlockAudio(){ const a=actx(); if(a&&a.state==='suspended')a.resume(); if(usesFile()&&!SND_BUF)loadSoundFile(); setTimeout(updMute,100)}
document.addEventListener('pointerdown',unlockAudio); document.addEventListener('keydown',unlockAudio);
function tone(a,f,t0,d,type,g){ const o=a.createOscillator(), v=a.createGain(); o.type=type; o.frequency.setValueAtTime(f,t0);
  v.gain.setValueAtTime(0.0001,t0); v.gain.exponentialRampToValueAtTime(g,t0+0.02); v.gain.setValueAtTime(g,t0+d-0.05); v.gain.exponentialRampToValueAtTime(0.0001,t0+d);
  o.connect(v); v.connect(master(a)); o.start(t0); o.stop(t0+d+0.02)}
function beep(a,g,t){ for(let i=0;i<6;i++){tone(a,i%2?660:960,t+i*0.32,0.3,'square',g*0.55);tone(a,i%2?1320:1920,t+i*0.32,0.3,'sine',g*0.25)} }
function airRaid(a,g,t){ // sivil savunma / hava saldirisi sireni: yavasca yukselip alcalan ulama, ~11 sn
  const dur=11, out=a.createGain(); out.gain.setValueAtTime(0.0001,t); out.gain.exponentialRampToValueAtTime(g,t+0.8);
  out.gain.setValueAtTime(g,t+dur-1.2); out.gain.exponentialRampToValueAtTime(0.0001,t+dur);
  const comp=a.createDynamicsCompressor(); out.connect(comp); comp.connect(master(a));
  const lfo=a.createOscillator(), lg=a.createGain(); lfo.frequency.value=6; lg.gain.value=7; lfo.connect(lg);
  [[1,'sawtooth',0.45],[1.5,'square',0.18],[2,'sine',0.25]].forEach(([m,type,v])=>{
    const o=a.createOscillator(), og=a.createGain(); o.type=type; og.gain.value=v; lg.connect(o.frequency);
    const f=o.frequency; f.setValueAtTime(180*m,t);
    f.exponentialRampToValueAtTime(820*m,t+3.2); f.setValueAtTime(820*m,t+4.2); f.exponentialRampToValueAtTime(380*m,t+6.4);
    f.exponentialRampToValueAtTime(820*m,t+8.2); f.exponentialRampToValueAtTime(160*m,t+dur);
    o.connect(og); og.connect(out); o.start(t); o.stop(t+dur+0.05)});
  lfo.start(t); lfo.stop(t+dur+0.05)}
let SND_BUF=null, SND_BUF_V=0;
async function loadSoundFile(){ const a=actx(); if(!a){SND_BUF=null;return}
  try{ const r=await fetch('/alarm-sesi?v='+(++SND_BUF_V)); if(!r.ok){SND_BUF=null;return} SND_BUF=await a.decodeAudioData(await r.arrayBuffer()) }catch(e){SND_BUF=null} }
function playFile(a,g,t){ const src=a.createBufferSource(), v=a.createGain(); src.buffer=SND_BUF; v.gain.value=g*3; src.connect(v); v.connect(master(a)); src.start(t)}
function triple(a,g,t){ for(let r=0;r<2;r++)for(let i=0;i<3;i++){tone(a,2100,t+r*0.55+i*0.13,0.1,'square',g*0.4);tone(a,1050,t+r*0.55+i*0.13,0.1,'sine',g*0.3)} }
function gong(a,g,t){ [[659,0],[523,0.75],[659,1.6],[523,2.35]].forEach(([f,d])=>{ [1,2.01,3.02].forEach((m,j)=>{ const o=a.createOscillator(), v=a.createGain(); o.type='sine'; o.frequency.value=f*m;
    v.gain.setValueAtTime(0.0001,t+d); v.gain.exponentialRampToValueAtTime(g*[0.7,0.25,0.1][j],t+d+0.015); v.gain.exponentialRampToValueAtTime(0.0001,t+d+1.4);
    o.connect(v); v.connect(master(a)); o.start(t+d); o.stop(t+d+1.45)})})}
function chimeT(a,g,t){ tone(a,880,t,0.35,'sine',g*0.7); tone(a,1318,t+0.18,0.5,'sine',g*0.7)}
// Calan sesin ne zaman bitecegi: ses calarken gelen yeni alarmlar ayni sese dahil olur, bastan baslatmaz
const SND_LEN={beep:2,triple:1.3,gong:3.8,chime:0.8,raid:11};
const sndLen=type=>type==='file'?(SND_BUF?SND_BUF.duration:11):(SND_LEN[type]||11);
const playing=()=>Date.now()<PLAY_END;
function playType(type,g){ const a=actx(); if(!a||a.state!=='running')return false; if(!type||type==='none')return true; const t=a.currentTime+0.05;
  PLAY_END=Math.max(PLAY_END,Date.now()+sndLen(type)*1000+300);
  if(type==='file'){ if(SND_BUF)playFile(a,g,t); else airRaid(a,g,t) }
  else if(type==='beep')beep(a,g,t); else if(type==='triple')triple(a,g,t); else if(type==='gong')gong(a,g,t); else if(type==='chime')chimeT(a,g,t); else airRaid(a,g,t); return true}
function siren(sev){ return playType(SND.t[sev==null?3:sev],0.3*SND.vol/100)}
async function soundInfo(){ const r=await api('/api/sound/info');
  $('#snFileInfo').innerHTML=r.file?`<span style="color:var(--ok)">✔ ${esc(r.file)}</span> <span class="muted">(${(r.size/1048576).toFixed(1)} MB, program klasöründe)</span>`:'<span class="muted">Henüz ses dosyası yok. MP3 seçin; dosya program klasörüne <b>alarm_sesi.mp3</b> olarak kopyalanır.</span>';
  $('#snFileBox').style.display=usesFile()?'':'none'; if(r.file&&!SND_BUF)loadSoundFile()}
$('#snFile').onchange=async()=>{ const f=$('#snFile').files[0]; if(!f)return; $('#snFileInfo').textContent='Yükleniyor…';
  const data=await new Promise((ok,no)=>{const rd=new FileReader(); rd.onload=()=>ok(String(rd.result).split(',')[1]); rd.onerror=no; rd.readAsDataURL(f)});
  const r=await api('/api/sound',{name:f.name,data}); if(!r.ok){$('#snFileInfo').innerHTML=`<span class="alarm">${esc(r.error)}</span>`;return}
  SND_BUF=null; await loadSoundFile(); soundInfo(); $('#snFile').value=''};
function chime(){ playType(SND.t[0],0.3*SND.vol/100)}
function updMute(){ const blocked=SND.on&&RINGING&&(!ACX||ACX.state!=='running'); $('#muteBtn').classList.toggle('on',RINGING&&!blocked); $('#unlockBtn').classList.toggle('on',blocked)}
let CUR_SEV=3, RING_SEV=0;
// Cihaz hafizasi (sayfa yenilenince ayni alarmlar icin yeniden calmamak icin) 5 dk tutulur
const REARM_MS=5*60000;
// ----- Acilir uyarilar (sag ust): en fazla 4, sesi kalici kapat, 5 dk sustur -----
let TOASTS=[], TOAST_MORE=0, SNOOZE_UNTIL=+(localStorage.getItem('snoozeUntil')||0);
const snoozed=()=>Date.now()<SNOOZE_UNTIL;
const SEV_COL={3:'--bad',2:'--ser',1:'--warn',0:'--ok'};
function toastNew(acts,sev){ if(snoozed()||!acts.length)return; TOASTS=TOASTS.filter(t=>!t.clear); const grp=groupActive(acts), g=grp[0];
  const devs=[...new Set(acts.map(a=>a.d.device.name))], ids=[...new Set(acts.map(a=>a.d.device.id))];
  const title=(g.down?'İletişim yok':g.esik?ignBase(g.name):g.name), last=TOASTS[0];
  if(last&&!last.clear&&Date.now()-last.t<20000&&last.title===title){ // ayni dalga: tek uyarida topla
    devs.forEach(n=>{if(!last.devs.includes(n))last.devs.push(n)}); last.sev=Math.max(last.sev,sev); last.more=Math.max(last.more,grp.length-1); renderToasts(); return}
  TOASTS.unshift({id:Date.now()+Math.random(),t:Date.now(),title,devs,ids,sev,more:grp.length-1});
  if(TOASTS.length>4){TOAST_MORE+=TOASTS.length-4; TOASTS=TOASTS.slice(0,4)} renderToasts()}
function toastClear(){ if(snoozed()||!TOASTS.length)return; TOASTS=TOASTS.filter(t=>!t.clear);
  const t={id:Date.now(),t:Date.now(),title:'Bütün alarmlar bitti',devs:[],ids:[],sev:0,more:0,clear:true}; TOASTS.unshift(t); TOASTS=TOASTS.slice(0,4); renderToasts();
  setTimeout(()=>{TOASTS=TOASTS.filter(x=>x!==t); renderToasts()},20000)}
let TOAST_SHOWN=new Set();
function renderBar(){ const box=$('#toasts'); if(!box)return; const sn=snoozed();
  box.classList.toggle('on',TOASTS.length>0||sn);
  $('#tSnd').textContent=SND.on?'Sesi kapat':'Sesi aç'; $('#tSnd').classList.toggle('on',!SND.on);
  if(sn){const r=Math.ceil((SNOOZE_UNTIL-Date.now())/1000); $('#tSnooze').textContent='Susturuldu '+Math.floor(r/60)+':'+String(r%60).padStart(2,'0')+' · geri al'; $('#tSnooze').classList.add('on')}
  else {$('#tSnooze').textContent='5 dk sustur'; $('#tSnooze').classList.remove('on')}
  $('#tTitle').textContent=TOASTS.filter(t=>!t.clear).length?'Yeni alarmlar':(sn?'Uyarılar susturuldu':'Uyarılar')}
function renderToasts(){ if(!$('#toasts'))return; renderBar();
  $('#tList').innerHTML=TOASTS.map(t=>`<div class="toast${TOAST_SHOWN.has(t.id)?'':' new'}" data-tid="${t.id}" style="--st:var(${SEV_COL[t.sev]||'--bad'})"><div class="ti">${t.clear?IC.ok:t.sev===3&&/akü|şebeke/i.test(t.title)?IC.batt:IC.alert}</div>
    <div style="min-width:0"><div class="tt">${esc(t.title)}${t.devs.length>1?` · ${t.devs.length} cihaz`:''}</div>${t.devs.length?`<div class="tm">${esc(devList(t.devs))}</div>`:''}
    <div class="tc">${new Date(t.t).toLocaleTimeString('tr-TR')}${t.more>0?` · +${t.more} alarm türü daha`:''}</div></div><button class="tx" title="Kapat">×</button></div>`).join('')+
    (TOAST_MORE?`<div class="tmore">${TOAST_MORE} eski uyarı gizlendi · tamamı Alarmlar sayfasında</div>`:'');
  TOAST_SHOWN=new Set(TOASTS.map(t=>t.id));
  $$('#tList .toast').forEach(el=>{ const t=TOASTS.find(x=>String(x.id)===el.dataset.tid);
    el.onclick=()=>{ if(t&&t.ids&&t.ids[0])openDrawer(t.ids[0]); else show('alarms')};
    el.querySelector('.tx').onclick=e=>{e.stopPropagation(); TOASTS=TOASTS.filter(x=>x!==t); if(!TOASTS.length)TOAST_MORE=0; renderToasts()}})}
setInterval(()=>{ if(SNOOZE_UNTIL&&!snoozed()){SNOOZE_UNTIL=0;localStorage.removeItem('snoozeUntil')} if(SNOOZE_UNTIL||TOASTS.length)renderBar()},1000);
function ringAlarm(){ if(!SND.on||!RINGING||!CUR_SEV||snoozed())return; if(playing())stopSound(); siren(CUR_SEV); RING_SEV=CUR_SEV; LAST_RING=Date.now(); clearTimeout(RING_TIMER);
  if(SND.rep>0)RING_TIMER=setTimeout(()=>{ if(RINGING)ringAlarm() },SND.rep*1000); updMute()}
// Ses: alarmsiz bir cihaz alarma gecince (ya da cihazin alarm onemi yukselince) calar.
// Ses CALARKEN gelen yeni alarmlar (40 tane de olsa) ayni sese dahil olur, ses bastan baslamaz.
// Ses bittikten sonra gelen yeni alarm yeniden caldirir. Daha onemli bir alarm gelirse (or. esikten kritige) hemen o ses calar.
// Alarmdaki bir cihaza yeni alarm eklenmesi ve deger degisimleri ("Aküde geçen süre: 87 sn") caldirmaz. Bitti sesi butun alarmlar bitince bir kez calar.
let SEEN_DEV=null;
let SEV_DEV=new Map();
function soundCheck(){ if(!FS)return; const acts=FS.running?activeAlarms(FS.devices||[]):[];
  const keys=new Set(acts.map(a=>a.d.device.id+'|'+(a.down?'__iletisim__':(a.key||a.name)))), devs=new Set(acts.map(a=>a.d.device.id));
  const sevNow=new Map(); acts.forEach(a=>{ const k=a.d.device.id, v=sevOf(a); if(!sevNow.has(k)||sevNow.get(k)<v)sevNow.set(k,v)});
  CUR_SEV=Math.max(0,...sevNow.values()); const audible=v=>(SND.t[v]||'none')!=='none';
  if(SEEN===null){ // sayfa yenilendi / program yeniden acildi: 15 dk icindeki son durumu hatirla, ayni alarmlar icin yeniden calma
    let old=null; try{old=JSON.parse(localStorage.getItem('sesDurumu')||'null')}catch(e){}
    const fresh=old&&Date.now()-old.t<15*60000;
    SEEN=fresh?new Set(old.keys):new Set(); SEEN_DEV=new Map((fresh?old.devs:[]).map(k=>[k,Date.now()])); SEV_DEV=new Map(fresh?Object.entries(old.sev||{}):[]);
    if(fresh&&old.ringing&&keys.size)RINGING=true; else if(!fresh&&keys.size){SEEN=keys; devs.forEach(k=>SEEN_DEV.set(k,Date.now())); SEV_DEV=new Map(sevNow); RINGING=audible(CUR_SEV); ringAlarm(); toastNew(acts,CUR_SEV); saveSes(); updMute(); return}
    if(RINGING)ringAlarm() }
  const prevDevs=new Set([...SEEN].map(k=>k.split('|')[0])), now=Date.now(), isNew=k=>!prevDevs.has(k)||sevNow.get(k)>(+SEV_DEV.get(k)||0);
  const newDevs=[...devs].filter(isNew), gone=[...SEEN].some(k=>!keys.has(k)), newSev=Math.max(0,...newDevs.map(k=>sevNow.get(k)));
  if(newDevs.length&&audible(newSev)&&!snoozed()){ const up=newSev>(RING_SEV||0); RINGING=true; if(!playing()||up){RING_SEV=CUR_SEV;ringAlarm()} }
  else if(gone&&!keys.size&&SND.on)chime();
  if(!keys.size&&RINGING){RINGING=false;RING_SEV=0;clearTimeout(RING_TIMER);stopSound()} SEEN=keys; devs.forEach(k=>SEEN_DEV.set(k,now));
  sevNow.forEach((v,k)=>SEV_DEV.set(k,v)); [...SEV_DEV.keys()].forEach(k=>{ if(!devs.has(k)&&now-(SEEN_DEV.get(k)||0)>REARM_MS)SEV_DEV.delete(k)});
  const entered=newDevs;
  if(entered.length)toastNew(acts.filter(a=>entered.includes(a.d.device.id)),Math.max(0,...entered.map(k=>sevNow.get(k)))); else if(gone&&!keys.size)toastClear();
  saveSes(); updMute()}
function saveSes(){ try{localStorage.setItem('sesDurumu',JSON.stringify({t:Date.now(),keys:[...SEEN],devs:[...SEEN_DEV.keys()].filter(k=>Date.now()-SEEN_DEV.get(k)<REARM_MS),sev:Object.fromEntries(SEV_DEV),ringing:RINGING}))}catch(e){} }
$('#muteBtn').onclick=()=>{RINGING=false;RING_SEV=0;clearTimeout(RING_TIMER);stopSound();saveSes();updMute()};
$('#unlockBtn').onclick=()=>{unlockAudio(); setTimeout(()=>{ if(RINGING)ringAlarm() },150)};

// ----- Bildirimler sayfasi -----
$$('.sndr select').forEach(s=>s.innerHTML=SND_OPTS.map(o=>`<option value="${o[0]}">${o[1]}</option>`).join(''));
function setSnd(){ [3,2,1,0].forEach(k=>$('#snT'+k).value=SND.t[k]); $('#snOn').checked=SND.on; $('#snRep').value=String(SND.rep); $('#snVol').value=SND.vol; $('#snVolT').textContent='%'+SND.vol}
function saveSnd(){ SND.on=$('#snOn').checked; SND.rep=+$('#snRep').value; SND.vol=+$('#snVol').value;
  [3,2,1,0].forEach(k=>{SND.t[k]=$('#snT'+k).value; localStorage.setItem('snT'+k,SND.t[k])});
  $('#snFileBox').style.display=usesFile()?'':'none'; if(usesFile()&&!SND_BUF)loadSoundFile();
  localStorage.setItem('snOn',SND.on?'1':'0'); localStorage.setItem('snRep',SND.rep); localStorage.setItem('snVol',SND.vol); setSnd(); updMute()}
['#snOn','#snRep','#snVol','#snT3','#snT2','#snT1','#snT0'].forEach(s=>$(s).onchange=saveSnd); $('#snVol').oninput=saveSnd;
const trySound=k=>{unlockAudio(); stopSound(); setTimeout(()=>{ if(!siren(k))alert('Tarayıcı sesi başlatamadı. Bilgisayarın sesinin açık olduğundan emin olun.') },150)};
$('#snTest').onclick=()=>trySound(3); $$('[data-try]').forEach(b=>b.onclick=()=>trySound(+b.dataset.try));
$('#snDef').onclick=()=>{ [3,2,1,0].forEach(k=>$('#snT'+k).value=SND_DEF[k]); saveSnd()};
// ----- Esik alarmlari -----
const TH_KEYS=['load_high','charge_low','runtime_low','batt_temp_high','out_v_dev','in_v_dev','delay']; let TH_DEF={};
function thFill(c){ $('#thOn').checked=!!c.enabled; TH_KEYS.forEach(k=>$('#th_'+k).value=c[k]??0)}
async function loadThresh(){ const r=await api('/api/thresholds'); if(!r.ok)return; TH_DEF=r.defaults||{}; thFill(r.cfg); $('#thFile').textContent=r.file||'esikler.json'}
$('#thSave').onclick=async()=>{ const cfg={enabled:$('#thOn').checked}; TH_KEYS.forEach(k=>cfg[k]=+$('#th_'+k).value||0);
  const r=await api('/api/thresholds',{cfg}); $('#thStat').innerHTML=r.ok?'<span style="color:var(--ok)">✔ Kaydedildi. Bir sonraki okumada geçerli olur.</span>':`<span class="alarm">${esc(r.error||'Kaydedilemedi')}</span>`; if(r.ok)thFill(r.cfg)};
$('#thDef').onclick=()=>{ thFill(TH_DEF); $('#thStat').innerHTML='<span class="muted">Varsayılan değerler yazıldı; uygulamak için Kaydet\'e basın.</span>'};
$('#thOn').onchange=()=>$('#thSave').onclick();
loadThresh();
$('#snStop').onclick=()=>stopSound();
$('#tSnd').onclick=()=>{ $('#snOn').checked=!SND.on; saveSnd(); if(!SND.on){RINGING=false;clearTimeout(RING_TIMER);stopSound();saveSes();updMute()} renderToasts()};
$('#tSnooze').onclick=()=>{ if(snoozed()){SNOOZE_UNTIL=0;localStorage.removeItem('snoozeUntil')}
  else {SNOOZE_UNTIL=Date.now()+5*60000; localStorage.setItem('snoozeUntil',SNOOZE_UNTIL); TOASTS=[];TOAST_MORE=0; RINGING=false;clearTimeout(RING_TIMER);stopSound();saveSes();updMute()} renderToasts()};
$('#tClr').onclick=()=>{TOASTS=[];TOAST_MORE=0;renderToasts()};
setSnd(); soundInfo();
function emCfg(){ return {email_enabled:$('#emOn').checked,smtp_host:$('#emHost').value.trim(),smtp_port:+$('#emPort').value||587,security:$('#emSec').value,
  username:$('#emUser').value.trim(),password:$('#emPass').value,sender:$('#emFrom').value.trim(),recipients:$('#emTo').value,
  on_alarm:$('#emAl').checked,on_comm:$('#emComm').checked,on_clear:$('#emClr').checked,batch_seconds:+$('#emBatch').value||60,update_minutes:+$('#emUpd').value||10,settle_minutes:$('#emSettle').value===''?5:+$('#emSettle').value,verify_cert:$('#emVer').checked}}
function emFill(c){ $('#emOn').checked=!!c.email_enabled; $('#emHost').value=c.smtp_host||''; $('#emPort').value=c.smtp_port||587; $('#emSec').value=c.security||'starttls';
  $('#emUser').value=c.username||''; $('#emPass').value=c.password||''; $('#emFrom').value=c.sender||''; $('#emTo').value=(c.recipients||[]).join(', ');
  $('#emAl').checked=c.on_alarm!==false; $('#emComm').checked=c.on_comm!==false; $('#emClr').checked=c.on_clear!==false; $('#emBatch').value=c.batch_seconds||60; $('#emUpd').value=c.update_minutes||10; $('#emSettle').value=c.settle_minutes??5; $('#emVer').checked=c.verify_cert!==false; $('#emFile').textContent=c.file||'bildirim.json'}
function emStatus(st,msg){ const l=(st&&st.last)||{}; let h;
  if(msg)h=msg; else if(l.time)h=l.ok?`<span style="color:var(--ok)">✔ Son e-posta ${esc(l.time)} gönderildi (${l.count} olay).</span>`:`<span class="alarm">✖ ${esc(l.time)} gönderilemedi: ${esc(l.error)}</span>`;
  else h='<span class="muted">Henüz e-posta gönderilmedi.</span>';
  if(st&&st.queued)h+=` <span class="muted">· ${st.queued} olay gönderilmeyi bekliyor</span>`; $('#emStat').innerHTML=h}
async function loadNotify(){ const r=await api('/api/notify'); if(r.cfg)emFill(r.cfg); emStatus(r.status)}
$$('#t-notify .preset button').forEach(b=>b.onclick=()=>{const [h,p,s]=b.dataset.p.split(','); $('#emHost').value=h;$('#emPort').value=p;$('#emSec').value=s});
$('#emSec').onchange=()=>{ const m={starttls:587,ssl:465,none:25}; if([587,465,25].includes(+$('#emPort').value))$('#emPort').value=m[$('#emSec').value]};
$('#emSave').onclick=async()=>{ const r=await api('/api/notify',{cfg:emCfg()}); if(r.ok){emFill(r.cfg);emStatus(null,'<span style="color:var(--ok)">✔ Kaydedildi.</span>')}else emStatus(null,`<span class="alarm">${esc(r.error)}</span>`)};
$('#emKind').onchange=()=>{ const k=$('#emKind').value; $('#emPrev').href='/api/notify/preview?kind='+(k==='end'?'end':'start'); $('#emPrev').style.visibility=k==='basic'?'hidden':''};
$('#emTest').onclick=async()=>{ $('#emTest').disabled=true; emStatus(null,'<span class="muted">Deneme e-postası gönderiliyor…</span>');
  const r=await api('/api/notify/test',{cfg:emCfg(),kind:$('#emKind').value}); $('#emTest').disabled=false;
  emStatus(null,r.ok?'<span style="color:var(--ok)">✔ Deneme e-postası gönderildi. Alıcıların gelen kutusunu (ve gereksiz klasörünü) kontrol edin.</span>':`<span class="alarm">✖ Gönderilemedi. ${esc(r.error)}</span><br><span class="muted" style="font-size:12px">Hata ayrıca kayitlar/eposta_gunlugu.txt dosyasına yazıldı.</span>`)};

pollFleet(); setInterval(pollFleet,3000); window.addEventListener('resize',()=>{if(DRAWER)loadDrawer()});
</script></body></html>"""


# ============================================================================
#  Baslatma
# ============================================================================

def open_browser(url):
    try:
        sudo_user = os.environ.get("SUDO_USER")
        if sys.platform == "darwin" and sudo_user and os.geteuid() == 0:
            subprocess.Popen(["sudo", "-u", sudo_user, "open", url])
        else:
            webbrowser.open(url)
    except Exception:
        pass


def main():
    import argparse
    p = argparse.ArgumentParser(description="Galaxy 7000 arayuzu")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--no-autostart", action="store_true", help="Acilista kayitli cihazlari izlemeye baslama")
    a = p.parse_args()
    srv = None
    for port in range(a.port, a.port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if srv is None:
        sys.exit("Bos port bulunamadi.")
    url = "http://127.0.0.1:%d/" % srv.server_address[1]
    print("Galaxy 7000 arayuzu calisiyor:  %s" % url)
    print("Yonetici yetkisi: %s" % ("var" if is_admin() else "YOK (IP verme ve DHCP calismaz)"))
    print("Kapatmak icin bu pencerede Ctrl+C.")
    if not a.no_autostart:
        try:
            n = fleet.FLEET.start(10)
            if n:
                print("Izleme basladi: %d cihaz (cihazlar.json)" % n)
        except Exception as e:
            print("Izleme baslatilamadi: %s" % e)
    if not a.no_browser:
        threading.Timer(0.8, open_browser, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nKapatiliyor...")
    finally:
        MON.stop_monitor()
        fleet.FLEET.stop()
        if DHCP_JOB["job"]:
            DHCP_JOB["job"].stop.set()


if __name__ == "__main__":
    main()
