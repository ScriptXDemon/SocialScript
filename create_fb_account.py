#!/usr/bin/env python3
"""
ARC LANTERN – Automated Facebook Account Creator (Educational)
Uses temporary email, Camoufox, Playwright, and manual CAPTCHA solving.

Run: python create_fb_account.py
"""

import asyncio
import json
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path

# Windows consoles default to cp1252; force UTF-8 so unicode prints don't crash
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from playwright.async_api import async_playwright
from camoufox import AsyncCamoufox
from browserforge.fingerprints import Screen
import requests

# pyautogui is only needed for CAPTCHA alerts (GUI). In headless containers
# without tkinter it crashes at import time (missing libtk8.6.so aborts the
# process, which try/except cannot catch). Probe tkinter first; if it is
# missing, the CAPTCHA flow falls back to a terminal prompt.
def _has_pyautogui():
    try:
        import tkinter  # noqa: F401 – pyautogui requires tkinter for alerts
        import pyautogui as _pg
        return _pg
    except Exception:
        return None


_pyautogui = None

def _ask_code_gui(email_addr: str, inbox_dead: bool) -> str:
    """GUI dialog for manual code entry. Returns the code, 'SKIP', or ''.

    Works even when the script's stdio is redirected (no console input).
    Falls back to console input() when no GUI is available.
    """
    code = ""
    try:
        import tkinter as tk
        from tkinter import simpledialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        msg = (f"Email: {email_addr}\n\n"
               + ("The auto-retrieved mailbox was deleted, but the "
                  "confirmation page is live.\n" if inbox_dead else "")
               + "Get the 5-6 digit code from the mailbox and enter it.\n"
               + "Cancel to retry with a fresh inbox.")
        code = simpledialog.askstring("ARC LANTERN – Enter code", msg, parent=root)
        root.destroy()
        if code is None:
            return ""
        return code.strip()
    except Exception:
        pass
    try:
        return input("Confirmation code (or ENTER to retry): ").strip()
    except Exception:
        return ""

# ===================== CONFIG =====================
import tempfile

BROWSER_PROFILE_DIR = Path.home() / "arc_lantern" / "profiles" / "account_creator"
BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

CREDENTIALS_FILE = Path.home() / "arc_lantern" / "credentials.json"

CAPTCHA_TIMEOUT = 120  # seconds
TMP_DIR = Path(tempfile.gettempdir())

# ===================== IDENTITY GENERATOR =====================
FAKE_FIRST_NAMES = [
    "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Avery", "Quinn",
    "Cameron", "Parker", "Hayden", "Reese", "Skyler", "Dakota", "Rowan",
    "Sage", "Emerson", "Finley", "Kendall", "Payton"
]
FAKE_LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Rodriguez", "Martinez", "Hernandez", "Lopez", "Gonzalez",
    "Wilson", "Anderson", "Thomas", "Taylor", "Moore", "Jackson", "Martin"
]

def generate_identity():
    first = random.choice(FAKE_FIRST_NAMES)
    last = random.choice(FAKE_LAST_NAMES)
    # birth date: between 1990 and 2000 (makes you 26‑36)
    year = random.randint(1990, 2000)
    month = random.randint(1, 12)
    day = random.randint(1, 28)
    gender = random.choice(["male", "female"])
    return {
        "first_name": first,
        "last_name": last,
        "full_name": f"{first} {last}",
        "year": str(year),
        "month": str(month),
        "day": str(day),
        "gender": gender,
    }

# ===================== TEMPORARY EMAIL =====================
# Providers with the same mail.tm-compatible API. mail.gw is preferred:
# separate service, fresher domains (mail.tm's emalupe.com has been burned
# and its inboxes get deleted on FB mail receipt).
EMAIL_PROVIDERS = [
    "https://api.mail.gw",
    "https://api.mail.tm",
]

class TempEmail:
    """Temp-mail wrapper (mail.tm-compatible API) – creates an inbox, fetches
    emails, extracts the confirmation code.

    (Guerrilla Mail's @guerrillamailblock.com domain is blocklisted by
    Facebook, which rejects signups with a generic registration error.
    The providers here are not blocklisted.)
    """

    def __init__(self):
        self.session = requests.Session()
        self.email_addr = None
        self.password = None
        self.token = None
        self.BASE = EMAIL_PROVIDERS[0]

    def create_inbox(self):
        # Try providers in order until one creates an inbox successfully.
        last_err = None
        for base in EMAIL_PROVIDERS:
            self.BASE = base
            try:
                r = self.session.get(self.BASE + "/domains", timeout=15)
                r.raise_for_status()
                domain = r.json()["hydra:member"][0]["domain"]
                self.password = f"ARC{random.randint(10000, 99999)}!"
                self.email_addr = f"arc{random.randint(100000, 999999)}@{domain}"
                r = self.session.post(self.BASE + "/accounts", json={
                    "address": self.email_addr, "password": self.password}, timeout=15)
                r.raise_for_status()
                # Authenticate and keep the bearer token
                r = self.session.post(self.BASE + "/token", json={
                    "address": self.email_addr, "password": self.password}, timeout=15)
                r.raise_for_status()
                self.token = r.json()["token"]
                print(f"[+] Temporary email: {self.email_addr} (via {self.BASE})")
                return self.email_addr
            except Exception as e:
                last_err = e
                print(f"[!] provider {base} failed: {e}")
        raise RuntimeError(f"All email providers failed: {last_err}")

    def get_confirmation_code(self, timeout=120):
        """Poll inbox for a Facebook confirmation email and extract the code."""
        headers = {"Authorization": f"Bearer {self.token}"}
        start = time.time()
        while time.time() - start < timeout:
            try:
                r = self.session.get(self.BASE + "/messages", headers=headers, timeout=15)
            except Exception as e:
                print(f"[!] mail.tm poll error: {e}")
                time.sleep(5)
                continue
            if r.status_code == 401:
                # Token expired – re-authenticate (fresh session, backoff)
                print("[!] mail.tm token expired – re-authenticating")
                reauth_ok = False
                for _ in range(3):
                    try:
                        fresh = requests.post(self.BASE + "/token", json={
                            "address": self.email_addr, "password": self.password}, timeout=15)
                        if fresh.status_code == 200:
                            self.token = fresh.json()["token"]
                            headers = {"Authorization": f"Bearer {self.token}"}
                            reauth_ok = True
                            break
                        # Account was deleted – fail fast so the next attempt
                        # (fresh inbox) can start instead of waiting.
                        if "no longer exists" in fresh.text.lower():
                            print("[!] mail.tm account was deleted – inbox unusable")
                            return "INBOX_DEAD"
                    except Exception:
                        pass
                    time.sleep(3)
                if not reauth_ok:
                    print("[!] mail.tm re-auth failed – retrying in 10s")
                    time.sleep(10)
                continue
            if r.status_code != 200:
                time.sleep(5)
                continue
            emails = r.json().get("hydra:member", [])
            for mail in emails:
                subject = mail.get("subject", "")
                msg_id = mail.get("id", "")
                if not msg_id:
                    continue
                # Fetch full message body for the code
                try:
                    r2 = self.session.get(f"{self.BASE}/messages/{msg_id}", headers=headers, timeout=15)
                except Exception:
                    continue
                body = ""
                if r2.status_code == 200:
                    body = r2.json().get("text", "") or ""
                # Facebook's confirmation email: subject or body contains the code
                is_fb = ("facebook" in subject.lower()
                         or "confirmation code" in subject.lower()
                         or "facebook" in body.lower()
                         or "confirmation code" in body.lower())
                if is_fb:
                    code_match = re.search(r'\b(\d{5,6})\b', body)
                    if code_match:
                        return code_match.group(1)
                    # Some formats put the code in the subject
                    code_match = re.search(r'\b(\d{5,6})\b', subject)
                    if code_match:
                        return code_match.group(1)
            time.sleep(5)
        return None

# ===================== CAPTCHA HANDLER =====================
async def solve_captcha(page, context="account creation"):
    print("\n" + "="*60)
    print(f"    URL: {page.url}")
    print("="*60)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    screenshot_path = str(TMP_DIR / f"captcha_{timestamp}.png")
    await page.screenshot(path=screenshot_path)
    print(f"[*] Screenshot: {screenshot_path}")
    try:
        pg = _has_pyautogui()
        if pg:
            pg.alert(
                f"CAPTCHA required for {context}.\n\nSolve it in the browser and click OK.",
                "ARC LANTERN – CAPTCHA"
            )
        else:
            print("[!] No GUI – please solve manually and press Enter in the terminal.")
            input()
    except Exception:
        print("[!] No GUI – please solve manually and press Enter in the terminal.")
        input()
    # wait for captcha to disappear
    start = time.time()
    while time.time() - start < CAPTCHA_TIMEOUT:
        if not await detect_captcha(page):
            print("[+] CAPTCHA solved")
            await asyncio.sleep(2)
            return True
        await asyncio.sleep(5)
    print("[!] CAPTCHA timeout")
    return False

async def detect_captcha(page):
    try:
        if await page.query_selector('iframe[src*="captcha"], iframe[src*="recaptcha"], div[class*="captcha"]'):
            return True
        body = (await page.inner_text("body")).lower()
        if any(x in body for x in ["captcha", "security check", "prove you"]):
            return True
    except:
        pass
    return False

# ===================== ACCOUNT CREATION FLOW =====================
async def _click_retry(locator, attempts: int = 3):
    """Click a locator with retries.

    Camoufox humanize() can make Playwright's actionability click hang
    mid-click; retry a couple of times, then fall back to a JS click.
    """
    for i in range(attempts):
        try:
            await locator.click(timeout=8000)
            return
        except Exception:
            if i == attempts - 1:
                # Last resort – JS click (bypasses actionability checks)
                await locator.evaluate("(el) => el.click()")
                return


async def _fill_by_label(page, label: str, value: str):
    """Fill an input whose field container shows the given label text.

    The modern Comet signup form has inputs with no name/placeholder/aria-label;
    each input lives in a container div whose innerText is the field label.
    Locate the container by label text, then fill its <input>.
    """
    found = await page.evaluate(
        """([label, value]) => {
            // Find any element whose trimmed innerText is exactly the label and
            // which has an <input> as a direct child (field container).
            const all = document.querySelectorAll('div, label');
            for (const c of all) {
                if (!c.querySelector('input')) continue;
                const inp = Array.from(c.children).find(
                    (el) => el.tagName === 'INPUT');
                if (!inp) continue;
                const t = (c.innerText || '').trim();
                if (t === label) {
                    const setter = Object.getOwnPropertyDescriptor(
                        window.HTMLInputElement.prototype, 'value').set;
                    setter.call(inp, value);
                    inp.dispatchEvent(new Event('input', {bubbles: true}));
                    inp.dispatchEvent(new Event('change', {bubbles: true}));
                    return true;
                }
            }
            return false;
        }""", [label, value])
    if not found:
        raise RuntimeError(f"Could not find input labelled '{label}'")


async def _select_combobox(page, aria_label: str, value: str):
    """Select an option from a custom Facebook Comet combobox.

    Facebook's signup form renders date/gender as div[role=combobox] widgets,
    not native <select>. Reliable method (proven on live FB):
    click the box to focus it, TYPE the value ("28", "May", "1995", "Female"),
    then press Enter – Comet accepts direct keyboard entry.

    The click-to-open-menu + click-option path is unreliable because the
    options live in stacked hidden Comet dialogs with virtualization, and the
    day menu sometimes does not open on click. Keyboard entry bypasses all of
    that.
    """
    # Day/month/year boxes carry aria-label; gender does not (text only).
    box = page.locator(f'div[role="combobox"][aria-label="{aria_label}"]').first
    if not await box.count():
        box = page.locator(
            f'div[role="combobox"]:has-text("{aria_label}")').first
    # Click to focus (a real click; JS focus also works but a real click
    # matches human behavior and reliably gives the box focus).
    opened = False
    for _ in range(3):
        try:
            await box.click(timeout=8000)
            opened = True
            break
        except Exception:
            continue
    if not opened:
        try:
            await box.evaluate("(el) => el.focus()")
        except Exception:
            pass
    await asyncio.sleep(0.4)
    # Clear any stale value, then type the new one and confirm with Enter.
    # Retry up to 3 times: the previous field's menu may still be closing or
    # the first Enter only closes the menu without committing.
    for attempt in range(3):
        try:
            await page.keyboard.press("Control+a")
        except Exception:
            pass
        await page.keyboard.type(str(value), delay=120)
        await asyncio.sleep(0.6)
        await page.keyboard.press("Enter")
        await asyncio.sleep(0.6)
        shown = ""
        try:
            shown = (await box.inner_text() or "").replace("\n", " ")
        except Exception:
            pass
        expected = str(value)
        if aria_label == "Select your gender":
            expected = "Female" if str(value).lower() == "female" else "Male"
        if expected in shown:
            await asyncio.sleep(0.4)
            return
        # Not committed – close any open menu and retry with a fresh click
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        try:
            await box.click(timeout=8000)
        except Exception:
            pass
        await asyncio.sleep(0.4)

    # ---- Fallback: focus via JS and retry keyboard entry (more reliable
    # than popup-clicking, which hits Comet's visibility/virtualization) ----
    month_names = ["", "January", "February", "March", "April", "May", "June",
                   "July", "August", "September", "October", "November", "December"]
    target = expected
    if aria_label == "Select month" and str(value).isdigit():
        target = month_names[int(value)]
    for _ in range(3):
        try:
            # Force focus onto the box, then type + Enter
            await box.evaluate("(el) => { el.focus(); el.click(); }")
        except Exception:
            pass
        await asyncio.sleep(0.4)
        try:
            await page.keyboard.press("Control+a")
        except Exception:
            pass
        await page.keyboard.type(target, delay=120)
        await asyncio.sleep(0.6)
        await page.keyboard.press("Enter")
        await asyncio.sleep(0.6)
        shown = ""
        try:
            shown = (await box.inner_text() or "").replace("\n", " ")
        except Exception:
            pass
        if expected in shown:
            await asyncio.sleep(0.4)
            return
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        await asyncio.sleep(0.3)


async def create_facebook_account():
    identity = generate_identity()
    email_api = TempEmail()
    email_address = email_api.create_inbox()

    print(f"\n[*] Creating Facebook account for {identity['full_name']} ({email_address})")

    # Start polling for the confirmation code immediately – Facebook may send
    # it while the form is still being filled. Run get_confirmation_code in a
    # thread (it uses blocking requests) and read the result at the
    # confirmemail step.
    code_future = asyncio.get_event_loop().run_in_executor(
        None, lambda: email_api.get_confirmation_code(timeout=600))
    inbox_dead = False

    # Launch Camoufox. humanize=False: its injected mouse movement conflicts
    # with Playwright's click pipeline (hangs mid-click / EPIPE crashes) and
    # the signup flow does not need it.
    print("[*] Launching Camoufox…")
    async with AsyncCamoufox(
        headless=False,
        humanize=False,
        geoip=True,
        os=["windows", "macos"],
        screen=Screen(min_width=1280, max_width=1440, min_height=800, max_height=900),
        locale="en-US",
        proxy=None,  # direct connection for now (or Tor later)
        args=["--disable-webrtc"],
    ) as browser:
        context = await browser.new_context(
            viewport={"width": 1280, "height": 800},
        )
        page = await context.new_page()

        try:
            # 1. Go to Facebook signup (desktop flow – mbasic/mobile signup
            #    was deprecated and no longer renders the form).
            await page.goto("https://www.facebook.com/reg/", wait_until="domcontentloaded")
            # Comet renders the form client-side; give it time to mount.
            await asyncio.sleep(5)
            # Diagnostic: confirm the form actually rendered
            try:
                title = await page.title()
                body = (await page.inner_text("body"))[:200].replace("\n", " | ")
                has_first = await page.evaluate(
                    "() => document.body.innerText.includes('First name')")
                print(f"[*] signup page: title={title!r} hasFirst={has_first}")
                print(f"[*] body: {body}")
            except Exception as _e:
                print(f"[*] diagnostic error: {_e}")

            # 2. Fill name (labels render as field text; inputs have no attrs)
            print("[*] filling form…")
            await _fill_by_label(page, "First name", identity["first_name"])
            print("[*] first name ok")
            await _fill_by_label(page, "Surname", identity["last_name"])
            print("[*] surname ok")

            # 3. Fill email
            await _fill_by_label(page, "Mobile number or email address", email_address)
            print("[*] email ok")

            # 4. Fill password
            password = f"ARC{random.randint(1000,9999)}!x"
            await _fill_by_label(page, "Password", password)
            print("[*] password ok")

            # 5. Birthday – custom comboboxes
            print("[*] selecting day…")
            await _select_combobox(page, 'Select day', identity["day"])
            print("[*] day ok")
            print("[*] selecting month…")
            await _select_combobox(page, 'Select month', identity["month"])
            print("[*] month ok")
            print("[*] selecting year…")
            await _select_combobox(page, 'Select year', identity["year"])
            print("[*] year ok")

            # 6. Gender – combobox
            print("[*] selecting gender…")
            await _select_combobox(page, 'Select your gender', identity["gender"])
            print("[*] gender ok")

            # 7. Pause 3s after filling so the user can eyeball the form
            #    (and any pre-submit challenge) before submitting. Keep it
            #    short: the mail.tm inbox dies ~4-5 min after creation, so the
            #    submit must happen as early as possible.
            print("[*] form filled – waiting 3s before submit…")
            await asyncio.sleep(3)

            # 7b. Inbox liveness check right before submit – if the mailbox is
            #     already dead, abort now (saves minutes) for a fresh inbox.
            if code_future.done() and code_future.result() == "INBOX_DEAD":
                print("[!] Inbox died before submit – aborting for fresh inbox")
                return "INBOX_DEAD"

            # 8. Click Submit (visible role=button with text "Submit").
            #    Proven: a JS .click() reaches the confirmemail step reliably;
            #    a real Playwright mouse click more often trips Facebook's
            #    bot heuristic ("An error occurred during your registration").
            submit = page.locator('div[role="button"]:has-text("Submit")').first
            await submit.evaluate("(el) => el.click()")
            print("[*] submit clicked – waiting for next page…")

            # 9. Wait until the page actually navigates away from /reg/ (the
            #    next step: email code, checkpoint, or home). Up to 20s; the
            #    generic rejection ("An error occurred") shows on /reg/ itself
            #    within seconds, and the inbox is on a clock.
            start_url = page.url
            navigated = False
            for _ in range(20):
                await asyncio.sleep(1)
                try:
                    cur = page.url
                    if cur != start_url and "reg" not in cur:
                        navigated = True
                        break
                    # Some flows reload /reg/ with an error; also break if the
                    # registration form is gone (page content changed).
                    body = (await page.inner_text("body"))[:400]
                    if "First name" not in body and "reg/" not in cur:
                        navigated = True
                        break
                except Exception:
                    break
            if not navigated:
                print("[!] no navigation detected after 20s – continuing with current page")
            print(f"[*] after submit: url={page.url}")
            try:
                print(f"[*] after submit title: {await page.title()}")
                body = (await page.inner_text("body"))[:300].replace("\n", " | ")
                print(f"[*] after submit body: {body}")
                # Fail fast on the generic bot-heuristic rejection – it shows
                # on /reg/ within seconds; don't burn the inbox waiting.
                if not navigated and "error occurred during your registration" in body.lower():
                    print("[!] FB rejected registration (bot heuristic) – next attempt")
                    return None
            except Exception as _e:
                print(f"[*] submit diagnostic error: {_e}")

            # Check for CAPTCHA
            if await detect_captcha(page):
                solved = await solve_captcha(page, "signup")
                if not solved:
                    print("[!] Signup failed due to CAPTCHA")
                    return None

            # 10. Email confirmation step – Facebook will ask for the code.
            #     The confirmemail.php page mounts slowly (Comet), so first
            #     wait for the body to actually render, then find the input.
            print("[*] looking for confirmation code input…")
            code_input = None
            body_text = ""
            for _ in range(20):
                try:
                    body_text = (await page.inner_text("body")) or ""
                except Exception:
                    body_text = ""
                code_input = await page.query_selector(
                    'input[name="code"], input[aria-label="Confirmation code"], '
                    'input[placeholder*="code" i], input[autocomplete="one-time-code"], '
                    'input[inputmode="numeric"]')
                if code_input:
                    break
                # Break early once the body has real content but no code input
                # (e.g. account created without email verification).
                if body_text.strip() and "confirmation" not in body_text.lower() \
                        and "code" not in body_text.lower() and "verify" not in body_text.lower():
                    break
                await asyncio.sleep(1)
            print(f"[*] confirmemail body: {body_text[:200]!r}")
            if not code_input:
                # The Comet confirmemail form may use the label-container
                # pattern (like signup). Find the input by its label container.
                try:
                    found_label = await page.evaluate(
                        """() => {
                            const all = document.querySelectorAll('div, label');
                            for (const c of all) {
                                const inp = Array.from(c.children).find(
                                    (el) => el.tagName === 'INPUT');
                                if (!inp) continue;
                                const t = (c.innerText || '').trim();
                                if (/confirmation code/i.test(t) && t.length < 60) {
                                    return true;
                                }
                            }
                            return false;
                        }""")
                    if found_label:
                        # Grab the first visible text/numeric input on the page
                        code_input = await page.query_selector(
                            'input[type="text"], input[type="number"], input:not([type="hidden"])')
                        print("[*] code input found via label container")
                except Exception:
                    code_input = None
            if not code_input:
                # Maybe the account was created without email confirmation.
                print("[*] no code input found – checking login state")
            else:
                print("[*] code input found – waiting for confirmation code…")
                # Wait on the background poll (already running since inbox
                # creation); up to ~5 more minutes.
                try:
                    code = await asyncio.wait_for(
                        asyncio.shield(code_future), timeout=300)
                except asyncio.TimeoutError:
                    code = None
                if code == "INBOX_DEAD":
                    print("[!] Inbox deleted – confirmemail page is live")
                    # The mailbox is gone, but the confirmemail page is live.
                    # Offer manual entry (the user may have the code from a
                    # mail.tm web UI session or another channel), else retry.
                    print(f"    Email was: {email_address}")
                    manual = _ask_code_gui(email_address, inbox_dead=True)
                    if re.fullmatch(r"\d{5,6}", manual or ""):
                        code = manual
                        print(f"[+] Manual code entered: {code}")
                    else:
                        return "INBOX_DEAD"
                if not code:
                    print("[!] No code received – email verification failed")
                    # Try to resend the code
                    resend_btn = page.locator('a:has-text("Resend"), button:has-text("Resend"), div[role="button"]:has-text("Resend")').first
                    if await resend_btn.count():
                        print("[*] clicking Resend…")
                        try:
                            await _click_retry(resend_btn)
                        except Exception:
                            await resend_btn.evaluate("(el) => el.click()")
                        await asyncio.sleep(3)
                        try:
                            code = await asyncio.wait_for(
                                asyncio.shield(code_future), timeout=120)
                        except asyncio.TimeoutError:
                            code = None
                        if code == "INBOX_DEAD":
                            print("[!] Inbox deleted – aborting attempt for fresh inbox")
                            return "INBOX_DEAD"
                if not code:
                    # Manual fallback – the auto-poll failed (mail.tm often
                    # deletes the inbox on receipt). Let the human fetch the
                    # code (e.g. via the mail.tm web UI) and type it in.
                    print("\n" + "="*60)
                    print("[!] AUTO CODE RETRIEVAL FAILED")
                    print(f"    Email: {email_address}")
                    print("    A dialog will ask for the code. Cancel to retry.")
                    print("="*60)
                    manual = _ask_code_gui(email_address, inbox_dead=False)
                    if re.fullmatch(r"\d{5,6}", manual or ""):
                        code = manual
                        print(f"[+] Manual code entered: {code}")
                    else:
                        print("[!] No code entered – aborting attempt")
                        return None
                print(f"[+] Confirmation code: {code}")
                try:
                    await code_input.fill(code)
                except Exception:
                    # Fallback: focus the found input and type the code
                    await code_input.click()
                    await page.keyboard.type(code)
                submit_code = page.locator('button[type="submit"], div[role="button"]:has-text("Submit"), div[role="button"]:has-text("Continue"), div[role="button"]:has-text("Confirm")').first
                try:
                    await _click_retry(submit_code)
                except Exception:
                    try:
                        await submit_code.evaluate("(el) => el.click()")
                    except Exception:
                        # Last resort – Enter submits the code form
                        await page.keyboard.press("Enter")
                print("[*] code submitted – waiting for next page…")
                await page.wait_for_load_state("domcontentloaded")
                # Wait for the code page to navigate away (up to 45s)
                for _ in range(45):
                    await asyncio.sleep(1)
                    try:
                        if "confirm" not in page.url and "checkpoint" not in page.url:
                            break
                    except Exception:
                        break
                # Check for CAPTCHA that may appear after code submission
                if await detect_captcha(page):
                    await solve_captcha(page, "code confirmation")
                print(f"[*] after code: url={page.url}")
                try:
                    print(f"[*] after code title: {await page.title()}")
                except Exception:
                    pass

            # 11. Dismiss any post‑signup dialogs (add profile pic, find friends)
            for _ in range(3):
                try:
                    skip_btn = await page.query_selector('a:has-text("Skip"), button:has-text("Skip"), a:has-text("Not Now"), button:has-text("Not Now")')
                    if skip_btn:
                        await _click_retry(skip_btn)
                        await asyncio.sleep(2)
                except:
                    pass

            # 12. Verify we are logged in. If the account was created but the
            #     code page is still up, wait a bit more for redirects.
            logged_in = await page.query_selector('a[href*="/logout"]')
            if not logged_in:
                for _ in range(20):
                    await asyncio.sleep(1)
                    logged_in = await page.query_selector('a[href*="/logout"]')
                    if logged_in:
                        break
            if logged_in:
                print("[+] Account created successfully!")
                # Save credentials
                credentials = load_credentials()
                fb_creds = credentials.get("facebook", {})
                account_name = f"fb_{identity['first_name'].lower()}_{identity['last_name'].lower()}"
                fb_creds[account_name] = {
                    "email": email_address,
                    "password": password,
                    "identity": identity
                }
                credentials["facebook"] = fb_creds
                with open(CREDENTIALS_FILE, "w") as f:
                    json.dump(credentials, f, indent=2)
                print(f"[+] Credentials saved as '{account_name}'")

                # Export browser session for immediate scraper use
                session_file = Path.home() / "arc_lantern" / "profiles" / f"{account_name}_session.json"
                await context.storage_state(path=str(session_file))
                print(f"[+] Session saved to {session_file}")

                return {"account_name": account_name, "email": email_address, "password": password}
            else:
                print("[!] Account creation may have failed – not logged in.")
                return None

        except Exception as e:
            print(f"[!] Error: {e}")
            await page.screenshot(path=str(TMP_DIR / "fb_create_error.png"))
            return None

def load_credentials():
    if CREDENTIALS_FILE.exists():
        with open(CREDENTIALS_FILE) as f:
            return json.load(f)
    return {}

# ===================== MAIN =====================
async def main():
    # Retry up to 5 times with a FRESH inbox + identity each attempt. mail.tm
    # intermittently deletes accounts before the code arrives; when that
    # happens (INBOX_DEAD) we fail fast and immediately try a new inbox.
    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        print(f"\n===== ATTEMPT {attempt}/{max_attempts} =====")
        result = await create_facebook_account()
        if isinstance(result, dict):
            print("\n[OK] Account ready for scraping!")
            print(f"   Account name: {result['account_name']}")
            print(f"   Email: {result['email']}")
            print("   You can now use this account in app.py:")
            print(f"   python app.py --platform facebook --account {result['account_name']} --mode login")
            return
        if attempt < max_attempts:
            # Short pause only (mail.tm rate-limits rapid account creation).
            print(f"\n[RETRY] waiting 10s before attempt {attempt + 1}…")
            await asyncio.sleep(10)
    print("\n[FAIL] Account creation failed after all attempts.")

if __name__ == "__main__":
    asyncio.run(main())
