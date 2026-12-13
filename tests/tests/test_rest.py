import os
import sys, time, threading, json, urllib.request, socket, struct
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import galaxy7000 as g

# ---------- DHCP ----------
def discover(mtype=1, bootp=False):
    p = bytearray(240)
    p[0] = 1; p[1] = 1; p[2] = 6; p[4:8] = b"\x12\x34\x56\x78"
    p[28:34] = bytes.fromhex("000623001c07")
    if bootp:
        return bytes(p) + b"\x00" * 64
    p[236:240] = b"\x63\x82\x53\x63"
    return bytes(p) + bytes([53, 1, mtype, 255])

for name, pkt in [("DISCOVER", discover(1)), ("REQUEST", discover(3)), ("BOOTP", discover(bootp=True)), ("RELEASE", discover(7))]:
    rep, kind, mac, info = g.build_dhcp_reply(pkt, "192.168.10.1", "192.168.10.2", "255.255.255.0")
    if rep is None:
        print(name, "-> yok sayildi (dogru)"); continue
    assert rep[0] == 2 and rep[4:8] == b"\x12\x34\x56\x78"
    assert socket.inet_ntoa(rep[16:20]) == "192.168.10.2"
    print(name, "->", kind, mac, len(rep), "bayt")

# ---------- Seri konsol (sahte kart) ----------
class FakeCard:
    MAIN = "\r\n1 : Reset\r\n2 : Network configuration\r\n3 : Set Login Password to Default\r\n4 : Return to Default Configuration\r\n5 : Jbus configuration\r\n6 : Sensor configuration\r\n0 : Exit\r\n"
    NET = "\r\n1 : Read Network settings\r\n2 : Modify Network settings\r\n3 : Set ethernet speed\r\n0 : Exit\r\n"
    RESET = "\r\n1 : Reset\r\n2 : Restart\r\n0 : Exit\r\n"
    QUESTIONS = ["Do you want to use BOOTP/DHCP (Y/N) [Y]? ",
                 "IP address [172.17.16.16]? ", "Subnet mask [255.255.0.0]? ",
                 "Gateway address IP address [0.0.0.0]? ",
                 "Should this configuration be saved (Y/N)? "]
    def __init__(self):
        self.out = b""; self.state = "login"; self.inbuf = ""; self.answers = []; self.restarted = False
    def read(self, n):
        time.sleep(0.01); d, self.out = self.out[:n], self.out[n:]; return d
    def emit(self, s): self.out += s.encode()
    def write(self, b):
        for ch in b.decode():
            self.feed(ch)
    def feed(self, ch):
        st = self.state
        if st == "login":
            if ch == "\r":
                if self.inbuf.upper() == "MGEUPS": self.state = "main"; self.emit("Network Management Card & Modbus/Jbus\r\n" + self.MAIN)
                else: self.emit("\r\nlogin: ")
                self.inbuf = ""
            else: self.inbuf += ch
        elif st == "main":
            if ch == "2": self.state = "net"; self.emit(self.NET)
            elif ch == "1": self.state = "reset"; self.emit(self.RESET)
            elif ch == "\r": self.emit(self.MAIN)
        elif st == "net":
            if ch == "1": self.emit("\r\nMAC address : 00:06:23:00:1C:07\r\nMode : DHCP\r\nIP address : 172.17.16.16\r\nSubnet mask : 255.255.0.0\r\nGateway : 0.0.0.0\r\n" + self.NET)
            elif ch == "2": self.state = "q"; self.qi = 0; self.emit("\r\nFor each of the following questions, you can press Return to select the value shown in braces\r\n" + self.QUESTIONS[0])
            elif ch == "0": self.state = "main"; self.emit(self.MAIN)
        elif st == "q":
            if ch == "\r":
                self.answers.append(self.inbuf); self.inbuf = ""; self.qi += 1
                if self.qi < len(self.QUESTIONS): self.emit("\r\n" + self.QUESTIONS[self.qi])
                else: self.state = "net"; self.emit("\r\nDone\r\n" + self.NET)
            else: self.inbuf += ch
        elif st == "reset":
            if ch == "2": self.restarted = True; self.emit("\r\nRestarting...\r\n")
            elif ch == "0": self.state = "main"; self.emit(self.MAIN)

card = FakeCard()
s = g.ConsoleSession(card, echo=False)
assert s.open_menu(), "menu acilamadi"
txt = s.read_network(); assert "172.17.16.16" in txt
s.modify_network("192.168.10.2", "255.255.255.0", "0.0.0.0")
print("Seri cevaplar:", card.answers)
assert card.answers == ["n", "192.168.10.2", "255.255.255.0", "0.0.0.0", "y"]
s.restart(); assert card.restarted
print("Seri konsol testi: OK (restart gonderildi)")

# ---------- Web paneli ----------
class A: pass
a = A(); a.host = "127.0.0.1"; a.community = "public"; a.version = "1"; a.snmp_port = 16161
a.timeout = 1.0; a.interval = 1; a.profile = g.DEFAULT_PROFILE; a.http_port = 18080; a.bind = "127.0.0.1"
threading.Thread(target=g.cmd_serve, args=(a,), daemon=True).start()
time.sleep(2.5)
html = urllib.request.urlopen("http://127.0.0.1:18080/").read().decode()
d = json.loads(urllib.request.urlopen("http://127.0.0.1:18080/api/latest").read())
assert "UPS" in html and d["ok"] and len(d["rows"]) > 20
print("Web paneli: OK,", len(d["rows"]), "deger; alarmlar:", [r["label"] for r in d["rows"] if r["alarm"]])
