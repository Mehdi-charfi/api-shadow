"""Wait until a TCP port accepts connections (used by demo.sh). No HTTP request is sent,
so waiting on the recording proxy does not record anything."""

import socket
import sys
import time

port, deadline = int(sys.argv[1]), time.time() + float(sys.argv[2] if len(sys.argv) > 2 else 30)
while time.time() < deadline:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        sys.exit(0)
    except OSError:
        time.sleep(0.1)
sys.exit(f"timed out waiting for port {port}")
