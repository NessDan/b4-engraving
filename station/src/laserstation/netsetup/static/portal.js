"use strict";

(function () {
  const state = {
    networks: [],
    selectedSsid: "",
    selectedSecured: true,
    studioConfigured: true,
    lanUrl: "",
    busy: false,
  };

  const els = {
    hotspotPill: document.getElementById("hotspot-pill"),
    errorBanner: document.getElementById("error-banner"),
    setupForm: document.getElementById("setup-form"),
    rescanBtn: document.getElementById("rescan-btn"),
    scanStatus: document.getElementById("scan-status"),
    networkList: document.getElementById("network-list"),
    ssidInput: document.getElementById("ssid-input"),
    wifiPassword: document.getElementById("wifi-password"),
    wifiPasswordHint: document.getElementById("wifi-password-hint"),
    toggleWifiPw: document.getElementById("toggle-wifi-pw"),
    accessConfigured: document.getElementById("access-configured"),
    accessPicker: document.getElementById("access-picker"),
    authNone: document.getElementById("auth-none"),
    authPassword: document.getElementById("auth-password"),
    studioPasswordFields: document.getElementById("studio-password-fields"),
    studioPassword: document.getElementById("studio-password"),
    studioPasswordConfirm: document.getElementById("studio-password-confirm"),
    toggleStudioPw: document.getElementById("toggle-studio-pw"),
    connectBtn: document.getElementById("connect-btn"),
    connectingCard: document.getElementById("connecting-card"),
    connectingHeading: document.getElementById("connecting-heading"),
    connectingCopy: document.getElementById("connecting-copy"),
    connectingUrl: document.getElementById("connecting-url"),
  };

  function showError(message) {
    if (!message) {
      els.errorBanner.textContent = "";
      els.errorBanner.hidden = true;
      return;
    }
    els.errorBanner.textContent = message;
    els.errorBanner.hidden = false;
  }

  function clearChildren(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function signalLevel(signal) {
    if (signal >= 75) return 4;
    if (signal >= 50) return 3;
    if (signal >= 25) return 2;
    return 1;
  }

  function buildSignalBars(signal) {
    const level = signalLevel(signal);
    const wrap = document.createElement("span");
    wrap.className = "bars";
    wrap.setAttribute("aria-label", "Signal " + String(signal) + "%");
    for (let i = 1; i <= 4; i += 1) {
      const bar = document.createElement("span");
      bar.className = "bar bar-" + String(i) + (i <= level ? " on" : "");
      wrap.appendChild(bar);
    }
    return wrap;
  }

  function updatePasswordHint() {
    if (state.selectedSsid && !state.selectedSecured) {
      els.wifiPasswordHint.textContent = "Open network — no password needed";
    } else {
      els.wifiPasswordHint.textContent = "Leave blank for an open network";
    }
  }

  function selectNetwork(ssid, secured) {
    state.selectedSsid = ssid;
    state.selectedSecured = secured;
    els.ssidInput.value = ssid;
    updatePasswordHint();
    renderNetworks();
  }

  function renderNetworks() {
    clearChildren(els.networkList);
    if (!state.networks.length) {
      els.scanStatus.textContent =
        "No networks found yet. Tap Rescan or type your Wi-Fi name below.";
      return;
    }
    els.scanStatus.textContent = "Tap your Wi-Fi network, or type a hidden network name below.";
    for (const net of state.networks) {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "net-item";
      item.setAttribute("role", "option");
      item.setAttribute("aria-selected", net.ssid === state.selectedSsid ? "true" : "false");

      const name = document.createElement("span");
      name.className = "net-name";
      name.textContent = net.ssid;

      const meta = document.createElement("span");
      meta.className = "net-meta";

      const sec = document.createElement("span");
      sec.className = "net-sec";
      sec.textContent = net.secured ? (net.security || "Secured") : "Open";

      meta.appendChild(sec);
      meta.appendChild(buildSignalBars(Number(net.signal) || 0));
      item.appendChild(name);
      item.appendChild(meta);

      item.addEventListener("click", function () {
        selectNetwork(net.ssid, Boolean(net.secured));
        if (net.secured) {
          els.wifiPassword.focus();
        }
      });

      els.networkList.appendChild(item);
    }
  }

  function renderAccessSection() {
    if (state.studioConfigured) {
      els.accessConfigured.hidden = false;
      els.accessPicker.hidden = true;
    } else {
      els.accessConfigured.hidden = true;
      els.accessPicker.hidden = false;
      els.studioPasswordFields.hidden = !els.authPassword.checked;
    }
  }

  function showConnecting(ssid, lanUrl) {
    els.setupForm.hidden = true;
    showError("");
    els.connectingHeading.textContent = "Connecting to " + ssid + "…";
    els.connectingCopy.textContent =
      "This setup hotspot is turning off now. Reconnect your phone or laptop to " +
      ssid +
      ", then open the studio address below.";
    els.connectingUrl.textContent = lanUrl || state.lanUrl;
    els.connectingCard.hidden = false;
  }

  function toggleVisibility(input, button) {
    const showing = input.type === "text";
    input.type = showing ? "password" : "text";
    button.textContent = showing ? "Show" : "Hide";
    button.setAttribute("aria-pressed", showing ? "false" : "true");
  }

  async function apiJson(path, options) {
    const resp = await fetch(path, options);
    let data = {};
    try {
      data = await resp.json();
    } catch (_err) {
      data = {};
    }
    if (!resp.ok) {
      const msg = typeof data.error === "string" ? data.error : "Request failed.";
      throw new Error(msg);
    }
    return data;
  }

  async function loadStatus() {
    try {
      const data = await apiJson("/api/status", { method: "GET" });
      if (data.hotspot_ssid) {
        els.hotspotPill.textContent = data.hotspot_ssid;
      }
      state.studioConfigured = Boolean(data.studio_configured);
      state.lanUrl = typeof data.lan_url === "string" ? data.lan_url : "";
      state.networks = Array.isArray(data.networks) ? data.networks : [];
      renderAccessSection();
      renderNetworks();
      if (data.last_error) {
        showError(data.last_error);
      }
      if (data.connecting && data.connecting_ssid) {
        showConnecting(data.connecting_ssid, state.lanUrl);
      } else if (state.networks.length === 0) {
        rescan({ preserveError: true });
      }
    } catch (err) {
      showError(err instanceof Error ? err.message : "Could not load setup status.");
      els.scanStatus.textContent = "Could not load nearby networks.";
    }
  }

  async function rescan(opts) {
    if (state.busy) return;
    const preserveError = Boolean(opts && opts.preserveError);
    state.busy = true;
    els.rescanBtn.disabled = true;
    els.rescanBtn.textContent = "Scanning…";
    els.scanStatus.textContent = "Scanning for Wi-Fi networks…";
    if (!preserveError) {
      showError("");
    }
    try {
      const data = await apiJson("/api/rescan", {
        method: "POST",
        headers: { "X-Netsetup": "1" },
      });
      state.networks = Array.isArray(data.networks) ? data.networks : [];
      renderNetworks();
    } catch (err) {
      showError(err instanceof Error ? err.message : "Wi-Fi scan failed.");
    } finally {
      state.busy = false;
      els.rescanBtn.disabled = false;
      els.rescanBtn.textContent = "Rescan";
    }
  }

  async function handleSubmit(event) {
    event.preventDefault();
    if (state.busy) return;
    showError("");

    const ssid = els.ssidInput.value.trim();
    if (!ssid) {
      showError("Choose or enter a Wi-Fi network name.");
      els.ssidInput.focus();
      return;
    }

    const body = {
      ssid: ssid,
      password: els.wifiPassword.value,
    };

    if (!state.studioConfigured) {
      const mode = els.authPassword.checked ? "password" : "none";
      body.auth_mode = mode;
      if (mode === "password") {
        const pw = els.studioPassword.value;
        const confirm = els.studioPasswordConfirm.value;
        if (pw.length < 8) {
          showError("Studio password needs at least 8 characters.");
          els.studioPassword.focus();
          return;
        }
        if (pw !== confirm) {
          showError("Studio passwords do not match.");
          els.studioPasswordConfirm.focus();
          return;
        }
        body.studio_password = pw;
      }
    }

    state.busy = true;
    els.connectBtn.disabled = true;
    els.connectBtn.textContent = "Saving…";
    try {
      const data = await apiJson("/api/connect", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Netsetup": "1",
        },
        body: JSON.stringify(body),
      });
      showConnecting(data.ssid || ssid, data.lan_url || state.lanUrl);
    } catch (err) {
      showError(err instanceof Error ? err.message : "Could not start Wi-Fi connection.");
      state.busy = false;
      els.connectBtn.disabled = false;
      els.connectBtn.textContent = "Connect & Save";
    }
  }

  els.rescanBtn.addEventListener("click", function () {
    rescan();
  });
  els.setupForm.addEventListener("submit", handleSubmit);
  els.ssidInput.addEventListener("input", function () {
    const typed = els.ssidInput.value.trim();
    const matched = state.networks.find(function (net) {
      return net.ssid === typed;
    });
    state.selectedSsid = matched ? matched.ssid : "";
    state.selectedSecured = matched ? Boolean(matched.secured) : true;
    updatePasswordHint();
    renderNetworks();
  });
  els.authNone.addEventListener("change", renderAccessSection);
  els.authPassword.addEventListener("change", renderAccessSection);
  els.toggleWifiPw.addEventListener("click", function () {
    toggleVisibility(els.wifiPassword, els.toggleWifiPw);
  });
  els.toggleStudioPw.addEventListener("click", function () {
    toggleVisibility(els.studioPassword, els.toggleStudioPw);
  });

  loadStatus();
})();
