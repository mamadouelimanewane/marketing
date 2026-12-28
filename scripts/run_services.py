"""Lance et surveille l’administration, les agents et le service invité."""

import argparse
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
QUICK_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com\b")


def launch(name, args, children, environment=None):
    with (DATA / f"{name}.log").open("wb") as log:
        process = subprocess.Popen(args, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT,
                                   creationflags=FLAGS)
    children.append(process)
    return process


def quick_tunnel(children):
    binary = DATA / "bin" / "cloudflared.exe"
    if not binary.is_file():
        raise RuntimeError("Installez le binaire officiel cloudflared dans data/bin pour le tunnel temporaire.")
    process = launch("tunnel", [str(binary), "tunnel", "--url", "http://127.0.0.1:8766",
                                "--protocol", "http2"], children)
    for _ in range(45):
        content = (DATA / "tunnel.log").read_text(encoding="utf-8", errors="replace")
        match = QUICK_URL.search(content)
        if match:
            origin = match.group()
            hostname = origin.removeprefix("https://")
            try:
                socket.getaddrinfo(hostname, 443)
            except OSError:
                pass
            else:
                return origin
        if process.poll() is not None:
            break
        time.sleep(1)
    if process.poll() is None:
        process.terminate()
    process.wait(timeout=5)
    children.remove(process)
    raise RuntimeError("Le nom HTTPS du tunnel Cloudflare ne répond pas dans le DNS.")


def serve(options):
    children = []
    try:
        environment = dict(os.environ)
        certificate = DATA / "tls" / "guest.crt"
        key = DATA / "tls" / "guest.key"
        local_tls = options.local_tls
        if options.quick_tunnel:
            try:
                environment["MARKETING_GUEST_BASE_URL"] = quick_tunnel(children)
            except RuntimeError as error:
                print(error, flush=True)
                local_tls = True
        if local_tls:
            if not certificate.is_file() or not key.is_file():
                raise RuntimeError("Certificat local absent dans data/tls.")
            environment["MARKETING_GUEST_BASE_URL"] = "https://127.0.0.1:8766"
        print("Origine invitée :", environment.get("MARKETING_GUEST_BASE_URL", "http://127.0.0.1:8766"), flush=True)
        for name, handler, port in (("admin", "marketing.app:app", "8765"),
                                    ("invites", "marketing.demo_guest:app", "8766")):
            command = [sys.executable, "-m", "uvicorn", handler, "--host", "127.0.0.1", "--port", port, "--no-access-log"]
            if name == "invites" and local_tls:
                command.extend(["--ssl-certfile", str(certificate), "--ssl-keyfile", str(key)])
            launch(name, command, children, environment)
        launch("agents", [sys.executable, "-m", "marketing.worker"], children, environment)
        while all(process.poll() is None for process in children):
            time.sleep(2)
        raise RuntimeError("Un service s’est arrêté. Consultez les journaux dans data.")
    finally:
        for process in reversed(children):
            if process.poll() is None:
                process.terminate()
        for process in children:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick-tunnel", action="store_true")
    parser.add_argument("--local-tls", action="store_true")
    parser.add_argument("--restart", action="store_true")
    options = parser.parse_args()
    DATA.mkdir(exist_ok=True)
    while True:
        try:
            serve(options)
        except RuntimeError as error:
            print(error, flush=True)
            if not options.restart:
                return 1
            time.sleep(30)


if __name__ == "__main__":
    raise SystemExit(main())
