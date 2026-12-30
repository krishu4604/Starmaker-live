const state = {
  accounts: [],
  selectedUid: "",
  flavors: [],
  selectedFlavor: "suaraku",
  ffmpegAvailable: false,
  prepared: null,
  mediaFiles: [],
  studioAuth: { authorized: false, scope: "locked", role: null, ktv_pin_configured: false, owner_configured: false },
  routeAuth: { authorized: false, role: null, owner_configured: false },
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

  const routeSel = document.getElementById("routeSavedMediaSelect");
  if (routeSel) {
    const prevVal = routeSel.value;
    routeSel.innerHTML = "";
    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = state.mediaFiles.length
      ? `-- Choose from ${state.mediaFiles.length} saved gallery file(s) --`
      : "-- Upload a file in Broadcast Setup first --";
    routeSel.appendChild(defOpt);
    for (const f of state.mediaFiles) {
      const opt = document.createElement("option");
      opt.value = f.path;
      const mb = (f.size / (1024 * 1024)).toFixed(1);
      opt.textContent = `[${f.kind}] ${f.name} (${mb} MB)`;
      routeSel.appendChild(opt);
    }
    if (prevVal && state.mediaFiles.some((f) => f.path === prevVal)) {
      routeSel.value = prevVal;
    } else if (selectPath) {
      routeSel.value = selectPath;
      const picked = state.mediaFiles.find((f) => f.path === selectPath);
      if (picked) {
        if (picked.kind === "audio") document.getElementById("routeAudioPath").value = picked.path;
        else document.getElementById("routeSourcePath").value = picked.path;
      }
    }
  }

  const ktvSel = document.getElementById("ktvSavedAudioSelect");
  if (ktvSel) {
    const prevKtv = ktvSel.value;
    ktvSel.innerHTML = "";
    const defKtv = document.createElement("option");
    defKtv.value = "";
    const audioFiles = state.mediaFiles.filter((f) => f.kind === "audio" || f.kind === "video");
    defKtv.textContent = audioFiles.length
      ? `-- Choose from ${audioFiles.length} uploaded audio/media file(s) --`
      : "-- Upload an MP3/M4A/WAV above --";
    ktvSel.appendChild(defKtv);
    for (const f of audioFiles) {
      const opt = document.createElement("option");
      opt.value = f.path;
      const mb = (f.size / (1024 * 1024)).toFixed(1);
      opt.textContent = `[${f.kind}] ${f.name} (${mb} MB)`;
      ktvSel.appendChild(opt);
    }
    if (prevKtv && audioFiles.some((f) => f.path === prevKtv)) {
      ktvSel.value = prevKtv;
    } else if (selectPath && audioFiles.some((f) => f.path === selectPath)) {
      ktvSel.value = selectPath;
      document.getElementById("ktvAudioPath").value = selectPath;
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
  if (!state.studioAuth || !["live_full", "live_only"].includes(state.studioAuth.scope)) return;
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

function applyStudioScope(auth) {
  state.studioAuth = auth;
  const scope = auth.scope || "locked";
  const isLocked = scope === "locked";
  const isKtvOnly = scope === "ktv_only";
  const isLiveOnly = scope === "live_only";
  const isLiveFull = scope === "live_full";
  const isLiveRouteOnly = scope === "live_route";
  const canNormalLive = isLiveFull || isLiveOnly;

  document.getElementById("studioWsTag").textContent = auth.workspace_tag || "-";
  const hint = document.getElementById("studioGateHint");
  if (auth.pin_collision || auth.ktv_pin_collision || auth.normal_pin_collision) {
    hint.textContent = "Server misconfigured: GOLIVE_OWNER_KEY, GOLIVE_NORMAL_PIN, and GOLIVE_KTV_PIN must all be distinct.";
  } else if (!auth.ktv_pin_configured && !auth.normal_pin_configured && !auth.owner_configured) {
    hint.innerHTML = "Configure <code>GOLIVE_NORMAL_PIN</code> (Normal Live), <code>GOLIVE_KTV_PIN</code> (KTV), and <code>GOLIVE_OWNER_KEY</code> (Owner) on the server.";
  }

  document.getElementById("studioGatePanel").classList.toggle("hidden", !isLocked);
  document.getElementById("studioLogoutBtn").classList.toggle("hidden", isLocked);
  document.getElementById("mobileNav").classList.toggle("hidden", isLocked);
  document.getElementById("studioMainGrid").classList.toggle("hidden", isLocked);

  document.getElementById("sec-setup").classList.toggle("hidden", !canNormalLive);
  document.getElementById("sec-monitor").classList.toggle("hidden", !canNormalLive);
  document.getElementById("sec-route").classList.toggle("hidden", !(isLiveFull || isLiveRouteOnly));
  document.getElementById("sec-ktv-route").classList.toggle("hidden", !(isKtvOnly || isLiveFull));

  document.getElementById("navSetup").classList.toggle("hidden", !canNormalLive);
  document.getElementById("navMonitor").classList.toggle("hidden", !canNormalLive);
  document.getElementById("navLiveRoute").classList.toggle("hidden", !(isLiveFull || isLiveRouteOnly));
  document.getElementById("navKtvRoute").classList.toggle("hidden", !(isKtvOnly || isLiveFull));

  const mainGrid = document.getElementById("studioMainGrid");
  mainGrid.style.gridTemplateColumns = canNormalLive ? "" : "minmax(0, 1fr)";

  const ktvBadge = document.getElementById("ktvModeBadge");
  if (ktvBadge) ktvBadge.textContent = isKtvOnly ? "KTV PIN ONLY (NO LIVE)" : "KTV + LIVE OWNER";

  const liveBadge = document.getElementById("liveBadge");
  if (isLocked) {
    liveBadge.textContent = "LOCKED";
    liveBadge.className = "status-pill";
  } else if (isLiveFull) {
    liveBadge.textContent = "LIVE STUDIO";
    liveBadge.className = "status-pill unlocked";
  } else if (isLiveOnly) {
    liveBadge.textContent = "NORMAL LIVE";
    liveBadge.className = "status-pill unlocked";
  } else if (isKtvOnly) {
    liveBadge.textContent = "KTV ROUTE";
    liveBadge.className = "status-pill unlocked";
  } else if (isLiveRouteOnly) {
    liveBadge.textContent = "LIVE ROUTE";
    liveBadge.className = "status-pill unlocked";
  }
}

async function refreshStudioAuth() {
  const auth = await api("/api/studio/auth/state");
  applyStudioScope(auth);
  return auth;
}

function updateKtvMediaInputs() {
  const el = document.getElementById("ktvMediaMode");
  if (!el) return;
  const mode = el.value;
  document.getElementById("ktvAudioPathWrap").classList.toggle("hidden", mode === "test_tone");
}

async function pollKtvStatus() {
  if (!state.studioAuth || !["ktv_only", "live_full"].includes(state.studioAuth.scope)) return;
  try {
    const st = await api("/api/ktv-route/status");
    const routing = st.state === "routing";
    document.getElementById("ktvStatState").textContent = st.state || "idle";
    document.getElementById("ktvStatUptime").textContent = `${st.uptime_sec || 0}s`;
    document.getElementById("ktvStatSingingId").textContent = st.singing_id ? String(st.singing_id) : "-";
    document.getElementById("ktvStatScheme").textContent = st.apub_scheme || "-";
    document.getElementById("ktvStartBtn").disabled = routing;
    document.getElementById("ktvStopBtn").disabled = !routing;

    const logs = document.getElementById("ktvLogs");
    logs.textContent = (st.logs || []).join("\n");
    logs.scrollTop = logs.scrollHeight;
  } catch (err) {
    if (String(err.message || "").includes("403")) {
      await refreshStudioAuth();
    }
  }
}

(async () => {
  updateMediaInputs();
  updateRouteMediaInputs();
  updateKtvMediaInputs();
  await refreshStudioAuth();
  await Promise.all([loadFlavors(), loadAccounts(), loadMediaFiles(), refreshRouteAuth()]);
  await Promise.all([pollStatus(), pollRouteStatus(), pollKtvStatus()]);
  setInterval(pollStatus, 2000);
  setInterval(pollRouteStatus, 3000);
  setInterval(pollKtvStatus, 2000);
})();

function formatExpiry(ts) {
  if (!ts) return "No expiry";
  const diff = Math.max(0, Math.floor(ts - Date.now() / 1000));
  if (diff < 60) return `${diff}s left`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m left`;
  return `${(diff / 3600).toFixed(1)}h left`;
}

function updateRouteMediaInputs() {
  const el = document.getElementById("routeMediaMode");
  if (!el) return;
  const mode = el.value;
  document.getElementById("routeSourceWrap").classList.toggle("hidden", !["media_file", "image_audio", "stream_url"].includes(mode));
  document.getElementById("routeAudioWrap").classList.toggle("hidden", mode !== "image_audio");
}

async function refreshRouteAuth() {
  if (!state.studioAuth || !["live_full", "live_route"].includes(state.studioAuth.scope)) return;
  try {
    const auth = await api("/api/live-route/auth/state");
    state.routeAuth = auth;
    const badge = document.getElementById("routeLockBadge");
    const lockedView = document.getElementById("routeLockedView");
    const unlockedView = document.getElementById("routeUnlockedView");
    const logoutBtn = document.getElementById("routeLogoutBtn");
    const ownerAdmin = document.getElementById("routeOwnerAdmin");

    document.getElementById("routeWorkspaceTag").textContent = auth.workspace_tag || "-";
    document.getElementById("routeOwnerHint").innerHTML = auth.owner_configured
      ? "Only the server owner with <code>GOLIVE_OWNER_KEY</code> can unlock directly or issue passes."
      : "<strong>Owner Key not configured:</strong> Set <code>GOLIVE_OWNER_KEY</code> (>= 8 chars) on the server / Railway Variables.";

    const reqText = document.getElementById("routeRequestStatusText");
    if (auth.request && auth.request.status) {
      reqText.textContent = `Last request status: ${auth.request.status.toUpperCase()} (${auth.request.note || ""})`;
    } else {
      reqText.textContent = "";
    }

    if (auth.authorized) {
      badge.textContent = auth.role === "owner" ? "OWNER UNLOCKED" : "PERMITTED";
      badge.classList.add("unlocked");
      lockedView.classList.add("hidden");
      unlockedView.classList.remove("hidden");
      logoutBtn.classList.remove("hidden");

      document.getElementById("routeRoleDisplay").textContent = auth.role === "owner" ? "Owner (Admin)" : `Permitted (${auth.label || "User"})`;
      document.getElementById("routeAuthWsTag").textContent = auth.workspace_tag || "-";
      document.getElementById("routeScopeDisplay").textContent = (auth.allowed_targets && auth.allowed_targets.length) ? auth.allowed_targets.join(", ") : "Any Live B";
      document.getElementById("routeExpiryDisplay").textContent = formatExpiry(auth.expires_at);

      const isOwner = auth.role === "owner";
      ownerAdmin.classList.toggle("hidden", !isOwner);
      if (isOwner) await refreshOwnerOverview();
    } else {
      badge.textContent = "LOCKED";
      badge.classList.remove("unlocked");
      lockedView.classList.remove("hidden");
      unlockedView.classList.add("hidden");
      logoutBtn.classList.add("hidden");
      ownerAdmin.classList.add("hidden");
    }
  } catch (_) {}
}

async function pollRouteStatus() {
  if (!state.studioAuth || !["live_full", "live_route"].includes(state.studioAuth.scope)) return;
  if (!state.routeAuth || !state.routeAuth.authorized) return;
  try {
    const st = await api("/api/live-route/status");
    const routing = st.state === "routing";
    document.getElementById("routeStatState").textContent = st.state || "idle";
    document.getElementById("routeStatUptime").textContent = `${st.uptime_sec || 0}s`;
    document.getElementById("routeStatAlive").textContent = String(st.keepalive_count || 0);
    document.getElementById("routeStatSwitch").textContent = st.switch_mode || "-";
    document.getElementById("routeMeUrlDisplay").value = st.source_me_url || "";
    document.getElementById("routeStartBtn").disabled = routing;
    document.getElementById("routeStopBtn").disabled = !routing;

    const logs = document.getElementById("routeFfmpegLogs");
    logs.textContent = (st.ffmpeg_logs || []).join("\n");
    logs.scrollTop = logs.scrollHeight;
  } catch (err) {
    if (String(err.message || "").includes("403") || String(err.message || "").toLowerCase().includes("permission")) {
      await refreshRouteAuth();
    }
  }
}

async function refreshOwnerOverview() {
  if (!state.routeAuth || state.routeAuth.role !== "owner") return;
  try {
    const snap = await api("/api/live-route/admin/overview");
    const reqList = document.getElementById("pendingRequestsList");
    reqList.innerHTML = "";
    if (!snap.requests || !snap.requests.length) {
      reqList.innerHTML = `<p class="hint">No pending permission requests.</p>`;
    } else {
      for (const req of snap.requests) {
        const item = document.createElement("div");
        item.className = "acc-item";
        const info = document.createElement("div");
        const title = document.createElement("div");
        title.className = "acc-name";
        title.textContent = `${req.note || "Access Request"} (${req.workspace_tag})`;
        info.appendChild(title);

        const actions = document.createElement("div");
        actions.className = "copy-row";
        const approveBtn = document.createElement("button");
        approveBtn.type = "button";
        approveBtn.className = "btn go small";
        approveBtn.textContent = "Approve 1h";
        approveBtn.addEventListener("click", async () => {
          const scope = window.prompt("Optional Target B UID allowlist (leave blank for any):", "") || "";
          try {
            await api(`/api/live-route/admin/requests/${req.request_id}/approve`, {
              method: "POST",
              body: JSON.stringify({ ttl_minutes: 60, allowed_targets: scope }),
            });
            showToast(`Approved workspace ${req.workspace_tag}`);
            await refreshOwnerOverview();
          } catch (e) { showToast(e.message, true); }
        });

        const denyBtn = document.createElement("button");
        denyBtn.type = "button";
        denyBtn.className = "btn danger small";
        denyBtn.textContent = "Deny";
        denyBtn.addEventListener("click", async () => {
          try {
            await api(`/api/live-route/admin/requests/${req.request_id}/deny`, { method: "POST" });
            await refreshOwnerOverview();
          } catch (e) { showToast(e.message, true); }
        });
        actions.appendChild(approveBtn);
        actions.appendChild(denyBtn);
        item.appendChild(info);
        item.appendChild(actions);
        reqList.appendChild(item);
      }
    }

    const grantsList = document.getElementById("activeGrantsList");
    grantsList.innerHTML = "";
    const grants = snap.grants || [];
    if (!grants.length) {
      grantsList.innerHTML = `<p class="hint">No active grants.</p>`;
    } else {
      for (const g of grants) {
        const item = document.createElement("div");
        item.className = "acc-item";
        const info = document.createElement("div");
        const title = document.createElement("div");
        title.className = "acc-name";
        title.textContent = `[${g.role.toUpperCase()}] ${g.label || g.workspace_tag}`;
        const sub = document.createElement("div");
        sub.className = "acc-sub";
        sub.textContent = `WS: ${g.workspace_tag} · ${formatExpiry(g.expires_at)}${(g.allowed_targets && g.allowed_targets.length) ? " · Targets: " + g.allowed_targets.join(",") : ""}`;
        info.appendChild(title);
        info.appendChild(sub);

        const revBtn = document.createElement("button");
        revBtn.type = "button";
        revBtn.className = "btn danger small";
        revBtn.textContent = "Revoke";
        revBtn.addEventListener("click", async () => {
          try {
            await api(`/api/live-route/admin/grants/${g.grant_id}/revoke`, { method: "POST" });
            showToast(`Revoked grant ${g.workspace_tag}`);
            await refreshRouteAuth();
          } catch (e) { showToast(e.message, true); }
        });
        item.appendChild(info);
        item.appendChild(revBtn);
        grantsList.appendChild(item);
      }
    }
  } catch (_) {}
}

document.getElementById("routeMediaMode").addEventListener("change", updateRouteMediaInputs);
document.getElementById("routeSavedMediaSelect").addEventListener("change", (e) => {
  const path = e.target.value;
  if (!path) return;
  const f = state.mediaFiles.find((item) => item.path === path);
  if (f && f.kind === "audio") {
    document.getElementById("routeMediaMode").value = "image_audio";
    document.getElementById("routeAudioPath").value = f.path;
  } else {
    document.getElementById("routeSourcePath").value = path;
  }
  updateRouteMediaInputs();
});

document.getElementById("routeOwnerForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const keyInput = document.getElementById("routeOwnerKeyInput");
  const owner_key = keyInput.value;
  keyInput.value = "";
  try {
    await api("/api/live-route/auth/owner", { method: "POST", body: JSON.stringify({ owner_key }) });
    await refreshStudioAuth();
    await Promise.all([refreshRouteAuth(), pollStatus(), pollRouteStatus(), pollKtvStatus()]);
    showToast("Owner Full Studio (Normal Go Live + Live Route + KTV Route) unlocked.");
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("routeRedeemForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const codeInput = document.getElementById("routeInviteCode");
  const code = codeInput.value;
  codeInput.value = "";
  try {
    await api("/api/live-route/auth/redeem", { method: "POST", body: JSON.stringify({ code }) });
    await refreshStudioAuth();
    await refreshRouteAuth();
    await pollRouteStatus();
    showToast("Access code accepted — Live Route unlocked!");
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("routeRequestForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const res = await api("/api/live-route/auth/request", {
      method: "POST",
      body: JSON.stringify({ note: document.getElementById("routeRequestNote").value }),
    });
    await refreshRouteAuth();
    showToast(`Permission request submitted (Workspace ${res.workspace_tag}). Ask Owner to approve.`);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("routeRefreshAuthBtn").addEventListener("click", refreshRouteAuth);
document.getElementById("routeLogoutBtn").addEventListener("click", async () => {
  await api("/api/live-route/auth/logout", { method: "POST" });
  await Promise.all([refreshStudioAuth(), refreshRouteAuth()]);
  showToast("Live Route locked.");
});

document.getElementById("routeCreateInviteForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const res = await api("/api/live-route/admin/invites", {
      method: "POST",
      body: JSON.stringify({
        label: document.getElementById("inviteLabel").value,
        ttl_minutes: Number(document.getElementById("inviteTtl").value || 60),
        max_uses: Number(document.getElementById("inviteMaxUses").value || 1),
        allowed_targets: document.getElementById("inviteAllowedTargets").value,
      }),
    });
    const out = document.getElementById("generatedInviteOutput");
    out.value = res.code;
    document.getElementById("generatedInviteBox").classList.remove("hidden");
    showToast("Access code created! Copy it now — it is never shown again.");
    await refreshOwnerOverview();
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("copyInviteBtn").addEventListener("click", () => {
  const val = document.getElementById("generatedInviteOutput").value;
  if (val) navigator.clipboard.writeText(val).then(() => showToast("Copied one-time access code"));
});

document.getElementById("refreshAdminBtn").addEventListener("click", refreshOwnerOverview);
document.getElementById("routeKillAllBtn").addEventListener("click", async () => {
  try {
    const res = await api("/api/live-route/admin/kill-all", { method: "POST" });
    showToast(`Emergency kill complete (revoked ${res.revoked_workspaces} workspace grant(s)).`);
    await refreshOwnerOverview();
    await pollRouteStatus();
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("routeVerifyBtn").addEventListener("click", async () => {
  if (!state.selectedUid) return showToast("Select Account A in Section 1 first.", true);
  try {
    const res = await api("/api/live-route/verify", {
      method: "POST",
      body: JSON.stringify({
        uid: state.selectedUid,
        target_uid: document.getElementById("routeTargetUid").value,
        target_sid: document.getElementById("routeTargetSid").value,
        share_link: document.getElementById("routeShareLink").value,
      }),
    });
    const t = res.target;
    document.getElementById("routeTargetUid").value = t.target_uid;
    document.getElementById("routeVerifyInfo").textContent = `Verified live: ${t.target_nickname || t.target_uid} (live_id=${t.live_id}, room_id=${t.room_id})`;
    showToast(`Target B verified: live_id=${t.live_id}`);
  } catch (err) {
    document.getElementById("routeVerifyInfo").textContent = err.message;
    showToast(err.message, true);
  }
});

document.getElementById("routeStartBtn").addEventListener("click", async () => {
  if (!state.selectedUid) return showToast("Select Account A in Section 1 first.", true);
  try {
    const res = await api("/api/live-route/start", {
      method: "POST",
      body: JSON.stringify({
        uid: state.selectedUid,
        target_uid: document.getElementById("routeTargetUid").value,
        target_sid: document.getElementById("routeTargetSid").value,
        share_link: document.getElementById("routeShareLink").value,
        media_mode: document.getElementById("routeMediaMode").value,
        source_path: document.getElementById("routeSourcePath").value,
        audio_path: document.getElementById("routeAudioPath").value,
      }),
    });
    await pollRouteStatus();
    showToast(`Live Route active (${res.status.switch_mode})`);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("routeStopBtn").addEventListener("click", async () => {
  try {
    await api("/api/live-route/stop", { method: "POST" });
    await pollRouteStatus();
    showToast("Live Route stopped and Target B restored.");
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("studioUnlockForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = document.getElementById("studioSecretInput");
  const secret = input.value;
  input.value = "";
  try {
    const res = await api("/api/studio/auth/unlock", {
      method: "POST",
      body: JSON.stringify({ secret, mode: "auto" }),
    });
    await refreshStudioAuth();
    await Promise.all([refreshRouteAuth(), pollStatus(), pollRouteStatus(), pollKtvStatus()]);
    const msg =
      res.scope === "ktv_only"
        ? "KTV PIN accepted — KTV Route unlocked."
        : res.scope === "live_only"
          ? "Normal Live PIN accepted — Normal Go Live unlocked."
          : "Live Password accepted — Full Live Studio unlocked.";
    showToast(msg);
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("gateInviteForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = document.getElementById("gateInviteInput");
  const code = input.value;
  input.value = "";
  try {
    await api("/api/live-route/auth/redeem", { method: "POST", body: JSON.stringify({ code }) });
    await refreshStudioAuth();
    await refreshRouteAuth();
    await pollRouteStatus();
    showToast("Guest Live Route pass accepted.");
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("studioLogoutBtn").addEventListener("click", async () => {
  try {
    await api("/api/studio/auth/logout", { method: "POST" });
    await refreshStudioAuth();
    showToast("Studio locked.");
  } catch (err) {
    showToast(err.message, true);
  }
});

document.getElementById("ktvMediaMode").addEventListener("change", updateKtvMediaInputs);

document.getElementById("ktvSavedAudioSelect").addEventListener("change", (e) => {
  if (e.target.value) {
    document.getElementById("ktvAudioPath").value = e.target.value;
  }
});

document.getElementById("ktvAudioFileInput").addEventListener("change", async (e) => {
  const file = e.target.files && e.target.files[0];
  if (!file) return;
  const st = document.getElementById("ktvUploadStatus");
  st.textContent = "Uploading audio...";
  const fd = new FormData();
  fd.append("file", file);
  try {
    const res = await fetch("/api/media/upload", { method: "POST", credentials: "same-origin", body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `Upload failed HTTP ${res.status}`);
    await loadMediaFiles(data.file.path);
    st.textContent = `Uploaded ${data.file.name}`;
    showToast(`Uploaded ${data.file.name}`);
  } catch (err) {
    st.textContent = err.message;
    showToast(err.message, true);
  }
});

document.getElementById("ktvVerifyBtn").addEventListener("click", async () => {
  if (!state.selectedUid) return showToast("Select Account A in Section 1 first.", true);
  try {
    const ktvFlavor = document.getElementById("ktvFlavorSelect")?.value || state.selectedFlavor;
    const res = await api("/api/ktv-route/verify", {
      method: "POST",
      body: JSON.stringify({
        uid: state.selectedUid,
        flavor: ktvFlavor,
        room_query: document.getElementById("ktvRoomQuery").value,
        room_password: document.getElementById("ktvRoomPassword").value,
        target_uid: document.getElementById("ktvTargetUid").value,
        target_sid: document.getElementById("ktvTargetSid").value,
      }),
    });
    const k = res.ktv;
    if (k.target_uid) document.getElementById("ktvTargetUid").value = k.target_uid;
    document.getElementById("ktvVerifyInfo").textContent =
      `Room ${k.room_id} (${k.room_title}) · Singer UID: ${k.current_singer_uid || "none"} · Status: ${k.status_label} · Singing ID: ${k.singing_id} · Elapsed: ${k.current_time_sec}/${k.duration_sec}s · stream_type=${k.stream_type || 0} · apub=${k.apub_scheme || "none"} · aply=${k.aply_scheme || "none"} · rtags=${(k.response_tags || []).join(",")} · stags=${(k.singer_tags || []).join(",")}${(k.stream_keys && k.stream_keys.length) ? " · keys=" + k.stream_keys.join(",") : ""}`;
    showToast(`KTV turn checked (${k.status_label})`);
  } catch (err) {
    document.getElementById("ktvVerifyInfo").textContent = err.message;
    showToast(err.message, true);
  }
});

document.getElementById("ktvStartBtn").addEventListener("click", async () => {
  if (!state.selectedUid) {
    const msg = "Select Account A in Section 1 first.";
    document.getElementById("ktvVerifyInfo").textContent = msg;
    return showToast(msg, true);
  }
  const btn = document.getElementById("ktvStartBtn");
  btn.disabled = true;
  document.getElementById("ktvVerifyInfo").textContent = "Connecting to KTV room & verifying singer...";
  try {
    const ktvFlavor = document.getElementById("ktvFlavorSelect")?.value || state.selectedFlavor;
    const res = await api("/api/ktv-route/start", {
      method: "POST",
      body: JSON.stringify({
        uid: state.selectedUid,
        flavor: ktvFlavor,
        room_query: document.getElementById("ktvRoomQuery").value,
        room_password: document.getElementById("ktvRoomPassword").value,
        target_uid: document.getElementById("ktvTargetUid").value,
        target_sid: document.getElementById("ktvTargetSid").value,
        media_mode: document.getElementById("ktvMediaMode").value,
        audio_path: document.getElementById("ktvAudioPath").value,
      }),
    });
    await pollKtvStatus();
    document.getElementById("ktvVerifyInfo").textContent = `Streaming active (singing_id=${res.status.singing_id}, scheme=${res.status.apub_scheme})`;
    showToast(`KTV Route active (singing_id=${res.status.singing_id})`);
  } catch (err) {
    btn.disabled = false;
    document.getElementById("ktvVerifyInfo").textContent = `Start failed: ${err.message}`;
    const logs = document.getElementById("ktvLogs");
    if (logs) logs.textContent = `ERROR: ${err.message}\n` + logs.textContent;
    showToast(err.message, true);
  }
});

document.getElementById("ktvStopBtn").addEventListener("click", async () => {
  try {
    await api("/api/ktv-route/stop", { method: "POST" });
    await pollKtvStatus();
    showToast("KTV Route stopped.");
  } catch (err) {
    showToast(err.message, true);
  }
});
