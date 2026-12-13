"""Sahte kart: alarm sayisini (upsAlarmsPresent) verir ama alarm tablosunu GETNEXT/walk ile
vermez, sadece dogrudan GET ile verir. Ayrica APC PowerNet durum bitleri vardir. Port 16164."""
import os, socket, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_agent as f

D = dict(f.DATA)
D["1.3.6.1.2.1.1.2.0"] = ("o", "1.3.6.1.4.1.705.1")
D["1.3.6.1.2.1.33.1.6.1.0"] = ("i", int(sys.argv[2]) if len(sys.argv) > 2 else 2)
for k in [k for k in D if k.startswith("1.3.6.1.2.1.33.1.6.2.")]:
    del D[k]
# alarm kimlikleri ardisik degil (kartin sayaci ilerlemis)
for idx, aid in ((7, 13), (12, 16)):
    D["1.3.6.1.2.1.33.1.6.2.1.2.%d" % idx] = ("o", "1.3.6.1.2.1.33.1.6.3.%d" % aid)
    D["1.3.6.1.2.1.33.1.6.2.1.3.%d" % idx] = ("t", 12000000)
bits = ["0"] * 64
bits[0] = bits[3] = bits[32] = "1"            # anormal durum, on line (normal), aku bagli degil
D["1.3.6.1.4.1.318.1.1.1.11.1.1.0"] = ("s", "".join(bits))

f.DATA = D
f.ORDER = sorted((k for k in D if not k.startswith("1.3.6.1.2.1.33.1.6.2.")), key=f.key)

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 16164
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.1", port))
    while True:
        d, a = s.recvfrom(65535)
        r = f.respond(d)
        if r: s.sendto(r, a)
