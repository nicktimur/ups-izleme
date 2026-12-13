import os
import time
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

