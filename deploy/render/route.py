"""Generate reviewable systemd units for the dedicated single-node profiles."""

from pathlib import Path
import ipaddress

from store import need, atomic


def units(site):
    s = site.s
    peer = s["cluster"]["frontend"]
    if s["profile"] == "existing":
        print(
            f"Use TCP passthrough on the private ingress to {peer}:443 for both DNS names. Preserve TLS and WebSocket traffic."
        )
        return
    target = "127.0.0.1" if s["profile"] == "local" else s["node"]["address"]
    name = "mrassistant-" + site.install[:12]
    folder = site.base / "route"
    folder.mkdir(exist_ok=True, mode=0o700)
    socket = f"""[Unit]
Description=Private mrassistant HTTPS socket
After=network-online.target
Wants=network-online.target

[Socket]
ListenStream={target}:443
NoDelay=true

[Install]
WantedBy=sockets.target
"""
    # Avoid a network-online ordering cycle for sockets wanted by sockets.target.
    socket = socket.replace(
        "After=network-online.target\nWants=network-online.target\n", ""
    ).replace("NoDelay=true", "NoDelay=true\nFreeBind=true")
    proxy = f"""[Unit]
Description=Forward private TLS to the mrassistant frontend
After=k3s.service
Requires={name}.socket

[Service]
DynamicUser=true
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
RestrictAddressFamilies=AF_UNIX AF_INET
ExecStart=/usr/lib/systemd/systemd-socket-proxyd {peer}:443
"""
    atomic(folder / (name + ".socket"), socket.encode())
    atomic(folder / (name + ".service"), proxy.encode())
    print("Generated", folder, "· listen", target + ":443", "· forward", peer + ":443")
    if s["profile"] == "server":
        print(
            "Restrict port 443 to trusted private clients at the firewall before starting the socket."
        )
    print(
        "Review both units before installing. Leave them disabled until both names resolve on the client."
    )
    print("Unit", name + ".socket")
