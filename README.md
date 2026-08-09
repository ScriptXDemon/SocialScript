# SocialV_1

Facebook/Instagram scraper + dashboard + account creator, packaged from the
running ARC LANTERN stack. Supports direct mode (Windows/Linux/Docker) and
Whonix + Tor with per-session circuit rotation.

## Quick start (any Linux/Windows host)

```bash
# Linux/macOS
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
python -m playwright install firefox && python -m camoufox fetch
python dashboard.py            # dashboard at http://127.0.0.1:8080
python app.py --platform facebook --mode scrape --target "URL" --account my_fb_account
```

Windows: `powershell -ExecutionPolicy Bypass -File run.ps1`

## Whonix + Tor

See **README_WHONIX.md** for the full gateway/workstation setup. Summary:

```bash
# on the Workstation
bash setup_whonix.sh          # installs everything
source tor_env.sh             # ARC_PROXY=socks5h://127.0.0.1:9050
python tor_rotate.py          # rotate exit circuit
python app.py --platform facebook --mode scrape --target "URL" --account my_fb_account
```

## Features

- Camoufox anti-detection browser (random fingerprint per launch)
- Per-account saved sessions (skip login after first success)
- Posts + comments + videos + **Photos tab** capture, full-card screenshots
- Manual CAPTCHA / 2FA flow (dashboard code entry + noVNC in Docker)
- Enterprise reCAPTCHA auto-solve via capsolver (env-configured)
- Multi-instance orchestration (master dashboard forwarding jobs to peers)
- agent-reach platforms: Twitter, Reddit, YouTube, GitHub, Bilibili, XiaoHongShu, gnfgf"user_5BxvM9qage4SauQ77zjLxVfvJpajQtwhGAJ5Bb3a4ekbkbxRocJd4gS7KHbSHDczNbSagJdCvrRmPgcMSTrwhpmB"hfthb

## Config

Everything is env-driven (`ARC_PROXY`, `ARC_HEADLESS`, `ARC_MAX_POSTS`,
`ARC_MAX_SCROLLS`, `ARC_CREDENTIALS`, `CAPTCHA_*`, `TOR_*`). See
README_WHONIX.md §7.

## Layout

```
app.py, dashboard.py, create_fb_account.py, page_probe.py, reach.py
requirements.txt, credentials.json
static/, templates/, vendor/agent-reach/
setup_whonix.sh, tor_rotate.py, run.ps1, README_WHONIX.md
```
