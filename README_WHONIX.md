# SocialV_1 — Whonix Setup Guide

This folder contains the ARC LANTERN codebase (scraper + dashboard + account
creator) packaged for running inside **Whonix Workstation** so all traffic
flows over Tor, with **circuit rotation** so Facebook can't link sessions to
one exit IP.

```
SocialV_1/
├── app.py                 # main scraper (Facebook/Instagram)
├── dashboard.py           # Flask dashboard (job control + post browser)
├── create_fb_account.py   # automated FB account creator (temp email)
├── page_probe.py          # DOM diagnostic probe
├── reach.py               # agent-reach platform integrations
├── requirements.txt
├── credentials.json       # <<< YOUR ACCOUNTS (edit me)
├── static/                # dashboard frontend
├── templates/             # dashboard HTML
├── vendor/agent-reach/    # vendored platform capability layer
├── setup_whonix.sh        # one-shot installer (run on Workstation)
├── tor_rotate.py          # Tor circuit rotation helper
└── tor_env.sh             # created by setup: exports ARC_PROXY etc.
```

---

## 1. Gateway Configuration (optional but recommended)

Circuit rotation needs the Gateway's Tor control port so the Workstation can
request fresh circuits between sessions.

**On the Whonix Gateway:**

```bash
sudo nano /etc/tor/torrc
```

Add/uncomment:

```
ControlPort 9051
HashedControlPassword 16:XXXXXXXXXXXXXXXXXXXX
```

Generate the hash:

```bash
tor --hash-password your_secure_password
```

Paste the output after `HashedControlPassword`. Restart Tor:

```bash
sudo systemctl restart tor
sudo netstat -tlnp | grep 9051
```

The Workstation reaches the Gateway at `10.152.152.10:9051`.

If you skip this, everything still works — just no per-session IP rotation.

---

## 2. Transfer the Project Into Whonix

From the host, get this folder into the Workstation. Any of:

- **OnionShare** (recommended, encrypted): host → OnionShare → download in
  the Workstation's Tor Browser
- **Shared folder** (VirtualBox): mount read-only, then copy
- **SCP** over the host-only network

Then:

```bash
cd ~
mkdir -p ~/SocialV_1
# copy the contents of SocialV_1/ here (OnionShare download, or cp from mount)
cd ~/SocialV_1
```

---

## 3. One-Shot Setup (on the Workstation)

```bash
cd ~/SocialV_1
bash setup_whonix.sh
```

This installs:
- system deps (pip, venv, xvfb, git, curl)
- Python venv + `requirements.txt` + `stem` + `httpx[socks]`
- Playwright Firefox + Camoufox binaries
- Verifies Tor SOCKS5 and the Gateway control port
- Writes `tor_env.sh` with the Tor proxy config

**If Camoufox/Playwright download times out over Tor**, just re-run the
relevant line — Tor is slow but eventually completes:

```bash
source venv/bin/activate
python -m camoufox fetch
```

---

## 4. Configure & Run

```bash
cd ~/SocialV_1
source venv/bin/activate
source tor_env.sh          # sets ARC_PROXY=socks5h://127.0.0.1:9050
```

**Edit `credentials.json`** — add your accounts:

```json
{
  "facebook": {
    "my_fb_account": { "email": "...", "password": "..." }
  }
}
```

**Rotate the circuit before each session** (fresh exit IP):

```bash
python tor_rotate.py
```

**Run the scraper:**

```bash
python app.py --platform facebook --mode login --account my_fb_account
python app.py --platform facebook --mode scrape \
    --target "https://www.facebook.com/cnninternational" \
    --account my_fb_account --max-posts 50
```

**Run the dashboard** (job control + browse posts):

```bash
python dashboard.py        # then open http://127.0.0.1:8080 in Tor Browser
```

**Create a new Facebook account** (temp email; may be rejected by FB):

```bash
python create_fb_account.py
```

Because the Workstation runs Xfce with a real display, Camoufox opens
visibly and PyAutoGUI CAPTCHA alerts appear normally. For headless runs use
`--headless` (CAPTCHAs then need capsolver, configured via env).

---

## 5. How Tor Is Wired In

- `app.py` reads `Config.PROXY = os.environ.get("ARC_PROXY")` and passes it
  to Camoufox (`proxy=Config.PROXY`). `tor_env.sh` sets it to
  `socks5h://127.0.0.1:9050`.
- `create_fb_account.py` uses `proxy=None` by default — change its
  `AsyncCamoufox(proxy=...)` to `proxy="socks5h://127.0.0.1:9050"` if you
  want account creation over Tor too.
- `tor_rotate.py` sends `NEWNYM` through the Gateway control port
  (`10.152.152.10:9051`). Requires the Gateway config from §1.
- All HTTP in `reach.py` / agent-reach goes through the same Tor SOCKS proxy
  when `ARC_PROXY` is exported.

---

## 6. Anonymity Checklist

| Component          | Check                                          |
|--------------------|------------------------------------------------|
| Time sync          | `sudo systemctl status sdwdate`                |
| Tor SOCKS          | `curl --socks5-hostname 127.0.0.1:9050 https://check.torproject.org` |
| Venv               | `source ~/SocialV_1/venv/bin/activate`         |
| Circuit rotation   | `python tor_rotate.py` (IP should change)      |
| ControlPort        | `nc -zv 10.152.152.10 9051`                    |

**Operational hygiene:**

- Take a **snapshot** of the Workstation before automation; roll back after.
- Or use a **disposable cloned Workstation** for heavy sessions.
- Data lands in `~/SocialV_1/output/` and `~/SocialV_1/evidence.db` —
  exfiltrate via an air-gapped/OnionShare method before rolling back.
- Facebook aggressively blocks: disposable-email signups, rapid repeat
  scrapes from one session, and fingerprint reuse. Rotate circuits between
  sessions and give sessions time to cool down.

---

## 7. Environment Variables (all optional)

| Var                     | Default                | Purpose                          |
|-------------------------|------------------------|----------------------------------|
| `ARC_PROXY`             | (none → direct)        | Tor SOCKS5 proxy for Camoufox    |
| `ARC_HEADLESS`          | `0`                    | `1` = headless browser           |
| `ARC_MAX_POSTS`         | `30`                   | default max posts per scrape     |
| `ARC_MAX_SCROLLS`       | `60`                   | scroll budget per feed           |
| `ARC_CREDENTIALS`       | `~/arc_lantern/credentials.json` | credentials file path |
| `TOR_CONTROL_HOST/PORT` | `10.152.152.10:9051`   | Gateway control endpoint         |
| `TOR_CONTROL_PASSWORD`  | (empty)                | control port password            |
