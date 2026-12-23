/**
 * SSL Monitoring module — displays verified SSL metadata, restricted exact-hostname
 * inspection results, daily scheduler status, monitoring run history, and manual controls.
 */
(function () {
  const inFlightAssets = new Set();
  let orgFacetLoaded = false;
  let runInFlight = false;

  function outcomeBadge(outcome) {
    const code = String(outcome || "NOT_INSPECTED").toUpperCase();
    let cls = "bg-secondary-subtle text-secondary border border-secondary-subtle";
    if (code === "VALID") {
      cls = "bg-success-subtle text-success-emphasis border border-success-subtle";
    } else if (code === "EXPIRING") {
      cls = "bg-warning-subtle text-warning-emphasis border border-warning-subtle";
    } else if (
      code === "EXPIRED" ||
      code === "HOSTNAME_MISMATCH" ||
      code === "UNTRUSTED_CERT" ||
      code === "INVALID_CERT" ||
      code === "BLOCKED_NETWORK"
    ) {
      cls = "bg-danger-subtle text-danger-emphasis border border-danger-subtle";
    } else if (code === "TLS_ERROR" || code === "DNS_ERROR") {
      cls = "bg-warning-subtle text-warning-emphasis border border-warning-subtle";
    }
    return RiUI.el("span", `badge ${cls} extra-small`, code);
  }

  function runStatusBadge(status) {
    const code = String(status || "UNKNOWN").toUpperCase();
    let cls = "bg-secondary-subtle text-secondary border border-secondary-subtle";
    if (code === "COMPLETED") {
      cls = "bg-success-subtle text-success-emphasis border border-success-subtle";
    } else if (code === "PARTIAL") {
      cls = "bg-warning-subtle text-warning-emphasis border border-warning-subtle";
    } else if (code === "FAILED") {
      cls = "bg-danger-subtle text-danger-emphasis border border-danger-subtle";
    } else if (code === "RUNNING") {
      cls = "bg-primary-subtle text-primary-emphasis border border-primary-subtle";
    }
    return RiUI.el("span", `badge ${cls} extra-small`, code);
  }

  function schedulerBadgeClass(state) {
    const st = String(state || "NOT_CONFIGURED").toUpperCase();
    if (st === "RUNNING") return "bg-success-subtle text-success-emphasis border border-success-subtle";
    if (st === "FAILED") return "bg-danger-subtle text-danger-emphasis border border-danger-subtle";
    return "bg-secondary-subtle text-secondary border border-secondary-subtle";
  }

  function renderSchedulerPanel(scheduler, canRun) {
    const snap = scheduler || {};
    const badge = document.getElementById("sslSchedulerBadge");
    const state = String(snap.worker_state || "NOT_CONFIGURED").toUpperCase();
    const displayStatus = snap.display_status || state;
    if (badge) {
      badge.className = `badge ${schedulerBadgeClass(state)} py-2 px-3`;
      badge.innerHTML = "";
      badge.appendChild(RiUI.el("i", state === "RUNNING" ? "bi bi-play-circle me-1" : "bi bi-clock me-1"));
      badge.appendChild(document.createTextNode(`Daily Scheduler: ${displayStatus}`));
    }

    const timeEl = document.getElementById("schedTimeDisplay");
    if (timeEl) {
      const t = snap.configured_time_ist || "09:00";
      const tz = snap.configured_timezone || "Asia/Kolkata";
      timeEl.textContent = snap.configured_label || `${t} ${tz}`;
    }

    const workerEl = document.getElementById("schedWorkerState");
    if (workerEl) {
      workerEl.textContent = snap.display_status || state;
    }

    const outcomeEl = document.getElementById("schedLastOutcome");
    if (outcomeEl) {
      outcomeEl.textContent = `Last run: ${snap.last_run_status || "NONE"}`;
    }

    const lastAtEl = document.getElementById("schedLastRunAt");
    if (lastAtEl) {
      lastAtEl.textContent = snap.last_run_display || "Not recorded";
    }

    const lastIdEl = document.getElementById("schedLastRunId");
    if (lastIdEl) {
      lastIdEl.textContent = snap.last_run_id || "";
    }

    const nextAtEl = document.getElementById("schedNextRunAt");
    if (nextAtEl) {
      nextAtEl.textContent = snap.next_scheduled_run_display || "Not configured";
    }

    const countsEl = document.getElementById("schedRunCounts");
    if (countsEl) {
      const latest = snap.latest_run;
      const sum = latest && latest.summary ? latest.summary : null;
      if (sum) {
        countsEl.textContent =
          `${sum.eligible_domains || 0} domains · ${sum.ssl_inspected_success || 0} SSL OK · ` +
          `${sum.ssl_inspected_failed || 0} failed · ${sum.ssl_blocked || 0} blocked · ` +
          `${sum.pending_cert_changes || 0} queued · ${sum.reminders_prepared || 0} reminders`;
      } else {
        countsEl.textContent = "No monitoring runs recorded yet.";
      }
    }

    const runBtn = document.getElementById("btnRunMonitoring");
    if (runBtn) {
      if (canRun) {
        runBtn.classList.remove("d-none");
      } else {
        runBtn.classList.add("d-none");
      }
    }
  }

  function renderMonitoringRuns(runs) {
    const tbody = document.getElementById("sslRunsBody");
    const empty = document.getElementById("sslRunsEmpty");
    if (!tbody || !empty) return;
    tbody.innerHTML = "";
    if (!runs || runs.length === 0) {
      empty.classList.remove("d-none");
      return;
    }
    empty.classList.add("d-none");
    runs.forEach((run) => {
      const sum = run.summary || {};
      const tr = document.createElement("tr");
      tr.appendChild(RiUI.el("td", "ri-mono extra-small", RiUI.notRecorded(run.run_id)));

      const tdTrig = document.createElement("td");
      const isSched = String(run.trigger_source || "").toUpperCase() === "SCHEDULED";
      tdTrig.appendChild(
        RiUI.el(
          "span",
          `badge ${isSched ? "bg-info-subtle text-info-emphasis border border-info-subtle" : "bg-light text-dark border"} extra-small`,
          run.trigger_source || "MANUAL"
        )
      );
      tr.appendChild(tdTrig);

      tr.appendChild(RiUI.el("td", "extra-small text-muted", RiUI.notRecorded(run.started_at_display)));

      const tdOut = document.createElement("td");
      tdOut.appendChild(runStatusBadge(run.status));
      tr.appendChild(tdOut);

      tr.appendChild(
        RiUI.el(
          "td",
          "extra-small",
          `${sum.eligible_domains || 0} dom (${sum.skipped_subdomains || 0} sub skip) · ${sum.eligible_ssl_hostnames || 0} SSL`
        )
      );
      tr.appendChild(
        RiUI.el(
          "td",
          "extra-small",
          `${sum.ssl_inspected_failed || 0} failed · ${sum.ssl_blocked || 0} blocked`
        )
      );
      tr.appendChild(
        RiUI.el(
          "td",
          "extra-small",
          `${sum.pending_cert_changes || 0} queued · ${sum.reminders_prepared || 0} rem`
        )
      );
      tbody.appendChild(tr);
    });
  }

  async function runMonitoringNow() {
    if (runInFlight) return;
    const btn = document.getElementById("btnRunMonitoring");
    runInFlight = true;
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = "";
      const spinner = RiUI.el("span", "spinner-border spinner-border-sm me-1");
      spinner.setAttribute("role", "status");
      spinner.setAttribute("aria-hidden", "true");
      btn.appendChild(spinner);
      btn.appendChild(document.createTextNode("Running…"));
    }
    try {
      const res = await ApiClient.post("/api/monitoring/run", {});
      const runInfo = res.run || {};
      const sum = res.summary || runInfo.summary || {};
      if (res.skipped) {
        showLocalAlert(`Monitoring run skipped (${res.reason || "ALREADY_ACTIVE"}).`, "info");
      } else {
        showLocalAlert(
          `Monitoring run ${runInfo.run_id || ""} (${runInfo.status || "COMPLETED"}): ` +
          `${sum.eligible_domains || 0} domains, ${sum.eligible_ssl_hostnames || 0} SSL checked, ` +
          `${sum.ssl_inspected_failed || 0} failed, ${sum.ssl_blocked || 0} blocked, ` +
          `${sum.pending_cert_changes || 0} cert change(s) queued, ${sum.reminders_prepared || 0} reminder(s) prepared.`,
          runInfo.status === "PARTIAL" ? "warning" : "success"
        );
      }
      await loadSsl();
    } catch (err) {
      if (err.status === 423) {
        RiUI.renderNoActiveWorkbook(document.getElementById("sslContentHost"), err.message);
      } else {
        showLocalAlert(err.message || "Failed to execute monitoring run.", "danger");
      }
    } finally {
      runInFlight = false;
      if (btn && btn.isConnected) {
        btn.disabled = false;
        btn.innerHTML = "";
        btn.appendChild(RiUI.el("i", "bi bi-play-circle me-1"));
        btn.appendChild(document.createTextNode("Run Monitoring Now"));
      }
    }
  }

  function showLocalAlert(message, type) {
    const host = document.getElementById("sslActionAlertHost");
    if (!host) {
      RiUI.showGlobalAlert(message, type);
      return;
    }
    host.innerHTML = "";
    const box = RiUI.el("div", `alert alert-${type} alert-dismissible fade show py-2 px-3 small mb-0`);
    box.setAttribute("role", "alert");
    box.appendChild(document.createTextNode(message));
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-close btn-sm";
    btn.setAttribute("data-bs-dismiss", "alert");
    btn.setAttribute("aria-label", "Close");
    box.appendChild(btn);
    host.appendChild(box);
  }

  function renderStatusStrip(counts) {
    const strip = document.getElementById("sslStatusStrip");
    if (!strip) return;
    strip.innerHTML = "";
    ["Active", "Renewal Upcoming", "Renewal Progress", "Expired", "Unknown"].forEach((k) => {
      const col = RiUI.el("div", "col-6 col-md");
      const box = RiUI.el("div", "ri-kpi py-2 px-3");
      box.appendChild(RiUI.el("div", "ri-kpi-label", k));
      box.appendChild(RiUI.el("div", "fw-bold fs-5 mt-1", String((counts && counts[k]) || 0)));
      col.appendChild(box);
      strip.appendChild(col);
    });
  }

  function populateOrgFacet(orgs) {
    const select = document.getElementById("sslOrgFilter");
    if (!select || orgFacetLoaded) return;
    const currentVal = select.value;
    while (select.options.length > 1) select.remove(1);
    (orgs || []).forEach((org) => {
      const opt = document.createElement("option");
      opt.value = org;
      opt.textContent = org;
      select.appendChild(opt);
    });
    select.value = currentVal;
    orgFacetLoaded = true;
  }

  async function runInspection(assetCode, btnEl) {
    if (!assetCode || inFlightAssets.has(assetCode)) return;
    inFlightAssets.add(assetCode);
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.innerHTML = "";
      const spinner = RiUI.el("span", "spinner-border spinner-border-sm me-1");
      spinner.setAttribute("role", "status");
      spinner.setAttribute("aria-hidden", "true");
      btnEl.appendChild(spinner);
      btnEl.appendChild(document.createTextNode("Checking…"));
    }

    try {
      const res = await ApiClient.post(`/api/ssl/${encodeURIComponent(assetCode)}/inspect`, {});
      const status = res.check_status || "UNKNOWN";
      if (res.pending_review_queued) {
        showLocalAlert(
          `${assetCode} (${res.hostname}): ${status}. Observed certificate change queued for human review (${res.pending_update_code || "Pending"}). Verified SSL expiry date was not changed.`,
          "info"
        );
      } else if (status === "VALID" || status === "EXPIRING") {
        showLocalAlert(
          `${assetCode} (${res.hostname}): ${status} — certificate verified (observed expiry ${res.observed_expiry_date || "Not recorded"}).`,
          status === "VALID" ? "success" : "warning"
        );
      } else {
        showLocalAlert(
          `${assetCode} (${res.hostname}): ${status}. ${res.error_message || "Verified SSL expiry date preserved."}`,
          status === "BLOCKED_NETWORK" || status === "HOSTNAME_MISMATCH" || status === "UNTRUSTED_CERT" || status === "EXPIRED"
            ? "danger"
            : "warning"
        );
      }
      await loadSsl();
    } catch (err) {
      if (err.status === 423) {
        RiUI.renderNoActiveWorkbook(document.getElementById("sslContentHost"), err.message);
      } else {
        showLocalAlert(err.message || `Failed to inspect ${assetCode}.`, "danger");
      }
    } finally {
      inFlightAssets.delete(assetCode);
      if (btnEl && btnEl.isConnected) {
        btnEl.disabled = false;
        btnEl.textContent = "Inspect";
      }
    }
  }

  async function loadSsl() {
    const host = document.getElementById("sslContentHost");
    const tbody = document.getElementById("sslTableBody");
    const empty = document.getElementById("sslEmpty");
    const logsBody = document.getElementById("sslLogsBody");
    const logsEmpty = document.getElementById("sslLogsEmpty");

    const params = new URLSearchParams();
    const q = ((document.getElementById("sslSearch") || {}).value || "").trim();
    const org = (document.getElementById("sslOrgFilter") || {}).value || "";
    const st = (document.getElementById("sslStatusFilter") || {}).value || "";
    const insp = (document.getElementById("sslInspectionFilter") || {}).value || "";
    const expiring = Boolean((document.getElementById("sslExpiringOnly") || {}).checked);
    const failed = Boolean((document.getElementById("sslFailedOnly") || {}).checked);

    if (q) params.set("q", q);
    if (org) params.set("organisation", org);
    if (st) params.set("status", st);
    if (insp) params.set("inspection_result", insp);
    if (expiring) params.set("expiring", "1");
    if (failed) params.set("failed", "1");

    try {
      const data = await ApiClient.get(`/api/ssl?${params.toString()}`);
      renderSchedulerPanel(data.scheduler || {}, Boolean(data.can_run_monitoring));
      renderMonitoringRuns(data.monitoring_runs || []);
      renderStatusStrip(data.counts || {});
      populateOrgFacet(data.facets && data.facets.organisations);
      const items = data.items || [];
      const canInspect = Boolean(data.can_inspect);
      document.getElementById("sslTotalBadge").textContent = `${items.length} certificate${items.length === 1 ? "" : "s"}`;

      tbody.innerHTML = "";
      if (items.length === 0) {
        empty.classList.remove("d-none");
      } else {
        empty.classList.add("d-none");
        items.forEach((s) => {
          const tr = document.createElement("tr");
          tr.appendChild(RiUI.el("td", "ri-mono small", s.asset_id));

          const tdHost = document.createElement("td");
          tdHost.appendChild(RiUI.el("div", "fw-medium small", RiUI.notRecorded(s.ssl_hostname || s.domain_or_subdomain)));
          tdHost.appendChild(RiUI.el("div", "extra-small text-muted", RiUI.notRecorded(s.organisation)));
          tr.appendChild(tdHost);

          const tdProv = document.createElement("td");
          tdProv.appendChild(RiUI.el("div", "small", RiUI.notRecorded(s.ssl_provider)));
          const issuerVal = s.observed_issuer || s.ssl_issuer;
          tdProv.appendChild(RiUI.el("div", "extra-small text-muted", `Issuer: ${RiUI.notRecorded(issuerVal)}`));
          if (s.observed_subject || s.ssl_subject) {
            tdProv.appendChild(RiUI.el("div", "extra-small text-muted text-truncate", `Subject: ${s.observed_subject || s.ssl_subject}`));
          }
          tr.appendChild(tdProv);

          const tdExp = document.createElement("td");
          tdExp.appendChild(RiUI.el("div", "ri-mono small", RiUI.notRecorded(s.ssl_expiry_date)));
          if (s.ssl_issue_date) {
            tdExp.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", `Issued: ${s.ssl_issue_date}`));
          }
          tr.appendChild(tdExp);

          const daysTxt =
            s.days_remaining === null || s.days_remaining === undefined
              ? "Not recorded"
              : s.days_remaining < 0
                ? `${Math.abs(s.days_remaining)}d overdue`
                : `${s.days_remaining}d`;
          tr.appendChild(
            RiUI.el(
              "td",
              s.days_remaining !== null && s.days_remaining < 0 ? "text-danger fw-semibold small" : "small",
              daysTxt
            )
          );

          const tdSt = document.createElement("td");
          tdSt.appendChild(RiUI.statusBadge(s.status));
          if (s.status === "Renewal Progress" && s.urgency_warning) {
            tdSt.appendChild(RiUI.el("div", "ri-urgency-flag mt-1", "Urgent expiry"));
          }
          if (s.observed_change_pending) {
            tdSt.appendChild(
              RiUI.el("div", "badge bg-info-subtle text-info-emphasis border border-info-subtle extra-small mt-1 d-inline-block", "Review queued")
            );
          }
          tr.appendChild(tdSt);

          const tdInsp = document.createElement("td");
          tdInsp.appendChild(outcomeBadge(s.last_inspection_result || s.ssl_check_status || "NOT_INSPECTED"));
          if (s.hostname_coverage_status && s.hostname_coverage_status !== "UNKNOWN") {
            tdInsp.appendChild(RiUI.el("div", "extra-small text-muted mt-1", `Host: ${s.hostname_coverage_status}`));
          }
          if (s.last_ssl_check && s.last_ssl_check !== "Not recorded") {
            tdInsp.appendChild(RiUI.el("div", "extra-small text-muted", s.last_ssl_check));
          }
          tr.appendChild(tdInsp);

          const tdAct = document.createElement("td");
          tdAct.className = "text-end";
          if (canInspect) {
            const btn = RiUI.el("button", "btn btn-outline-primary btn-sm", "Inspect");
            btn.type = "button";
            if (inFlightAssets.has(s.asset_id)) {
              btn.disabled = true;
              btn.textContent = "Checking…";
            }
            btn.addEventListener("click", () => runInspection(s.asset_id, btn));
            tdAct.appendChild(btn);
          } else {
            tdAct.appendChild(RiUI.el("span", "extra-small text-muted", "Read-only"));
          }
          tr.appendChild(tdAct);

          tbody.appendChild(tr);
        });
      }

      logsBody.innerHTML = "";
      if (!data.monitoring_logs || data.monitoring_logs.length === 0) {
        logsEmpty.classList.remove("d-none");
      } else {
        logsEmpty.classList.add("d-none");
        data.monitoring_logs.forEach((log) => {
          const tr = document.createElement("tr");
          tr.appendChild(RiUI.el("td", "extra-small text-muted", RiUI.notRecorded(log.check_timestamp)));

          const tdMeta = document.createElement("td");
          const mType = String(log.monitoring_type || "SSL_INSPECTION").toUpperCase();
          tdMeta.appendChild(
            RiUI.el(
              "div",
              `badge ${mType === "DOMAIN_CALCULATION" ? "bg-primary-subtle text-primary-emphasis border border-primary-subtle" : "bg-light text-dark border"} extra-small`,
              mType === "DOMAIN_CALCULATION" ? "DOMAIN" : "SSL"
            )
          );
          tdMeta.appendChild(
            RiUI.el("div", "extra-small text-muted mt-1", String(log.trigger_source || "MANUAL").toUpperCase())
          );
          tr.appendChild(tdMeta);

          const tdTarget = document.createElement("td");
          if (log.asset_code) {
            tdTarget.appendChild(RiUI.el("div", "ri-mono extra-small text-muted", log.asset_code));
          }
          tdTarget.appendChild(RiUI.el("div", "fw-medium small", RiUI.notRecorded(log.hostname)));
          tr.appendChild(tdTarget);

          const tdOutcome = document.createElement("td");
          tdOutcome.appendChild(outcomeBadge(log.check_status));
          tr.appendChild(tdOutcome);

          const tdVer = document.createElement("td");
          tdVer.appendChild(RiUI.el("div", "extra-small", RiUI.notRecorded(log.verification_result)));
          if (log.hostname_coverage_status) {
            tdVer.appendChild(RiUI.el("div", "extra-small text-muted", `Host: ${log.hostname_coverage_status}`));
          }
          tr.appendChild(tdVer);

          tr.appendChild(RiUI.el("td", "ri-mono small", RiUI.notRecorded(log.certificate_expiry_date)));

          const detailParts = [];
          if (log.error_message) detailParts.push(log.error_message);
          if (log.observed_change_detected) detailParts.push("Observed change queued for human review.");
          if (!detailParts.length && log.certificate_issuer) detailParts.push(`Issuer: ${log.certificate_issuer}`);
          tr.appendChild(RiUI.el("td", "extra-small text-muted", detailParts.join(" · ") || "—"));

          logsBody.appendChild(tr);
        });
      }
    } catch (err) {
      if (err.status === 423) {
        RiUI.renderNoActiveWorkbook(host, err.message);
      } else {
        RiUI.showGlobalAlert(err.message || "Failed to load SSL monitoring data.", "danger");
      }
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const form = document.getElementById("sslFilterForm");
    if (form) {
      form.addEventListener("submit", (e) => {
        e.preventDefault();
        loadSsl();
      });
    }
    ["sslOrgFilter", "sslStatusFilter", "sslInspectionFilter", "sslExpiringOnly", "sslFailedOnly"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.addEventListener("change", loadSsl);
    });
    const runBtn = document.getElementById("btnRunMonitoring");
    if (runBtn) runBtn.addEventListener("click", runMonitoringNow);
    loadSsl();
  });
})();
