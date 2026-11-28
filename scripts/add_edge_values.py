"""Adds the demo gateway's settings to the generated Helm values.

    EDGE_DNS_LABEL=name EDGE_ALLOWED_CIDRS="a.b.c.d/32" python add_edge_values.py values.generated.json

With no EDGE_DNS_LABEL the file is left alone and the app stays private. The allowed addresses come
from a GitHub secret, so they are never in the repository and are masked in the public logs. They
are written into the values file rather than passed with --set, which would put them in the command.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import sys

_LABEL = re.compile(r"^[a-z][a-z0-9-]{1,61}[a-z0-9]$")  # Azure's rule for a DNS name label


class BadEdgeSetting(Exception):
    pass


def edge_values(label: str, cidrs: str) -> dict[str, object] | None:
    """The `edge` block, or None when the gateway is off. Anything doubtful stops the deploy."""
    label = label.strip()
    if not label:
        return None
    if not _LABEL.match(label):
        raise BadEdgeSetting("EDGE_DNS_LABEL must be lower-case letters, digits and hyphens")
    allowed: list[str] = []
    for entry in filter(None, re.split(r"[\s,]+", cidrs)):
        try:
            network = ipaddress.ip_network(entry, strict=True)
        except ValueError:
            # The entry itself is not echoed: the logs are public.
            raise BadEdgeSetting("an entry in EDGE_ALLOWED_CIDRS is not a valid range") from None
        if network.version != 4 or network.prefixlen < 24 or not network.is_global:
            raise BadEdgeSetting("each range must be a public IPv4 range from /24 to /32")
        allowed.append(str(network))
    if not allowed:
        raise BadEdgeSetting("EDGE_ALLOWED_CIDRS is empty: refusing to open the app to no list")
    return {"enabled": True, "dnsLabel": label, "allowedCidrs": allowed}


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: add_edge_values.py <values.json>", file=sys.stderr)
        return 2
    try:
        edge = edge_values(
            os.environ.get("EDGE_DNS_LABEL", ""), os.environ.get("EDGE_ALLOWED_CIDRS", "")
        )
    except BadEdgeSetting as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if edge is None:
        print("edge gateway: off")
        return 0
    with open(argv[0], encoding="utf-8") as fh:
        values = json.load(fh)
    values["edge"] = edge
    with open(argv[0], "w", encoding="utf-8") as fh:
        json.dump(values, fh, indent=2)
    print("edge gateway: on")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
