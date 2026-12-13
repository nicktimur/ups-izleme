import socket
import struct
import time

IP = "10.50.12.18"
PORT = 502
UNIT_ID = 1
TIMEOUT = 5

transaction = 0

def recv_exact(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("Connection closed")
        data += chunk
    return data

def read_registers(sock, function, address, count):
    global transaction
    transaction += 1

    request = struct.pack(
        ">HHHBBHH",
        transaction, 0, 6,
        UNIT_ID, function, address, count
    )

    print("TX:", request.hex(" "))
    sock.sendall(request)

    header = recv_exact(sock, 7)
    tid, protocol, length, unit = struct.unpack(">HHHB", header)

    if protocol != 0 or tid != transaction or unit != UNIT_ID:
        raise ValueError("Invalid Modbus header")

    if not 2 <= length <= 254:
        raise ValueError("Invalid response length")

    response = recv_exact(sock, length - 1)

    print("RX:", (header + response).hex(" "))

    if response[0] == (function | 0x80):
        errors = {
            1: "Illegal Function",
            2: "Illegal Data Address",
            3: "Illegal Data Value",
            4: "Server Device Failure"
        }

        code = response[1]
        print("MODBUS EXCEPTION:", errors.get(code, code))
        return None

    if response[0] != function:
        raise ValueError("Unexpected function")

    if response[1] != count * 2 or len(response) != 2 + count * 2:
        raise ValueError("Invalid register response")

    return struct.unpack(">" + "H" * count, response[2:])

print("=" * 65)
print("VERTIV LIEBERT PCW - MODBUS TCP TEST")
print(f"Target: {IP}:{PORT}")
print(f"Unit ID: {UNIT_ID}")
print("Mode: READ ONLY")
print("=" * 65)

tests = [
    (3, 0, 1),
    (4, 0, 1),
    (3, 1, 1),
    (4, 1, 1)
]

success = 0

for function, address, count in tests:
    print(f"\nFC{function:02d} | Address: {address}")

    try:
        with socket.create_connection(
            (IP, PORT), timeout=TIMEOUT
        ) as sock:

            sock.settimeout(TIMEOUT)
            values = read_registers(
                sock, function, address, count
            )

            if values is not None:
                success += 1

                for i, value in enumerate(values):
                    signed = value if value < 32768 else value - 65536

                    print(
                        f"Register {address+i:5d} | "
                        f"RAW={value:5d} | "
                        f"SIGNED={signed:6d} | "
                        f"HEX=0x{value:04X}"
                    )

    except socket.timeout:
        print("TIMEOUT")
    except Exception as e:
        print("ERROR:", e)

    time.sleep(1)

print("\n" + "=" * 65)
print(f"Successful reads: {success}/{len(tests)}")
print("=" * 65)
