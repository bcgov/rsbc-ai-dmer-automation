#!/usr/bin/env python3
"""Small network checks for the provisioning scripts (stdlib only).

  netcheck.py is-private <host>          resolves only to private addresses
  netcheck.py in-range <host> <cidr>     resolves only to addresses in <cidr>
  netcheck.py tcp <host> <port>          a TCP connection opens
  netcheck.py tls <host> [port]          a TLS handshake completes (SNI, cert verified)
  netcheck.py local-in <cidr>            this host's outbound address is in <cidr>

Exit 0 when the check passes, 1 when it fails; one line on stdout says why.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
import sys

TIMEOUT_SECONDS = 8


def resolve(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


def local_address_toward(network: ipaddress.IPv4Network) -> str:
    """The source address this host would use to reach `network` (no packet is sent)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((str(next(network.hosts())), 53))
        return probe.getsockname()[0]
    finally:
        probe.close()


def main(argv: list[str]) -> int:
    command, host = argv[0], argv[1]
    try:
        if command == "local-in":
            network = ipaddress.ip_network(host)
            address = local_address_toward(network)
            inside = ipaddress.ip_address(address) in network
            print(
                f"this host uses {address} ({'inside' if inside else 'outside'} {network})"
            )
            return 0 if inside else 1
        if command in ("is-private", "in-range"):
            addresses = resolve(host)
            if command == "is-private":
                good = all(ipaddress.ip_address(a).is_private for a in addresses)
                wanted = "private addresses"
            else:
                network = ipaddress.ip_network(argv[2])
                good = all(ipaddress.ip_address(a) in network for a in addresses)
                wanted = f"addresses in {network}"
            print(
                f"{host} -> {', '.join(addresses)} ({'ok' if good else 'expected ' + wanted})"
            )
            return 0 if good else 1
        if command == "tcp":
            with socket.create_connection(
                (host, int(argv[2])), timeout=TIMEOUT_SECONDS
            ):
                pass
            print(f"{host}:{argv[2]} reachable")
            return 0
        if command == "tls":
            port = int(argv[2]) if len(argv) > 2 else 443
            context = ssl.create_default_context()
            # Never negotiate TLS 1.0/1.1, whatever the local OpenSSL allows.
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            with (
                socket.create_connection((host, port), timeout=TIMEOUT_SECONDS) as raw,
                context.wrap_socket(raw, server_hostname=host),
            ):
                pass
            print(f"{host}:{port} TLS ok")
            return 0
    except (OSError, ValueError) as exc:
        print(f"{host}: {type(exc).__name__}: {exc}")
        return 1
    print(f"unknown check {command}")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
