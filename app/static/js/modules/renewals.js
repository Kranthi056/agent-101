/**
 * Renewal History (Sheet 3) module — chronological Domain & SSL events
 * strictly bounded by the 10-day Option B retention policy.
 */
(function () {
  let currentPage = 1;

  function renderPagination(page, totalPages) {
    const ul = document.getElementById("renewalsPagination");
    if (!ul) return;
    ul.innerHTML = "";
    const addBtn = (label, targetPage, disabled, active) => {
      const li = RiUI.el("li", `page-item ${disabled ? "disabled" : ""} ${active ? "active" : ""}`);
      const btn = RiUI.el("button", "page-link", label);
      btn.type = "button";
      if (!disabled && !active) {
        btn.addEventListener("click", () => {
          currentPage = targetPage;
          loadRenewals();
        });
      }
      li.appendChild(btn);
      ul.appendChild(li);
    };
    addBtn("Prev", page - 1, page <= 1, false);
    addBtn(`${page} / ${totalPages}`, page, false, true);
    addBtn("Next", page + 1, page >= totalPages, false);
  }

  async function loadRenewals() {
    const host = document.getElementById("renewalsContentHost");
    const tbody = document.getElementById("renewalsTableBody");
    const empty = document.getElementById("renewalsEmpty");
    const params = new URLSearchParams({
      page: String(currentPage),
      per_page: "25",
    });
    const q = (document.getElementById("renewalsSearch").value || "").trim();
    const type = document.getElementById("renewalsTypeFilter").value;
    const dir = document.getElementById("renewalsSortDir").value || "desc";
    if (q) params.set("q", q);
    if (type) params.set("renewal_type", type);
    params.set("dir", dir);

    try {
      const data = await ApiClient.get(`/api/renewals?${params.toString()}`);
      const c = data.counts || {};
      const page = data.page || 1;
      const perPage = data.per_page || 25;
      const totalPages = data.total_pages || 1;
      const total = data.total || 0;
      document.getElementById("renCountAll").textContent = String(c.all || 0);
      document.getElementById("renCountDomain").textContent = String(c.domain || 0);
      document.getElementById("renCountSsl").textContent = String(c.ssl || 0);
      document.getElementById("renewalsTotalBadge").textContent = `${total} event${total === 1 ? "" : "s"}`;
      const meta = document.getElementById("renewalsPageMeta");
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
      data.items.forEach((ev) => {
        const tr = document.createElement("tr");
        tr.appendChild(RiUI.el("td", "ri-mono small", ev.event_id));

        const tdAsset = document.createElement("td");
        tdAsset.appendChild(RiUI.el("div", "fw-medium small", RiUI.notRecorded(ev.hostname_or_root_domain)));
        tdAsset.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", ev.asset_code));
        tr.appendChild(tdAsset);

        const tdType = document.createElement("td");
        const cls = ev.renewal_type === "SSL" ? "bg-success-subtle text-success-emphasis" : "bg-primary-subtle text-primary-emphasis";
        tdType.appendChild(RiUI.el("span", `badge ${cls} border`, ev.renewal_type));
        tr.appendChild(tdType);

        tr.appendChild(RiUI.el("td", "ri-mono small", RiUI.notRecorded(ev.effective_renewal_date)));
        tr.appendChild(
          RiUI.el(
            "td",
            "ri-mono extra-small",
            `${RiUI.notRecorded(ev.previous_expiry_date)} → ${RiUI.notRecorded(ev.new_expiry_date)}`
          )
        );
        tr.appendChild(RiUI.el("td", "small", RiUI.notRecorded(ev.provider)));

        const tdSrc = document.createElement("td");
        tdSrc.appendChild(RiUI.el("div", "small", RiUI.notRecorded(ev.source_channel)));
        tdSrc.appendChild(RiUI.el("div", "extra-small text-muted", RiUI.notRecorded(ev.verification_method)));
        if (ev.related_update_code) {
          tdSrc.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", `From: ${ev.related_update_code}`));
        }
        if (ev.approved_by_email) {
          tdSrc.appendChild(RiUI.el("div", "extra-small text-muted", `By: ${ev.approved_by_email}`));
        }
        if (ev.invoice_reference) {
          tdSrc.appendChild(RiUI.el("div", "extra-small text-muted ri-mono", `Ref: ${ev.invoice_reference}`));
        }
        tr.appendChild(tdSrc);

        const cost = ev.renewal_cost !== null && ev.renewal_cost !== undefined
          ? `${ev.currency ? ev.currency + " " : ""}${ev.renewal_cost}`
          : "Not recorded";
        tr.appendChild(RiUI.el("td", "small", cost));
        tr.appendChild(RiUI.el("td", "extra-small text-muted", RiUI.notRecorded(ev.expires_at_display)));
        tbody.appendChild(tr);
      });
    } catch (err) {
      if (err.status === 423) {
        RiUI.renderNoActiveWorkbook(host, err.message);
      } else {
        RiUI.showGlobalAlert(err.message || "Failed to load renewal history.", "danger");
      }
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    document.getElementById("renewalsFilterForm").addEventListener("submit", (e) => {
      e.preventDefault();
      currentPage = 1;
      loadRenewals();
    });
    loadRenewals();
  });
})();
