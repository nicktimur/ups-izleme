#!/bin/bash
# Sahte UPS kartlarini (MGE, Vertiv, APC) baslatir ve testleri calistirir.
cd "$(dirname "$0")" || exit 1
PY="$(command -v python3 || command -v python)"
"$PY" fake_agent.py & A=$!      # MGE Galaxy  -> 127.0.0.1:16161
"$PY" fake_vertiv.py & B=$!     # Vertiv      -> 127.0.0.1:16162
"$PY" fake_apc.py & C=$!        # APC NMC2    -> 127.0.0.1:16163
"$PY" fake_modbus.py 15020 & F=$!                                        # Chiller (Modbus TCP)
"$PY" fake_bacnet.py --port 47809 --kind crah & D=$!                       # CRAH (BACnet)
"$PY" fake_bacnet.py --port 47810 --kind chiller --instance 2001 & E=$!    # Chiller (BACnet)
export BILDIRIM_DOSYASI="$(mktemp -d)/bildirim.json"   # testler gercek e-posta gondermesin
trap 'kill $A $B $C $D $E $F 2>/dev/null' EXIT
sleep 1
echo "== Cekirdek testleri (DHCP, seri konsol, web paneli) =="; "$PY" test_rest.py || exit 1
echo "== Arayuz API testleri =="; "$PY" test_gui.py || exit 1
echo "== Uc kartin otomatik tanimasi =="
for p in 16161 16162 16163; do "$PY" ../galaxy7000.py find --ip 127.0.0.1 --snmp-port $p | grep BULUNDU; done
echo "== BACnet okuma =="; "$PY" ../bacnet.py points 127.0.0.1 --port 47809 > /tmp/_bac.txt && head -3 /tmp/_bac.txt
echo "== Modbus okuma =="; "$PY" ../modbus.py 127.0.0.1 --port 15020 --count 3 || exit 1
echo "== Tum cihazlar (tarama + coklu izleme) =="; "$PY" test_fleet.py || exit 1
echo "== Alarm okuma =="; "$PY" ../galaxy7000.py alarms 127.0.0.1 --snmp-port 16161
echo "== Adi okunamayan alarmlar (yedek yollar) =="; "$PY" test_alarms.py || exit 1
echo "== MAC adresinden bulma =="; "$PY" test_macbul.py || exit 1
echo "== Vertiv PCW (Modbus) =="; "$PY" test_vertiv.py || exit 1
echo "== E-posta bildirimi (sahte SMTP) =="; "$PY" test_bildirim.py || exit 1
echo "Tamam."
