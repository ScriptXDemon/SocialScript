#!/usr/bin/env python3
"""
ARC LANTERN – Social Media Collector (Educational)
Facebook & Instagram scraper using Playwright + Camoufox + PyAutoGUI.

Modes:
  login   – authenticate and save session
  warm    – human-like browsing to age the account
  scrape  – extract posts / profiles / hashtags

Run:
  python app.py --platform facebook --mode scrape --target <url> --account my_fb_account
"""

import asyncio, json, os, random, re, sys, time, hashlib, argparse
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any

# Playwright async API
from playwright.async_api import async_playwright, Browser, BrowserContext, Page

# Camoufox – anti-detection browser
from camoufox import AsyncCamoufox
from browserforge.fingerprints import Screen

# PyAutoGUI – CAPTCHA alert (needs a visible display; Xvfb in Docker).
# Imported lazily inside CaptchaHandler.handle: importing pyautogui at module
# load crashes the process if there is no usable display, so never do that.
_pyautogui_module = None
_pyautogui_tried = False


def _load_pyautogui():
    """Return the pyautogui module or None. Cached; never raises."""
    global _pyautogui_module, _pyautogui_tried
    if not _pyautogui_tried:
        _pyautogui_tried = True
        try:
            import pyautogui as _pg
            _pyautogui_module = _pg
        except Exception as _e:
            print(f"[!] pyautogui unavailable ({_e}); CAPTCHA alerts will be text-only")
            _pyautogui_module = None
    return _pyautogui_module

# =============================================================================
# Job status / progress hooks (consumed by the dashboard)
# =============================================================================
JOB = {"id": "cli", "status": "running", "phase": "starting", "log": []}


def _emit(event: str, message: str):
    print(message)
    if JOB.get("id") != "cli":
        try:
            from dashboard import emit_job_event
            emit_job_event(JOB["id"], event, message)
        except Exception:
            pass


def set_job(meta: dict):
    JOB.update(meta)


# =============================================================================
# Configuration
# =============================================================================
class Config:
    BASE_DIR           = Path(os.environ.get("ARC_LANTERN_HOME", Path.home() / "arc_lantern"))
    PROFILES_DIR       = BASE_DIR / "profiles"
    OUTPUT_DIR         = BASE_DIR / "output"
    SCREENSHOTS_DIR    = BASE_DIR / "screenshots"
    CREDENTIALS_FILE   = Path(os.environ.get("ARC_CREDENTIALS", BASE_DIR / "credentials.json"))
    DB_PATH            = BASE_DIR / "evidence.db"

    # Camoufox / browser settings
    HEADLESS           = os.environ.get("ARC_HEADLESS", "0") == "1"
    VIEWPORT           = {"width": 390, "height": 844}   # iPhone 14
    USER_AGENT         = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
                          "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1")

    # Timing (seconds) – randomised between min and max
    DELAY_ACTION       = (1.5, 4.0)
    DELAY_POST         = (3.0, 8.0)
    DELAY_SCROLL       = (1.0, 3.0)
    DELAY_TYPING_CHAR  = (0.05, 0.15)
    SESSION_WARM_MIN   = int(os.environ.get("ARC_WARM_MIN", "15"))

    # Limits
    MAX_POSTS_PER_SESSION = int(os.environ.get("ARC_MAX_POSTS", "30"))
    MAX_SCROLL_ATTEMPTS   = int(os.environ.get("ARC_MAX_SCROLLS", "60"))
    MAX_COMMENTS_PER_POST = 20

    # Proxy (leave empty for direct connection)
    PROXY              = os.environ.get("ARC_PROXY") or None

    # CAPTCHA solving (capsolver). Set CAPTCHA_API_KEY in .env to enable.
    CAPTCHA_PROVIDER   = os.environ.get("CAPTCHA_PROVIDER", "").strip().lower()
    CAPTCHA_API_KEY    = os.environ.get("CAPTCHA_API_KEY", "").strip()
    CAPTCHA_DAILY_BUDGET_USD = float(os.environ.get("CAPTCHA_DAILY_BUDGET_USD", "0") or 0)
    CAPTCHA_MAX_COST_USD     = float(os.environ.get("CAPTCHA_MAX_COST_USD", "0") or 0)

    # Facebook group/profile pagination links
    MAX_PAGE_PAGES     = 5
    MAX_GROUP_PAGES    = 5

    # Topic mode: discover accounts around a topic + scrape hashtag top posts
    TOPIC_ACCOUNTS        = int(os.environ.get("ARC_TOPIC_ACCOUNTS", "3"))
    TOPIC_ACCOUNT_POSTS   = int(os.environ.get("ARC_TOPIC_ACCOUNT_POSTS", "10"))
    TOPIC_HASHTAG_POSTS   = int(os.environ.get("ARC_TOPIC_HASHTAG_POSTS", "15"))


# =============================================================================
# Helpers
# =============================================================================
def setup_dirs():
    for d in [Config.BASE_DIR, Config.PROFILES_DIR, Config.OUTPUT_DIR,
              Config.SCREENSHOTS_DIR]:
        d.mkdir(parents=True, exist_ok=True)


def load_creds() -> dict:
    if Config.CREDENTIALS_FILE.exists():
        return json.loads(Config.CREDENTIALS_FILE.read_text())
    return {}


def save_creds(creds: dict):
    Config.CREDENTIALS_FILE.parent.mkdir(parents=True, exist_ok=True)
    Config.CREDENTIALS_FILE.write_text(json.dumps(creds, indent=2))


def rand_sleep(lo=1.0, hi=3.0):
    return random.uniform(lo, hi)


async def human_type(page: Page, selector: str, text: str):
    el = await page.query_selector(selector)
    if el:
        await el.click()
        for ch in text:
            await page.keyboard.type(ch, delay=random.randint(50, 150))
            await asyncio.sleep(random.uniform(0.01, 0.05))


async def human_scroll(page: Page, px: int = None):
    if px is None:
        px = random.randint(300, 800)
    await page.evaluate(f"window.scrollBy({{top: {px}, behavior: 'smooth'}})")
    await asyncio.sleep(rand_sleep(*Config.DELAY_SCROLL))


async def screenshot(page: Page, name: str):
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = Config.SCREENSHOTS_DIR / f"{name}_{ts}.png"
    await page.screenshot(path=str(path))
    return path


def parse_count(text: str) -> int:
    """Convert strings like '1,234 likes' or '2.5K' to int."""
    t = text.replace(",", "").strip().lower()
    if 'k' in t:
        m = re.search(r'([\d.]+)\s*k', t)
        if m: return int(float(m.group(1)) * 1000)
    elif 'm' in t:
        m = re.search(r'([\d.]+)\s*m', t)
        if m: return int(float(m.group(1)) * 1_000_000)
    else:
        m = re.search(r'(\d+)', t)
        if m: return int(m.group(1))
    return 0


def hash_content(post_data: dict) -> str:
    raw = f"{post_data.get('platform','')}:{post_data.get('post_id','')}:{post_data.get('content','')[:200]}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# =============================================================================
# CAPTCHA Handler
# =============================================================================
class CaptchaHandler:
    INDICATORS = [
        "captcha", "verify", "confirm", "checkpoint", "challenge",
        "security check", "not a robot", "prove your", "unusual activity",
        "upload a photo", "identity confirmation"
    ]

    @staticmethod
    async def is_present(page: Page) -> bool:
        try:
            # URL-based detection catches checkpoints before the body renders
            # (two_step_verification / checkpoint pages mount slowly).
            url = page.url.lower()
            if any(k in url for k in ("two_step", "checkpoint", "challenge",
                                      "captcha", "recover", "login_approvals")):
                return True
            title = (await page.title()).lower()
            body = (await page.inner_text("body")).lower()[:2000]
            if any(ind in title for ind in CaptchaHandler.INDICATORS): return True
            if sum(1 for ind in CaptchaHandler.INDICATORS if ind in body) >= 2: return True
            selectors = [
                'iframe[src*="captcha"]', 'iframe[src*="recaptcha"]',
                'iframe[src*="hcaptcha"]', 'div[class*="captcha"]',
                '#checkpointSubmitButton', 'input[name="captcha_response"]'
            ]
            for sel in selectors:
                if await page.query_selector(sel): return True
        except Exception:
            pass
        return False

    @staticmethod
    async def handle(page: Page, account: str):
        _emit("captcha", f"CAPTCHA detected for {account}")
        try:
            path = await screenshot(page, f"captcha_{account}")
            _emit("log", f"Screenshot saved to {path}")
        except Exception:
            pass

        # Try automated solving once (capsolver) if configured and in budget.
        # This is best-effort: if it fails or is slow, we immediately fall
        # through to a long manual window so the user can solve it via VNC.
        if Config.CAPTCHA_PROVIDER in ("capsolver", "cap-solver") and Config.CAPTCHA_API_KEY:
            if Config.CAPTCHA_MAX_COST_USD and Config.CAPTCHA_DAILY_BUDGET_USD > 0:
                _emit("log", "Attempting automatic CAPTCHA solve via capsolver (best-effort)...")
                try:
                    solved = await asyncio.wait_for(
                        CaptchaHandler._solve_capsolver(page), timeout=40)
                    if solved:
                        _emit("log", "CAPTCHA solved automatically")
                        await asyncio.sleep(2)
                        return True
                except asyncio.TimeoutError:
                    _emit("log", "Automatic solve timed out – solve manually in VNC")
                except Exception as e:
                    _emit("log", f"Automatic solve error: {e}")
                _emit("log", "Automatic solve failed – solve manually in VNC")

        _emit("log", "Waiting for CAPTCHA to be solved manually (timeout 300s)…")
        _emit("captcha", "Solve the CAPTCHA in the VNC browser window now")
        start = time.time()
        while time.time() - start < 300:
            await asyncio.sleep(5)
            if not await CaptchaHandler.is_present(page):
                _emit("log", "CAPTCHA appears solved!")
                await asyncio.sleep(2)
                return True
        _emit("log", "Timeout – CAPTCHA not solved")
        return False

    @staticmethod
    async def _solve_capsolver(page: Page) -> bool:
        """Solve a visible reCAPTCHA (v2 or Enterprise) using capsolver.

        Finds the recaptcha iframe, reads its sitekey, detects whether it is
        Enterprise or classic v2, asks capsolver for a token, injects it into
        the widget's textarea, and clicks the widget so Facebook's own JS
        validates and advances the checkpoint.
        """
        import urllib.request
        sitekey = ""
        frame = None
        is_enterprise = False
        for fr in await page.frames:
            try:
                if "recaptcha" in fr.url or "gstatic" in fr.url:
                    html = await fr.content()
                    m = re.search(r'k["\']?\s*[:=]\s*["\']([^"\']+)', html)
                    if m:
                        sitekey = m.group(1)
                        frame = fr
                        # Enterprise loads via recaptcha__en.js / api.js?render
                        # or the anchor has data-enterprise attribute.
                        if "enterprise" in html.lower() or "recaptcha__en" in html.lower() \
                                or 'data-enterprise' in html.lower() or "anched" in html:
                            is_enterprise = True
                        break
            except Exception:
                continue
        if not sitekey or frame is None:
            return False

        task_type = "ReCaptchaV2EnterpriseTaskProxyLess" if is_enterprise else "ReCaptchaV2TaskProxyLess"
        payload = {
            "clientKey": Config.CAPTCHA_API_KEY,
            "task": {
                "type": task_type,
                "websiteURL": page.url,
                "websiteKey": sitekey,
            },
        }
        try:
            req = urllib.request.Request(
                "https://api.capsolver.com/createTask",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode())
            task_id = data.get("taskId")
            if not task_id:
                return False

            # Poll until solved (capsolver charges only on success).
            deadline = time.time() + 120
            while time.time() < deadline:
                await asyncio.sleep(3)
                poll = urllib.request.Request(
                    "https://api.capsolver.com/getTaskResult",
                    data=json.dumps({"clientKey": Config.CAPTCHA_API_KEY,
                                     "taskId": task_id}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(poll, timeout=30) as resp:
                    res = json.loads(resp.read().decode())
                if res.get("status") == "ready":
                    token = (res.get("solution") or {}).get("gRecaptchaResponse")
                    if token:
                        # Inject the token into the visible widget's response
                        # textarea, then click the checkbox so Facebook's JS
                        # validates and advances the checkpoint.
                        try:
                            await frame.evaluate(
                                """(t) => {
                                    const ta = document.querySelector('textarea#g-recaptcha-response') ||
                                               document.querySelector('textarea[name="g-recaptcha-response"]');
                                    if (ta) {
                                        ta.value = t;
                                        ta.dispatchEvent(new Event('input', {bubbles: true}));
                                        ta.dispatchEvent(new Event('change', {bubbles: true}));
                                    }
                                    // Click the reCAPTCHA checkbox if present
                                    const cb = document.querySelector('.recaptcha-checkbox-border') ||
                                               document.querySelector('#recaptcha-anchor');
                                    if (cb) cb.click();
                                }""", token)
                        except Exception:
                            pass
                        await asyncio.sleep(2)
                        return True
                    return False
                if res.get("errorId"):
                    return False
        except Exception as e:
            _emit("log", f"capsolver error: {e}")
            return False
        return False


# =============================================================================
# Data Structures
# =============================================================================
class Post:
    def __init__(self):
        self.platform = ""
        self.post_id = ""
        self.url = ""
        self.account = ""          # logged-in account used for the scrape
        self.source_url = ""       # profile/page/group/hashtag URL this post came from
        self.source_type = ""      # profile | group | hashtag | feed
        self.source_name = ""      # human-readable source (username, group name, tag)
        self.author = ""
        self.author_id = ""
        self.content = ""
        self.timestamp = ""
        self.likes = 0
        self.comments_count = 0
        self.shares = 0
        self.media = []
        self.hashtags = []
        self.mentions = []
        self.links = []
        self.location = ""
        self.comments = []
        self.comments_text = []    # list of {"author": ..., "text": ...}
        self.comments_shot_path = ""  # screenshot of the comment section
        self.videos = []           # reel / short video / watch links
        self.capture_hash = ""
        self.screenshot_path = ""
        self.captured_at = datetime.now(timezone.utc).isoformat()

    def to_dict(self):
        return {k: v for k, v in self.__dict__.items()}


class Profile:
    def __init__(self):
        self.platform = ""
        self.username = ""
        self.user_id = ""
        self.full_name = ""
        self.bio = ""
        self.pic = ""
        self.followers = 0
        self.following = 0
        self.posts_count = 0
        self.verified = False
        self.private = False
        self.external_url = ""
        self.captured_at = datetime.now(timezone.utc).isoformat()

    def to_dict(self):
        return self.__dict__


# =============================================================================
# Facebook Scraper
# =============================================================================
class FacebookScraper:
    def __init__(self, context: BrowserContext, page: Page, account: str):
        self.context = context
        self.page = page
        self.account = account
        self.logged_in = False

    async def login(self, email: str, password: str) -> bool:
        _emit("log", f"Facebook login: {self.account}")
        # Use the full www login page – mbasic login POSTs get rejected with
        # "Your request couldn't be processed" and bounced to www.facebook.com.
        await self.page.goto("https://www.facebook.com/login", wait_until="domcontentloaded")
        await asyncio.sleep(rand_sleep(2, 4))
        if await self._is_logged_in():
            _emit("log", "Already logged in")
            self.logged_in = True
            return True
        await self.page.wait_for_selector('input[name="email"]', timeout=15000)
        await human_type(self.page, 'input[name="email"]', email)
        await asyncio.sleep(rand_sleep(0.5, 1.5))
        await human_type(self.page, 'input[name="pass"]', password)
        await asyncio.sleep(rand_sleep(0.5, 1.0))
        await self._submit_login()
        await self._wait_after_login_submit()
        # The checkpoint/2FA page can take several seconds to mount after the
        # login POST resolves. Poll for it so we don't miss it (and so the
        # user has time to see it in the VNC view).
        for _ in range(8):
            if await CaptchaHandler.is_present(self.page):
                break
            await asyncio.sleep(1.5)
        if await CaptchaHandler.is_present(self.page):
            if not await CaptchaHandler.handle(self.page, self.account):
                return False
            # The CAPTCHA is usually a checkpoint (e.g. "I'm not a robot" on
            # two_step_verification). After solving, Facebook's own JS
            # auto-advances; wait for the checkpoint to resolve instead of
            # re-submitting the (no-longer-present) login form.
            await self._wait_checkpoint_resolve()
            # If the account has 2FA, a code page appears next. We cannot
            # auto-solve the code, so surface it for manual entry.
            if not await self._is_logged_in():
                code_ok = await self._handle_2fa_code()
                if not code_ok:
                    _emit("log", "2FA code entry failed/aborted")
                    return False
            await self._submit_login()
            await self._wait_after_login_submit()
        if await self._is_logged_in():
            self.logged_in = True
            _emit("log", "Facebook login success")
            return True
        # Diagnostic dump so a failed login shows exactly what Facebook returned
        try:
            url = self.page.url
            title = await self.page.title()
            body = (await self.page.inner_text("body"))[:400]
            _emit("log", f"Login failed – url={url} title={title!r}")
            _emit("log", f"Login failed – body: {body!r}")
            try:
                shot = await screenshot(self.page, "login_failed")
                _emit("log", f"Screenshot: {shot}")
            except Exception:
                pass
        except Exception as e:
            _emit("log", f"Login failed – diagnostic error: {e}")
        _emit("log", "Login failed")
        return False

    async def _submit_login(self):
        """Click the visible login submit, falling back to form submit or Enter.

        On www.facebook.com the login button is #loginbutton inside
        form#login_form. mbasic renders multiple hidden input[type=submit]
        elements before the real button, so a bare locator can resolve to a
        hidden one and Playwright waits for visibility until timeout. Always
        prefer clicking the visible button; f.submit() skips Facebook's JS
        submit handling and hidden CSRF fields, which triggers
        "Your request couldn't be processed".
        """
        # 1) Visible button on www (the common case)
        for sel in [
            '#login_form button[type="submit"]',
            '#loginbutton',
            '#login_form input[type="submit"]',
            'form[action*="login"] button[type="submit"]',
            'button[name="login"]',
        ]:
            try:
                loc = self.page.locator(sel).first
                if await loc.is_visible(timeout=3000):
                    await loc.click(timeout=5000)
                    _emit("log", f"[login] clicked submit via {sel}")
                    return
            except Exception:
                continue

        # 2) Scoped to the login form: first visible submit inside it
        try:
            form = await self.page.query_selector('#login_form, form[action*="login"]')
            if form:
                btn = await form.query_selector(
                    'button[type="submit"], input[type="submit"], button[name="login"]')
                if btn:
                    await btn.click(timeout=5000)
                    _emit("log", "[login] clicked scoped submit")
                    return
        except Exception:
            pass

        # 3) Last resort – keyboard Enter in the password field triggers the
        #    form's native submit handler like a real user pressing Enter.
        _emit("log", "[login] using Enter key fallback")
        await self.page.keyboard.press("Enter")

    async def _wait_after_login_submit(self):
        """Wait for the login POST to resolve: form gone or navigated away.

        networkidle can hang on Facebook's persistent polling; instead watch
        for the concrete signals of a successful login (the login form
        disappearing, or navigation off /login). Returns once the page has
        settled, at most ~20s.
        """
        start = time.time()
        while time.time() - start < 20:
            await asyncio.sleep(1.0)
            try:
                url = self.page.url
                has_email = await self.page.query_selector('#login_form input[name="email"]')
                if not has_email and "login" not in url.lower():
                    break
                if not has_email:
                    break
            except Exception:
                break
        # Small settle delay for Facebook to render the post-login page.
        await asyncio.sleep(rand_sleep(2, 4))

    async def _wait_checkpoint_resolve(self):
        """After a CAPTCHA/checkpoint is solved, wait for Facebook's own JS
        to validate the token and advance (or land on the 2FA code page).
        Up to ~45s; best-effort."""
        start = time.time()
        while time.time() - start < 45:
            await asyncio.sleep(2)
            try:
                # Checkpoint gone = resolved (login page, home, or 2FA code).
                if not await CaptchaHandler.is_present(self.page):
                    return
                # A 2FA code input appearing means we advanced past the captcha.
                if await self.page.query_selector('input[name="code"], input[autocomplete="one-time-code"], input[inputmode="numeric"]'):
                    return
            except Exception:
                return

    async def _handle_2fa_code(self) -> bool:
        """If a 2FA code page appears, surface it for manual entry and wait.

        We cannot auto-solve an SMS/authenticator code. The code is emitted
        as a captcha-style event; the user submits it through the dashboard
        (POST /api/jobs/<id>/2fa), which writes a file the scraper polls.
        Timeout ~240s."""
        # Wait for the code input to actually appear (up to ~30s).
        code_input = None
        for _ in range(15):
            code_input = await self.page.query_selector(
                'input[name="code"], input[autocomplete="one-time-code"], input[inputmode="numeric"], input[type="tel"]')
            if code_input:
                break
            await asyncio.sleep(2)
        if not code_input:
            return True  # no 2FA page – nothing to do

        # Code file: dashboard writes <BASE_DIR>/2fa_<account>.txt
        code_file = Config.BASE_DIR / f"2fa_{self.account}.txt"
        try:
            if code_file.exists():
                code_file.unlink()
        except Exception:
            pass
        _emit("captcha", "2FA code required – submit the 6-digit code from SMS/authenticator via the dashboard")
        _emit("log", f"2FA code required for {self.account}. Submit the code through the dashboard (POST /api/jobs/<id>/2fa) or write it to {code_file.name}")
        start = time.time()
        while time.time() - start < 240:
            await asyncio.sleep(3)
            code = ""
            try:
                if code_file.exists():
                    code = code_file.read_text().strip()
            except Exception:
                pass
            if len(code) >= 5:
                try:
                    await code_input.fill(code[:6])
                except Exception:
                    try:
                        await code_input.click()
                        await self.page.keyboard.type(code[:6])
                    except Exception:
                        return False
                await asyncio.sleep(1)
                # Submit the code form (Continue button or Enter).
                try:
                    btn = await self.page.query_selector(
                        'button[type="submit"], div[role="button"]:has-text("Continue"), div[role="button"]:has-text("Log In"), input[type="submit"]')
                    if btn:
                        await btn.click(timeout=4000)
                except Exception:
                    await self.page.keyboard.press("Enter")
                _emit("log", "2FA code submitted – continuing…")
                try:
                    code_file.unlink()
                except Exception:
                    pass
                return True
        _emit("log", "2FA code entry timed out")
        return False

    async def _is_logged_in(self) -> bool:
        if await self.page.query_selector('input[name="email"]'):
            return False
        for sel in ['a[href*="/logout"]', 'form[action*="/logout"]', '#mbasic-composer-form',
                    '[data-testid="left_nav_item_Home"]', 'a[aria-label="Home"]',
                    'div[role="navigation"] a[href*="home.php"]']:
            if await self.page.query_selector(sel):
                return True
        return False

    async def scrape_page(self, url: str, max_posts: int = None) -> List[Post]:
        """Scrape a Facebook page's posts via the www (Comet) UI.

        mbasic has been deprecated by Facebook – all mbasic/m URLs redirect
        to the full www page. Posts render progressively as you scroll inside
        div[data-ad-comet-preview] containers.
        """
        if max_posts is None: max_posts = Config.MAX_POSTS_PER_SESSION
        _emit("log", f"Scraping Facebook page: {url}")

        # Normalize to a www.facebook.com page URL
        m = re.search(r"(?:facebook\.com|fb\.com)/([^/?#]+)", url)
        if m:
            url = f"https://www.facebook.com/{m.group(1)}"
        elif "facebook.com" not in url:
            url = f"https://www.facebook.com/{url.lstrip('/')}"

        source = self._classify_source(url)
        posts: List[Post] = []
        seen = set()
        await self.page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(rand_sleep(3, 5))
        # After any redirects, use the resolved URL for timeline navigation and
        # source tagging (the input /p/ URL may resolve to the real page URL).
        resolved_url = self.page.url.split("?")[0].rstrip("/") or url

        # For profile/page URLs, force the posts timeline view. Facebook's
        # profile landing page shows the overview; the post feed only renders
        # on the "Posts" tab. Click it if present, else append ?sk=timeline.
        if source["type"] == "profile":
            try:
                clicked = await self.page.evaluate("""() => {
                    // Find the Posts tab: it can be a div[role=tab], a link, or
                    // a span inside one. Click the outermost clickable target.
                    const isPost = (el) => (el.innerText || '').trim().toLowerCase() === 'posts';
                    // 1) direct tab elements
                    const direct = document.querySelectorAll(
                        'div[role="tab"], a[role="tab"], li[role="tab"], a[href*="sk=timeline"]');
                    for (const t of direct) {
                        if (isPost(t)) { t.click(); return true; }
                    }
                    // 2) any element with text "Posts" that has a clickable
                    //    tab/link ancestor
                    const all = document.querySelectorAll('span, div, a');
                    for (const el of all) {
                        if (!isPost(el) || el.children.length === 0) continue;
                        let cur = el;
                        for (let i = 0; i < 6 && cur; i++) {
                            if (cur.getAttribute && (cur.getAttribute('role') === 'tab' ||
                                cur.tagName === 'A' || cur.getAttribute('role') === 'button')) {
                                cur.click();
                                return true;
                            }
                            cur = cur.parentElement;
                        }
                    }
                    // 3) plain link/div whose exact text is Posts
                    for (const el of document.querySelectorAll('a, div[role="tab"], span')) {
                        if (isPost(el)) { el.click(); return true; }
                    }
                    return false;
                }""")
                if clicked:
                    _emit("log", "Clicked the Posts tab")
                    await asyncio.sleep(rand_sleep(2, 4))
                elif "?sk=timeline" not in self.page.url:
                    _emit("log", "Posts tab not found – navigating to ?sk=timeline")
                    await self.page.goto(resolved_url + "?sk=timeline",
                                         wait_until="domcontentloaded")
                    await asyncio.sleep(rand_sleep(3, 5))
            except Exception as e:
                _emit("log", f"  posts-tab navigation error: {e}")

        # Capture the profile/page header (name, followers, intro) and save it.
        if source["type"] == "profile":
            try:
                prof = Profile()
                prof.platform = "facebook"
                prof.username = source["name"]
                try:
                    prof.full_name = (await self.page.inner_text("title")).replace(" | Facebook", "").strip()
                except Exception:
                    pass
                header = await self.page.evaluate("""() => {
                    const out = {followers: 0, following: 0, bio: ''};
                    document.querySelectorAll('a[href*="/followers"], a[href*="/following"]').forEach(a => {
                        const t = (a.innerText || '').trim();
                        const m = t.match(/([\\d,.]+[KM]?)\\s*(followers|following)/i);
                        if (m) { if (m[2].toLowerCase() === 'followers') out.followers = m[1]; else out.following = m[1]; }
                    });
                    const main = document.querySelector('[role="main"]');
                    if (main) {
                        const t = (main.innerText || '');
                        const idx = t.indexOf('Intro');
                        if (idx >= 0) out.bio = t.slice(idx + 5, idx + 300).trim();
                    }
                    return out;
                }""")
                prof.followers = parse_count(str(header.get("followers") or 0))
                prof.following = parse_count(str(header.get("following") or 0))
                prof.bio = (header.get("bio") or "")[:500]
                conn = init_db()
                save_profile_to_db(conn, prof)
                conn.close()
                _emit("log", f"Profile header: {prof.full_name} · {prof.followers} followers · {prof.bio[:60]}")
            except Exception as e:
                _emit("log", f"  profile header error: {e}")

        # Scroll in steps so the Comet feed loads more posts; wait after each
        # scroll so lazy-loaded post content (spans) has time to render.
        no_new_streak = 0
        scroll_steps = 0
        caught_up = False
        while len(posts) < max_posts and no_new_streak < 6 and scroll_steps < Config.MAX_SCROLL_ATTEMPTS * 2:
            new = await self._extract_posts(seen)
            if new:
                # _extract_posts already deduped against `seen` and returned
                # only genuinely-new posts, so just extend the list.
                posts.extend(new)
                no_new_streak = 0
                _emit("progress", f"collected {len(posts)}/{max_posts} posts")
            else:
                no_new_streak += 1
            if len(posts) >= max_posts:
                break
            scroll_steps += 1
            # Facebook Comet renders the feed inside a scrollable container
            # (div[role="feed"]), so scroll that if present, else the window.
            caught_up = await self.page.evaluate("""() => {
                const body = document.body.innerText || '';
                // Facebook's "You're all caught up" end-of-feed marker
                return /all caught up|that.s all for now|no more posts|end of results/i.test(body);
            }""")
            if caught_up and no_new_streak >= 2:
                caught_up = True
                break
            # Scroll the feed (or window fallback) to lazy-load more.
            await self.page.evaluate("""() => {
                const feed = document.querySelector('div[role="feed"]');
                const sc = feed || document.scrollingElement || document.documentElement;
                sc.scrollBy(0, 1600);
            }""")
            # Let the newly-scrolled-in posts render before reading them
            await asyncio.sleep(rand_sleep(1.2, 2.2))
        if not posts:
            _emit("log", "No posts found on page feed")
            # Second chance for profile pages: retry via the ?sk=timeline URL,
            # which forces the posts-only view. Some profiles don't render the
            # feed on the landing tab even after clicking "Posts".
            if source["type"] == "profile" and "?sk=timeline" not in self.page.url:
                _emit("log", "Retrying via ?sk=timeline…")
                try:
                    await self.page.goto(resolved_url + "?sk=timeline",
                                         wait_until="domcontentloaded")
                    await asyncio.sleep(rand_sleep(3, 5))
                    no_new_streak = 0
                    scroll_steps = 0
                    while len(posts) < max_posts and no_new_streak < 6 \
                            and scroll_steps < Config.MAX_SCROLL_ATTEMPTS * 2:
                        new = await self._extract_posts(seen)
                        if new:
                            posts.extend(new)
                            no_new_streak = 0
                            _emit("progress", f"collected {len(posts)}/{max_posts} posts")
                        else:
                            no_new_streak += 1
                        if len(posts) >= max_posts:
                            break
                        scroll_steps += 1
                        await self.page.evaluate("""() => {
                            const feed = document.querySelector('div[role="feed"]');
                            const sc = feed || document.scrollingElement || document.documentElement;
                            sc.scrollBy(0, 1600);
                        }""")
                        await asyncio.sleep(rand_sleep(1.2, 2.2))
                except Exception as e:
                    _emit("log", f"  timeline retry error: {e}")
        elif caught_up:
            _emit("log", f"Feed scrolled to end ({len(posts)} posts)")
        # Re-classify from the resolved URL: the /p/ page URL may have
        # redirected to the real profile, so source metadata should match what
        # we actually scraped.
        resolved_source = self._classify_source(resolved_url)
        for p in posts:
            self._tag_source(p, resolved_url, resolved_source)
            p.capture_hash = hash_content(p.to_dict())
            p.captured_at = datetime.now(timezone.utc).isoformat()
        # Comment pass: visit each post permalink and capture comments (after
        # extraction so navigation doesn't destroy live handles).
        if posts:
            _emit("log", f"Capturing comments for {len(posts)} posts…")
            await self._capture_all_comments(posts)
        # Photo pass: for profile/page URLs, also grab the Photos tab so the
        # profile's media grid is captured (image posts without captions).
        if resolved_source["type"] == "profile":
            try:
                photos = await self._scrape_profile_photos(resolved_url, max_posts)
                existing = {p.post_id for p in posts}
                added = 0
                for ph in photos:
                    if ph.post_id in existing:
                        continue
                    existing.add(ph.post_id)
                    self._tag_source(ph, resolved_url, resolved_source)
                    ph.capture_hash = hash_content(ph.to_dict())
                    ph.captured_at = datetime.now(timezone.utc).isoformat()
                    posts.append(ph)
                    added += 1
                if added:
                    _emit("log", f"Photo pass: +{added} photos from Photos tab")
            except Exception as e:
                _emit("log", f"  photo pass error: {e}")
        return posts

    async def _scrape_profile_photos(self, url: str, max_posts: int) -> List[Post]:
        """Visit the profile's Photos tab and capture photo posts.

        The photos grid is a virtualized collection of <a> thumbnails; each
        links to a photo page with the full image + caption. We collect the
        visible grid + a few scrolls, then open up to ~30 photos for detail.
        """
        photos_url = url.rstrip("/") + "/photos"
        _emit("log", f"Scraping photos: {photos_url}")
        out: List[Post] = []
        seen = set()
        try:
            await self.page.goto(photos_url, wait_until="domcontentloaded")
            await asyncio.sleep(rand_sleep(3, 5))
            # Scroll to load the grid.
            for _ in range(8):
                await self.page.evaluate("""() => {
                    const sc = document.querySelector('div[role="feed"]') ||
                               document.scrollingElement || document.documentElement;
                    sc.scrollBy(0, 1500);
                }""")
                await asyncio.sleep(rand_sleep(1.0, 1.8))
            # Collect photo thumbnails (specific photo links with an id,
            # NOT the /photos tab or /drpalkar/photos nav links).
            thumbs = await self.page.evaluate("""() => {
                const out = [];
                const seen = new Set();
                document.querySelectorAll('a[href*="/photo"]').forEach(a => {
                    const h = (a.href || '').split('?')[0];
                    const full = a.href || '';
                    const img = a.querySelector('img');
                    const src = img ? (img.src || '') : '';
                    if (!h || seen.has(h)) return;
                    // Only specific photos: /photo/ or /photo.php or fbid=
                    if (!/\\/photo\\/?\\?|fbid=|\\/photo\\/\\d/.test(full)) return;
                    seen.add(h);
                    out.push({href: full, img: src, alt: img ? (img.alt || '') : ''});
                });
                return out;
            }""")
            _emit("log", f"  found {len(thumbs)} photo thumbnails")
            for t in thumbs[:max_posts]:
                try:
                    # Photo grid links are /photo/?fbid=XXX – normalize.
                    m = re.search(r'fbid=(\d+)', t["href"])
                    pid = m.group(1) if m else re.sub(r"[^a-zA-Z0-9]", "", t["href"])[-24:]
                    if pid in seen:
                        continue
                    # Skip the Photos tab itself (href ends in /photos).
                    if t["href"].rstrip("/").endswith("/photos"):
                        continue
                    seen.add(pid)
                    p = Post()
                    p.platform = "facebook"
                    p.post_id = pid
                    p.url = f"https://www.facebook.com/photo.php?fbid={pid}" if m else t["href"]
                    p.media = [t["img"]] if t["img"] else []
                    p.content = t["alt"]
                    p.timestamp = ""
                    out.append(p)
                except Exception:
                    continue
        except Exception as e:
            _emit("log", f"  photos tab error: {e}")
        return out

    async def scrape_group(self, url: str, max_posts: int = None) -> List[Post]:
        if max_posts is None: max_posts = Config.MAX_POSTS_PER_SESSION
        _emit("log", f"Scraping Facebook group: {url}")
        posts: List[Post] = []
        seen = set()
        attempts = 0
        pages_seen = 0
        current = url
        while len(posts) < max_posts and pages_seen < Config.MAX_GROUP_PAGES:
            await self.page.goto(current, wait_until="domcontentloaded")
            await asyncio.sleep(rand_sleep(3, 5))
            new = await self._extract_posts(seen)
            if new:
                posts.extend(new)
                for p in new: seen.add(p.post_id)
                _emit("progress", f"collected {len(posts)}/{max_posts} posts")
            else:
                attempts += 1
                if attempts >= 3:
                    break
            more = await self.page.query_selector('a[href*="more_stories"], a[accesskey="m"]')
            if more:
                href = await more.get_attribute("href")
                if href and not href.startswith("http"):
                    href = "https://mbasic.facebook.com" + href
                current = href
                pages_seen += 1
                await asyncio.sleep(rand_sleep(*Config.DELAY_POST))
            else:
                break
        for p in posts:
            self._tag_source(p, url, {"type": "group", "name": url.rstrip("/").split("/")[-1], "url": url})
            p.capture_hash = hash_content(p.to_dict())
            p.captured_at = datetime.now(timezone.utc).isoformat()
        return posts

    async def scrape_hashtag(self, tag: str, max_posts: int = None) -> List[Post]:
        """Scrape Facebook top posts for #hashtag.

        The www hashtag page (facebook.com/hashtag/<tag>) renders a mixed
        feed of public posts tagged with #<tag>.
        """
        if max_posts is None: max_posts = Config.MAX_POSTS_PER_SESSION
        tag = tag.lstrip("#")
        url = f"https://www.facebook.com/hashtag/{tag}"
        _emit("log", f"Scraping Facebook hashtag #{tag}")
        posts: List[Post] = []
        seen = set()
        await self.page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(rand_sleep(3, 5))
        no_new_streak = 0
        scroll_steps = 0
        caught_up = False
        while len(posts) < max_posts and no_new_streak < 6 and scroll_steps < Config.MAX_SCROLL_ATTEMPTS * 2:
            new = await self._extract_posts(seen)
            if new:
                posts.extend(new)
                for p in new: seen.add(p.post_id)
                no_new_streak = 0
                _emit("progress", f"collected {len(posts)}/{max_posts} posts")
            else:
                no_new_streak += 1
            if len(posts) >= max_posts:
                break
            scroll_steps += 1
            # Scroll the feed container (or window fallback) to lazy-load more.
            caught_up = await self.page.evaluate("""() => {
                const body = document.body.innerText || '';
                return /all caught up|that.s all for now|no more posts|end of results/i.test(body);
            }""")
            if caught_up and no_new_streak >= 2:
                caught_up = True
                break
            await self.page.evaluate("""() => {
                const feed = document.querySelector('div[role="feed"]');
                const sc = feed || document.scrollingElement || document.documentElement;
                sc.scrollBy(0, 1600);
            }""")
            await asyncio.sleep(rand_sleep(1.2, 2.2))
        if not posts:
            _emit("log", "No posts found for hashtag")
        elif caught_up:
            _emit("log", f"Hashtag feed scrolled to end ({len(posts)} posts)")
        for p in posts:
            self._tag_source(p, url, {"type": "hashtag", "name": tag, "url": url})
            p.capture_hash = hash_content(p.to_dict())
            p.captured_at = datetime.now(timezone.utc).isoformat()
        return posts

    def _classify_source(self, url: str) -> dict:
        """Classify a www.facebook.com URL into a source descriptor."""
        clean = url.split("?")[0].rstrip("/")
        if "groups/" in clean:
            name = clean.split("groups/")[-1]
            return {"type": "group", "name": name, "url": clean}
        if "hashtag/" in clean:
            name = clean.split("hashtag/")[-1]
            return {"type": "hashtag", "name": name, "url": clean}
        # /p/<PageName>-<id>/ is the modern page URL format – extract the
        # page name, not the "p" prefix.
        m = re.search(r"facebook\.com/p/([^/?#]+)", clean)
        if m:
            name = m.group(1).rstrip("/")
            # Strip trailing numeric page id for a cleaner source name.
            name = re.sub(r"-\d+$", "", name)
            return {"type": "profile", "name": name or "page", "url": clean}
        m = re.search(r"facebook\.com/([^/?#]+)", clean)
        if m:
            return {"type": "profile", "name": m.group(1), "url": clean}
        return {"type": "profile", "name": clean.rstrip("/").split("/")[-1], "url": clean}

    def _tag_source(self, p: Post, url: str, source: dict):
        """Attach source metadata (source_url/type/name + account) to a post."""
        p.source_url = source.get("url", url)
        p.source_type = source.get("type", "profile")
        p.source_name = source.get("name", "")
        p.account = self.account

    async def scrape_topic(self, topic: str, max_posts: int = None) -> List[Post]:
        """Topic mode: discover accounts around a topic, then scrape their
        top posts plus the hashtag's top posts.

        Account discovery: Facebook Search surfaces page/profile results for a
        query; we collect the distinct page URLs (excluding groups/reels/events
        and the personal results) and scrape the top few.
        """
        if max_posts is None: max_posts = Config.MAX_POSTS_PER_SESSION
        topic = topic.strip()
        _emit("log", f"=== TOPIC MODE: '{topic}' ===")
        all_posts: List[Post] = []
        seen = set()

        # 1) Discover accounts around the topic via Facebook Search
        search_url = f"https://www.facebook.com/search/top?q={topic.replace(' ', '+')}"
        try:
            await self.page.goto(search_url, wait_until="domcontentloaded")
            await asyncio.sleep(rand_sleep(4, 7))
            accounts = await self.page.evaluate("""() => {
                const out = new Set();
                document.querySelectorAll('a[href*="facebook.com/"]').forEach(a => {
                    const href = a.href.split('?')[0].replace(/\\/$/, '');
                    const path = href.replace('https://www.facebook.com/', '').replace('http://www.facebook.com/', '');
                    if (!path || path.includes('/') || path === 'login' || path === 'pages'
                        || path === 'search' || path === 'home' || path === 'watch'
                        || path === 'notifications' || path === 'messages' || path === 'marketplace'
                        || /^\\d+$/.test(path)) return;
                    const txt = (a.innerText || '').trim();
                    if (!txt || txt.length < 2 || txt.length > 60) return;
                    if (/^(see all|more|home|watch|groups|events|marketplace|menu|save|reels|shorts)/i.test(txt)) return;
                    out.add(JSON.stringify({name: txt, href: href}));
                });
                return Array.from(out).slice(0, 25).map(s => JSON.parse(s));
            }""")
            # Facebook search results are mixed; de-dup by URL and prefer
            # pages that look like real profile/page handles.
            seen_acc = set()
            for acc in accounts or []:
                key = acc["href"].rstrip("/")
                if key in seen_acc:
                    continue
                seen_acc.add(key)
            # Filter obvious non-accounts
            accounts = [a for a in accounts if not any(x in a["href"] for x in ["/search", "/login", "/watch"])]
            _emit("log", f"Discovered {len(accounts)} candidate accounts for '{topic}'")
        except Exception as e:
            accounts = []
            _emit("log", f"Account discovery error: {e}")

        # 2) Scrape the top accounts' pages
        for acc in accounts[:Config.TOPIC_ACCOUNTS]:
            if len(all_posts) >= max_posts:
                break
            try:
                _emit("log", f"Scraping account: {acc['name']} ({acc['href']})")
                posts = await self.scrape_page(acc["href"], min(Config.TOPIC_ACCOUNT_POSTS, max_posts - len(all_posts)))
                for p in posts:
                    if p.post_id in seen:
                        continue
                    seen.add(p.post_id)
                    all_posts.append(p)
            except Exception as e:
                _emit("log", f"  account scrape error: {e}")

        # 3) Scrape the topic hashtag's top posts
        if len(all_posts) < max_posts:
            try:
                hashtag_posts = await self.scrape_hashtag(topic, min(Config.TOPIC_HASHTAG_POSTS, max_posts - len(all_posts)))
                for p in hashtag_posts:
                    if p.post_id in seen:
                        continue
                    seen.add(p.post_id)
                    all_posts.append(p)
            except Exception as e:
                _emit("log", f"  hashtag scrape error: {e}")

        _emit("log", f"=== Topic '{topic}' done: {len(all_posts)} posts ===")
        return all_posts[:max_posts]

    async def _extract_posts(self, seen_ids: set) -> List[Post]:
        new_posts = []
        # www (Comet) renders page posts inside div[data-ad-comet-preview];
        # mbasic used div[data-ft]. Keep both plus role=article as fallback.
        # Only the OUTERMOST data-ad-comet-preview is a real post: comment
        # sub-elements and "See more" bodies are nested role=article and must
        # be skipped.
        articles = await self.page.query_selector_all(
            'div[data-ad-comet-preview], div[data-ft], article, div[role="article"]')
        # Prefer real post containers: if any data-ad-comet-preview exists,
        # process those FIRST, but still fall back to role=article containers
        # for old-style profiles whose posts carry /photo/ permalinks instead
        # of /posts/ (comet previews would be skipped for missing permalinks).
        comet_arts = []
        article_arts = []
        for a in articles:
            try:
                if await a.get_attribute("data-ad-comet-preview") is not None:
                    comet_arts.append(a)
                elif await a.get_attribute("role") == "article":
                    article_arts.append(a)
            except Exception:
                pass
        articles = comet_arts + article_arts
        for art in articles:
            try:
                # Skip nested containers (comment rows, expanded bodies) that
                # live inside a real post container.
                try:
                    is_nested = await art.evaluate(
                        """(el) => {
                            let cur = el.parentElement;
                            for (let i = 0; i < 10 && cur; i++) {
                                if (cur.getAttribute && cur.getAttribute('data-ad-comet-preview') != null) return true;
                                cur = cur.parentElement;
                            }
                            return false;
                        }""")
                    if is_nested:
                        continue
                except Exception:
                    pass
                pid = ""
                ft = await art.get_attribute("data-ft")
                if ft:
                    try:
                        ft_data = json.loads(ft)
                        pid = str(ft_data.get("mf_story_key", ""))
                    except:
                        pass
                if not pid:
                    pid = hashlib.md5((await art.inner_text())[:200].encode()).hexdigest()[:16]
                p = Post()
                p.platform = "facebook"
                p.post_id = pid
                # --- Comet (www) extraction ---
                if await art.get_attribute("data-ad-comet-preview") is not None:
                    # The data-ad-comet-preview div is the MESSAGE PREVIEW, not
                    # the post card. Walk up to the ancestor that has the
                    # permalink (/posts/) + engagement labels, then extract
                    # author / permalink / engagement in ONE evaluate call.
                    info = await art.evaluate("""(el) => {
                        // find the post card ancestor
                        let card = el;
                        let cur = el;
                        for (let i = 0; i < 12 && cur; i++) {
                            const perms = cur.querySelector('a[href*="/posts/"], a[href*="/permalink/"], a[href*="story.php"]');
                            const eng = cur.querySelector('[aria-label*="people"], [aria-label*="react"], [aria-label*="Like:"]');
                            if (perms && eng && (cur.innerText || '').length < 12000) { card = cur; break; }
                            cur = cur.parentElement;
                        }
                        const out = {author: '', author_id: '', url: '', likes: 0, comments: 0, shares: 0, videos: []};
                        // reel / short video / watch links in the card
                        card.querySelectorAll('a[href*="/reel/"], a[href*="/watch/"], a[href*="video"], a[href*="videos"]').forEach((a) => {
                            const h = a.href || '';
                            if (h && out.videos.length < 5 && !out.videos.includes(h)) out.videos.push(h.split('?')[0]);
                        });
                        // author: first clean profile link in the card
                        const bad = ['/photo', '/help', '/reel', '/sharer', '/share',
                                     '/groups/', '/hashtag/', '/events/', '/watch',
                                     '/login', '/search', '/messages', '/marketplace', '/stories/'];
                        const as = card.querySelectorAll('a[href*="facebook.com/"]');
                        for (const a of as) {
                            const href = a.href || '';
                            if (bad.some((b) => href.includes(b))) continue;
                            if (!/x1i10hfl/.test((a.className || '').toString())) continue;
                            const name = (a.innerText || '').trim();
                            if (name && name.length < 120 && !/^\\+\\d+$/.test(name)) {
                                out.author = name;
                                const m = href.match(/facebook\\.com\\/([^/?#]+)/);
                                out.author_id = m ? m[1] : '';
                                break;
                            }
                        }
                        // permalink: the /posts/ time link
                        const perm = card.querySelector('a[href*="/posts/"], a[href*="/permalink/"], a[href*="story.php"]');
                        if (perm) {
                            let h = perm.href || '';
                            if (h.startsWith('/')) h = 'https://www.facebook.com' + h;
                            out.url = h.split('?')[0];
                        }
                        // engagement from aria-labels + plain count buttons
                        card.querySelectorAll('[aria-label]').forEach((e) => {
                            const s = (e.getAttribute('aria-label') || '').trim();
                            const m = s.match(/(like|love|haha|wow|sad|angry)[^\\d]*([\\d,.]+[KM]?)/i);
                            if (m && !/react with/i.test(s)) {
                                const v = parseFloat(m[2].replace(/,/g, '')) * (/k/i.test(m[2]) ? 1000 : /m/i.test(m[2]) ? 1000000 : 1);
                                if (m[1].toLowerCase() === 'like') out.likes = Math.max(out.likes, v);
                                else out.likes += v;
                            }
                        });
                        card.querySelectorAll('[role="button"]').forEach((b) => {
                            const t2 = (b.innerText || '').trim();
                            const al = b.getAttribute('aria-label') || '';
                            if (/^[\\d,.]+[KM]?$/i.test(t2)) {
                                const v = parseFloat(t2.replace(/,/g, '')) * (/k/i.test(t2) ? 1000 : /m/i.test(t2) ? 1000000 : 1);
                                if (/share/i.test(al)) out.shares = Math.max(out.shares, v);
                                else if (!out.comments) out.comments = v;
                            }
                        });
                        return out;
                    }""")
                    if info:
                        p.author = info.get("author", "")
                        p.author_id = info.get("author_id", "")
                        p.url = info.get("url", "")
                        # A permalink is the stable dedup key, but photo-post
                        # captions on old-style profiles have NO permalink in
                        # the container. Don't skip them – the content-hash pid
                        # is used as the fallback post_id. Expanded "See more"
                        # bodies are filtered later by the content check.
                        # Generic /photo.php (no fbid) is not a real permalink.
                        if p.url in ("https://www.facebook.com/photo.php",
                                     "https://www.facebook.com/photo/",
                                     "https://www.facebook.com/photo"):
                            p.url = ""
                        if p.url:
                            # Use the permalink as the stable dedup key.
                            p.post_id = re.sub(r"[^a-zA-Z0-9]", "", p.url)[-40:] or p.post_id
                        p.likes = int(info.get("likes", 0) or 0)
                        p.comments_count = int(info.get("comments", 0) or 0)
                        p.shares = int(info.get("shares", 0) or 0)
                        p.videos = [v for v in info.get("videos", []) if v]
                    # Content: the message spans inside the PREVIEW (not the
                    # whole card, which includes author + engagement text).
                    spans = await art.query_selector_all('span[dir="auto"]')
                    texts = []
                    for s in spans:
                        t = (await s.inner_text()).strip()
                        if t and len(t) > 1:
                            # drop the "See more"/"See less" toggle and link
                            # labels like "IIT Delhi See less"
                            t = re.sub(r"\s*(See more|See less)$", "", t).strip()
                            if t and not re.fullmatch(r"(See more|See less)", t):
                                texts.append(t)
                    p.content = "\n".join(texts)
                    # Fallback: if no span text (image/video post), use the
                    # whole preview's inner text minus button labels, then
                    # image alt text.
                    if not p.content:
                        full = (await art.inner_text()).strip()
                        full = re.sub(r"\s*(See more|See less|Share|Comment|Like)\s*$", "", full)
                        p.content = full
                    imgs = await art.query_selector_all('img[src*="fbcdn"], img[src*="safe_image"]')
                    alts = []
                    for img in imgs:
                        src = await img.get_attribute("src")
                        if src and "profile" not in src.lower() and "icon" not in src.lower() \
                                and "emoji" not in src.lower() and "data:image" not in src.lower() \
                                and "scontent" in src.lower():
                            p.media.append(src)
                            alt = (await img.get_attribute("alt") or "").strip()
                            if alt and alt not in alts:
                                alts.append(alt)
                    if not p.content and alts:
                        p.content = "\n".join(alts[:3])
                    p.hashtags = re.findall(r'#(\w+)', p.content)
                    p.mentions = re.findall(r'@(\w+)', p.content)
                    # Skip comment rows that slipped into the container list:
                    # they carry a commenter name + "Follow" and short text.
                    if p.content.strip() and re.search(r'\bFollow\b', p.content) \
                            and len(p.content) < 160 and not p.media:
                        continue
                    # A lone name (2-3 words) with no URL is a comment header
                    # (emoji-only "media" doesn't count as a real image).
                    real_media = [m for m in p.media if "emoji.php" not in m]
                    generic_url = p.url in ("", "https://www.facebook.com/photo.php",
                                            "https://www.facebook.com/photo/",
                                            "https://www.facebook.com/photo")
                    if p.content.strip() and generic_url \
                            and len(p.content.strip().split()) <= 3 \
                            and len(p.content) < 40 and not real_media:
                        continue
                    # Only keep posts that have some substance (text or media);
                    # empty shells are mid-render or collapsed content.
                    if p.content.strip() or p.media or p.url:
                        # Dedup on the FINAL post_id (permalink-derived); the
                        # caller no longer needs to re-check.
                        if p.post_id in seen_ids:
                            continue
                        seen_ids.add(p.post_id)
                        # Use the FINAL post_id (permalink-derived) for the
                        # screenshot filename so it matches the DB record.
                        shot_pid = re.sub(r"[^a-zA-Z0-9_-]", "", p.post_id)[:32] or pid
                        p.screenshot_path = await self._screenshot_post(art, shot_pid, p)
                        new_posts.append(p)
                    continue
                # --- Legacy mbasic / article extraction ---
                a = await art.query_selector('h3 a, strong a, a[href*="/profile"]')
                if a:
                    p.author = await a.inner_text()
                    href = await a.get_attribute("href")
                    if href: p.author_id = href.split("/")[-1].split("?")[0]
                else:
                    p.author = "Unknown"
                divs = await art.query_selector_all('div > p, div[data-sigil="m-feed-voice-subtitle"]')
                texts = []
                for d in divs:
                    t = await d.inner_text()
                    if t and len(t) > 3: texts.append(t)
                if not texts:
                    # www profiles render post text in spans, not <p>.
                    spans = await art.query_selector_all('span[dir="auto"]')
                    for s in spans:
                        t = (await s.inner_text()).strip()
                        if t and len(t) > 1:
                            t = re.sub(r"\s*(See more|See less)$", "", t).strip()
                            if t and not re.fullmatch(r"(See more|See less)", t):
                                texts.append(t)
                # Filter out comment-author names and one-word noise that come
                # from nested comment rows in the same container: keep the
                # longest contiguous block (the post body).
                if texts:
                    best = max(texts, key=len)
                    if len(best) < 20 and len(texts) > 1:
                        # All short fragments – join them; it may be a photo
                        # caption. Keep everything but drop pure names.
                        texts = [t for t in texts if len(t) > 2]
                    else:
                        texts = [best]
                p.content = "\n".join(texts)
                time_el = await art.query_selector('abbr, time')
                if time_el:
                    p.timestamp = await time_el.get_attribute("title") or await time_el.inner_text()
                footer = await art.query_selector('div[data-sigil="m-feed-voice-subtitle"]')
                if footer:
                    ftxt = await footer.inner_text()
                    p.likes = parse_count(ftxt)
                    p.comments_count = parse_count(ftxt)
                    p.shares = parse_count(ftxt)
                imgs = await art.query_selector_all('img[src*="fbcdn"], img[src*="safe_image"]')
                for img in imgs:
                    src = await img.get_attribute("src")
                    if src and "profile" not in src.lower() and "icon" not in src.lower():
                        p.media.append(src)
                p.hashtags = re.findall(r'#(\w+)', p.content)
                p.mentions = re.findall(r'@(\w+)', p.content)
                links = await art.query_selector_all('a[href*="http"]')
                for l in links:
                    href = await l.get_attribute("href")
                    if href and "facebook.com" not in href and "fbcdn" not in href:
                        p.links.append(href)
                perm = await art.query_selector('a[href*="story.php"], a[href*="/permalink"], a[href*="/posts/"], a[href*="/photo/"]')
                if perm:
                    u = await perm.get_attribute("href")
                    if u and not u.startswith("http"):
                        u = "https://www.facebook.com" + u
                    # Prefer a specific permalink over the generic /photo/ page:
                    # /photo/?fbid=XXX carries the photo id.
                    if "fbid=" in u:
                        m2 = re.search(r'fbid=(\d+)', u)
                        if m2:
                            u = f"https://www.facebook.com/photo.php?fbid={m2.group(1)}"
                    p.url = u.split("?")[0] or ""
                    if not p.url and "fbid=" in u:
                        p.url = u
                    if p.url:
                        p.post_id = re.sub(r"[^a-zA-Z0-9]", "", p.url)[-40:] or p.post_id
                # Skip empty shells (e.g. comment containers on www that have
                # no post content) – they pollute the dataset with hashes of
                # empty strings.
                if p.content.strip() or p.media:
                    # Comment rows carry a commenter name + "Follow".
                    if p.content.strip() and re.search(r'\bFollow\b', p.content) \
                            and len(p.content) < 160 and not p.media:
                        continue
                    # A lone name (2-3 words) with no URL is a comment header
                    # (emoji-only "media" doesn't count as a real image).
                    real_media = [m for m in p.media if "emoji.php" not in m]
                    generic_url = p.url in ("", "https://www.facebook.com/photo.php",
                                            "https://www.facebook.com/photo/",
                                            "https://www.facebook.com/photo")
                    if p.content.strip() and generic_url \
                            and len(p.content.strip().split()) <= 3 \
                            and len(p.content) < 40 and not real_media:
                        continue
                    if p.post_id in seen_ids:
                        continue
                    seen_ids.add(p.post_id)
                    new_posts.append(p)
            except Exception as e:
                _emit("log", f"  post parse error: {e}")
                continue
        return new_posts

    async def _screenshot_post(self, el, pid: str, post=None) -> str:
        """Capture a screenshot of the full (expanded) post card.

        Walks up from the content element to the enclosing story container so
        the screenshot shows author + content + reactions, not just the text
        snippet. First clicks any "See more" expander so truncated content is
        fully expanded before capture. Returns the absolute path (empty string
        on failure).
        """
        try:
            Config.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            try:
                await self.page.evaluate(
                    "(el) => el.scrollIntoView({block: 'center', behavior: 'instant'})", el)
            except Exception:
                pass
            await asyncio.sleep(rand_sleep(0.5, 1.0))

            # Expand "See more" inside the post card so full content shows.
            # (The full-card bounding box is computed later, in one evaluate,
            # right before the screenshot clip is captured.)
            try:
                has_card = await self.page.evaluate("""(el) => {
                    const textLen = (el.innerText || '').length;
                    let cur = el;
                    for (let i = 0; i < 15 && cur; i++) {
                        const txt = (cur.innerText || '');
                        const hasAuthor = !!cur.querySelector('a[href*="facebook.com/"]');
                        if (hasAuthor && txt.length > textLen + 30 && txt.length < 6000) {
                            return true;
                        }
                        cur = cur.parentElement;
                    }
                    return false;
                }""", el)
                if has_card:
                    more = await el.evaluate("""(el) => {
                        let cur = el.parentElement;
                        for (let i = 0; i < 12 && cur; i++) {
                            const btn = cur.querySelector('div[role="button"]');
                            if (btn && /see more/i.test(btn.innerText || '')) {
                                return true;
                            }
                            cur = cur.parentElement;
                        }
                        return false;
                    }""")
                    if more:
                        await self.page.evaluate("""(el) => {
                            let cur = el.parentElement;
                            for (let i = 0; i < 12 && cur; i++) {
                                const btn = cur.querySelector('div[role="button"]');
                                if (btn && /see more/i.test(btn.innerText || '')) {
                                    btn.click();
                                    return true;
                                }
                                cur = cur.parentElement;
                            }
                            return false;
                        }""", el)
                        await asyncio.sleep(rand_sleep(1.0, 2.0))
            except Exception:
                pass

            # After expansion, re-read the post text so the record holds the
            # full content, not the truncated "…See more" version.
            try:
                if post is not None:
                    spans = await el.query_selector_all('span[dir="auto"]')
                    texts = []
                    for s in spans:
                        t = (await s.inner_text()).strip()
                        if t and len(t) > 1:
                            t = re.sub(r"\s*See more$", "", t).strip()
                            if t: texts.append(t)
                    if texts and "".join(texts) != post.content.replace("\n", ""):
                        new_full = "\n".join(texts)
                        if len(new_full) >= len(post.content):
                            post.content = new_full
                            post.hashtags = re.findall(r'#(\w+)', post.content)
                            post.mentions = re.findall(r'@(\w+)', post.content)
            except Exception:
                pass

            # Capture the FULL post card, not a clipped viewport box.
            # Facebook's content column is ~700px wide, so widen the viewport
            # temporarily (mobile UA still lays out the desktop column), scroll
            # the card into view, and screenshot a clip around the whole card.
            # Tall "See more"-expanded posts need a tall viewport too, so
            # request up to 3000px.
            try:
                await self.page.evaluate(
                    "() => { document.documentElement.style.setProperty('overflow-y', 'hidden'); }")
                await self.page.set_viewport_size({"width": 900, "height": 3000})
                await asyncio.sleep(rand_sleep(0.8, 1.5))
                await self.page.evaluate(
                    "(el) => el.scrollIntoView({block: 'center', behavior: 'instant'})", el)
                await asyncio.sleep(rand_sleep(0.5, 1.0))
            except Exception:
                pass

            # Compute the bounding box of the FULL post card in ONE evaluate
            # (walk up from the preview to the enclosing card with author +
            # reactions). Returning coordinates avoids fragile element-handle
            # passing between evaluate calls.
            safe = re.sub(r'[^a-zA-Z0-9_-]', '', pid)[:32] or "post"
            name = f"fb_{self.account}_{safe}.png"
            path = Config.SCREENSHOTS_DIR / name
            try:
                box = await self.page.evaluate("""(el) => {
                    let cur = el;
                    let best = el;
                    for (let i = 0; i < 15 && cur; i++) {
                        const txt = (cur.innerText || '').trim();
                        const hasAuthor = !!cur.querySelector('a[href*="facebook.com/"]');
                        const hasEng = !!cur.querySelector('[aria-label*="react"], [aria-label*="Like:"], [role="button"]');
                        if (hasAuthor && hasEng && txt.length < 12000 && txt.length > (el.innerText || '').length + 30) {
                            best = cur;
                        }
                        cur = cur.parentElement;
                    }
                    const r = best.getBoundingClientRect();
                    return {x: r.x, y: r.y, w: r.width, h: r.height};
                }""", el)
                if not box or not box.get("w"):
                    return ""
                clip = {
                    "x": max(0, box["x"] - 40),
                    "y": max(0, box["y"] - 60),
                    "width": min(box["w"] + 80, 1920),
                    "height": min(box["h"] + 80, 4000),
                }
                await self.page.screenshot(path=str(path), clip=clip)
            except Exception as e:
                _emit("log", f"  screenshot clip error: {e}")
                return ""

            # Restore viewport.
            try:
                await self.page.set_viewport_size(
                    {"width": Config.VIEWPORT["width"], "height": Config.VIEWPORT["height"]})
                await self.page.evaluate(
                    "() => { document.documentElement.style.removeProperty('overflow-y'); }")
            except Exception:
                pass
            return str(path)
        except Exception as e:
            _emit("log", f"  screenshot error: {e}")
            return ""

    async def _capture_comments(self, post: Post, max_comments: int = 20):
        """Open the post, wait for comments to load, extract comment text and
        screenshot the comment section. Fills post.comments_text and
        post.comments_shot_path. Best-effort; never raises.
        """
        if not post.url:
            return
        try:
            Config.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            _emit("log", f"  comments: {post.url}")
            # Go to the post permalink. Comments are under the story body.
            try:
                await self.page.goto(post.url, wait_until="domcontentloaded")
            except Exception:
                pass
            await asyncio.sleep(rand_sleep(2.5, 4))
            # Scroll a little so the comment composer + comments render.
            for _ in range(3):
                await self.page.evaluate("window.scrollBy(0, 500)")
                await asyncio.sleep(rand_sleep(0.8, 1.5))

            # Extract comments: Comet renders them as div[role="article"]
            # inside the comments container, or as [data-commentid].
            comments = []
            try:
                comment_nodes = await self.page.query_selector_all(
                    'div[data-commentid], div[role="article"] [data-commentid], '
                    'ul[data-testid="comment_roles"] li')
                seen_c = set()
                for node in comment_nodes:
                    if len(comments) >= max_comments:
                        break
                    try:
                        cid = await node.get_attribute("data-commentid") or ""
                        text = (await node.inner_text()).strip()
                        # The node often includes the commenter name first line
                        if not text or len(text) < 2:
                            continue
                        if cid and cid in seen_c:
                            continue
                        if cid:
                            seen_c.add(cid)
                        # First line = author name (bold), rest = comment text
                        lines = [l.strip() for l in text.splitlines() if l.strip()]
                        author = lines[0] if lines else ""
                        body = "\n".join(lines[1:]) if len(lines) > 1 else ""
                        if not body and lines:
                            body = text
                        comments.append({"author": author[:80], "text": body[:2000]})
                    except Exception:
                        continue
            except Exception:
                pass

            # Fallback: parse comment spans directly (Comet text nodes).
            if not comments:
                try:
                    spans = await self.page.query_selector_all(
                        'div[data-commentid] span[dir="auto"], div[role="article"] span[dir="auto"]')
                    seen_t = set()
                    for s in spans[:max_comments * 4]:
                        t = (await s.inner_text()).strip()
                        if not t or len(t) < 2 or t in seen_t:
                            continue
                        seen_t.add(t)
                        comments.append({"author": "", "text": t[:2000]})
                        if len(comments) >= max_comments:
                            break
                except Exception:
                    pass

            post.comments_text = comments
            post.comments = [{"author": c["author"], "content": c["text"]} for c in comments]
            post.comments_count = max(post.comments_count, len(comments))

            # Screenshot the comment section (the visible area of the post).
            safe = re.sub(r'[^a-zA-Z0-9_-]', '', post.post_id)[:32] or "post"
            name = f"fb_{self.account}_{safe}_comments.png"
            path = Config.SCREENSHOTS_DIR / name
            try:
                await self.page.screenshot(path=str(path))
                post.comments_shot_path = str(path)
            except Exception:
                pass
            _emit("log", f"  comments captured: {len(comments)}")
        except Exception as e:
            _emit("log", f"  comment capture error: {e}")

    async def _capture_all_comments(self, posts: List[Post], max_comments: int = 20):
        """After all posts are extracted (no live handles needed), visit each
        post's permalink and capture its comments + comment screenshot.
        Navigation during extraction destroys element handles, so this runs
        as a separate pass."""
        for p in posts:
            if p.url and not p.comments_text:
                try:
                    await self._capture_comments(p, max_comments)
                except Exception as e:
                    _emit("log", f"  comment pass error: {e}")

    async def scrape_profile(self, url: str) -> Optional[Profile]:
        await self.page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(rand_sleep(3, 5))
        prof = Profile()
        prof.platform = "facebook"
        prof.username = url.rstrip("/").split("/")[-1]
        try:
            prof.full_name = (await self.page.inner_text("title")).replace(" | Facebook", "").strip()
        except:
            pass
        try:
            img = await self.page.query_selector('img[src*="profile"]')
            if img: prof.pic = await img.get_attribute("src")
        except:
            pass
        # Comet header: followers/following from the profile header links,
        # intro/bio from the header text block.
        try:
            header = await self.page.evaluate("""() => {
                const out = {followers: 0, following: 0, bio: ''};
                const links = document.querySelectorAll('a[href*="/followers"], a[href*="/following"]');
                for (const a of links) {
                    const t = (a.innerText || '').trim();
                    const m = t.match(/([\\d,.]+[KM]?)\\s*(followers|following)/i);
                    if (m) {
                        if (m[2].toLowerCase() === 'followers') out.followers = m[1];
                        else out.following = m[1];
                    }
                }
                // Intro block text (the "Intro" card on the right / header)
                const intro = document.querySelector('[data-pagelet="ProfileTabs"], [data-pagelet="ProfileHeader"], [role="main"]');
                if (intro) {
                    const t = (intro.innerText || '');
                    const idx = t.indexOf('Intro');
                    if (idx >= 0) out.bio = t.slice(idx + 5, idx + 300).trim();
                }
                return out;
            }""")
            if header:
                prof.followers = parse_count(str(header.get("followers") or 0))
                prof.following = parse_count(str(header.get("following") or 0))
                prof.bio = (header.get("bio") or "")[:500]
        except:
            pass
        try:
            bio_els = await self.page.query_selector_all('div[data-sigil="profile-intro-card"] div')
            bios = [await el.inner_text() for el in bio_els if len(await el.inner_text()) > 5]
            if bios and not prof.bio:
                prof.bio = " | ".join(bios)
        except:
            pass
        return prof


# =============================================================================
# Instagram Scraper (kept from original, works the same)
# =============================================================================
class InstagramScraper:
    def __init__(self, context: BrowserContext, page: Page, account: str):
        self.context = context
        self.page = page
        self.account = account
        self.logged_in = False

    async def login(self, username: str, password: str) -> bool:
        _emit("log", f"Instagram login: {self.account}")
        await self.page.goto("https://www.instagram.com", wait_until="domcontentloaded")
        await asyncio.sleep(rand_sleep(3, 5))
        if await self._is_logged_in():
            _emit("log", "Already logged in")
            self.logged_in = True
            return True
        await self.page.wait_for_selector('input[name="username"]', timeout=15000)
        await human_type(self.page, 'input[name="username"]', username)
        await asyncio.sleep(rand_sleep(0.5, 1.5))
        await human_type(self.page, 'input[name="password"]', password)
        await asyncio.sleep(rand_sleep(0.3, 1.0))
        btn = await self.page.query_selector('button[type="submit"]')
        if btn: await btn.click()
        await self.page.wait_for_load_state("networkidle")
        await asyncio.sleep(rand_sleep(4, 7))
        for _ in range(2):
            try:
                not_now = await self.page.query_selector('button:has-text("Not Now")')
                if not_now: await not_now.click(); await asyncio.sleep(1)
            except: pass
        if await CaptchaHandler.is_present(self.page):
            if not await CaptchaHandler.handle(self.page, self.account):
                return False
        if await self._is_logged_in():
            self.logged_in = True
            _emit("log", "Instagram login success")
            return True
        _emit("log", "Login failed")
        return False

    async def _is_logged_in(self) -> bool:
        if await self.page.query_selector('input[name="username"]'):
            return False
        for sel in ['svg[aria-label="Home"]', 'svg[aria-label="Search"]',
                    'a[href*="/accounts/edit"]', 'img[data-testid="user-avatar"]']:
            if await self.page.query_selector(sel): return True
        return False

    async def scrape_hashtag(self, tag: str, max_posts: int = None) -> List[Post]:
        if max_posts is None: max_posts = Config.MAX_POSTS_PER_SESSION
        tag = tag.lstrip("#")
        url = f"https://www.instagram.com/explore/tags/{tag}/"
        _emit("log", f"Scraping Instagram #{tag}")
        await self.page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(rand_sleep(3, 5))
        posts = []
        seen = set()
        scrolls = 0
        while len(posts) < max_posts and scrolls < Config.MAX_SCROLL_ATTEMPTS:
            links = await self.page.query_selector_all('a[href*="/p/"]')
            for link in links:
                if len(posts) >= max_posts: break
                href = await link.get_attribute("href")
                if not href: continue
                code = href.split("/p/")[-1].split("/")[0].split("?")[0]
                if code in seen: continue
                seen.add(code)
                p = await self._scrape_post(code)
                if p:
                    posts.append(p)
                    _emit("progress", f"post {len(posts)}/{max_posts}")
                await asyncio.sleep(rand_sleep(*Config.DELAY_POST))
            await human_scroll(self.page)
            scrolls += 1
            await asyncio.sleep(rand_sleep(2, 4))
        for p in posts:
            p.account = self.account
            p.source_url = url
            p.source_type = "hashtag"
            p.source_name = tag
            p.capture_hash = hash_content(p.to_dict())
            p.captured_at = datetime.now(timezone.utc).isoformat()
        return posts

    async def _scrape_post(self, shortcode: str) -> Optional[Post]:
        url = f"https://www.instagram.com/p/{shortcode}/"
        try:
            new_page = await self.context.new_page()
            await new_page.goto(url, wait_until="domcontentloaded")
            await asyncio.sleep(rand_sleep(2, 4))
            p = Post()
            p.platform = "instagram"
            p.post_id = shortcode
            p.url = url
            p.account = self.account
            a = await new_page.query_selector('header a[href*="/"]')
            if a:
                p.author = await a.inner_text()
                p.author_id = (await a.get_attribute("href")).strip("/")
            spans = await new_page.query_selector_all('div._a9zs span')
            p.content = " ".join([(await s.inner_text()) for s in spans if len(await s.inner_text()) > 2])
            t_el = await new_page.query_selector('time')
            if t_el: p.timestamp = await t_el.get_attribute("datetime")
            likes_el = await new_page.query_selector('section span')
            if likes_el: p.likes = parse_count(await likes_el.inner_text())
            for img in await new_page.query_selector_all('img[src*="cdninstagram"]'):
                src = await img.get_attribute("src")
                if src and "profile" not in src.lower(): p.media.append(src)
            for vid in await new_page.query_selector_all('video[src*="cdninstagram"]'):
                src = await vid.get_attribute("src")
                if src: p.media.append(src)
            p.hashtags = re.findall(r'#(\w+)', p.content)
            p.mentions = re.findall(r'@(\w+)', p.content)
            loc = await new_page.query_selector('a[href*="/locations/"]')
            if loc: p.location = await loc.inner_text()
            try:
                comment_els = await new_page.query_selector_all('ul[class*="comment"] li')
                for c in comment_els[:Config.MAX_COMMENTS_PER_POST]:
                    ca = await c.query_selector('a[href*="/"]')
                    cn = await ca.inner_text() if ca else "Unknown"
                    ct = await (await c.query_selector('span')).inner_text() if await c.query_selector('span') else ""
                    p.comments.append({"author": cn, "content": ct})
            except: pass
            await new_page.close()
            return p
        except Exception as e:
            _emit("log", f"  post error: {e}")
            return None

    async def scrape_topic(self, topic: str, max_posts: int = None) -> List[Post]:
        """Topic mode: discover Instagram accounts around a topic, scrape their
        profiles, then scrape the topic hashtag's top posts."""
        if max_posts is None: max_posts = Config.MAX_POSTS_PER_SESSION
        topic = topic.strip().lstrip("#")
        _emit("log", f"=== TOPIC MODE: '{topic}' ===")
        all_posts: List[Post] = []
        seen = set()

        # 1) Discover accounts via Instagram search API endpoint
        try:
            await self.page.goto(f"https://www.instagram.com/web/search/topsearch/?query={topic}",
                                 wait_until="domcontentloaded")
            await asyncio.sleep(rand_sleep(3, 5))
            body = await self.page.inner_text("body")
            m = re.findall(r'"username"\s*:\s*"([^"]+)"', body)
            users = list(dict.fromkeys(u for u in m if u))[:Config.TOPIC_ACCOUNTS + 5]
            _emit("log", f"Discovered {len(users)} candidate accounts for '{topic}'")
        except Exception as e:
            users = []
            _emit("log", f"Account discovery error: {e}")

        # 2) Scrape each discovered account's profile posts
        for u in users[:Config.TOPIC_ACCOUNTS]:
            if len(all_posts) >= max_posts:
                break
            try:
                _emit("log", f"Scraping account: @{u}")
                posts = await self.scrape_profile_posts(u, min(Config.TOPIC_ACCOUNT_POSTS, max_posts - len(all_posts)))
                for p in posts:
                    if p.post_id in seen:
                        continue
                    seen.add(p.post_id)
                    all_posts.append(p)
            except Exception as e:
                _emit("log", f"  account scrape error: {e}")

        # 3) Scrape the topic hashtag's top posts
        if len(all_posts) < max_posts:
            try:
                hashtag_posts = await self.scrape_hashtag(topic, min(Config.TOPIC_HASHTAG_POSTS, max_posts - len(all_posts)))
                for p in hashtag_posts:
                    if p.post_id in seen:
                        continue
                    seen.add(p.post_id)
                    all_posts.append(p)
            except Exception as e:
                _emit("log", f"  hashtag scrape error: {e}")

        _emit("log", f"=== Topic '{topic}' done: {len(all_posts)} posts ===")
        return all_posts[:max_posts]

    async def scrape_profile(self, username: str) -> Optional[Profile]:
        url = f"https://www.instagram.com/{username}/"
        _emit("log", f"Scraping Instagram profile @{username}")
        await self.page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(rand_sleep(3, 5))
        prof = Profile()
        prof.platform = "instagram"
        prof.username = username
        try:
            prof.full_name = await self.page.inner_text("header h1, header h2")
        except: pass
        try:
            bio = await self.page.query_selector("header span")
            if bio: prof.bio = await bio.inner_text()
        except: pass
        try:
            img = await self.page.query_selector("header img[src*='cdninstagram']")
            if img: prof.pic = await img.get_attribute("src")
        except: pass
        try:
            stats = await self.page.query_selector_all("header li span")
            if len(stats) >= 3:
                prof.posts_count = parse_count(await stats[0].inner_text())
                prof.followers = parse_count(await stats[1].inner_text())
                prof.following = parse_count(await stats[2].inner_text())
        except: pass
        prof.verified = await self.page.query_selector('svg[aria-label="Verified"]') is not None
        prof.private = await self.page.query_selector('text="This Account is Private"') is not None
        try:
            link = await self.page.query_selector("header a[href*='http']")
            if link: prof.external_url = await link.get_attribute("href")
        except: pass
        return prof

    async def scrape_profile_posts(self, username: str, max_posts: int = None) -> List[Post]:
        """Scrape the latest posts from an Instagram profile timeline."""
        if max_posts is None: max_posts = Config.MAX_POSTS_PER_SESSION
        username = username.lstrip("@")
        url = f"https://www.instagram.com/{username}/"
        _emit("log", f"Scraping Instagram profile posts @{username}")
        posts: List[Post] = []
        seen = set()
        await self.page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(rand_sleep(3, 5))
        scrolls = 0
        while len(posts) < max_posts and scrolls < Config.MAX_SCROLL_ATTEMPTS:
            links = await self.page.query_selector_all('a[href*="/p/"]')
            for link in links:
                if len(posts) >= max_posts: break
                href = await link.get_attribute("href")
                if not href: continue
                code = href.split("/p/")[-1].split("/")[0].split("?")[0]
                if code in seen: continue
                seen.add(code)
                p = await self._scrape_post(code)
                if p:
                    p.account = self.account
                    p.source_url = url
                    p.source_type = "profile"
                    p.source_name = username
                    posts.append(p)
                    _emit("progress", f"post {len(posts)}/{max_posts}")
                await asyncio.sleep(rand_sleep(*Config.DELAY_POST))
            await human_scroll(self.page)
            scrolls += 1
            await asyncio.sleep(rand_sleep(2, 4))
        for p in posts:
            p.capture_hash = hash_content(p.to_dict())
            p.captured_at = datetime.now(timezone.utc).isoformat()
        return posts


# =============================================================================
# Account Warmer
# =============================================================================
class Warmer:
    @staticmethod
    async def facebook(page: Page, minutes: int = 15):
        _emit("log", f"Warming Facebook for {minutes} min")
        end = time.time() + minutes * 60
        while time.time() < end:
            action = random.choice(["scroll", "like", "group", "video"])
            try:
                if action == "scroll":
                    for _ in range(random.randint(3, 8)): await human_scroll(page)
                elif action == "like":
                    btns = await page.query_selector_all('a[aria-label*="Like"]')
                    if btns: await random.choice(btns).click()
                elif action == "group":
                    await page.goto("https://mbasic.facebook.com/groups/technology", wait_until="domcontentloaded")
                    await asyncio.sleep(rand_sleep(10, 20))
                elif action == "video":
                    videos = await page.query_selector_all("video")
                    if videos: await random.choice(videos).scroll_into_view_if_needed()
                    await asyncio.sleep(rand_sleep(15, 30))
            except: pass
            await asyncio.sleep(rand_sleep(15, 45))
        _emit("log", "Facebook warming done")

    @staticmethod
    async def instagram(page: Page, minutes: int = 15):
        _emit("log", f"Warming Instagram for {minutes} min")
        end = time.time() + minutes * 60
        while time.time() < end:
            action = random.choice(["scroll", "like", "reels", "explore", "profile"])
            try:
                if action == "scroll":
                    for _ in range(random.randint(3, 6)): await human_scroll(page)
                elif action == "like":
                    likes = await page.query_selector_all('svg[aria-label="Like"]')
                    if likes: await random.choice(likes).click()
                elif action == "reels":
                    await page.goto("https://www.instagram.com/reels/", wait_until="domcontentloaded")
                    await asyncio.sleep(rand_sleep(20, 40))
                elif action == "explore":
                    await page.goto("https://www.instagram.com/explore/", wait_until="domcontentloaded")
                    await asyncio.sleep(rand_sleep(10, 25))
                elif action == "profile":
                    prof = random.choice(["nasa", "nationalgeographic", "technology"])
                    await page.goto(f"https://www.instagram.com/{prof}/", wait_until="domcontentloaded")
                    await asyncio.sleep(rand_sleep(15, 30))
            except: pass
            await asyncio.sleep(rand_sleep(20, 60))
        _emit("log", "Instagram warming done")


# =============================================================================
# Database
# =============================================================================
def init_db():
    import sqlite3
    Config.DB_PATH.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(Config.DB_PATH))
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS posts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        capture_hash TEXT UNIQUE,
        platform TEXT, post_id TEXT, url TEXT, author TEXT, author_id TEXT,
        account TEXT, source_url TEXT, source_type TEXT, source_name TEXT,
        content TEXT, timestamp TEXT, likes INTEGER, comments INTEGER, shares INTEGER,
        media TEXT, hashtags TEXT, mentions TEXT, links TEXT, location TEXT,
        screenshot_path TEXT,
        captured_at TEXT, raw_json TEXT,
        comments_text TEXT, comments_shot_path TEXT, videos TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS profiles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT, username TEXT UNIQUE, user_id TEXT, full_name TEXT,
        bio TEXT, pic TEXT, followers INTEGER, following INTEGER, posts_count INTEGER,
        verified INTEGER, private INTEGER, captured_at TEXT, raw_json TEXT)""")
    # Migrate: add source columns if the table pre-dates them
    cols = [r[1] for r in c.execute("PRAGMA table_info(posts)").fetchall()]
    for col, ddl in {
        "screenshot_path": "ALTER TABLE posts ADD COLUMN screenshot_path TEXT",
        "account":         "ALTER TABLE posts ADD COLUMN account TEXT",
        "source_url":      "ALTER TABLE posts ADD COLUMN source_url TEXT",
        "source_type":     "ALTER TABLE posts ADD COLUMN source_type TEXT",
        "source_name":     "ALTER TABLE posts ADD COLUMN source_name TEXT",
        "comments_text":   "ALTER TABLE posts ADD COLUMN comments_text TEXT",
        "comments_shot_path": "ALTER TABLE posts ADD COLUMN comments_shot_path TEXT",
        "videos":          "ALTER TABLE posts ADD COLUMN videos TEXT",
    }.items():
        if col not in cols:
            try:
                c.execute(ddl)
            except Exception:
                pass
    conn.commit()
    return conn


def save_profile_to_db(conn, prof: Profile):
    """Insert or update a profile row (keyed by platform+username)."""
    import sqlite3
    try:
        c = conn.cursor()
        c.execute("""INSERT OR REPLACE INTO profiles
            (platform, username, user_id, full_name, bio, pic, followers,
             following, posts_count, verified, private, captured_at, raw_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (prof.platform, prof.username, prof.user_id, prof.full_name,
             prof.bio, prof.pic, prof.followers, prof.following,
             prof.posts_count, int(prof.verified), int(prof.private),
             prof.captured_at, json.dumps(prof.to_dict())))
        conn.commit()
    except Exception as e:
        _emit("log", f"  profile save error: {e}")


def save_to_db(conn, posts: List[Post]):
    import sqlite3
    c = conn.cursor()
    for p in posts:
        try:
            c.execute("""INSERT OR IGNORE INTO posts (capture_hash, platform, post_id, url, author,
                author_id, account, source_url, source_type, source_name, content, timestamp,
                likes, comments, shares, media, hashtags, mentions, links, location,
                screenshot_path, captured_at, raw_json, comments_text, comments_shot_path, videos)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (p.capture_hash, p.platform, p.post_id, p.url, p.author, p.author_id,
                 p.account, p.source_url, p.source_type, p.source_name,
                 p.content[:5000], p.timestamp, p.likes, p.comments_count, p.shares,
                 json.dumps(p.media), json.dumps(p.hashtags), json.dumps(p.mentions),
                 json.dumps(p.links), p.location, p.screenshot_path, p.captured_at,
                 json.dumps(p.to_dict()),
                 json.dumps(p.comments_text), p.comments_shot_path,
                 json.dumps(p.videos)))
        except Exception as e:
            _emit("log", f"  db insert error: {e}")
    conn.commit()


# =============================================================================
# Main Orchestrator
# =============================================================================
class App:
    def __init__(self, platform: str, mode: str, target: str, account: str,
                 max_posts: int = None, job: dict = None):
        self.platform = platform
        self.mode = mode
        self.target = target
        self.account = account
        self.max_posts = max_posts or Config.MAX_POSTS_PER_SESSION
        self.browser: Browser = None
        self.context: BrowserContext = None
        self.page: Page = None
        self.creds = load_creds()
        if job:
            set_job(job)

    async def run(self):
        """Launch the browser via the AsyncCamoufox context manager and run the job."""
        _emit("log", "Launching Camoufox (anti-detection browser) ...")
        async with AsyncCamoufox(
            headless=Config.HEADLESS,
            humanize=True,
            geoip=True,
            os=["windows", "macos"],
            screen=Screen(min_width=1280, max_width=1680, min_height=720, max_height=1050),
            locale="en-US",
            user_data_dir=str(Config.PROFILES_DIR / self.account),
            proxy=Config.PROXY,
            persistent_context=True,
            firefox_user_prefs={
                "dom.webdriver.enabled": False,
                "media.peerconnection.enabled": False,
                "privacy.trackingprotection.enabled": True,
            },
            args=["--disable-webrtc", "--disable-geolocation"],
        ) as browser:
            # persistent_context=True returns a BrowserContext with the session profile loaded
            self.context = browser
            self.browser = browser.browser if hasattr(browser, "browser") else None
            # If a saved session (storage_state) exists for this account, load
            # it so scrapes run logged-in (full feeds, no login wall).
            session_path = Config.PROFILES_DIR / f"{self.account}_session.json"
            if session_path.exists():
                try:
                    await self.context.add_cookies(
                        json.loads(session_path.read_text()).get("cookies", []))
                    _emit("log", f"Loaded saved session: {session_path.name}")
                except Exception as e:
                    _emit("log", f"Session load failed: {e}")
            self.page = await self.context.new_page()
            _emit("log", "Browser ready")
            try:
                if self.platform == "facebook":
                    await self._facebook()
                elif self.platform == "instagram":
                    await self._instagram()
                else:
                    _emit("log", f"Unknown platform: {self.platform}")
            finally:
                try:
                    await self.context.close()
                except Exception:
                    pass
                _emit("log", "Browser closed")

    async def _facebook(self):
        scraper = FacebookScraper(self.context, self.page, self.account)
        creds = self.creds.get("facebook", {}).get(self.account, {})
        email, password = creds.get("email"), creds.get("password")

        # If we have a saved session, try it first: check login state by
        # visiting a lightweight page. Only fall back to a fresh login if the
        # session is invalid.
        session_path = Config.PROFILES_DIR / f"{self.account}_session.json"
        session_loaded = session_path.exists()
        logged_in = False
        if session_loaded:
            try:
                await self.page.goto("https://www.facebook.com/", wait_until="domcontentloaded")
                await asyncio.sleep(rand_sleep(3, 5))
                logged_in = await scraper._is_logged_in()
                _emit("log", f"Session login check: {'logged in' if logged_in else 'expired'}")
            except Exception as e:
                _emit("log", f"Session check error: {e}")
            if logged_in:
                scraper.logged_in = True

        if not logged_in and (not email or not password):
            _emit("log", f"No valid session and no credentials for Facebook account '{self.account}' in {Config.CREDENTIALS_FILE}")
            return

        if self.mode == "login":
            if await scraper.login(email, password):
                state_path = Config.PROFILES_DIR / f"{self.account}_session.json"
                await self.context.storage_state(path=str(state_path))
                _emit("log", f"Session saved to {state_path}")
        elif self.mode == "warm":
            if logged_in or await scraper.login(email, password):
                await Warmer.facebook(self.page, Config.SESSION_WARM_MIN)
        elif self.mode == "topic":
            if not (logged_in or await scraper.login(email, password)): return
            posts = await scraper.scrape_topic(self.target, self.max_posts)
            if posts:
                self._save_results(posts, "facebook")
            else:
                _emit("log", "No posts collected")
        elif self.mode == "scrape":
            if not (logged_in or await scraper.login(email, password)): return
            posts: List[Post] = []
            if self.target.startswith("http"):
                if "groups/" in self.target:
                    posts = await scraper.scrape_group(self.target, self.max_posts)
                elif "hashtag/" in self.target or self.target.startswith("https://www.facebook.com/hashtag"):
                    posts = await scraper.scrape_hashtag(self.target, self.max_posts)
                else:
                    posts = await scraper.scrape_page(self.target, self.max_posts)
            elif self.target.startswith("#"):
                posts = await scraper.scrape_hashtag(self.target, self.max_posts)
            elif self.target.startswith("@"):
                url = f"https://www.facebook.com/{self.target[1:]}"
                prof = await scraper.scrape_profile(url)
                if prof:
                    _emit("log", f"\nProfile: {prof.full_name}")
                    _emit("log", f"Bio: {prof.bio[:200]}")
                posts = await scraper.scrape_page(url, self.max_posts)
            else:
                _emit("log", "Unknown target – expected URL, #hashtag, or @username")
                return
            if posts:
                self._save_results(posts, "facebook")
            else:
                _emit("log", "No posts collected")

    async def _instagram(self):
        scraper = InstagramScraper(self.context, self.page, self.account)
        creds = self.creds.get("instagram", {}).get(self.account, {})
        user, password = creds.get("username"), creds.get("password")
        if not user or not password:
            _emit("log", f"No credentials for Instagram account '{self.account}'")
            return
        if self.mode == "login":
            if await scraper.login(user, password):
                state_path = Config.PROFILES_DIR / f"{self.account}_session.json"
                await self.context.storage_state(path=str(state_path))
                _emit("log", "Session saved")
        elif self.mode == "warm":
            if await scraper.login(user, password):
                await Warmer.instagram(self.page, Config.SESSION_WARM_MIN)
        elif self.mode == "topic":
            if not await scraper.login(user, password): return
            posts = await scraper.scrape_topic(self.target, self.max_posts)
            if posts:
                self._save_results(posts, "instagram")
            else:
                _emit("log", "No posts collected")
        elif self.mode == "scrape":
            if not await scraper.login(user, password): return
            posts: List[Post] = []
            if self.target.startswith("#"):
                posts = await scraper.scrape_hashtag(self.target, self.max_posts)
            elif self.target.startswith("@"):
                prof = await scraper.scrape_profile(self.target[1:])
                if prof:
                    _emit("log", f"\nProfile: @{prof.username} – {prof.full_name}")
                    _emit("log", f"Followers: {prof.followers:,}  Posts: {prof.posts_count}")
                posts = await scraper.scrape_profile_posts(self.target[1:], self.max_posts)
            elif self.target.startswith("http"):
                m = re.search(r"instagram\.com/([^/?#]+)", self.target)
                if m:
                    prof = await scraper.scrape_profile(m.group(1))
                    if prof:
                        _emit("log", f"\nProfile: @{prof.username} – {prof.full_name}")
                    posts = await scraper.scrape_profile_posts(m.group(1), self.max_posts)
                else:
                    _emit("log", "Unknown Instagram URL")
                    return
            else:
                posts = await scraper.scrape_hashtag("technology", self.max_posts)
            if posts:
                self._save_results(posts, "instagram")
            else:
                _emit("log", "No posts collected")

    def _save_results(self, posts: List[Post], platform: str):
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        target_clean = re.sub(r'[^a-zA-Z0-9]', '_', self.target) if self.target else "feed"
        json_path = Config.OUTPUT_DIR / f"{platform}_{target_clean}_{ts}.json"
        json_path.write_text(json.dumps([p.to_dict() for p in posts], indent=2, ensure_ascii=False))
        _emit("log", f"{len(posts)} posts saved to {json_path}")
        csv_path = Config.OUTPUT_DIR / f"{platform}_{target_clean}_{ts}.csv"
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            import csv
            w = csv.DictWriter(f, fieldnames=[
                "platform", "post_id", "url", "account", "source_url", "source_type",
                "source_name", "author", "content", "timestamp", "likes", "comments",
                "shares", "media", "screenshot_path", "capture_hash"])
            w.writeheader()
            for p in posts:
                w.writerow({k: p.to_dict().get(k, "") for k in w.fieldnames})
        conn = init_db()
        save_to_db(conn, posts)
        conn.close()
        _emit("log", f"CSV: {csv_path}, DB updated")


# =============================================================================
# CLI
# =============================================================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ARC LANTERN – Facebook/Instagram Collector")
    parser.add_argument("--platform", required=True, choices=["facebook", "instagram"])
    parser.add_argument("--mode", required=True, choices=["login", "warm", "scrape", "topic"])
    parser.add_argument("--target", default="", help="URL, #hashtag, or @username")
    parser.add_argument("--account", required=True, help="Account name (match in credentials.json)")
    parser.add_argument("--headless", action="store_true", help="Run headless (no GUI)")
    parser.add_argument("--max-posts", type=int, default=None, help="Max posts per session")
    args = parser.parse_args()

    if args.headless:
        Config.HEADLESS = True

    setup_dirs()
    app = App(args.platform, args.mode, args.target, args.account, max_posts=args.max_posts)
    asyncio.run(app.run())
