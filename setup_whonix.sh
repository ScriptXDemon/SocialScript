# SocialV_1 - Whonix Setup Script
# Run on Whonix Workstation (graphical Xfce, Tor already working)
#
#   bash setup_whonix.sh
#
# Installs Python env, dependencies, Camoufox + Playwright browsers,
# and wires Tor (SOCKS5) + circuit rotation for this project.

set -e

echo "=============================================="
echo " SocialV_1 - Whonix Workstation Setup"
echo "=============================================="

# 0. Base system packages
sudo apt update
sudo apt install -y python3-pip python3-venv git curl unzip wget xvfb x11-utils

# sdwdate (time sync over Tor) - already in Whonix, ensure active
sudo systemctl enable sdwdate 2>/dev/null || true
sudo systemctl start sdwdate 2>/dev/null || true
echo "[+] Time sync (sdwdate) active. Verify with: date"

# 1. Python virtualenv
cd "$(dirname "$0")"
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip

# 2. Project dependencies
pip install -r requirements.txt
# Extra for Tor control + proxy support
pip install stem httpx[socks]

# 3. Browsers
python -m playwright install firefox
python -m camoufox fetch

# 4. Tor connectivity check
echo "[*] Testing Tor SOCKS5 (127.0.0.1:9050)..."
if curl --socks5-hostname 127.0.0.1:9050 --max-time 30 https://check.torproject.org 2>/dev/null | grep -qi "congratulations"; then
    echo "[+] Tor is working."
else
    echo "[!] Tor check inconclusive (Whonix usually passes). Continuing anyway."
fi

# 5. Gateway control port check (for circuit rotation)
echo "[*] Checking Gateway ControlPort (10.152.152.10:9051)..."
if timeout 5 bash -c "echo > /dev/tcp/10.152.152.10/9051" 2>/dev/null; then
    echo "[+] Gateway ControlPort reachable. Circuit rotation will work."
else
    echo "[!] ControlPort not reachable. Enable it on the Gateway (see README_WHONIX.md)."
    echo "    Circuit rotation will be skipped until fixed."
fi

# 6. Config: default Tor proxy for this project
cat > tor_env.sh <<'EOF'
# Source this file before running:  source tor_env.sh
export ARC_PROXY="socks5h://127.0.0.1:9050"
export TOR_CONTROL_HOST="10.152.152.10"
export TOR_CONTROL_PORT="9051"
export TOR_CONTROL_PASSWORD=""
EOF

echo ""
echo "=============================================="
echo " Setup complete."
echo " Next:"
echo "   1. source tor_env.sh"
echo "   2. Edit credentials.json with your accounts"
echo "   3. python app.py --platform facebook --mode login --account my_fb_account"
echo "   4. Dashboard:  python dashboard.py   (then open http://127.0.0.1:8080)"
echo "=============================================="
