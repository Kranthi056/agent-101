/**
 * Pending Verification (Sheet 2) module — consolidated comparison & review queue
 * with RBAC-gated Approve / Reject / Clarify / Cancel confirmation modals (Prompts 7–9).
 */
(function () {
  const TERMINAL = new Set(["APPLIED", "APPROVED", "REJECTED", "VERIFIED", "CANCELLED"]);
  let pendingActionCtx = null;
  let currentPage = 1;

  function statusBadgeClass(status) {
    const map = {
      PENDING: "bg-primary-subtle text-primary-emphasis border",
      RECEIVED: "bg-light text-dark border",
      PARSED: "bg-info-subtle text-info-emphasis border",
      NEEDS_CLARIFICATION: "bg-warning-subtle text-warning-emphasis border",
      PENDING_CONFIRMATION: "bg-primary-subtle text-primary-emphasis border",
      APPROVED: "bg-success-subtle text-success-emphasis border",
      VERIFIED: "bg-success-subtle text-success-emphasis border",
      APPLIED: "bg-success-subtle text-success-emphasis border",
      REJECTED: "bg-danger-subtle text-danger-emphasis border",
      CANCELLED: "bg-secondary-subtle text-secondary-emphasis border",
    };
    return `badge ${map[status] || "bg-light text-secondary border"}`;
  }

  function setSelectOptions(selectId, defaultLabel, entries) {
    const sel = document.getElementById(selectId);
    if (!sel) return;
    const current = sel.value;
    sel.innerHTML = "";
    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = defaultLabel;
    sel.appendChild(defOpt);
    (entries || []).forEach((entry) => {
      const opt = document.createElement("option");
      if (typeof entry === "string") {
        opt.value = entry;
        opt.textContent = entry;
      } else {
        opt.value = entry.value;
        opt.textContent = entry.label;
      }
      sel.appendChild(opt);
    });
    if (current && Array.from(sel.options).some((o) => o.value === current)) {
      sel.value = current;
    }
  }

  function renderFacets(facets) {
    if (!facets) return;
    setSelectOptions("pendingSourceFilter", "All Sources", facets.sources || []);
    setSelectOptions("pendingOrgFilter", "All Organisations", facets.organisations || []);
    const assets = (facets.assets || []).map((a) => ({
      value: a.asset_id,
      label: a.domain_or_subdomain ? `${a.asset_id} · ${a.domain_or_subdomain}` : a.asset_id,
    }));
    setSelectOptions("pendingAssetFilter", "All Assets", assets);
  }

  function renderSummaryStrip(counts, conflictCount) {
    const strip = document.getElementById("pendingSummaryStrip");
    if (!strip) return;
    strip.innerHTML = "";
    const items = [
      ["Pending", (counts && counts.PENDING) || 0, ""],
      ["Pending Confirmation", (counts && counts.PENDING_CONFIRMATION) || 0, ""],
      ["Conflicts / Warnings", conflictCount || 0, (conflictCount || 0) > 0 ? "text-warning-emphasis" : ""],
      ["Approved", (counts && counts.APPROVED) || 0, ""],
      ["Rejected", (counts && counts.REJECTED) || 0, ""],
      ["Cancelled", (counts && counts.CANCELLED) || 0, ""],
    ];
    items.forEach(([label, val, valClass]) => {
      const col = RiUI.el("div", "col-6 col-md-2");
      const box = RiUI.el("div", "ri-kpi py-2 px-3");
      box.appendChild(RiUI.el("div", "ri-kpi-label", label));
      box.appendChild(RiUI.el("div", `fw-bold fs-5 mt-1 ${valClass}`, String(val)));
      col.appendChild(box);
      strip.appendChild(col);
    });
  }

  function addDetailRow(dl, label, value, mono) {
    dl.appendChild(RiUI.el("dt", "col-sm-5 text-muted extra-small", label));
    dl.appendChild(RiUI.el("dd", `col-sm-7 small mb-2 ${mono ? "ri-mono" : ""}`, RiUI.notRecorded(value)));
  }

  function renderDetailModal(item, comparison, competingUpdates) {
    const cmp = comparison || item.comparison || {};
    const competing = Array.isArray(competingUpdates)
      ? competingUpdates
      : Array.isArray(cmp.competing_updates)
        ? cmp.competing_updates
        : [];

    document.getElementById("pendingDetailTitle").textContent = `${item.update_id} · ${item.target_asset_code}`;
    document.getElementById("pendingDetailSubtitle").textContent =
      `${RiUI.notRecorded(item.hostname_or_domain)} · ${item.update_type} (${RiUI.notRecorded(item.field_name)})`;

    const body = document.getElementById("pendingDetailBody");
    body.innerHTML = "";

    const statusBar = RiUI.el("div", "d-flex flex-wrap align-items-center justify-content-between gap-2 mb-3");
    const badgeWrap = RiUI.el("div", "d-flex flex-wrap align-items-center gap-1");
    badgeWrap.appendChild(RiUI.el("span", statusBadgeClass(item.processing_status), item.processing_status));
    if (cmp.source_label || item.source_label) {
      badgeWrap.appendChild(
        RiUI.el("span", `badge ${cmp.source_badge_class || item.source_badge_class || "bg-light text-dark border"}`, cmp.source_label || item.source_label)
      );
    }
    if (cmp.creates_renewal_event !== undefined || item.creates_renewal_event !== undefined) {
      const creates = cmp.creates_renewal_event !== undefined ? cmp.creates_renewal_event : item.creates_renewal_event;
      badgeWrap.appendChild(
        RiUI.el(
          "span",
          `badge ${creates ? "bg-success-subtle text-success-emphasis" : "bg-light text-secondary"} border`,
          creates ? "Logs RenewalEvent" : "No RenewalEvent"
        )
      );
    }
    statusBar.appendChild(badgeWrap);
    const ageText = cmp.pending_age_display || item.pending_age_display;
    statusBar.appendChild(
      RiUI.el(
        "div",
        "extra-small text-muted",
        `Received: ${RiUI.notRecorded(item.received_at_display)}${ageText ? " · Age: " + ageText : ""}`
      )
    );
    body.appendChild(statusBar);

    const reasons = Array.isArray(cmp.conflict_reasons)
      ? cmp.conflict_reasons
      : Array.isArray(item.conflict_reasons)
        ? item.conflict_reasons
        : [];
    if (reasons.length > 0) {
      const warn = RiUI.el("div", "alert alert-warning py-2 small mb-3");
      warn.appendChild(RiUI.el("div", "fw-semibold mb-1", "Comparison Warnings & Conflicts"));
      const ul = RiUI.el("ul", "mb-0 ps-3");
      reasons.forEach((r) => ul.appendChild(RiUI.el("li", "", r)));
      warn.appendChild(ul);
      body.appendChild(warn);
    }

    if (cmp.approval_block_reason && !TERMINAL.has(item.processing_status)) {
      body.appendChild(
        RiUI.el("div", "alert alert-secondary py-2 small mb-3", `Approval blocked: ${cmp.approval_block_reason}`)
      );
    } else if (cmp.approval_eligible) {
      body.appendChild(
        RiUI.el("div", "alert alert-success py-2 small mb-3", "Eligible for reviewer approval. Applying updates only the targeted allowlisted field.")
      );
    }

    // 3-way comparison: Snapshot vs Live Verified Current vs Proposed
    const compareCard = RiUI.el("div", "ri-card mb-3");
    const cmpHdr = RiUI.el("div", "ri-card-header");
    cmpHdr.appendChild(RiUI.el("h3", "ri-card-title", "Verified Current vs Proposed Comparison"));
    compareCard.appendChild(cmpHdr);
    const cmpBody = RiUI.el("div", "ri-card-body");
    const cmpRow = RiUI.el("div", "row g-2 text-center");

    const snapVal = cmp.snapshot_previous_value !== undefined
      ? cmp.snapshot_previous_value
      : (item.snapshot_previous_value !== undefined ? item.snapshot_previous_value : (item.previous_expiry_date || item.previous_value));
    const liveVal = cmp.current_verified_value !== undefined
      ? cmp.current_verified_value
      : (item.current_verified_value !== undefined ? item.current_verified_value : snapVal);
    const propVal = cmp.proposed_display_value !== undefined
      ? cmp.proposed_display_value
      : (item.proposed_display_value !== undefined ? item.proposed_display_value : (item.parsed_expiry_date || item.proposed_value));

    const boxes = [
      ["Submission Snapshot", snapVal, "bg-light", "text-muted"],
      ["Live Verified Current", liveVal, cmp.is_stale_conflict ? "bg-danger-subtle" : "bg-light", cmp.is_stale_conflict ? "text-danger-emphasis" : "text-dark"],
      ["Proposed Incoming", propVal, cmp.is_blank_incoming ? "bg-warning-subtle" : "bg-primary-subtle", cmp.is_blank_incoming ? "text-warning-emphasis" : "text-primary-emphasis"],
    ];
    boxes.forEach(([title, value, bgClass, txtClass]) => {
      const col = RiUI.el("div", "col-12 col-sm-4");
      const box = RiUI.el("div", `p-2 border rounded ${bgClass} h-100`);
      box.appendChild(RiUI.el("div", `extra-small ${txtClass}`, title));
      box.appendChild(RiUI.el("div", `ri-mono fw-semibold mt-1 ${txtClass}`, RiUI.notRecorded(value)));
      col.appendChild(box);
      cmpRow.appendChild(col);
    });
    cmpBody.appendChild(cmpRow);
    compareCard.appendChild(cmpBody);
    body.appendChild(compareCard);

    if (competing.length > 0) {
      const cCard = RiUI.el("div", "ri-card mb-3");
      const cHdr = RiUI.el("div", "ri-card-header");
      cHdr.appendChild(RiUI.el("h3", "ri-card-title", `Other Open Updates on Same Field (${competing.length})`));
      cCard.appendChild(cHdr);
      const cBody = RiUI.el("div", "ri-card-body py-2");
      const cList = RiUI.el("ul", "list-unstyled mb-0 small");
      competing.forEach((other) => {
        const li = RiUI.el("li", "py-1 border-bottom");
        li.appendChild(
          RiUI.el(
            "span",
            "ri-mono fw-semibold",
            `${other.update_id} (${other.processing_status})`
          )
        );
        li.appendChild(
          RiUI.el(
            "span",
            "text-muted",
            ` · Proposed: ${RiUI.notRecorded(other.proposed_value)} · Source: ${RiUI.notRecorded(other.source_channel)}`
          )
        );
        cList.appendChild(li);
      });
      cBody.appendChild(cList);
      cCard.appendChild(cBody);
      body.appendChild(cCard);
    }

    if (item.observed_metadata && Object.keys(item.observed_metadata).length > 0) {
      const oCard = RiUI.el("div", "ri-card mb-3");
      const oHdr = RiUI.el("div", "ri-card-header");
      oHdr.appendChild(RiUI.el("h3", "ri-card-title", "Observed SSL Certificate Metadata (Allowlisted)"));
      oCard.appendChild(oHdr);
      const oBody = RiUI.el("div", "ri-card-body");
      const odl = RiUI.el("dl", "row mb-0");
      const m = item.observed_metadata;
      addDetailRow(odl, "Verification Result", m.verification_result);
      addDetailRow(odl, "Hostname Coverage", m.hostname_coverage_status);
      addDetailRow(odl, "Observed Issuer", m.observed_issuer);
      addDetailRow(odl, "Observed Subject", m.observed_subject);
      addDetailRow(odl, "Serial Number", m.observed_serial_number, true);
      addDetailRow(odl, "SHA-256 Fingerprint", m.observed_fingerprint, true);
      addDetailRow(odl, "SAN Names", Array.isArray(m.observed_san_names) ? m.observed_san_names.join(", ") : m.observed_san_names);
      oBody.appendChild(odl);
      oCard.appendChild(oBody);
      body.appendChild(oCard);
    }

    const detailCard = RiUI.el("div", "ri-card");
    const dHdr = RiUI.el("div", "ri-card-header");
    dHdr.appendChild(RiUI.el("h3", "ri-card-title", "Submission & Audit Metadata"));
    detailCard.appendChild(dHdr);
    const dBody = RiUI.el("div", "ri-card-body");
    const dl = RiUI.el("dl", "row mb-0");
    addDetailRow(dl, "Organisation", item.organisation);
    addDetailRow(dl, "Renewal / Issue Start Date", item.parsed_renewal_start_date, true);
    addDetailRow(dl, "Proposed Registrar", item.proposed_registrar);
    const costText = item.proposed_renewal_cost !== null && item.proposed_renewal_cost !== undefined
      ? `${item.proposed_currency ? item.proposed_currency + " " : ""}${item.proposed_renewal_cost}`
      : null;
    addDetailRow(dl, "Proposed Renewal Cost", costText);
    addDetailRow(dl, "Proposed Auto-Renew", item.proposed_auto_renew);
    addDetailRow(dl, "Transaction / Invoice Ref", item.transaction_reference, true);
    addDetailRow(dl, "Evidence Reference", item.evidence_reference);
    addDetailRow(dl, "Remarks / Notes", item.notes);
    addDetailRow(dl, "Source Channel", item.source_channel);
    addDetailRow(dl, "Submitted By", item.submitted_by_email || item.sender_identity);
    addDetailRow(dl, "Reviewer", item.reviewer_email);
    addDetailRow(dl, "Confirmation / Decision At", item.confirmation_timestamp);
    if (item.rejection_reason) addDetailRow(dl, "Rejection / Clarification Reason", item.rejection_reason);
    if (item.cancelled_by_email || item.cancelled_at || item.cancellation_reason) {
      addDetailRow(dl, "Cancelled By", item.cancelled_by_email);
      addDetailRow(dl, "Cancelled At", item.cancelled_at);
      addDetailRow(dl, "Cancellation Reason", item.cancellation_reason);
    }
    addDetailRow(dl, "Record Expires (10d Retention)", item.expires_at_display);
    dBody.appendChild(dl);
    detailCard.appendChild(dBody);
    body.appendChild(detailCard);

    bootstrap.Modal.getOrCreateInstance(document.getElementById("pendingDetailModal")).show();
  }

  async function openDetailModal(item) {
    try {
      const res = await ApiClient.get(`/api/pending/${item.id}`);
      if (res && res.pending) {
        renderDetailModal(res.pending, res.comparison, res.competing_updates);
        return;
      }
    } catch (err) {
      if (item.update_type === "DOMAIN") {
        try {
          const fallback = await ApiClient.get(`/api/domain-renewals/${item.id}`);
          if (fallback && fallback.pending) {
            renderDetailModal(fallback.pending, item.comparison, null);
            return;
          }
        } catch (_ignored) {
          // surface original error below
        }
      }
      RiUI.showGlobalAlert(err.message || "Could not load pending update details.", "danger");
      return;
    }
    renderDetailModal(item, item.comparison, null);
  }

  function renderPagination(page, totalPages) {
    const ul = document.getElementById("pendingPagination");
    if (!ul) return;
    ul.innerHTML = "";
    const addBtn = (label, targetPage, disabled, active) => {
      const li = RiUI.el("li", `page-item ${disabled ? "disabled" : ""} ${active ? "active" : ""}`);
      const btn = RiUI.el("button", "page-link", label);
      btn.type = "button";
      if (!disabled && !active) {
        btn.addEventListener("click", () => {
          currentPage = targetPage;
          loadPending();
        });
      }
      li.appendChild(btn);
      ul.appendChild(li);
    };
    addBtn("Prev", page - 1, page <= 1, false);
    addBtn(`${page} / ${totalPages}`, page, false, true);
    addBtn("Next", page + 1, page >= totalPages, false);
  }

  function openActionModal(item, action) {
    pendingActionCtx = { item, action };
    const titleMap = {
      APPROVE: "Approve & Apply Update",
      REJECT: "Reject Pending Update",
      CLARIFY: "Request Clarification",
      CANCEL: "Cancel Submission",
    };
    document.getElementById("pendingActionTitle").textContent = titleMap[action] || "Confirm Action";
    const details = document.getElementById("pendingActionDetails");
    details.innerHTML = "";
    details.appendChild(RiUI.el("div", "fw-semibold", `${item.update_id} · ${item.target_asset_code} (${item.update_type})`));
    const currentVal = item.current_verified_value !== undefined
      ? item.current_verified_value
      : (item.previous_expiry_date || item.previous_value);
    const propVal = item.proposed_display_value !== undefined
      ? item.proposed_display_value
      : (item.parsed_expiry_date || item.proposed_value);
    details.appendChild(
      RiUI.el(
        "div",
        "text-muted",
        `Current: ${RiUI.notRecorded(currentVal)} → Proposed: ${RiUI.notRecorded(propVal)}`
      )
    );
    if (item.proposed_registrar) {
      details.appendChild(RiUI.el("div", "text-muted", `Proposed registrar: ${item.proposed_registrar}`));
    }
    if (item.proposed_renewal_cost !== null && item.proposed_renewal_cost !== undefined) {
      details.appendChild(
        RiUI.el("div", "text-muted", `Proposed cost: ${item.proposed_currency ? item.proposed_currency + " " : ""}${item.proposed_renewal_cost}`)
      );
    }
    if (item.transaction_reference) {
      details.appendChild(RiUI.el("div", "text-muted", `Reference / Transaction ID: ${item.transaction_reference}`));
    }
    if (action === "APPROVE") {
      const createsEvent = Boolean(item.creates_renewal_event);
      const msg = createsEvent
        ? `Approving verifies the current ${item.update_type} expiry still matches the submission snapshot, updates only targeted ${item.update_type} fields, and records an immutable RenewalEvent. Original domain purchase dates remain immutable.`
        : `Approving applies only the allowlisted ${item.update_type} field (${RiUI.notRecorded(item.field_name)}). It does not create a RenewalEvent or modify unrelated Domain/SSL expiry dates.`;
      details.appendChild(RiUI.el("div", "alert alert-warning py-2 small mt-2 mb-0", msg));
      if (item.has_conflicting_pending && Array.isArray(item.conflicting_update_ids) && item.conflicting_update_ids.length > 0) {
        details.appendChild(
          RiUI.el(
            "div",
            "alert alert-danger py-2 small mt-2 mb-0",
            `Competing open update(s) on this field: ${item.conflicting_update_ids.join(", ")}. Approving will make them stale.`
          )
        );
      }
    }
    if (action === "CANCEL") {
      details.appendChild(
        RiUI.el(
          "div",
          "alert alert-secondary py-2 small mt-2 mb-0",
          "Cancelling preserves the verified domain expiry date and prevents this submission from being approved later."
        )
      );
    }

    const reasonGroup = document.getElementById("pendingReasonGroup");
    const reasonInput = document.getElementById("pendingActionReason");
    const reasonLabel = document.getElementById("pendingReasonLabel");
    reasonInput.value = "";
    document.getElementById("pendingActionError").classList.add("d-none");

    if (action === "REJECT" || action === "CLARIFY" || action === "CANCEL") {
      reasonGroup.classList.remove("d-none");
      reasonLabel.textContent = action === "REJECT"
        ? "Rejection Reason (required)"
        : action === "CANCEL"
          ? "Cancellation Reason (optional)"
          : "Clarification Note";
    } else {
      reasonGroup.classList.add("d-none");
    }

    const btn = document.getElementById("btnConfirmPendingAction");
    btn.className = action === "REJECT"
      ? "btn btn-danger btn-sm"
      : action === "CANCEL"
        ? "btn btn-secondary btn-sm"
        : "btn btn-primary btn-sm";
    btn.textContent = action === "APPROVE"
      ? "Approve & Apply"
      : action === "REJECT"
        ? "Reject"
        : action === "CANCEL"
          ? "Confirm Cancel"
          : "Save Note";

    bootstrap.Modal.getOrCreateInstance(document.getElementById("pendingActionModal")).show();
  }

  async function submitPendingAction() {
    if (!pendingActionCtx) return;
    const { item, action } = pendingActionCtx;
    const reason = (document.getElementById("pendingActionReason").value || "").trim();
    const errBox = document.getElementById("pendingActionError");
    errBox.classList.add("d-none");

    if (action === "REJECT" && !reason) {
      errBox.textContent = "Please provide a rejection reason.";
      errBox.classList.remove("d-none");
      return;
    }
    try {
      const res = await ApiClient.post(`/api/pending/${item.id}/action`, { action, reason });
      bootstrap.Modal.getOrCreateInstance(document.getElementById("pendingActionModal")).hide();
      RiUI.showGlobalAlert(res.message || "Update processed.", "success");
      loadPending();
    } catch (err) {
      errBox.textContent = err.message || "Action failed.";
      errBox.classList.remove("d-none");
    }
  }

  async function loadPending() {
    const host = document.getElementById("pendingContentHost");
    const canManage = host.getAttribute("data-can-manage") === "1";
    const tbody = document.getElementById("pendingTableBody");
    const empty = document.getElementById("pendingEmpty");
    const params = new URLSearchParams({
      page: String(currentPage),
      per_page: "25",
    });
    const q = (document.getElementById("pendingSearch").value || "").trim();
    const st = document.getElementById("pendingStatusFilter").value;
    const ty = document.getElementById("pendingTypeFilter").value;
    const srcEl = document.getElementById("pendingSourceFilter");
    const orgEl = document.getElementById("pendingOrgFilter");
    const assetEl = document.getElementById("pendingAssetFilter");
    const dfEl = document.getElementById("pendingDateFrom");
    const dtEl = document.getElementById("pendingDateTo");
    const cfEl = document.getElementById("pendingConflictOnly");

    if (q) params.set("q", q);
    if (st) params.set("status", st);
    if (ty) params.set("update_type", ty);
    if (srcEl && srcEl.value) params.set("source_channel", srcEl.value);
    if (orgEl && orgEl.value) params.set("organisation", orgEl.value);
    if (assetEl && assetEl.value) params.set("asset_id", assetEl.value);
    if (dfEl && dfEl.value) params.set("date_from", dfEl.value);
    if (dtEl && dtEl.value) params.set("date_to", dtEl.value);
    if (cfEl && cfEl.checked) params.set("has_conflict", "1");

    try {
      const data = await ApiClient.get(`/api/pending?${params.toString()}`);
      renderSummaryStrip(data.status_counts || {}, data.conflict_count || 0);
      renderFacets(data.facets || null);

      const page = data.page || 1;
      const perPage = data.per_page || 25;
      const totalPages = data.total_pages || 1;
      const total = data.total || 0;
      document.getElementById("pendingTotalBadge").textContent = `${total} update${total === 1 ? "" : "s"}`;
      const conflictBadge = document.getElementById("pendingConflictBadge");
      if (conflictBadge) {
        const cc = data.conflict_count || 0;
        conflictBadge.textContent = `${cc} conflict${cc === 1 ? "" : "s"}`;
        conflictBadge.classList.toggle("d-none", cc === 0);
      }
      const meta = document.getElementById("pendingPageMeta");
      if (meta) {
        meta.textContent = total
          ? `Showing ${(page - 1) * perPage + 1}–${Math.min(page * perPage, total)} of ${total}`
          : "Showing 0 of 0";
      }
      renderPagination(page, totalPages);
      tbody.innerHTML = "";
      if (!data.items || data.items.length === 0) {
        empty.classList.remove("d-none");
        return;
      }
      empty.classList.add("d-none");
      data.items.forEach((item) => {
        const tr = document.createElement("tr");
        if (item.has_conflict && !TERMINAL.has(item.processing_status)) {
          tr.classList.add("table-warning");
        }
        tr.appendChild(RiUI.el("td", "ri-mono small", item.update_id));

        const tdAsset = document.createElement("td");
        tdAsset.appendChild(RiUI.el("div", "fw-medium small", RiUI.notRecorded(item.hostname_or_domain)));
        const assetSub = [item.target_asset_code, item.organisation].filter(Boolean).join(" · ");
        tdAsset.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", assetSub || item.target_asset_code));
        tr.appendChild(tdAsset);

        const tdType = document.createElement("td");
        tdType.appendChild(RiUI.el("div", "fw-semibold small", item.update_type));
        tdType.appendChild(RiUI.el("div", "extra-small text-muted", RiUI.notRecorded(item.field_name)));
        tr.appendChild(tdType);

        const tdVal = document.createElement("td");
        const liveVal = item.current_verified_value !== undefined
          ? item.current_verified_value
          : (item.previous_expiry_date || item.previous_value);
        const snapVal = item.snapshot_previous_value !== undefined
          ? item.snapshot_previous_value
          : (item.previous_expiry_date || item.previous_value);
        const propVal = item.proposed_display_value !== undefined
          ? item.proposed_display_value
          : (item.proposed_value || item.parsed_expiry_date);
        tdVal.appendChild(RiUI.el("div", "extra-small text-muted", `Current: ${RiUI.notRecorded(liveVal)}`));
        if (snapVal && liveVal && String(snapVal) !== String(liveVal)) {
          tdVal.appendChild(RiUI.el("div", "extra-small text-danger", `Snapshot: ${snapVal}`));
        }
        tdVal.appendChild(RiUI.el("div", "small fw-medium", `Proposed: ${RiUI.notRecorded(propVal)}`));
        if (item.transaction_reference) {
          tdVal.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", `Ref: ${item.transaction_reference}`));
        }
        const flags = RiUI.el("div", "d-flex flex-wrap gap-1 mt-1");
        if (item.is_stale_conflict) {
          flags.appendChild(RiUI.el("span", "badge bg-danger-subtle text-danger-emphasis border", "Stale Conflict"));
        }
        if (item.has_conflicting_pending) {
          flags.appendChild(
            RiUI.el(
              "span",
              "badge bg-warning-subtle text-warning-emphasis border",
              `Competing (${(item.conflicting_update_ids || []).length})`
            )
          );
        }
        if (item.is_blank_incoming && !TERMINAL.has(item.processing_status)) {
          flags.appendChild(RiUI.el("span", "badge bg-warning-subtle text-warning-emphasis border", "Blank Value"));
        }
        if (flags.childNodes.length > 0) tdVal.appendChild(flags);
        tr.appendChild(tdVal);

        const tdSrc = document.createElement("td");
        if (item.source_label) {
          tdSrc.appendChild(RiUI.el("span", `badge ${item.source_badge_class || "bg-light text-dark border"} mb-1`, item.source_label));
        } else {
          tdSrc.appendChild(RiUI.el("div", "small", RiUI.notRecorded(item.source_channel)));
        }
        tdSrc.appendChild(RiUI.el("div", "extra-small text-muted", RiUI.notRecorded(item.sender_identity)));
        tr.appendChild(tdSrc);

        const tdSt = document.createElement("td");
        tdSt.appendChild(RiUI.el("span", statusBadgeClass(item.processing_status), item.processing_status));
        if (item.reviewer_email) {
          tdSt.appendChild(RiUI.el("div", "extra-small text-muted mt-1", `Reviewer: ${item.reviewer_email}`));
        }
        if (item.rejection_reason) {
          tdSt.appendChild(RiUI.el("div", "extra-small text-danger mt-1", item.rejection_reason));
        }
        if (item.cancellation_reason) {
          tdSt.appendChild(RiUI.el("div", "extra-small text-muted mt-1", item.cancellation_reason));
        }
        tr.appendChild(tdSt);

        const tdTime = document.createElement("td");
        tdTime.appendChild(RiUI.el("div", "extra-small text-muted", RiUI.notRecorded(item.received_at_display)));
        if (!TERMINAL.has(item.processing_status) && item.pending_age_display) {
          tdTime.appendChild(RiUI.el("span", "badge bg-light text-secondary border mt-1", `Age ${item.pending_age_display}`));
        }
        tr.appendChild(tdTime);

        const tdAct = RiUI.el("td", "text-end text-nowrap");
        const btnDet = RiUI.el("button", "btn btn-outline-primary btn-sm py-0 px-2 me-1", "Details");
        btnDet.type = "button";
        btnDet.addEventListener("click", () => openDetailModal(item));
        tdAct.appendChild(btnDet);

        const isTerminal = TERMINAL.has(item.processing_status);
        const allowApprove = item.can_approve !== undefined ? Boolean(item.can_approve) : canManage;
        // Cancellation is strictly DOMAIN-only; respect server flag
        const allowCancel = item.can_cancel !== undefined ? Boolean(item.can_cancel) : (canManage && item.update_type === "DOMAIN");

        if (!isTerminal && (canManage || allowCancel)) {
          if (allowApprove) {
            const btnOk = RiUI.el("button", "btn btn-success btn-sm py-0 px-2 me-1", "Approve");
            btnOk.type = "button";
            btnOk.addEventListener("click", () => openActionModal(item, "APPROVE"));
            tdAct.appendChild(btnOk);
          } else if (canManage) {
            const blockLabel = item.is_self_approval
              ? "Own submit"
              : item.is_stale_conflict
                ? "Conflict"
                : item.is_blank_incoming
                  ? "Blank value"
                  : "Blocked";
            const badge = RiUI.el("span", "extra-small text-muted me-1", blockLabel);
            if (item.approval_block_reason) badge.title = item.approval_block_reason;
            tdAct.appendChild(badge);
          }
          if (canManage) {
            const btnCl = RiUI.el("button", "btn btn-outline-warning btn-sm py-0 px-2 me-1", "Clarify");
            btnCl.type = "button";
            btnCl.addEventListener("click", () => openActionModal(item, "CLARIFY"));
            const btnNo = RiUI.el("button", "btn btn-outline-danger btn-sm py-0 px-2 me-1", "Reject");
            btnNo.type = "button";
            btnNo.addEventListener("click", () => openActionModal(item, "REJECT"));
            tdAct.appendChild(btnCl);
            tdAct.appendChild(btnNo);
          }
          if (allowCancel) {
            const btnCan = RiUI.el("button", "btn btn-outline-secondary btn-sm py-0 px-2", "Cancel");
            btnCan.type = "button";
            btnCan.addEventListener("click", () => openActionModal(item, "CANCEL"));
            tdAct.appendChild(btnCan);
          }
        } else {
          tdAct.appendChild(RiUI.el("span", "extra-small text-muted", isTerminal ? "Finalized" : "Read-only"));
        }
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      });
    } catch (err) {
      if (err.status === 423) {
        RiUI.renderNoActiveWorkbook(host, err.message);
      } else {
        RiUI.showGlobalAlert(err.message || "Failed to load pending verification queue.", "danger");
      }
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    document.getElementById("pendingFilterForm").addEventListener("submit", (e) => {
      e.preventDefault();
      currentPage = 1;
      loadPending();
    });
    document.getElementById("btnResetPending").addEventListener("click", () => {
      document.getElementById("pendingSearch").value = "";
      document.getElementById("pendingStatusFilter").value = "";
      document.getElementById("pendingTypeFilter").value = "";
      ["pendingSourceFilter", "pendingOrgFilter", "pendingAssetFilter", "pendingDateFrom", "pendingDateTo"].forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.value = "";
      });
      const cf = document.getElementById("pendingConflictOnly");
      if (cf) cf.checked = false;
      currentPage = 1;
      loadPending();
    });
    document.getElementById("btnConfirmPendingAction").addEventListener("click", submitPendingAction);
    const verFilter = document.getElementById("verCaseStatusFilter");
    if (verFilter) {
      verFilter.addEventListener("change", () => loadVerificationCases());
    }
    loadPending();
    loadVerificationCases();
  });

  function verBadgeClass(status) {
    const map = {
      VERIFIED_AUTO_UPDATED: "bg-success-subtle text-success-emphasis border",
      AWAITING_VERIFICATION: "bg-info-subtle text-info-emphasis border",
      VERIFICATION_PENDING: "bg-warning-subtle text-warning-emphasis border",
      VERIFICATION_UNAVAILABLE: "bg-secondary-subtle text-secondary border",
      RENEWAL_NOT_COMPLETED: "bg-warning-subtle text-warning-emphasis border",
      CLAIM_REJECTED: "bg-danger-subtle text-danger-emphasis border",
      CLAIM_CORRECTED: "bg-primary-subtle text-primary-emphasis border",
    };
    return map[status] || "bg-light text-dark border";
  }

  async function openVerificationCaseDetail(caseId) {
    try {
      const data = await ApiClient.get(`/api/renewal-agent/cases/${caseId}`);
      const c = data.case || {};
      const titleEl = document.getElementById("pendingDetailTitle");
      const subEl = document.getElementById("pendingDetailSubtitle");
      const bodyEl = document.getElementById("pendingDetailBody");
      titleEl.textContent = `Verification Case ${c.case_code || ""}`;
      subEl.textContent = `${c.hostname || ""} · ${c.renewal_type || ""} · ${c.verification_status || ""}`;
      bodyEl.innerHTML = "";
      const dl = RiUI.el("dl", "row small mb-0");
      const rows = [
        ["Organisation", c.organisation || "Not recorded"],
        ["Hostname", c.hostname || "Not recorded"],
        ["Renewal Type", c.renewal_type || "—"],
        ["Sender Email", c.sender_email || "Restricted"],
        ["Sender Auth Result", c.sender_auth_result || "—"],
        ["Original Verified Expiry", c.original_expiry_date || "Not recorded"],
        ["Claimed New Expiry", c.claimed_new_expiry_date || "Not recorded"],
        ["Observed Expiry", c.observed_expiry_date || "Not verified yet"],
        ["Verification Source", c.verification_source || "Pending"],
        ["Last Verified (IST)", c.last_verified_at_display || "Not yet attempted"],
        ["Outcome / Reason", c.outcome_reason || "—"],
        ["Confirmation Email Status", c.confirmation_status || "NOT_QUEUED"],
      ];
      if (c.explanation) rows.push(["Extracted Explanation", c.explanation]);
      if (c.evidence_references && c.evidence_references.length) {
        rows.push(["Evidence References", c.evidence_references.join(", ")]);
      }
      rows.forEach(([label, val]) => {
        dl.appendChild(RiUI.el("dt", "col-sm-4 text-muted", label));
        dl.appendChild(RiUI.el("dd", "col-sm-8", String(val)));
      });
      bodyEl.appendChild(dl);
      bootstrap.Modal.getOrCreateInstance(document.getElementById("pendingDetailModal")).show();
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to load verification case details.", "danger");
    }
  }

  async function loadVerificationCases() {
    const tbody = document.getElementById("verCaseTableBody");
    const empty = document.getElementById("verCaseEmpty");
    const badge = document.getElementById("verCaseTotalBadge");
    if (!tbody) return;
    const status = (document.getElementById("verCaseStatusFilter") || {}).value || "";
    try {
      const qs = status ? `?status=${encodeURIComponent(status)}` : "";
      const data = await ApiClient.get(`/api/renewal-agent/cases${qs}`);
      const items = data.items || [];
      if (badge) badge.textContent = `${items.length} case${items.length === 1 ? "" : "s"}`;
      tbody.innerHTML = "";
      if (!items.length) {
        empty.classList.remove("d-none");
        return;
      }
      empty.classList.add("d-none");
      items.forEach((c) => {
        const tr = document.createElement("tr");
        const tdCase = document.createElement("td");
        tdCase.appendChild(RiUI.el("div", "fw-semibold small ri-mono", c.case_code || `CASE-${c.id}`));
        if (c.is_demo) tdCase.appendChild(RiUI.el("span", "badge bg-warning-subtle text-warning-emphasis border extra-small", "DEMO"));
        tr.appendChild(tdCase);

        const tdAsset = document.createElement("td");
        tdAsset.appendChild(RiUI.el("div", "small fw-medium", c.hostname || "—"));
        tdAsset.appendChild(RiUI.el("span", "badge bg-light text-dark border extra-small", c.renewal_type || "—"));
        tr.appendChild(tdAsset);

        const tdSender = document.createElement("td");
        tdSender.appendChild(RiUI.el("div", "small", c.contact_name || c.sender_email || "Restricted"));
        if (c.sender_auth_result) {
          tdSender.appendChild(RiUI.el("div", "extra-small text-muted", c.sender_auth_result));
        }
        tr.appendChild(tdSender);

        const tdExp = document.createElement("td");
        tdExp.appendChild(
          RiUI.el("div", "small", `${c.claimed_new_expiry_date || "—"} → ${c.observed_expiry_date || "Pending"}`)
        );
        if (c.verification_source) {
          tdExp.appendChild(RiUI.el("div", "extra-small text-muted", c.verification_source));
        }
        tr.appendChild(tdExp);

        const tdSt = document.createElement("td");
        tdSt.appendChild(RiUI.el("span", `badge ${verBadgeClass(c.verification_status)} extra-small`, c.verification_status || "—"));
        tr.appendChild(tdSt);

        tr.appendChild(RiUI.el("td", "extra-small text-muted", c.confirmation_status || "NOT_QUEUED"));

        const tdAct = document.createElement("td");
        tdAct.className = "text-end";
        const btn = RiUI.el("button", "btn btn-outline-primary btn-sm py-0 px-2", "View");
        btn.type = "button";
        btn.addEventListener("click", () => openVerificationCaseDetail(c.id));
        tdAct.appendChild(btn);
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      });
    } catch (err) {
      if (empty) empty.classList.remove("d-none");
    }
  }
})();
