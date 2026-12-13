"""macbul: MAC bicimleri, ARP ciktisi ayristirma, esleme ve cakisma tespiti (ag gerekmez)."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import macbul as mb

assert mb.norm_mac("0:9:f5:1:2:3") == "00:09:f5:01:02:03"
assert mb.norm_mac("00-09-F5-AB-CD-EF") == "00:09:f5:ab:cd:ef"
assert mb.norm_mac("0009.f5ab.cdef") == "00:09:f5:ab:cd:ef"
assert mb.norm_mac("0009F5ABCDEF") == "00:09:f5:ab:cd:ef"
assert mb.norm_mac("xyz") is None
m = mb.parse_macs("CRAH-1  00:09:F5:00:00:01\n# yorum\nCRAH-2 = 0009f5000002\n\n")
assert m == [("00:09:f5:00:00:01", "CRAH-1"), ("00:09:f5:00:00:02", "CRAH-2")], m

MAC_ARP = """? (10.50.12.1) at 0:1a:2b:3c:4d:5e on en7 ifscope [ethernet]
? (10.50.15.21) at 0:9:f5:0:0:1 on en7 ifscope [ethernet]
? (10.50.15.30) at (incomplete) on en7 ifscope [ethernet]
? (169.254.24.7) at 0:9:f5:0:0:3 on en7 [ethernet]
"""
WIN_ARP = """Interface: 10.50.12.200 --- 0x5
  Internet Address      Physical Address      Type
  10.50.15.22           00-09-f5-00-00-02     dynamic
"""
a = mb.parse_arp(MAC_ARP)
assert a["00:09:f5:00:00:01"] == [("10.50.15.21", "en7")], a
assert "00:09:f5:00:00:03" in a
assert mb.parse_arp(WIN_ARP)["00:09:f5:00:00:02"][0][0] == "10.50.15.22"

arp = mb.parse_arp(MAC_ARP + "? (10.50.15.21) at 0:9:f5:0:0:9 on en7 [ethernet]\n")
wanted = [("00:09:f5:00:00:01", "CRAH-1"), ("00:09:f5:00:00:04", "CRAH-4")]
res = mb.find_macs(wanted, ["10.50.15.20/30"], arp_fn=lambda: arp,
                   poke_fn=lambda hosts, log=None: {"10.50.15.21": ["BACnet cihaz 1001"]}, log=lambda *x: None)
r1, r4 = res["rows"]
assert r1["ips"] == ["10.50.15.21"] and r1["services"] == ["BACnet cihaz 1001"], r1
assert r1["state"] == "çakışma" and "10.50.15.21" in res["conflicts"], r1
assert r4["state"] == "bulunamadı"
assert any(o["mac"] == "00:09:f5:00:00:03" for o in res["others"]), res["others"]
txt = mb.report_text(res)
assert "bulunamadı" in txt and "CRAH-1" in txt
print("macbul: tamam")

# Arayuz API'si: MAC listesi kaydedilir, is calisir, rapor doner
import json, threading, time, urllib.request, tempfile
import galaxy_gui as gui
from http.server import ThreadingHTTPServer
gui.MAC_FILE = os.path.join(tempfile.mkdtemp(), "mac_listesi.txt")
mb.arp_table = lambda: mb.parse_arp(MAC_ARP)
srv = ThreadingHTTPServer(("127.0.0.1", 18766), gui.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = "http://127.0.0.1:18766"
def post(p, body):
    req = urllib.request.Request(B + p, json.dumps(body).encode(), {"Content-Type": "application/json", "X-Galaxy": "1"})
    return json.loads(urllib.request.urlopen(req).read())
assert not post("/api/macfind", {"macs": "yok"})["ok"]
r = post("/api/macfind", {"macs": "CRAH-1 00:09:f5:00:00:01", "subnets": ""})
assert r["ok"], r
for _ in range(50):
    v = json.loads(urllib.request.urlopen(B + "/api/job/%s?since=0" % r["job"]).read())
    if v["done"]: break
    time.sleep(0.2)
assert v["ok"] and "10.50.15.21" in v["text"], v
assert "CRAH-1" in json.loads(urllib.request.urlopen(B + "/api/macs").read())["text"]
srv.shutdown()
print("macbul arayuz: tamam")

# DHCP sadece listedeki MAC'lere cevap verir (yuksek port, yetki gerekmez)
import socket
def disc(mac):
    p = bytearray(240); p[0] = 1; p[1] = 1; p[2] = 6; p[4:8] = b"\x01\x02\x03\x04"
    p[28:34] = bytes.fromhex(mac.replace(":", "")); p[236:240] = b"\x63\x82\x53\x63"
    return bytes(p) + bytes([53, 1, 1, 255])
lines, stop = [], threading.Event()
t = threading.Thread(target=gui.g.run_dhcp, args=("127.0.0.1", "127.0.0.5", "255.0.0.0"),
                     kwargs={"log": lines.append, "stop": stop, "port": 16767, "only_macs": ["00:0A:5C:98:88:AC"]}, daemon=True)
t.start(); time.sleep(0.5)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.sendto(disc("00:06:23:00:00:01"), ("127.0.0.1", 16767))
s.sendto(disc("00:0a:5c:98:88:ac"), ("127.0.0.1", 16767))
time.sleep(1.0); stop.set(); t.join(3)
txt = "\n".join(lines)
assert "00:06:23:00:00:01  DHCP istedi, listede olmadığı" in txt, txt
assert "00:0a:5c:98:88:ac  icin 127.0.0.5 ayrildi" in txt, txt
assert "00:06:23:00:00:01  icin" not in txt, txt
res = mb.find_macs([("00:0a:5c:98:88:ac", "CRAH-1")], [], arp_fn=lambda: {}, poke_fn=lambda h, log=None: {}, log=lambda *x: None)
assert "Carel pCOWeb" in mb.report_text(res)
print("dhcp sadece listedeki MAC: tamam")
