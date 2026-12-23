/**
 * Settings, Backup & Retention module — read-only approved defaults, live Option B
 * retained counts, honest integration status, admin Gmail OAuth controls, and
 * admin-confirmed manual purge. Never renders tokens or secrets in the browser.
 */
(function () {
  const COUNT_LABELS = {
    users: "Users (Admins & Staff)",
    assets: "Current Assets",
    pending_updates: "Pending Updates",
    renewal_events: "Renewal Events",
    contacts: "Authorised Contacts",
    conversations: "Conversations",
    notifications: "Notification Logs",
    email_deliveries: "Email Deliveries",
    push_subscriptions: "Push Subscriptions",
    push_deliveries: "Push Deliveries",
    monitoring_logs: "Monitoring Logs",
    audit_records: "Audit Logs",
  };

  let currentGmailEnabled = false;
  let currentIncomingEnabled = false;
  let currentPushPublicKey = null;
  let currentPushIsDemo = false;

  function renderGmailCard(data) {
    const card = document.getElementById("gmailIntegrationCard");
    if (!card || !data) return;
    const gm = data.gmail || {};
    const worker = data.worker || {};
    const counts = data.delivery_counts || {};
    const status = gm.status || "NOT_CONFIGURED";
    currentGmailEnabled = Boolean(gm.email_delivery_enabled);

    const badge = document.getElementById("gmailConnBadge");
    const badgeMap = {
      CONNECTED: gm.email_delivery_enabled
        ? ["bg-success-subtle text-success-emphasis border", "Connected · Enabled"]
        : ["bg-warning-subtle text-warning-emphasis border", "Connected · Paused"],
      DISCONNECTED: ["bg-secondary-subtle text-secondary border", "Disconnected"],
      REVOKED: ["bg-danger-subtle text-danger-emphasis border", "Revoked · Reconnect"],
      ERROR: ["bg-danger-subtle text-danger-emphasis border", "Error"],
      NOT_CONFIGURED: ["bg-secondary-subtle text-secondary border", "Not configured"],
    };
    const [bCls, bTxt] = badgeMap[status] || badgeMap.NOT_CONFIGURED;
    badge.className = `badge ${bCls} extra-small`;
    badge.textContent = gm.is_demo ? `${bTxt} (DEMO)` : bTxt;

    document.getElementById("gmStatus").textContent = gm.is_demo ? `${status} (DEMO)` : status;
    document.getElementById("gmSender").textContent = gm.connected_email || "Not connected";
    const missing = (gm.config_readiness && gm.config_readiness.missing_keys) || [];
    document.getElementById("gmOAuthConfig").textContent = gm.oauth_configured
      ? "Configured (server env)"
      : missing.length
        ? `Missing: ${missing.join(", ")}`
        : "Not configured";
    document.getElementById("gmLastChecked").textContent = gm.last_checked_at_display || "Not recorded";
    document.getElementById("gmLastSent").textContent = gm.last_sent_at_display || "Not recorded";
    document.getElementById("gmWorkerStatus").textContent = worker.display_status || "Not started";
    document.getElementById("gmLastError").textContent = gm.last_error_summary || "—";

    document.getElementById("gmCountPending").textContent = String(counts.PENDING || 0);
    document.getElementById("gmCountRetry").textContent = String(counts.RETRY || 0);
    document.getElementById("gmCountFailed").textContent = String(counts.FAILED || 0);
    document.getElementById("gmCountBlocked").textContent = String(counts.BLOCKED || 0);

    const btnConnect = document.getElementById("btnGmailConnect");
    const btnToggle = document.getElementById("btnGmailToggleDelivery");
    const btnDisconnect = document.getElementById("btnGmailDisconnect");
    if (status === "CONNECTED") {
      btnConnect.classList.add("d-none");
      btnToggle.classList.remove("d-none");
      btnToggle.textContent = currentGmailEnabled ? "Disable Email Delivery" : "Enable Email Delivery";
      btnDisconnect.classList.remove("d-none");
    } else {
      btnConnect.classList.remove("d-none");
      btnToggle.classList.add("d-none");
      btnDisconnect.classList.add("d-none");
    }

    currentIncomingEnabled = Boolean(gm.incoming_reply_enabled);
    const readGranted = Boolean(gm.incoming_read_scope_granted);
    const scopeBadge = document.getElementById("gmIncomingScopeBadge");
    const btnConnectIn = document.getElementById("btnGmailConnectIncoming");
    const btnToggleIn = document.getElementById("btnGmailToggleIncoming");
    const inStatus = document.getElementById("gmIncomingStatus");
    const inPoll = document.getElementById("gmLastIncomingPoll");
    const inErr = document.getElementById("gmLastIncomingError");
    if (scopeBadge) {
      scopeBadge.className = readGranted
        ? "badge bg-info-subtle text-info-emphasis border extra-small"
        : "badge bg-secondary-subtle text-secondary border extra-small";
      scopeBadge.textContent = readGranted ? "send + readonly granted" : "Send-only";
    }
    if (inStatus) {
      inStatus.textContent = currentIncomingEnabled ? "Enabled" : readGranted ? "Paused (scope granted)" : "Disabled (read scope required)";
    }
    if (inPoll) inPoll.textContent = gm.last_incoming_poll_at_display || "Not recorded";
    if (inErr) inErr.textContent = gm.last_incoming_error_summary || "—";
    if (btnToggleIn) {
      if (status === "CONNECTED" && readGranted) {
        btnToggleIn.classList.remove("d-none");
        btnToggleIn.textContent = currentIncomingEnabled ? "Disable Incoming Polling" : "Enable Incoming Polling";
      } else {
        btnToggleIn.classList.add("d-none");
      }
    }
    if (btnConnectIn) {
      btnConnectIn.textContent = readGranted ? "Reconnect (send + readonly)" : "Reconnect with Read-Only";
    }
  }

  async function loadGmailStatus() {
    if (!document.getElementById("gmailIntegrationCard")) return;
    try {
      const data = await ApiClient.get("/api/gmail/status");
      renderGmailCard(data);
    } catch (err) {
      if (err && err.status === 403) {
        document.getElementById("gmailIntegrationCard").classList.add("d-none");
        return;
      }
      RiUI.showGlobalAlert(err.message || "Failed to load Gmail integration status.", "danger");
    }
  }

  async function loadSettings() {
    try {
      const data = await ApiClient.get("/api/settings");
      const s = data.settings || {};
      document.getElementById("setThreshold").textContent = `${s.expiry_warning_threshold_days || 15} days (inclusive)`;
      document.getElementById("setRetentionDays").textContent = `${s.retention_period_days || 10} days (strict max)`;
      document.getElementById("setTimezone").textContent = s.default_timezone || "Asia/Kolkata";
      document.getElementById("setMonitorTime").textContent = `${s.daily_monitoring_time || "09:00"} IST`;
      document.getElementById("setWbState").textContent = s.workbook_active_state || "NO_ACTIVE_WORKBOOK";

      const intList = document.getElementById("settingsIntegrationList");
      intList.innerHTML = "";
      const intLabels = [
        ["SSL Active Scanning", data.integrations && data.integrations.ssl_active_scanning],
        ["Background Scheduler", data.integrations && data.integrations.background_scheduler],
        ["Gmail OAuth", data.integrations && data.integrations.gmail_oauth],
        ["Web Push (Browser/Mobile)", data.integrations && data.integrations.web_push],
        ["WhatsApp / SMS", data.integrations && data.integrations.whatsapp_sms],
        ["Gemini AI Assistant", data.integrations && data.integrations.gemini_ai],
        ["Automated Backups", data.integrations && data.integrations.automated_backups],
      ];
      intLabels.forEach(([label, val]) => {
        const li = RiUI.el("li", "list-group-item px-0 py-2 d-flex justify-content-between align-items-center");
        li.appendChild(RiUI.el("span", "text-muted", label));
        li.appendChild(RiUI.el("span", "badge bg-light text-secondary border fw-normal", val || "Not configured"));
        intList.appendChild(li);
      });

      const grid = document.getElementById("retentionCountsGrid");
      grid.innerHTML = "";
      const counts = (data.retention && data.retention.retained_counts) || {};
      Object.keys(COUNT_LABELS).forEach((key) => {
        const col = RiUI.el("div", "col-6 col-md-4 col-xl-3");
        const box = RiUI.el("div", "border rounded p-2 px-3 bg-white");
        box.appendChild(RiUI.el("div", "extra-small text-muted", COUNT_LABELS[key]));
        box.appendChild(RiUI.el("div", "fw-bold fs-5", String(counts[key] !== undefined ? counts[key] : 0)));
        col.appendChild(box);
        grid.appendChild(col);
      });

      const note = document.getElementById("physicalErasureNote");
      note.textContent = (data.retention && data.retention.physical_erasure_note) || "";
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to load settings overview.", "danger");
    }
  }

  function showCallbackBannerIfPresent() {
    const params = new URLSearchParams(window.location.search);
    const gm = params.get("gmail");
    if (gm === "connected") {
      RiUI.showGlobalAlert("Gmail OAuth connected. Outbound delivery stays paused until explicitly enabled.", "success");
    } else if (gm === "error") {
      const code = params.get("code") || "OAUTH_ERROR";
      RiUI.showGlobalAlert(`Gmail OAuth was not completed (${code}).`, "danger");
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    showCallbackBannerIfPresent();

    const btnPurge = document.getElementById("btnRunPurge");
    const btnConfirm = document.getElementById("btnConfirmPurge");
    if (btnPurge && btnConfirm) {
      btnPurge.addEventListener("click", () => {
        bootstrap.Modal.getOrCreateInstance(document.getElementById("purgeConfirmModal")).show();
      });
      btnConfirm.addEventListener("click", async () => {
        btnConfirm.disabled = true;
        try {
          const res = await ApiClient.post("/api/retention/purge", {});
          bootstrap.Modal.getOrCreateInstance(document.getElementById("purgeConfirmModal")).hide();
          const p = res.purged || {};
          const removedTotal =
            (p.workbooks_purged || 0) +
            (p.users_purged || 0) +
            (p.assets_purged || 0) +
            (p.pending_purged || 0) +
            (p.renewals_purged || 0) +
            (p.contacts_purged || 0) +
            (p.conversations_purged || 0) +
            (p.notifications_purged || 0) +
            (p.email_deliveries_purged || 0) +
            (p.push_deliveries_purged || 0) +
            (p.push_subscriptions_purged || 0) +
            (p.monitoring_purged || 0) +
            (p.audit_purged || 0) +
            (p.files_removed || 0);
          RiUI.showGlobalAlert(`Retention purge completed. Expired items removed: ${removedTotal}.`, "success");
          loadSettings();
          loadGmailStatus();
          loadPushStatus();
        } catch (err) {
          RiUI.showGlobalAlert(err.message || "Retention purge failed.", "danger");
        } finally {
          btnConfirm.disabled = false;
        }
      });
    }

    const btnConnect = document.getElementById("btnGmailConnect");
    if (btnConnect) {
      btnConnect.addEventListener("click", async () => {
        btnConnect.disabled = true;
        try {
          const res = await ApiClient.post("/api/gmail/oauth/start", {});
          if (res.authorization_url) {
            window.location.assign(res.authorization_url);
          } else {
            RiUI.showGlobalAlert(res.message || "Gmail OAuth is not configured for live redirect.", "warning");
          }
        } catch (err) {
          RiUI.showGlobalAlert(err.message || "Unable to initiate Gmail OAuth.", "danger");
        } finally {
          btnConnect.disabled = false;
        }
      });
    }

    const btnToggle = document.getElementById("btnGmailToggleDelivery");
    if (btnToggle) {
      btnToggle.addEventListener("click", async () => {
        btnToggle.disabled = true;
        try {
          await ApiClient.patch("/api/gmail/config", { email_delivery_enabled: !currentGmailEnabled });
          RiUI.showGlobalAlert(
            `Outbound Gmail delivery ${!currentGmailEnabled ? "enabled" : "disabled"}.`,
            "success"
          );
          loadGmailStatus();
          loadSettings();
        } catch (err) {
          RiUI.showGlobalAlert(err.message || "Unable to update Gmail delivery setting.", "danger");
        } finally {
          btnToggle.disabled = false;
        }
      });
    }

    const btnDisconnect = document.getElementById("btnGmailDisconnect");
    if (btnDisconnect) {
      btnDisconnect.addEventListener("click", async () => {
        btnDisconnect.disabled = true;
        try {
          await ApiClient.post("/api/gmail/disconnect", {});
          RiUI.showGlobalAlert("Gmail disconnected and stored credentials removed.", "success");
          loadGmailStatus();
          loadSettings();
        } catch (err) {
          RiUI.showGlobalAlert(err.message || "Unable to disconnect Gmail.", "danger");
        } finally {
          btnDisconnect.disabled = false;
        }
      });
    }

    const btnConnectIn = document.getElementById("btnGmailConnectIncoming");
    if (btnConnectIn) {
      btnConnectIn.addEventListener("click", async () => {
        btnConnectIn.disabled = true;
        try {
          const res = await ApiClient.post("/api/gmail/oauth/start-incoming", {});
          if (res.authorization_url) {
            window.location.assign(res.authorization_url);
          } else {
            RiUI.showGlobalAlert(
              res.message || "Read-only incoming Gmail OAuth is not configured for live redirect.",
              "warning"
            );
          }
        } catch (err) {
          RiUI.showGlobalAlert(err.message || "Unable to initiate read-only Gmail reconnect.", "danger");
        } finally {
          btnConnectIn.disabled = false;
        }
      });
    }

    const btnToggleIn = document.getElementById("btnGmailToggleIncoming");
    if (btnToggleIn) {
      btnToggleIn.addEventListener("click", async () => {
        btnToggleIn.disabled = true;
        try {
          await ApiClient.patch("/api/gmail/incoming-config", {
            incoming_reply_enabled: !currentIncomingEnabled,
          });
          RiUI.showGlobalAlert(
            `Incoming Gmail reply polling ${!currentIncomingEnabled ? "enabled" : "disabled"}.`,
            "success"
          );
          loadGmailStatus();
        } catch (err) {
          RiUI.showGlobalAlert(err.message || "Unable to update incoming polling setting.", "danger");
        } finally {
          btnToggleIn.disabled = false;
        }
      });
    }

    const btnPushEnable = document.getElementById("btnPushEnable");
    if (btnPushEnable) {
      btnPushEnable.addEventListener("click", async () => {
        btnPushEnable.disabled = true;
        try {
          if (window.RiPush) {
            await window.RiPush.subscribeCurrentBrowser(currentPushPublicKey);
          } else {
            throw new Error("Push client helper is not loaded.");
          }
          RiUI.showGlobalAlert(
            currentPushIsDemo
              ? "DEMO / MOCK DATA: Simulated push subscription registered in browser memory only (no real browser push sent)."
              : "Web Push notifications enabled for this device.",
            "success"
          );
          await loadPushStatus();
          await loadSettings();
        } catch (err) {
          RiUI.showGlobalAlert(err.message || "Unable to enable Web Push notifications.", "warning");
          await loadPushStatus();
        } finally {
          btnPushEnable.disabled = false;
        }
      });
    }

    const btnPushLocalTest = document.getElementById("btnPushLocalTest");
    if (btnPushLocalTest) {
      btnPushLocalTest.addEventListener("click", () => {
        if (!window.RiPush) return;
        const res = window.RiPush.showForegroundLocalNotification(
          "Renewal Intelligence — Local Test Alert",
          "Browser-local foreground notification is active (distinct from server Web Push).",
          "/notifications"
        );
        if (res.shown) {
          RiUI.showGlobalAlert("Displayed a browser-local foreground notification.", "info");
        } else {
          RiUI.showGlobalAlert(`Foreground local notification unavailable (${res.reason}).`, "warning");
        }
      });
    }

    loadSettings();
    loadGmailStatus();
    loadPushStatus();
  });

  async function loadPushStatus() {
    const card = document.getElementById("webPushCard");
    if (!card) return;
    try {
      const [statusData, subsData] = await Promise.all([
        ApiClient.get("/api/push/status"),
        ApiClient.get("/api/push/subscriptions"),
      ]);
      currentPushPublicKey = statusData.public_key || null;
      currentPushIsDemo = Boolean(statusData.is_demo);

      const browserSupported =
        currentPushIsDemo ||
        !(window.RiPush && typeof window.RiPush.isSupported === "function" && !window.RiPush.isSupported());
      const st = !browserSupported ? "NOT_SUPPORTED" : (statusData.status || "NOT_CONFIGURED");
      const badge = document.getElementById("pushConnBadge");
      const badgeCls =
        window.RiPush && window.RiPush.pushStatusBadgeClass
          ? window.RiPush.pushStatusBadgeClass(st)
          : "bg-secondary-subtle text-secondary border";
      badge.className = `badge ${badgeCls} extra-small`;
      badge.textContent = currentPushIsDemo ? `${st} (DEMO)` : st;

      document.getElementById("pushStatusText").textContent = currentPushIsDemo ? `${st} (DEMO)` : st;
      const permState =
        currentPushIsDemo && statusData.mock_permission_state
          ? statusData.mock_permission_state
          : window.RiPush
            ? window.RiPush.getPermissionState()
            : "DEFAULT";
      document.getElementById("pushPermissionText").textContent = permState;
      document.getElementById("pushActiveSubCount").textContent = String(statusData.active_subscription_count || 0);
      document.getElementById("pushLastSuccess").textContent = statusData.last_success_at_display || "Not recorded";
      document.getElementById("pushReadinessNote").textContent =
        !browserSupported
          ? "This browser or device does not support Web Push with Service Workers. Dashboard and email alerts remain active."
          : statusData.reason ||
            (statusData.configured
              ? statusData.is_demo
                ? "Simulated VAPID readiness (Preview mode — no real SW or push endpoint)"
                : "HTTPS & VAPID configured (server-side keys hidden)"
              : "Missing server VAPID/encryption configuration");

      const c = statusData.counts || {};
      document.getElementById("setPushCountPending").textContent = String(c.PENDING || 0);
      document.getElementById("setPushCountFailed").textContent = String(c.FAILED || 0);
      document.getElementById("setPushCountBlocked").textContent = String(c.BLOCKED || 0);

      const btnEnable = document.getElementById("btnPushEnable");
      const btnLocalTest = document.getElementById("btnPushLocalTest");
      if (btnEnable) {
        if (!browserSupported) {
          btnEnable.disabled = true;
          btnEnable.textContent = "Not Supported";
          btnEnable.title = "This browser does not support Web Push and Service Workers.";
        } else if (!statusData.configured && !currentPushIsDemo) {
          btnEnable.disabled = true;
          btnEnable.textContent = "Enable Push";
          btnEnable.title = statusData.reason || "Web Push is not configured on the server.";
        } else if (!currentPushIsDemo && permState === "DENIED") {
          btnEnable.disabled = true;
          btnEnable.textContent = "Permission Denied";
          btnEnable.title = "Re-enable notifications in your browser site settings.";
        } else {
          btnEnable.disabled = false;
          btnEnable.textContent = "Enable Push";
          btnEnable.title = "";
        }
      }
      if (btnLocalTest) {
        if (!currentPushIsDemo && permState === "GRANTED") {
          btnLocalTest.classList.remove("d-none");
        } else {
          btnLocalTest.classList.add("d-none");
        }
      }

      const tbody = document.getElementById("pushSubTableBody");
      const empty = document.getElementById("pushSubEmpty");
      tbody.innerHTML = "";
      const items = (subsData && subsData.items) || [];
      if (items.length === 0) {
        empty.classList.remove("d-none");
        return;
      }
      empty.classList.add("d-none");
      items.forEach((s) => {
        const tr = document.createElement("tr");
        const tdDev = document.createElement("td");
        tdDev.appendChild(RiUI.el("div", "fw-medium small", RiUI.notRecorded(s.device_label)));
        if (s.endpoint_fingerprint) {
          tdDev.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", `fp:${s.endpoint_fingerprint}`));
        }
        if (s.is_demo) tdDev.appendChild(RiUI.el("span", "badge bg-warning-subtle text-warning-emphasis border extra-small mt-1", "DEMO"));
        tr.appendChild(tdDev);

        tr.appendChild(RiUI.el("td", "small", `${s.browser_name || "Unknown"} · ${s.platform_label || "Unknown"}`));

        const tdSt = document.createElement("td");
        const stCls =
          s.status === "ACTIVE" && s.is_enabled
            ? "bg-success-subtle text-success-emphasis border"
            : s.status === "EXPIRED"
              ? "bg-warning-subtle text-warning-emphasis border"
              : "bg-secondary-subtle text-secondary border";
        tdSt.appendChild(RiUI.el("span", `badge ${stCls}`, s.status || "DISABLED"));
        tr.appendChild(tdSt);

        tr.appendChild(RiUI.el("td", "extra-small text-muted", s.last_success_at_display || "Not recorded"));
        tr.appendChild(RiUI.el("td", "extra-small text-muted", s.expires_at_display || "—"));

        const tdAct = document.createElement("td");
        const wrap = RiUI.el("div", "d-flex gap-1");
        if (s.status !== "EXPIRED") {
          const tBtn = RiUI.el("button", "btn btn-outline-secondary btn-sm", s.is_enabled ? "Disable" : "Enable");
          tBtn.type = "button";
          tBtn.addEventListener("click", async () => {
            try {
              await ApiClient.patch(`/api/push/subscriptions/${s.id}`, { is_enabled: !s.is_enabled });
              RiUI.showGlobalAlert(`Push subscription ${!s.is_enabled ? "enabled" : "disabled"}.`, "success");
              loadPushStatus();
              loadSettings();
            } catch (err) {
              RiUI.showGlobalAlert(err.message || "Failed to update subscription.", "danger");
            }
          });
          wrap.appendChild(tBtn);
        }
        const dBtn = RiUI.el("button", "btn btn-outline-danger btn-sm", "Remove");
        dBtn.type = "button";
        dBtn.addEventListener("click", async () => {
          try {
            await ApiClient.del(`/api/push/subscriptions/${s.id}`);
            if (!currentPushIsDemo && window.RiPush) {
              await window.RiPush.unsubscribeBrowserLocal();
            }
            RiUI.showGlobalAlert("Push subscription removed.", "success");
            loadPushStatus();
            loadSettings();
          } catch (err) {
            RiUI.showGlobalAlert(err.message || "Failed to remove subscription.", "danger");
          }
        });
        wrap.appendChild(dBtn);
        tdAct.appendChild(wrap);
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      });
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to load Web Push status.", "danger");
    }
  }
})();
