/**
 * Workbook Management client module (Vanilla JS).
 * Renders all untrusted workbook data safely via textContent (no innerHTML injection).
 */
(function () {
  let currentState = window.WORKBOOK_INITIAL_STATE || {};
  const canManage = Boolean(window.WORKBOOK_CAN_MANAGE);
  let selectedPreviewWorkbook = null;

  const replaceModalEl = document.getElementById("replaceModal");
  const mergeModalEl = document.getElementById("mergeModal");
  const deleteModalEl = document.getElementById("deleteModal");
  const replaceModal = replaceModalEl ? new bootstrap.Modal(replaceModalEl) : null;
  const mergeModal = mergeModalEl ? new bootstrap.Modal(mergeModalEl) : null;
  const deleteModal = deleteModalEl ? new bootstrap.Modal(deleteModalEl) : null;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showAlert(message, type = "info") {
    const container = document.getElementById("alertContainer");
    if (!container) return;
    container.innerHTML = "";
    const alert = el("div", `alert alert-${type} alert-dismissible fade show py-2 small`, message);
    alert.setAttribute("role", "alert");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-close";
    btn.setAttribute("data-bs-dismiss", "alert");
    alert.appendChild(btn);
    container.appendChild(alert);
  }

  function renderStatus(snapshot) {
    currentState = snapshot;
    const active = snapshot.active_workbook;
    const hasActive = Boolean(snapshot.has_active_workbook && active);

    const banner = document.getElementById("noActiveBanner");
    if (banner) banner.classList.toggle("d-none", hasActive);
    const noMsg = document.getElementById("noActiveMessage");
    if (noMsg && snapshot.message) noMsg.textContent = snapshot.message;

    const badge = document.getElementById("activeStateBadge");
    if (badge) {
      badge.textContent = snapshot.system_state;
      badge.className = `badge rounded-1 ${hasActive ? "text-bg-success" : "text-bg-secondary"}`;
    }

    document.getElementById("statusFilename").textContent = hasActive ? active.original_filename : "None";
    document.getElementById("statusValidation").textContent = hasActive ? active.validation_status : "—";
    document.getElementById("statusCounts").textContent = hasActive
      ? `${active.row_counts.current} / ${active.row_counts.pending} / ${active.row_counts.renewals}`
      : "0 / 0 / 0";
    document.getElementById("statusUploadedAt").textContent = hasActive ? active.uploaded_at_display : "—";
    document.getElementById("statusImportedAt").textContent = hasActive && active.imported_at_display ? active.imported_at_display : "—";
    document.getElementById("statusExpiresAt").textContent = hasActive ? active.expires_at_display : "—";

    const btnPreviewActive = document.getElementById("btnPreviewActive");
    if (btnPreviewActive) btnPreviewActive.disabled = !hasActive;
    const btnDelete = document.getElementById("btnDeleteActive");
    if (btnDelete) btnDelete.disabled = !hasActive;
    const btnExport = document.getElementById("btnExportWorkbook");
    if (btnExport) {
      btnExport.classList.toggle("disabled", !hasActive);
      btnExport.setAttribute("aria-disabled", String(!hasActive));
    }

    if (snapshot.retention && snapshot.retention.retained_counts) {
      const c = snapshot.retention.retained_counts;
      document.getElementById("retAssets").textContent = c.assets;
      document.getElementById("retPending").textContent = c.pending_updates;
      document.getElementById("retRenewals").textContent = c.renewal_events;
      document.getElementById("retAudit").textContent = c.audit_records;
    }

    renderUploadHistory(snapshot.upload_history || []);
    renderProcessingHistory(snapshot.processing_history || []);
  }

  function renderUploadHistory(rows) {
    const tbody = document.getElementById("uploadHistoryBody");
    if (!tbody) return;
    tbody.innerHTML = "";
    if (!rows.length) {
      const tr = el("tr");
      const td = el("td", "text-center text-muted py-4", "No retained workbook uploads. Upload a valid .xlsx file to begin.");
      td.colSpan = 6;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    rows.forEach((wb) => {
      const tr = el("tr");
      tr.appendChild(el("td", "fw-medium text-truncate max-w-220", wb.original_filename));
      const stateTd = el("td");
      stateTd.appendChild(el("span", "badge bg-light text-dark border", wb.state));
      tr.appendChild(stateTd);
      tr.appendChild(
        el(
          "td",
          wb.validation_status === "PASSED" ? "text-success fw-medium" : "text-danger fw-medium",
          wb.validation_status
        )
      );
      tr.appendChild(el("td", "", `${wb.row_counts.current}/${wb.row_counts.pending}/${wb.row_counts.renewals}`));
      tr.appendChild(el("td", "text-muted", wb.uploaded_at_display));
      const actTd = el("td", "text-end");
      const btn = el("button", "btn btn-link btn-sm p-0", "Inspect");
      btn.type = "button";
      btn.addEventListener("click", () => loadPreview(wb.id));
      actTd.appendChild(btn);
      tr.appendChild(actTd);
      tbody.appendChild(tr);
    });
  }

  function renderProcessingHistory(rows) {
    const tbody = document.getElementById("processingHistoryBody");
    if (!tbody) return;
    tbody.innerHTML = "";
    if (!rows.length) {
      const tr = el("tr");
      const td = el("td", "text-center text-muted py-4", "No recent processing transitions.");
      td.colSpan = 3;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    rows.forEach((h) => {
      const tr = el("tr");
      const transTd = el("td");
      transTd.appendChild(el("span", "text-muted", `${h.from_state || "—"} → `));
      transTd.appendChild(el("span", "fw-medium", h.to_state));
      tr.appendChild(transTd);
      tr.appendChild(el("td", "", h.action));
      tr.appendChild(el("td", "text-muted", h.created_at_display));
      tbody.appendChild(tr);
    });
  }

  function renderSampleTable(containerId, rows, columns) {
    const container = document.getElementById(containerId);
    if (!container) return;
    container.innerHTML = "";
    if (!rows || !rows.length) {
      container.appendChild(el("div", "text-muted small py-3", "No populated rows in this worksheet."));
      return;
    }
    const table = el("table", "table table-sm table-bordered small mb-0");
    const thead = el("thead", "table-light");
    const htr = el("tr");
    columns.forEach((col) => htr.appendChild(el("th", "text-nowrap", col)));
    thead.appendChild(htr);
    table.appendChild(thead);

    const tbody = el("tbody");
    rows.forEach((row) => {
      const tr = el("tr");
      columns.forEach((col) => {
        const val = row[col];
        tr.appendChild(el("td", "text-nowrap", val === null || val === undefined || val === "" ? "—" : String(val)));
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    container.appendChild(table);
  }

  function renderPreview(previewData) {
    const wb = previewData.workbook;
    const val = previewData.validation || {};
    selectedPreviewWorkbook = wb;

    const panel = document.getElementById("previewPanel");
    panel.classList.remove("d-none");

    document.getElementById("previewMeta").textContent =
      `${wb.original_filename} · Uploaded ${wb.uploaded_at_display} · State: ${wb.state} · Sheets: ${(wb.sheet_names || []).join(", ")}`;

    const hasActive = Boolean(currentState.has_active_workbook);
    const isStagedReady = wb.validation_status === "PASSED" && wb.state === "READY_FOR_IMPORT";

    if (canManage) {
      document.getElementById("btnInitialImport").classList.toggle("d-none", !(isStagedReady && !hasActive));
      document.getElementById("btnPreviewReplace").classList.toggle("d-none", !(isStagedReady && hasActive && !wb.is_active));
      document.getElementById("btnPreviewMerge").classList.toggle("d-none", !(isStagedReady && hasActive && !wb.is_active));
      document.getElementById("btnCancelUpload").classList.toggle("d-none", wb.is_active || wb.state === "DELETED" || wb.state === "REPLACED");
    }

    // Summary mini cards
    const summaryRow = document.getElementById("previewSummaryCards");
    summaryRow.innerHTML = "";
    const cards = [
      { label: "Current Valid / Invalid", value: `${(val.valid_counts || {}).current || 0} / ${(val.invalid_counts || {}).current || 0}` },
      { label: "Pending Valid / Invalid", value: `${(val.valid_counts || {}).pending || 0} / ${(val.invalid_counts || {}).pending || 0}` },
      { label: "Renewals Valid / Invalid", value: `${(val.valid_counts || {}).renewals || 0} / ${(val.invalid_counts || {}).renewals || 0}` },
      { label: "Errors", value: String((val.errors || []).length) },
      { label: "Warnings", value: String((val.warnings || []).length) },
      { label: "Duplicates", value: String((val.duplicates || []).length) },
    ];
    cards.forEach((c) => {
      const col = el("div", "col-6 col-md-4 col-lg-2");
      const box = el("div", "border rounded-2 p-2 bg-light");
      box.appendChild(el("div", "extra-small text-muted", c.label));
      box.appendChild(el("div", "fw-semibold", c.value));
      col.appendChild(box);
      summaryRow.appendChild(col);
    });

    // Validation details list
    const details = document.getElementById("validationDetailsContent");
    details.innerHTML = "";

    const renderSection = (title, items, badgeClass, formatter) => {
      if (!items || !items.length) return;
      const heading = el("h3", "h6 fs-6 fw-semibold mt-3 mb-2", `${title} (${items.length})`);
      details.appendChild(heading);
      const list = el("ul", "list-group list-group-flush border rounded-2");
      items.slice(0, 50).forEach((item) => {
        const li = el("li", "list-group-item d-flex align-items-start gap-2 py-2");
        li.appendChild(el("span", `badge ${badgeClass}`, item.sheet || "Info"));
        li.appendChild(el("span", "", formatter(item)));
        list.appendChild(li);
      });
      details.appendChild(list);
    };

    if (!(val.errors || []).length && !(val.warnings || []).length && !(val.missing_info || []).length) {
      details.appendChild(el("div", "alert alert-success py-2 small mb-0", "All three operational worksheets passed validation with zero errors or warnings."));
    }

    renderSection("Validation Errors", val.errors, "text-bg-danger", (e) => `Row ${e.row} [${e.field}]: ${e.message}`);
    renderSection("Duplicate Records", val.duplicates, "text-bg-warning", (d) => `Row ${d.row} (${d.identifier}): ${d.message}`);
    renderSection("Warnings", val.warnings, "text-bg-warning", (w) => w.message);
    renderSection("Missing Expiry Information (Remains Unknown)", val.missing_info, "text-bg-secondary", (m) => `Row ${m.row} (${m.asset_id}): ${m.message}`);

    const samples = previewData.sample_rows || {};
    renderSampleTable("sampleCurrentTable", samples.current, [
      "asset_id", "organisation", "domain_or_subdomain", "parent_registered_root_domain", "asset_type",
      "record_owner", "original_domain_purchase_date", "domain_expiry_date", "domain_auto_renew",
      "domain_renewal_status", "ssl_provider", "ssl_expiry_date", "verification_status",
      "website_url", "missing_fields",
    ]);
    renderSampleTable("samplePendingTable", samples.pending, [
      "update_id", "target_asset_code", "update_type", "field_name", "previous_value", "proposed_value", "processing_status",
    ]);
    renderSampleTable("sampleRenewalsTable", samples.renewals, [
      "event_id", "asset_code", "renewal_type", "effective_renewal_date", "previous_expiry_date", "new_expiry_date", "provider", "renewal_cost",
    ]);

    panel.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  async function refreshStatus() {
    const data = await ApiClient.get("/api/workbooks/status");
    renderStatus(data);
  }

  async function loadPreview(workbookId) {
    try {
      const data = await ApiClient.get(`/api/workbooks/${encodeURIComponent(workbookId)}/preview`);
      renderPreview(data);
    } catch (err) {
      showAlert(err.message, "danger");
    }
  }

  // Upload handler
  const fileInput = document.getElementById("workbookFileInput");
  if (fileInput) {
    fileInput.addEventListener("change", async () => {
      const file = fileInput.files && fileInput.files[0];
      if (!file) return;
      const formData = new FormData();
      formData.append("file", file);
      try {
        const res = await ApiClient.upload("/api/workbooks/upload", formData);
        showAlert(`Uploaded and validated "${res.workbook.original_filename}". Review preview before importing.`, "success");
        await refreshStatus();
        renderPreview(res.preview);
      } catch (err) {
        if (err.data && err.data.preview) {
          showAlert("Workbook failed validation. Inspect the errors below before re-uploading.", "danger");
          await refreshStatus();
          renderPreview(err.data.preview);
        } else {
          showAlert(err.message, "danger");
        }
      } finally {
        fileInput.value = "";
      }
    });
  }

  // Inspect buttons in server-rendered initial table
  document.querySelectorAll(".btn-inspect-wb").forEach((btn) => {
    btn.addEventListener("click", () => loadPreview(btn.getAttribute("data-wb-id")));
  });

  const btnPreviewActive = document.getElementById("btnPreviewActive");
  if (btnPreviewActive) {
    btnPreviewActive.addEventListener("click", () => {
      if (currentState.active_workbook) loadPreview(currentState.active_workbook.id);
    });
  }

  const btnClosePreview = document.getElementById("btnClosePreview");
  if (btnClosePreview) {
    btnClosePreview.addEventListener("click", () => {
      document.getElementById("previewPanel").classList.add("d-none");
    });
  }

  // Initial Import
  const btnInitialImport = document.getElementById("btnInitialImport");
  if (btnInitialImport) {
    btnInitialImport.addEventListener("click", async () => {
      if (!selectedPreviewWorkbook) return;
      try {
        const res = await ApiClient.post(`/api/workbooks/${encodeURIComponent(selectedPreviewWorkbook.id)}/import`, { confirmed: true });
        showAlert(`Initial import completed for "${res.workbook.original_filename}".`, "success");
        document.getElementById("previewPanel").classList.add("d-none");
        await refreshStatus();
      } catch (err) {
        showAlert(err.message, "danger");
      }
    });
  }

  // Replace Preview & Confirm
  const btnPreviewReplace = document.getElementById("btnPreviewReplace");
  if (btnPreviewReplace) {
    btnPreviewReplace.addEventListener("click", async () => {
      if (!selectedPreviewWorkbook) return;
      try {
        const data = await ApiClient.get(`/api/workbooks/${encodeURIComponent(selectedPreviewWorkbook.id)}/replace/preview`);
        const body = document.getElementById("replaceModalBody");
        body.innerHTML = "";
        const diff = data.diff;
        const warn = el("div", "alert alert-warning small");
        const ul = el("ul", "mb-0 ps-3");
        (diff.consequences || []).forEach((c) => ul.appendChild(el("li", "", c)));
        warn.appendChild(ul);
        body.appendChild(warn);

        body.appendChild(
          el(
            "p",
            "small mb-2",
            `Added: ${diff.added_count} · Updated: ${diff.updated_count} · Disappearing: ${diff.disappearing_count} · Conflicts: ${diff.conflict_count} · Blank Incoming: ${diff.missing_value_count}`
          )
        );
        if (diff.disappearing && diff.disappearing.length) {
          body.appendChild(el("div", "fw-semibold small mb-1 text-danger", "Assets absent from new workbook:"));
          const list = el("ul", "small mb-3");
          diff.disappearing.forEach((d) => list.appendChild(el("li", "", `${d.asset_id} — ${d.asset_name}`)));
          body.appendChild(list);
        }
        if (diff.conflicts && diff.conflicts.length) {
          body.appendChild(el("div", "fw-semibold small mb-1 text-warning-emphasis", "Field conflicts:"));
          const list = el("ul", "small mb-0");
          diff.conflicts.slice(0, 30).forEach((c) => list.appendChild(el("li", "", `${c.asset_id}.${c.field}: "${c.existing_value}" → "${c.incoming_value}" (${c.reason})`)));
          body.appendChild(list);
        }
        replaceModal.show();
      } catch (err) {
        showAlert(err.message, "danger");
      }
    });
  }

  const btnConfirmReplace = document.getElementById("btnConfirmReplace");
  if (btnConfirmReplace) {
    btnConfirmReplace.addEventListener("click", async () => {
      if (!selectedPreviewWorkbook) return;
      try {
        const res = await ApiClient.post(`/api/workbooks/${encodeURIComponent(selectedPreviewWorkbook.id)}/replace`, { confirmed: true });
        replaceModal.hide();
        document.getElementById("previewPanel").classList.add("d-none");
        showAlert(`Active workbook replaced with "${res.workbook.original_filename}".`, "success");
        await refreshStatus();
      } catch (err) {
        showAlert(err.message, "danger");
      }
    });
  }

  // Merge Preview & Confirm
  const btnPreviewMerge = document.getElementById("btnPreviewMerge");
  if (btnPreviewMerge) {
    btnPreviewMerge.addEventListener("click", async () => {
      if (!selectedPreviewWorkbook) return;
      try {
        const data = await ApiClient.get(`/api/workbooks/${encodeURIComponent(selectedPreviewWorkbook.id)}/merge/preview`);
        const body = document.getElementById("mergeModalBody");
        body.innerHTML = "";
        const diff = data.diff;
        body.appendChild(el("div", "alert alert-info small", diff.policy_note));
        body.appendChild(
          el(
            "p",
            "small mb-3",
            `New Assets: ${diff.new_record_count} · Blank-Field Fills: ${diff.changed_record_count} · Conflicts: ${diff.conflict_count} · Blank Incoming Preserved: ${diff.blank_incoming_count}`
          )
        );

        if (diff.conflicts && diff.conflicts.length) {
          body.appendChild(el("h6", "small fw-semibold", "Resolve Conflicts"));
          const tbl = el("table", "table table-sm table-bordered small mb-3");
          const tb = el("tbody");
          diff.conflicts.forEach((c) => {
            const key = `${c.asset_id}.${c.field}`;
            const tr = el("tr");
            tr.appendChild(el("td", "fw-medium", key));
            tr.appendChild(el("td", "", `Current: ${c.existing_value}`));
            tr.appendChild(el("td", "", `Incoming: ${c.incoming_value}`));
            const selTd = el("td");
            if (c.immutable) {
              selTd.appendChild(el("span", "badge text-bg-secondary", "Locked (keep current)"));
            } else {
              const sel = el("select", "form-select form-select-sm merge-conflict-select");
              sel.setAttribute("data-key", key);
              const optKeep = el("option", "", "Keep Current");
              optKeep.value = "existing";
              const optInc = el("option", "", "Use Incoming");
              optInc.value = "incoming";
              sel.appendChild(optKeep);
              sel.appendChild(optInc);
              selTd.appendChild(sel);
            }
            tr.appendChild(selTd);
            tb.appendChild(tr);
          });
          tbl.appendChild(tb);
          body.appendChild(tbl);
        }

        if (diff.blank_incoming && diff.blank_incoming.length) {
          body.appendChild(el("h6", "small fw-semibold", "Blank Incoming Cells (Kept by Default)"));
          diff.blank_incoming.slice(0, 30).forEach((b) => {
            const key = `${b.asset_id}.${b.field}`;
            const wrap = el("div", "form-check small");
            const cb = document.createElement("input");
            cb.type = "checkbox";
            cb.className = "form-check-input merge-clear-check";
            cb.setAttribute("data-key", key);
            cb.id = `clear_${key}`;
            const lbl = el("label", "form-check-label", `Approve clearing ${key} (currently "${b.existing_value}")`);
            lbl.setAttribute("for", cb.id);
            wrap.appendChild(cb);
            wrap.appendChild(lbl);
            body.appendChild(wrap);
          });
        }
        mergeModal.show();
      } catch (err) {
        showAlert(err.message, "danger");
      }
    });
  }

  const btnConfirmMerge = document.getElementById("btnConfirmMerge");
  if (btnConfirmMerge) {
    btnConfirmMerge.addEventListener("click", async () => {
      if (!selectedPreviewWorkbook) return;
      const acceptConflicts = {};
      document.querySelectorAll(".merge-conflict-select").forEach((sel) => {
        acceptConflicts[sel.getAttribute("data-key")] = sel.value;
      });
      const clearFields = [];
      document.querySelectorAll(".merge-clear-check:checked").forEach((cb) => {
        clearFields.push(cb.getAttribute("data-key"));
      });
      try {
        await ApiClient.post(`/api/workbooks/${encodeURIComponent(selectedPreviewWorkbook.id)}/merge`, {
          confirmed: true,
          accept_conflicts: acceptConflicts,
          clear_fields: clearFields,
        });
        mergeModal.hide();
        document.getElementById("previewPanel").classList.add("d-none");
        showAlert("Confirmed merge applied. Pending updates and renewal events remain unapproved until reviewed.", "success");
        await refreshStatus();
      } catch (err) {
        showAlert(err.message, "danger");
      }
    });
  }

  // Cancel staged upload
  const btnCancelUpload = document.getElementById("btnCancelUpload");
  if (btnCancelUpload) {
    btnCancelUpload.addEventListener("click", async () => {
      if (!selectedPreviewWorkbook) return;
      try {
        await ApiClient.post(`/api/workbooks/${encodeURIComponent(selectedPreviewWorkbook.id)}/cancel`, {});
        document.getElementById("previewPanel").classList.add("d-none");
        showAlert("Staged workbook import cancelled.", "info");
        await refreshStatus();
      } catch (err) {
        showAlert(err.message, "danger");
      }
    });
  }

  // Delete active workbook modal
  const btnDeleteActive = document.getElementById("btnDeleteActive");
  if (btnDeleteActive) {
    btnDeleteActive.addEventListener("click", () => {
      if (!currentState.active_workbook) return;
      document.getElementById("deleteTargetName").textContent = currentState.active_workbook.original_filename;
      deleteModal.show();
    });
  }

  const btnConfirmDelete = document.getElementById("btnConfirmDelete");
  if (btnConfirmDelete) {
    btnConfirmDelete.addEventListener("click", async () => {
      try {
        const res = await ApiClient.del("/api/workbooks/active", { confirmed: true });
        deleteModal.hide();
        document.getElementById("previewPanel").classList.add("d-none");
        showAlert(res.message, "warning");
        await refreshStatus();
      } catch (err) {
        showAlert(err.message, "danger");
      }
    });
  }

  // Manual purge trigger
  const btnPurge = document.getElementById("btnPurgeExpired");
  if (btnPurge) {
    btnPurge.addEventListener("click", async () => {
      try {
        const res = await ApiClient.post("/api/retention/purge", {});
        showAlert(`Retention purge completed. Removed ${res.purged.workbooks_purged} expired workbook(s) and ${res.purged.files_removed} expired file(s).`, "info");
        await refreshStatus();
      } catch (err) {
        showAlert(err.message, "danger");
      }
    });
  }

  // Dynamic Custom Fields Management (Prompt 12.4)
  const cfModalEl = document.getElementById("customFieldModal");
  const cfModal = cfModalEl ? new bootstrap.Modal(cfModalEl) : null;
  let customFieldsList = [];

  function toggleCfConditionalFields() {
    const dtSel = document.getElementById("cfDataType");
    const optsGrp = document.getElementById("cfSelectOptionsGroup");
    const monChk = document.getElementById("cfMonitoringEnabled");
    const monFields = document.getElementById("cfMonitoringFields");
    if (optsGrp && dtSel) optsGrp.classList.toggle("d-none", dtSel.value !== "select");
    if (monFields && monChk) monFields.classList.toggle("d-none", !monChk.checked);
  }

  function openCustomFieldModal(def) {
    const title = document.getElementById("customFieldModalTitle");
    const errBox = document.getElementById("cfModalError");
    if (errBox) {
      errBox.textContent = "";
      errBox.classList.add("d-none");
    }
    if (title) title.textContent = def ? `Configure Field: ${def.display_name}` : "New Custom Field Definition";
    document.getElementById("cfFieldId").value = def ? String(def.id) : "";
    document.getElementById("cfDisplayName").value = def ? (def.display_name || "") : "";
    document.getElementById("cfRawHeader").value = def ? (def.raw_header_name || "") : "";
    document.getElementById("cfDataType").value = def ? (def.data_type || "text") : "text";
    document.getElementById("cfStatus").value = def ? (def.status || "DETECTED") : "APPROVED";
    document.getElementById("cfDescription").value = def ? (def.description || "") : "";
    document.getElementById("cfSelectOptions").value = def && Array.isArray(def.select_options) ? def.select_options.join(", ") : "";
    document.getElementById("cfMonitoringEnabled").checked = Boolean(def && def.monitoring_enabled);
    document.getElementById("cfMonitoringPurpose").value = def ? (def.monitoring_purpose || "") : "";
    document.getElementById("cfVerificationMethod").value = def ? (def.verification_method || "") : "";
    document.getElementById("cfNotificationRules").value = def ? (def.notification_rules || "") : "";
    toggleCfConditionalFields();
    if (cfModal) cfModal.show();
  }

  function renderCustomFields(items) {
    const tbody = document.getElementById("customFieldsBody");
    if (!tbody) return;
    tbody.innerHTML = "";
    if (!items || !items.length) {
      const tr = el("tr");
      const td = el("td", "text-center text-muted py-3", "No custom or unmapped workbook columns detected.");
      td.colSpan = 6;
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }
    items.forEach((f) => {
      const tr = el("tr");
      tr.appendChild(el("td", "fw-medium", f.display_name));
      tr.appendChild(el("td", "ri-mono extra-small text-muted", f.raw_header_name || f.field_key));
      tr.appendChild(el("td", "ri-mono extra-small", f.data_type));
      const stTd = el("td");
      const cls = f.status === "APPROVED" ? "text-bg-success" : f.status === "ARCHIVED" ? "text-bg-secondary" : "text-bg-warning";
      stTd.appendChild(el("span", `badge ${cls}`, f.status));
      tr.appendChild(stTd);
      tr.appendChild(el("td", "extra-small", f.monitoring_enabled ? "Opted in" : "Off"));
      const actTd = el("td", "text-end");
      if (canManage) {
        const btn = el("button", "btn btn-link btn-sm p-0", "Configure");
        btn.type = "button";
        btn.addEventListener("click", () => openCustomFieldModal(f));
        actTd.appendChild(btn);
      } else {
        actTd.appendChild(el("span", "text-muted extra-small", "View only"));
      }
      tr.appendChild(actTd);
      tbody.appendChild(tr);
    });
  }

  async function loadCustomFields() {
    const tbody = document.getElementById("customFieldsBody");
    if (!tbody) return;
    try {
      const data = await ApiClient.get("/api/custom-fields");
      customFieldsList = data.items || [];
      renderCustomFields(customFieldsList);
    } catch (err) {
      tbody.innerHTML = "";
      const tr = el("tr");
      const td = el("td", "text-center text-muted py-3", err.message || "Unable to load custom fields.");
      td.colSpan = 6;
      tr.appendChild(td);
      tbody.appendChild(tr);
    }
  }

  const cfDataTypeSel = document.getElementById("cfDataType");
  if (cfDataTypeSel) cfDataTypeSel.addEventListener("change", toggleCfConditionalFields);
  const cfMonChk = document.getElementById("cfMonitoringEnabled");
  if (cfMonChk) cfMonChk.addEventListener("change", toggleCfConditionalFields);
  const btnAddCf = document.getElementById("btnAddCustomField");
  if (btnAddCf) btnAddCf.addEventListener("click", () => openCustomFieldModal(null));
  const btnRefCf = document.getElementById("btnRefreshCustomFields");
  if (btnRefCf) btnRefCf.addEventListener("click", loadCustomFields);

  const cfForm = document.getElementById("customFieldForm");
  if (cfForm) {
    cfForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = document.getElementById("cfModalError");
      if (errBox) {
        errBox.textContent = "";
        errBox.classList.add("d-none");
      }
      const fieldId = (document.getElementById("cfFieldId").value || "").trim();
      const rawOpts = (document.getElementById("cfSelectOptions").value || "").trim();
      const payload = {
        display_name: (document.getElementById("cfDisplayName").value || "").trim(),
        raw_header_name: (document.getElementById("cfRawHeader").value || "").trim(),
        data_type: document.getElementById("cfDataType").value,
        status: document.getElementById("cfStatus").value,
        description: (document.getElementById("cfDescription").value || "").trim(),
        select_options: rawOpts ? rawOpts.split(",").map((s) => s.trim()).filter(Boolean) : [],
        monitoring_enabled: Boolean(document.getElementById("cfMonitoringEnabled").checked),
        monitoring_purpose: (document.getElementById("cfMonitoringPurpose").value || "").trim(),
        verification_method: (document.getElementById("cfVerificationMethod").value || "").trim(),
        notification_rules: (document.getElementById("cfNotificationRules").value || "").trim(),
      };
      try {
        if (fieldId) {
          await ApiClient.patch(`/api/custom-fields/${encodeURIComponent(fieldId)}`, payload);
        } else {
          await ApiClient.post("/api/custom-fields", payload);
        }
        if (cfModal) cfModal.hide();
        showAlert(`Custom field "${payload.display_name}" saved.`, "success");
        await loadCustomFields();
      } catch (err) {
        if (errBox) {
          errBox.textContent = err.message || "Failed to save custom field.";
          errBox.classList.remove("d-none");
        }
      }
    });
  }

  loadCustomFields();
})();
