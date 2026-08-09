#!/usr/bin/env python3
"""ARC LANTERN – Page Understanding Scrape.

Visits one Facebook URL and dumps EVERYTHING visible: full-page screenshots,
profile header info, every post container with full text + links + buttons,
the page's link/button inventory, and a DOM outline. Purpose: understand what
Facebook renders so the real scraper can be fixed to capture all data.

Run inside the container:  python page_probe.py <url> [--max-posts N]
"""
import asyncio
import json
import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from playwright.async_api import async_playwright
from camoufox import AsyncCamoufox
from browserforge.fingerprints import Screen

OUT = Path("/home/arc/arc_lantern/output") if Path("/app").exists() else Path(".") / "output"
OUT.mkdir(parents=True, exist_ok=True)


async def main(url: str, max_posts: int = 10):
    print(f"[probe] target: {url}")
    async with AsyncCamoufox(
        headless=True,
        humanize=False,
        geoip=True,
        os=["windows", "macos"],
        screen=Screen(min_width=1280, max_width=1440, min_height=800, max_height=900),
        locale="en-US",
        args=["--disable-webrtc"],
    ) as browser:
        context = await browser.new_context(viewport={"width": 1280, "height": 800})
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(8)

        dump = {"url": url, "title": "", "profile_header": {}, "posts": [], "links": [], "buttons": []}

        try:
            dump["title"] = await page.title()
        except Exception:
            pass

        # ---- Profile header: name, followers, about ----
        try:
            header = await page.evaluate("""() => {
                const out = {};
                // name: og:title or the biggest h1/h2 on the page
                const og = document.querySelector('meta[property="og:title"]');
                if (og) out.name = og.content;
                const h1 = document.querySelector('h1');
                if (h1) out.h1 = (h1.innerText || '').trim().slice(0, 120);
                // follower counts: look for "followers" / "following" text
                const body = document.body.innerText;
                const m = body.match(/([\\d,.]+[KM]?)\\s*(followers|following|likes)\\b/i);
                if (m) out[m[2].toLowerCase()] = m[1];
                // about/intro: commonly in divs with 'intro' or 'about'
                const intro = document.querySelector('[data-pagelet="ProfileTabs"], [data-pagelet="ProfileHeader"], [role="main"]');
                if (intro) out.header_text = (intro.innerText || '').trim().slice(0, 400);
                return out;
            }""")
            dump["profile_header"] = header
            print("[probe] header:", json.dumps(header, ensure_ascii=False)[:300])
        except Exception as e:
            print("[probe] header err:", e)

        # ---- Scroll + collect post containers ----
        seen = set()
        scrolls = 0
        while scrolls < 6 and len(dump["posts"]) < max_posts:
            await page.evaluate("window.scrollBy(0, 900)")
            await asyncio.sleep(2.5)
            scrolls += 1
            try:
                posts = await page.evaluate("""() => {
                    const out = [];
                    const arts = document.querySelectorAll(
                        'div[data-ad-comet-preview], div[data-ft], article, div[role="article"]');
                    for (const a of arts) {
                        const txt = (a.innerText || '').trim();
                        if (!txt || txt.length < 5) continue;
                        // full links in this post
                        const links = [];
                        a.querySelectorAll('a[href]').forEach(l => {
                            const h = l.href;
                            const t = (l.innerText || '').trim();
                            if (h && t && links.length < 15) links.push({href: h.split('?')[0], text: t.slice(0, 60)});
                        });
                        // buttons in this post
                        const btns = [];
                        a.querySelectorAll('[role="button"], button').forEach(b => {
                            const t = (b.innerText || '').trim();
                            const al = b.getAttribute('aria-label') || '';
                            if ((t || al) && btns.length < 12) btns.push({text: t.slice(0, 60), aria: al.slice(0, 60)});
                        });
                        // media images
                        const imgs = [];
                        a.querySelectorAll('img').forEach(im => {
                            const src = im.src || '';
                            const alt = im.alt || '';
                            if (src && !/emoji|icon|profile|avatar/i.test(src) && imgs.length < 8) {
                                imgs.push({src: src.slice(0, 160), alt: alt.slice(0, 80), w: im.naturalWidth, h: im.naturalHeight});
                            }
                        });
                        out.push({text: txt.slice(0, 2000), links, btns, imgs, cls: (a.className||'').toString().slice(0, 60)});
                    }
                    return out;
                }""")
                for p in posts:
                    key = p["text"][:120]
                    if key in seen:
                        continue
                    seen.add(key)
                    dump["posts"].append(p)
            except Exception as e:
                print("[probe] post extract err:", e)
            print(f"[probe] collected {len(dump['posts'])} posts (scroll {scrolls})")

        # ---- Screenshots of the page at top/mid/bottom ----
        for name, y in (("top", 0), ("mid", 2000), ("bottom", 4000)):
            try:
                await page.evaluate(f"window.scrollTo(0, {y})")
                await asyncio.sleep(1.5)
                shot = OUT / f"probe_{name}.png"
                await page.screenshot(path=str(shot), full_page=False)
                print(f"[probe] shot: {shot}")
            except Exception as e:
                print(f"[probe] shot {name} err:", e)

        # ---- All visible links/buttons on the page ----
        try:
            inv = await page.evaluate("""() => {
                const links = {}, btns = {};
                document.querySelectorAll('a[href]').forEach(a => {
                    const t = (a.innerText || '').trim();
                    const h = (a.href || '').split('?')[0];
                    if (t && t.length < 60 && h) {
                        if (!links[h]) links[h] = {count: 0, texts: []};
                        links[h].count++;
                        if (links[h].texts.length < 3) links[h].texts.push(t);
                    }
                });
                document.querySelectorAll('[role="button"], button').forEach(b => {
                    const t = (b.innerText || '').trim() || b.getAttribute('aria-label') || '';
                    if (t && t.length < 60) {
                        if (!btns[t]) btns[t] = 0;
                        btns[t]++;
                    }
                });
                return {links, btns};
            }""")
            dump["links"] = [{"href": k, "count": v["count"], "texts": v["texts"]} for k, v in inv["links"].items()][:60]
            dump["buttons"] = [{"text": k, "count": v} for k, v in inv["btns"].items()][:60]
        except Exception as e:
            print("[probe] inventory err:", e)

        outfile = OUT / "page_probe_result.json"
        outfile.write_text(json.dumps(dump, indent=2, ensure_ascii=False))
        print(f"[probe] saved: {outfile}")
        print(f"[probe] posts: {len(dump['posts'])}, links: {len(dump['links'])}, buttons: {len(dump['buttons'])}")
        await context.close()


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else "https://www.facebook.com/narendramodi"
    maxp = int(sys.argv[2]) if len(sys.argv) > 2 else 10
    asyncio.run(main(url, maxp))
