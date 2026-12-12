"""Drive realistic traffic at the shop through the api-shadow recording proxy.

    python examples/traffic.py http://127.0.0.1:8100
"""

import sys

import httpx

base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8100"

with httpx.Client(base_url=base, timeout=10) as client:
    calls = [
        ("GET", "/health", None),
        ("GET", "/products", None),
        ("GET", "/products/A1", None),
        ("GET", "/products/B2", None),
        ("GET", "/products/NOPE", None),
        ("GET", "/customers/1", None),
        ("GET", "/customers/2", None),
        ("POST", "/customers", {"name": "Marvin", "nickname": "Martian"}),
        ("POST", "/customers", {"name": "Elmer"}),  # no nickname: optional in v1
        ("GET", "/customers/2", None),  # pre-seeded: independent of the POSTs above
        ("POST", "/orders", {"sku": "A1", "qty": 2}),
        ("POST", "/orders", {"sku": "C3", "qty": "3"}),  # qty as a string: coerced
        ("GET", "/orders/1", None),
        ("GET", "/orders/2", None),
        ("GET", "/health", None),
    ]
    for method, path, body in calls:
        r = client.request(method, path, json=body)
        print(f"  {method:<5} {path:<16} {r.status_code}")
