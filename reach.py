#!/usr/bin/env python3
"""
ARC LANTERN – agent-reach platform manager.

Integrates the agent-reach capability layer (vendored under vendor/agent-reach)
so the dashboard can collect from Twitter/X, Reddit, YouTube, GitHub, Bilibili
and XiaoHongShu through the same SQLite + output pipeline as the built-in
Facebook/Instagram scrapers.

Zero-config channels (run headless in Docker):
  - YouTube   : yt-dlp  --dump-json / --write-sub
  - GitHub    : gh CLI  (public repos, no auth needed for public data)
  - Bilibili  : bili-cli (search / video details, no login)

Login-gated channels (need explicit cookies; surfaced via `doctor`):
  - Twitter   : twitter-cli  (TWITTER_AUTH_TOKEN / TWITTER_CT0)
  - Reddit    : rdt-cli / OpenCLI (reddit_session cookie)
  - XiaoHongShu : xhs-cli / xiaohongshu-mcp (cookie export)
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from app import Post, save_to_db, init_db, _emit

REACH_ROOT = Path(__file__).resolve().parent / "vendor" / "agent-reach"
sys.path.insert(0, str(REACH_ROOT))

# ---------------------------------------------------------------------------
# Platform registry
# ---------------------------------------------------------------------------

#: Platform -> (primary binary, zero-config?, needs_credentials)
PLATFORMS = {
    "twitter":     {"binary": "twitter", "zero_config": False, "creds": ["TWITTER_AUTH_TOKEN", "TWITTER_CT0"]},
    "reddit":      {"binary": "rdt",     "zero_config": False, "creds": ["REDDIT_SESSION"]},
    "youtube":     {"binary": "yt-dlp",  "zero_config": True,  "creds": []},
    "github":      {"binary": "gh",      "zero_config": True,  "creds": ["GH_TOKEN", "GITHUB_TOKEN"]},
    "bilibili":    {"binary": "bili",    "zero_config": True,  "creds": []},
    "xiaohongshu": {"binary": "xhs",     "zero_config": False, "creds": ["XHS_COOKIES"]},
}

#: Platform -> human label
PLATFORM_LABELS = {
    "twitter": "Twitter/X", "reddit": "Reddit", "youtube": "YouTube",
    "github": "GitHub", "bilibili": "Bilibili", "xiaohongshu": "XiaoHongShu",
}


def doctor() -> dict:
    """Probe every agent-reach platform. Returns status map for /api/reach."""
    out = {}
    for plat, info in PLATFORMS.items():
        binary = shutil.which(info["binary"])
        if not binary:
            out[plat] = {"status": "missing", "binary": info["binary"], "hint": ""}
            continue
        # Try to run the tool's --version/--help to confirm it executes.
        try:
            r = subprocess.run(
                [binary, "--version"], capture_output=True, text=True, timeout=10,
                env={**os.environ, **{k: "" for k in info["creds"] if k in os.environ}},
            )
            ok = r.returncode == 0
        except Exception as e:
            ok = False
            r = None
        # Login-gated platforms additionally require credentials.
        creds_ok = all(os.environ.get(k) for k in info["creds"])
        status = "ok" if (ok and (info["zero_config"] or creds_ok)) else ("needs_creds" if ok else "broken")
        out[plat] = {
            "status": status,
            "binary": info["binary"],
            "zero_config": info["zero_config"],
            "creds_ok": creds_ok,
            "hint": "" if status == "ok" else _cred_hint(plat),
        }
    return out


def _cred_hint(plat: str) -> str:
    return {
        "twitter": "Run: agent-reach configure twitter-cookies, then export TWITTER_AUTH_TOKEN and TWITTER_CT0",
        "reddit": "Reddit needs a logged-in session (rdt-cli cookie or OpenCLI on desktop)",
        "xiaohongshu": "XiaoHongShu needs a cookie export (agent-reach configure xhs-cookies)",
    }.get(plat, "")


def _run(cmd: list, timeout: int = 120, env: dict = None) -> str:
    """Run a command, returning combined stdout+stderr (best-effort)."""
    full_env = {**os.environ, **(env or {})}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, env=full_env)
        return (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired as e:
        return (e.stdout or "") + (e.stderr or "") + "\n[timeout]"
    except Exception as e:
        return f"[error] {e}"


# ---------------------------------------------------------------------------
# Channel scrapers -> List[Post]
# ---------------------------------------------------------------------------

def _mkpost(platform: str, source_name: str, source_type: str, source_url: str) -> Post:
    p = Post()
    p.platform = platform
    p.source_name = source_name
    p.source_type = source_type
    p.source_url = source_url
    p.account = "agent-reach"
    p.captured_at = datetime.now(timezone.utc).isoformat()
    return p


def scrape_youtube(url: str, max_posts: int = 30) -> list:
    """yt-dlp --dump-json on a video/channel/playlist URL or ytsearchN:query."""
    posts = []
    target = url.strip()
    if not target or not re.match(r"https?://", target):
        # Treat as a search query
        target = f"ytsearch{max_posts}:{target}"
    out = _run(["yt-dlp", "--dump-json", "--flat-playlist", "--no-warnings", target], timeout=180)
    # yt-dlp emits one JSON object per line (flat playlist) or one big object.
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        if not d.get("id"):
            continue
        p = _mkpost("youtube", d.get("channel", d.get("uploader", "")), "channel",
                    d.get("channel_url", ""))
        p.post_id = d.get("id")
        p.url = d.get("webpage_url", f"https://www.youtube.com/watch?v={d.get('id')}")
        p.author = d.get("uploader") or d.get("channel") or ""
        p.content = d.get("title", "")
        if d.get("description"):
            p.content += "\n\n" + d["description"]
        p.timestamp = d.get("upload_date", "") or d.get("release_date", "")
        p.likes = int(d.get("like_count") or 0)
        p.comments_count = int(d.get("comment_count") or 0)
        p.media = [d["thumbnails"][-1]["url"]] if d.get("thumbnails") else []
        p.hashtags = re.findall(r"#(\w+)", p.content)
        p.capture_hash = f"yt:{d.get('id')}"
        posts.append(p)
        if len(posts) >= max_posts:
            break
    return posts


def scrape_github(url: str, max_posts: int = 30) -> list:
    """gh repo view / issue list for a repo or issue URL."""
    posts = []
    target = url.strip()
    m = re.search(r"github\.com/([^/]+/[^/?#]+)", target)
    if not m:
        return []
    repo = m.group(1).rstrip("/")
    _emit("log", f"[github] reading {repo}")
    # Repo metadata as one "post"
    out = _run(["gh", "repo", "view", repo, "--json", "name,description,url,stargazerCount,forkCount,updatedAt,primaryLanguage"], timeout=60)
    try:
        d = json.loads(out.splitlines()[-1] if out.splitlines() else "{}")
        if d.get("name"):
            p = _mkpost("github", repo, "repo", f"https://github.com/{repo}")
            p.post_id = d.get("name")
            p.url = d.get("url", f"https://github.com/{repo}")
            p.author = repo.split("/")[0]
            p.content = d.get("description") or ""
            p.timestamp = (d.get("updatedAt") or "")[:10]
            p.likes = int(d.get("stargazerCount") or 0)  # stars as likes
            p.comments_count = int(d.get("forkCount") or 0)  # forks as comments
            p.hashtags = [d.get("primaryLanguage", {}).get("name", "")] if d.get("primaryLanguage") else []
            p.capture_hash = f"gh:{repo}"
            posts.append(p)
    except Exception as e:
        _emit("log", f"[github] repo view error: {e}")
    # Recent issues as posts
    out = _run(["gh", "issue", "list", "-R", repo, "--state", "open", "--limit", str(max_posts),
                "--json", "number,title,url,createdAt,comments,reactions"], timeout=60)
    try:
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith("["):
                continue
            try:
                issues = json.loads(line)
            except Exception:
                continue
            for it in issues:
                p = _mkpost("github", repo, "repo", f"https://github.com/{repo}")
                p.post_id = f"issue-{it.get('number')}"
                p.url = it.get("url")
                p.author = ""
                p.content = f"#{it.get('number')} {it.get('title', '')}"
                p.timestamp = (it.get("createdAt") or "")[:10]
                p.comments_count = int(it.get("comments") or 0)
                p.capture_hash = f"gh:{repo}:issue:{it.get('number')}"
                posts.append(p)
                if len(posts) >= max_posts:
                    break
            break
    except Exception:
        pass
    return posts


def scrape_bilibili(url: str, max_posts: int = 30) -> list:
    """bili-cli video detail / search."""
    posts = []
    target = url.strip()
    bv = ""
    m = re.search(r"(BV[0-9A-Za-z]{10})", target)
    if m:
        bv = m.group(1)
    if bv:
        out = _run(["bili", "video", bv, "--json"], timeout=60)
        try:
            d = json.loads(out)
        except Exception:
            d = None
        if d and d.get("bvid"):
            p = _mkpost("bilibili", d.get("owner", {}).get("name", ""), "video",
                        f"https://www.bilibili.com/video/{bv}")
            p.post_id = bv
            p.url = f"https://www.bilibili.com/video/{bv}"
            p.author = d.get("owner", {}).get("name", "")
            p.content = d.get("title", "")
            if d.get("desc"):
                p.content += "\n\n" + d["desc"]
            p.timestamp = d.get("pubdate", "")
            p.likes = int(d.get("stat", {}).get("like", 0))
            p.comments_count = int(d.get("stat", {}).get("reply", 0))
            p.shares = int(d.get("stat", {}).get("share", 0))
            p.media = [d.get("pic", "")] if d.get("pic") else []
            p.hashtags = re.findall(r"#(\w+)", p.content)
            p.capture_hash = f"bili:{bv}"
            posts.append(p)
    else:
        out = _run(["bili", "search", target, "--type", "video", "--json", "-n", str(max_posts)], timeout=60)
        try:
            data = json.loads(out)
        except Exception:
            data = None
        for item in (data.get("result") if isinstance(data, dict) else data) or []:
            bvid = item.get("bvid")
            if not bvid:
                continue
            p = _mkpost("bilibili", item.get("author", ""), "video",
                        f"https://www.bilibili.com/video/{bvid}")
            p.post_id = bvid
            p.url = f"https://www.bilibili.com/video/{bvid}"
            p.author = item.get("author", "")
            p.content = item.get("title", "").replace("<em class=\"keyword\">", "").replace("</em>", "")
            p.timestamp = str(item.get("pubdate", ""))
            p.likes = int(item.get("like", 0))
            p.comments_count = int(item.get("review", 0))
            p.capture_hash = f"bili:{bvid}"
            posts.append(p)
            if len(posts) >= max_posts:
                break
    return posts


def scrape_twitter(url: str, max_posts: int = 30) -> list:
    """twitter-cli user-posts / tweet / search."""
    posts = []
    if not (os.environ.get("TWITTER_AUTH_TOKEN") and os.environ.get("TWITTER_CT0")):
        _emit("log", "[twitter] missing TWITTER_AUTH_TOKEN / TWITTER_CT0 – run agent-reach configure twitter-cookies")
        return []
    target = url.strip()
    m = re.search(r"(?:twitter\.com|x\.com)/([^/?#]+)", target)
    username = m.group(1) if m else (target.lstrip("@") if target.startswith("@") else "")
    if username:
        out = _run(["twitter", "user-posts", f"@{username}", "-n", str(max_posts), "--json"], timeout=120)
    else:
        out = _run(["twitter", "search", target, "-n", str(max_posts), "--json"], timeout=120)
    try:
        data = json.loads(out)
    except Exception:
        data = None
    tweets = data if isinstance(data, list) else (data.get("tweets") or data.get("data") or [])
    for t in tweets or []:
        if not isinstance(t, dict):
            continue
        p = _mkpost("twitter", username or (t.get("author") or {}).get("username", ""), "profile",
                    f"https://x.com/{username}" if username else "")
        p.post_id = t.get("id") or t.get("id_str")
        p.url = f"https://x.com/{username or (t.get('author') or {}).get('username', '')}/status/{p.post_id}"
        p.author = (t.get("author") or {}).get("name", "") or t.get("user", {}).get("name", "")
        p.content = t.get("text") or t.get("full_text") or ""
        p.timestamp = t.get("created_at", "")
        p.likes = int(t.get("like_count") or t.get("favorite_count") or 0)
        p.comments_count = int(t.get("reply_count") or 0)
        p.shares = int(t.get("retweet_count") or 0)
        p.hashtags = re.findall(r"#(\w+)", p.content)
        p.capture_hash = f"tw:{p.post_id}"
        posts.append(p)
        if len(posts) >= max_posts:
            break
    return posts


def scrape_reddit(url: str, max_posts: int = 30) -> list:
    """rdt-cli subreddit / search (requires login)."""
    posts = []
    target = url.strip()
    m = re.search(r"reddit\.com/r/([^/?#]+)", target)
    sub = m.group(1) if m else (target.lstrip("/") if "/" not in target.lstrip("/") else "")
    if sub:
        out = _run(["rdt", "sub", sub, "--limit", str(max_posts), "--json"], timeout=120)
    else:
        out = _run(["rdt", "search", target, "--limit", str(max_posts), "--json"], timeout=120)
    try:
        data = json.loads(out)
    except Exception:
        data = None
    children = data if isinstance(data, list) else (data.get("children") or data.get("data") or [])
    for it in children or []:
        d = it.get("data") if isinstance(it, dict) and "data" in it else it
        if not isinstance(d, dict) or not d.get("id"):
            continue
        p = _mkpost("reddit", sub or d.get("subreddit", ""), "subreddit",
                    f"https://www.reddit.com/r/{sub}" if sub else "")
        p.post_id = d.get("id")
        p.url = f"https://www.reddit.com{d.get('permalink', '')}"
        p.author = d.get("author", "")
        p.content = d.get("title", "")
        if d.get("selftext"):
            p.content += "\n\n" + d["selftext"]
        p.timestamp = datetime.fromtimestamp(int(d.get("created_utc", 0)), tz=timezone.utc).isoformat() if d.get("created_utc") else ""
        p.likes = int(d.get("score") or 0)
        p.comments_count = int(d.get("num_comments") or 0)
        p.hashtags = re.findall(r"#(\w+)", p.content)
        p.capture_hash = f"rd:{d.get('id')}"
        posts.append(p)
        if len(posts) >= max_posts:
            break
    return posts


def scrape_xiaohongshu(url: str, max_posts: int = 30) -> list:
    """xhs-cli search / read (requires cookie)."""
    posts = []
    if not os.environ.get("XHS_COOKIES"):
        _emit("log", "[xhs] missing XHS_COOKIES – run agent-reach configure xhs-cookies")
        return []
    target = url.strip()
    m = re.search(r"xiaohongshu\.com/explore/([0-9a-f]+)", target)
    note_id = m.group(1) if m else ""
    if note_id:
        out = _run(["xhs", "read", note_id], timeout=60)
    else:
        out = _run(["xhs", "search", target, "--limit", str(max_posts)], timeout=60)
    try:
        data = json.loads(out)
    except Exception:
        data = None
    notes = data if isinstance(data, list) else (data.get("notes") or data.get("data") or [])
    for n in notes or []:
        if not isinstance(n, dict) or not n.get("id"):
            continue
        p = _mkpost("xiaohongshu", n.get("user", {}).get("nickname", "") or n.get("author", ""),
                    "note", f"https://www.xiaohongshu.com/explore/{n.get('id')}")
        p.post_id = n.get("id")
        p.url = f"https://www.xiaohongshu.com/explore/{n.get('id')}"
        p.author = n.get("user", {}).get("nickname", "") or n.get("author", "")
        p.content = n.get("desc") or n.get("content") or n.get("title") or ""
        p.timestamp = str(n.get("time", ""))
        p.likes = int(n.get("liked_count") or 0)
        p.comments_count = int(n.get("comment_count") or 0)
        p.media = n.get("images") or []
        p.hashtags = re.findall(r"#(\w+)", p.content)
        p.capture_hash = f"xhs:{n.get('id')}"
        posts.append(p)
        if len(posts) >= max_posts:
            break
    return posts


SCRAPERS = {
    "twitter": scrape_twitter, "reddit": scrape_reddit, "youtube": scrape_youtube,
    "github": scrape_github, "bilibili": scrape_bilibili, "xiaohongshu": scrape_xiaohongshu,
}


def run_reach(platform: str, target: str, max_posts: int = 30) -> int:
    """Run an agent-reach scrape synchronously. Returns number of posts saved."""
    scraper = SCRAPERS.get(platform)
    if not scraper:
        _emit("log", f"[reach] unsupported platform {platform}")
        return 0
    _emit("log", f"[reach] {PLATFORM_LABELS.get(platform, platform)}: {target or '(default)'}")
    try:
        posts = scraper(target or "", max_posts)
    except Exception as e:
        _emit("log", f"[reach] {platform} error: {e}")
        return 0
    if not posts:
        _emit("log", f"[reach] {platform} – no posts collected")
        return 0
    for p in posts:
        if not p.capture_hash:
            p.capture_hash = f"{platform}:{p.post_id}"
    conn = init_db()
    save_to_db(conn, posts)
    conn.close()
    _emit("log", f"[reach] {len(posts)} {platform} posts saved")
    return len(posts)


if __name__ == "__main__":
    # CLI: python reach.py <platform> [target] [--max-posts N]
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("platform", choices=list(PLATFORMS))
    parser.add_argument("target", nargs="?", default="")
    parser.add_argument("--max-posts", type=int, default=30)
    args = parser.parse_args()
    n = run_reach(args.platform, args.target, args.max_posts)
    print(f"saved {n} posts")
