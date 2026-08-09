/* ARC LANTERN dashboard frontend */
const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));
const api = (path, opts) => fetch(path, opts).then((r) => r.json());

let activeJob = null;
let evtSource = null;
let filters = {
  platform: "",
  source_type: "",
  source_name: "",
  author: "",
  account: "",
  q: "",
  view: "tree",   // default: Data Per Site (profile/group root -> posts)
};
let accountsCache = [];

function qs() {
  const p = new URLSearchParams();
  if (filters.platform) p.set("platform", filters.platform);
  if (filters.source_type) p.set("source_type", filters.source_type);
  if (filters.account) p.set("account", filters.account);
  if (filters.source_name) p.set("source_name", filters.source_name);
  if (filters.author) p.set("author", filters.author);
  if (filters.q) p.set("q", filters.q);
  if (filters.view === "sources") p.set("group_by", "source");
  if (filters.view === "authors") p.set("group_by", "author");
  p.set("limit", "500");
  return p.toString();
}

async function refreshStats() {
  const s = await api("/api/stats");
  $("#st_total").textContent = s.total_posts;
  $("#st_fb").textContent = s.facebook_posts;
  $("#st_ig").textContent = s.instagram_posts;
  const running = await api("/api/jobs");
  const n = running.filter((j) => j.status === "running").length;
  $("#st_running").textContent = n;
  renderFiles(s.output_files);
}

async function refreshPosts() {
  const data = await api(`/api/posts?${qs()}`);
  const tbody = $("#posts tbody");
  const srcList = $("#source-list");
  const tree = $("#profile-tree");
  const table = $("#posts");

  if (filters.view === "tree") {
    // DATA PER SITE table: one row per source (site) with aggregated stats,
    // expandable to show every post (full caption, post URL, inline screenshot).
    table.hidden = true;
    srcList.hidden = true;
    tree.hidden = false;
    $("#post-count").textContent = "";
    const sites = await api(`/api/posts?${qs()}&group_by=source&limit=500`);
    tree.innerHTML = "";
    const siteTable = document.createElement("table");
    siteTable.className = "site-table";
    siteTable.innerHTML = `
      <thead><tr>
        <th class="site-toggle-col"></th>
        <th>SITE</th>
        <th class="num">POSTS</th>
        <th class="num">LIKES</th>
        <th class="num">COMMENTS</th>
        <th class="num">NEWEST</th>
      </tr></thead>
      <tbody></tbody>`;
    const tbody = siteTable.querySelector("tbody");

    for (const site of sites) {
      if (!site.source_name) continue; // skip untagged/legacy rows
      const tr = document.createElement("tr");
      tr.className = "site-row";
      tr.innerHTML = `
        <td class="site-toggle-col"><span class="tree-caret">▶</span></td>
        <td>
          <span class="tag">${escapeHtml(site.source_type || "profile")}</span>
          <b class="site-name">${escapeHtml(site.source_name)}</b>
          ${site.source_url ? `<a href="${escapeHtml(site.source_url)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">open</a>` : ""}
        </td>
        <td class="num">${site.count}</td>
        <td class="num">${site.likes}</td>
        <td class="num">${site.comments}</td>
        <td class="num muted">${(site.last || "").replace("T", " ").slice(0, 16)}</td>`;
      const childrenRow = document.createElement("tr");
      childrenRow.className = "site-children-row";
      childrenRow.hidden = true;
      childrenRow.innerHTML = `<td colspan="6"><div class="tree-children" data-loaded="0"></div></td>`;

      const loadPosts = async () => {
        const children = childrenRow.querySelector(".tree-children");
        if (children.dataset.loaded === "1") return;
        children.dataset.loaded = "1";
        children.innerHTML = '<div class="muted tree-loading">loading…</div>';
        const posts = await api(`/api/posts?limit=500&source_name=${encodeURIComponent(site.source_name)}&source_type=${encodeURIComponent(site.source_type || "profile")}&platform=${encodeURIComponent(filters.platform || "")}&account=${encodeURIComponent(filters.account || "")}`);
        children.innerHTML = "";
        posts.forEach((p) => {
          const row = document.createElement("div");
          row.className = "tree-post";
          const time = (p.captured_at || "").replace("T", " ").slice(0, 19);
          const content = p.content || "";
          const url = p.url
            ? `<a class="tree-post-url" href="${escapeHtml(p.url)}" target="_blank" rel="noopener">post url</a>`
            : "";
          const thumb = p.screenshot_path
            ? `<img class="tree-post-img" src="/api/screenshots/${encodeURIComponent((p.screenshot_path.split(/[\\/]/).pop()))}" alt="post screenshot" loading="lazy" onclick="openModal(${p.id})">`
            : "";
          const eng = (p.likes || p.comments || p.shares)
            ? `<span class="muted tree-post-eng">👍 ${p.likes || 0} · 💬 ${p.comments || 0} · 🔁 ${p.shares || 0}</span>`
            : "";
          row.innerHTML = `
            <div class="tree-post-main">
              <div class="tree-post-head">
                <span class="tree-post-time">${escapeHtml(time)}</span>
                ${eng}
                ${url}
                <button class="btn ghost shot-btn" data-id="${p.id}" title="Open full detail">📷 full view</button>
              </div>
              <div class="tree-post-content">${escapeHtml(content)}</div>
              ${thumb ? `<div class="tree-post-thumb-wrap">${thumb}</div>` : ""}
            </div>`;
          const shotBtn = row.querySelector(".shot-btn");
          if (shotBtn) shotBtn.addEventListener("click", () => openModal(p.id));
          const img = row.querySelector(".tree-post-img");
          if (img) img.addEventListener("click", () => openModal(p.id));
          row.addEventListener("dblclick", () => openModal(p.id));
          children.appendChild(row);
        });
        if (!posts.length) {
          children.innerHTML = '<div class="muted tree-loading">no posts</div>';
        }
      };

      const toggle = async () => {
        const open = childrenRow.hidden;
        childrenRow.hidden = !open;
        tr.querySelector(".tree-caret").textContent = open ? "▼" : "▶";
        tr.classList.toggle("open", open);
        if (open) await loadPosts();
      };
      tr.addEventListener("click", toggle);
      tr.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); }
      });
      tr.setAttribute("tabindex", "0");
      tr.setAttribute("role", "button");
      tbody.appendChild(tr);
      tbody.appendChild(childrenRow);
    }
    if (!sites.some((p) => p.source_name)) {
      tree.innerHTML = '<div class="muted">No tagged sites yet – run a scrape to populate sources.</div>';
    } else {
      tree.appendChild(siteTable);
    }
    return;
  }

  if (filters.view === "posts") {
    table.hidden = false;
    srcList.hidden = true;
    tree.hidden = true;
    $("#post-count").textContent = `${data.length} shown`;
    tbody.innerHTML = "";
    data.forEach((p) => {
      const tr = document.createElement("tr");
      tr.classList.add("clickable");
      const time = (p.captured_at || "").replace("T", " ").slice(0, 19);
      const content = escapeHtml((p.content || "").slice(0, 160));
      const srcType = p.source_type ? `<span class="tag">${escapeHtml(p.source_type)}</span>` : "";
      const srcName = escapeHtml(p.source_name || p.source_url || "");
      const url = p.url ? `<a href="${p.url}" target="_blank" onclick="event.stopPropagation()">link</a>` : "–";
      const shot = p.screenshot_path ? `<a class="shot" href="#" onclick="event.preventDefault();event.stopPropagation();openModal(${p.id})">📷</a>` : "–";
      tr.innerHTML = `
        <td>${p.id}</td>
        <td>${time}</td>
        <td>${escapeHtml(p.platform || "")}</td>
        <td>${srcType} <span class="muted">${srcName}</span></td>
        <td>${escapeHtml(p.author || "")}</td>
        <td class="content-cell">${content}</td>
        <td class="num">${p.likes}</td>
        <td class="num">${p.comments}</td>
        <td>${shot}</td>
        <td>${url}</td>`;
      tr.addEventListener("click", () => openModal(p.id));
      tbody.appendChild(tr);
    });
    if (!data.length) {
      tbody.innerHTML = `<tr><td colspan="10" class="muted">No posts match the current filters.</td></tr>`;
    }
  } else {
    table.hidden = true;
    srcList.hidden = false;
    tree.hidden = true;
    $("#post-count").textContent = `${data.length} groups`;
    srcList.innerHTML = "";
    data.forEach((g) => {
      const name = g.source_name || g.author || "(unknown)";
      const type = g.source_type || "author";
      const url = g.source_url || "";
      const div = document.createElement("div");
      div.className = "source-row";
      div.innerHTML = `
        <span class="tag">${escapeHtml(type)}</span>
        <b>${escapeHtml(name)}</b>
        <span class="muted">${g.count} posts</span>
        <span class="muted">last ${(g.last || "").replace("T", " ").slice(0, 19)}</span>
        <button class="btn ghost" data-url="${escapeHtml(url)}" data-name="${escapeHtml(name)}">view</button>`;
      div.querySelector("button").addEventListener("click", () => {
        filters.source_name = type === "author" ? "" : name;
        filters.author = type === "author" ? name : "";
        filters.source_type = type === "author" ? "" : type;
        filters.q = "";
        applyFilters();
      });
      srcList.appendChild(div);
    });
  }
}

function renderFiles(files) {
  const ul = $("#files");
  ul.innerHTML = "";
  if (!files || !files.length) {
    ul.innerHTML = "<li class='muted'>No output files yet</li>";
    return;
  }
  files.forEach((f) => {
    const li = document.createElement("li");
    const kb = (f.size / 1024).toFixed(1);
    li.innerHTML = `<span>${escapeHtml(f.name)}</span><span class="muted">${kb} KB</span>`;
    li.querySelector("span").addEventListener("click", () => {
      window.open(`/api/output/${encodeURIComponent(f.name)}`, "_blank");
    });
    li.style.cursor = "pointer";
    ul.appendChild(li);
  });
}

function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

async function startJob(payload) {
  // If the caller didn't specify an instance, use the form's selector.
  if (!payload.instance) {
    const instSel = $("#instance-select");
    if (instSel) payload.instance = instSel.value || "local";
  }
  const res = await api("/api/jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (res.error) {
    alert(res.error);
    return;
  }
  selectJob(res.job_id);
  refreshStats();
}

function renderDefenseProfiles(profiles) {
  const grid = $("#defense-grid");
  grid.innerHTML = "";
  if (!profiles || !profiles.length) {
    grid.innerHTML = '<div class="muted">No defense profiles configured.</div>';
    return;
  }
  profiles.forEach((p) => {
    const card = document.createElement("div");
    card.className = "defense-item";
    card.innerHTML = `
      <b class="defense-name">${escapeHtml(p.name)}</b>
      <span class="tag">${escapeHtml(p.type || "profile")}</span>
      <span class="muted">@${escapeHtml(p.handle)}</span>
      <span class="defense-actions">
        <a class="btn ghost" href="${escapeHtml(p.url)}" target="_blank" rel="noopener">open</a>
        <button class="btn primary scrape-profile" data-url="${escapeHtml(p.url)}">scrape</button>
      </span>`;
    card.querySelector(".scrape-profile").addEventListener("click", () => {
      startJob({ platform: "facebook", mode: "scrape", target: p.url, account: "default", max_posts: 30 });
    });
    grid.appendChild(card);
  });
}

async function renderReachGrid() {
  const grid = $("#reach-grid");
  try {
    const data = await api("/api/reach");
    const plats = data.platforms || {};
    grid.innerHTML = "";
    const labels = data.labels || {};
    Object.entries(plats).forEach(([key, p]) => {
      const div = document.createElement("div");
      div.className = "reach-item";
      const status = p.status || "missing";
      const statusLabel = status === "ok" ? "ready" : status === "needs_creds" ? "needs login" : status;
      div.innerHTML = `
        <b>${escapeHtml(labels[key] || key)}</b>
        <span class="tag reach-status ${status}">${statusLabel}</span>
        <span class="muted">${escapeHtml(p.binary || "")}</span>
        ${p.hint ? `<span class="muted reach-hint">${escapeHtml(p.hint)}</span>` : ""}
        <span class="defense-actions">
          <button class="btn primary scrape-reach" data-platform="${key}">scrape</button>
        </span>`;
      div.querySelector(".scrape-reach").addEventListener("click", () => {
        const target = prompt(`Target for ${labels[key] || key} (URL or query):`, "");
        if (target === null) return;
        startJob({ platform: key, mode: "scrape", target, account: "agent-reach", max_posts: 30 });
      });
      grid.appendChild(div);
    });
  } catch (e) {
    grid.innerHTML = '<div class="muted">agent-reach not available</div>';
  }
}

function selectJob(jobId) {
  if (evtSource) evtSource.close();
  activeJob = jobId;
  $("#active-card").hidden = false;
  $("#log").textContent = "";
  (async () => {
    const j = await api(`/api/jobs/${jobId}`);
    const inst = j.instance ? ` · instance ${j.instance}` : "";
    $("#job-info").textContent =
      `${j.platform} · ${j.mode} · ${j.account} · ${j.target || "no target"} · max ${j.max_posts} posts${inst}`;
    $("#log").textContent = (j.log || []).join("\n");
    setBadge(j.status);
  })();
  evtSource = new EventSource(`/api/jobs/${jobId}/stream`);
  evtSource.onmessage = (e) => {
    const d = JSON.parse(e.data);
    const log = $("#log");
    if (d.message) {
      log.textContent += d.message + "\n";
      log.scrollTop = log.scrollHeight;
    }
    if (d.event === "captcha") {
      const el = makeCaptcha(d.message);
      log.appendChild(el);
      // 2FA code requests get an inline input + submit button.
      if (/2FA code/i.test(d.message)) {
        const inp = document.createElement("input");
        inp.type = "text";
        inp.inputMode = "numeric";
        inp.maxLength = 6;
        inp.placeholder = "Enter 6-digit code";
        inp.className = "btn ghost";
        inp.style.width = "140px";
        const btn = document.createElement("button");
        btn.className = "btn primary";
        btn.textContent = "Submit code";
        btn.addEventListener("click", async () => {
          const code = (inp.value || "").trim();
          if (!/^\d{5,6}$/.test(code)) { alert("Enter a 5-6 digit code"); return; }
          btn.disabled = true;
          const res = await api(`/api/jobs/${activeJob}/2fa`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ code }),
          });
          btn.textContent = res.ok ? "Sent ✓" : "Failed";
          setTimeout(() => { btn.remove(); inp.remove(); }, 1500);
        });
        el.appendChild(inp);
        el.appendChild(btn);
      }
    }
    if (d.status) setBadge(d.status);
    if (["done", "failed", "stopped"].includes(d.status)) {
      refreshStats();
      refreshPosts();
    }
  };
  evtSource.onerror = () => {
    evtSource.close();
    refreshStats();
    refreshPosts();
  };
}

function makeCaptcha(msg) {
  const div = document.createElement("div");
  div.className = "captcha-alert";
  div.textContent = "⚠ " + msg;
  return div;
}

function setBadge(status) {
  const b = $("#job-badge");
  b.textContent = status;
  b.className = "badge " + status;
}

/* ---- Post detail modal ---- */
async function openModal(id) {
  const res = await fetch(`/api/posts/${id}`);
  const p = await res.json();
  if (p.error || !p) return;
  $("#modal").hidden = false;
  $("#modal-title").textContent = `${p.platform || ""} post #${p.id}`;
  const meta = [
    p.account && `Account: <b>${escapeHtml(p.account)}</b>`,
    p.source_name && `Source: <b>${escapeHtml(p.source_name)}</b> <span class="tag">${escapeHtml(p.source_type || "")}</span>`,
    p.author && `Author: <b>${escapeHtml(p.author)}</b>`,
    p.timestamp && `Posted: <b>${escapeHtml(p.timestamp)}</b>`,
    p.captured_at && `Captured: <b>${escapeHtml((p.captured_at || "").replace("T", " ").slice(0, 19))}</b>`,
    p.likes != null && `Likes: <b>${p.likes}</b>`,
    p.comments != null && `Comments: <b>${p.comments}</b>`,
    p.shares != null && `Shares: <b>${p.shares}</b>`,
    p.hashtags && p.hashtags.length ? `Hashtags: <b>${escapeHtml(p.hashtags.join(", "))}</b>` : null,
  ].filter(Boolean).join(" · ");
  $("#modal-meta").innerHTML = meta;
  $("#modal-content").textContent = p.content || "(no content)";

  const shot = $("#modal-shot");
  shot.innerHTML = "";
  if (p.screenshot_path) {
    const fname = p.screenshot_path.split(/[\\/]/).pop();
    const img = document.createElement("img");
    img.src = `/api/screenshots/${encodeURIComponent(fname)}`;
    img.alt = "post screenshot";
    img.className = "shot-img";
    img.onerror = () => { img.alt = "screenshot missing"; img.style.opacity = 0.35; };
    shot.appendChild(img);
  } else {
    shot.innerHTML = "<span class='muted'>No screenshot</span>";
  }

  const media = $("#modal-media");
  media.innerHTML = "";
  if (Array.isArray(p.media) && p.media.length) {
    p.media.slice(0, 6).forEach((m) => {
      const a = document.createElement("a");
      a.href = m; a.target = "_blank"; a.rel = "noopener";
      a.className = "thumb-link";
      a.textContent = "media";
      media.appendChild(a);
    });
  }

  // Reels / short videos / watch links
  const vWrap = $("#modal-videos");
  vWrap.innerHTML = "";
  const videos = Array.isArray(p.videos) ? p.videos : [];
  if (videos.length) {
    const vHead = document.createElement("h4");
    vHead.textContent = `Reels / videos (${videos.length})`;
    const vLinks = document.createElement("div");
    vLinks.className = "modal-media";
    videos.forEach((v) => {
      const a = document.createElement("a");
      a.href = v; a.target = "_blank"; a.rel = "noopener";
      a.className = "thumb-link";
      const isReel = /\/reel\//.test(v);
      a.textContent = isReel ? "▶ reel" : "▶ video";
      vLinks.appendChild(a);
    });
    vWrap.appendChild(vHead);
    vWrap.appendChild(vLinks);
  }

  const actions = $("#modal-actions");
  actions.innerHTML = "";
  if (p.url) {
    const a = document.createElement("a");
    a.href = p.url; a.target = "_blank"; a.rel = "noopener";
    a.className = "btn primary";
    a.textContent = "Open original post";
    actions.appendChild(a);
  }
  if (p.source_url) {
    const a = document.createElement("a");
    a.href = p.source_url; a.target = "_blank"; a.rel = "noopener";
    a.className = "btn";
    a.textContent = `Open ${p.source_type || "source"} page`;
    actions.appendChild(a);
  }

  /* ---- Source profile detail (name, followers, etc.) ---- */
  const profileBox = $("#modal-profile");
  profileBox.innerHTML = "";
  if (p.profile) {
    const pr = p.profile;
    profileBox.innerHTML = `
      <h4>Source profile</h4>
      ${pr.pic ? `<img class="profile-pic" src="${escapeHtml(pr.pic)}" alt="profile pic" onerror="this.style.display='none'">` : ""}
      <div class="profile-info">
        <b>${escapeHtml(pr.full_name || pr.username || "")}</b>
        ${pr.username ? `<span class="muted">@${escapeHtml(pr.username)}</span>` : ""}
        ${pr.verified ? '<span class="tag verified">verified</span>' : ""}
        ${pr.bio ? `<div class="profile-bio">${escapeHtml(pr.bio)}</div>` : ""}
        <div class="profile-stats">
          ${pr.followers != null ? `<span><b>${pr.followers}</b> followers</span>` : ""}
          ${pr.following != null ? `<span><b>${pr.following}</b> following</span>` : ""}
          ${pr.posts_count != null ? `<span><b>${pr.posts_count}</b> posts</span>` : ""}
        </div>
      </div>`;
  } else {
    profileBox.innerHTML = '<span class="muted">No source profile captured yet.</span>';
  }

  /* ---- Comments ---- */
  const commentsBox = $("#modal-comments");
  commentsBox.innerHTML = "";
  const comments = Array.isArray(p.comments_text) ? p.comments_text : [];
  commentsBox.innerHTML = `
    <h4>Comments (${comments.length})</h4>
    ${p.comments_shot_path ? `<img class="comments-shot" src="/api/screenshots/${encodeURIComponent(p.comments_shot_path.split(/[\\/]/).pop())}" alt="comments screenshot" loading="lazy">` : ""}
    <div class="comment-list"></div>`;
  const cl = commentsBox.querySelector(".comment-list");
  if (comments.length) {
    comments.forEach((c) => {
      const d = document.createElement("div");
      d.className = "comment-item";
      const author = c.author ? `<b class="comment-author">${escapeHtml(c.author)}</b> ` : "";
      const txt = c.text || c.content || "";
      d.innerHTML = `${author}<span class="comment-text">${escapeHtml(txt)}</span>`;
      cl.appendChild(d);
    });
  } else {
    cl.innerHTML = '<span class="muted">No comments captured.</span>';
  }
}

/* ---- Filter controls ---- */
function applyFilters() {
  const search = $("#search");
  filters.q = search.value.trim();
  refreshPosts();
}

/* ---- Event wiring ---- */
document.querySelectorAll(".quick-grid .btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const action = btn.dataset.action;
    const target = btn.dataset.target || "";
    startJob({ platform: "facebook", mode: action, target, account: "default", max_posts: 30 });
  });
});

$("#job-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const mode = fd.get("mode");
  startJob({
    platform: fd.get("platform"),
    mode,
    account: fd.get("account"),
    target: fd.get("target") || "",
    max_posts: parseInt(fd.get("max_posts") || "30", 10),
  });
});

$("#topic-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const topic = (fd.get("topic") || "").trim();
  if (!topic) return;
  startJob({
    platform: fd.get("platform"),
    mode: "topic",
    account: fd.get("account"),
    target: topic,
    max_posts: parseInt(fd.get("max_posts") || "30", 10),
  });
});

$("#stop-btn").addEventListener("click", async () => {
  if (!activeJob) return;
  await api(`/api/jobs/${activeJob}/stop`, { method: "POST" });
  $("#log").textContent += "\n[user] stop requested\n";
});

$("#refresh-posts").addEventListener("click", applyFilters);

document.querySelectorAll(".filters .chip[data-platform]").forEach((chip) => {
  chip.addEventListener("click", () => {
    $$(".filters .chip[data-platform]").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    filters.platform = chip.dataset.platform;
    refreshPosts();
  });
});
document.querySelectorAll(".filters .chip[data-source-type]").forEach((chip) => {
  chip.addEventListener("click", () => {
    $$(".filters .chip[data-source-type]").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    filters.source_type = chip.dataset.sourceType;
    refreshPosts();
  });
});
document.querySelectorAll(".filters .chip[data-view]").forEach((chip) => {
  chip.addEventListener("click", () => {
    $$(".filters .chip[data-view]").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    filters.view = chip.dataset.view;
    refreshPosts();
  });
});
// Sync the active view chip to the default (tree) on load
(function syncViewChip() {
  $$(".filters .chip[data-view]").forEach((c) => {
    c.classList.toggle("active", c.dataset.view === filters.view);
  });
})();
$("#account-filter").addEventListener("change", (e) => {
  filters.account = e.target.value;
  refreshPosts();
});
$("#search").addEventListener("input", debounce(() => {
  filters.q = $("#search").value.trim();
  refreshPosts();
}, 400));

function debounce(fn, ms) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

$("#modal-close").addEventListener("click", () => { $("#modal").hidden = true; });
$("#modal").addEventListener("click", (e) => {
  if (e.target === $("#modal")) $("#modal").hidden = true;
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") $("#modal").hidden = true;
});

/* ---- Boot ---- */
(async function init() {
  const h = await api("/api/health");
  const pill = $("#health");
  pill.textContent = h.status === "ok" ? "online" : "offline";
  pill.className = "pill " + (h.status === "ok" ? "ok" : "bad");

  const cfg = await api("/api/config");
  renderDefenseProfiles(cfg.defense_profiles || []);
  renderReachGrid();
  ["account-select", "account-select-topic"].forEach((id) => {
    const sel = $(`#${id}`);
    (cfg.accounts.facebook || []).forEach((a) => {
      const o = document.createElement("option");
      o.value = a; o.textContent = a;
      sel.appendChild(o);
    });
  });

  // Populate the instance selector for multi-dashboard orchestration.
  try {
    const instData = await api("/api/instances");
    const instSel = $("#instance-select");
    if (instSel && instData.instances) {
      instSel.innerHTML = "";
      instData.instances.forEach((i) => {
        const o = document.createElement("option");
        o.value = i.name;
        o.textContent = i.label + (i.reachable ? "" : " (offline)");
        if (!i.reachable) o.disabled = true;
        instSel.appendChild(o);
      });
    }
  } catch (e) { /* single-instance mode – keep default */ }

  const accFilter = $("#account-filter");
  const accs = await api("/api/accounts");
  accountsCache = accs;
  (accs || []).forEach((a) => {
    const o = document.createElement("option");
    o.value = a.account;
    o.textContent = `${a.account} (${a.platform}, ${a.count})`;
    accFilter.appendChild(o);
  });

  await refreshStats();
  await refreshPosts();
  setInterval(refreshStats, 10000);
})();
