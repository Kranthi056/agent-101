/**
 * Current Assets (Sheet 1) module — search, multi-filter, sort, pagination,
 * and full Domain / SSL / Website detail modal.
 */
(function () {
  let currentPage = 1;
  let facetsLoaded = false;

  function fillSelect(id, values, placeholder) {
    const sel = document.getElementById(id);
    if (!sel) return;
    const prev = sel.value;
    sel.innerHTML = "";
    const first = document.createElement("option");
    first.value = "";
    first.textContent = placeholder;
    sel.appendChild(first);
    (values || []).forEach((v) => {
      const opt = document.createElement("option");
      opt.value = v;
      opt.textContent = v;
      sel.appendChild(opt);
    });
    sel.value = prev;
  }

  function addFieldRow(dl, label, value, mono) {
    const dt = RiUI.el("dt", "col-sm-5 text-muted extra-small", label);
    const dd = RiUI.el("dd", `col-sm-7 small mb-2 ${mono ? "ri-mono" : ""}`, RiUI.notRecorded(value));
    dl.appendChild(dt);
    dl.appendChild(dd);
  }

  function renderDetailModal(asset) {
    document.getElementById("assetDetailTitle").textContent = `${asset.domain_or_subdomain} (${asset.asset_id})`;
    document.getElementById("assetDetailSubtitle").textContent = `${RiUI.notRecorded(asset.organisation)} · ${RiUI.notRecorded(asset.asset_type)}`;
    const body = document.getElementById("assetDetailBody");
    body.innerHTML = "";

    const row = RiUI.el("div", "row g-3");

    // Domain Card (independent)
    const domCol = RiUI.el("div", "col-12 col-lg-6");
    const domCard = RiUI.el("div", "ri-card h-100");
    const domHdr = RiUI.el("div", "ri-card-header");
    domHdr.appendChild(RiUI.el("h3", "ri-card-title", "Domain Registration"));
    domHdr.appendChild(RiUI.statusBadge(asset.domain_status));
    domCard.appendChild(domHdr);
    const domBody = RiUI.el("div", "ri-card-body");
    const domDl = RiUI.el("dl", "row mb-0");
    addFieldRow(domDl, "Parent Domain", asset.parent_domain_name);
    addFieldRow(domDl, "Registrar", asset.domain_registrar);
    addFieldRow(domDl, "DNS Provider", asset.dns_provider);
    addFieldRow(domDl, "Original Purchase Date (Immutable)", asset.original_domain_purchase_date, true);
    addFieldRow(domDl, "Latest Renewal Start", asset.latest_domain_renewal_start_date, true);
    addFieldRow(domDl, "Domain Expiry Date", asset.domain_expiry_date, true);
    addFieldRow(domDl, "Days Remaining", asset.domain_days_remaining !== null ? `${asset.domain_days_remaining}d` : null);
    addFieldRow(domDl, "Auto-Renew", asset.domain_auto_renew);
    addFieldRow(domDl, "Verification Status", asset.domain_verification_status);
    domBody.appendChild(domDl);
    const renewLinkWrap = RiUI.el("div", "pt-2 border-top mt-2");
    const renewLink = RiUI.el("a", "btn btn-outline-primary btn-sm");
    renewLink.href = `/domains?renew=${encodeURIComponent(asset.asset_id)}`;
    renewLink.appendChild(RiUI.el("i", "bi bi-arrow-repeat me-1"));
    renewLink.appendChild(document.createTextNode("Submit Domain Renewal"));
    renewLinkWrap.appendChild(renewLink);
    domBody.appendChild(renewLinkWrap);
    domCard.appendChild(domBody);
    domCol.appendChild(domCard);
    row.appendChild(domCol);

    // SSL Card (independent)
    const sslCol = RiUI.el("div", "col-12 col-lg-6");
    const sslCard = RiUI.el("div", "ri-card h-100");
    const sslHdr = RiUI.el("div", "ri-card-header");
    sslHdr.appendChild(RiUI.el("h3", "ri-card-title", "SSL Certificate"));
    sslHdr.appendChild(RiUI.statusBadge(asset.ssl_status));
    sslCard.appendChild(sslHdr);
    const sslBody = RiUI.el("div", "ri-card-body");
    const sslDl = RiUI.el("dl", "row mb-0");
    addFieldRow(sslDl, "SSL Hostname", asset.ssl_hostname || asset.domain_or_subdomain);
    addFieldRow(sslDl, "Provider", asset.ssl_provider);
    addFieldRow(sslDl, "Issuer", asset.ssl_issuer);
    addFieldRow(sslDl, "Certificate Type", asset.ssl_type);
    addFieldRow(sslDl, "Issue Date", asset.ssl_issue_date, true);
    addFieldRow(sslDl, "SSL Expiry Date", asset.ssl_expiry_date, true);
    addFieldRow(sslDl, "Days Remaining", asset.ssl_days_remaining !== null ? `${asset.ssl_days_remaining}d` : null);
    addFieldRow(sslDl, "Last SSL Check", asset.last_ssl_check);
    addFieldRow(sslDl, "Verification Status", asset.ssl_verification_status);
    sslBody.appendChild(sslDl);
    sslCard.appendChild(sslBody);
    sslCol.appendChild(sslCard);
    row.appendChild(sslCol);

    // Website & Metadata
    const webCol = RiUI.el("div", "col-12");
    const webCard = RiUI.el("div", "ri-card");
    const webHdr = RiUI.el("div", "ri-card-header");
    webHdr.appendChild(RiUI.el("h3", "ri-card-title", "Website, Contacts & Metadata"));
    webCard.appendChild(webHdr);
    const webBody = RiUI.el("div", "ri-card-body");
    const webDl = RiUI.el("dl", "row mb-0");
    addFieldRow(webDl, "Website / System", asset.website_system);
    addFieldRow(webDl, "Website URL", asset.website_url);
    addFieldRow(webDl, "Environment", asset.environment);
    addFieldRow(webDl, "Hosting Provider", asset.hosting_provider);
    addFieldRow(webDl, "Server IP", asset.server_ip, true);
    addFieldRow(webDl, "Primary Contact", asset.primary_contact_email);
    addFieldRow(webDl, "Missing Fields", asset.missing_fields);
    addFieldRow(webDl, "Record Expires (10d)", asset.expires_at_display);
    webBody.appendChild(webDl);
    webCard.appendChild(webBody);
    webCol.appendChild(webCard);
    row.appendChild(webCol);

    body.appendChild(row);
    const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById("assetDetailModal"));
    modal.show();
  }

  async function openDetail(assetCode) {
    try {
      const res = await ApiClient.get(`/api/assets/${encodeURIComponent(assetCode)}`);
      if (res && res.asset) renderDetailModal(res.asset);
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Could not load asset details.", "danger");
    }
  }

  function renderPagination(page, totalPages) {
    const ul = document.getElementById("assetsPagination");
    if (!ul) return;
    ul.innerHTML = "";
    const addBtn = (label, targetPage, disabled, active) => {
      const li = RiUI.el("li", `page-item ${disabled ? "disabled" : ""} ${active ? "active" : ""}`);
      const a = RiUI.el("button", "page-link", label);
      a.type = "button";
      if (!disabled && !active) {
        a.addEventListener("click", () => {
          currentPage = targetPage;
          loadAssets();
        });
      }
      li.appendChild(a);
      ul.appendChild(li);
    };
    addBtn("Prev", page - 1, page <= 1, false);
    addBtn(`${page} / ${totalPages}`, page, false, true);
    addBtn("Next", page + 1, page >= totalPages, false);
  }

  async function loadAssets() {
    const host = document.getElementById("assetsContentHost");
    const tbody = document.getElementById("assetsTableBody");
    const empty = document.getElementById("assetsEmpty");
    const [sortBy, sortDir] = (document.getElementById("assetsSort").value || "domain_or_subdomain:asc").split(":");
    const params = new URLSearchParams({
      page: String(currentPage),
      per_page: "25",
      sort: sortBy,
      dir: sortDir || "asc",
    });
    const q = (document.getElementById("assetSearch").value || "").trim();
    const org = document.getElementById("filterOrg").value;
    const type = document.getElementById("filterAssetType").value;
    const domSt = document.getElementById("filterDomainStatus").value;
    const sslSt = document.getElementById("filterSslStatus").value;
    if (q) params.set("q", q);
    if (org) params.set("organisation", org);
    if (type) params.set("asset_type", type);
    if (domSt) params.set("domain_status", domSt);
    if (sslSt) params.set("ssl_status", sslSt);

    try {
      const data = await ApiClient.get(`/api/assets?${params.toString()}`);
      if (!facetsLoaded && data.facets) {
        fillSelect("filterOrg", data.facets.organisations, "All Organisations");
        fillSelect("filterAssetType", data.facets.asset_types, "All Types");
        facetsLoaded = true;
      }
      document.getElementById("assetsTotalBadge").textContent = `${data.total} record${data.total === 1 ? "" : "s"}`;
      document.getElementById("assetsPageMeta").textContent = data.total
        ? `Showing ${(data.page - 1) * data.per_page + 1}–${Math.min(data.page * data.per_page, data.total)} of ${data.total}`
        : "Showing 0 of 0";

      tbody.innerHTML = "";
      if (!data.items || data.items.length === 0) {
        empty.classList.remove("d-none");
      } else {
        empty.classList.add("d-none");
        data.items.forEach((a) => {
          const tr = document.createElement("tr");
          tr.appendChild(RiUI.el("td", "ri-mono small", a.asset_id));

          const tdDom = document.createElement("td");
          tdDom.appendChild(RiUI.el("div", "fw-medium", a.domain_or_subdomain));
          tdDom.appendChild(RiUI.el("div", "extra-small text-muted", RiUI.notRecorded(a.asset_type)));
          tr.appendChild(tdDom);

          tr.appendChild(RiUI.el("td", "small", RiUI.notRecorded(a.organisation)));
          tr.appendChild(RiUI.el("td", "ri-mono small", RiUI.notRecorded(a.domain_expiry_date)));

          const tdDS = document.createElement("td");
          tdDS.appendChild(RiUI.statusBadge(a.domain_status));
          if (a.domain_status === "Renewal Progress" && a.domain_urgency_warning) {
            tdDS.appendChild(RiUI.el("div", "ri-urgency-flag mt-1", "Urgent expiry"));
          }
          tr.appendChild(tdDS);

          tr.appendChild(RiUI.el("td", "ri-mono small", RiUI.notRecorded(a.ssl_expiry_date)));

          const tdSS = document.createElement("td");
          tdSS.appendChild(RiUI.statusBadge(a.ssl_status));
          if (a.ssl_status === "Renewal Progress" && a.ssl_urgency_warning) {
            tdSS.appendChild(RiUI.el("div", "ri-urgency-flag mt-1", "Urgent expiry"));
          }
          tr.appendChild(tdSS);

          const tdAct = RiUI.el("td", "text-end");
          const btn = RiUI.el("button", "btn btn-outline-primary btn-sm py-0 px-2", "View");
          btn.type = "button";
          btn.addEventListener("click", () => openDetail(a.asset_id));
          tdAct.appendChild(btn);
          tr.appendChild(tdAct);
          tbody.appendChild(tr);
        });
      }
      renderPagination(data.page, data.total_pages);
    } catch (err) {
      if (err.status === 423) {
        RiUI.renderNoActiveWorkbook(host, err.message);
      } else {
        RiUI.showGlobalAlert(err.message || "Failed to load current assets.", "danger");
      }
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    document.getElementById("assetsFilterForm").addEventListener("submit", (e) => {
      e.preventDefault();
      currentPage = 1;
      loadAssets();
    });
    document.getElementById("assetsSort").addEventListener("change", () => {
      currentPage = 1;
      loadAssets();
    });
    document.getElementById("btnResetAssets").addEventListener("click", () => {
      document.getElementById("assetSearch").value = "";
      document.getElementById("filterOrg").value = "";
      document.getElementById("filterAssetType").value = "";
      document.getElementById("filterDomainStatus").value = "";
      document.getElementById("filterSslStatus").value = "";
      currentPage = 1;
      loadAssets();
    });
    loadAssets();
  });
})();
