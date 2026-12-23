/**
 * Domain Records & Renewal Submission module (Prompt 7).
 * Strictly independent from SSL status; preserves immutable original domain purchase dates.
 * Renders all user/server values safely via textContent / RiUI.el only.
 */
(function () {
  let loadedDomains = [];
  let canSubmit = false;
  let autoOpenRenewHandled = false;

  function renderStatusStrip(counts) {
    const strip = document.getElementById("domainStatusStrip");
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

  function isSubdomainItem(d) {
    if (!d) return false;
    if (d.is_subdomain) return true;
    if (d.parent_domain_name) return true;
    return String(d.asset_type || "").toLowerCase().includes("subdomain");
  }

  function populateAssetSelect(selectedAssetId) {
    const select = document.getElementById("drAssetSelect");
    if (!select) return;
    select.innerHTML = "";
    loadedDomains.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.asset_id;
      const tag = isSubdomainItem(d) ? " [Subdomain]" : "";
      opt.textContent = `${d.domain_or_subdomain} (${d.asset_id})${tag}`;
      if (selectedAssetId && d.asset_id === selectedAssetId) opt.selected = true;
      select.appendChild(opt);
    });
    syncSelectedAssetMeta();
  }

  function syncSelectedAssetMeta() {
    const select = document.getElementById("drAssetSelect");
    const expiryInput = document.getElementById("drCurrentExpiry");
    const warnHost = document.getElementById("drSubdomainWarning");
    const warnText = document.getElementById("drSubdomainWarningText");
    const confirmBox = document.getElementById("drConfirmIndependent");
    if (!select) return;

    const item = loadedDomains.find((d) => d.asset_id === select.value);
    if (expiryInput) {
      expiryInput.value = item && item.domain_expiry_date ? item.domain_expiry_date : "Not recorded";
    }
    if (item && isSubdomainItem(item)) {
      const parentInfo = item.parent_domain_name
        ? ` linked to parent root domain ${item.parent_domain_name}${item.parent_domain_code ? " (" + item.parent_domain_code + ")" : ""}`
        : "";
      warnText.textContent = `${item.domain_or_subdomain} is recorded as a subdomain${parentInfo}. Do not assume it has a separate registration renewal date from its parent domain.`;
      warnHost.classList.remove("d-none");
    } else {
      warnHost.classList.add("d-none");
      if (confirmBox) confirmBox.checked = false;
    }
  }

  function openRenewalModal(assetId) {
    const form = document.getElementById("domainRenewalForm");
    if (form) form.reset();
    const errBox = document.getElementById("drFormError");
    if (errBox) {
      errBox.textContent = "";
      errBox.classList.add("d-none");
    }
    populateAssetSelect(assetId);
    bootstrap.Modal.getOrCreateInstance(document.getElementById("domainRenewalModal")).show();
  }

  async function submitRenewalForm(e) {
    e.preventDefault();
    const errBox = document.getElementById("drFormError");
    const submitBtn = document.getElementById("btnSubmitDomainRenewal");
    errBox.classList.add("d-none");

    const assetId = document.getElementById("drAssetSelect").value;
    const item = loadedDomains.find((d) => d.asset_id === assetId);
    const proposedExpiry = (document.getElementById("drProposedExpiry").value || "").trim();
    if (!assetId || !proposedExpiry) {
      errBox.textContent = "Please select a domain and provide a proposed new expiry date.";
      errBox.classList.remove("d-none");
      return;
    }

    const payload = {
      asset_id: assetId,
      proposed_expiry_date: proposedExpiry,
      mark_renewal_in_progress: Boolean(document.getElementById("drMarkInProgress").checked),
    };

    const optRenewalDate = (document.getElementById("drRenewalDate").value || "").trim();
    const optRegistrar = (document.getElementById("drRegistrar").value || "").trim();
    const optCost = (document.getElementById("drCost").value || "").trim();
    const optCurrency = (document.getElementById("drCurrency").value || "").trim();
    const optAutoRenew = (document.getElementById("drAutoRenew").value || "").trim();
    const optTxRef = (document.getElementById("drTransactionRef").value || "").trim();
    const optEvidence = (document.getElementById("drEvidenceRef").value || "").trim();
    const optRemarks = (document.getElementById("drRemarks").value || "").trim();

    if (optRenewalDate) payload.renewal_date = optRenewalDate;
    if (optRegistrar) payload.domain_registrar = optRegistrar;
    if (optCost) payload.renewal_cost = optCost;
    if (optCost && optCurrency) payload.currency = optCurrency;
    if (optAutoRenew) payload.domain_auto_renew = optAutoRenew;
    if (optTxRef) payload.transaction_reference = optTxRef;
    if (optEvidence) payload.evidence_reference = optEvidence;
    if (optRemarks) payload.remarks = optRemarks;
    if (item && isSubdomainItem(item)) {
      payload.confirm_independent_registration = Boolean(document.getElementById("drConfirmIndependent").checked);
    }

    submitBtn.disabled = true;
    try {
      const res = await ApiClient.post("/api/domain-renewals", payload);
      bootstrap.Modal.getOrCreateInstance(document.getElementById("domainRenewalModal")).hide();
      RiUI.showGlobalAlert(
        res.message || "Domain renewal submitted for verification. Verified expiry date unchanged.",
        "success"
      );
      loadDomains();
    } catch (err) {
      errBox.textContent = err.message || "Could not submit domain renewal.";
      errBox.classList.remove("d-none");
    } finally {
      submitBtn.disabled = false;
    }
  }

  async function loadDomains() {
    const host = document.getElementById("domainsContentHost");
    const tbody = document.getElementById("domainsTableBody");
    const empty = document.getElementById("domainsEmpty");
    const params = new URLSearchParams();
    const q = (document.getElementById("domainsSearch").value || "").trim();
    const st = document.getElementById("domainsStatusFilter").value;
    if (q) params.set("q", q);
    if (st) params.set("status", st);

    try {
      const data = await ApiClient.get(`/api/domains?${params.toString()}`);
      loadedDomains = data.items || [];
      canSubmit = data.can_submit !== undefined ? Boolean(data.can_submit) : (host.getAttribute("data-can-submit") === "1");
      renderStatusStrip(data.counts || {});
      document.getElementById("domainsTotalBadge").textContent = `${loadedDomains.length} domain${loadedDomains.length === 1 ? "" : "s"}`;

      const headerBtn = document.getElementById("btnOpenSubmitRenewal");
      if (headerBtn) headerBtn.classList.toggle("d-none", !canSubmit || loadedDomains.length === 0);

      tbody.innerHTML = "";
      if (loadedDomains.length === 0) {
        empty.classList.remove("d-none");
        return;
      }
      empty.classList.add("d-none");
      loadedDomains.forEach((d) => {
        const tr = document.createElement("tr");
        tr.appendChild(RiUI.el("td", "ri-mono small", d.asset_id));

        const tdName = document.createElement("td");
        tdName.appendChild(RiUI.el("div", "fw-medium", d.domain_or_subdomain));
        if (d.parent_domain_name) {
          tdName.appendChild(RiUI.el("div", "extra-small text-muted", `Subdomain of: ${d.parent_domain_name}`));
        }
        tr.appendChild(tdName);

        tr.appendChild(RiUI.el("td", "small", RiUI.notRecorded(d.organisation)));

        const tdReg = document.createElement("td");
        tdReg.appendChild(RiUI.el("div", "small", RiUI.notRecorded(d.domain_registrar)));
        tdReg.appendChild(RiUI.el("div", "extra-small text-muted", `DNS: ${RiUI.notRecorded(d.dns_provider)}`));
        tr.appendChild(tdReg);

        tr.appendChild(RiUI.el("td", "ri-mono small", RiUI.notRecorded(d.original_domain_purchase_date)));
        tr.appendChild(RiUI.el("td", "ri-mono small", RiUI.notRecorded(d.latest_domain_renewal_start_date)));
        tr.appendChild(RiUI.el("td", "ri-mono small", RiUI.notRecorded(d.domain_expiry_date)));

        const daysTxt = d.days_remaining === null || d.days_remaining === undefined
          ? "Not recorded"
          : d.days_remaining < 0
            ? `${Math.abs(d.days_remaining)}d overdue`
            : `${d.days_remaining}d`;
        tr.appendChild(RiUI.el("td", d.days_remaining !== null && d.days_remaining < 0 ? "text-danger fw-semibold small" : "small", daysTxt));

        const tdSt = document.createElement("td");
        tdSt.appendChild(RiUI.statusBadge(d.status));
        if (d.status === "Renewal Progress" && d.urgency_warning) {
          const urgentTxt = d.days_remaining !== null && d.days_remaining < 0 ? "Overdue expiry" : "Urgent expiry";
          tdSt.appendChild(RiUI.el("div", "ri-urgency-flag mt-1", urgentTxt));
        }
        tr.appendChild(tdSt);

        const tdAct = RiUI.el("td", "text-end text-nowrap");
        if (canSubmit) {
          const btn = RiUI.el("button", "btn btn-outline-primary btn-sm py-0 px-2", "Submit Renewal");
          btn.type = "button";
          btn.addEventListener("click", () => openRenewalModal(d.asset_id));
          tdAct.appendChild(btn);
        } else {
          tdAct.appendChild(RiUI.el("span", "extra-small text-muted", "Read-only"));
        }
        tr.appendChild(tdAct);

        tbody.appendChild(tr);
      });

      if (!autoOpenRenewHandled) {
        autoOpenRenewHandled = true;
        const renewTarget = new URLSearchParams(window.location.search).get("renew");
        if (renewTarget && canSubmit && loadedDomains.some((d) => d.asset_id === renewTarget)) {
          openRenewalModal(renewTarget);
        }
      }
    } catch (err) {
      if (err.status === 423) {
        RiUI.renderNoActiveWorkbook(host, err.message);
      } else {
        RiUI.showGlobalAlert(err.message || "Failed to load domain records.", "danger");
      }
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    document.getElementById("domainsFilterForm").addEventListener("submit", (e) => {
      e.preventDefault();
      loadDomains();
    });
    const headerBtn = document.getElementById("btnOpenSubmitRenewal");
    if (headerBtn) {
      headerBtn.addEventListener("click", () => openRenewalModal(loadedDomains[0] ? loadedDomains[0].asset_id : ""));
    }
    const assetSelect = document.getElementById("drAssetSelect");
    if (assetSelect) assetSelect.addEventListener("change", syncSelectedAssetMeta);
    const form = document.getElementById("domainRenewalForm");
    if (form) form.addEventListener("submit", submitRenewalForm);
    loadDomains();
  });
})();
