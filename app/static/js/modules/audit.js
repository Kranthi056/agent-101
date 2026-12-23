/**
 * Conversation & Audit module — admin-only view of retention-bound logs.
 */
(function () {
  let activeTab = "audit";

  async function loadTab() {
    const q = (document.getElementById("auditSearchInput").value || "").trim();
    const params = new URLSearchParams({ tab: activeTab });
    if (q) params.set("q", q);

    try {
      const data = await ApiClient.get(`/api/audit?${params.toString()}`);
      if (activeTab === "conversations") {
        const tbody = document.getElementById("convTableBody");
        const empty = document.getElementById("convEmpty");
        tbody.innerHTML = "";
        if (!data.items || data.items.length === 0) {
          empty.classList.remove("d-none");
          return;
        }
        empty.classList.add("d-none");
        data.items.forEach((c) => {
          const tr = document.createElement("tr");
          tr.appendChild(RiUI.el("td", "extra-small text-muted text-nowrap", RiUI.notRecorded(c.message_timestamp)));
          const tdContact = document.createElement("td");
          tdContact.appendChild(RiUI.el("div", "small fw-medium", RiUI.notRecorded(c.contact_name)));
          tdContact.appendChild(RiUI.el("div", "extra-small text-muted", RiUI.notRecorded(c.contact_email)));
          tr.appendChild(tdContact);
          tr.appendChild(RiUI.el("td", "small", RiUI.notRecorded(c.message_direction)));
          tr.appendChild(RiUI.el("td", "small", RiUI.notRecorded(c.processing_status)));
          tr.appendChild(RiUI.el("td", "small", RiUI.notRecorded(c.message_content)));
          tr.appendChild(RiUI.el("td", "extra-small text-muted text-nowrap", RiUI.notRecorded(c.expires_at_display)));
          tbody.appendChild(tr);
        });
      } else {
        const tbody = document.getElementById("auditTableBody");
        const empty = document.getElementById("auditEmpty");
        tbody.innerHTML = "";
        if (!data.items || data.items.length === 0) {
          empty.classList.remove("d-none");
          return;
        }
        empty.classList.add("d-none");
        data.items.forEach((r) => {
          const tr = document.createElement("tr");
          tr.appendChild(RiUI.el("td", "extra-small text-muted text-nowrap", RiUI.notRecorded(r.timestamp_display)));
          tr.appendChild(RiUI.el("td", "small", RiUI.notRecorded(r.actor_identity)));
          tr.appendChild(RiUI.el("td", "ri-mono extra-small fw-semibold", RiUI.notRecorded(r.action)));
          tr.appendChild(RiUI.el("td", "small", `${RiUI.notRecorded(r.target_type)}${r.target_id ? ":" + r.target_id : ""}`));
          const tdSt = document.createElement("td");
          const cls = r.status === "SUCCESS" ? "bg-success-subtle text-success-emphasis" : "bg-danger-subtle text-danger-emphasis";
          tdSt.appendChild(RiUI.el("span", `badge ${cls} border`, RiUI.notRecorded(r.status)));
          tr.appendChild(tdSt);
          tr.appendChild(RiUI.el("td", "small", r.action_summary || "—"));
          tr.appendChild(RiUI.el("td", "extra-small text-muted text-nowrap", RiUI.notRecorded(r.expires_at_display)));
          tbody.appendChild(tr);
        });
      }
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to load audit records.", "danger");
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const tabAudit = document.getElementById("tabAuditBtn");
    const tabConv = document.getElementById("tabConvBtn");
    if (!tabAudit || !tabConv) return;

    function switchTab(next) {
      activeTab = next;
      const isAudit = next === "audit";
      tabAudit.classList.toggle("active", isAudit);
      tabConv.classList.toggle("active", !isAudit);
      document.getElementById("auditTabPanel").classList.toggle("d-none", !isAudit);
      document.getElementById("convTabPanel").classList.toggle("d-none", isAudit);
      loadTab();
    }

    tabAudit.addEventListener("click", () => switchTab("audit"));
    tabConv.addEventListener("click", () => switchTab("conversations"));
    document.getElementById("auditSearchForm").addEventListener("submit", (e) => {
      e.preventDefault();
      loadTab();
    });
    loadTab();
  });
})();
