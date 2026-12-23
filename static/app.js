(() => {
  "use strict";

  const TOKEN_KEY = "alexabitchord_api_token";
  const els = {
    alexaBadge: document.getElementById("alexaBadge"),
    cacheBadge: document.getElementById("cacheBadge"),
    deviceSelect: document.getElementById("deviceSelect"),
    settingsBtn: document.getElementById("settingsBtn"),
    closeSettingsBtn: document.getElementById("closeSettingsBtn"),
    eqBars: document.getElementById("eqBars"),
    nowTitle: document.getElementById("nowTitle"),
    nowArtist: document.getElementById("nowArtist"),
    nowCodec: document.getElementById("nowCodec"),
    wsBadge: document.getElementById("wsBadge"),
    seekBar: document.getElementById("seekBar"),
    timeCurrent: document.getElementById("timeCurrent"),
    timeTotal: document.getElementById("timeTotal"),
    shuffleBtn: document.getElementById("shuffleBtn"),
    prevBtn: document.getElementById("prevBtn"),
    playPauseBtn: document.getElementById("playPauseBtn"),
    playIcon: document.getElementById("playIcon"),
    pauseIcon: document.getElementById("pauseIcon"),
    nextBtn: document.getElementById("nextBtn"),
    repeatBtn: document.getElementById("repeatBtn"),
    repeatDot: document.getElementById("repeatDot"),
    volumeBar: document.getElementById("volumeBar"),
    volumeValue: document.getElementById("volumeValue"),
    statusLine: document.getElementById("statusLine"),
    dropZone: document.getElementById("dropZone"),
    fileInput: document.getElementById("fileInput"),
    queueCount: document.getElementById("queueCount"),
    queueList: document.getElementById("queueList"),
    authDialog: document.getElementById("authDialog"),
    authForm: document.getElementById("authForm"),
    apiTokenInput: document.getElementById("apiTokenInput"),
    authError: document.getElementById("authError"),
    settingsDialog: document.getElementById("settingsDialog"),
    alexaDetail: document.getElementById("alexaDetail"),
    alexaCookieInput: document.getElementById("alexaCookieInput"),
    saveAlexaBtn: document.getElementById("saveAlexaBtn"),
    refreshDevicesBtn: document.getElementById("refreshDevicesBtn"),
    clearAlexaBtn: document.getElementById("clearAlexaBtn"),
    alexaActionMsg: document.getElementById("alexaActionMsg"),
    signOutBtn: document.getElementById("signOutBtn"),
  };

  let apiToken = localStorage.getItem(TOKEN_KEY) || "";
  let state = null;
  let stateSyncPerf = performance.now();
  let ws = null;
  let wsRetry = 0;
  let seeking = false;
  let volumeTimer = null;

  function fmtTime(ms) {
    const total = Math.max(0, Math.floor((ms || 0) / 1000));
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function fmtBytesMb(bytes) {
    return (bytes / (1024 * 1024)).toFixed(1);
  }

  function setStatus(text, isError = false) {
    els.statusLine.textContent = text || "";
    els.statusLine.classList.toggle("is-error", Boolean(isError));
  }

  function currentTrack() {
    if (!state || !state.current_track_id) return null;
    return (state.queue || []).find((t) => t.id === state.current_track_id) || null;
  }

  function interpolatedOffsetMs() {
    if (!state) return 0;
    const base = state.offset_ms || 0;
    if (!state.is_playing) return base;
    const elapsed = Math.max(0, performance.now() - stateSyncPerf);
    const cur = currentTrack();
    const pos = base + elapsed;
    return cur && cur.duration_ms > 0 ? Math.min(pos, cur.duration_ms) : pos;
  }

  async function apiFetch(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (apiToken) headers.set("Authorization", `Bearer ${apiToken}`);
    const resp = await fetch(path, { ...options, headers });
    if (resp.status === 401 || resp.status === 503) {
      let detail = `HTTP ${resp.status}`;
      try {
        detail = (await resp.json()).detail || detail;
      } catch (_) {}
      if (resp.status === 401) showAuthDialog(detail);
      throw new Error(detail);
    }
    if (!resp.ok) {
      let detail = `Request failed (${resp.status})`;
      try {
        detail = (await resp.json()).detail || detail;
      } catch (_) {}
      throw new Error(detail);
    }
    return resp.json();
  }

  function showAuthDialog(msg = "") {
    if (msg) {
      els.authError.textContent = msg;
      els.authError.classList.remove("hidden");
    } else {
      els.authError.classList.add("hidden");
    }
    if (!els.authDialog.open) els.authDialog.showModal();
  }

  function closeWs() {
    if (ws) {
      ws.onclose = null;
      ws.close();
      ws = null;
    }
  }

  function connectWs() {
    closeWs();
    if (!apiToken) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${location.host}/api/ws?token=${encodeURIComponent(apiToken)}`;
    els.wsBadge.textContent = "Connecting…";
    const sock = new WebSocket(url);
    ws = sock;

    sock.onopen = () => {
      wsRetry = 0;
      els.wsBadge.textContent = "Live";
    };

    sock.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "state") applyState(msg);
      } catch (_) {}
    };

    sock.onclose = (ev) => {
      if (ev.code === 1008) {
        els.wsBadge.textContent = "Auth failed";
        showAuthDialog("Invalid API token.");
        return;
      }
      els.wsBadge.textContent = "Reconnecting…";
      wsRetry = Math.min(wsRetry + 1, 6);
      setTimeout(connectWs, Math.min(1000 * 2 ** wsRetry, 15000));
    };
  }

  function applyState(next) {
    state = next;
    stateSyncPerf = performance.now();

    const cur = currentTrack();
    els.nowTitle.textContent = cur ? cur.title : "Nothing queued";
    els.nowArtist.textContent = cur
      ? cur.artist || cur.filename
      : "Upload MP3, M4A, FLAC, Opus, or WAV to begin.";

    if (cur && cur.codec) {
      els.nowCodec.textContent = cur.codec.toUpperCase();
      els.nowCodec.classList.remove("hidden");
    } else {
      els.nowCodec.classList.add("hidden");
    }

    const playing = Boolean(state.is_playing);
    els.eqBars.classList.toggle("playing", playing);
    els.playIcon.classList.toggle("hidden", playing);
    els.pauseIcon.classList.toggle("hidden", !playing);

    els.shuffleBtn.classList.toggle("active", Boolean(state.shuffle));
    els.shuffleBtn.setAttribute("aria-pressed", String(Boolean(state.shuffle)));

    const rep = state.repeat_mode || "off";
    els.repeatBtn.classList.toggle("active", rep !== "off");
    els.repeatDot.classList.toggle("hidden", rep !== "one");
    els.repeatBtn.title = `Repeat mode: ${rep}`;
    els.repeatBtn.setAttribute("aria-label", `Repeat mode: ${rep}`);

    if (document.activeElement !== els.volumeBar) {
      els.volumeBar.value = String(state.volume ?? 50);
      els.volumeValue.textContent = `${state.volume ?? 50}%`;
    }

    els.cacheBadge.textContent = `${fmtBytesMb(state.cache_used_bytes || 0)} / ${Math.round((state.cache_max_bytes || 0) / (1024 * 1024))} MB`;

    if (state.alexa) renderAlexaStatus(state.alexa);
    if (state.last_error) {
      setStatus(`Alexa error: ${state.last_error}`, true);
    } else if (state.last_event) {
      setStatus(`Last Echo event: ${state.last_event}`);
    }

    renderQueue();
    updateProgress();
  }

  function renderAlexaStatus(alexa) {
    els.alexaBadge.className = "pill";
    if (alexa.connected) {
      els.alexaBadge.textContent = `Echo Ready (${alexa.device_count})`;
      els.alexaBadge.classList.add("pill-ok");
      els.alexaDetail.textContent = `Connected to ${alexa.domain} (${alexa.locale}). Invocation phrase: "${alexa.skill_invocation}".`;
    } else if (alexa.configured) {
      els.alexaBadge.textContent = "Re-auth Alexa";
      els.alexaBadge.classList.add("pill-warn");
      els.alexaDetail.textContent = alexa.last_error || "Saved Amazon session expired. Re-import cookies below.";
    } else {
      els.alexaBadge.textContent = "Voice-only";
      els.alexaBadge.classList.add("pill-muted");
      els.alexaDetail.textContent = `Not connected — voice command "Alexa, open ${alexa.skill_invocation}" still works.`;
    }
  }

  function renderDevices(devices) {
    const selected = state ? state.target_device_id : "";
    els.deviceSelect.replaceChildren();
    if (!devices || devices.length === 0) {
      const opt = document.createElement("option");
      opt.value = selected || "";
      opt.textContent = (state && state.target_device_name) || "Default Echo";
      els.deviceSelect.appendChild(opt);
      return;
    }
    for (const d of devices) {
      const opt = document.createElement("option");
      opt.value = d.id;
      opt.textContent = `${d.name}${d.is_group ? " (Group)" : ""}`;
      if (d.id === selected) opt.selected = true;
      els.deviceSelect.appendChild(opt);
    }
  }

  function renderQueue() {
    const queue = (state && state.queue) || [];
    els.queueCount.textContent = `${queue.length} track${queue.length === 1 ? "" : "s"}`;
    els.queueList.replaceChildren();

    if (queue.length === 0) {
      const li = document.createElement("li");
      li.className = "empty-queue";
      li.textContent = "Queue is empty. Drop audio files above to upload.";
      els.queueList.appendChild(li);
      return;
    }

    queue.forEach((track, idx) => {
      const li = document.createElement("li");
      li.className = `queue-item${track.id === state.current_track_id ? " is-current" : ""}`;

      const main = document.createElement("button");
      main.type = "button";
      main.className = "queue-item-main";
      main.disabled = track.status !== "ready";
      main.addEventListener("click", () => runControl("/api/control/play", { track_id: track.id, offset_ms: 0 }));

      const title = document.createElement("span");
      title.className = "queue-title";
      title.textContent = track.title;

      const sub = document.createElement("span");
      sub.className = "queue-sub tabular";
      const info = document.createElement("span");
      info.textContent = `${track.artist || track.filename}${track.duration_ms ? ` · ${fmtTime(track.duration_ms)}` : ""}`;
      sub.appendChild(info);

      if (track.status !== "ready") {
        const chip = document.createElement("span");
        chip.className = `chip ${track.status === "error" ? "chip-err" : "chip-warn"}`;
        chip.textContent = track.status === "error" ? (track.error ? "error" : "failed") : track.status;
        if (track.error) chip.title = track.error;
        sub.appendChild(chip);
      }

      main.append(title, sub);

      const actions = document.createElement("div");
      actions.className = "queue-actions";

      const up = document.createElement("button");
      up.type = "button";
      up.className = "mini-btn";
      up.textContent = "↑";
      up.title = "Move up";
      up.disabled = idx === 0;
      up.addEventListener("click", () => apiFetch("/api/queue/move", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ from_index: idx, to_index: idx - 1 }),
      }).catch((e) => setStatus(e.message, true)));

      const down = document.createElement("button");
      down.type = "button";
      down.className = "mini-btn";
      down.textContent = "↓";
      down.title = "Move down";
      down.disabled = idx === queue.length - 1;
      down.addEventListener("click", () => apiFetch("/api/queue/move", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ from_index: idx, to_index: idx + 1 }),
      }).catch((e) => setStatus(e.message, true)));

      const del = document.createElement("button");
      del.type = "button";
      del.className = "mini-btn del";
      del.textContent = "✕";
      del.title = "Remove track";
      del.addEventListener("click", () => apiFetch(`/api/tracks/${encodeURIComponent(track.id)}`, { method: "DELETE" })
        .catch((e) => setStatus(e.message, true)));

      actions.append(up, down, del);
      li.append(main, actions);
      els.queueList.appendChild(li);
    });
  }

  function updateProgress() {
    const cur = currentTrack();
    const dur = cur && cur.duration_ms > 0 ? cur.duration_ms : 0;
    const pos = seeking ? (Number(els.seekBar.value) / 1000) * dur : interpolatedOffsetMs();
    els.timeCurrent.textContent = fmtTime(pos);
    els.timeTotal.textContent = fmtTime(dur);
    if (!seeking) {
      els.seekBar.value = dur > 0 ? String(Math.round((pos / dur) * 1000)) : "0";
      els.seekBar.disabled = dur <= 0;
    }
  }

  async function runControl(path, body = null) {
    try {
      const res = await apiFetch(path, {
        method: "POST",
        headers: body ? { "Content-Type": "application/json" } : {},
        body: body ? JSON.stringify(body) : undefined,
      });
      if (res && res.triggered_alexa === false && res.alexa_error) {
        setStatus(`Queued locally (${res.alexa_error})`, true);
      }
    } catch (e) {
      setStatus(e.message, true);
    }
  }

  async function uploadFiles(fileList) {
    const files = Array.from(fileList || []);
    for (const file of files) {
      const form = new FormData();
      form.append("file", file);
      setStatus(`Uploading ${file.name}…`);
      try {
        await apiFetch("/api/tracks", { method: "POST", body: form });
        setStatus(`Uploaded ${file.name}`);
      } catch (e) {
        setStatus(`Upload failed (${file.name}): ${e.message}`, true);
      }
    }
  }

  async function loadInitial() {
    try {
      const snap = await apiFetch("/api/state");
      applyState(snap);
      const dev = await apiFetch("/api/devices");
      renderDevices(dev.devices || []);
      connectWs();
    } catch (_) {}
  }

  // Event bindings
  els.authForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    apiToken = els.apiTokenInput.value.trim();
    if (!apiToken) return;
    localStorage.setItem(TOKEN_KEY, apiToken);
    try {
      const snap = await apiFetch("/api/state");
      els.authDialog.close();
      applyState(snap);
      const dev = await apiFetch("/api/devices");
      renderDevices(dev.devices || []);
      connectWs();
    } catch (err) {
      els.authError.textContent = err.message;
      els.authError.classList.remove("hidden");
    }
  });

  els.playPauseBtn.addEventListener("click", () => {
    if (state && state.is_playing) {
      runControl("/api/control/pause");
    } else {
      runControl("/api/control/play", {});
    }
  });

  els.nextBtn.addEventListener("click", () => runControl("/api/control/next"));
  els.prevBtn.addEventListener("click", () => runControl("/api/control/previous"));

  els.shuffleBtn.addEventListener("click", () => {
    runControl("/api/control/mode", { shuffle: !(state && state.shuffle) });
  });

  els.repeatBtn.addEventListener("click", () => {
    const order = ["off", "all", "one"];
    const next = order[(order.indexOf((state && state.repeat_mode) || "off") + 1) % order.length];
    runControl("/api/control/mode", { repeat_mode: next });
  });

  els.seekBar.addEventListener("input", () => {
    seeking = true;
    updateProgress();
  });

  els.seekBar.addEventListener("change", () => {
    const cur = currentTrack();
    seeking = false;
    if (!cur || !cur.duration_ms) return;
    const offset = Math.round((Number(els.seekBar.value) / 1000) * cur.duration_ms);
    runControl("/api/control/seek", { offset_ms: offset });
  });

  els.volumeBar.addEventListener("input", () => {
    const vol = Number(els.volumeBar.value);
    els.volumeValue.textContent = `${vol}%`;
    clearTimeout(volumeTimer);
    volumeTimer = setTimeout(() => runControl("/api/control/volume", { volume: vol }), 500);
  });
  els.volumeBar.addEventListener("change", () => {
    const vol = Number(els.volumeBar.value);
    clearTimeout(volumeTimer);
    runControl("/api/control/volume", { volume: vol });
  });

  els.deviceSelect.addEventListener("change", () => {
    const device_id = els.deviceSelect.value;
    if (device_id) runControl("/api/control/device", { device_id });
  });

  els.dropZone.addEventListener("click", () => els.fileInput.click());
  els.dropZone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      els.fileInput.click();
    }
  });
  els.fileInput.addEventListener("change", () => {
    uploadFiles(els.fileInput.files);
    els.fileInput.value = "";
  });

  ["dragenter", "dragover"].forEach((evt) => {
    els.dropZone.addEventListener(evt, (e) => {
      e.preventDefault();
      els.dropZone.classList.add("dragover");
    });
  });
  ["dragleave", "drop"].forEach((evt) => {
    els.dropZone.addEventListener(evt, (e) => {
      e.preventDefault();
      els.dropZone.classList.remove("dragover");
    });
  });
  els.dropZone.addEventListener("drop", (e) => uploadFiles(e.dataTransfer.files));

  els.settingsBtn.addEventListener("click", () => {
    els.alexaActionMsg.textContent = "";
    els.settingsDialog.showModal();
  });
  els.closeSettingsBtn.addEventListener("click", () => els.settingsDialog.close());

  els.saveAlexaBtn.addEventListener("click", async () => {
    const payload = els.alexaCookieInput.value.trim();
    if (!payload) {
      els.alexaActionMsg.textContent = "Paste a cookie export or refresh token JSON first.";
      return;
    }
    els.alexaActionMsg.textContent = "Connecting to Amazon…";
    try {
      const res = await apiFetch("/api/auth/alexa", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ payload }),
      });
      els.alexaCookieInput.value = "";
      renderAlexaStatus(res.alexa);
      renderDevices(res.devices || []);
      els.alexaActionMsg.textContent = `Connected! Found ${(res.devices || []).length} Echo devices/groups.`;
    } catch (e) {
      els.alexaActionMsg.textContent = `Failed: ${e.message}`;
    }
  });

  els.refreshDevicesBtn.addEventListener("click", async () => {
    els.alexaActionMsg.textContent = "Refreshing devices…";
    try {
      const res = await apiFetch("/api/devices?refresh=true");
      renderDevices(res.devices || []);
      renderAlexaStatus(res.alexa);
      els.alexaActionMsg.textContent = `Found ${(res.devices || []).length} devices/groups.`;
    } catch (e) {
      els.alexaActionMsg.textContent = e.message;
    }
  });

  els.clearAlexaBtn.addEventListener("click", async () => {
    try {
      const res = await apiFetch("/api/auth/alexa", { method: "DELETE" });
      renderAlexaStatus(res.alexa);
      renderDevices([]);
      els.alexaActionMsg.textContent = "Disconnected.";
    } catch (e) {
      els.alexaActionMsg.textContent = e.message;
    }
  });

  els.signOutBtn.addEventListener("click", () => {
    localStorage.removeItem(TOKEN_KEY);
    apiToken = "";
    closeWs();
    els.settingsDialog.close();
    showAuthDialog("");
  });

  document.addEventListener("keydown", (e) => {
    const tag = (e.target && e.target.tagName) || "";
    if (["INPUT", "TEXTAREA", "SELECT", "BUTTON"].includes(tag) || els.settingsDialog.open || els.authDialog.open) return;
    if (e.code === "Space") {
      e.preventDefault();
      els.playPauseBtn.click();
    } else if (e.key === "ArrowRight") {
      const cur = currentTrack();
      if (cur && cur.duration_ms) runControl("/api/control/seek", { offset_ms: Math.min(cur.duration_ms, interpolatedOffsetMs() + 10000) });
    } else if (e.key === "ArrowLeft") {
      const cur = currentTrack();
      if (cur && cur.duration_ms) runControl("/api/control/seek", { offset_ms: Math.max(0, interpolatedOffsetMs() - 10000) });
    }
  });

  setInterval(updateProgress, 250);

  if (apiToken) {
    loadInitial();
  } else {
    showAuthDialog("");
  }
})();
