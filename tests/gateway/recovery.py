#!/usr/bin/env python3
"""Exercise gateway withdrawal, stale tickets and signing-key rollover."""

import argparse
from pathlib import Path
import socket
import subprocess
import tempfile
import time

from cryptography.hazmat.primitives.asymmetric import rsa
from exercise import read_exact, terminal, ticket
from fixture import GatewayRelay, IP, Lab, MARK, OWNER, launch, serve, wait


def open_socket(lab, outer):
    channel = socket.socket(socket.AF_UNIX)
    channel.settimeout(8)
    channel.connect(str(lab.home / "session.sock"))
    channel.sendall(b"MRA1 " + outer.encode())
    return channel


def restart(lab):
    return launch(lab.stack, lab.log, [lab.gateway, "serve", lab.cfg], env=lab.env)


def probe(lab, live=False):
    return (
        subprocess.run(
            [lab.gateway, "probe", "--port", str(lab.probe), *(["--live"] if live else [])],
            env=lab.env,
            timeout=10,
            capture_output=True,
        ).returncode
        == 0
    )


def restarts(lab):
    with lab.desktop() as app:
        assert app.stdout.readline()
        stale = ticket(lab)
        with open_socket(lab, ticket(lab)) as conn:
            assert read_exact(conn, len(MARK) + 3) == b"OK\n" + MARK.encode()
            lab.gateway_process.terminate()
            lab.gateway_process.wait(timeout=10)
            assert not conn.recv(1)
        wait(lambda: not lab.manager.streams)
        assert not probe(lab)
        # On cold start the gateway can precede the issuer. During that
        # interval liveness must respond without exposing the API.
        previous = lab.idp.fetches
        lab.idp.unavailable = True
        lab.gateway_process = restart(lab)
        wait(lambda: lab.idp.fetches > previous)
        assert probe(lab, True) and not probe(lab)
        assert lab.gateway_process.poll() is None
        lab.idp.unavailable = False
        wait(lambda: probe(lab), seconds=25)
        assert lab.gateway_process.poll() is None
        print("Late issuer at boot kept the API closed and recovered in the same process")
        count = lab.manager.detaches
        with open_socket(lab, stale) as conn:
            assert not conn.recv(1)
        assert lab.manager.detaches == count
        with terminal(lab):
            pass
        lab.relay.shutdown()
        lab.relay.server_close()
        with open_socket(lab, ticket(lab)) as conn:
            assert not conn.recv(1)
        assert "result" in lab.rpc("changes")
        lab.relay = serve(
            lab.stack, GatewayRelay(lab.pki / "manager", lab.manager, (IP, lab.ports[2]))
        )
        with terminal(lab):
            lab.traefik.terminate()
            # Traefik is allowed a brief drain before forcibly withdrawing the route.
            try:
                lab.traefik.wait(timeout=2)
            except subprocess.TimeoutExpired:
                lab.traefik.kill()
                lab.traefik.wait(timeout=5)
        lab.start_proxy()
        wait(lambda: lab.request("capabilities").ok)
        with terminal(lab, "vibe"):
            pass
        print("Gateway restart, stale ticket rejection, manager outage and proxy withdrawal passed")
        lab.access.unlink()
        assert probe(lab, True) and not probe(lab)
        assert lab.request("capabilities").status_code == 403
        lab.access.write_text(OWNER)
        wait(lambda: probe(lab))


def keys(lab):
    old = lab.idp.sign()
    previous = lab.idp.kid
    lab.idp.previous[previous] = lab.idp.key
    lab.idp.kid = "rotated"
    lab.idp.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    new = lab.idp.sign()
    wait(lambda: lab.request("capabilities", token=new).ok, seconds=15)
    assert lab.request("capabilities", token=old).ok
    count = lab.idp.fetches
    lab.idp.previous.clear()
    unknown = lab.idp.sign(header={"kid": "not-available"})
    for _ in range(5):
        assert lab.request("capabilities", token=unknown).status_code == 401
    assert lab.idp.fetches == count
    time.sleep(10.2)
    assert lab.request("capabilities", token=unknown).status_code == 401
    assert lab.idp.fetches == count + 1
    assert lab.request("capabilities", token=old).status_code == 401
    assert lab.request("capabilities", token=new).ok
    print("Overlapping issuer certificates, throttled discovery and old-key removal passed")


def unavailable(lab):
    # A cached signing key survives a transient outage, then becomes unusable.
    lab.idp.unavailable = True
    assert lab.request("capabilities").ok
    for _ in range(65):
        time.sleep(5)
        if not probe(lab):
            break
    assert not probe(lab) and probe(lab, True)
    assert lab.request("capabilities").status_code == 503
    lab.idp.unavailable = False
    wait(lambda: probe(lab), seconds=15)
    assert lab.request("capabilities").ok
    print("Stale JWKS closed readiness and rejected a new token until recovery")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", required=True)
    parser.add_argument("--client", required=True)
    parser.add_argument("--traefik", required=True)
    parser.add_argument(
        "--stale", action="store_true", help="Also rehearse the five-minute key-cache outage"
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as name:
        with Lab(Path(name), args.client, args.gateway, args.traefik, life=460) as lab:
            restarts(lab)
            keys(lab)
            if args.stale:
                unavailable(lab)
            print("Redacted requests", lab.check_logs())


if __name__ == "__main__":
    main()
