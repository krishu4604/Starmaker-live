const state = {
  accounts: [],
  selectedUid: "",
  flavors: [],
  selectedFlavor: "suaraku",
  ffmpegAvailable: false,
  prepared: null,
  mediaFiles: [],
};

function showToast(message, isError = false) {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.className = isError ? "toast error" : "toast";
  el.classList.remove("hidden");
  setTimeout(() => el.classList.add("hidden"), 5000);
}

async function api(url, options = {}) {
  const res = await fetch(url, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || data.error || `HTTP ${res.status}`);
  }
  return data;
}

function renderAccounts() {
  const box = document.getElementById("accountsList");
  box.innerHTML = "";
  if (!state.accounts.length) {
    box.innerHTML = `<p class="hint">No saved accounts yet. Sign in above.</p>`;
    return;
  }
  if (!state.selectedUid || !state.accounts.some((a) => a.uid === state.selectedUid)) {
    state.selectedUid = state.accounts[0].uid;
  }
  for (const acc of state.accounts) {
    const item = document.createElement("div");
    item.className = `acc-item ${acc.uid === state.selectedUid ? "selected" : ""}`;

    const info = document.createElement("div");
    const nameEl = document.createElement("div");
    nameEl.className = "acc-name";
    nameEl.textContent = `${acc.nickname} (Lv.${acc.level || 0})`;
    const subEl = document.createElement("div");
    subEl.className = "acc-sub";
    subEl.textContent = `UID: ${acc.uid}${acc.email ? " · " + acc.email : ""}`;
    info.appendChild(nameEl);
    info.appendChild(subEl);

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn ghost small";
    delBtn.dataset.del = acc.uid;
    delBtn.textContent = "Remove";

    item.appendChild(info);
    item.appendChild(delBtn);

    item.addEventListener("click", (ev) => {
      if (ev.target && ev.target.dataset && ev.target.dataset.del) return;
      state.selectedUid = acc.uid;
      renderAccounts();
    });
    delBtn.addEventListener("click", async () => {
      try {
        await api(`/api/accounts/${acc.uid}`, { method: "DELETE" });
        await loadAccounts();
        showToast(`Removed account ${acc.uid}`);
      } catch (e) {
        showToast(e.message, true);
      }
    });
    box.appendChild(item);
  }
}

function renderFlavors() {
  const grid = document.getElementById("flavorCards");
  grid.innerHTML = "";
  for (const flv of state.flavors) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = `flavor-card ${flv.key === state.selectedFlavor ? "selected" : ""}`;
    card.innerHTML = `
      <div class="flavor-title">${flv.label}</div>
      <div class="flavor-sub">v${flv.version_name} · ${flv.country.toUpperCase()}</div>
      <span class="badge">${flv.supports_rtmp_push ? "RTMP Push" : "Kax Relay"}</span>
    `;
    card.addEventListener("click", () => {
      state.selectedFlavor = flv.key;
      renderFlavors();
      updateFlavorUI();
    });
    grid.appendChild(card);
  }
  updateFlavorUI();
}

function updateFlavorUI() {
  const spec = state.flavors.find((f) => f.key === state.selectedFlavor);
  if (!spec) return;
  document.getElementById("flavorNotes").textContent = spec.notes;
  document.getElementById("modernOptions").classList.toggle("hidden", !spec.supports_multi_mode);
  document.getElementById("informFansWrap").classList.toggle("hidden", !spec.supports_multi_mode);
  document.getElementById("liveCity").value = spec.key === "suaraku" ? "Jakarta" : "Mumbai";

  const mediaHint = document.getElementById("mediaHint");
  mediaHint.textContent = spec.supports_rtmp_push
    ? `Suaraku supports direct RTMP FFmpeg streaming (ffmpeg detected: ${state.ffmpegAvailable ? "YES" : "NO"}).`
    : `${spec.label} automatically uses StarMaker Kax CDN RTMP relay (me:// + type="kax") when a media mode is selected (ffmpeg: ${state.ffmpegAvailable ? "YES" : "NO"}).`;

  document.getElementById("kaxPlayUrlWrap").classList.toggle("hidden", !!spec.supports_rtmp_push);
}

function updateMediaInputs() {
  const mode = document.getElementById("mediaMode").value;
  document.getElementById("galleryPickerBox").classList.toggle("hidden", !["media_file", "image_audio"].includes(mode));
  document.getElementById("sourcePathWrap").classList.toggle("hidden", !["media_file", "image_audio", "stream_url"].includes(mode));
  document.getElementById("audioPathWrap").classList.toggle("hidden", mode !== "image_audio");
}

function setSelectedMediaFile(fileObj) {
  if (!fileObj) return;
  if (fileObj.kind === "audio") {
    document.getElementById("mediaMode").value = "image_audio";
    document.getElementById("audioPath").value = fileObj.path;
  } else if (fileObj.kind === "image") {
    document.getElementById("mediaMode").value = "image_audio";
    document.getElementById("sourcePath").value = fileObj.path;
  } else {
    document.getElementById("mediaMode").value = "media_file";
    document.getElementById("sourcePath").value = fileObj.path;
  }
  updateMediaInputs();

  const preview = document.getElementById("mediaPreview");
  if (fileObj.kind === "video" && fileObj.url) {
    preview.src = fileObj.url;
    preview.classList.remove("hidden");
  } else {
    preview.removeAttribute("src");
    preview.classList.add("hidden");
  }
}

async function loadMediaFiles(selectPath = "") {
  const data = await api("/api/media/files");
  state.mediaFiles = data.files || [];
  const sel = document.getElementById("savedMediaSelect");
  sel.innerHTML = "";
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = state.mediaFiles.length
    ? `-- Choose from ${state.mediaFiles.length} saved gallery file(s) --`
    : "-- No uploaded gallery files yet --";
  sel.appendChild(placeholder);

  for (const f of state.mediaFiles) {
    const opt = document.createElement("option");
    opt.value = f.name;
    const mb = (f.size / (1024 * 1024)).toFixed(1);
    opt.textContent = `[${f.kind}] ${f.name} (${mb} MB)`;
    sel.appendChild(opt);
    if (selectPath && f.path === selectPath) {
      sel.value = f.name;
      setSelectedMediaFile(f);
    }
  }
}

async function loadAccounts() {
  const data = await api("/api/accounts");
  state.accounts = data.accounts || [];
  renderAccounts();
}

async function loadFlavors() {
  const data = await api("/api/flavors");
  state.flavors = data.flavors || [];
  state.ffmpegAvailable = !!data.ffmpeg_available;
  renderFlavors();
}

function applyPrepared(pre) {
  state.prepared = pre;
  document.getElementById("metaLiveId").textContent = pre.live_id || "-";
  document.getElementById("metaRoomId").textContent = pre.room_id || "-";
  document.getElementById("metaStreamType").textContent = pre.stream_type || "-";
  if (pre.user_live_name && !document.getElementById("liveTitle").value.trim()) {
    document.getElementById("liveTitle").value = pre.user_live_name;
  }
  if (Array.isArray(pre.categories) && pre.categories.length) {
    const sel = document.getElementById("liveCategory");
    sel.innerHTML = "";
    for (const c of pre.categories) {
      const opt = document.createElement("option");
      opt.value = c.id;
      opt.textContent = `${c.name} (${c.id})`;
      sel.appendChild(opt);
    }
    if (pre.user_live_category) sel.value = String(pre.user_live_category);
  }
  document.getElementById("pushUrlDisplay").value = pre.push_url || "";
  document.getElementById("creatorPeerDisplay").value = pre.creator_peer_info || "";
}

async function pollStatus() {
  try {
    const st = await api("/api/live/status");
    const badge = document.getElementById("liveBadge");
    badge.textContent = (st.state || "idle").toUpperCase();
    badge.className = `status-pill ${st.state || "idle"}`;

    document.getElementById("statState").textContent = st.state || "idle";
    document.getElementById("statUptime").textContent = `${st.uptime_sec || 0}s`;
    document.getElementById("statKeepalive").textContent = String(st.keepalive_count || 0);
    document.getElementById("statViewers").textContent = String((st.gateway && st.gateway.online_users) || 0);
    document.getElementById("gwStatus").textContent = (st.gateway && st.gateway.state) || "disconnected";
    document.getElementById("ffmpegStatus").textContent = st.ffmpeg_running ? "streaming" : "stopped";

    if (st.live_id) document.getElementById("metaLiveId").textContent = st.live_id;
    if (st.room_id) document.getElementById("metaRoomId").textContent = st.room_id;
    if (st.stream_type) document.getElementById("metaStreamType").textContent = st.stream_type;
    document.getElementById("pushUrlDisplay").value = st.push_url || "";
    document.getElementById("creatorPeerDisplay").value = st.creator_peer_info || "";

    const isLive = st.state === "live";
    document.getElementById("goLiveBtn").disabled = isLive;
    document.getElementById("aliveBtn").disabled = !isLive;
    document.getElementById("stopLiveBtn").disabled = !isLive;

    const feed = document.getElementById("chatFeed");
    const events = ((st.gateway && st.gateway.events) || []).filter(
      (e) => e && (e.kind === "chat" || e.kind === "join")
    );
    feed.innerHTML = "";
    for (const e of events) {
      const line = document.createElement("div");
      line.className = "feed-line";
      if (e.kind === "chat") {
        const who = document.createElement("span");
        who.className = "who";
        who.textContent = `${e.nickname}: `;
        line.appendChild(who);
        line.appendChild(document.createTextNode(e.text || ""));
      } else {
        const em = document.createElement("em");
        em.textContent = e.kind === "join" ? `${e.nickname} joined the broadcast` : (e.text || e.kind);
        line.appendChild(em);
      }
      feed.appendChild(line);
    }
    feed.scrollTop = feed.scrollHeight;

    const logs = document.getElementById("ffmpegLogs");
    logs.textContent = (st.ffmpeg_logs || []).join("\n");
    logs.scrollTop = logs.scrollHeight;
  } catch (_) {}
}

document.querySelectorAll("[data-auth-tab]").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("[data-auth-tab]").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const isEmail = btn.dataset.authTab === "email";
    document.getElementById("emailLoginForm").classList.toggle("hidden", !isEmail);
    document.getElementById("tokenLoginForm").classList.toggle("hidden", isEmail);
  });
});

document.getElementById("emailLoginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const res = await api("/api/accounts/login", {
      method: "POST",
      body: JSON.stringify({
        mode: "email",
        email: document.getElementById("loginEmail").value,
        password: document.getElementById("loginPassword").value,
      }),
    });
    state.selectedUid = res.account.uid;
    await loadAccounts();
    showToast(`Logged in as ${res.account.nickname} (${res.account.uid})`);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("tokenLoginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const res = await api("/api/accounts/login", {
      method: "POST",
      body: JSON.stringify({
        mode: "token",
        uid: Number(document.getElementById("tokenUid").value),
        oauth_token: document.getElementById("tokenKey").value,
        oauth_token_secret: document.getElementById("tokenSecret").value,
        nickname: document.getElementById("tokenNick").value,
      }),
    });
    state.selectedUid = res.account.uid;
    await loadAccounts();
    showToast(`Saved session for ${res.account.nickname}`);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("refreshAccountsBtn").addEventListener("click", loadAccounts);
document.getElementById("mediaMode").addEventListener("change", updateMediaInputs);

document.getElementById("galleryFileInput").addEventListener("change", async (e) => {
  const file = e.target.files && e.target.files[0];
  if (!file) return;
  const statusEl = document.getElementById("uploadStatus");
  statusEl.textContent = `Uploading ${file.name}...`;
  try {
    const form = new FormData();
    form.append("file", file);
    const res = await fetch("/api/media/upload", { method: "POST", body: form });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    await loadMediaFiles(data.file.path);
    setSelectedMediaFile(data.file);
    statusEl.textContent = `Ready: ${data.file.name}`;
    showToast(`Uploaded ${data.file.name} and selected for Go Live!`);
  } catch (err) {
    statusEl.textContent = "Upload failed";
    showToast(err.message, true);
  }
});

document.getElementById("savedMediaSelect").addEventListener("change", (e) => {
  const name = e.target.value;
  const found = state.mediaFiles.find((f) => f.name === name);
  if (found) setSelectedMediaFile(found);
});

document.getElementById("deleteMediaBtn").addEventListener("click", async () => {
  const name = document.getElementById("savedMediaSelect").value;
  if (!name) return showToast("Select a saved gallery file first.", true);
  try {
    await api(`/api/media/files/${encodeURIComponent(name)}`, { method: "DELETE" });
    if ((document.getElementById("sourcePath").value || "").endsWith(name)) {
      document.getElementById("sourcePath").value = "";
      document.getElementById("mediaPreview").classList.add("hidden");
    }
    await loadMediaFiles();
    showToast(`Deleted ${name}`);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("prepareBtn").addEventListener("click", async () => {
  if (!state.selectedUid) return showToast("Select or sign into an account first.", true);
  try {
    const res = await api("/api/live/pre", {
      method: "POST",
      body: JSON.stringify({
        uid: state.selectedUid,
        flavor: state.selectedFlavor,
        live_name: document.getElementById("liveTitle").value,
        use_kax_relay: state.selectedFlavor !== "suaraku",
      }),
    });
    applyPrepared(res.prepared);
    await pollStatus();
    showToast(`Prepared ${res.prepared.flavor_label}: live_id=${res.prepared.live_id}`);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("goLiveBtn").addEventListener("click", async () => {
  if (!state.selectedUid) return showToast("Select or sign into an account first.", true);
  try {
    const res = await api("/api/live/start", {
      method: "POST",
      body: JSON.stringify({
        uid: state.selectedUid,
        flavor: state.selectedFlavor,
        live_id: state.prepared ? state.prepared.live_id : null,
        title: document.getElementById("liveTitle").value,
        category_id: Number(document.getElementById("liveCategory").value || 1),
        city: document.getElementById("liveCity").value,
        channel_type: Number(document.getElementById("channelType").value || 0),
        bg_mix_mode: Number(document.getElementById("bgMixMode").value || 0),
        is_inform_fans: document.getElementById("informFans").checked,
        connect_gateway: document.getElementById("connectGateway").checked,
        media_mode: document.getElementById("mediaMode").value,
        source_path: document.getElementById("sourcePath").value,
        audio_path: document.getElementById("audioPath").value,
        kax_play_url: document.getElementById("kaxPlayUrl").value,
      }),
    });
    await pollStatus();
    showToast(`Broadcast LIVE on ${state.selectedFlavor}! live_id=${res.status.live_id}`);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("aliveBtn").addEventListener("click", async () => {
  try {
    const res = await api("/api/live/alive", { method: "POST" });
    await pollStatus();
    showToast(`Keepalive sent (#${res.keepalive_count})`);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("stopLiveBtn").addEventListener("click", async () => {
  try {
    await api("/api/live/stop", { method: "POST", body: JSON.stringify({ is_send_msg: false }) });
    state.prepared = null;
    await pollStatus();
    showToast("Broadcast stopped cleanly.");
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("chatForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = document.getElementById("chatInput");
  const text = input.value.trim();
  if (!text) return;
  try {
    await api("/api/live/chat", { method: "POST", body: JSON.stringify({ text }) });
    input.value = "";
    await pollStatus();
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("copyPushBtn").addEventListener("click", () => {
  const val = document.getElementById("pushUrlDisplay").value;
  if (!val) return;
  navigator.clipboard.writeText(val).then(() => showToast("Copied RTMP push URL"));
});

document.getElementById("copyPeerBtn").addEventListener("click", () => {
  const val = document.getElementById("creatorPeerDisplay").value;
  if (!val) return;
  navigator.clipboard.writeText(val).then(() => showToast("Copied creatorPeerInfo URL"));
});

(async () => {
  updateMediaInputs();
  await Promise.all([loadFlavors(), loadAccounts(), loadMediaFiles()]);
  await pollStatus();
  setInterval(pollStatus, 2000);
})();
