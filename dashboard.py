#!/usr/bin/env python3
"""
ARC LANTERN – Control Dashboard
Flask web UI to start/stop collect jobs, stream live logs, and browse
captured posts (SQLite) and output files.

Run: python dashboard.py  (or the docker entrypoint runs this)
"""

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_from_directory, Response
from flask_cors import CORS

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import (Config, setup_dirs, init_db, save_to_db, load_creds,
                 Post, Profile, App as ScraperApp)

BASE = Config.BASE_DIR
setup_dirs()

# ---------------------------------------------------------------------------
# Multi-instance orchestration
# ---------------------------------------------------------------------------
# PEER_URL: HTTP base of the peer dashboard (compose service name works in
# Docker networking, e.g. "http://arc-lantern-2:8080"). Empty = standalone.
PEER_URL = os.environ.get("ARC_PEER_URL", "").rstrip("/")
PEER_NAME = os.environ.get("ARC_PEER_NAME", "peer1")
# A local job id prefix is not needed (uuid is global), but peers must be
# addressable: route by which instance owns the job.
import urllib.request
import urllib.error


def _peer_http(method: str, path: str, payload: dict = None, timeout: float = 10.0):
    """HTTP helper to talk to the peer dashboard API."""
    if not PEER_URL:
        return None
    url = f"{PEER_URL}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode()
            return json.loads(body) if body else None
    except Exception:
        return None


def peer_jobs():
    """Fetch the peer's job list; None if unreachable."""
    return _peer_http("GET", "/api/jobs")


def peer_job(job_id: str):
    return _peer_http("GET", f"/api/jobs/{job_id}")


def peer_start(payload: dict):
    return _peer_http("POST", "/api/jobs", payload, timeout=15)


def peer_stop(job_id: str):
    return _peer_http("POST", f"/api/jobs/{job_id}/stop", {})


def peer_2fa(job_id: str, code: str):
    return _peer_http("POST", f"/api/jobs/{job_id}/2fa", {"code": code})


def peer_health():
    return _peer_http("GET", "/api/health")


app = Flask(__name__, static_folder="static", template_folder="templates")
CORS(app)

# agent-reach integration (Twitter/Reddit/YouTube/GitHub/Bilibili/XiaoHongShu)
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import reach
except Exception as _e:
    reach = None

# ---------------------------------------------------------------------------
# Defense profiles – official Israeli defense / security / gov accounts
# ---------------------------------------------------------------------------
DEFENSE_PROFILES = [
    {"name": "Israel Ministry of Defense", "handle": "IsraelMOD",
     "url": "https://www.facebook.com/IsraelMOD", "type": "profile"},
    {"name": "Israel Defense Forces (IDF)", "handle": "idfonline",
     "url": "https://www.facebook.com/idfonline", "type": "profile"},
    {"name": "Israel Ministry of Foreign Affairs", "handle": "IsraelMFA",
     "url": "https://www.facebook.com/IsraelMFA", "type": "profile"},
    {"name": "Israel Police", "handle": "israelpolice",
     "url": "https://www.facebook.com/israelpolice", "type": "profile"},
    {"name": "Prime Minister of Israel", "handle": "IsraeliPM",
     "url": "https://www.facebook.com/IsraeliPM", "type": "profile"},
    {"name": "Israel Government Press Office", "handle": "IsraeliGPO",
     "url": "https://www.facebook.com/IsraeliGPO", "type": "profile"},
]

# ---------------------------------------------------------------------------
# In-process job registry
# ---------------------------------------------------------------------------
JOBS: dict = {}
JOBS_LOCK = threading.Lock()
# job_id -> list of child procs (Popen) running the scraper
JOB_PROCS: dict = {}
PROCS_LOCK = threading.Lock()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _parse_progress(message: str):
    m = re.search(r"(\d+)\s*/\s*(\d+)", message)
    if m:
        return int(m.group(1))
    return None


def create_job(job_id: str, meta: dict):
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "running",
            "phase": "starting",
            "log": [],
            "events": [],
            "started_at": now_iso(),
            "finished_at": None,
            "posts_collected": 0,
            "error": None,
            **meta,
        }


def emit_job_event(job_id: str, event: str, message: str):
    """Called from app.py to stream job events (also used in-process)."""
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if not j:
            return
        entry = {"t": time.time(), "event": event, "message": message}
        j["events"].append(entry)
        if event in ("log", "captcha"):
            j["log"].append(f"[{time.strftime('%H:%M:%S')}] {message}")
        if event == "progress":
            n = _parse_progress(message)
            if n is not None:
                j["posts_collected"] = n
        j["events"] = j["events"][-500:]
        j["log"] = j["log"][-1000:]


def set_status(job_id: str, status: str, phase: str = None, error: str = None):
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if not j:
            return
        j["status"] = status
        if phase:
            j["phase"] = phase
        if error:
            j["error"] = error
        if status in ("done", "failed", "stopped"):
            j["finished_at"] = now_iso()


def run_job_worker(job_id: str, args: list):
    """Run the scraper in a subprocess, streaming events back to the registry."""
    proc = None
    try:
        env = os.environ.copy()
        env["ARC_JOB_ID"] = job_id
        proc = subprocess.Popen(
            [sys.executable, "-u", "app.py", *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            cwd=str(Path(__file__).resolve().parent), env=env,
        )
        with PROCS_LOCK:
            JOB_PROCS.setdefault(job_id, []).append(proc)
        for line in proc.stdout:
            line = line.rstrip("\n")
            if not line:
                continue
            emit_job_event(job_id, "log", line)
            m = re.search(r"(\d+)\s+posts? saved to", line)
            if m:
                with JOBS_LOCK:
                    if job_id in JOBS:
                        JOBS[job_id]["posts_collected"] = int(m.group(1))
        proc.wait()
        code = proc.returncode
        with JOBS_LOCK:
            j = JOBS.get(job_id)
            if j and j["status"] == "running":
                j["status"] = "done" if code == 0 else "failed"
                if code != 0:
                    j["error"] = f"scraper exited with code {code}"
                j["finished_at"] = now_iso()
    except Exception as e:
        set_status(job_id, "failed", error=str(e))
    finally:
        with PROCS_LOCK:
            if job_id in JOB_PROCS:
                JOB_PROCS[job_id] = [p for p in JOB_PROCS[job_id] if p is not proc]
                if not JOB_PROCS[job_id]:
                    JOB_PROCS.pop(job_id, None)


REACH_PLATFORMS = {"twitter", "reddit", "youtube", "github", "bilibili", "xiaohongshu"}


def run_reach_worker(job_id: str, platform: str, target: str, max_posts: int):
    """Run an agent-reach scrape in-process (reach.py functions are sync)."""
    try:
        if reach is None:
            set_status(job_id, "failed", error="agent-reach integration not available")
            return
        set_status(job_id, "running", phase="scraping")
        n = reach.run_reach(platform, target or "", max_posts)
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id]["posts_collected"] = n
        set_status(job_id, "done" if n else "failed",
                   error=None if n else "no posts collected")
    except Exception as e:
        set_status(job_id, "failed", error=str(e))


def start_job(payload: dict) -> dict:
    platform = payload.get("platform", "facebook")
    mode = payload.get("mode", "scrape")
    target = (payload.get("target") or "").strip()
    account = payload.get("account") or "default"
    max_posts = int(payload.get("max_posts", Config.MAX_POSTS_PER_SESSION))

    job_id = uuid.uuid4().hex[:8]
    meta = {
        "platform": platform, "mode": mode, "target": target,
        "account": account, "max_posts": max_posts,
    }
    create_job(job_id, meta)

    if platform in REACH_PLATFORMS:
        t = threading.Thread(target=run_reach_worker,
                             args=(job_id, platform, target, max_posts),
                             daemon=True)
        t.start()
        return {"job_id": job_id, **meta}

    args = ["--platform", platform, "--mode", mode, "--account", account]
    if target:
        args += ["--target", target]
    args += ["--max-posts", str(max_posts)]
    # NOTE: no --headless – jobs render on the Xvfb display so CAPTCHAs and
    # 2FA checkpoints can be solved by hand via VNC (:5900 / :5901).

    t = threading.Thread(target=run_job_worker, args=(job_id, args), daemon=True)
    t.start()
    return {"job_id": job_id, **meta}


def stop_job(job_id: str) -> bool:
    stopped = False
    with PROCS_LOCK:
        procs = list(JOB_PROCS.get(job_id, []))
    for p in procs:
        try:
            p.terminate()
            stopped = True
        except Exception:
            pass
    set_status(job_id, "stopped", phase="stopped")
    return stopped


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "time": now_iso()})


@app.route("/api/instances")
def instances():
    """List reachable dashboard instances for job routing."""
    local = {
        "name": os.environ.get("ARC_INSTANCE", "local"),
        "label": f"Instance {os.environ.get('ARC_INSTANCE', 'local')} ({request.host.split(':')[0]}:{request.host.split(':')[-1]})",
        "reachable": True,
        "health": "ok",
    }
    out = [local]
    if PEER_URL:
        ph = peer_health()
        out.append({
            "name": PEER_NAME,
            "label": f"Instance {PEER_NAME} ({PEER_URL})",
            "reachable": ph is not None,
            "health": ph.get("status") if ph else "unreachable",
        })
    return jsonify({"instances": out})


@app.route("/api/jobs", methods=["GET"])
def list_jobs():
    with JOBS_LOCK:
        jobs = list(JOBS.values())
    # Tag local jobs with their instance
    for j in jobs:
        j["instance"] = os.environ.get("ARC_INSTANCE", "local")
    # Merge peer jobs (prefixed with their instance name)
    pj = peer_jobs()
    if isinstance(pj, list):
        for j in pj:
            j["instance"] = PEER_NAME
            jobs.append(j)
    jobs.sort(key=lambda j: j.get("started_at", ""), reverse=True)
    return jsonify(jobs)


@app.route("/api/jobs/<job_id>", methods=["GET"])
def get_job(job_id: str):
    with JOBS_LOCK:
        j = JOBS.get(job_id)
    if j:
        j["instance"] = os.environ.get("ARC_INSTANCE", "local")
        return jsonify(j)
    pj = peer_job(job_id)
    # A valid peer job is any dict that isn't the peer's "not found" response.
    if pj and pj.get("error") != "job not found":
        pj["instance"] = PEER_NAME
        return jsonify(pj)
    return jsonify({"error": "job not found"}), 404


@app.route("/api/jobs", methods=["POST"])
def create_job_route():
    payload = request.get_json(silent=True) or {}
    mode = payload.get("mode", "scrape")
    if mode not in ("login", "warm", "scrape", "topic"):
        return jsonify({"error": f"invalid mode {mode}"}), 400
    platforms = {"facebook", "instagram"} | REACH_PLATFORMS
    if payload.get("platform", "facebook") not in platforms:
        return jsonify({"error": "invalid platform"}), 400
    # Route to the peer if requested
    target_inst = payload.pop("instance", None) or os.environ.get("ARC_DEFAULT_INSTANCE", "local")
    if target_inst == PEER_NAME:
        res = peer_start(payload)
        if not res:
            return jsonify({"error": f"peer {PEER_NAME} unreachable"}), 502
        res["instance"] = PEER_NAME
        return jsonify(res), 202
    return jsonify(start_job(payload)), 202


@app.route("/api/reach", methods=["GET"])
def reach_status():
    """agent-reach platform availability (doctor)."""
    if reach is None:
        return jsonify({"error": "agent-reach integration not available"}), 500
    return jsonify({"platforms": reach.doctor(), "labels": reach.PLATFORM_LABELS})


@app.route("/api/reach/doctor", methods=["GET"])
def reach_doctor_route():
    """Run agent-reach's own doctor (probe every channel) if installed."""
    if reach is None:
        return jsonify({"error": "agent-reach integration not available"}), 500
    try:
        import subprocess
        r = subprocess.run([sys.executable, "-m", "agent_reach.cli", "doctor"],
                           capture_output=True, text=True, timeout=60)
        return jsonify({"ok": r.returncode == 0, "output": (r.stdout or r.stderr)[-4000:]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/jobs/<job_id>/stop", methods=["POST"])
def stop_job_route(job_id: str):
    with JOBS_LOCK:
        local = job_id in JOBS
    if local:
        return jsonify({"stopped": stop_job(job_id)})
    res = peer_stop(job_id)
    if res is not None:
        return jsonify(res)
    return jsonify({"stopped": False}), 404


@app.route("/api/jobs/<job_id>/2fa", methods=["POST"])
def submit_2fa(job_id: str):
    """Submit a 2FA code for a running job. The scraper polls a code file
    written here (BASE/2fa_<account>.txt) and fills it into the checkpoint."""
    payload = request.get_json(silent=True) or {}
    code = str(payload.get("code", "")).strip()
    if not re.fullmatch(r"\d{5,6}", code):
        return jsonify({"error": "code must be 5-6 digits"}), 400
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if j:
            account = j.get("account", "")
            if not account:
                return jsonify({"error": "job has no account"}), 400
            try:
                code_file = BASE / f"2fa_{account}.txt"
                code_file.write_text(code)
            except Exception as e:
                return jsonify({"error": str(e)}), 500
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id]["log"].append(f"[{time.strftime('%H:%M:%S')}] 2FA code submitted")
            return jsonify({"ok": True, "account": account})
    # Not local – forward to the peer
    res = peer_2fa(job_id, code)
    if res is not None:
        return jsonify(res)
    return jsonify({"error": "job not found"}), 404


@app.route("/api/jobs/<job_id>/stream")
def stream_job(job_id: str):
    def gen():
        # Peer jobs: proxy the peer's own SSE stream line-by-line.
        if PEER_URL and job_id not in JOBS:
            url = f"{PEER_URL}/api/jobs/{job_id}/stream"
            try:
                import urllib.request
                req = urllib.request.Request(url)
                with urllib.request.urlopen(req, timeout=15) as resp:
                    for raw in resp:
                        line = raw.decode("utf-8", errors="replace")
                        yield line
            except Exception:
                yield "data: {\"event\":\"error\",\"message\":\"peer stream unavailable\"}\n\n"
            return
        last = 0.0
        with JOBS_LOCK:
            if job_id not in JOBS:
                yield "data: {\"error\":\"not found\"}\n\n"
                return
        while True:
            with JOBS_LOCK:
                j = JOBS.get(job_id)
                if not j:
                    break
                events = [e for e in j["events"] if e["t"] > last]
                status = j["status"]
            for e in events:
                last = e["t"]
                yield f"data: {json.dumps(e, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'event': 'ping', 'status': status}, ensure_ascii=False)}\n\n"
            if status in ("done", "failed", "stopped"):
                break
            time.sleep(1.0)
    return Response(gen(), mimetype="text/event-stream")


@app.route("/api/posts", methods=["GET"])
def list_posts():
    platform = request.args.get("platform")
    source_type = request.args.get("source_type")
    source_name = request.args.get("source_name")
    account = request.args.get("account")
    author = request.args.get("author")
    q = request.args.get("q")
    group_by = request.args.get("group_by")
    limit = min(int(request.args.get("limit", 500)), 1000)
    conn = init_db()
    cols = ["id", "capture_hash", "platform", "post_id", "url", "author", "account",
            "source_url", "source_type", "source_name", "content", "timestamp",
            "likes", "comments", "shares", "screenshot_path", "captured_at",
            "media", "hashtags"]

    if group_by == "source":
        qs = ("SELECT source_name, source_type, source_url, COUNT(*) as cnt, "
              "COALESCE(SUM(likes), 0) as tot_likes, "
              "COALESCE(SUM(comments), 0) as tot_comments, "
              "COALESCE(SUM(shares), 0) as tot_shares, "
              "MAX(captured_at) as last, MAX(id) as last_id "
              "FROM posts WHERE 1=1")
        params = []
        for col, val in (("platform", platform), ("account", account),
                         ("source_type", source_type), ("source_name", source_name),
                         ("author", author)):
            if val:
                qs += f" AND {col} = ?"
                params.append(val)
        if q:
            qs += " AND (content LIKE ? OR source_name LIKE ? OR author LIKE ?)"
            like = f"%{q}%"
            params += [like, like, like]
        qs += " GROUP BY source_name, source_type, source_url ORDER BY cnt DESC"
        rows = conn.execute(qs, params).fetchall()
        conn.close()
        out = [{"source_name": r[0], "source_type": r[1], "source_url": r[2],
                "count": r[3], "likes": r[4], "comments": r[5], "shares": r[6],
                "last": r[7], "last_id": r[8]} for r in rows]
        return jsonify(out)

    if group_by == "author":
        qs = ("SELECT author, COUNT(*) as cnt, MAX(captured_at) as last FROM posts WHERE 1=1")
        params = []
        for col, val in (("platform", platform), ("account", account),
                         ("source_type", source_type), ("source_name", source_name)):
            if val:
                qs += f" AND {col} = ?"
                params.append(val)
        if q:
            qs += " AND (content LIKE ? OR author LIKE ?)"
            like = f"%{q}%"
            params += [like, like]
        qs += " GROUP BY author ORDER BY cnt DESC"
        rows = conn.execute(qs, params).fetchall()
        conn.close()
        out = [{"author": r[0], "count": r[1], "last": r[2]} for r in rows]
        return jsonify(out)

    q_sel = ("SELECT id, capture_hash, platform, post_id, url, author, account, "
             "source_url, source_type, source_name, content, timestamp, likes, "
             "comments, shares, screenshot_path, captured_at, media, hashtags FROM posts WHERE 1=1")
    params = []
    for col, val in (("platform", platform), ("account", account),
                     ("source_type", source_type), ("source_name", source_name),
                     ("author", author)):
        if val:
            q_sel += f" AND {col} = ?"
            params.append(val)
    if q:
        q_sel += " AND (content LIKE ? OR author LIKE ? OR source_name LIKE ? OR hashtags LIKE ?)"
        like = f"%{q}%"
        params += [like, like, like, like]
    q_sel += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(q_sel, params).fetchall()
    conn.close()
    return jsonify([dict(zip(cols, r)) for r in rows])


@app.route("/api/posts/<int:post_id>", methods=["GET"])
def get_post(post_id: int):
    conn = init_db()
    cols = ["id", "capture_hash", "platform", "post_id", "url", "author", "account",
            "source_url", "source_type", "source_name", "content", "timestamp",
            "likes", "comments", "shares", "screenshot_path", "captured_at",
            "media", "hashtags", "location", "raw_json",
            "comments_text", "comments_shot_path", "videos"]
    row = conn.execute(
        f"SELECT {', '.join(cols)} FROM posts WHERE id = ?", (post_id,)).fetchone()
    if not row:
        conn.close()
        return jsonify({"error": "post not found"}), 404
    d = dict(zip(cols, row))
    # Parse JSON columns for the frontend
    for col in ("media", "hashtags", "comments_text", "videos"):
        try:
            d[col] = json.loads(d[col] or "[]")
        except Exception:
            d[col] = []
    # Attach the source profile detail if we have it (name, followers, etc.)
    try:
        prof = conn.execute(
            "SELECT full_name, username, bio, followers, following, posts_count, "
            "verified, pic, captured_at FROM profiles "
            "WHERE platform = ? AND (username = ? OR full_name = ?) LIMIT 1",
            (d.get("platform", ""), d.get("source_name", ""), d.get("source_name", ""))).fetchone()
        if prof:
            d["profile"] = {
                "full_name": prof[0], "username": prof[1], "bio": prof[2],
                "followers": prof[3], "following": prof[4], "posts_count": prof[5],
                "verified": bool(prof[6]), "pic": prof[7], "captured_at": prof[8],
            }
    except Exception:
        pass
    conn.close()
    return jsonify(d)


@app.route("/api/sources", methods=["GET"])
def list_sources():
    """Distinct sources (profiles/pages/groups/hashtags) with post counts."""
    platform = request.args.get("platform")
    conn = init_db()
    q = ("SELECT source_name, source_type, source_url, account, COUNT(*) as cnt "
         "FROM posts WHERE 1=1")
    params = []
    if platform:
        q += " AND platform = ?"
        params.append(platform)
    q += " GROUP BY source_name, source_type, source_url, account ORDER BY cnt DESC"
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return jsonify([{"source_name": r[0], "source_type": r[1], "source_url": r[2],
                     "account": r[3], "count": r[4]} for r in rows])


@app.route("/api/accounts", methods=["GET"])
def list_accounts():
    """Distinct scrape accounts with counts (view data by account)."""
    conn = init_db()
    rows = conn.execute(
        "SELECT account, platform, COUNT(*) as cnt FROM posts "
        "GROUP BY account, platform ORDER BY cnt DESC").fetchall()
    conn.close()
    return jsonify([{"account": r[0], "platform": r[1], "count": r[2]} for r in rows])


@app.route("/api/stats", methods=["GET"])
def stats():
    conn = init_db()
    total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    fb = conn.execute("SELECT COUNT(*) FROM posts WHERE platform='facebook'").fetchone()[0]
    ig = conn.execute("SELECT COUNT(*) FROM posts WHERE platform='instagram'").fetchone()[0]
    conn.close()
    files = []
    for f in sorted(Config.OUTPUT_DIR.glob("*"))[-50:]:
        files.append({"name": f.name, "size": f.stat().st_size, "mtime": f.stat().st_mtime})
    return jsonify({
        "total_posts": total, "facebook_posts": fb, "instagram_posts": ig,
        "output_files": files,
    })


@app.route("/api/defense-profiles", methods=["GET"])
def defense_profiles():
    return jsonify(DEFENSE_PROFILES)


@app.route("/api/config", methods=["GET"])
def get_config():
    return jsonify({
        "max_posts": Config.MAX_POSTS_PER_SESSION,
        "max_scrolls": Config.MAX_SCROLL_ATTEMPTS,
        "warm_minutes": Config.SESSION_WARM_MIN,
        "topic": {
            "accounts": Config.TOPIC_ACCOUNTS,
            "account_posts": Config.TOPIC_ACCOUNT_POSTS,
            "hashtag_posts": Config.TOPIC_HASHTAG_POSTS,
        },
        "targets": {
            "facebook_page": "https://www.facebook.com/IsraelMOD",
            "facebook_group": "https://mbasic.facebook.com/groups/139472307650244",
        },
        "accounts": {
            "facebook": list(load_creds().get("facebook", {}).keys()),
            "instagram": list(load_creds().get("instagram", {}).keys()),
        },
        "defense_profiles": DEFENSE_PROFILES,
    })


@app.route("/api/output/<path:filename>")
def serve_output(filename: str):
    return send_from_directory(str(Config.OUTPUT_DIR), filename)


@app.route("/api/screenshots/<path:filename>")
def serve_screenshot(filename: str):
    return send_from_directory(str(Config.SCREENSHOTS_DIR), filename)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    port = int(os.environ.get("ARC_PORT", "8080"))
    print(f"[dashboard] ARC LANTERN dashboard on http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
