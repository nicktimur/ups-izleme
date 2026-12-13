"""Vertiv PCW V1A profili: offset tespiti, olcumler, alarm bitleri (sahte cihazla)."""
import os, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import modbus, vertiv_profile as vp
p = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_pcw.py"), "15021"], stdout=subprocess.DEVNULL)
try:
    time.sleep(0.8)
    c = modbus.ModbusTCP("127.0.0.1", 15021, 1, 2.0)
    st = {}
    r = vp.poll(c, st)
    assert st["offset"] == -1, st
    k = {x["label"]: x["text"] for x in r["kpis"]}
    print(k)
    assert k["Dönüş sıcaklığı"] == "24.5 °C" and k["Dönüş nemi"] == "45.2 %", k
    assert k["Ünite durumu"] == "Çalışıyor (uyarı var)", k
    names = [a["name"] for a in r["alarms"]]
    print(names)
    assert "High Return Temperature · uyarı" in names and "Water Alarm · alarm" in names, names
    assert not any("Force FC" in n for n in names), names                  # mesajlar alarm sayilmaz
    assert not any("Genel" in n for n in names), names                     # isimli bit varken genel bayrak eklenmez
    assert r["alarm_known"] is True
    d = {x["label"]: x for x in r["detail"]}
    assert d["Fan 3"]["alarm"] and d["Uzak sıcaklık"]["text"] == "—", d["Fan 3"]
    assert "Fan 4" not in d                                                # "yok" durumundaki fanlar gizli
    c.close()
    print("vertiv profili: tamam")
finally:
    p.kill()
