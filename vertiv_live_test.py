import socket
import struct
import time

IP = "10.50.12.20"
PORT = 502
UNIT = 1

def recv_exact(s, n):
    data = b""
    while len(data) < n:
        chunk = s.recv(n - len(data))
        if not chunk:
            raise ConnectionError("Disconnected")
        data += chunk
    return data

tid = 0

def read(fc, addr, count):
    global tid
    tid += 1
    with socket.create_connection((IP, PORT), timeout=5) as s:
        s.settimeout(5)
        s.sendall(struct.pack(
            ">HHHBBHH",
            tid, 0, 6, UNIT, fc, addr, count
        ))
        header = recv_exact(s, 7)
        rt, proto, length, unit = struct.unpack(">HHHB", header)
        if rt != tid or proto != 0 or unit != UNIT:
            raise ValueError("Invalid header")
        if not 2 <= length <= 254:
            raise ValueError("Invalid length")
        data = recv_exact(s, length - 1)
        if data[0] == (fc | 128):
            raise ValueError("Modbus exception: " + str(data[1]))
        if data[0] != fc:
            raise ValueError("Unexpected function")
        expected = (count + 7) // 8 if fc == 2 else count * 2
        if data[1] != expected or len(data) != expected + 2:
            raise ValueError("Invalid payload")
        if fc == 2:
            return [
                (data[2 + i//8] >> (i%8)) & 1
                for i in range(count)
            ]
        return list(struct.unpack(">" + "h"*count, data[2:]))

metrics = [
    (1, "Return Setpoint", 10, "C"),
    (3, "Supply Setpoint", 10, "C"),
    (4, "Active Setpoint", 10, "C"),
    (280, "Unit Status", 1, ""),
    (281, "System Fan Request", 1, "%"),
    (283, "Cooling Request", 1, "%"),
]

statuses = {
    0: "DISPLAY OFF",
    1: "REMOTE OFF",
    2: "3POS OFF",
    3: "MONIT OFF",
    4: "TIMER OFF",
    5: "ALARM OFF",
    7: "STANDBY",
    11: "UNIT ON",
    12: "WARNING ON",
    13: "ALARM ON",
    15: "POWER FAIL",
    16: "MANUAL",
    17: "RESTART DELAY"
}

alarms = {
    1: "Retain Memory Error",
    4: "High Return Temperature",
    5: "High Supply Temperature",
    6: "High Remote Temperature",
    7: "Low Return Temperature",
    8: "Low Supply Temperature",
    9: "Low Remote Temperature",
    10: "Fan Alarm",
    11: "Fan Offline",
    12: "All Fans Offline",
    13: "Loss of Airflow",
    15: "BMS Offline"
}

print("VERTIV PCW - LIVE TEST")
print("Target:", IP)
print("READ ONLY")

# Compare both possible numbering conventions
for offset in [0, -1]:
    print("\n" + "="*60)
    print("ADDRESS OFFSET:", offset)
    print("="*60)

    for addr, name, scale, unit in metrics:
        try:
            raw = read(4, addr + offset, 1)[0]
            value = raw / scale
            if addr == 280:
                value = statuses.get(raw, f"UNKNOWN ({raw})")
            print(f"{addr:4} | {name:24} | {value} {unit}")
        except Exception as e:
            print(name, "ERROR:", e)
        time.sleep(0.5)

    print("\nALARMS")
    try:
        bits = read(2, 1 + offset, 15)
        for addr, name in alarms.items():
            state = "ACTIVE" if bits[addr-1] else "NORMAL"
            print(f"{addr:4} | {name:28} | {state}")
    except Exception as e:
        print("Alarm read error:", e)

    time.sleep(1)

print("\nTEST COMPLETE")
