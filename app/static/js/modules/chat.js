/**
 * Agent Chat & Multi-User Queue module (Prompt 6 + Prompt 12.4).
 * Strictly XSS-safe: renders all user and server text via textContent / RiUI.el only.
 * Communicates via the shared ApiClient abstraction.
 */
(function () {
  let activeConversationUid = null;
  let canSend = true;
  let canManage = false;
  let maxLen = 2000;
  let conversations = [];

  function setBanner(id, message) {
    const el = document.getElementById(id);
    if (!el) return;
    if (!message) {
      el.textContent = "";
      el.classList.add("d-none");
      return;
    }
    el.textContent = message;
    el.classList.remove("d-none");
  }

  function makeClientRequestId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return `req-${Date.now()}-${Math.floor(Math.random() * 1e9)}`;
  }

  function formatStatusLabel(status) {
    const map = {
      AWAITING_PROCESSING: "Awaiting Processing",
      AI_NOT_CONFIGURED: "AI Not Configured",
      QUEUED: "Queued",
      CLAIMED: "Claimed",
      PROCESSING: "Processing",
      RETRY_PENDING: "Retry Pending",
      COMPLETED: "Completed",
      FAILED: "Failed",
      OPEN: "Open",
      CLOSED: "Closed",
    };
    return map[status] || status || "Queued";
  }

  function statusBadgeClass(status) {
    const st = String(status || "").toUpperCase();
    if (st === "COMPLETED" || st === "OPEN") return "bg-success-subtle text-success-emphasis border border-success-subtle";
    if (st === "FAILED") return "bg-danger-subtle text-danger-emphasis border border-danger-subtle";
    if (st === "RETRY_PENDING" || st === "CLAIMED" || st === "PROCESSING" || st === "QUEUED") {
      return "bg-primary-subtle text-primary-emphasis border border-primary-subtle";
    }
    return "bg-warning-subtle text-warning-emphasis border border-warning-subtle";
  }

  function updateAiBadge(configured, model) {
    const badge = document.getElementById("chatAiBadge");
    if (!badge) return;
    const isPreview = Boolean(window.RI_PREVIEW_CONFIG && window.RI_PREVIEW_CONFIG.mockMode);
    badge.innerHTML = "";
    const icon = document.createElement("i");
    icon.className = "bi bi-cpu me-1";
    badge.appendChild(icon);
    if (configured) {
      badge.className = "badge bg-success-subtle text-success-emphasis border border-success-subtle py-2 px-3";
      badge.appendChild(document.createTextNode(`AI Processing: Configured (${model || "gemini-helium"})`));
    } else {
      badge.className = "badge bg-secondary-subtle text-secondary border border-secondary-subtle py-2 px-3";
      badge.appendChild(
        document.createTextNode(isPreview ? "AI Processing: Not configured (Preview)" : "AI Processing: Not configured")
      );
    }
  }

  function updateCharCounter() {
    const input = document.getElementById("chatInput");
    const counter = document.getElementById("chatCharCounter");
    if (!input || !counter) return;
    const len = (input.value || "").length;
    counter.textContent = `${len} / ${maxLen} characters`;
    counter.classList.toggle("text-danger", len >= maxLen);
    counter.classList.toggle("text-muted", len < maxLen);
  }

  function setComposerState(enabled) {
    const input = document.getElementById("chatInput");
    const btn = document.getElementById("btnChatSend");
    const notice = document.getElementById("chatReadOnlyNotice");
    if (input) input.disabled = !enabled;
    if (btn) btn.disabled = !enabled;
    if (notice) notice.classList.toggle("d-none", enabled);
  }

  function renderHeaderForNew() {
    const title = document.getElementById("activeConvTitle");
    const meta = document.getElementById("activeConvMeta");
    const status = document.getElementById("activeConvStatus");
    const delBtn = document.getElementById("btnDeleteConversation");
    const newFields = document.getElementById("newConvFields");

    if (title) {
      title.innerHTML = "";
      const icon = document.createElement("i");
      icon.className = "bi bi-chat-square-text me-2 text-primary";
      title.appendChild(icon);
      title.appendChild(document.createTextNode("New Conversation"));
    }
    if (meta) {
      meta.textContent = "Web Dashboard · Sender verified via authenticated session · Retained 10 days";
    }
    if (status) status.classList.add("d-none");
    if (delBtn) delBtn.classList.add("d-none");
    if (newFields) newFields.classList.remove("d-none");
  }

  function renderHeaderForConv(conv) {
    const title = document.getElementById("activeConvTitle");
    const meta = document.getElementById("activeConvMeta");
    const status = document.getElementById("activeConvStatus");
    const delBtn = document.getElementById("btnDeleteConversation");
    const newFields = document.getElementById("newConvFields");

    if (title) {
      title.innerHTML = "";
      const icon = document.createElement("i");
      icon.className = "bi bi-chat-left-text me-2 text-primary";
      title.appendChild(icon);
      title.appendChild(document.createTextNode(conv.subject || "Renewal Inquiry"));
    }
    if (meta) {
      const parts = [
        `ID: ${(conv.conversation_uid || "").slice(0, 8)}`,
        conv.channel || "WEB_DASHBOARD",
      ];
      if (conv.asset_code) parts.push(`Asset: ${conv.asset_code}`);
      if (conv.expires_at_display) parts.push(`Expires (IST): ${conv.expires_at_display}`);
      meta.textContent = parts.join(" · ");
    }
    if (status) {
      status.textContent = formatStatusLabel(conv.status);
      status.className = `badge extra-small ${statusBadgeClass(conv.status)}`;
      status.classList.remove("d-none");
    }
    if (delBtn) delBtn.classList.remove("d-none");
    if (newFields) newFields.classList.add("d-none");
  }

  function renderMessages(messages) {
    const log = document.getElementById("chatLog");
    if (!log) return;
    log.innerHTML = "";

    if (!messages || messages.length === 0) {
      const empty = RiUI.el("div", "text-center text-muted py-5");
      const icon = document.createElement("i");
      icon.className = "bi bi-shield-check fs-3 d-block mb-2 text-secondary";
      empty.appendChild(icon);
      empty.appendChild(RiUI.el("div", "small fw-medium", "Start a new conversation or select one from the list"));
      empty.appendChild(
        RiUI.el("div", "extra-small mt-1", "All content is treated as plain untrusted text and retained for up to 10 days.")
      );
      log.appendChild(empty);
      return;
    }

    messages.forEach((m) => {
      const isInbound = m.message_direction === "INBOUND";
      const bubble = RiUI.el("div", `ri-chat-msg ${isInbound ? "user" : "system"}`);
      const header = RiUI.el("div", "d-flex justify-content-between align-items-center gap-2 extra-small mb-1 opacity-75");
      header.appendChild(RiUI.el("span", "fw-semibold", isInbound ? (m.sender_identity || "You") : "Agent / System"));
      header.appendChild(RiUI.el("span", "", m.message_timestamp || ""));
      bubble.appendChild(header);

      const body = RiUI.el("div", "mb-1", m.message_content || "");
      body.style.whiteSpace = "pre-wrap";
      body.style.wordBreak = "break-word";
      bubble.appendChild(body);

      const footer = RiUI.el("div", "d-flex align-items-center gap-2 flex-wrap extra-small");
      footer.appendChild(RiUI.el("span", "opacity-75", m.channel || "WEB_DASHBOARD"));
      if (m.asset_code) footer.appendChild(RiUI.el("span", "ri-mono opacity-75", m.asset_code));

      const job = m.job || null;
      const st = (job && job.status) || m.processing_status;
      if (st) {
        footer.appendChild(RiUI.el("span", `badge ${statusBadgeClass(st)}`, formatStatusLabel(st)));
      }
      if (job && job.renewal_case_code) {
        footer.appendChild(
          RiUI.el(
            "span",
            "badge bg-info-subtle text-info-emphasis border border-info-subtle",
            `Verification Case: ${job.renewal_case_code}`
          )
        );
      }
      if (job && job.last_error_summary) {
        footer.appendChild(RiUI.el("span", "text-danger", job.last_error_summary));
      }
      bubble.appendChild(footer);

      log.appendChild(bubble);
    });
    log.scrollTop = log.scrollHeight;
  }

  function renderConversationList() {
    const list = document.getElementById("convList");
    const empty = document.getElementById("convListEmpty");
    if (!list || !empty) return;
    list.innerHTML = "";

    if (!conversations || conversations.length === 0) {
      empty.classList.remove("d-none");
      return;
    }
    empty.classList.add("d-none");

    conversations.forEach((conv) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `ri-conv-item${conv.conversation_uid === activeConversationUid ? " active" : ""}`;
      btn.setAttribute("data-uid", conv.conversation_uid);

      const top = RiUI.el("div", "d-flex justify-content-between align-items-start gap-2 mb-1");
      top.appendChild(RiUI.el("div", "small fw-semibold text-truncate", conv.subject || "Renewal Inquiry"));
      top.appendChild(
        RiUI.el(
          "span",
          `badge ${statusBadgeClass(conv.status)} extra-small flex-shrink-0`,
          formatStatusLabel(conv.status)
        )
      );
      btn.appendChild(top);

      if (conv.last_message_preview) {
        btn.appendChild(RiUI.el("div", "extra-small text-muted text-truncate mb-1", conv.last_message_preview));
      }

      const bottom = RiUI.el("div", "d-flex justify-content-between align-items-center extra-small text-muted");
      const tag = conv.asset_code ? `${conv.channel || "WEB"} · ${conv.asset_code}` : (conv.channel || "WEB_DASHBOARD");
      bottom.appendChild(RiUI.el("span", "ri-mono", tag));
      bottom.appendChild(RiUI.el("span", "", `${conv.message_count || 0} msg`));
      btn.appendChild(bottom);

      btn.addEventListener("click", () => selectConversation(conv.conversation_uid));
      list.appendChild(btn);
    });
  }

  async function checkGuard() {
    const banner = document.getElementById("chatGuardBanner");
    const msg = document.getElementById("chatGuardMsg");
    if (!banner) return;
    try {
      await ApiClient.get("/api/workbooks/guard-check");
      banner.classList.add("d-none");
      banner.classList.remove("d-flex");
    } catch (err) {
      if (err.status === 423) {
        banner.classList.remove("d-none");
        banner.classList.add("d-flex");
        if (msg) msg.textContent = err.message;
      }
    }
  }

  async function loadConversations(query) {
    setBanner("chatErrorBanner", "");
    try {
      const url = query ? `/api/conversations?q=${encodeURIComponent(query)}` : "/api/conversations";
      const data = await ApiClient.get(url);
      conversations = data.items || [];
      if (typeof data.can_send === "boolean") {
        canSend = data.can_send;
        setComposerState(canSend);
      }
      if (typeof data.ai_configured === "boolean") {
        updateAiBadge(data.ai_configured, data.chat_model);
      }
      renderConversationList();
    } catch (err) {
      setBanner("chatErrorBanner", err.message || "Unable to load conversations.");
    }
  }

  async function loadChatMonitor() {
    const panel = document.getElementById("chatMonitorPanel");
    if (!panel || !canManage) return;
    const summaryEl = document.getElementById("chatMonitorSummary");
    const tbody = document.getElementById("chatMonitorJobsBody");
    if (!summaryEl || !tbody) return;
    try {
      const snap = await ApiClient.get("/api/chat-monitor/summary");
      summaryEl.innerHTML = "";
      const c = snap.counts || {};
      const cards = [
        { label: "Active Conversations", value: String(snap.active_conversations || 0) },
        { label: "Worker State", value: (snap.worker && snap.worker.state) || "STOPPED" },
        { label: "Queued / Active", value: String((c.QUEUED || 0) + (c.CLAIMED || 0) + (c.PROCESSING || 0)) },
        { label: "Retry Pending", value: String(c.RETRY_PENDING || 0) },
        { label: "Completed", value: String(c.COMPLETED || 0) },
        { label: "Failed / Uncfg", value: `${c.FAILED || 0} / ${c.AI_NOT_CONFIGURED || 0}` },
      ];
      cards.forEach((item) => {
        const col = RiUI.el("div", "col-6 col-md-4 col-xl-2");
        const box = RiUI.el("div", "border rounded-2 p-2 bg-light");
        box.appendChild(RiUI.el("div", "extra-small text-muted", item.label));
        box.appendChild(RiUI.el("div", "fw-semibold small", item.value));
        col.appendChild(box);
        summaryEl.appendChild(col);
      });

      tbody.innerHTML = "";
      const jobs = snap.recent_jobs || [];
      if (!jobs.length) {
        const tr = RiUI.el("tr");
        const td = RiUI.el("td", "text-center text-muted py-3", "No retained chat processing jobs.");
        td.colSpan = 7;
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }
      jobs.forEach((job) => {
        const tr = RiUI.el("tr");
        tr.appendChild(RiUI.el("td", "ri-mono extra-small", (job.job_uid || "").slice(0, 8)));
        const stTd = RiUI.el("td");
        stTd.appendChild(RiUI.el("span", `badge ${statusBadgeClass(job.status)}`, formatStatusLabel(job.status)));
        tr.appendChild(stTd);
        tr.appendChild(RiUI.el("td", "ri-mono extra-small", job.model_name || "gemini-helium"));
        tr.appendChild(RiUI.el("td", "", `${job.attempt_count || 0} / ${job.max_attempts || 3}`));
        tr.appendChild(RiUI.el("td", "ri-mono extra-small", job.renewal_case_code || "—"));
        tr.appendChild(RiUI.el("td", "extra-small text-muted", job.last_error_summary || "—"));
        const actTd = RiUI.el("td", "text-end");
        if (["FAILED", "RETRY_PENDING", "AI_NOT_CONFIGURED"].includes(job.status)) {
          const btn = RiUI.el("button", "btn btn-outline-primary btn-sm py-0 px-2", "Retry");
          btn.type = "button";
          btn.addEventListener("click", async () => {
            try {
              await ApiClient.post(`/api/chat-monitor/jobs/${encodeURIComponent(job.job_uid)}/retry`, {});
              setBanner("chatAckBanner", `Job ${(job.job_uid || "").slice(0, 8)} re-queued.`);
              await loadChatMonitor();
            } catch (err) {
              setBanner("chatErrorBanner", err.message || "Unable to retry job.");
            }
          });
          actTd.appendChild(btn);
        } else {
          actTd.appendChild(RiUI.el("span", "text-muted extra-small", "—"));
        }
        tr.appendChild(actTd);
        tbody.appendChild(tr);
      });
    } catch (err) {
      tbody.innerHTML = "";
      const tr = RiUI.el("tr");
      const td = RiUI.el("td", "text-center text-danger py-3", err.message || "Queue monitor unavailable.");
      td.colSpan = 7;
      tr.appendChild(td);
      tbody.appendChild(tr);
    }
  }

  function renderDemoPersonaSwitcher() {
    const host = document.getElementById("demoPersonaButtons");
    if (!host || !window.RI_PREVIEW_API || typeof window.RI_PREVIEW_API.getMockChatUsers !== "function") return;
    const users = window.RI_PREVIEW_API.getMockChatUsers();
    const activeId = window.RI_PREVIEW_API.getActiveMockChatUserId();
    host.innerHTML = "";
    users.forEach((u) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `btn ${u.id === activeId ? "btn-primary" : "btn-outline-secondary"}`;
      btn.textContent = `${u.name} (${u.role})`;
      btn.addEventListener("click", async () => {
        window.RI_PREVIEW_API.setMockChatUser(u.id);
        activeConversationUid = null;
        renderHeaderForNew();
        renderMessages([]);
        renderDemoPersonaSwitcher();
        await loadConversations("");
        await loadChatMonitor();
      });
      host.appendChild(btn);
    });
  }

  async function selectConversation(uid) {
    setBanner("chatErrorBanner", "");
    setBanner("chatAckBanner", "");
    try {
      const data = await ApiClient.get(`/api/conversations/${encodeURIComponent(uid)}`);
      activeConversationUid = data.conversation.conversation_uid;
      renderHeaderForConv(data.conversation);
      renderMessages(data.messages || []);
      renderConversationList();
    } catch (err) {
      activeConversationUid = null;
      renderHeaderForNew();
      renderMessages([]);
      renderConversationList();
      setBanner("chatErrorBanner", err.message || "Unable to open conversation.");
    }
  }

  function startNewConversation() {
    activeConversationUid = null;
    setBanner("chatErrorBanner", "");
    setBanner("chatAckBanner", "");
    const subj = document.getElementById("chatSubjectInput");
    const asset = document.getElementById("chatAssetInput");
    if (subj) subj.value = "";
    if (asset) asset.value = "";
    renderHeaderForNew();
    renderMessages([]);
    renderConversationList();
    const input = document.getElementById("chatInput");
    if (input && canSend) input.focus();
  }

  async function handleSend(e) {
    e.preventDefault();
    setBanner("chatErrorBanner", "");
    setBanner("chatAckBanner", "");

    const input = document.getElementById("chatInput");
    const btn = document.getElementById("btnChatSend");
    const subjectEl = document.getElementById("chatSubjectInput");
    const assetEl = document.getElementById("chatAssetInput");

    const messageText = (input.value || "").trim();
    if (!messageText) {
      setBanner("chatErrorBanner", "Message content cannot be empty.");
      input.focus();
      return;
    }
    if (messageText.length > maxLen) {
      setBanner("chatErrorBanner", `Message exceeds maximum length (${maxLen} characters).`);
      return;
    }

    const originalHtml = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = "";
    const spin = document.createElement("span");
    spin.className = "spinner-border spinner-border-sm me-1";
    spin.setAttribute("role", "status");
    spin.setAttribute("aria-hidden", "true");
    btn.appendChild(spin);
    btn.appendChild(document.createTextNode("Sending…"));

    try {
      let res;
      const clientRequestId = makeClientRequestId();
      if (activeConversationUid) {
        res = await ApiClient.post(`/api/conversations/${encodeURIComponent(activeConversationUid)}/messages`, {
          message: messageText,
          channel: "WEB_DASHBOARD",
          client_request_id: clientRequestId,
        });
      } else {
        const body = {
          message: messageText,
          channel: "WEB_DASHBOARD",
          client_request_id: clientRequestId,
        };
        const subj = ((subjectEl && subjectEl.value) || "").trim();
        const asset = ((assetEl && assetEl.value) || "").trim();
        if (subj) body.subject = subj;
        if (asset) body.asset_code = asset;
        res = await ApiClient.post("/api/conversations", body);
      }

      input.value = "";
      updateCharCounter();
      activeConversationUid = res.conversation.conversation_uid;
      setBanner(
        "chatAckBanner",
        res.acknowledgement || "Message received and queued securely."
      );
      await loadConversations(((document.getElementById("convSearchInput") || {}).value || "").trim());
      await selectConversationKeepAck(activeConversationUid);
      if (canManage) await loadChatMonitor();
    } catch (err) {
      setBanner("chatErrorBanner", err.message || "Message could not be accepted.");
      if (err.status === 423) checkGuard();
    } finally {
      btn.disabled = !canSend;
      btn.innerHTML = originalHtml;
    }
  }

  async function selectConversationKeepAck(uid) {
    try {
      const data = await ApiClient.get(`/api/conversations/${encodeURIComponent(uid)}`);
      renderHeaderForConv(data.conversation);
      renderMessages(data.messages || []);
      renderConversationList();
    } catch (_) {
      // Keep current acknowledgement visible if reload encounters a transient issue
    }
  }

  async function handleConfirmDelete() {
    if (!activeConversationUid) return;
    const modalEl = document.getElementById("deleteConvModal");
    try {
      await ApiClient.del(`/api/conversations/${encodeURIComponent(activeConversationUid)}`);
      bootstrap.Modal.getOrCreateInstance(modalEl).hide();
      startNewConversation();
      await loadConversations(((document.getElementById("convSearchInput") || {}).value || "").trim());
      if (canManage) await loadChatMonitor();
      setBanner("chatAckBanner", "Conversation and its messages were permanently deleted.");
    } catch (err) {
      bootstrap.Modal.getOrCreateInstance(modalEl).hide();
      setBanner("chatErrorBanner", err.message || "Failed to delete conversation.");
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const host = document.getElementById("chatHost");
    if (host) {
      canSend = host.getAttribute("data-can-send") !== "0";
      canManage = host.getAttribute("data-can-manage") === "1";
      const parsedMax = parseInt(host.getAttribute("data-max-len") || "2000", 10);
      if (!Number.isNaN(parsedMax) && parsedMax > 0) maxLen = parsedMax;
      updateAiBadge(host.getAttribute("data-ai-configured") === "1", host.getAttribute("data-chat-model"));
    }
    setComposerState(canSend);
    updateCharCounter();
    checkGuard();
    renderDemoPersonaSwitcher();
    loadConversations("");
    if (canManage) loadChatMonitor();

    const input = document.getElementById("chatInput");
    if (input) input.addEventListener("input", updateCharCounter);

    const form = document.getElementById("chatForm");
    if (form) form.addEventListener("submit", handleSend);

    const btnNew = document.getElementById("btnNewConversation");
    if (btnNew) btnNew.addEventListener("click", startNewConversation);

    const btnRefreshMon = document.getElementById("btnRefreshChatMonitor");
    if (btnRefreshMon) btnRefreshMon.addEventListener("click", loadChatMonitor);

    const searchForm = document.getElementById("convSearchForm");
    if (searchForm) {
      searchForm.addEventListener("submit", (e) => {
        e.preventDefault();
        loadConversations(((document.getElementById("convSearchInput") || {}).value || "").trim());
      });
    }

    const delBtn = document.getElementById("btnDeleteConversation");
    if (delBtn) {
      delBtn.addEventListener("click", () => {
        if (!activeConversationUid) return;
        bootstrap.Modal.getOrCreateInstance(document.getElementById("deleteConvModal")).show();
      });
    }

    const confirmDelBtn = document.getElementById("btnConfirmDeleteConv");
    if (confirmDelBtn) confirmDelBtn.addEventListener("click", handleConfirmDelete);
  });
})();
