# -*- coding: utf-8 -*-
"""
fleet.py - Cihaz listesi (cihazlar.json) ve hepsini birden izleme.

Her cihaz icin ayri bir arka plan is parcacigi calisir; biri cevap vermezse
digerleri beklemez. Tum okumalar salt-okunurdur (SNMP GET, BACnet ReadProperty).

Cihaz kaydi:
  {"id": "a1b2c3", "name": "UPS-1", "type": "ups|crah|chiller|diger",
   "protocol": "snmp|bacnet", "host": "10.50.15.5",
   "community": "public", "version": "1", "port": 161,        # SNMP
   "bacnet_instance": 1001, "port": 47808,                     # BACnet
   "location": "Salon A", "enabled": true}
"""

import ipaddress
import json
import os
import socket
import threading
import time
import uuid
from datetime import datetime

import bacnet
import modbus
import vertiv_profile
from concurrent.futures import ThreadPoolExecutor
import galaxy7000 as g

HERE = os.path.dirname(os.path.abspath(__file__))
DEVICES_FILE = os.environ.get("CIHAZ_DOSYASI") or os.path.join(HERE, "cihazlar.json")
DISCOVERY_FILE = os.environ.get("KESIF_DOSYASI") or os.path.join(HERE, "kesif.json")
_disc_lock = threading.Lock()


def _disc_key(d):
    return "%s:%s:%s" % (d["host"], d.get("port", 161), d.get("community", ""))


def load_discovery(d):
    try:
        with open(DISCOVERY_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get(_disc_key(d))
    except (OSError, ValueError):
        return None


def save_discovery(d, entry):
    with _disc_lock:
        try:
            with open(DISCOVERY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        if entry is None:
            data.pop(_disc_key(d), None)
        else:
            data[_disc_key(d)] = entry
        tmp = DISCOVERY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, DISCOVERY_FILE)
TYPES = ("ups", "crah", "chiller", "diger")
RECHECK_EVERY = 30          # bu kadar okumada bir, "yok" denen OID'ler yeniden sorulur
TYPE_NAMES = {"ups": "UPS", "crah": "CRAH / CRAC", "chiller": "Chiller", "diger": "Diğer"}


# ---------------------------------------------------------------------------
#  Liste dosyasi
# ---------------------------------------------------------------------------

def _clean(d):
    out = {
        "id": str(d.get("id") or uuid.uuid4().hex[:8]),
        "name": str(d.get("name") or d.get("host") or "?")[:60],
        "type": d.get("type") if d.get("type") in TYPES else "diger",
        "protocol": d.get("protocol") if d.get("protocol") in ("bacnet", "modbus") else "snmp",
        "host": str(d.get("host", "")).strip(),
        "location": str(d.get("location", ""))[:60],
        "enabled": d.get("enabled", True) is not False,
    }
    try:
        ipaddress.ip_address(out["host"])
    except ValueError:
        raise ValueError("Geçersiz IP: %r (%s)" % (out["host"], out["name"]))
    if out["protocol"] == "snmp":
        out["community"] = str(d.get("community") or "public")
        out["version"] = "2c" if str(d.get("version")) in ("2", "2c") else "1"
        out["port"] = int(d.get("port") or 161)
    elif out["protocol"] == "modbus":
        out["unit"] = int(d.get("unit", 1))
        out["port"] = int(d.get("port") or 502)
        out["modbus_profile"] = d.get("modbus_profile", "vertiv" if out["type"] == "crah" and out["host"] in {"10.50.12.18", "10.50.12.19", "10.50.12.20", "10.50.12.21"} else "raw")
        if not 0 <= out["unit"] <= 255: raise ValueError("Geçersiz Modbus Unit ID")
    else:
        inst = d.get("bacnet_instance")
        out["bacnet_instance"] = int(inst) if inst not in (None, "") else None
        out["port"] = int(d.get("port") or bacnet.BACNET_PORT)
    return out


def load_devices(path=None):
    path = path or DEVICES_FILE
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return [_clean(d) for d in (data.get("devices", []) if isinstance(data, dict) else data)]


def save_devices(devs, path=None):
    path = path or DEVICES_FILE
    clean = [_clean(d) for d in devs]
    seen = set()
    for d in clean:
        k = (d["host"], d["protocol"], d.get("bacnet_instance", d.get("unit")), d["port"])
        if k in seen:
            raise ValueError("Aynı cihaz iki kez var: %s" % d["host"])
        seen.add(k)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"devices": clean}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return clean


# ---------------------------------------------------------------------------
#  Tur tahmini
# ---------------------------------------------------------------------------

def guess_snmp_type(sys_oid, descr):
    s = (descr or "").lower()
    if any(w in s for w in ("icom", "pcw", "crah", "crac", "pdx", "thermal", "cooling", "liebert ds", "liebert cw")):
        return "crah"
    if "chill" in s:
        return "chiller"
    if sys_oid.startswith("1.3.6.1.4.1.705") or sys_oid.startswith("1.3.6.1.4.1.318") or "ups" in s:
        return "ups"
    if sys_oid.startswith("1.3.6.1.4.1.476") or sys_oid.startswith("1.3.6.1.4.1.13400"):
        return "ups"
    return "diger"


# ---------------------------------------------------------------------------
#  Tarama
# ---------------------------------------------------------------------------

def scan(subnet=None, ips=None, communities=("public",), snmp=True, bac=True,
         snmp_port=161, bacnet_port=bacnet.BACNET_PORT, log=None, mb=False, modbus_port=502, unit=1):
    log = log or (lambda m: None)
    hosts = list(ips or [])
    if subnet:
        net = ipaddress.ip_network(subnet, strict=False)
        if net.num_addresses > 4096:
            raise ValueError("Alt ağ çok büyük (en fazla /20).")
        hosts += [str(h) for h in net.hosts()]
    if not hosts:
        raise ValueError("Alt ağ veya IP girin.")
    known = {(d["host"], d["protocol"]) for d in load_devices()}
    res = {"snmp": [], "bacnet": [], "modbus": [], "tried": len(hosts)}
    if snmp:
        log("SNMP: %d adres soruluyor..." % len(hosts))
        found = {}
        for comm in communities:
            for ver in ("1", "2c"):
                for ip, descr in g.snmp_sweep(hosts, comm, ver, port=snmp_port).items():
                    found.setdefault(ip, {"host": ip, "community": comm, "version": ver, "descr": str(descr)})
        for f in found.values():
            try:
                c = g.SnmpClient(f["host"], f["community"], f["version"], snmp_port, 1.5, 1)
                r = c.get([g.SYS_OBJECT_ID, "1.3.6.1.2.1.1.5.0"])
                c.close()
            except Exception:
                r = {}
            so = str(r.get(g.SYS_OBJECT_ID, ""))
            f.update({"protocol": "snmp", "port": snmp_port, "vendor": g.vendor_of(so), "sys_oid": so,
                      "sys_name": str(r.get("1.3.6.1.2.1.1.5.0", "")),
                      "type": guess_snmp_type(so, f["descr"]), "known": (f["host"], "snmp") in known})
        res["snmp"] = sorted(found.values(), key=lambda x: socket.inet_aton(x["host"]))
        log("SNMP: %d cihaz" % len(res["snmp"]))
    if bac:
        log("BACnet: Who-Is gönderiliyor...")
        targets = [(h, bacnet_port) for h in hosts]
        if subnet:
            targets.append((str(ipaddress.ip_network(subnet, strict=False).broadcast_address), bacnet_port))
        c = bacnet.BacnetClient(bind_port=bacnet.BACNET_PORT)
        try:
            iams = c.who_is(targets, wait=3.0)
        finally:
            c.close()
        hostset = set(hosts)
        out = []
        for d in iams:
            if subnet and d["ip"] not in hostset:
                continue
            item = {"host": d["ip"], "protocol": "bacnet", "port": d["port"], "bacnet_instance": d["instance"],
                    "vendor_id": d["vendor_id"], "routed": bool(d["snet"]), "name": "", "vendor": "", "model": ""}
            dev = bacnet.BacnetDevice(d["ip"], d["instance"], d["port"], timeout=1.0)
            try:
                info = dev.device_info()
                item.update(name=str(info["name"]), vendor=str(info["vendor"]), model=str(info["model"]))
            except bacnet.BacnetError:
                pass
            finally:
                dev.close()
            item["type"] = bacnet.guess_type(item["name"], item["vendor"], item["model"])
            item["known"] = (d["ip"], "bacnet") in known
            out.append(item)
        res["bacnet"] = out
        log("BACnet: %d cihaz" % len(out))
    if mb:
        log("Modbus TCP: salt okunur FC03 sorgusu...")
        def check(host):
            c = modbus.ModbusTCP(host, modbus_port, unit, timeout=1.5)
            try:
                c.read(0, 1)
                return {"host": host, "protocol": "modbus", "port": modbus_port,
                        "unit": unit, "type": "diger", "name": "", "known": (host, "modbus") in known}
            except (OSError, modbus.ModbusError, ValueError):
                return None
            finally:
                c.close()
        with ThreadPoolExecutor(max_workers=4) as pool:
            res["modbus"] = [x for x in pool.map(check, dict.fromkeys(hosts)) if x]
        log("Modbus: %d cihaz" % len(res["modbus"]))
    return res


# ---------------------------------------------------------------------------
#  Izleme
# ---------------------------------------------------------------------------

class Worker:
    def __init__(self, dev, interval):
        self.dev = dev
        self.interval = interval
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.state = {"ok": None, "error": None, "time": None, "kpis": [], "alarms": [],
                      "detail": [], "profile": "", "info": {}, "polls": 0, "since_fail": None, "discovery": None,
                      "note": ""}
        self.thread = threading.Thread(target=self.run, daemon=True)

    def set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def view(self, detail=False):
        with self.lock:
            s = dict(self.state)
        if not detail:
            s.pop("detail", None)
        return s

    def run(self):
        try:
            if self.dev["protocol"] == "snmp":
                self.run_snmp()
            elif self.dev["protocol"] == "modbus":
                self.run_modbus()
            else:
                self.run_bacnet()
        except Exception as e:          # beklenmeyen hata worker'i oldurmesin
            self.set(ok=False, error="iç hata: %s" % e)

    def fail(self, err):
        with self.lock:
            if self.state["ok"] is not False:
                self.state["since_fail"] = datetime.now().strftime("%H:%M:%S")
            self.state.update(ok=False, error=str(err))

    def good(self, **kw):
        with self.lock:
            self.state.update(ok=True, error=None, since_fail=None,
                              time=datetime.now().strftime("%H:%M:%S"), **kw)
            self.state["polls"] += 1

    # --- SNMP ---------------------------------------------------------------
    def run_snmp(self):
        d = self.dev
        client = g.SnmpClient(d["host"], d["community"], d["version"], d["port"], 2.0, 1)
        prof = None
        try:
            while prof is None and not self.stop.is_set():
                try:
                    path, sys_oid, descr, why = g.detect_profile(client)
                    cache = load_discovery(d)
                    if cache and cache.get("oids"):
                        found = cache["oids"]
                        how = "kayıtlı keşif (%s)" % cache.get("time", "")
                    else:
                        self.set(note="İlk bağlantı: bilinen bütün OID'ler deneniyor...")
                        found = g.discover_metrics(client, path)
                        if len(found) <= 3:          # kart aciliyor olabilir: kaydetme, sonra tekrar dene
                            how = "keşif (az cevap, kaydedilmedi)"
                        else:
                            save_discovery(d, {"time": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                               "profile": os.path.basename(path), "oids": found})
                            how = "yeni keşif"
                    prof = g.build_discovered(found, path)
                    if len(found) <= 3:
                        self.pending_rediscover = True
                    self.set(discovery={"count": len(prof["expanded"]), "sources": prof["sources"], "how": how})
                    note = ""
                    if d["type"] in ("crah", "chiller"):
                        note = ("Bu cihaz için hazır SNMP profili yok; UPS profili deneniyor. "
                                "CRAH/chiller'ı BACnet ile eklemeniz önerilir.")
                    self.set(profile=prof.get("name", ""), note=note,
                             info={"descr": str(descr), "vendor": g.vendor_of(sys_oid), "sys_oid": sys_oid})
                except g.SnmpError as e:
                    self.fail(e)
                    self.stop.wait(self.interval)
            unsupported = set()
            n = 0
            alarms = []
            while not self.stop.is_set():
                t0 = time.time()
                if n % RECHECK_EVERY == 0 and n:
                    unsupported.clear()             # kart yeniden baslarken "yok" dediyse tekrar sor
                    if getattr(self, "pending_rediscover", False):
                        try:
                            found = g.discover_metrics(client, path)
                            if len(found) > 3:
                                save_discovery(d, {"time": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                                   "profile": os.path.basename(path), "oids": found})
                                prof = g.build_discovered(found, path)
                                self.pending_rediscover = False
                                self.set(profile=prof["name"], discovery={"count": len(prof["expanded"]),
                                         "sources": prof["sources"], "how": "yeni keşif"})
                        except g.SnmpError:
                            pass
                try:
                    rows = g.poll(client, prof, unsupported)
                    if n % 3 == 0:
                        try:
                            alarms = [{"name": a["name"], "since": a.get("since", "")} for a in g.read_alarms(client)]
                        except g.SnmpError:
                            pass
                    by = {r["key"]: r for r in rows}
                    kpis = [{"label": by[k]["label"], "text": by[k]["text"], "alarm": bool(by[k]["alarm"])}
                            for k in prof.get("kpi", []) if k in by]
                    flags = [{"name": r["label"] + ": " + r["text"], "since": ""} for r in rows if r["alarm"]]
                    names = [a["name"] for a in alarms]
                    all_al = alarms + [f for f in flags
                                       if not any(f["name"].startswith(x) for x in names)
                                       and "alarm sayısı" not in f["name"].lower()]
                    detail = [{"group": r["group"], "label": r["label"], "text": r["text"], "alarm": bool(r["alarm"])}
                              for r in rows]
                    self.good(kpis=kpis, alarms=all_al, detail=detail)
                    n += 1
                except g.SnmpError as e:
                    self.fail(e)
                    unsupported.clear()             # iletisim gelince hepsini bastan sor
                self.stop.wait(max(0.5, self.interval - (time.time() - t0)))
        finally:
            client.close()

    def run_modbus(self):
        d = self.dev
        c = modbus.ModbusTCP(d["host"], d["port"], d.get("unit", 1))
        if d.get("modbus_profile") == "vertiv":
            try:
                while not self.stop.is_set():
                    try:
                        self.good(**vertiv_profile.poll(c))
                    except (OSError, modbus.ModbusError, ValueError) as e:
                        c.close()
                        self.fail(e)
                    self.stop.wait(max(5, self.interval))
            finally:
                c.close()
            return
        self.set(profile="Modbus TCP (ham veri)", note="Register haritası doğrulanmadı; alarm durumu bilinmiyor.")
        try:
            while not self.stop.is_set():
                try:
                    vals = c.read(0, 2)
                    self.good(kpis=[], alarms=[], detail=[{"group":"FC03", "label":"Register %d" % i, "id":str(i), "text":str(v), "alarm":False} for i,v in enumerate(vals)])
                except (OSError, modbus.ModbusError, ValueError) as e:
                    c.close()
                    self.fail(e)
                self.stop.wait(max(5, self.interval))
        finally:
            c.close()

    # --- BACnet -------------------------------------------------------------
    def run_bacnet(self):
        d = self.dev
        dev = bacnet.BacnetDevice(d["host"], d.get("bacnet_instance", d.get("unit")), d["port"], timeout=1.5)
        try:
            while not dev.points and not self.stop.is_set():
                try:
                    info = dev.device_info()
                    self.set(info={k: str(v) for k, v in info.items()}, note="Noktalar okunuyor...")
                    dev.describe_points(300, log=lambda m: self.set(note=m))
                    self.set(profile="%d nokta" % len(dev.points), note="")
                    if not dev.points:
                        self.set(note="Cihaz cevap veriyor ama nokta listesi boş.")
                        dev.points = []
                        break
                except bacnet.BacnetError as e:
                    self.fail(e)
                    self.stop.wait(self.interval)
            kpi_ids = bacnet.pick_kpis(dev.points)
            while not self.stop.is_set():
                t0 = time.time()
                try:
                    vals = dev.read_values()
                    by = {v["id"]: v for v in vals}
                    kpis = [{"label": k["label"], "text": by[k["id"]]["text"], "alarm": False}
                            for k in kpi_ids if k["id"] in by]
                    alarms = [{"name": v["name"], "since": ""} for v in bacnet.active_alarms(vals)]
                    detail = [{"group": bacnet.OBJ_SHORT[v["type"]], "label": v["name"], "id": v["id"],
                               "text": v["text"] if not v["error"] else "(%s)" % v["error"],
                               "alarm": bool(bacnet.is_alarm_point(v) and v["value"])} for v in vals]
                    self.good(kpis=kpis, alarms=alarms, detail=detail)
                except bacnet.BacnetError as e:
                    self.fail(e)
                self.stop.wait(max(0.5, self.interval - (time.time() - t0)))
        finally:
            dev.close()


class Fleet:
    def __init__(self):
        self.lock = threading.Lock()
        self.workers = {}
        self.interval = 10.0
        self.started = None

    def running(self):
        return bool(self.workers)

    def start(self, interval=10.0, devices=None):
        self.stop()
        self.interval = max(2.0, float(interval))
        devs = [d for d in (devices if devices is not None else load_devices()) if d.get("enabled", True)]
        with self.lock:
            for d in devs:
                w = Worker(d, self.interval)
                self.workers[d["id"]] = w
                w.thread.start()
            self.started = datetime.now().strftime("%H:%M:%S")
        return len(devs)

    def stop(self):
        with self.lock:
            ws = list(self.workers.values())
            self.workers = {}
        for w in ws:
            w.stop.set()
        for w in ws:
            w.thread.join(timeout=3)

    def snapshot(self):
        with self.lock:
            ws = list(self.workers.values())
        devices = []
        for w in ws:
            s = w.view()
            devices.append(dict(device=w.dev, **s))
        summary = {t: {"total": 0, "ok": 0, "down": 0, "alarm": 0} for t in TYPES}
        for d in devices:
            t = summary[d["device"]["type"]]
            t["total"] += 1
            if d["ok"]:
                t["ok"] += 1
            elif d["ok"] is False:
                t["down"] += 1
            if d["alarms"]:
                t["alarm"] += 1
        return {"running": bool(ws), "started": self.started, "interval": self.interval,
                "devices": devices, "summary": summary, "type_names": TYPE_NAMES}

    def rediscover(self, dev_id):
        """Kayitli kesfi siler ve o cihazin okuyucusunu yeniden baslatir."""
        with self.lock:
            w = self.workers.get(dev_id)
        if not w:
            return False
        save_discovery(w.dev, None)
        w.stop.set()
        w.thread.join(timeout=5)
        nw = Worker(w.dev, self.interval)
        with self.lock:
            self.workers[dev_id] = nw
        nw.thread.start()
        return True

    def detail(self, dev_id):
        with self.lock:
            w = self.workers.get(dev_id)
        if not w:
            return None
        return dict(device=w.dev, **w.view(detail=True))


FLEET = Fleet()


# ---------------------------------------------------------------------------
#  Tek IP yoklama: SNMP kapali olsa bile kartin canli olup olmadigini anlamak icin
# ---------------------------------------------------------------------------

def _tcp_open(ip, port, timeout=1.5):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe(ip, communities=("public",), snmp_port=161, bacnet_port=bacnet.BACNET_PORT, web_ports=(443, 80)):
    """Bir IP'de ne cevap veriyor? Hicbir sey yazmaz."""
    r = {"ip": ip, "https": False, "http": False, "modbus": False, "snmp": None, "bacnet": None}
    for p in web_ports:
        ok = _tcp_open(ip, p)
        if p in (443, 8443) and ok:
            r["https"] = True
        elif ok:
            r["http"] = True
    r["modbus"] = _tcp_open(ip, 502, 1.0)
    try:
        for comm in communities:
            for ver in ("1", "2c"):
                hit = g.snmp_sweep([ip], comm, ver, port=snmp_port, timeout=1.5)
                if hit:
                    r["snmp"] = {"community": comm, "version": ver, "descr": str(hit[ip])}
                    break
            if r["snmp"]:
                break
    except Exception:
        pass
    try:
        dev = bacnet.BacnetDevice(ip, None, bacnet_port, timeout=1.2)
        try:
            info = dev.device_info()
            r["bacnet"] = {k: str(v) for k, v in info.items()}
        finally:
            dev.close()
    except Exception:
        pass
    r["alive"] = bool(r["https"] or r["http"] or r["snmp"] or r["bacnet"] or r["modbus"])
    return r


def probe_text(r):
    lines = []
    lines.append("  Web (HTTPS 443): %s" % ("AÇIK" if r["https"] else "yok"))
    lines.append("  Web (HTTP 80):   %s" % ("AÇIK" if r["http"] else "yok"))
    if r["snmp"]:
        lines.append("  SNMP:            AÇIK (community %s, v%s) %s" % (r["snmp"]["community"], r["snmp"]["version"], r["snmp"]["descr"][:60]))
    else:
        lines.append("  SNMP:            cevap yok (Unity kartında fabrikadan kapalıdır)")
    if r["bacnet"]:
        b = r["bacnet"]
        lines.append("  BACnet:          AÇIK (cihaz no %s, %s %s)" % (b.get("instance"), b.get("vendor", ""), b.get("name", "")))
    else:
        lines.append("  BACnet:          cevap yok (henüz etkin değil)")
    lines.append("  Modbus TCP 502:  %s" % ("AÇIK" if r["modbus"] else "yok"))
    return "\n".join(lines)
