#!/usr/bin/env python3
"""SocialV_1 - Tor circuit rotation helper.

Rotates the Tor exit circuit via the Whonix Gateway control port so each
scrape/account-creation session exits from a fresh IP.

Requires on the Whonix Gateway (/etc/tor/torrc):
    ControlPort 9051
    HashedControlPassword <hash from: tor --hash-password your_password>

Usage:
    python tor_rotate.py            # rotate circuit (uses env TOR_* or defaults)
    python tor_rotate.py --check    # print current exit IP
"""

import argparse
import os
import sys

try:
    import requests
except ImportError:
    requests = None


def get_exit_ip(proxy="socks5h://127.0.0.1:9050"):
    """Return the current Tor exit IP via check.torproject.org."""
    if requests is None:
        return None
    try:
        r = requests.get("https://check.torproject.org/api/ip",
                         proxies={"http": proxy, "https": proxy}, timeout=30)
        data = r.json()
        return data.get("IP") if data.get("IsTor") else None
    except Exception:
        return None


def rotate_circuit(host=None, port=None, password=None):
    """Ask the Gateway to build a fresh circuit (NEWNYM)."""
    from stem import Signal
    from stem.control import Controller

    host = host or os.environ.get("TOR_CONTROL_HOST", "10.152.152.10")
    port = int(port or os.environ.get("TOR_CONTROL_PORT", "9051"))
    password = password if password is not None \
        else os.environ.get("TOR_CONTROL_PASSWORD", "")

    with Controller.from_port(address=host, port=port) as controller:
        controller.authenticate(password=password)
        controller.signal(Signal.NEWNYM)
    return True


def main():
    ap = argparse.ArgumentParser(description="Rotate the Tor circuit")
    ap.add_argument("--check", action="store_true",
                    help="Just print the current exit IP")
    ap.add_argument("--wait", type=float, default=5.0,
                    help="Seconds to wait after NEWNYM before re-checking")
    args = ap.parse_args()

    proxy = os.environ.get("ARC_PROXY", "socks5h://127.0.0.1:9050")
    before = get_exit_ip(proxy)
    print(f"Exit IP before: {before}")

    if args.check:
        return

    try:
        rotate_circuit()
        print("NEWNYM sent - waiting for new circuit...")
        import time
        time.sleep(args.wait)
        after = get_exit_ip(proxy)
        print(f"Exit IP after:  {after}")
        if before and after and before != after:
            print("[+] Circuit rotated - new IP.")
        else:
            print("[!] IP unchanged or could not verify.")
    except Exception as e:
        print(f"[!] Circuit rotation failed: {e}")
        print("    Enable ControlPort on the Gateway (see README_WHONIX.md).")
        sys.exit(1)


if __name__ == "__main__":
    main()
