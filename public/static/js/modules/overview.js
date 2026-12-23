/**
 * Overview Dashboard module — displays real active workbook metrics, independent
 * Domain/SSL distributions, upcoming expiry timeline, and honest integration states.
 */
(function () {
  const STATUS_META = [
    { key: "Active", seg: "ri-seg-active", dot: "#10b981" },
    { key: "Renewal Upcoming", seg: "ri-seg-upcoming", dot: "#f59e0b" },
    { key: "Renewal Progress", seg: "ri-seg-progress", dot: "#2563eb" },
    { key: "Expired", seg: "ri-seg-expired", dot: "#dc2626" },
    { key: "Unknown", seg: "ri-seg-unknown", dot: "#94a3b8" },
  ];

  function renderDistribution(barId, legendId, counts, total) {
    const bar = document.getElementById(barId);
    const legend = document.getElementById(legendId);
    if (!bar || !legend) return;
    bar.innerHTML = "";
    legend.innerHTML = "";

    const denom = total > 0 ? total : 0;
    STATUS_META.forEach((m) => {
      const count = (counts && counts[m.key]) || 0;
      if (denom > 0 && count > 0) {
        const seg = RiUI.el("div", m.seg);
        seg.style.width = `${(count / denom) * 100}%`;
        seg.title = `${m.key}: ${count}`;
        bar.appendChild(seg);
      }
      const col = RiUI.el("div", "col-6 d-flex align-items-center justify-content-between pe-3");
      const left = RiUI.el("span", "d-flex align-items-center gap-2 text-muted");
      const dot = RiUI.el("span", "ri-dot");
      dot.style.backgroundColor = m.dot;
      left.appendChild(dot);
      left.appendChild(document.createTextNode(m.key));
      col.appendChild(left);
      col.appendChild(RiUI.el("span", "fw-semibold", String(count)));
      legend.appendChild(col);
    });
  }

  function renderDaysCell(days) {
    if (days === null || days === undefined) {
      return RiUI.el("span", "text-muted", "Not recorded");
    }
    if (days < 0) {
      return RiUI.el("span", "text-danger fw-semibold", `${Math.abs(days)}d overdue`);
    }
    if (days === 0) {
      return RiUI.el("span", "text-danger fw-semibold", "Due today");
    }
    return RiUI.el("span", days <= 15 ? "text-warning-emphasis fw-semibold" : "text-dark", `${days}d`);
  }

  function renderIntegrations(integrations) {
    const list = document.getElementById("integrationList");
    if (!list) return;
    list.innerHTML = "";
    const labels = [
      ["SSL Active Scanning", integrations.ssl_monitoring],
      ["Background Scheduler", integrations.scheduler],
      ["Email Delivery (Gmail)", integrations.email_delivery],
      ["WhatsApp / SMS", integrations.whatsapp_sms],
      ["Gemini AI Assistant", integrations.gemini_ai],
      ["Last Monitoring Run", integrations.last_monitoring_run],
      ["Next Scheduled Run", integrations.next_scheduled_run],
    ];
    labels.forEach(([label, val]) => {
      const li = RiUI.el("li", "list-group-item px-0 py-2 d-flex justify-content-between align-items-center gap-2");
      li.appendChild(RiUI.el("span", "text-muted", label));
      const text = val || "Not recorded";
      const lower = String(text).toLowerCase();
      let badgeCls = "badge bg-info-subtle text-info-emphasis border fw-normal";
      if (text === "Not configured" || text === "Not recorded" || lower === "stopped" || lower === "not started") {
        badgeCls = "badge bg-light text-secondary border fw-normal";
      } else if (lower.includes("failed")) {
        badgeCls = "badge bg-danger-subtle text-danger-emphasis border border-danger-subtle fw-normal";
      } else if (lower.startsWith("running") || lower.includes("succeeded")) {
        badgeCls = "badge bg-success-subtle text-success-emphasis border border-success-subtle fw-normal";
      }
      li.appendChild(RiUI.el("span", badgeCls, text));
      list.appendChild(li);
    });
  }

  function renderUpcoming(items) {
    const tbody = document.getElementById("upcomingTableBody");
    const empty = document.getElementById("upcomingEmpty");
    if (!tbody || !empty) return;
    tbody.innerHTML = "";
    if (!items || items.length === 0) {
      empty.classList.remove("d-none");
      return;
    }
    empty.classList.add("d-none");
    items.forEach((item) => {
      const tr = document.createElement("tr");
      const tdAsset = RiUI.el("td");
      tdAsset.appendChild(RiUI.el("div", "fw-medium", RiUI.notRecorded(item.domain_or_subdomain)));
      tdAsset.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", RiUI.notRecorded(item.asset_id)));
      tr.appendChild(tdAsset);

      const typeBadgeCls = item.component === "SSL" ? "bg-success-subtle text-success-emphasis" : "bg-primary-subtle text-primary-emphasis";
      const tdType = document.createElement("td");
      tdType.appendChild(RiUI.el("span", `badge ${typeBadgeCls} border`, item.component));
      tr.appendChild(tdType);

      tr.appendChild(RiUI.el("td", "small", RiUI.notRecorded(item.organisation)));
      tr.appendChild(RiUI.el("td", "ri-mono", RiUI.notRecorded(item.expiry_date)));

      const tdDays = document.createElement("td");
      tdDays.appendChild(renderDaysCell(item.days_remaining));
      tr.appendChild(tdDays);

      const tdSt = document.createElement("td");
      tdSt.appendChild(RiUI.statusBadge(item.status));
      if (item.status === "Renewal Progress" && item.urgency_warning) {
        const flag = RiUI.el("div", "ri-urgency-flag mt-1");
        flag.appendChild(RiUI.el("i", "bi bi-exclamation-diamond-fill"));
        flag.appendChild(document.createTextNode("Urgent expiry"));
        tdSt.appendChild(flag);
      }
      tr.appendChild(tdSt);
      tbody.appendChild(tr);
    });
  }

  function renderRecentRenewals(items) {
    const tbody = document.getElementById("recentRenewalsBody");
    const empty = document.getElementById("recentRenewalsEmpty");
    if (!tbody || !empty) return;
    tbody.innerHTML = "";
    if (!items || items.length === 0) {
      empty.classList.remove("d-none");
      return;
    }
    empty.classList.add("d-none");
    items.forEach((ev) => {
      const tr = document.createElement("tr");
      tr.appendChild(RiUI.el("td", "ri-mono small", RiUI.notRecorded(ev.event_id)));
      const tdAsset = document.createElement("td");
      tdAsset.appendChild(RiUI.el("div", "fw-medium small", RiUI.notRecorded(ev.hostname)));
      tdAsset.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", RiUI.notRecorded(ev.asset_code)));
      tr.appendChild(tdAsset);
      const tdType = document.createElement("td");
      const cls = ev.renewal_type === "SSL" ? "bg-success-subtle text-success-emphasis" : "bg-primary-subtle text-primary-emphasis";
      tdType.appendChild(RiUI.el("span", `badge ${cls} border`, ev.renewal_type));
      tr.appendChild(tdType);
      tr.appendChild(RiUI.el("td", "ri-mono small", RiUI.notRecorded(ev.effective_renewal_date)));
      tr.appendChild(RiUI.el("td", "ri-mono small", RiUI.notRecorded(ev.new_expiry_date)));
      tbody.appendChild(tr);
    });
  }

  function renderRecentActivity(items, canViewAudit) {
    const list = document.getElementById("recentActivityList");
    const empty = document.getElementById("recentActivityEmpty");
    const emptyMsg = document.getElementById("recentActivityEmptyMsg");
    if (!list || !empty) return;
    list.innerHTML = "";
    if (!canViewAudit) {
      empty.classList.remove("d-none");
      if (emptyMsg) emptyMsg.textContent = "Audit trail is visible to administrators only.";
      return;
    }
    if (!items || items.length === 0) {
      empty.classList.remove("d-none");
      return;
    }
    empty.classList.add("d-none");
    items.forEach((row) => {
      const li = RiUI.el("li", "list-group-item px-3 py-2");
      const top = RiUI.el("div", "d-flex justify-content-between align-items-center gap-2");
      top.appendChild(RiUI.el("span", "fw-semibold", RiUI.notRecorded(row.action)));
      top.appendChild(RiUI.el("span", "extra-small text-muted", RiUI.notRecorded(row.timestamp_display)));
      li.appendChild(top);
      li.appendChild(RiUI.el("div", "extra-small text-muted text-truncate", `${RiUI.notRecorded(row.actor)} · ${row.summary || ""}`));
      list.appendChild(li);
    });
  }

  async function loadOverview() {
    const loading = document.getElementById("overviewLoading");
    const body = document.getElementById("overviewBody");
    const noWb = document.getElementById("overviewNoWorkbook");
    const noWbMsg = document.getElementById("overviewNoWorkbookMsg");
    try {
      const data = await ApiClient.get("/api/dashboard/overview");
      loading.classList.add("d-none");
      body.classList.remove("d-none");

      if (!data.has_active_workbook) {
        noWb.classList.remove("d-none");
        noWb.classList.add("d-flex");
        if (noWbMsg && data.message) noWbMsg.textContent = data.message;
      } else {
        noWb.classList.add("d-none");
        noWb.classList.remove("d-flex");
      }

      const sum = data.summary || {};
      document.getElementById("kpiTotalAssets").textContent = String(sum.total_assets || 0);
      document.getElementById("kpiWorkbookName").textContent = data.active_workbook
        ? data.active_workbook.original_filename
        : "No active workbook";
      document.getElementById("kpiUrgentCount").textContent = String(sum.urgent_count || 0);
      document.getElementById("kpiThresholdMeta").textContent = `Upcoming or expired (${data.threshold_days || 15}-day rule)`;
      document.getElementById("kpiPendingCount").textContent = String(sum.pending_open_count || 0);
      document.getElementById("kpiRenewalsCount").textContent = String(sum.renewal_events_count || 0);
      document.getElementById("kpiRenewalsSplit").textContent = `${sum.domain_renewals_count || 0} Domain · ${sum.ssl_renewals_count || 0} SSL (10-day window)`;

      const ret = data.retention || {};
      document.getElementById("retentionWbExpiry").textContent = RiUI.notRecorded(ret.active_workbook_expires_at_display);
      document.getElementById("retentionTz").textContent = RiUI.notRecorded(ret.display_timezone);

      renderDistribution("domainDistBar", "domainDistLegend", sum.domain_counts, sum.total_assets || 0);
      renderDistribution("sslDistBar", "sslDistLegend", sum.ssl_counts, sum.total_assets || 0);
      renderIntegrations(data.integrations || {});
      renderUpcoming(data.upcoming_expiries || []);
      renderRecentRenewals(data.recent_renewals || []);
      renderRecentActivity(data.recent_activity || [], !!data.can_view_audit);
    } catch (err) {
      loading.classList.add("d-none");
      RiUI.showGlobalAlert(err.message || "Failed to load overview metrics.", "danger");
    }
  }

  document.addEventListener("DOMContentLoaded", loadOverview);
})();
