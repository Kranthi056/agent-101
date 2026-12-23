/**
 * TEMPORARY PREVIEW-ONLY API ADAPTER & LINK ROUTER (DEMO / MOCK DATA)
 * Activates ONLY when window.RI_PREVIEW_CONFIG.mockMode === true.
 * Production Flask templates never load this file and never fall back to mock data.
 */
(function (global) {
  "use strict";

  if (!global.RI_PREVIEW_CONFIG || global.RI_PREVIEW_CONFIG.mockMode !== true) {
    return;
  }

  const M = global.RI_MOCK_DATA;
  let store = M.createInitialStore();

  const ROUTE_MAP = {
    "/": "/index.html",
    "/overview": "/overview.html",
    "/assets": "/assets.html",
    "/workbooks": "/workbooks.html",
    "/pending": "/pending.html",
    "/renewals": "/renewals.html",
    "/ssl": "/ssl.html",
    "/domains": "/domains.html",
    "/chat": "/chat.html",
    "/contacts": "/contacts.html",
    "/notifications": "/notifications.html",
    "/audit": "/audit.html",
    "/settings": "/settings.html",
  };

  function clone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function httpError(status, message, data) {
    const err = new Error(message);
    err.status = status;
    err.data = data || { error: message };
    return err;
  }

  function requireActiveWorkbook() {
    if (!store.hasActiveWorkbook || !store.activeWorkbook) {
      throw httpError(
        423,
        "No active sheet is available. Please upload the current workbook to continue."
      );
    }
  }

  function retainedCounts() {
    return {
      users: 2,
      assets: store.hasActiveWorkbook ? store.assets.length : 0,
      pending_updates: store.hasActiveWorkbook ? store.pending.length : 0,
      renewal_events: store.hasActiveWorkbook ? store.renewals.length : 0,
      contacts: store.contacts.length,
      conversations: store.conversations.length,
      conversation_threads: (store.conversationThreads || []).length,
      message_attachments: 0,
      notifications: store.notifications.length,
      email_deliveries: (store.emailDeliveries || []).length,
      gmail_oauth_states: 0,
      push_subscriptions: (store.pushSubscriptions || []).length,
      push_deliveries: (store.pushDeliveries || []).length,
      monitoring_logs: store.monitoringLogs.length,
      monitoring_runs: (store.monitoringRuns || []).length,
      scheduler_leases: store.schedulerState ? 1 : 0,
      audit_records: store.auditEvents.length,
    };
  }

  const REMINDER_EXACT_STAGES = { 15: "15D", 10: "10D", 5: "5D", 2: "2D", 0: "0D_EXPIRY" };

  function _calculateReminderStage(daysRemaining, refDateIso) {
    if (daysRemaining === null || daysRemaining === undefined || typeof daysRemaining === "boolean") {
      return null;
    }
    const d = Math.trunc(Number(daysRemaining));
    if (!Number.isFinite(d)) return null;
    if (Object.prototype.hasOwnProperty.call(REMINDER_EXACT_STAGES, d)) {
      return REMINDER_EXACT_STAGES[d];
    }
    if (d < 0) return `OVERDUE_DAILY:${refDateIso}`;
    return null;
  }

  function _mockSchedulerSnapshot() {
    const base = clone(store.schedulerState || {
      scheduler_enabled: true,
      is_mock: true,
      worker_state: "STOPPED",
      last_run_status: "NONE",
      display_status: "Stopped (DEMO / MOCK — No real background worker)",
      configured_time_ist: "09:00",
      configured_timezone: "Asia/Kolkata",
      last_run_id: null,
      last_run_display: null,
      next_scheduled_run_display: M.istDisplayOffset(1, 9, 0),
    });
    base.latest_run = (store.monitoringRuns && store.monitoringRuns.length > 0)
      ? clone(store.monitoringRuns[0])
      : null;
    return base;
  }

  function _mockSchedulerBadgeText(snap) {
    const st = String((snap && snap.worker_state) || "STOPPED").toUpperCase();
    const last = String((snap && snap.last_run_status) || "NONE").toUpperCase();
    if (st === "RUNNING") return "Running (DEMO / MOCK)";
    if (st === "FAILED") return "Failed (DEMO / MOCK)";
    if (last === "LAST_RUN_SUCCESS") return "Stopped (last run succeeded · DEMO)";
    if (last === "LAST_RUN_FAILED") return "Stopped (last run failed · DEMO)";
    return "Stopped (DEMO / MOCK)";
  }

  function _mockEmailDeliveryCounts() {
    const counts = {
      PENDING: 0,
      PROCESSING: 0,
      SENT: 0,
      RETRY: 0,
      FAILED: 0,
      CANCELLED: 0,
      BLOCKED: 0,
    };
    (store.emailDeliveries || []).forEach((d) => {
      const st = String(d.delivery_status || "").toUpperCase();
      if (Object.prototype.hasOwnProperty.call(counts, st)) counts[st] += 1;
    });
    return counts;
  }

  function _mockGmailStatusPayload() {
    return {
      is_demo: true,
      gmail: clone(store.gmailState || {}),
      worker: clone(store.emailWorkerState || {}),
      delivery_counts: _mockEmailDeliveryCounts(),
    };
  }

  function _mockPushDeliveryCounts() {
    const counts = {
      PENDING: 0,
      PROCESSING: 0,
      RETRY: 0,
      SENT: 0,
      FAILED: 0,
      EXPIRED: 0,
      BLOCKED: 0,
      CANCELLED: 0,
    };
    (store.pushDeliveries || []).forEach((d) => {
      const st = String(d.delivery_status || "").toUpperCase();
      if (Object.prototype.hasOwnProperty.call(counts, st)) counts[st] += 1;
    });
    return counts;
  }

  function _mockPushStatusPayload() {
    const ps = store.pushState || {};
    const subs = store.pushSubscriptions || [];
    const activeSubs = subs.filter((s) => s.status === "ACTIVE" && s.is_enabled);
    const computedStatus = !ps.configured
      ? "NOT_CONFIGURED"
      : activeSubs.length > 0
        ? "CONNECTED"
        : ps.mock_permission_state === "DENIED"
          ? "PERMISSION_DENIED"
          : subs.some((s) => s.status === "EXPIRED")
            ? "EXPIRED"
            : "DISABLED";
    return {
      is_demo: true,
      status: computedStatus,
      configured: Boolean(ps.configured),
      ready: false,
      https_ok: true,
      pywebpush_installed: false,
      mock_permission_state: ps.mock_permission_state || "DEFAULT",
      public_key: null,
      reason:
        ps.reason ||
        "DEMO / MOCK DATA: VAPID keys and Service Worker delivery run only on the Python Flask backend.",
      active_subscription_count: activeSubs.length,
      total_subscription_count: subs.length,
      last_success_at_display: ps.last_success_at_display || null,
      counts: _mockPushDeliveryCounts(),
    };
  }

  function _mockCancelOldCycleReminders(assetCode, renewalType, newExpiryIso) {
    if (!assetCode || !newExpiryIso) return 0;
    const kind = String(renewalType || "").toUpperCase();
    if (kind !== "DOMAIN" && kind !== "SSL") return 0;
    const newCycle = `${kind}:${newExpiryIso}`;
    const notifType = `${kind}_EXPIRY`;
    let cancelled = 0;
    store.notifications.forEach((n) => {
      if (
        n.asset_code === assetCode &&
        n.notification_type === notifType &&
        n.delivery_status === "PENDING" &&
        n.expiry_cycle !== newCycle
      ) {
        n.delivery_status = "CANCELLED";
        n.error_message = `Cancelled: verified ${kind} expiry updated to ${newExpiryIso}.`;
        n.sent_at = null;
        cancelled += 1;
      }
    });
    return cancelled;
  }

  function _mockPrepareReminder(asset, renewalType, expiryIso, daysRemaining, refDateIso) {
    if (!expiryIso) return false;
    const kind = String(renewalType || "").toUpperCase();
    if (kind !== "DOMAIN" && kind !== "SSL") return false;
    const stage = _calculateReminderStage(daysRemaining, refDateIso);
    if (!stage) return false;
    const cycle = `${kind}:${expiryIso}`;
    const dup = store.notifications.some(
      (n) =>
        n.asset_code === asset.asset_id &&
        n.expiry_cycle === cycle &&
        n.notification_stage === stage &&
        n.channel === "DASHBOARD" &&
        n.recipient === "system:dashboard"
    );
    if (dup) return false;
    store.notifications.unshift({
      asset_code: asset.asset_id,
      hostname: asset.domain_or_subdomain,
      notification_type: `${kind}_EXPIRY`,
      expiry_cycle: cycle,
      notification_stage: stage,
      channel: "DASHBOARD",
      recipient: "system:dashboard",
      delivery_status: "PENDING",
      retry_count: 0,
      sent_at: null,
      error_message: null,
      created_at_display: M.istDisplayOffset(0),
      expires_at_display: M.istDisplayOffset(10),
    });
    return true;
  }

  function handleMonitoringRunMock(body) {
    requireActiveWorkbook();
    if (body !== undefined && body !== null) {
      if (typeof body !== "object" || Array.isArray(body)) {
        throw httpError(400, "Request body must be an empty JSON object.", { code: "INVALID_BODY" });
      }
      const keys = Object.keys(body);
      if (keys.length > 0) {
        throw httpError(
          400,
          `Unexpected field(s) rejected (${keys.sort().join(", ")}). Manual monitoring runs strictly inspect authorised active Current asset hostnames only.`,
          { code: "UNEXPECTED_FIELD" }
        );
      }
    }
    const activeRun = (store.monitoringRuns || []).find((r) => r.status === "RUNNING");
    if (activeRun) {
      throw httpError(
        409,
        `Monitoring run ${activeRun.run_id} is already in progress. Please wait for it to finish.`,
        { code: "MONITORING_RUN_IN_PROGRESS" }
      );
    }
    const refDateIso = M.isoDateOffset(0);
    const nowDisp = M.istDisplayOffset(0);
    const runSeq = store.nextMonitoringRunSeq || 3;
    store.nextMonitoringRunSeq = runSeq + 1;
    const runId = `MON-DEMO-${String(runSeq).padStart(4, "0")}`;

    const summary = {
      eligible_domains: 0,
      skipped_subdomains: 0,
      eligible_ssl_hostnames: 0,
      ssl_inspected_success: 0,
      ssl_inspected_failed: 0,
      ssl_blocked: 0,
      ssl_not_inspected: 0,
      pending_cert_changes: 0,
      upcoming_domain_expiries: 0,
      upcoming_ssl_expiries: 0,
      expired_domain_count: 0,
      expired_ssl_count: 0,
      unknown_domain_count: 0,
      unknown_ssl_count: 0,
      reminders_prepared: 0,
      reference_date_ist: refDateIso,
    };

    store.assets.forEach((asset) => {
      const enriched = M.enrichAsset(asset);
      const isSub = Boolean(
        asset.parent_domain_name || String(asset.asset_type || "").toLowerCase().includes("subdomain")
      );
      if (!isSub) {
        summary.eligible_domains += 1;
        if (enriched.domain_status === "Renewal Upcoming") summary.upcoming_domain_expiries += 1;
        else if (enriched.domain_status === "Expired") summary.expired_domain_count += 1;
        else if (enriched.domain_status === "Unknown") summary.unknown_domain_count += 1;
        if (_mockPrepareReminder(asset, "DOMAIN", asset.domain_expiry_date, enriched.domain_days_remaining, refDateIso)) {
          summary.reminders_prepared += 1;
        }
        store.monitoringLogs.unshift({
          run_id: runId,
          monitoring_type: "DOMAIN_CALCULATION",
          trigger_source: "MANUAL",
          asset_code: asset.asset_id,
          hostname: asset.domain_or_subdomain,
          check_timestamp: nowDisp,
          check_status: enriched.domain_status,
          calculated_status: enriched.domain_status,
          days_remaining: enriched.domain_days_remaining,
          verification_result: "ROOT_DOMAIN",
          observed_change_detected: false,
          error_message: null,
        });
      } else {
        summary.skipped_subdomains += 1;
        store.monitoringLogs.unshift({
          run_id: runId,
          monitoring_type: "DOMAIN_CALCULATION",
          trigger_source: "MANUAL",
          asset_code: asset.asset_id,
          hostname: asset.domain_or_subdomain,
          check_timestamp: nowDisp,
          check_status: "SKIPPED_SUBDOMAIN",
          calculated_status: enriched.domain_status,
          days_remaining: enriched.domain_days_remaining,
          verification_result: "SUBDOMAIN_NOT_INDEPENDENT",
          observed_change_detected: false,
          error_message: null,
        });
      }

      if (enriched.ssl_status === "Renewal Upcoming") summary.upcoming_ssl_expiries += 1;
      else if (enriched.ssl_status === "Expired") summary.expired_ssl_count += 1;
      else if (enriched.ssl_status === "Unknown") summary.unknown_ssl_count += 1;
      if (_mockPrepareReminder(asset, "SSL", asset.ssl_expiry_date, enriched.ssl_days_remaining, refDateIso)) {
        summary.reminders_prepared += 1;
      }

      const host = asset.ssl_hostname || asset.domain_or_subdomain;
      if (host) {
        summary.eligible_ssl_hostnames += 1;
        const obs = _simulateSslOutcome(asset);
        asset.last_ssl_check = nowDisp;
        asset.ssl_check_status = obs.check_status;
        if (obs.check_status === "BLOCKED_NETWORK") summary.ssl_blocked += 1;
        else if (FAILED_SSL_OUTCOMES.has(obs.check_status)) summary.ssl_inspected_failed += 1;
        else summary.ssl_inspected_success += 1;

        let changed = false;
        if (["VALID", "EXPIRING", "EXPIRED"].includes(obs.check_status) && obs.certificate_expiry_date && obs.certificate_expiry_date !== asset.ssl_expiry_date) {
          changed = true;
          summary.pending_cert_changes += 1;
        }
        store.monitoringLogs.unshift({
          run_id: runId,
          monitoring_type: "SSL_INSPECTION",
          trigger_source: "MANUAL",
          asset_code: asset.asset_id,
          hostname: host,
          check_timestamp: nowDisp,
          check_status: obs.check_status,
          calculated_status: enriched.ssl_status,
          days_remaining: enriched.ssl_days_remaining,
          verification_result: obs.verification_result,
          hostname_coverage_status: obs.hostname_coverage_status,
          certificate_issuer: obs.certificate_issuer,
          certificate_expiry_date: obs.certificate_expiry_date,
          observed_change_detected: changed,
          error_message: obs.error_message,
        });
      } else {
        summary.ssl_not_inspected += 1;
      }
    });

    const hasIssues = summary.ssl_inspected_failed + summary.ssl_blocked > 0;
    const runRecord = {
      run_id: runId,
      schedule_slot_key: null,
      workbook_id: store.activeWorkbook.id,
      trigger_source: "MANUAL",
      scheduled_for_date_ist: null,
      status: hasIssues ? "PARTIAL" : "COMPLETED",
      started_at_utc: new Date().toISOString(),
      started_at_display: nowDisp,
      completed_at_utc: new Date().toISOString(),
      completed_at_display: nowDisp,
      worker_id: null,
      triggered_by_email: "demo.admin@demo.example",
      summary,
      attempt_count: 1,
      error_message: null,
      expires_at_display: M.istDisplayOffset(10),
    };
    store.monitoringRuns.unshift(runRecord);
    store.schedulerState.last_run_id = runId;
    store.schedulerState.last_run_display = nowDisp;
    store.schedulerState.last_run_status = "LAST_RUN_SUCCESS";
    store.auditEvents.unshift({
      timestamp_display: nowDisp,
      actor_identity: "demo.admin@demo.example",
      action: `MONITORING_RUN_${runRecord.status}`,
      target_type: "MonitoringRun",
      target_id: runId,
      status: hasIssues ? "WARNING" : "SUCCESS",
      action_summary: `[DEMO] Manual monitoring run: ${summary.eligible_domains} domains, ${summary.eligible_ssl_hostnames} SSL checked, ${summary.reminders_prepared} reminders prepared.`,
      expires_at_display: M.istDisplayOffset(10),
    });
    return { skipped: false, run: clone(runRecord), summary: clone(summary) };
  }

  function buildWorkbookSnapshot() {
    if (store.activeWorkbook) {
      store.activeWorkbook.row_counts = {
        current: store.assets.length,
        pending: store.pending.length,
        renewals: store.renewals.length,
      };
    }
    return {
      has_active_workbook: store.hasActiveWorkbook,
      system_state: store.hasActiveWorkbook ? "ACTIVE_WORKBOOK_READY" : "NO_ACTIVE_WORKBOOK",
      message: store.hasActiveWorkbook
        ? "Demo workbook active (in-memory Preview mode)."
        : "No active sheet is available. Click 'Restore Demo Workbook' or upload a .xlsx file.",
      active_workbook: store.hasActiveWorkbook ? clone(store.activeWorkbook) : null,
      upload_history: clone(store.uploadHistory),
      processing_history: clone(store.processingHistory),
      guidance_entries: store.hasActiveWorkbook ? clone(store.guidanceEntries) : [],
      retention: {
        retention_days: M.RETENTION_DAYS,
        retained_counts: retainedCounts(),
        physical_erasure_note:
          "DEMO / MOCK DATA MODE: Live SQLite VACUUM and physical file purging are inactive in static Preview. In the real Flask backend, records reaching 10 days UTC are permanently deleted and compacted.",
      },
    };
  }

  function statusCounter(items, key) {
    const counts = {
      Active: 0,
      "Renewal Upcoming": 0,
      "Renewal Progress": 0,
      Expired: 0,
      Unknown: 0,
    };
    items.forEach((item) => {
      const st = item[key] || "Unknown";
      if (counts[st] !== undefined) counts[st] += 1;
    });
    return counts;
  }

  function handleOverview() {
    const enriched = store.hasActiveWorkbook ? store.assets.map(M.enrichAsset) : [];
    const domainCounts = statusCounter(enriched, "domain_status");
    const sslCounts = statusCounter(enriched, "ssl_status");

    let urgentCount = 0;
    const upcoming = [];
    enriched.forEach((a) => {
      if (
        a.domain_status === "Renewal Upcoming" ||
        a.domain_status === "Expired" ||
        (a.domain_status === "Renewal Progress" && a.domain_urgency_warning)
      ) {
        urgentCount += 1;
      }
      if (
        a.ssl_status === "Renewal Upcoming" ||
        a.ssl_status === "Expired" ||
        (a.ssl_status === "Renewal Progress" && a.ssl_urgency_warning)
      ) {
        urgentCount += 1;
      }
      if (a.domain_days_remaining !== null && a.domain_days_remaining <= 60) {
        upcoming.push({
          asset_id: a.asset_id,
          domain_or_subdomain: a.domain_or_subdomain,
          organisation: a.organisation,
          component: "DOMAIN",
          expiry_date: a.domain_expiry_date,
          days_remaining: a.domain_days_remaining,
          status: a.domain_status,
          urgency_warning: a.domain_urgency_warning,
        });
      }
      if (a.ssl_days_remaining !== null && a.ssl_days_remaining <= 60) {
        upcoming.push({
          asset_id: a.asset_id,
          domain_or_subdomain: a.ssl_hostname || a.domain_or_subdomain,
          organisation: a.organisation,
          component: "SSL",
          expiry_date: a.ssl_expiry_date,
          days_remaining: a.ssl_days_remaining,
          status: a.ssl_status,
          urgency_warning: a.ssl_urgency_warning,
        });
      }
    });
    upcoming.sort((a, b) => a.days_remaining - b.days_remaining);

    const openStatuses = new Set(["RECEIVED", "PARSED", "NEEDS_CLARIFICATION", "PENDING_CONFIRMATION", "PENDING"]);
    const pendingOpen = store.hasActiveWorkbook
      ? store.pending.filter((p) => openStatuses.has(p.processing_status)).length
      : 0;
    const domainRenewals = store.hasActiveWorkbook
      ? store.renewals.filter((r) => r.renewal_type === "DOMAIN").length
      : 0;
    const sslRenewals = store.hasActiveWorkbook
      ? store.renewals.filter((r) => r.renewal_type === "SSL").length
      : 0;

    return {
      has_active_workbook: store.hasActiveWorkbook,
      message: "No active sheet is available. Go to Workbook Management to restore the demo workbook.",
      threshold_days: M.THRESHOLD_DAYS,
      active_workbook: store.hasActiveWorkbook ? clone(store.activeWorkbook) : null,
      summary: {
        total_assets: enriched.length,
        urgent_count: urgentCount,
        pending_open_count: pendingOpen,
        renewal_events_count: store.hasActiveWorkbook ? store.renewals.length : 0,
        domain_renewals_count: domainRenewals,
        ssl_renewals_count: sslRenewals,
        domain_counts: domainCounts,
        ssl_counts: sslCounts,
      },
      retention: {
        active_workbook_expires_at_display: store.hasActiveWorkbook ? store.activeWorkbook.expires_at_display : "Not recorded",
        display_timezone: "Asia/Kolkata",
      },
      integrations: (() => {
        const sched = _mockSchedulerSnapshot();
        return {
          ssl_monitoring: "Simulated Exact-Host (Preview)",
          scheduler: _mockSchedulerBadgeText(sched),
          scheduler_state: sched.worker_state,
          scheduler_last_run_status: sched.last_run_status,
          email_delivery: (() => {
            const gm = store.gmailState || {};
            if (gm.status === "CONNECTED" && gm.email_delivery_enabled) return "Connected · Enabled (DEMO)";
            if (gm.status === "CONNECTED") return "Connected · Paused (DEMO)";
            if (gm.status === "REVOKED") return "Revoked · Reconnect (DEMO)";
            if (gm.status === "DISCONNECTED") return "Disconnected (DEMO)";
            return "Not configured";
          })(),
          whatsapp_sms: "Not configured",
          gemini_ai: "Not configured",
          last_monitoring_run: sched.last_run_display || "Not recorded",
          next_scheduled_run: sched.next_scheduled_run_display || "Not configured",
        };
      })(),
      upcoming_expiries: upcoming.slice(0, 12),
      recent_renewals: store.hasActiveWorkbook
        ? store.renewals.slice(0, 5).map((r) => ({
            event_id: r.event_id,
            hostname: r.hostname_or_root_domain,
            asset_code: r.asset_code,
            renewal_type: r.renewal_type,
            effective_renewal_date: r.effective_renewal_date,
            new_expiry_date: r.new_expiry_date,
          }))
        : [],
      can_view_audit: true,
      recent_activity: store.auditEvents.slice(0, 6).map((a) => ({
        action: a.action,
        timestamp_display: a.timestamp_display,
        actor: a.actor_identity,
        summary: a.action_summary,
      })),
    };
  }

  function handleAssetsList(params) {
    requireActiveWorkbook();
    const enriched = store.assets.map(M.enrichAsset);
    const organisations = Array.from(new Set(enriched.map((a) => a.organisation).filter(Boolean))).sort();
    const assetTypes = Array.from(new Set(enriched.map((a) => a.asset_type).filter(Boolean))).sort();

    const q = (params.get("q") || "").trim().toLowerCase();
    const org = params.get("organisation") || "";
    const type = params.get("asset_type") || "";
    const domSt = params.get("domain_status") || "";
    const sslSt = params.get("ssl_status") || "";
    const sortBy = params.get("sort") || "domain_or_subdomain";
    const sortDir = (params.get("dir") || "asc").toLowerCase() === "desc" ? -1 : 1;
    const page = Math.max(1, parseInt(params.get("page") || "1", 10) || 1);
    const perPage = Math.max(1, Math.min(100, parseInt(params.get("per_page") || "25", 10) || 25));

    let items = enriched.filter((a) => {
      if (org && a.organisation !== org) return false;
      if (type && a.asset_type !== type) return false;
      if (domSt && a.domain_status !== domSt) return false;
      if (sslSt && a.ssl_status !== sslSt) return false;
      if (q) {
        const hay = [
          a.asset_id,
          a.domain_or_subdomain,
          a.organisation,
          a.domain_registrar,
          a.ssl_provider,
          a.website_system,
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    items.sort((a, b) => {
      const av = a[sortBy] || "9999-12-31";
      const bv = b[sortBy] || "9999-12-31";
      return String(av).localeCompare(String(bv)) * sortDir;
    });

    const total = items.length;
    const totalPages = Math.max(1, Math.ceil(total / perPage));
    const safePage = Math.min(page, totalPages);
    const slice = items.slice((safePage - 1) * perPage, safePage * perPage);

    return {
      items: clone(slice),
      total,
      page: safePage,
      per_page: perPage,
      total_pages: totalPages,
      facets: { organisations, asset_types: assetTypes },
    };
  }

  function handleDomains(params) {
    requireActiveWorkbook();
    const enriched = store.assets.map(M.enrichAsset);
    const counts = statusCounter(enriched, "domain_status");
    const q = (params.get("q") || "").trim().toLowerCase();
    const st = params.get("status") || "";

    const items = enriched
      .filter((a) => {
        if (st && a.domain_status !== st) return false;
        if (q) {
          const hay = [a.asset_id, a.domain_or_subdomain, a.organisation, a.domain_registrar, a.dns_provider]
            .join(" ")
            .toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      })
      .map((a) => ({
        asset_id: a.asset_id,
        domain_or_subdomain: a.domain_or_subdomain,
        asset_type: a.asset_type,
        is_subdomain: Boolean(a.parent_domain_name || String(a.asset_type || "").toLowerCase().includes("subdomain")),
        parent_domain_name: a.parent_domain_name,
        organisation: a.organisation,
        domain_registrar: a.domain_registrar,
        dns_provider: a.dns_provider,
        original_domain_purchase_date: a.original_domain_purchase_date,
        latest_domain_renewal_start_date: a.latest_domain_renewal_start_date,
        domain_expiry_date: a.domain_expiry_date,
        domain_renewal_in_progress: Boolean(a.domain_renewal_in_progress),
        days_remaining: a.domain_days_remaining,
        status: a.domain_status,
        urgency_warning: a.domain_urgency_warning,
      }));

    return { can_submit: true, can_approve: true, counts, items };
  }

  const FAILED_SSL_OUTCOMES = new Set([
    "HOSTNAME_MISMATCH",
    "UNTRUSTED_CERT",
    "INVALID_CERT",
    "TLS_ERROR",
    "DNS_ERROR",
    "BLOCKED_NETWORK",
  ]);
  const sslInFlight = new Set();

  function _latestLogByAsset(assetCode) {
    return store.monitoringLogs.find((l) => l.asset_code === assetCode) || null;
  }

  function _hasOpenSslReaderPending(assetCode) {
    return store.pending.some(
      (p) =>
        p.target_asset_code === assetCode &&
        p.update_type === "SSL" &&
        p.source_channel === "SSL_READER" &&
        ["RECEIVED", "PARSED", "NEEDS_CLARIFICATION", "PENDING_CONFIRMATION", "PENDING"].includes(p.processing_status)
    );
  }

  function handleSsl(params) {
    requireActiveWorkbook();
    const enriched = store.assets.map(M.enrichAsset);
    const counts = statusCounter(enriched, "ssl_status");
    const organisations = Array.from(new Set(enriched.map((a) => a.organisation).filter(Boolean))).sort();
    const q = (params.get("q") || "").trim().toLowerCase();
    const org = params.get("organisation") || "";
    const st = params.get("status") || "";
    const insp = (params.get("inspection_result") || "").trim().toUpperCase();
    const expiringOnly = ["1", "true", "yes"].includes(params.get("expiring") || "");
    const failedOnly = ["1", "true", "yes"].includes(params.get("failed") || "");

    const inspectionCounts = {};
    const items = enriched
      .filter((a) => {
        const latest = _latestLogByAsset(a.asset_id);
        const lastOutcome = (latest && latest.check_status) || a.ssl_check_status || "NOT_INSPECTED";
        inspectionCounts[lastOutcome] = (inspectionCounts[lastOutcome] || 0) + 1;

        if (org && a.organisation !== org) return false;
        if (st && a.ssl_status !== st) return false;
        if (insp && String(lastOutcome).toUpperCase() !== insp) return false;
        if (expiringOnly && a.ssl_status !== "Renewal Upcoming") return false;
        if (failedOnly && !FAILED_SSL_OUTCOMES.has(lastOutcome)) return false;
        if (q) {
          const hay = [
            a.asset_id,
            a.organisation,
            a.ssl_hostname,
            a.domain_or_subdomain,
            a.ssl_provider,
            a.ssl_issuer,
            latest && latest.certificate_issuer,
            latest && latest.certificate_subject,
          ]
            .join(" ")
            .toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      })
      .map((a) => {
        const latest = _latestLogByAsset(a.asset_id);
        const lastOutcome = (latest && latest.check_status) || a.ssl_check_status || "NOT_INSPECTED";
        return {
          asset_id: a.asset_id,
          organisation: a.organisation,
          ssl_hostname: a.ssl_hostname,
          domain_or_subdomain: a.domain_or_subdomain,
          ssl_provider: a.ssl_provider,
          ssl_issuer: a.ssl_issuer,
          ssl_subject: a.ssl_subject,
          ssl_issue_date: a.ssl_issue_date,
          ssl_expiry_date: a.ssl_expiry_date,
          days_remaining: a.ssl_days_remaining,
          status: a.ssl_status,
          urgency_warning: a.ssl_urgency_warning,
          last_ssl_check: a.last_ssl_check,
          ssl_check_status: a.ssl_check_status || "NOT_INSPECTED",
          last_inspection_result: lastOutcome,
          verification_result: latest ? latest.verification_result : null,
          hostname_verified: latest ? latest.hostname_verified : null,
          hostname_coverage_status: latest ? latest.hostname_coverage_status : null,
          observed_issuer: latest ? latest.certificate_issuer : null,
          observed_subject: latest ? latest.certificate_subject : null,
          observed_expiry_date: latest ? latest.certificate_expiry_date : null,
          observed_fingerprint: latest ? latest.certificate_fingerprint : null,
          observed_change_pending: _hasOpenSslReaderPending(a.asset_id),
        };
      });

    return {
      has_active_workbook: true,
      counts,
      inspection_counts: inspectionCounts,
      facets: {
        organisations,
        inspection_results: [
          "BLOCKED_NETWORK",
          "DNS_ERROR",
          "EXPIRED",
          "EXPIRING",
          "HOSTNAME_MISMATCH",
          "INVALID_CERT",
          "NOT_INSPECTED",
          "TLS_ERROR",
          "UNTRUSTED_CERT",
          "VALID",
        ],
      },
      items,
      monitoring_logs: clone(store.monitoringLogs.slice(0, 50)),
      monitoring_runs: clone((store.monitoringRuns || []).slice(0, 10)),
      can_inspect: true,
      can_run_monitoring: true,
      monitoring_configured: true,
      reader_mode: "RESTRICTED_EXACT_HOST",
      scheduler_status: _mockSchedulerBadgeText(_mockSchedulerSnapshot()),
      scheduler: _mockSchedulerSnapshot(),
      threshold_days: M.THRESHOLD_DAYS,
    };
  }

  function _simulateSslOutcome(asset) {
    const code = asset.asset_id;
    const host = asset.ssl_hostname || asset.domain_or_subdomain;
    const map = {
      "AST-1001": {
        check_status: "VALID",
        verification_result: "TRUSTED_VALID",
        hostname_verified: true,
        hostname_coverage_status: "EXACT_MATCH",
        certificate_issuer: "R11 Demo CA",
        certificate_subject: host,
        certificate_serial_number: "11:2A:3B:4C:5D:6E",
        certificate_fingerprint: "D1:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF:11",
        certificate_san_names: [host],
        certificate_issue_date: M.isoDateOffset(0),
        certificate_expiry_date: M.isoDateOffset(99),
        error_message: null,
      },
      "AST-1003": {
        check_status: "EXPIRED",
        verification_result: "EXPIRED_VERIFIED_CHAIN",
        hostname_verified: true,
        hostname_coverage_status: "EXACT_MATCH",
        certificate_issuer: "ZeroSSL Demo RSA",
        certificate_subject: host,
        certificate_serial_number: "9F:8E:7D:6C:5B:4A",
        certificate_fingerprint: "11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF:00",
        certificate_san_names: [host],
        certificate_issue_date: M.isoDateOffset(-94),
        certificate_expiry_date: M.isoDateOffset(-4),
        error_message: "Presented TLS certificate has expired.",
      },
      "AST-1004": {
        check_status: "HOSTNAME_MISMATCH",
        verification_result: "HOSTNAME_MISMATCH",
        hostname_verified: false,
        hostname_coverage_status: "MISMATCH",
        certificate_issuer: "Sectigo Demo DV CA",
        certificate_subject: "other.northwind.demo.example",
        certificate_serial_number: "44:55:66:77:88:99",
        certificate_fingerprint: "AB:CD:EF:01:23:45:67:89:AB:CD:EF:01:23:45:67:89",
        certificate_san_names: ["other.northwind.demo.example"],
        certificate_issue_date: M.isoDateOffset(-30),
        certificate_expiry_date: M.isoDateOffset(61),
        error_message: "Certificate does not cover the exact recorded hostname.",
      },
      "AST-1005": {
        check_status: "UNTRUSTED_CERT",
        verification_result: "UNTRUSTED_CERT",
        hostname_verified: true,
        hostname_coverage_status: "EXACT_MATCH",
        certificate_issuer: "Self-Signed Demo Root",
        certificate_subject: host,
        certificate_serial_number: "77:88:99:AA:BB:CC",
        certificate_fingerprint: "77:88:99:AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66",
        certificate_san_names: [host],
        certificate_issue_date: M.isoDateOffset(-10),
        certificate_expiry_date: M.isoDateOffset(355),
        error_message: "Certificate chain could not be verified against trusted root CAs.",
      },
      "AST-1007": {
        check_status: "TLS_ERROR",
        verification_result: "TLS_ERROR",
        hostname_verified: null,
        hostname_coverage_status: "UNKNOWN",
        certificate_issuer: null,
        certificate_subject: null,
        certificate_serial_number: null,
        certificate_fingerprint: null,
        certificate_san_names: [],
        certificate_issue_date: null,
        certificate_expiry_date: null,
        error_message: "TLS connection timed out before a certificate could be inspected.",
      },
      "AST-1009": {
        check_status: "DNS_ERROR",
        verification_result: "DNS_ERROR",
        hostname_verified: false,
        hostname_coverage_status: "UNKNOWN",
        certificate_issuer: null,
        certificate_subject: null,
        certificate_serial_number: null,
        certificate_fingerprint: null,
        certificate_san_names: [],
        certificate_issue_date: null,
        certificate_expiry_date: null,
        error_message: "DNS resolution failed for the recorded hostname.",
      },
      "AST-1012": {
        check_status: "BLOCKED_NETWORK",
        verification_result: "BLOCKED_NETWORK",
        hostname_verified: false,
        hostname_coverage_status: "UNKNOWN",
        certificate_issuer: null,
        certificate_subject: null,
        certificate_serial_number: null,
        certificate_fingerprint: null,
        certificate_san_names: [],
        certificate_issue_date: null,
        certificate_expiry_date: null,
        error_message: "Inspection blocked by network safety policy (resolved destination is non-public).",
      },
    };
    if (map[code]) return map[code];
    const days = M.daysBetweenToday(asset.ssl_expiry_date);
    const status = days === null ? "NOT_INSPECTED" : days < 0 ? "EXPIRED" : days <= M.THRESHOLD_DAYS ? "EXPIRING" : "VALID";
    return {
      check_status: status,
      verification_result: status === "VALID" ? "TRUSTED_VALID" : status === "EXPIRING" ? "EXPIRING_SOON" : status,
      hostname_verified: status !== "NOT_INSPECTED",
      hostname_coverage_status: status === "NOT_INSPECTED" ? "UNKNOWN" : "EXACT_MATCH",
      certificate_issuer: asset.ssl_issuer || "Demo CA",
      certificate_subject: host,
      certificate_serial_number: "DE:MO:00:11:22:33",
      certificate_fingerprint: "DE:MO:AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77",
      certificate_san_names: [host],
      certificate_issue_date: asset.ssl_issue_date || null,
      certificate_expiry_date: asset.ssl_expiry_date || null,
      error_message: status === "EXPIRED" ? "Presented TLS certificate has expired." : null,
    };
  }

  function handleSslInspect(assetCode) {
    requireActiveWorkbook();
    const asset = store.assets.find((a) => a.asset_id === assetCode);
    if (!asset) throw httpError(404, `Asset '${assetCode}' was not found in the active workbook.`);
    if (sslInFlight.has(assetCode)) {
      throw httpError(409, `An SSL inspection is already in progress for '${assetCode}'.`);
    }
    sslInFlight.add(assetCode);
    try {
      const obs = _simulateSslOutcome(asset);
      const nowIst = M.istDisplayOffset(0);
      const isTrusted = ["VALID", "EXPIRING", "EXPIRED"].includes(obs.check_status);

      let pendingCode = null;
      let observedChange = false;
      if (isTrusted && obs.certificate_expiry_date && obs.certificate_expiry_date !== asset.ssl_expiry_date) {
        let existing = store.pending.find(
          (p) =>
            p.target_asset_code === asset.asset_id &&
            p.update_type === "SSL" &&
            p.source_channel === "SSL_READER" &&
            p.parsed_expiry_date === obs.certificate_expiry_date &&
            ["RECEIVED", "PARSED", "NEEDS_CLARIFICATION", "PENDING_CONFIRMATION", "PENDING"].includes(p.processing_status)
        );
        if (!existing) {
          const newId = store.nextPendingNumericId++;
          existing = {
            id: newId,
            update_id: `UPD-SSL-${newId}`,
            target_asset_code: asset.asset_id,
            organisation: asset.organisation,
            hostname_or_domain: asset.ssl_hostname || asset.domain_or_subdomain,
            update_type: "SSL",
            field_name: "ssl_expiry_date",
            previous_value: asset.ssl_expiry_date || "Not recorded",
            previous_expiry_date: asset.ssl_expiry_date || null,
            proposed_value: obs.certificate_expiry_date,
            parsed_renewal_start_date: obs.certificate_issue_date || null,
            parsed_expiry_date: obs.certificate_expiry_date,
            source_channel: "SSL_READER",
            sender_identity: "demo.admin@demo.example",
            submitted_by_email: "demo.admin@demo.example",
            processing_status: "PENDING",
            rejection_reason: "",
            notes: "[DEMO] Observed via restricted SSL certificate reader. Human review required before updating verified SSL expiry date.",
            extra_fields_json: {
              observed_issuer: obs.certificate_issuer,
              observed_subject: obs.certificate_subject,
              observed_serial_number: obs.certificate_serial_number,
              observed_fingerprint: obs.certificate_fingerprint,
              observed_san_names: obs.certificate_san_names,
              hostname_coverage_status: obs.hostname_coverage_status,
              verification_result: obs.verification_result,
            },
            received_at_display: nowIst,
            expires_at_display: M.istDisplayOffset(10),
          };
          store.pending.unshift(existing);
        }
        pendingCode = existing.update_id;
        observedChange = true;
      }

      // Update ONLY inspection tracking fields — NEVER overwrite verified ssl_expiry_date or domain_* fields
      asset.last_ssl_check = nowIst;
      asset.ssl_check_status = obs.check_status;

      const logEntry = {
        id: store.monitoringLogs.length + 1,
        asset_code: asset.asset_id,
        hostname: asset.ssl_hostname || asset.domain_or_subdomain,
        check_timestamp: nowIst,
        check_status: obs.check_status,
        certificate_issuer: obs.certificate_issuer,
        certificate_subject: obs.certificate_subject,
        certificate_serial_number: obs.certificate_serial_number,
        certificate_fingerprint: obs.certificate_fingerprint,
        certificate_san_names: (obs.certificate_san_names || []).join(", ") || null,
        certificate_issue_date: obs.certificate_issue_date,
        certificate_expiry_date: obs.certificate_expiry_date,
        hostname_verified: obs.hostname_verified,
        hostname_coverage_status: obs.hostname_coverage_status,
        verification_result: obs.verification_result,
        observed_change_detected: observedChange,
        error_message: obs.error_message,
        expires_at_display: M.istDisplayOffset(10),
      };
      store.monitoringLogs.unshift(logEntry);

      store.auditEvents.unshift({
        timestamp_display: nowIst,
        actor_identity: "demo.admin@demo.example",
        action:
          obs.check_status === "BLOCKED_NETWORK"
            ? "SSL_INSPECTION_BLOCKED"
            : FAILED_SSL_OUTCOMES.has(obs.check_status)
              ? "SSL_INSPECTION_FAILED"
              : "SSL_INSPECTION_COMPLETED",
        target_type: "asset",
        target_id: asset.asset_id,
        status: obs.check_status === "BLOCKED_NETWORK" ? "DENIED" : FAILED_SSL_OUTCOMES.has(obs.check_status) ? "WARNING" : "SUCCESS",
        action_summary: `[DEMO] asset=${asset.asset_id} | status=${obs.check_status}` + (pendingCode ? ` | pending=${pendingCode}` : ""),
        expires_at_display: M.istDisplayOffset(10),
      });

      const enriched = M.enrichAsset(asset);
      return {
        asset_id: asset.asset_id,
        hostname: logEntry.hostname,
        check_status: obs.check_status,
        verification_result: obs.verification_result,
        hostname_verified: obs.hostname_verified,
        hostname_coverage_status: obs.hostname_coverage_status,
        certificate_issuer: obs.certificate_issuer,
        certificate_subject: obs.certificate_subject,
        certificate_serial_number: obs.certificate_serial_number,
        certificate_fingerprint: obs.certificate_fingerprint,
        certificate_san_names: obs.certificate_san_names,
        certificate_issue_date: obs.certificate_issue_date,
        observed_expiry_date: obs.certificate_expiry_date,
        observed_days_remaining: obs.certificate_expiry_date ? M.daysBetweenToday(obs.certificate_expiry_date) : null,
        verified_ssl_expiry_date: enriched.ssl_expiry_date,
        verified_ssl_status: enriched.ssl_status,
        error_message: obs.error_message,
        last_ssl_check: nowIst,
        observed_change_detected: observedChange,
        pending_review_queued: Boolean(pendingCode),
        pending_update_code: pendingCode,
        log: clone(logEntry),
      };
    } finally {
      sslInFlight.delete(assetCode);
    }
  }

  function handleSslAssetLogs(assetCode) {
    requireActiveWorkbook();
    const asset = store.assets.find((a) => a.asset_id === assetCode);
    if (!asset) throw httpError(404, `Asset '${assetCode}' was not found in the active workbook.`);
    return {
      asset_id: asset.asset_id,
      hostname: asset.ssl_hostname || asset.domain_or_subdomain,
      logs: clone(store.monitoringLogs.filter((l) => l.asset_code === assetCode)),
    };
  }

  const _EMPTY_SENTINELS = new Set(["", "not recorded", "unknown", "none", "null", "n/a", "-"]);
  const _MONTH_INDEX = { Jan: 0, Feb: 1, Mar: 2, Apr: 3, May: 4, Jun: 5, Jul: 6, Aug: 7, Sep: 8, Oct: 9, Nov: 10, Dec: 11 };

  function _normalizeFieldName(raw) {
    return String(raw || "").toLowerCase().trim().replace(/[\s\-_/]+/g, "_");
  }

  function _canonicalToken(val) {
    if (val === null || val === undefined) return null;
    if (typeof val === "boolean") return val ? "yes" : "no";
    const s = String(val).trim();
    if (!s) return null;
    const low = s.toLowerCase();
    return _EMPTY_SENTINELS.has(low) ? null : low;
  }

  function _formatCmpVal(val) {
    if (val === null || val === undefined) return null;
    if (typeof val === "boolean") return val ? "Yes" : "No";
    const s = String(val).trim();
    return s ? s : null;
  }

  function _parseIstDisplayToDate(displayStr) {
    if (!displayStr || typeof displayStr !== "string") return null;
    const m = displayStr.trim().match(/^(\d{2})\s+([A-Za-z]{3})\s+(\d{4}),\s+(\d{2}):(\d{2})\s+IST$/);
    if (m && _MONTH_INDEX[m[2]] !== undefined) {
      const utcMs = Date.UTC(Number(m[3]), _MONTH_INDEX[m[2]], Number(m[1]), Number(m[4]), Number(m[5])) - 5.5 * 3600000;
      return new Date(utcMs);
    }
    const parsed = new Date(displayStr);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }

  function _istDateKeyFromDate(d) {
    if (!d) return null;
    const ist = new Date(d.getTime() + 5.5 * 3600000);
    return ist.toISOString().slice(0, 10);
  }

  function _computePendingAge(receivedDisplay) {
    const dt = _parseIstDisplayToDate(receivedDisplay);
    if (!dt) return { hours: null, display: "Not recorded" };
    const diffSec = Math.max(0, (Date.now() - dt.getTime()) / 1000);
    const hours = Math.round((diffSec / 3600) * 10) / 10;
    if (diffSec < 3600) return { hours, display: `${Math.max(1, Math.floor(diffSec / 60))}m` };
    if (diffSec < 86400) return { hours, display: `${Math.floor(diffSec / 3600)}h` };
    const days = Math.floor(diffSec / 86400);
    const remH = Math.floor((diffSec % 86400) / 3600);
    return { hours, display: remH ? `${days}d ${remH}h` : `${days}d` };
  }

  function _classifySourceChannel(sourceChannel, updateType) {
    const raw = String(sourceChannel || "").trim();
    const upper = raw.toUpperCase();
    const upd = String(updateType || "").toUpperCase().trim();
    if (upper.includes("SSL_READER")) {
      return { category: "SSL_READER", label: "SSL Certificate Observation", badge: "bg-info-subtle text-info-emphasis border" };
    }
    if (upper.includes("WORKBOOK")) {
      return { category: "WORKBOOK_IMPORT", label: "Workbook Import", badge: "bg-secondary-subtle text-secondary-emphasis border" };
    }
    if (upper.includes("WEB_DASHBOARD") || upper === "DASHBOARD") {
      return upd === "DOMAIN"
        ? { category: "DOMAIN_RENEWAL_SUBMISSION", label: "Domain Renewal Submission", badge: "bg-primary-subtle text-primary-emphasis border" }
        : { category: "OPERATIONAL_UPDATE", label: "Dashboard Update", badge: "bg-primary-subtle text-primary-emphasis border" };
    }
    if (["EMAIL", "GMAIL", "SMS", "WHATSAPP", "CHAT", "MESSAGE"].some((t) => upper.includes(t))) {
      return { category: "MESSAGE_INTAKE", label: `Authorised Message (${raw || "Channel"})`, badge: "bg-light text-dark border" };
    }
    return { category: "OTHER", label: raw || "Other Operational Update", badge: "bg-light text-secondary border" };
  }

  function _resolveTargetAssetField(updateType, fieldName) {
    const upd = String(updateType || "OTHER").toUpperCase().trim();
    const fn = _normalizeFieldName(fieldName);
    if (fn === "renewal_event") {
      return { attr: null, allowed: false, error: "Merge-staged renewal events must be verified with structured start and expiry date fields before applying." };
    }
    if (upd === "DOMAIN") {
      if (["ssl", "cert", "tls", "website", "hosting", "organisation", "organization"].some((t) => fn.includes(t))) {
        return { attr: null, allowed: false, error: `Unrecognized domain field '${fieldName}'. No asset value was modified.` };
      }
      if (fn.includes("purchase") || fn.includes("original")) return { attr: "original_domain_purchase_date", allowed: true, error: null };
      if (fn.includes("registrar")) return { attr: "domain_registrar", allowed: true, error: null };
      if (fn.includes("dns")) return { attr: "dns_provider", allowed: true, error: null };
      if (fn.includes("auto_renew")) return { attr: "domain_auto_renew", allowed: true, error: null };
      if (fn.includes("progress")) return { attr: "domain_renewal_in_progress", allowed: true, error: null };
      if (!fn || ["expiry", "renew", "start", "date"].some((t) => fn.includes(t))) {
        return { attr: fn.includes("start") && !fn.includes("expiry") ? "latest_domain_renewal_start_date" : "domain_expiry_date", allowed: true, error: null };
      }
      return { attr: null, allowed: false, error: `Unrecognized domain field '${fieldName}'. No asset value was modified.` };
    }
    if (upd === "SSL") {
      if (["domain", "registrar", "dns", "purchase", "original", "website", "hosting", "organisation", "organization"].some((t) => fn.includes(t))) {
        return { attr: null, allowed: false, error: `Unrecognized SSL field '${fieldName}'. No asset value was modified.` };
      }
      if (fn.includes("provider")) return { attr: "ssl_provider", allowed: true, error: null };
      if (fn.includes("issuer")) return { attr: "ssl_issuer", allowed: true, error: null };
      if (fn.includes("hostname")) return { attr: "ssl_hostname", allowed: true, error: null };
      if (fn.includes("type")) return { attr: "ssl_type", allowed: true, error: null };
      if (fn.includes("auto_renew")) return { attr: "ssl_auto_renew", allowed: true, error: null };
      if (fn.includes("progress")) return { attr: "ssl_renewal_in_progress", allowed: true, error: null };
      if (!fn || ["expiry", "renew", "issue", "date"].some((t) => fn.includes(t))) {
        return { attr: fn.includes("issue") && !fn.includes("expiry") ? "ssl_issue_date" : "ssl_expiry_date", allowed: true, error: null };
      }
      return { attr: null, allowed: false, error: `Unrecognized SSL field '${fieldName}'. No asset value was modified.` };
    }
    if (upd === "WEBSITE") {
      if (fn.includes("url")) return { attr: "website_url", allowed: true, error: null };
      if (fn.includes("status")) return { attr: "website_status", allowed: true, error: null };
      if (fn.includes("hosting")) return { attr: "hosting_provider", allowed: true, error: null };
      if (fn.includes("system")) return { attr: "website_system", allowed: true, error: null };
      return { attr: "notes", allowed: true, error: null };
    }
    if (upd === "IDENTITY") {
      return { attr: fn.includes("organisation") ? "organisation" : "notes", allowed: true, error: null };
    }
    return { attr: fn.includes("organisation") ? "organisation" : "notes", allowed: true, error: null };
  }

  const _TERMINAL_PENDING = new Set(["APPLIED", "APPROVED", "REJECTED", "VERIFIED", "CANCELLED"]);
  const _OPEN_PENDING = new Set(["RECEIVED", "PARSED", "NEEDS_CLARIFICATION", "PENDING_CONFIRMATION", "PENDING"]);

  function _buildPendingComparison(p, reviewerEmail) {
    const updType = String(p.update_type || "OTHER").toUpperCase().trim();
    const isTerminal = _TERMINAL_PENDING.has(p.processing_status);
    const isOpen = _OPEN_PENDING.has(p.processing_status);
    const asset = store.assets.find((a) => a.asset_id === p.target_asset_code) || null;
    const res = _resolveTargetAssetField(updType, p.field_name);
    const isImmutable = res.attr === "original_domain_purchase_date";
    const isDateExpiry = res.attr === "domain_expiry_date" || res.attr === "ssl_expiry_date";
    const srcInfo = _classifySourceChannel(p.source_channel, updType);

    const liveVal = asset && res.attr ? _formatCmpVal(asset[res.attr]) : null;
    const snapVal = _formatCmpVal(p.previous_expiry_date || p.previous_value);
    const propVal = _formatCmpVal(p.parsed_expiry_date || p.proposed_value);

    const isBlank = _canonicalToken(propVal) === null && (!isDateExpiry || !_isoDateValid(p.parsed_renewal_start_date));
    const candExpiry = _isoDateValid(p.parsed_expiry_date) || _isoDateValid(p.proposed_value);
    const createsRenewalEvent = (updType === "DOMAIN" || updType === "SSL") && isDateExpiry && candExpiry !== null && (
      liveVal !== candExpiry || Boolean(_isoDateValid(p.parsed_renewal_start_date))
    );

    const conflictReasons = [];
    let isStale = false;
    let staleReason = null;

    if (isOpen && asset) {
      if (isDateExpiry) {
        const recPrev = _isoDateValid(p.previous_expiry_date) || _isoDateValid(p.previous_value);
        const prevEmpty = !p.previous_expiry_date && ["not recorded", "unknown"].includes(String(p.previous_value || "").toLowerCase().trim());
        if (recPrev && asset[res.attr] !== recPrev) {
          isStale = true;
          staleReason = `Live verified ${res.attr} (${asset[res.attr] || "Unknown"}) no longer matches submission snapshot (${recPrev}).`;
          conflictReasons.push(staleReason);
        } else if (prevEmpty && asset[res.attr]) {
          isStale = true;
          staleReason = `Live verified ${res.attr} (${asset[res.attr]}) was updated after this item was queued.`;
          conflictReasons.push(staleReason);
        }
      } else if (isImmutable && asset[res.attr] && _canonicalToken(propVal) && _canonicalToken(propVal) !== _canonicalToken(liveVal)) {
        isStale = true;
        staleReason = "original_domain_purchase_date is immutable and cannot be overwritten.";
        conflictReasons.push(staleReason);
      } else if (res.attr && res.attr !== "notes") {
        const snapTok = _canonicalToken(snapVal);
        if (snapTok && _canonicalToken(liveVal) !== snapTok) {
          isStale = true;
          staleReason = `Live verified ${res.attr} (${liveVal || "Not recorded"}) differs from submission snapshot (${snapVal}).`;
          conflictReasons.push(staleReason);
        }
      }
    }

    const competing = [];
    if (isOpen && res.attr !== "notes") {
      store.pending.forEach((other) => {
        if (other.id === p.id || other.target_asset_code !== p.target_asset_code) return;
        if (!_OPEN_PENDING.has(other.processing_status)) return;
        const oType = String(other.update_type || "OTHER").toUpperCase().trim();
        const oRes = _resolveTargetAssetField(oType, other.field_name);
        if (oType === updType && oRes.attr === res.attr) {
          competing.push({
            id: other.id,
            update_id: other.update_id,
            processing_status: other.processing_status,
            source_channel: other.source_channel,
            proposed_value: _formatCmpVal(other.parsed_expiry_date || other.proposed_value),
            sender_identity: other.sender_identity,
          });
        }
      });
    }
    const competingIds = competing.map((c) => c.update_id);
    if (competingIds.length > 0) {
      conflictReasons.push(`${competingIds.length} other open pending update(s) target the same field: ${competingIds.slice(0, 5).join(", ")}.`);
    }
    if (isOpen && isBlank) {
      conflictReasons.push("Incoming proposed value is blank; verified current value will be preserved (cannot approve blank overwrite).");
    }
    if (isOpen && !res.allowed && res.error) {
      conflictReasons.push(res.error);
    }
    if (isOpen && !asset) {
      conflictReasons.push("Target asset is not linked to an active Sheet 1 record.");
    }

    const age = _computePendingAge(p.received_at_display);
    const selfSubmit = _isSelfApproval(p, reviewerEmail);
    let approvalEligible = false;
    let blockReason = null;
    if (isTerminal) blockReason = `Already finalized (${p.processing_status}).`;
    else if (selfSubmit) blockReason = "Self-approval forbidden: another authorised reviewer must approve.";
    else if (!asset) blockReason = "Target asset not found in the active workbook.";
    else if (!res.allowed) blockReason = res.error;
    else if (isImmutable && asset[res.attr]) blockReason = "original_domain_purchase_date is immutable and cannot be overwritten.";
    else if (isBlank) blockReason = "Blank incoming value cannot clear or replace a verified record.";
    else if (isStale) blockReason = staleReason;
    else if (isDateExpiry && !candExpiry && !_isoDateValid(p.parsed_renewal_start_date)) {
      blockReason = "A valid YYYY-MM-DD expiry or start date is required before approval.";
    } else {
      approvalEligible = true;
    }

    return {
      update_id: p.update_id,
      asset_code: p.target_asset_code,
      update_type: updType,
      field_name: p.field_name,
      target_asset_field: res.attr,
      is_field_allowed: res.allowed,
      is_immutable_field: isImmutable,
      current_verified_value: liveVal,
      snapshot_previous_value: snapVal,
      proposed_display_value: propVal,
      is_blank_incoming: isBlank,
      source_channel: p.source_channel,
      source_classification: srcInfo.category,
      source_label: srcInfo.label,
      source_badge_class: srcInfo.badge,
      requires_human_verification: isOpen,
      creates_renewal_event: createsRenewalEvent,
      is_stale_conflict: isStale,
      stale_conflict_reason: staleReason,
      has_conflicting_pending: competingIds.length > 0,
      conflicting_update_ids: competingIds,
      conflicting_updates_count: competingIds.length,
      competing_updates: competing,
      has_conflict: conflictReasons.length > 0,
      conflict_reasons: conflictReasons,
      pending_age_hours: age.hours,
      pending_age_display: age.display,
      is_self_approval: selfSubmit,
      approval_eligible: approvalEligible,
      approval_block_reason: blockReason,
      can_cancel: !isTerminal && updType === "DOMAIN",
      can_reject: !isTerminal,
      can_clarify: !isTerminal,
      is_terminal: isTerminal,
    };
  }

  function _enrichPendingMock(p, cmp) {
    const asset = store.assets.find((a) => a.asset_id === p.target_asset_code) || null;
    const out = {
      ...clone(p),
      organisation: p.organisation || (asset ? asset.organisation : null),
      hostname_or_domain: p.hostname_or_domain || (asset ? asset.domain_or_subdomain : null),
      comparison: cmp,
      current_verified_value: cmp.current_verified_value,
      snapshot_previous_value: cmp.snapshot_previous_value,
      proposed_display_value: cmp.proposed_display_value,
      source_classification: cmp.source_classification,
      source_label: cmp.source_label,
      source_badge_class: cmp.source_badge_class,
      pending_age_hours: cmp.pending_age_hours,
      pending_age_display: cmp.pending_age_display,
      is_stale_conflict: cmp.is_stale_conflict,
      has_conflicting_pending: cmp.has_conflicting_pending,
      conflicting_update_ids: cmp.conflicting_update_ids,
      has_conflict: cmp.has_conflict,
      conflict_reasons: cmp.conflict_reasons,
      is_blank_incoming: cmp.is_blank_incoming,
      creates_renewal_event: cmp.creates_renewal_event,
      requires_human_verification: cmp.requires_human_verification,
      is_self_approval: cmp.is_self_approval,
      approval_eligible: cmp.approval_eligible,
      approval_block_reason: cmp.approval_block_reason,
      can_cancel: cmp.can_cancel,
      can_approve: cmp.approval_eligible,
      can_reject: cmp.can_reject,
      can_clarify: cmp.can_clarify,
    };
    if (String(p.source_channel || "").toUpperCase().includes("SSL_READER") && p.extra_fields_json) {
      out.observed_metadata = clone(p.extra_fields_json);
    }
    return out;
  }

  function handlePendingList(params) {
    requireActiveWorkbook();
    const reviewerEmail = "demo.admin@demo.example";
    const statusCounts = {};
    const orgSet = new Set();
    const sourceSet = new Set();
    const typeSet = new Set();
    const assetMap = new Map();
    let conflictCount = 0;

    const enrichedAll = store.pending.map((p) => {
      statusCounts[p.processing_status] = (statusCounts[p.processing_status] || 0) + 1;
      const cmp = _buildPendingComparison(p, reviewerEmail);
      if (cmp.has_conflict) conflictCount += 1;
      const e = _enrichPendingMock(p, cmp);
      if (e.organisation) orgSet.add(e.organisation);
      if (e.source_channel) sourceSet.add(e.source_channel);
      if (e.update_type) typeSet.add(String(e.update_type).toUpperCase());
      if (e.target_asset_code) assetMap.set(e.target_asset_code, e.hostname_or_domain || "");
      return e;
    });

    const q = (params.get("q") || "").trim().toLowerCase();
    const st = (params.get("status") || "").trim();
    const ty = (params.get("update_type") || "").trim().toUpperCase();
    const src = (params.get("source_channel") || "").trim().toLowerCase();
    const org = (params.get("organisation") || "").trim().toLowerCase();
    const assetId = (params.get("asset_id") || "").trim().toLowerCase();
    const conflictOnly = ["1", "true", "yes"].includes((params.get("has_conflict") || "").trim().toLowerCase());
    const dateFrom = _isoDateValid(params.get("date_from") || "");
    const dateTo = _isoDateValid(params.get("date_to") || "");

    const allFiltered = enrichedAll.filter((p) => {
      if (st && p.processing_status !== st) return false;
      if (ty && String(p.update_type || "").toUpperCase() !== ty) return false;
      if (src && String(p.source_channel || "").trim().toLowerCase() !== src) return false;
      if (org && String(p.organisation || "").trim().toLowerCase() !== org) return false;
      if (assetId && String(p.target_asset_code || "").toLowerCase() !== assetId) return false;
      if (conflictOnly && !p.has_conflict) return false;
      if (dateFrom || dateTo) {
        const recKey = _istDateKeyFromDate(_parseIstDisplayToDate(p.received_at_display));
        if (!recKey) return false;
        if (dateFrom && recKey < dateFrom) return false;
        if (dateTo && recKey > dateTo) return false;
      }
      if (q) {
        const hay = [
          p.update_id, p.target_asset_code, p.hostname_or_domain, p.sender_identity,
          p.field_name, p.organisation, p.source_channel, p.proposed_value,
        ].join(" ").toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const page = Math.max(1, parseInt((params && params.get("page")) || "1", 10) || 1);
    const perPage = Math.max(1, Math.min(100, parseInt((params && params.get("per_page")) || "25", 10) || 25));
    const total = allFiltered.length;
    const totalPages = Math.max(1, Math.ceil(total / perPage));
    const safePage = Math.min(page, totalPages);
    const items = allFiltered.slice((safePage - 1) * perPage, safePage * perPage);

    return {
      has_active_workbook: true,
      status_counts: statusCounts,
      conflict_count: conflictCount,
      facets: {
        organisations: Array.from(orgSet).sort(),
        sources: Array.from(sourceSet).sort(),
        update_types: Array.from(typeSet).sort(),
        assets: Array.from(assetMap.entries())
          .sort((a, b) => a[0].localeCompare(b[0]))
          .map(([asset_id, domain_or_subdomain]) => ({ asset_id, domain_or_subdomain })),
      },
      total,
      page: safePage,
      per_page: perPage,
      total_pages: totalPages,
      items,
    };
  }

  function handlePendingDetail(pendingId) {
    requireActiveWorkbook();
    const reviewerEmail = "demo.admin@demo.example";
    const item = store.pending.find((p) => p.id === pendingId);
    if (!item) throw httpError(404, "Pending update not found in the active workbook.");
    const cmp = _buildPendingComparison(item, reviewerEmail);
    const enriched = _enrichPendingMock(item, cmp);
    return {
      pending: enriched,
      comparison: cmp,
      competing_updates: cmp.competing_updates,
    };
  }

  function _isoDateValid(raw) {
    if (!raw || typeof raw !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(raw.trim())) return null;
    const d = new Date(`${raw.trim()}T00:00:00Z`);
    if (Number.isNaN(d.getTime()) || d.toISOString().slice(0, 10) !== raw.trim()) return null;
    return raw.trim();
  }

  function handleDomainRenewalSubmit(body) {
    requireActiveWorkbook();
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      throw httpError(400, "Request body must be a JSON object.");
    }
    const allowed = new Set([
      "asset_id", "proposed_expiry_date", "renewal_date", "domain_registrar", "renewal_cost",
      "currency", "domain_auto_renew", "transaction_reference", "evidence_reference", "remarks",
      "mark_renewal_in_progress", "confirm_independent_registration",
    ]);
    for (const k of Object.keys(body)) {
      if (!allowed.has(k)) throw httpError(400, `Unexpected or protected field rejected: ${k}.`);
    }
    const assetCode = String(body.asset_id || "").trim();
    const asset = store.assets.find((a) => a.asset_id === assetCode);
    if (!asset) throw httpError(404, `Asset '${assetCode}' not found in the active workbook.`);

    const isSub = Boolean(asset.parent_domain_name || String(asset.asset_type || "").toLowerCase().includes("subdomain"));
    if (isSub && !body.confirm_independent_registration) {
      throw httpError(400, `'${asset.domain_or_subdomain}' is recorded as a subdomain. Renew the parent root domain or explicitly confirm independent registration.`);
    }
    const proposedExpiry = _isoDateValid(body.proposed_expiry_date);
    if (!proposedExpiry) throw httpError(400, "Proposed expiry date must use YYYY-MM-DD format.");
    if (asset.domain_expiry_date && proposedExpiry <= asset.domain_expiry_date) {
      throw httpError(400, `Proposed new expiry date (${proposedExpiry}) must be later than current verified expiry (${asset.domain_expiry_date}).`);
    }
    const renewalDate = body.renewal_date ? _isoDateValid(body.renewal_date) : null;
    if (body.renewal_date && !renewalDate) throw httpError(400, "Renewal date must use YYYY-MM-DD format.");

    let costVal = null;
    if (body.renewal_cost !== undefined && body.renewal_cost !== null && String(body.renewal_cost).trim() !== "") {
      costVal = Number(body.renewal_cost);
      if (!Number.isFinite(costVal) || costVal < 0) throw httpError(400, "Renewal cost must be a non-negative number.");
    }

    const nextId = store.pending.reduce((m, p) => Math.max(m, p.id || 0), 0) + 1;
    const updId = `UPD-DR-${String(nextId).padStart(4, "0")}`;
    const item = {
      id: nextId,
      update_id: updId,
      target_asset_code: asset.asset_id,
      organisation: asset.organisation,
      hostname_or_domain: asset.domain_or_subdomain,
      source_channel: "WEB_DASHBOARD",
      sender_identity: "demo.admin@demo.example",
      submitted_by_email: "demo.admin@demo.example",
      update_type: "DOMAIN",
      field_name: "domain_expiry_date",
      previous_value: asset.domain_expiry_date || null,
      previous_expiry_date: asset.domain_expiry_date || null,
      proposed_value: proposedExpiry,
      parsed_renewal_start_date: renewalDate,
      parsed_expiry_date: proposedExpiry,
      proposed_registrar: body.domain_registrar ? String(body.domain_registrar).trim().slice(0, 200) : null,
      proposed_renewal_cost: costVal,
      proposed_currency: costVal !== null && body.currency ? String(body.currency).trim().toUpperCase().slice(0, 10) : null,
      proposed_auto_renew: body.domain_auto_renew ? String(body.domain_auto_renew).trim() : null,
      transaction_reference: body.transaction_reference ? String(body.transaction_reference).trim().slice(0, 120) : null,
      evidence_reference: body.evidence_reference ? String(body.evidence_reference).trim().slice(0, 500) : null,
      processing_status: "PENDING",
      notes: body.remarks ? String(body.remarks).trim().slice(0, 2000) : null,
      received_at_display: M.istDisplayOffset(0),
      expires_at_display: M.istDisplayOffset(10),
    };
    store.pending.unshift(item);

    if (body.mark_renewal_in_progress) {
      asset.domain_renewal_in_progress = true;
      if (renewalDate) asset.latest_domain_renewal_start_date = renewalDate;
    }

    store.auditEvents.unshift({
      timestamp_display: M.istDisplayOffset(0),
      actor_identity: "demo.admin@demo.example",
      action: "DOMAIN_RENEWAL_SUBMITTED",
      target_type: "PendingUpdate",
      target_id: updId,
      status: "SUCCESS",
      action_summary: `Submitted domain renewal for ${asset.asset_id} (${item.previous_expiry_date || "Unknown"} -> ${proposedExpiry})`,
      expires_at_display: M.istDisplayOffset(10),
    });

    return {
      pending: clone(item),
      domain_status: M.enrichAsset(asset).domain_status,
      message: `[DEMO / MOCK MODE] Domain renewal submitted (${updId}) as PENDING. Verified domain expiry date was not modified.`,
    };
  }

  function handleDomainRenewalHistory(params) {
    requireActiveWorkbook();
    const q = ((params && params.get("q")) || "").trim().toLowerCase();
    const assetCode = ((params && params.get("asset_id")) || "").trim();
    const allFiltered = store.renewals.filter((r) => {
      if (r.renewal_type !== "DOMAIN") return false;
      if (assetCode && r.asset_code !== assetCode) return false;
      if (q) {
        return [r.event_id, r.asset_code, r.hostname_or_root_domain, r.provider, r.related_update_code]
          .join(" ")
          .toLowerCase()
          .includes(q);
      }
      return true;
    });
    const page = Math.max(1, parseInt((params && params.get("page")) || "1", 10) || 1);
    const perPage = Math.max(1, Math.min(100, parseInt((params && params.get("per_page")) || "25", 10) || 25));
    const total = allFiltered.length;
    const totalPages = Math.max(1, Math.ceil(total / perPage));
    const safePage = Math.min(page, totalPages);
    const items = allFiltered.slice((safePage - 1) * perPage, safePage * perPage);
    return {
      has_active_workbook: true,
      renewal_type: "DOMAIN",
      items: clone(items),
      total,
      page: safePage,
      per_page: perPage,
      total_pages: totalPages,
      retention_days: M.RETENTION_DAYS,
    };
  }

  const OPEN_PENDING_STATUSES = new Set([
    "RECEIVED",
    "PARSED",
    "NEEDS_CLARIFICATION",
    "PENDING_CONFIRMATION",
    "PENDING",
  ]);

  function _isSelfApproval(item, reviewerEmail) {
    const rev = String(reviewerEmail || "").trim().toLowerCase();
    if (!rev) return false;
    const sub = String(item.submitted_by_email || "").trim().toLowerCase();
    const sender = String(item.sender_identity || "").trim().toLowerCase();
    return (Boolean(sub) && sub === rev) || (Boolean(sender) && sender === rev);
  }

  function _recomputeDomainInProgress(asset, finalizedPendingId) {
    if (!asset) return null;
    if (asset.domain_renewal_in_progress) {
      const otherOpen = store.pending.some(
        (p) =>
          p.id !== finalizedPendingId &&
          p.target_asset_code === asset.asset_id &&
          String(p.update_type || "").toUpperCase() === "DOMAIN" &&
          OPEN_PENDING_STATUSES.has(p.processing_status)
      );
      if (!otherOpen) {
        asset.domain_renewal_in_progress = false;
      }
    }
    const enriched = M.enrichAsset(asset);
    return {
      status: enriched.domain_status,
      days_remaining: enriched.domain_days_remaining,
      expiry_date: enriched.domain_expiry_date,
      urgency_warning: enriched.domain_urgency_warning,
    };
  }

  function handlePendingAction(pendingId, body) {
    requireActiveWorkbook();
    const item = store.pending.find((p) => p.id === pendingId);
    if (!item) throw httpError(404, "Pending update not found.");
    const action = String((body && body.action) || "").toUpperCase().trim();
    const reason = String((body && body.reason) || "").trim();
    const reviewerEmail = "demo.admin@demo.example";

    if (["APPLIED", "APPROVED", "REJECTED", "VERIFIED", "CANCELLED"].includes(item.processing_status)) {
      throw httpError(409, `This pending update is already finalized (${item.processing_status}).`);
    }

    if (action === "CANCEL") {
      if (String(item.update_type || "").toUpperCase() !== "DOMAIN") {
        throw httpError(400, "Only DOMAIN renewal submissions can be cancelled via this workflow.");
      }
      item.processing_status = "CANCELLED";
      item.cancelled_by_email = reviewerEmail;
      item.cancelled_at = M.istDisplayOffset(0);
      item.cancellation_reason = reason || "Cancelled by user (Demo).";
      const asset = store.assets.find((a) => a.asset_id === item.target_asset_code);
      const domainStatus = _recomputeDomainInProgress(asset, item.id);
      store.auditEvents.unshift({
        timestamp_display: M.istDisplayOffset(0),
        actor_identity: reviewerEmail,
        action: "DOMAIN_RENEWAL_CANCELLED",
        target_type: "PendingUpdate",
        target_id: item.update_id,
        status: "SUCCESS",
        action_summary: `Cancelled ${item.update_id} (Demo): ${item.cancellation_reason}`,
        expires_at_display: M.istDisplayOffset(10),
      });
      return {
        pending: clone(item),
        domain_status: domainStatus,
        message: `Cancelled ${item.update_id} (verified expiry date unchanged).`,
      };
    }

    if (action === "REJECT") {
      if (!reason) throw httpError(400, "Rejection reason is required.");
      item.processing_status = "REJECTED";
      item.rejection_reason = reason;
      item.reviewer_email = reviewerEmail;
      item.confirmation_timestamp = M.istDisplayOffset(0);
      const asset = store.assets.find((a) => a.asset_id === item.target_asset_code);
      const isDomain = String(item.update_type || "").toUpperCase() === "DOMAIN";
      const domainStatus = isDomain ? _recomputeDomainInProgress(asset, item.id) : null;
      store.auditEvents.unshift({
        timestamp_display: M.istDisplayOffset(0),
        actor_identity: reviewerEmail,
        action: isDomain ? "DOMAIN_RENEWAL_REJECTED" : "PENDING_REJECTED",
        target_type: "PendingUpdate",
        target_id: item.update_id,
        status: "SUCCESS",
        action_summary: `Rejected ${item.update_id} (Demo): ${reason}`,
        expires_at_display: M.istDisplayOffset(10),
      });
      return {
        pending: clone(item),
        domain_status: domainStatus,
        message: `Rejected ${item.update_id} (in-memory demo state; verified expiry date preserved).`,
      };
    }

    if (action === "CLARIFY") {
      item.processing_status = "NEEDS_CLARIFICATION";
      item.rejection_reason = reason || "Clarification requested by administrator.";
      return { pending: clone(item), message: `Saved clarification request for ${item.update_id} (in-memory demo state).` };
    }

    if (action === "APPROVE") {
      const updType = String(item.update_type || "").toUpperCase().trim();
      const fieldNorm = String(item.field_name || "").toLowerCase().trim();
      if (_isSelfApproval(item, reviewerEmail)) {
        throw httpError(
          403,
          updType === "DOMAIN"
            ? "You cannot approve your own domain renewal submission. Another authorised reviewer must approve it."
            : "You cannot approve your own pending update. Another authorised reviewer must approve it."
        );
      }
      const DOMAIN_ALLOWED = new Set(["domain_expiry_date", "domain_registrar", "dns_provider", "domain_auto_renew", "domain_renewal_in_progress", "latest_domain_renewal_start_date"]);
      const SSL_ALLOWED = new Set(["ssl_expiry_date", "ssl_provider", "ssl_issuer", "ssl_hostname", "ssl_type", "ssl_auto_renew", "ssl_renewal_in_progress", "ssl_issue_date"]);
      const WEBSITE_ALLOWED = new Set(["website_url", "website_status", "hosting_provider", "website_system"]);

      const asset = store.assets.find((a) => a.asset_id === item.target_asset_code);
      let domainStatus = null;
      if (asset) {
        if (fieldNorm === "original_domain_purchase_date") {
          throw httpError(400, "Original domain purchase date is immutable and cannot be modified.");
        }
        if (updType === "DOMAIN" && fieldNorm && !DOMAIN_ALLOWED.has(fieldNorm)) {
          throw httpError(400, `Unrecognized domain field '${item.field_name}'. No asset value was modified.`);
        }
        if (updType === "SSL" && fieldNorm && !SSL_ALLOWED.has(fieldNorm)) {
          throw httpError(400, `Unrecognized SSL field '${item.field_name}'. No asset value was modified.`);
        }
        if (updType === "WEBSITE" && fieldNorm && !WEBSITE_ALLOWED.has(fieldNorm)) {
          throw httpError(400, `Unrecognized website field '${item.field_name}'. No asset value was modified.`);
        }

        const preCmp = _buildPendingComparison(item, reviewerEmail);
        if (!preCmp.is_field_allowed) {
          throw httpError(400, preCmp.approval_block_reason || "Field is not permitted for this update type.");
        }
        if (preCmp.is_blank_incoming) {
          throw httpError(400, "Incoming proposed value is blank; verified current record value was preserved.");
        }

        const recordedPrev = item.previous_expiry_date || (
          item.previous_value && /^\d{4}-\d{2}-\d{2}$/.test(String(item.previous_value)) ? item.previous_value : null
        );
        const prevWasEmpty = !item.previous_expiry_date && ["not recorded", "unknown"].includes(String(item.previous_value || "").toLowerCase().trim());

        if (updType === "DOMAIN" && (!fieldNorm || fieldNorm === "domain_expiry_date") && recordedPrev && asset.domain_expiry_date !== recordedPrev) {
          throw httpError(409, `Conflict: current verified domain expiry (${asset.domain_expiry_date || "Unknown"}) no longer matches submission snapshot (${recordedPrev}).`);
        }
        if (updType === "SSL" && (!fieldNorm || fieldNorm === "ssl_expiry_date")) {
          if (recordedPrev && asset.ssl_expiry_date !== recordedPrev) {
            throw httpError(409, `Conflict: current verified SSL expiry (${asset.ssl_expiry_date || "Unknown"}) no longer matches submission snapshot (${recordedPrev}).`);
          }
          if (prevWasEmpty && asset.ssl_expiry_date) {
            throw httpError(409, `Conflict: current verified SSL expiry (${asset.ssl_expiry_date}) was updated after this observation was queued.`);
          }
        } else if (preCmp.is_stale_conflict && !preCmp.is_immutable_field) {
          throw httpError(409, preCmp.stale_conflict_reason || "Conflict with current verified record.");
        }

        const prevVal = asset[fieldNorm] || "";
        const nextVal = item.parsed_expiry_date || item.proposed_value;
        if (fieldNorm && nextVal) {
          asset[fieldNorm] = nextVal;
          if (updType === "DOMAIN" && fieldNorm === "domain_expiry_date") {
            asset.domain_renewal_in_progress = false;
            if (item.parsed_renewal_start_date) asset.latest_domain_renewal_start_date = item.parsed_renewal_start_date;
            if (item.proposed_registrar) asset.domain_registrar = item.proposed_registrar;
            if (item.proposed_auto_renew) asset.domain_auto_renew = item.proposed_auto_renew;
          }
          if (updType === "SSL" && fieldNorm === "ssl_expiry_date") {
            asset.ssl_renewal_in_progress = false;
            asset.ssl_verification_status = "Verified";
            if (item.parsed_renewal_start_date) asset.ssl_issue_date = item.parsed_renewal_start_date;
            const extra = item.extra_fields_json || {};
            if (item.source_channel === "SSL_READER" && extra) {
              if (extra.observed_issuer) asset.ssl_issuer = extra.observed_issuer;
              if (extra.observed_subject) asset.ssl_subject = extra.observed_subject;
              if (extra.observed_serial_number) asset.ssl_serial_number = extra.observed_serial_number;
              if (extra.observed_fingerprint) asset.ssl_fingerprint = extra.observed_fingerprint;
              if (Array.isArray(extra.observed_san_names)) asset.ssl_san_names = extra.observed_san_names.join(", ");
            }
          }
        }
        if ((updType === "DOMAIN" || updType === "SSL") && item.parsed_expiry_date) {
          _mockCancelOldCycleReminders(asset.asset_id, updType, item.parsed_expiry_date);
          const evId = `REN-2026-0${store.nextRenewalSeq++}`;
          store.renewals.unshift({
            event_id: evId,
            asset_code: asset.asset_id,
            hostname_or_root_domain: asset.domain_or_subdomain,
            renewal_type: updType,
            effective_renewal_date: item.parsed_renewal_start_date || M.isoDateOffset(0),
            previous_expiry_date: prevVal || "Not recorded",
            new_expiry_date: item.parsed_expiry_date,
            provider: item.proposed_registrar || (updType === "SSL" ? asset.ssl_provider : asset.domain_registrar),
            source_channel: item.source_channel,
            verification_method: "Reviewer Approval (Demo)",
            related_update_code: item.update_id,
            approved_by_email: reviewerEmail,
            invoice_reference: item.transaction_reference || item.evidence_reference || null,
            renewal_cost: item.proposed_renewal_cost !== undefined ? item.proposed_renewal_cost : null,
            currency: item.proposed_currency || "INR",
            expires_at_display: M.istDisplayOffset(10),
          });
        }
        const enriched = M.enrichAsset(asset);
        domainStatus = {
          status: enriched.domain_status,
          days_remaining: enriched.domain_days_remaining,
          expiry_date: enriched.domain_expiry_date,
          urgency_warning: enriched.domain_urgency_warning,
        };
      }
      item.processing_status = updType === "DOMAIN" ? "APPROVED" : "APPLIED";
      item.reviewer_email = reviewerEmail;
      item.confirmation_timestamp = M.istDisplayOffset(0);
      store.auditEvents.unshift({
        timestamp_display: M.istDisplayOffset(0),
        actor_identity: reviewerEmail,
        action: updType === "DOMAIN" ? "DOMAIN_RENEWAL_APPROVED" : "PENDING_APPROVED_APPLIED",
        target_type: "PendingUpdate",
        target_id: item.update_id,
        status: "SUCCESS",
        action_summary: `Approved ${item.update_id} (${updType} only; original purchase date preserved).`,
        expires_at_display: M.istDisplayOffset(10),
      });
      return {
        pending: clone(item),
        domain_status: domainStatus,
        message: `Approved & applied ${item.update_id} to targeted ${updType} field (in-memory demo state).`,
      };
    }

    throw httpError(400, "Unsupported action.");
  }

  function handleRenewals(params) {
    requireActiveWorkbook();
    const counts = {
      all: store.renewals.length,
      domain: store.renewals.filter((r) => r.renewal_type === "DOMAIN").length,
      ssl: store.renewals.filter((r) => r.renewal_type === "SSL").length,
    };
    const q = (params.get("q") || "").trim().toLowerCase();
    const type = params.get("renewal_type") || "";
    const dir = params.get("dir") || "desc";

    const allFiltered = store.renewals.filter((r) => {
      if (type && r.renewal_type !== type) return false;
      if (q) {
        const hay = [r.event_id, r.asset_code, r.hostname_or_root_domain, r.provider, r.source_channel, r.related_update_code]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    allFiltered.sort((a, b) => {
      const cmp = String(a.effective_renewal_date).localeCompare(String(b.effective_renewal_date));
      return dir === "asc" ? cmp : -cmp;
    });

    const page = Math.max(1, parseInt((params && params.get("page")) || "1", 10) || 1);
    const perPage = Math.max(1, Math.min(100, parseInt((params && params.get("per_page")) || "25", 10) || 25));
    const total = allFiltered.length;
    const totalPages = Math.max(1, Math.ceil(total / perPage));
    const safePage = Math.min(page, totalPages);
    const items = allFiltered.slice((safePage - 1) * perPage, safePage * perPage);

    return {
      counts,
      total,
      page: safePage,
      per_page: perPage,
      total_pages: totalPages,
      items: clone(items),
    };
  }

  function handleNotifications(params) {
    const counts = { SENT: 0, DELIVERED: 0, PENDING: 0, FAILED: 0, CANCELLED: 0 };
    store.notifications.forEach((n) => {
      counts[n.delivery_status] = (counts[n.delivery_status] || 0) + 1;
    });
    const unreadCount = counts.PENDING + counts.FAILED;

    const sched = _mockSchedulerSnapshot();
    const gm = store.gmailState || {};
    const emailConfigured = gm.status === "CONNECTED" && Boolean(gm.email_delivery_enabled);
    const pushSnap = _mockPushStatusPayload();
    const summaryObj = {
      is_demo: true,
      counts,
      unread_count: unreadCount,
      scheduler_configured: Boolean(sched.scheduler_enabled),
      scheduler_state: sched.worker_state,
      email_configured: emailConfigured,
      gmail_status: gm.status || "NOT_CONFIGURED",
      push_configured: pushSnap.configured,
      push_status: pushSnap.status,
      sms_whatsapp_configured: false,
    };
    if (params.get("summary_only") === "1") {
      return { summary: summaryObj };
    }

    const st = params.get("status") || "";
    const ch = params.get("channel") || "";
    const items = store.notifications.filter((n) => {
      if (st && n.delivery_status !== st) return false;
      if (ch && n.channel !== ch) return false;
      return true;
    });

    return { summary: summaryObj, items: clone(items) };
  }

  function handleAudit(params) {
    const tab = params.get("tab") || "audit";
    const q = (params.get("q") || "").trim().toLowerCase();

    if (tab === "conversations") {
      const items = store.conversations.filter((c) => {
        if (!q) return true;
        return [c.contact_name, c.contact_email, c.message_content, c.processing_status]
          .join(" ")
          .toLowerCase()
          .includes(q);
      });
      return { items: clone(items) };
    }

    const items = store.auditEvents.filter((a) => {
      if (!q) return true;
      return [a.actor_identity, a.action, a.target_type, a.target_id, a.action_summary]
        .join(" ")
        .toLowerCase()
        .includes(q);
    });
    return { items: clone(items) };
  }

  function handleWorkbookPreview(wbId) {
    const wb = store.uploadHistory.find((w) => w.id === wbId) || store.activeWorkbook;
    if (!wb) throw httpError(404, "Workbook not found.");
    return {
      workbook: clone(wb),
      validation: {
        valid_counts: clone(wb.row_counts),
        invalid_counts: { current: 0, pending: 0, renewals: 0 },
        errors: [],
        duplicates: [],
        warnings: [
          { sheet: "Info", message: "DEMO / MOCK DATA preview: Excel binary parsing runs in Python openpyxl on the real Flask backend." },
        ],
        missing_info: [
          { sheet: "Current", row: 6, asset_id: "AST-1005", message: "SSL expiry date is empty — status correctly remains Unknown." },
          { sheet: "Current", row: 7, asset_id: "AST-1006", message: "Domain expiry date is empty — status correctly remains Unknown." },
        ],
      },
      sample_rows: {
        current: clone(store.assets.slice(0, 6)),
        pending: clone(store.pending.slice(0, 6)),
        renewals: clone(store.renewals.slice(0, 6)),
      },
    };
  }

  function handleContactsRequest(method, path, body) {
    if (method === "GET" && path === "/api/contacts") {
      return {
        delivery_status: {
          email_provider_configured: false,
          sms_provider_configured: false,
        },
        total: store.contacts.length,
        items: store.contacts.map(M.enrichContact),
      };
    }

    if (method === "POST" && path === "/api/contacts") {
      const name = ((body && body.contact_name) || "").trim();
      const email = ((body && body.email_address) || "").trim();
      const phone = ((body && body.phone_number) || "").trim();
      if (!name) throw httpError(400, "Contact name is required.");
      if (!email && !phone) throw httpError(400, "Provide at least an email address or phone number.");
      const rec = {
        id: store.nextContactId++,
        contact_name: name,
        email_address: email,
        phone_number: phone,
        pending_email: "",
        pending_phone: "",
        role: (body && body.role) || "NOTIFY_ONLY",
        email_verified: false,
        phone_verified: false,
        is_active: true,
        email_notifications_enabled: Boolean(body && body.email_notifications_enabled === true),
        asset_scope_mode: (body && body.asset_scope_mode) || "ASSIGNED_ONLY",
        assigned_assets: [],
        expires_at_display: M.istDisplayOffset(10),
        challenges: [],
      };
      store.contacts.unshift(rec);
      return { contact: M.enrichContact(rec) };
    }

    const match = path.match(/^\/api\/contacts\/(\d+)(?:\/(.*))?$/);
    if (!match) return null;
    const id = parseInt(match[1], 10);
    const sub = match[2] || "";
    const contact = store.contacts.find((c) => c.id === id);
    if (!contact) throw httpError(404, "Contact not found.");

    if (method === "GET" && sub === "") {
      return { contact: M.enrichContact(contact), challenges: clone(contact.challenges || []) };
    }
    if (method === "PATCH" && sub === "") {
      if (body.contact_name) contact.contact_name = body.contact_name.trim();
      if (body.role) contact.role = body.role;
      if (body.asset_scope_mode) contact.asset_scope_mode = body.asset_scope_mode;
      if (typeof body.email_notifications_enabled === "boolean") {
        contact.email_notifications_enabled = body.email_notifications_enabled;
      }
      if (!contact.email_verified && body.email_address !== undefined) contact.email_address = body.email_address;
      if (!contact.phone_verified && body.phone_number !== undefined) contact.phone_number = body.phone_number;
      return { contact: M.enrichContact(contact) };
    }
    if (method === "POST" && sub === "assets") {
      contact.asset_scope_mode = body.asset_scope_mode || "ASSIGNED_ONLY";
      contact.assigned_assets = contact.asset_scope_mode === "ALL" ? [] : Array.from(body.assigned_assets || []);
      return { contact: M.enrichContact(contact) };
    }
    if (method === "POST" && sub === "disable") {
      if (!body.confirmed) throw httpError(400, "Confirmation checkbox is required.");
      contact.is_active = false;
      contact.challenges.forEach((ch) => {
        if (ch.status === "PENDING") ch.status = "INVALIDATED";
      });
      return { contact: M.enrichContact(contact) };
    }
    if (method === "POST" && sub === "enable") {
      contact.is_active = true;
      return { contact: M.enrichContact(contact) };
    }
    if (method === "POST" && sub === "verify/request") {
      const channel = (body.channel || "").toUpperCase();
      const repl = (body.replacement_value || "").trim();
      const target = repl || (channel === "EMAIL" ? contact.email_address : contact.phone_number);
      if (!target) throw httpError(400, `No ${channel.toLowerCase()} identity available to verify.`);
      if (repl && channel === "EMAIL") contact.pending_email = repl;
      if (repl && channel === "PHONE") contact.pending_phone = repl;
      contact.challenges.unshift({
        channel,
        purpose: repl ? "REPLACE_IDENTITY" : "INITIAL_VERIFY",
        target_identity: target,
        delivery_status: "NOT_CONFIGURED",
        status: "PENDING",
        attempt_count: 0,
        max_attempts: 5,
        challenge_expires_at_display: M.istDisplayOffset(0, 23, 59),
      });
      return {
        delivery_configured: false,
        message: `${channel} verification challenge recorded in memory, but outbound delivery provider is Not Configured (Preview Mode — no tokens/OTPs generated or sent).`,
      };
    }
    if (method === "POST" && sub === "verify/phone") {
      throw httpError(
        400,
        "Phone OTP delivery is not configured in Preview Mode. Verification cannot be completed without a real SMS provider challenge."
      );
    }
    if (method === "GET" && sub === "activity") {
      const logs = store.auditEvents.filter(
        (a) => a.target_type === "AuthorisedContact" && String(a.target_id) === String(contact.id)
      );
      return { items: clone(logs) };
    }
    return null;
  }

  async function mockRequest(method, rawUrl, body) {
    // Minimal async yield to simulate network realism without lag
    await new Promise((resolve) => setTimeout(resolve, 45));
    const url = new URL(rawUrl, global.location.origin);
    const path = url.pathname;
    const params = url.searchParams;

    if (method === "GET" && path === "/api/dashboard/overview") return handleOverview();
    if (method === "GET" && path === "/api/assets") return handleAssetsList(params);
    if (method === "GET" && path.startsWith("/api/assets/")) {
      requireActiveWorkbook();
      const code = decodeURIComponent(path.replace("/api/assets/", ""));
      const asset = store.assets.find((a) => a.asset_id === code);
      if (!asset) throw httpError(404, `Asset ${code} not found.`);
      return { asset: M.enrichAsset(asset) };
    }
    if (method === "GET" && path === "/api/domains") return handleDomains(params);
    if (method === "GET" && path === "/api/domain-renewals/pending") {
      const fwd = new URLSearchParams({
        update_type: "DOMAIN",
        status: params.get("status") || "",
        q: params.get("q") || "",
        page: params.get("page") || "1",
        per_page: params.get("per_page") || "25",
      });
      return handlePendingList(fwd);
    }
    if (method === "GET" && path === "/api/domain-renewals/history") return handleDomainRenewalHistory(params);
    if (method === "POST" && path === "/api/domain-renewals") return handleDomainRenewalSubmit(body);
    const drAct = path.match(/^\/api\/domain-renewals\/(\d+)\/(approve|reject|cancel)$/);
    if (method === "POST" && drAct) {
      const targetId = parseInt(drAct[1], 10);
      const actName = drAct[2].toUpperCase();
      const targetItem = store.pending.find((p) => p.id === targetId);
      if (!targetItem) throw httpError(404, "Pending domain renewal not found in the active workbook.");
      if ((actName === "APPROVE" || actName === "REJECT") && String(targetItem.update_type || "").toUpperCase() !== "DOMAIN") {
        throw httpError(400, `Only DOMAIN renewal submissions can be ${actName.toLowerCase()}ed via this workflow.`);
      }
      return handlePendingAction(targetId, { action: actName, reason: body && body.reason });
    }
    const drDetail = path.match(/^\/api\/domain-renewals\/(\d+)$/);
    if (method === "GET" && drDetail) {
      const item = store.pending.find((p) => p.id === parseInt(drDetail[1], 10) && p.update_type === "DOMAIN");
      if (!item) throw httpError(404, "Domain renewal submission not found.");
      return { pending: clone(item) };
    }
    if (method === "GET" && path === "/api/ssl") return handleSsl(params);
    const sslInspectMatch = path.match(/^\/api\/ssl\/([^/]+)\/inspect$/);
    if (method === "POST" && sslInspectMatch) {
      return handleSslInspect(decodeURIComponent(sslInspectMatch[1]));
    }
    const sslLogsMatch = path.match(/^\/api\/ssl\/([^/]+)\/logs$/);
    if (method === "GET" && sslLogsMatch) {
      return handleSslAssetLogs(decodeURIComponent(sslLogsMatch[1]));
    }
    if (method === "GET" && path === "/api/pending") return handlePendingList(params);
    const pendingDetailMatch = path.match(/^\/api\/pending\/(\d+)$/);
    if (method === "GET" && pendingDetailMatch) return handlePendingDetail(parseInt(pendingDetailMatch[1], 10));
    const pendingAct = path.match(/^\/api\/pending\/(\d+)\/action$/);
    if (method === "POST" && pendingAct) return handlePendingAction(parseInt(pendingAct[1], 10), body);
    if (method === "GET" && path === "/api/renewals") return handleRenewals(params);
    if (method === "GET" && path === "/api/notifications") return handleNotifications(params);
    if (method === "GET" && path === "/api/audit") return handleAudit(params);
    if (method === "GET" && path === "/api/monitoring/status") return _mockSchedulerSnapshot();
    if (method === "GET" && path === "/api/monitoring/runs") {
      requireActiveWorkbook();
      return {
        has_active_workbook: true,
        scheduler: _mockSchedulerSnapshot(),
        runs: clone(store.monitoringRuns || []),
      };
    }
    const monRunDetail = path.match(/^\/api\/monitoring\/runs\/([^/]+)$/);
    if (method === "GET" && monRunDetail) {
      requireActiveWorkbook();
      const targetRunId = decodeURIComponent(monRunDetail[1]);
      const found = (store.monitoringRuns || []).find((r) => r.run_id === targetRunId);
      if (!found) throw httpError(404, `Monitoring run '${targetRunId}' not found.`);
      return {
        run: clone(found),
        logs: clone(store.monitoringLogs.filter((l) => l.run_id === targetRunId)),
      };
    }
    if (method === "POST" && path === "/api/monitoring/run") return handleMonitoringRunMock(body);
    if (method === "GET" && path === "/api/gmail/status") {
      return _mockGmailStatusPayload();
    }
    if (method === "POST" && path === "/api/gmail/oauth/start") {
      if (body !== undefined && body !== null) {
        if (typeof body !== "object" || Array.isArray(body)) {
          throw httpError(400, "Request body must be an empty JSON object.", { code: "INVALID_BODY" });
        }
        const extra = Object.keys(body);
        if (extra.length > 0) {
          throw httpError(400, `Unexpected field(s) rejected: ${extra.sort().join(", ")}.`, { code: "UNEXPECTED_FIELD" });
        }
      }
      return {
        is_demo: true,
        oauth_configured: false,
        authorization_url: null,
        message: "DEMO / MOCK DATA: Real Google OAuth 2.0 is disabled in static Preview mode. Configure GMAIL_OAUTH_* variables on the Python Flask backend to connect a real account.",
      };
    }
    if (method === "POST" && path === "/api/gmail/disconnect") {
      if (body !== undefined && body !== null) {
        if (typeof body !== "object" || Array.isArray(body)) {
          throw httpError(400, "Request body must be an empty JSON object.", { code: "INVALID_BODY" });
        }
        const extra = Object.keys(body);
        if (extra.length > 0) {
          throw httpError(400, `Unexpected field(s) rejected: ${extra.sort().join(", ")}.`, { code: "UNEXPECTED_FIELD" });
        }
      }
      store.gmailState.status = "DISCONNECTED";
      store.gmailState.connected_email = null;
      store.gmailState.email_delivery_enabled = false;
      store.gmailState.last_checked_at_display = M.istDisplayOffset(0);
      return _mockGmailStatusPayload();
    }
    if (method === "PATCH" && path === "/api/gmail/config") {
      if (!body || typeof body !== "object" || Array.isArray(body)) {
        throw httpError(400, "Request body must be a JSON object.", { code: "INVALID_BODY" });
      }
      const allowed = new Set(["email_delivery_enabled"]);
      const extra = Object.keys(body).filter((k) => !allowed.has(k));
      if (extra.length > 0) {
        throw httpError(400, `Unexpected field(s) rejected: ${extra.sort().join(", ")}.`, { code: "UNEXPECTED_FIELD" });
      }
      if (typeof body.email_delivery_enabled !== "boolean") {
        throw httpError(400, "email_delivery_enabled must be a boolean.", { code: "INVALID_FIELD" });
      }
      if (body.email_delivery_enabled && store.gmailState.status !== "CONNECTED") {
        throw httpError(409, "Cannot enable email delivery while Gmail is not connected.", { code: "GMAIL_NOT_CONNECTED" });
      }
      store.gmailState.email_delivery_enabled = body.email_delivery_enabled;
      store.gmailState.last_checked_at_display = M.istDisplayOffset(0);
      return _mockGmailStatusPayload();
    }
    if (method === "POST" && path === "/api/gmail/oauth/start-incoming") {
      return {
        is_demo: true,
        oauth_configured: false,
        authorization_url: null,
        requested_scopes: [
          "https://www.googleapis.com/auth/gmail.send",
          "https://www.googleapis.com/auth/gmail.readonly",
        ],
        message: "DEMO / MOCK DATA: Read-only incoming Gmail OAuth reconnect is disabled in static Preview mode.",
      };
    }
    if (method === "PATCH" && path === "/api/gmail/incoming-config") {
      if (!body || typeof body !== "object" || typeof body.incoming_reply_enabled !== "boolean") {
        throw httpError(400, "incoming_reply_enabled must be a boolean.", { code: "INVALID_BODY" });
      }
      if (body.incoming_reply_enabled && !store.gmailState.incoming_read_scope_granted) {
        throw httpError(409, "DEMO: Reconnect with explicit gmail.readonly scope before enabling incoming polling.", {
          code: "INCOMING_SCOPE_REQUIRED",
        });
      }
      store.gmailState.incoming_reply_enabled = body.incoming_reply_enabled;
      return _mockGmailStatusPayload();
    }
    if (method === "GET" && path === "/api/renewal-agent/cases") {
      const sf = (params.get("status") || "").trim().toUpperCase();
      let items = store.renewalVerificationCases || [];
      if (sf === "REJECTED_OR_CORRECTED") {
        items = items.filter((c) =>
          ["CLAIM_REJECTED", "CLAIM_CORRECTED", "DUPLICATE_CLAIM"].includes(c.verification_status)
        );
      } else if (sf) {
        items = items.filter((c) => c.verification_status === sf);
      }
      return { is_demo: true, items: clone(items), total: items.length, can_manage: true };
    }
    const verDetailMatch = path.match(/^\/api\/renewal-agent\/cases\/(\d+)$/);
    if (method === "GET" && verDetailMatch) {
      const targetId = parseInt(verDetailMatch[1], 10);
      const found = (store.renewalVerificationCases || []).find((c) => c.id === targetId);
      if (!found) throw httpError(404, "Verification case not found.");
      return { is_demo: true, case: clone(found) };
    }
    if (method === "GET" && path === "/api/gmail/deliveries") {
      const filterStatus = (params.get("status") || "").trim().toUpperCase();
      const all = store.emailDeliveries || [];
      const items = filterStatus ? all.filter((d) => d.delivery_status === filterStatus) : all;
      return {
        is_demo: true,
        counts: _mockEmailDeliveryCounts(),
        worker: clone(store.emailWorkerState || {}),
        items: clone(items),
      };
    }
    const gmailRetryMatch = path.match(/^\/api\/gmail\/deliveries\/(\d+)\/retry$/);
    if (method === "POST" && gmailRetryMatch) {
      const targetId = parseInt(gmailRetryMatch[1], 10);
      if (body !== undefined && body !== null) {
        if (typeof body !== "object" || Array.isArray(body)) {
          throw httpError(400, "Request body must be a JSON object.", { code: "INVALID_BODY" });
        }
        const allowed = new Set(["acknowledge_duplicate_risk"]);
        const extra = Object.keys(body).filter((k) => !allowed.has(k));
        if (extra.length > 0) {
          throw httpError(
            400,
            `Unexpected field(s) rejected (${extra.sort().join(", ")}). Arbitrary recipient overrides are not permitted.`,
            { code: "UNEXPECTED_FIELD" }
          );
        }
      }
      const rec = (store.emailDeliveries || []).find((d) => d.id === targetId);
      if (!rec) throw httpError(404, `Email delivery #${targetId} not found.`);
      if (!["FAILED", "RETRY"].includes(rec.delivery_status)) {
        throw httpError(409, `Delivery #${targetId} in state ${rec.delivery_status} cannot be retried.`, { code: "INVALID_STATE" });
      }
      if (rec.uncertain_outcome && !(body && body.acknowledge_duplicate_risk === true)) {
        throw httpError(
          409,
          "Previous send attempt had an uncertain outcome. Confirm acknowledge_duplicate_risk=true to queue a manual retry.",
          { code: "UNCERTAIN_OUTCOME_ACK_REQUIRED" }
        );
      }
      rec.delivery_status = "RETRY";
      rec.uncertain_outcome = false;
      rec.error_summary = "[DEMO] Queued for manual retry (no real email sent in Preview mode).";
      rec.completed_at_display = null;
      return { delivery: clone(rec), is_demo: true };
    }
    if (method === "GET" && path === "/api/push/config") {
      const snap = _mockPushStatusPayload();
      return {
        is_demo: true,
        configured: false,
        ready: false,
        https_ok: true,
        pywebpush_installed: false,
        public_key: null,
        reason: snap.reason,
        status: snap.status,
      };
    }
    if (method === "GET" && path === "/api/push/status") {
      return _mockPushStatusPayload();
    }
    if (method === "GET" && path === "/api/push/subscriptions") {
      return {
        is_demo: true,
        items: clone(store.pushSubscriptions || []),
        total: (store.pushSubscriptions || []).length,
      };
    }
    if (method === "POST" && path === "/api/push/subscriptions") {
      const devLabel = (body && body.device_label) ? `${String(body.device_label).slice(0, 80)} (DEMO)` : "Browser Device (DEMO)";
      const sub = {
        id: store.nextPushSubId++,
        is_demo: true,
        device_label: devLabel,
        browser_name: (body && body.browser_name) || "Browser",
        platform_label: (body && body.platform_label) || "Desktop",
        endpoint_fingerprint: `demo${String(store.nextPushSubId).padStart(8, "0")}`,
        permission_state: "GRANTED",
        status: "ACTIVE",
        is_enabled: true,
        last_success_at_display: null,
        expires_at_display: M.istDisplayOffset(10, 9, 0),
      };
      store.pushState.configured = true;
      store.pushState.mock_permission_state = "GRANTED";
      store.pushSubscriptions.unshift(sub);
      return { subscription: clone(sub), created: true, is_demo: true };
    }
    const pushSubMatch = path.match(/^\/api\/push\/subscriptions\/(\d+)$/);
    if (pushSubMatch && method === "PATCH") {
      const targetId = parseInt(pushSubMatch[1], 10);
      const sub = (store.pushSubscriptions || []).find((s) => s.id === targetId);
      if (!sub) throw httpError(404, "Demo push subscription not found.");
      if (!body || typeof body.is_enabled !== "boolean") {
        throw httpError(400, "is_enabled must be a boolean.");
      }
      sub.is_enabled = body.is_enabled;
      if (sub.status !== "EXPIRED") sub.status = body.is_enabled ? "ACTIVE" : "DISABLED";
      return { subscription: clone(sub), is_demo: true };
    }
    if (pushSubMatch && method === "DELETE") {
      const targetId = parseInt(pushSubMatch[1], 10);
      const idx = (store.pushSubscriptions || []).findIndex((s) => s.id === targetId);
      if (idx === -1) throw httpError(404, "Demo push subscription not found.");
      store.pushSubscriptions.splice(idx, 1);
      return { deleted: true, id: targetId, is_demo: true };
    }
    if (method === "GET" && path === "/api/push/deliveries") {
      const filterStatus = (params.get("status") || "").trim().toUpperCase();
      const all = store.pushDeliveries || [];
      const items = filterStatus ? all.filter((d) => d.delivery_status === filterStatus) : all;
      return {
        is_demo: true,
        counts: _mockPushDeliveryCounts(),
        items: clone(items),
        can_retry: true,
      };
    }
    const pushRetryMatch = path.match(/^\/api\/push\/deliveries\/(\d+)\/retry$/);
    if (method === "POST" && pushRetryMatch) {
      const targetId = parseInt(pushRetryMatch[1], 10);
      const rec = (store.pushDeliveries || []).find((d) => d.id === targetId);
      if (!rec) throw httpError(404, `Demo push delivery #${targetId} not found.`);
      if (!["FAILED", "RETRY"].includes(rec.delivery_status)) {
        throw httpError(409, `Push delivery #${targetId} in state ${rec.delivery_status} cannot be retried.`);
      }
      rec.delivery_status = "RETRY";
      rec.uncertain_outcome = false;
      rec.error_summary = "[DEMO] Queued for manual retry (no real push sent in Preview mode).";
      return { delivery: clone(rec), is_demo: true };
    }
    if (method === "GET" && path === "/api/settings") {
      const sched = _mockSchedulerSnapshot();
      const gm = store.gmailState || {};
      const pushSnap = _mockPushStatusPayload();
      const gmBadge =
        gm.status === "CONNECTED" && gm.email_delivery_enabled
          ? "Connected · Enabled (DEMO)"
          : gm.status === "CONNECTED"
            ? "Connected · Paused (DEMO)"
            : gm.status === "REVOKED"
              ? "Revoked · Reconnect (DEMO)"
              : gm.status === "DISCONNECTED"
                ? "Disconnected (DEMO)"
                : "Not configured";
      const pushBadge =
        pushSnap.status === "CONNECTED"
          ? "Connected · Simulated (DEMO)"
          : pushSnap.status === "DISABLED"
            ? "Disabled (DEMO)"
            : pushSnap.status === "PERMISSION_DENIED"
              ? "Permission denied (DEMO)"
              : pushSnap.status === "EXPIRED"
                ? "Expired (DEMO)"
                : "Not configured";
      return {
        settings: {
          expiry_warning_threshold_days: M.THRESHOLD_DAYS,
          retention_period_days: M.RETENTION_DAYS,
          default_timezone: "Asia/Kolkata",
          daily_monitoring_time: "09:00",
          workbook_active_state: store.hasActiveWorkbook ? "ACTIVE_WORKBOOK_READY" : "NO_ACTIVE_WORKBOOK",
        },
        scheduler: sched,
        gmail: clone(gm),
        push: pushSnap,
        integrations: {
          ssl_active_scanning: "Simulated Exact-Host (Preview)",
          background_scheduler: _mockSchedulerBadgeText(sched),
          gmail_oauth: gmBadge,
          web_push: pushBadge,
          whatsapp_sms: "Not configured",
          gemini_ai: "Not configured",
          automated_backups: "Not configured",
        },
        retention: {
          retained_counts: retainedCounts(),
          physical_erasure_note:
            "DEMO / MOCK DATA MODE: Live SQLite VACUUM and disk erasure require the Python Flask backend. In production, every record and backup expires after 10 days UTC.",
        },
      };
    }
    if (method === "POST" && path === "/api/retention/purge") {
      return {
        purged: {
          workbooks_purged: 0,
          users_purged: 0,
          assets_purged: 0,
          pending_purged: 0,
          renewals_purged: 0,
          contacts_purged: 0,
          conversations_purged: 0,
          notifications_purged: 0,
          email_deliveries_purged: 0,
          gmail_oauth_states_purged: 0,
          gmail_integrations_purged: 0,
          push_deliveries_purged: 0,
          push_subscriptions_purged: 0,
          monitoring_purged: 0,
          audit_purged: 0,
          files_removed: 0,
        },
      };
    }
    if (method === "GET" && path === "/api/workbooks/guard-check") {
      requireActiveWorkbook();
      return { ok: true };
    }
    if (method === "GET" && path === "/api/workbooks/status") {
      return buildWorkbookSnapshot();
    }
    if (method === "DELETE" && path === "/api/workbooks/active") {
      store.hasActiveWorkbook = false;
      if (store.activeWorkbook) store.activeWorkbook.is_active = false;
      if (store.schedulerState) store.schedulerState.last_completed_workbook_id = null;
      store.processingHistory.unshift({
        from_state: "ACTIVE",
        to_state: "NO_ACTIVE_WORKBOOK",
        action: "Active Workbook Deleted (Demo)",
        created_at_display: M.istDisplayOffset(0),
      });
      return { message: "Active demo workbook removed. System entered NO_ACTIVE_WORKBOOK state (use 'Restore Demo Workbook' banner button to reload sample data)." };
    }
    if (method === "POST" && path === "/api/workbooks/upload") {
      throw httpError(
        400,
        "Live .xlsx upload & openpyxl validation run on the Python Flask backend and are disabled in static Preview mode."
      );
    }
    const wbPrev = path.match(/^\/api\/workbooks\/([^/]+)\/preview$/);
    if (method === "GET" && wbPrev) return handleWorkbookPreview(decodeURIComponent(wbPrev[1]));
    if (method === "POST" && path === "/api/chat") {
      requireActiveWorkbook();
      return handleConversationsRequest("POST", "/api/conversations", body, params);
    }
    if (method === "GET" && path === "/api/access/assets-catalog") {
      return {
        has_active_workbook: store.hasActiveWorkbook,
        items: store.hasActiveWorkbook
          ? store.assets.map((a) => ({ asset_id: a.asset_id, domain_or_subdomain: a.domain_or_subdomain }))
          : [],
      };
    }

    if (method === "GET" && path === "/api/custom-fields") {
      return {
        is_demo: true,
        items: clone(store.customFieldDefinitions || []),
        total: (store.customFieldDefinitions || []).length,
      };
    }
    if (method === "POST" && path === "/api/custom-fields") {
      const defs = store.customFieldDefinitions || (store.customFieldDefinitions = []);
      const displayName = String((body && body.display_name) || "").trim();
      if (!displayName) throw httpError(400, "Display name is required.");
      const dataType = String((body && body.data_type) || "text").trim().toLowerCase();
      if (body && body.monitoring_enabled) {
        if (!["date", "datetime"].includes(dataType)) {
          throw httpError(400, "Monitoring can only be enabled on date or datetime custom fields.");
        }
        if (!body.monitoring_purpose || !body.verification_method || !body.notification_rules) {
          throw httpError(400, "Monitoring requires explicit purpose, verification method, and notification rules.");
        }
      }
      const created = {
        id: store.nextCustomFieldId++,
        field_key: displayName.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, ""),
        display_name: displayName,
        raw_header_name: String((body && body.raw_header_name) || displayName).trim(),
        data_type: dataType,
        status: String((body && body.status) || "APPROVED").toUpperCase(),
        description: String((body && body.description) || "").trim(),
        select_options: Array.isArray(body && body.select_options) ? body.select_options : [],
        monitoring_enabled: Boolean(body && body.monitoring_enabled),
        monitoring_purpose: String((body && body.monitoring_purpose) || "").trim(),
        verification_method: String((body && body.verification_method) || "").trim(),
        notification_rules: String((body && body.notification_rules) || "").trim(),
        source_sheet: "Current",
      };
      defs.push(created);
      return { is_demo: true, field: clone(created) };
    }
    const cfMatch = path.match(/^\/api\/custom-fields\/(\d+)$/);
    if (cfMatch && (method === "PATCH" || method === "PUT")) {
      const targetId = parseInt(cfMatch[1], 10);
      const defs = store.customFieldDefinitions || [];
      const found = defs.find((d) => d.id === targetId);
      if (!found) throw httpError(404, "Custom field definition not found.");
      const dataType = String((body && body.data_type) || found.data_type || "text").trim().toLowerCase();
      if (body && body.monitoring_enabled) {
        if (!["date", "datetime"].includes(dataType)) {
          throw httpError(400, "Monitoring can only be enabled on date or datetime custom fields.");
        }
        if (!body.monitoring_purpose || !body.verification_method || !body.notification_rules) {
          throw httpError(400, "Monitoring requires explicit purpose, verification method, and notification rules.");
        }
      }
      found.display_name = String((body && body.display_name) || found.display_name).trim();
      found.raw_header_name = String((body && body.raw_header_name) || found.raw_header_name).trim();
      found.data_type = dataType;
      found.status = String((body && body.status) || found.status).toUpperCase();
      found.description = String((body && body.description) || "").trim();
      found.select_options = Array.isArray(body && body.select_options) ? body.select_options : [];
      found.monitoring_enabled = Boolean(body && body.monitoring_enabled);
      found.monitoring_purpose = String((body && body.monitoring_purpose) || "").trim();
      found.verification_method = String((body && body.verification_method) || "").trim();
      found.notification_rules = String((body && body.notification_rules) || "").trim();
      return { is_demo: true, field: clone(found) };
    }

    if (method === "GET" && path === "/api/chat-monitor/summary") {
      const jobs = store.chatJobs || [];
      const counts = {
        QUEUED: 0,
        CLAIMED: 0,
        PROCESSING: 0,
        COMPLETED: 0,
        RETRY_PENDING: 0,
        FAILED: 0,
        AI_NOT_CONFIGURED: 0,
      };
      jobs.forEach((j) => {
        counts[j.status] = (counts[j.status] || 0) + 1;
      });
      return {
        is_demo: true,
        active_conversations: (store.conversationThreads || []).length,
        counts,
        ai_configured: false,
        model: "gemini-helium",
        worker: { state: "STOPPED", worker_id: null, lease_live: false },
        recent_jobs: clone(jobs.slice(0, 50)),
      };
    }
    const jobRetryMatch = path.match(/^\/api\/chat-monitor\/jobs\/([^/]+)\/retry$/);
    if (method === "POST" && jobRetryMatch) {
      const jobUid = decodeURIComponent(jobRetryMatch[1]);
      const job = (store.chatJobs || []).find((j) => j.job_uid === jobUid);
      if (!job) throw httpError(404, "Demo chat processing job not found.");
      job.status = "AI_NOT_CONFIGURED";
      job.last_error_summary = "[DEMO] Re-queued for processing once GEMINI_API_KEY is configured.";
      job.updated_at_display = M.istDisplayOffset(0);
      return { is_demo: true, job: clone(job), retried: true };
    }

    const convRes = handleConversationsRequest(method, path, body, params);
    if (convRes !== null) return convRes;

    const contactRes = handleContactsRequest(method, path, body);
    if (contactRes !== null) return contactRes;

    throw httpError(404, `Mock endpoint not implemented: ${method} ${path}`);
  }

  function handleConversationsRequest(method, path, body, params) {
    const threads = store.conversationThreads || (store.conversationThreads = []);
    const jobs = store.chatJobs || (store.chatJobs = []);
    const users = store.demoChatUsers || [];
    const activeUserId = store.activeChatUserId || "demo-user-1";
    const activeUser = users.find((u) => u.id === activeUserId) || { id: activeUserId, name: "Demo Admin", email: "demo.admin@demo.example", role: "ADMIN" };
    const allowedKeys = new Set(["message", "subject", "asset_code", "channel", "conversation_uid", "client_request_id"]);

    function validateMockPayload(raw) {
      if (!raw || typeof raw !== "object") throw httpError(400, "Request body must be a valid JSON object.");
      const extra = Object.keys(raw).filter((k) => !allowedKeys.has(k));
      if (extra.length > 0) {
        throw httpError(400, `Unexpected or protected field(s) rejected: ${extra.join(", ")}.`);
      }
      const msg = typeof raw.message === "string" ? raw.message.trim() : "";
      if (!msg) throw httpError(400, "Message content cannot be empty.");
      if (msg.length > 2000) throw httpError(400, "Message exceeds the maximum length of 2000 characters.");
      const assetCode = raw.asset_code ? String(raw.asset_code).trim() : "";
      if (assetCode && !/^[A-Za-z0-9._-]{1,100}$/.test(assetCode)) {
        throw httpError(400, "Invalid asset code format.");
      }
      return {
        message: msg,
        subject: raw.subject ? String(raw.subject).trim().slice(0, 160) : msg.slice(0, 72),
        asset_code: assetCode || null,
        channel: (raw.channel ? String(raw.channel).trim().toUpperCase() : "WEB_DASHBOARD") || "WEB_DASHBOARD",
      };
    }

    function detectRenewalClaimMock(text) {
      return /\b(renewed|renewal completed|payment done|ssl updated|cert(?:ificate)? renewed)\b/i.test(text || "");
    }

    function serializeThread(t) {
      const msgs = t.messages || [];
      return {
        conversation_uid: t.conversation_uid,
        owner_user_id: t.owner_user_id,
        subject: t.subject,
        channel: t.channel,
        status: t.status,
        sender_identity: t.sender_identity,
        recipient_identity: t.recipient_identity,
        asset_code: t.asset_code,
        created_at_display: t.created_at_display,
        updated_at_display: t.updated_at_display,
        expires_at_display: t.expires_at_display,
        message_count: msgs.length,
        last_message_preview: msgs.length > 0 ? msgs[msgs.length - 1].message_content.slice(0, 120) : "",
        ai_configured: false,
      };
    }

    if (method === "GET" && path === "/api/conversations") {
      const q = ((params && params.get("q")) || "").trim().toLowerCase();
      const filtered = threads.filter((t) => {
        // Enforce strict per-user isolation in Preview persona switching
        if ((t.owner_user_id || "demo-user-1") !== activeUser.id) return false;
        if (!q) return true;
        return [t.subject, t.asset_code, t.conversation_uid].join(" ").toLowerCase().includes(q);
      });
      return {
        items: filtered.map(serializeThread),
        total: filtered.length,
        can_send: activeUser.role !== "VIEWER",
        ai_configured: false,
        chat_model: "gemini-helium",
        retention_days: M.RETENTION_DAYS,
      };
    }

    if (method === "POST" && path === "/api/conversations") {
      if (activeUser.role === "VIEWER") {
        throw httpError(403, "VIEWER role is read-only and cannot send agent messages.");
      }
      const v = validateMockPayload(body);
      const uid = `11111111-1111-4111-8111-11111111${store.nextConversationSeq++}`;
      const msgUid = `22222222-2222-4222-8222-22222222${store.nextMessageSeq++}`;
      const jobUid = `job-demo-${store.nextChatJobSeq++}`;
      const nowDisp = M.istDisplayOffset(0, new Date().getHours(), new Date().getMinutes());
      const expDisp = M.istDisplayOffset(10, new Date().getHours(), new Date().getMinutes());
      const isRenewal = detectRenewalClaimMock(v.message);
      const caseCode = isRenewal ? `VER-DEMO-${store.nextChatJobSeq}` : null;
      const newJob = {
        job_uid: jobUid,
        conversation_uid: uid,
        owner_user_id: activeUser.id,
        status: "AI_NOT_CONFIGURED",
        model_name: "gemini-helium",
        attempt_count: 0,
        max_attempts: 3,
        renewal_case_code: caseCode,
        last_error_summary: null,
        updated_at_display: nowDisp,
      };
      jobs.unshift(newJob);
      const newMsg = {
        message_uid: msgUid,
        message_direction: "INBOUND",
        sender_identity: `${activeUser.email} (DEMO)`,
        channel: v.channel,
        asset_code: v.asset_code,
        message_content: v.message,
        message_timestamp: nowDisp,
        processing_status: "AI_NOT_CONFIGURED",
        job: newJob,
        expires_at_display: expDisp,
      };
      const newThread = {
        conversation_uid: uid,
        owner_user_id: activeUser.id,
        subject: v.subject || "Demo Renewal Inquiry",
        channel: v.channel,
        status: "AI_NOT_CONFIGURED",
        sender_identity: `${activeUser.email} (DEMO)`,
        recipient_identity: "agent",
        asset_code: v.asset_code,
        created_at_display: nowDisp,
        updated_at_display: nowDisp,
        expires_at_display: expDisp,
        ai_configured: false,
        messages: [newMsg],
      };
      threads.unshift(newThread);
      return {
        conversation: serializeThread(newThread),
        message: clone(newMsg),
        job: clone(newJob),
        processing_status: "AI_NOT_CONFIGURED",
        ai_configured: false,
        chat_model: "gemini-helium",
        acknowledgement: caseCode
          ? `[DEMO] Message queued as ${jobUid}. Renewal claim detected -> routed to verification case ${caseCode} (Current records untouched).`
          : "[DEMO / MOCK MODE] Isolated message stored in browser memory only. Live Gemini AI requires server-side GEMINI_API_KEY.",
      };
    }

    const convMatch = path.match(/^\/api\/conversations\/([^/]+)(?:\/(messages))?$/);
    if (!convMatch) return null;
    const uid = decodeURIComponent(convMatch[1]);
    const sub = convMatch[2] || "";
    const idx = threads.findIndex((t) => t.conversation_uid === uid);
    if (idx === -1) throw httpError(404, "Conversation not found or expired.");
    const thread = threads[idx];
    if ((thread.owner_user_id || "demo-user-1") !== activeUser.id) {
      throw httpError(403, "Cross-user conversation access denied.");
    }

    if (method === "GET" && sub === "") {
      return { conversation: serializeThread(thread), messages: clone(thread.messages || []), ai_configured: false, chat_model: "gemini-helium" };
    }
    if (method === "GET" && sub === "messages") {
      return { conversation_uid: uid, items: clone(thread.messages || []), total: (thread.messages || []).length, ai_configured: false, chat_model: "gemini-helium" };
    }
    if (method === "POST" && sub === "messages") {
      if (activeUser.role === "VIEWER") {
        throw httpError(403, "VIEWER role is read-only and cannot send agent messages.");
      }
      const v = validateMockPayload(body);
      const msgUid = `22222222-2222-4222-8222-22222222${store.nextMessageSeq++}`;
      const jobUid = `job-demo-${store.nextChatJobSeq++}`;
      const nowDisp = M.istDisplayOffset(0, new Date().getHours(), new Date().getMinutes());
      const isRenewal = detectRenewalClaimMock(v.message);
      const caseCode = isRenewal ? `VER-DEMO-${store.nextChatJobSeq}` : null;
      const newJob = {
        job_uid: jobUid,
        conversation_uid: uid,
        owner_user_id: activeUser.id,
        status: "AI_NOT_CONFIGURED",
        model_name: "gemini-helium",
        attempt_count: 0,
        max_attempts: 3,
        renewal_case_code: caseCode,
        last_error_summary: null,
        updated_at_display: nowDisp,
      };
      jobs.unshift(newJob);
      const newMsg = {
        message_uid: msgUid,
        message_direction: "INBOUND",
        sender_identity: `${activeUser.email} (DEMO)`,
        channel: v.channel,
        asset_code: thread.asset_code || v.asset_code,
        message_content: v.message,
        message_timestamp: nowDisp,
        processing_status: "AI_NOT_CONFIGURED",
        job: newJob,
        expires_at_display: thread.expires_at_display,
      };
      thread.messages.push(newMsg);
      thread.updated_at_display = nowDisp;
      thread.status = "AI_NOT_CONFIGURED";
      return {
        conversation: serializeThread(thread),
        message: clone(newMsg),
        job: clone(newJob),
        processing_status: "AI_NOT_CONFIGURED",
        ai_configured: false,
        chat_model: "gemini-helium",
        acknowledgement: caseCode
          ? `[DEMO] Follow-up queued as ${jobUid}. Renewal claim routed to verification case ${caseCode} (Current records untouched).`
          : "[DEMO / MOCK MODE] Follow-up stored in browser memory only. Live Gemini AI requires server-side GEMINI_API_KEY.",
      };
    }
    if (method === "DELETE" && sub === "") {
      threads.splice(idx, 1);
      return { deleted: true, conversation_uid: uid, attachments_removed: 0 };
    }
    return null;
  }

  // Expose helper for restoring demo workbook after testing Delete on Workbooks page
  global.RI_PREVIEW_API = {
    getInitialWorkbookSnapshot: () => buildWorkbookSnapshot(),
    restoreDemoData: () => {
      store = M.createInitialStore();
      return buildWorkbookSnapshot();
    },
    setMockSchedulerState: (patch) => {
      if (!patch || typeof patch !== "object") return _mockSchedulerSnapshot();
      Object.assign(store.schedulerState, patch);
      return _mockSchedulerSnapshot();
    },
    setMockGmailState: (patch) => {
      if (!patch || typeof patch !== "object") return _mockGmailStatusPayload();
      Object.assign(store.gmailState, patch, { is_demo: true });
      return _mockGmailStatusPayload();
    },
    setMockEmailDeliveries: (list) => {
      if (!Array.isArray(list)) return [];
      store.emailDeliveries = list.map((d) => Object.assign({}, d, { is_demo: true }));
      return clone(store.emailDeliveries);
    },
    setMockPushState: (patch) => {
      if (!patch || typeof patch !== "object") return _mockPushStatusPayload();
      Object.assign(store.pushState, patch, { is_demo: true });
      return _mockPushStatusPayload();
    },
    getMockChatUsers: () => clone(store.demoChatUsers || []),
    getActiveMockChatUserId: () => store.activeChatUserId || "demo-user-1",
    setMockChatUser: (userId) => {
      const exists = (store.demoChatUsers || []).some((u) => u.id === userId);
      if (exists) store.activeChatUserId = userId;
      return store.activeChatUserId;
    },
    _mockRequest: mockRequest,
  };

  // Replace window.ApiClient ONLY inside Preview Mode
  global.ApiClient = {
    get: (url) => mockRequest("GET", url),
    post: (url, body) => mockRequest("POST", url, body),
    patch: (url, body) => mockRequest("PATCH", url, body),
    del: (url, body) => mockRequest("DELETE", url, body),
    upload: (url, formData) => mockRequest("POST", url, formData),
  };

  // Route interceptor for unmodified layout.js and sidebar links
  if (typeof document !== "undefined") {
    document.addEventListener("click", (e) => {
      const anchor = e.target && e.target.closest ? e.target.closest("a[href]") : null;
      if (!anchor) return;
      const rawHref = anchor.getAttribute("href");
      if (!rawHref || rawHref.startsWith("http") || rawHref.startsWith("#")) return;

      if (rawHref === "/api/workbooks/active/export") {
        e.preventDefault();
        if (global.RiUI && global.RiUI.showGlobalAlert) {
          global.RiUI.showGlobalAlert(
            "DEMO / MOCK DATA MODE: Live 3-sheet .xlsx export requires the Python Flask backend (openpyxl).",
            "info"
          );
        }
        return;
      }

      const [pathname, query] = rawHref.split("?");
      if (ROUTE_MAP[pathname]) {
        e.preventDefault();
        global.location.href = query ? `${ROUTE_MAP[pathname]}?${query}` : ROUTE_MAP[pathname];
      }
    });

    // Capture global search submit before layout.js listener redirects to /assets?q=...
    document.addEventListener(
      "submit",
      (e) => {
        if (e.target && e.target.id === "globalSearchForm") {
          e.preventDefault();
          e.stopPropagation();
          const input = document.getElementById("globalSearchInput");
          const q = ((input && input.value) || "").trim();
          if (q) {
            global.location.href = `/assets.html?q=${encodeURIComponent(q)}`;
          }
        }
      },
      true
    );
  }
})(window);
