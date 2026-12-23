/**
 * Notifications module — displays real persisted NotificationLog entries
 * and (for admins) outbound Gmail API email delivery records without fabricating alerts.
 */
(function () {
  function statusBadge(status) {
    const map = {
      SENT: "bg-primary-subtle text-primary-emphasis border",
      DELIVERED: "bg-success-subtle text-success-emphasis border",
      PENDING: "bg-warning-subtle text-warning-emphasis border",
      PROCESSING: "bg-info-subtle text-info-emphasis border",
      RETRY: "bg-warning-subtle text-warning-emphasis border",
      FAILED: "bg-danger-subtle text-danger-emphasis border",
      BLOCKED: "bg-dark-subtle text-dark border",
      EXPIRED: "bg-secondary-subtle text-secondary border",
      CANCELLED: "bg-secondary-subtle text-secondary border",
    };
    return RiUI.el("span", `badge ${map[status] || "bg-light text-secondary border"}`, status || "PENDING");
  }

  function updateEmailBadge(summary) {
    const badge = document.getElementById("notifEmailBadge");
    if (!badge || !summary) return;
    if (summary.email_configured) {
      badge.className = "badge bg-success-subtle text-success-emphasis border border-success-subtle py-2 px-2";
      badge.textContent = "Email: Connected (Gmail API)";
    } else if (summary.gmail_status === "REVOKED") {
      badge.className = "badge bg-danger-subtle text-danger-emphasis border border-danger-subtle py-2 px-2";
      badge.textContent = "Email: OAuth revoked";
    } else if (summary.gmail_status === "CONNECTED") {
      badge.className = "badge bg-warning-subtle text-warning-emphasis border border-warning-subtle py-2 px-2";
      badge.textContent = "Email: Connected (Paused)";
    } else {
      badge.className = "badge bg-secondary-subtle text-secondary border border-secondary-subtle py-2 px-2";
      badge.textContent = "Email: Not configured";
    }
  }

  function updatePushBadge(summary) {
    const badge = document.getElementById("notifPushBadge");
    if (!badge || !summary) return;
    const browserSupported =
      Boolean(summary.is_demo) ||
      !(window.RiPush && typeof window.RiPush.isSupported === "function" && !window.RiPush.isSupported());
    const st = !browserSupported ? "NOT_SUPPORTED" : (summary.push_status || "NOT_CONFIGURED");
    const cls =
      window.RiPush && window.RiPush.pushStatusBadgeClass
        ? window.RiPush.pushStatusBadgeClass(st)
        : "bg-secondary-subtle text-secondary border border-secondary-subtle";
    const labelMap = {
      CONNECTED: "Web Push: Connected",
      NOT_CONFIGURED: "Web Push: Not configured",
      NOT_SUPPORTED: "Web Push: Not supported",
      PERMISSION_DENIED: "Web Push: Permission denied",
      DISABLED: "Web Push: Disabled",
      EXPIRED: "Web Push: Expired",
      FAILED: "Web Push: Failed",
    };
    badge.className = `badge ${cls} py-2 px-2`;
    badge.textContent = summary.is_demo ? `${labelMap[st] || "Web Push: Not configured"} (DEMO)` : (labelMap[st] || "Web Push: Not configured");
  }

  async function loadNotifications() {
    const tbody = document.getElementById("notifTableBody");
    const empty = document.getElementById("notifEmpty");
    const params = new URLSearchParams();
    const st = document.getElementById("notifStatusFilter").value;
    const ch = document.getElementById("notifChannelFilter").value;
    if (st) params.set("status", st);
    if (ch) params.set("channel", ch);

    try {
      const data = await ApiClient.get(`/api/notifications?${params.toString()}`);
      const c = (data.summary && data.summary.counts) || {};
      document.getElementById("notifSentCount").textContent = String(c.SENT || 0);
      document.getElementById("notifDeliveredCount").textContent = String(c.DELIVERED || 0);
      document.getElementById("notifPendingCount").textContent = String(c.PENDING || 0);
      document.getElementById("notifFailedCount").textContent = String(c.FAILED || 0);
      updateEmailBadge(data.summary);
      updatePushBadge(data.summary);

      tbody.innerHTML = "";
      if (!data.items || data.items.length === 0) {
        empty.classList.remove("d-none");
        return;
      }
      empty.classList.add("d-none");
      data.items.forEach((n) => {
        const tr = document.createElement("tr");
        const tdAsset = document.createElement("td");
        tdAsset.appendChild(RiUI.el("div", "fw-medium small", RiUI.notRecorded(n.hostname)));
        tdAsset.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", RiUI.notRecorded(n.asset_code)));
        tr.appendChild(tdAsset);

        const tdType = document.createElement("td");
        tdType.appendChild(RiUI.el("div", "small", RiUI.notRecorded(n.notification_type)));
        tdType.appendChild(RiUI.el("div", "extra-small text-muted", RiUI.notRecorded(n.notification_stage)));
        tr.appendChild(tdType);

        tr.appendChild(RiUI.el("td", "ri-mono extra-small", RiUI.notRecorded(n.expiry_cycle)));
        tr.appendChild(RiUI.el("td", "small", RiUI.notRecorded(n.channel)));
        tr.appendChild(RiUI.el("td", "small", RiUI.notRecorded(n.recipient)));
        const tdSt = document.createElement("td");
        tdSt.appendChild(statusBadge(n.delivery_status));
        tr.appendChild(tdSt);
        tr.appendChild(RiUI.el("td", "extra-small text-muted", RiUI.notRecorded(n.sent_at || n.created_at_display)));
        tr.appendChild(RiUI.el("td", "extra-small text-danger", n.error_message || "—"));
        tbody.appendChild(tr);
      });
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to load notifications.", "danger");
    }
  }

  async function retryDelivery(record) {
    const body = record.uncertain_outcome ? { acknowledge_duplicate_risk: true } : {};
    try {
      await ApiClient.post(`/api/gmail/deliveries/${record.id}/retry`, body);
      RiUI.showGlobalAlert(`Queued delivery #${record.id} for retry by notification worker.`, "success");
      loadEmailDeliveries();
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to queue retry.", "danger");
    }
  }

  async function loadEmailDeliveries() {
    const card = document.getElementById("gmailDeliveryCard");
    if (!card) return;
    const tbody = document.getElementById("emailDeliveryTableBody");
    const empty = document.getElementById("emailDeliveryEmpty");
    const filterEl = document.getElementById("emailDeliveryStatusFilter");
    const params = new URLSearchParams();
    if (filterEl && filterEl.value) params.set("status", filterEl.value);

    try {
      const data = await ApiClient.get(`/api/gmail/deliveries?${params.toString()}`);
      const counts = data.counts || {};
      document.getElementById("emCountPending").textContent = String(counts.PENDING || 0);
      document.getElementById("emCountRetry").textContent = String(counts.RETRY || 0);
      document.getElementById("emCountSent").textContent = String(counts.SENT || 0);
      document.getElementById("emCountFailed").textContent = String(counts.FAILED || 0);
      document.getElementById("emCountBlocked").textContent = String(counts.BLOCKED || 0);

      const workerBadge = document.getElementById("emailWorkerBadge");
      if (workerBadge && data.worker) {
        workerBadge.textContent = `Worker: ${data.worker.display_status || "Not started"}`;
      }

      tbody.innerHTML = "";
      if (!data.items || data.items.length === 0) {
        empty.classList.remove("d-none");
        return;
      }
      empty.classList.add("d-none");
      data.items.forEach((d) => {
        const tr = document.createElement("tr");

        const tdAsset = document.createElement("td");
        tdAsset.appendChild(RiUI.el("div", "fw-medium small", RiUI.notRecorded(d.hostname)));
        tdAsset.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", RiUI.notRecorded(d.asset_code)));
        tr.appendChild(tdAsset);

        const tdRec = document.createElement("td");
        tdRec.appendChild(RiUI.el("div", "small", RiUI.notRecorded(d.recipient_email)));
        if (d.contact_name) tdRec.appendChild(RiUI.el("div", "extra-small text-muted", d.contact_name));
        if (d.is_demo) tdRec.appendChild(RiUI.el("span", "badge bg-warning-subtle text-warning-emphasis border extra-small", "DEMO"));
        tr.appendChild(tdRec);

        const tdType = document.createElement("td");
        tdType.appendChild(RiUI.el("div", "small", RiUI.notRecorded(d.notification_type)));
        tdType.appendChild(RiUI.el("div", "extra-small text-muted", RiUI.notRecorded(d.notification_stage)));
        tr.appendChild(tdType);

        const tdState = document.createElement("td");
        tdState.appendChild(statusBadge(d.delivery_status));
        if (d.uncertain_outcome) {
          tdState.appendChild(RiUI.el("div", "extra-small text-danger fw-semibold mt-1", "Uncertain outcome"));
        }
        tr.appendChild(tdState);

        tr.appendChild(RiUI.el("td", "small", `${d.attempt_count || 0} / ${d.max_attempts || 4}`));
        tr.appendChild(RiUI.el("td", "ri-mono extra-small text-muted", d.provider_message_id || "—"));
        tr.appendChild(RiUI.el("td", "extra-small text-muted", RiUI.notRecorded(d.completed_at_display || d.attempted_at_display || d.created_at_display)));
        tr.appendChild(RiUI.el("td", "extra-small text-danger", d.error_summary || "—"));

        const tdAct = document.createElement("td");
        if (d.delivery_status === "FAILED" || d.delivery_status === "RETRY") {
          const btn = RiUI.el("button", "btn btn-outline-primary btn-sm", d.uncertain_outcome ? "Ack & Retry" : "Retry");
          btn.type = "button";
          btn.addEventListener("click", () => retryDelivery(d));
          tdAct.appendChild(btn);
        } else {
          tdAct.textContent = "—";
        }
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      });
    } catch (err) {
      if (err && err.status === 403) {
        card.classList.add("d-none");
        return;
      }
      RiUI.showGlobalAlert(err.message || "Failed to load email delivery records.", "danger");
    }
  }

  async function retryPushDelivery(record) {
    const body = record.uncertain_outcome ? { acknowledge_duplicate_risk: true } : {};
    try {
      await ApiClient.post(`/api/push/deliveries/${record.id}/retry`, body);
      RiUI.showGlobalAlert(`Queued Web Push delivery #${record.id} for retry.`, "success");
      loadPushDeliveries();
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to queue Web Push retry.", "danger");
    }
  }

  async function loadPushDeliveries() {
    const card = document.getElementById("pushDeliveryCard");
    if (!card) return;
    const tbody = document.getElementById("pushDeliveryTableBody");
    const empty = document.getElementById("pushDeliveryEmpty");
    const filterEl = document.getElementById("pushDeliveryStatusFilter");
    const params = new URLSearchParams();
    if (filterEl && filterEl.value) params.set("status", filterEl.value);

    try {
      const statusData = await ApiClient.get("/api/push/status");
      const stBadge = document.getElementById("pushDeliveryStatusBadge");
      if (stBadge) {
        const browserSupported =
          Boolean(statusData.is_demo) ||
          !(window.RiPush && typeof window.RiPush.isSupported === "function" && !window.RiPush.isSupported());
        const st = !browserSupported ? "NOT_SUPPORTED" : (statusData.status || "NOT_CONFIGURED");
        const cls =
          window.RiPush && window.RiPush.pushStatusBadgeClass
            ? window.RiPush.pushStatusBadgeClass(st)
            : "bg-secondary-subtle text-secondary border";
        stBadge.className = `badge ${cls} extra-small`;
        stBadge.textContent = statusData.is_demo ? `${st} (DEMO)` : st;
      }
      const permBadge = document.getElementById("pushPermStateBadge");
      if (permBadge) {
        const perm =
          statusData.is_demo && statusData.mock_permission_state
            ? statusData.mock_permission_state
            : window.RiPush
              ? window.RiPush.getPermissionState()
              : "DEFAULT";
        permBadge.textContent = `Permission: ${perm}`;
      }

      const data = await ApiClient.get(`/api/push/deliveries?${params.toString()}`);
      const counts = data.counts || {};
      document.getElementById("pushCountPending").textContent = String(counts.PENDING || 0);
      document.getElementById("pushCountRetry").textContent = String(counts.RETRY || 0);
      document.getElementById("pushCountSent").textContent = String(counts.SENT || 0);
      document.getElementById("pushCountFailed").textContent = String(counts.FAILED || 0);
      document.getElementById("pushCountBlocked").textContent = String(counts.BLOCKED || 0);
      document.getElementById("pushCountExpired").textContent = String(counts.EXPIRED || 0);

      tbody.innerHTML = "";
      if (!data.items || data.items.length === 0) {
        empty.classList.remove("d-none");
        return;
      }
      empty.classList.add("d-none");
      data.items.forEach((d) => {
        const tr = document.createElement("tr");

        const tdAsset = document.createElement("td");
        tdAsset.appendChild(RiUI.el("div", "fw-medium small", RiUI.notRecorded(d.title || d.hostname)));
        tdAsset.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", RiUI.notRecorded(d.asset_code || d.hostname)));
        if (d.is_demo) tdAsset.appendChild(RiUI.el("span", "badge bg-warning-subtle text-warning-emphasis border extra-small mt-1", "DEMO"));
        tr.appendChild(tdAsset);

        const tdDev = document.createElement("td");
        tdDev.appendChild(RiUI.el("div", "small", RiUI.notRecorded(d.device_label)));
        tdDev.appendChild(RiUI.el("div", "extra-small text-muted", `${d.browser_name || "Unknown"} · ${d.platform_label || "Unknown"}`));
        tr.appendChild(tdDev);

        const tdType = document.createElement("td");
        tdType.appendChild(RiUI.el("div", "small", RiUI.notRecorded(d.notification_type)));
        tdType.appendChild(RiUI.el("div", "extra-small text-muted", RiUI.notRecorded(d.notification_stage)));
        tr.appendChild(tdType);

        const tdState = document.createElement("td");
        tdState.appendChild(statusBadge(d.delivery_status));
        if (d.uncertain_outcome) {
          tdState.appendChild(RiUI.el("div", "extra-small text-danger fw-semibold mt-1", "Uncertain outcome"));
        }
        tr.appendChild(tdState);

        tr.appendChild(RiUI.el("td", "small", `${d.attempt_count || 0} / ${d.max_attempts || 4}`));
        tr.appendChild(RiUI.el("td", "extra-small text-muted", RiUI.notRecorded(d.completed_at_display || d.attempted_at_display || d.created_at_display)));
        tr.appendChild(RiUI.el("td", "extra-small text-danger", d.error_summary || "—"));

        const tdAct = document.createElement("td");
        if (data.can_retry && (d.delivery_status === "FAILED" || d.delivery_status === "RETRY")) {
          const btn = RiUI.el("button", "btn btn-outline-primary btn-sm", d.uncertain_outcome ? "Ack & Retry" : "Retry");
          btn.type = "button";
          btn.addEventListener("click", () => retryPushDelivery(d));
          tdAct.appendChild(btn);
        } else {
          tdAct.textContent = "—";
        }
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      });
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to load Web Push delivery records.", "danger");
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    document.getElementById("notifFilterForm").addEventListener("submit", (e) => {
      e.preventDefault();
      loadNotifications();
    });
    const filterEl = document.getElementById("emailDeliveryStatusFilter");
    if (filterEl) {
      filterEl.addEventListener("change", () => loadEmailDeliveries());
    }
    const pushFilterEl = document.getElementById("pushDeliveryStatusFilter");
    if (pushFilterEl) {
      pushFilterEl.addEventListener("change", () => loadPushDeliveries());
    }
    loadNotifications();
    loadEmailDeliveries();
    loadPushDeliveries();
  });
})();
