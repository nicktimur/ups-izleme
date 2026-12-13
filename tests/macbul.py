#!/usr/bin/env python3
"""MAC adresi bilinen cihazi (Vertiv CRAH, UPS karti, chiller gateway) agda bulur. Hicbir ayar degistirmez.

Uc yolu birlikte kullanir:
  1. Aktif yoklama: alt agdaki her adrese SNMP + BACnet Who-Is gonderir. Isletim sistemi her adres icin
     ARP sorar; cevap veren her cihazin MAC'i ARP tablosuna girer (cihaz SNMP/BACnet'e cevap vermese bile).
  2. ARP tablosu: `arp -an` (Windows: `arp -a`) okunur, MAC -> IP eslenir.
  3. Pasif dinleme (istege bagli, sudo): tcpdump ile kablodaki ARP/IP/DHCP paketleri. Ayni IP'yi kullanan
     birden fazla cihaz (ornek: hepsi 169.254.24.7'de duran Unity kartlari) ve DHCP bekleyen kartlar
     sadece bu yolla gorunur.

Ornek:
  python3 macbul.py 00:09:f5:12:34:56 00:09:f5:ab:cd:ef --subnet 10.50.12.0/22
  sudo python3 macbul.py --file crah_mac.txt --subnet 10.50.12.0/22 --iface en7 --listen 60
"""
import argparse
import ipaddress
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import galaxy7000 as g  # noqa: E402

UNITY_DEFAULT = "169.254.24.7"


def norm_mac(s):
    """'0:9:f5:1:2:3', '00-09-F5-01-02-03', '0009.f501.0203', '0009F5010203' -> '00:09:f5:01:02:03'."""
    s = (s or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{1,2}([:-][0-9a-f]{1,2}){5}", s):
        return ":".join(p.zfill(2) for p in re.split(r"[:-]", s))
    h = re.sub(r"[^0-9a-f]", "", s)
    if len(h) == 12:
        return ":".join(h[i:i + 2] for i in range(0, 12, 2))
    return None


def parse_macs(text):
    """Metinden MAC adreslerini (ve satirdaki adi) cikarir. 'CRAH-3  00:09:f5:..' gibi satirlar olabilir."""
    out = []
    for line in text.splitlines():
        line = line.split("#")[0].strip()
        if not line:
            continue
        for tok in re.findall(r"[0-9A-Fa-f:.\-]{12,17}", line):
            m = norm_mac(tok)
            if m:
                label = line.replace(tok, "").strip(" \t,;=-:")
                out.append((m, label))
                break
    return out


_RE_ARP_UNIX = re.compile(r"\((\d+\.\d+\.\d+\.\d+)\) at ([0-9a-fA-F:]+)(?: \[\w+\])? on (\S+)")
_RE_ARP_WIN = re.compile(r"^\s*(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})\s", re.M)


def parse_arp(out):
    """`arp -an` / `arp -a` ciktisi -> {mac: [(ip, arayuz)]}"""
    res = {}
    for ip, mac, iface in _RE_ARP_UNIX.findall(out):
        m = norm_mac(mac)
        if m and m != "ff:ff:ff:ff:ff:ff":
            res.setdefault(m, []).append((ip, iface))
    for ip, mac in _RE_ARP_WIN.findall(out):
        m = norm_mac(mac)
        if m and m != "ff:ff:ff:ff:ff:ff":
            res.setdefault(m, []).append((ip, ""))
    return res


def arp_table():
    cmd = ["arp", "-a"] if os.name == "nt" else ["arp", "-an"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return {}
    return parse_arp(out)


def local_networks():
    """Bilgisayarin dogrudan bagli oldugu IPv4 aglari (ARP/DHCP sadece bunlarda calisir)."""
    nets = []
    try:
        if os.name == "nt":
            out = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=10).stdout
            pairs = re.findall(r"IPv4[^:]*:\s*(\d+\.\d+\.\d+\.\d+).*?Subnet Mask[^:]*:\s*(\d+\.\d+\.\d+\.\d+)", out, re.S)
            nets = [ipaddress.ip_interface("%s/%s" % p).network for p in pairs]
        elif sys.platform == "darwin":
            out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=10).stdout
            for ip, mask in re.findall(r"inet (\d+\.\d+\.\d+\.\d+) netmask (0x[0-9a-f]+)", out):
                nets.append(ipaddress.ip_interface("%s/%s" % (ip, str(ipaddress.ip_address(int(mask, 16))))).network)
        else:
            out = subprocess.run(["ip", "-4", "-o", "addr"], capture_output=True, text=True, timeout=10).stdout
            nets = [ipaddress.ip_interface(x).network for x in re.findall(r"inet (\d+\.\d+\.\d+\.\d+/\d+)", out)]
    except Exception:
        return None
    return [n for n in nets if not n.is_loopback]


def poke(hosts, log=print, bacnet_port=47808):
    """Her adrese SNMP GET + BACnet Who-Is gonderir (ARP tablosunu doldurmak icin). Cevap verenleri dondurur."""
    hosts = [str(h) for h in hosts]
    found = {}
    try:
        snmp = g.snmp_sweep(hosts, "public", "1", timeout=2.5)
        for ip, descr in snmp.items():
            found.setdefault(ip, []).append("SNMP: %s" % str(descr)[:60])
    except OSError as e:
        log("  SNMP yoklama hatası: %s" % e)
    try:
        import bacnet
        c = bacnet.BacnetClient(bind_port=0)
        try:
            for d in c.who_is([(h, bacnet_port) for h in hosts], wait=3.0):
                found.setdefault(d["ip"], []).append("BACnet cihaz %s" % d.get("instance"))
        finally:
            c.close()
    except Exception as e:
        log("  BACnet yoklama atlandı: %s" % e)
    return found


def _listen(iface, seconds, stop, sink, log):
    try:
        w = g.listen_link(iface, seconds, log=lambda *a: None, stop=stop, poke=True)
        sink["watcher"] = w
    except Exception as e:
        sink["error"] = str(e)


def find_macs(wanted, subnets=(), iface=None, listen=0, log=print, arp_fn=None, poke_fn=None):
    """wanted: [(mac, ad)]. Doner: {'rows': [...], 'others': [...], 'conflicts': {...}, 'notes': [...]}"""
    arp_fn = arp_fn or arp_table
    poke_fn = poke_fn or poke
    notes = []
    stop = threading.Event()
    sink = {}
    t = None
    if listen and iface:
        if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
            notes.append("Pasif dinleme için yönetici yetkisi gerekiyor (sudo ya da baslat_mac.command); sadece ARP ile arandı.")
        else:
            log("%s üzerinde %d sn dinleniyor..." % (iface, listen))
            t = threading.Thread(target=_listen, args=(iface, listen, stop, sink, log), daemon=True)
            t.start()
    hosts = []
    local = local_networks()
    for s in subnets:
        net = ipaddress.ip_network(s, strict=False)
        if local is not None and not any(net.overlaps(n) for n in local):
            notes.append("UYARI: %s bilgisayara doğrudan bağlı değil (şu anki ağlar: %s). Bu ağa yönlendirici üzerinden "
                         "ulaşılıyor; MAC adresleri ARP'ta görünmez ve DHCP oraya gitmez. Bilgisayarı kabloyla cihaz "
                         "switch'ine bağlayıp o kablolu arayüze bu ağdan boş bir IP verin." % (net, ", ".join(map(str, local)) or "-"))
        if net.num_addresses > 4096:
            notes.append("%s çok büyük, atlandı (en fazla /20)." % s)
            continue
        hosts += list(net.hosts())
    if iface and any(ip.startswith("169.254.") for ip in g.own_ips(iface)):
        hosts.append(UNITY_DEFAULT)                # Unity kartlarinin varsayilan adresi
    alive = {}
    if hosts:
        log("%d adres yoklanıyor (SNMP + BACnet)..." % len(hosts))
        alive = poke_fn(hosts, log=log)
        time.sleep(1.0)
    if t:
        t.join(listen + 5)
        stop.set()
        if sink.get("error"):
            notes.append("Dinleme: " + sink["error"])
    arp = arp_fn()
    seen = {}                                      # mac -> {"ips": set, "how": set, "dhcp": bool}
    for mac, pairs in arp.items():
        e = seen.setdefault(mac, {"ips": [], "how": set(), "dhcp": False})
        for ip, _ in pairs:
            if ip not in e["ips"]:
                e["ips"].append(ip)
        e["how"].add("ARP")
    w = sink.get("watcher")
    if w:
        for mac, d in w.devices.items():
            e = seen.setdefault(mac, {"ips": [], "how": set(), "dhcp": False})
            for ip in d["ips"]:
                if ip not in e["ips"]:
                    e["ips"].append(ip)
            e["how"].add("dinleme")
            e["dhcp"] = e["dhcp"] or d["dhcp"]
    ip_owners = {}
    for mac, e in seen.items():
        for ip in e["ips"]:
            ip_owners.setdefault(ip, set()).add(mac)
    conflicts = {ip: sorted(m) for ip, m in ip_owners.items() if len(m) > 1}
    rows = []
    wanted_set = set()
    for mac, label in wanted:
        wanted_set.add(mac)
        e = seen.get(mac)
        r = {"mac": mac, "label": label, "vendor": g.OUI_NAMES.get(mac[:8], ""), "ips": [], "how": [],
             "services": [], "state": "bulunamadı", "conflict": []}
        if e:
            r["ips"], r["how"] = e["ips"], sorted(e["how"])
            for ip in e["ips"]:
                r["services"] += alive.get(ip, [])
                if ip in conflicts:
                    r["conflict"].append(ip)
            r["state"] = ("çakışma" if r["conflict"] else "IP'si var" if e["ips"]
                          else "DHCP bekliyor" if e["dhcp"] else "görüldü, IP yok")
        rows.append(r)
    others = []
    for mac, e in seen.items():
        if mac in wanted_set:
            continue
        v = g.OUI_NAMES.get(mac[:8], "")
        if v:
            others.append({"mac": mac, "vendor": v, "ips": e["ips"], "dhcp": e["dhcp"]})
    return {"rows": rows, "others": others, "conflicts": conflicts, "notes": notes}


def report_text(res):
    L = []
    for r in res["rows"]:
        name = (" (%s)" % r["label"]) if r["label"] else ""
        if r["ips"]:
            L.append("✔ %s%s  →  %s   [%s]" % (r["mac"], name, ", ".join(r["ips"]), "+".join(r["how"])))
            for s in r["services"]:
                L.append("      %s" % s)
            if r["ips"] and not r["services"]:
                L.append("      ağda var ama SNMP/BACnet cevap vermedi (Unity'de protokol kapalı olabilir; web: https://%s/)" % r["ips"][-1])
            for ip in r["conflict"]:
                L.append("      ⚠ %s başka cihazlarla aynı: %s" % (ip, ", ".join(m for m in res["conflicts"][ip] if m != r["mac"])))
        elif r["state"] == "DHCP bekliyor":
            L.append("… %s%s  →  IP'si yok, DHCP bekliyor (3 · Cihaza IP ver bölümünden DHCP ile IP verilebilir)" % (r["mac"], name))
        else:
            L.append("✖ %s%s  →  bulunamadı" % (r["mac"], name))
            if r["mac"].startswith("00:0a:5c"):
                L.append("      Bu bir Carel pCOWeb kartı (Unity değil). IP'si yoksa ağda sessiz kalır; ARP ile görünmez.\n"
                         "      1) Dinleme süresini 60 yapıp tekrar arayın: DHCP istiyorsa 'DHCP bekliyor' görünür.\n"
                         "      2) Aşağıdaki 'DHCP ile IP ver' ile sadece bu MAC'e IP verin, sonra web arayüzünden\n"
                         "         (httpadmin / fhttpadmin → Configuration → Network) aynı IP'yi statik kaydedin.\n"
                         "      3) DHCP isteği hiç gelmiyorsa kartta eski bir statik IP vardır: dinleme onu da yakalar.\n"
                         "         Son çare: pCOWeb düğmesiyle fabrika IP'si 172.16.0.1 (bu sekmedeki Carel bölümü).")
    if res["others"]:
        L.append("\nListede olmayan ama tanınan cihazlar:")
        for o in res["others"]:
            L.append("  %s  %-28s %s%s" % (o["mac"], o["vendor"], ", ".join(o["ips"]) or "-", "  (DHCP bekliyor)" if o["dhcp"] else ""))
    if res["conflicts"]:
        L.append("\n⚠ Aynı IP'yi kullanan cihazlar var:")
        for ip, macs in res["conflicts"].items():
            L.append("  %s: %s" % (ip, ", ".join(macs)))
        if UNITY_DEFAULT in res["conflicts"]:
            L.append("  Unity kartları IP alamayınca hepsi 169.254.24.7'ye geçer. Bunları switch üzerinden ayırmak mümkün değil:\n"
                     "  her CRAH'ı tek tek bilgisayara bağlayıp (ya da iCOM ekranından) kendi statik IP'sini verin.")
    missing = [r for r in res["rows"] if r["state"] == "bulunamadı"]
    if missing:
        L.append("\nBulunamayanlar için:\n"
                 "  - Kablo Unity kartının portunda mı (iCOM'da P74), teamwork/U2U portunda değil mi, link ışığı yanıyor mu?\n"
                 "  - Cihaz başka bir alt ağdaysa o ağı da --subnet ile ekleyin (bilgisayarın o ağda bir IP'si olmalı).\n"
                 "  - IP'siz ya da çakışan kartları görmek için yönetici yetkisiyle --listen 60 kullanın.")
    L += ["not: " + n for n in res["notes"]]
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description="MAC adresi bilinen cihazları ağda bul (salt okunur)")
    ap.add_argument("macs", nargs="*", help="MAC adresleri")
    ap.add_argument("--file", help="Her satırda bir MAC (yanında ad olabilir: 'CRAH-1 00:09:f5:..')")
    ap.add_argument("--subnet", action="append", default=[], help="Yoklanacak alt ağ, ör. 10.50.12.0/22 (birden çok verilebilir)")
    ap.add_argument("--iface", help="Ağ arayüzü (Mac: en7 gibi). Dinleme ve 169.254 kontrolü için")
    ap.add_argument("--listen", type=int, default=0, help="Pasif dinleme süresi (sn, sudo gerekir)")
    a = ap.parse_args(argv)
    wanted = [(norm_mac(m), "") for m in a.macs if norm_mac(m)]
    bad = [m for m in a.macs if not norm_mac(m)]
    if bad:
        sys.exit("Geçersiz MAC: %s" % ", ".join(bad))
    if a.file:
        with open(a.file, encoding="utf-8") as f:
            wanted += parse_macs(f.read())
    if not wanted:
        sys.exit("En az bir MAC adresi verin.")
    if not a.subnet and not a.listen:
        a.subnet = ["10.50.12.0/22"]
    res = find_macs(wanted, a.subnet, a.iface, a.listen)
    print(report_text(res))


if __name__ == "__main__":
    main()
