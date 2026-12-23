/**
 * Shared layout helpers: sidebar collapse toggle, global search navigation,
 * real unread notification indicator, and safe DOM badge builders.
 */
window.RiUI = (function () {
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function statusBadge(status) {
    const s = status || "Unknown";
    const map = {
      Active: { cls: "ri-badge-active", icon: "bi-check-circle-fill" },
      "Renewal Upcoming": { cls: "ri-badge-upcoming", icon: "bi-exclamation-triangle-fill" },
      "Renewal Progress": { cls: "ri-badge-progress", icon: "bi-arrow-repeat" },
      Expired: { cls: "ri-badge-expired", icon: "bi-x-octagon-fill" },
      Unknown: { cls: "ri-badge-unknown", icon: "bi-question-circle" },
    };
    const cfg = map[s] || map.Unknown;
    const span = el("span", `ri-badge ${cfg.cls}`);
    span.appendChild(el("i", `bi ${cfg.icon}`));
    span.appendChild(document.createTextNode(s));
    return span;
  }

  function showGlobalAlert(message, type = "info") {
    const host = document.getElementById("globalAlertHost");
    if (!host) return;
    host.innerHTML = "";
    const box = el("div", `alert alert-${type} alert-dismissible fade show py-2 small`, message);
    box.setAttribute("role", "alert");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-close";
    btn.setAttribute("data-bs-dismiss", "alert");
    box.appendChild(btn);
    host.appendChild(box);
  }

  function renderNoActiveWorkbook(container, message) {
    container.innerHTML = "";
    const box = el("div", "ri-card p-4 text-center");
    const icon = el("i", "bi bi-file-earmark-excel text-warning fs-1 d-block mb-2");
    box.appendChild(icon);
    box.appendChild(el("h3", "h6 fw-semibold mb-1", "No Active Workbook"));
    box.appendChild(
      el(
        "p",
        "small text-muted mb-3",
        message || "No active sheet is available. Please upload the current workbook to continue."
      )
    );
    const link = el("a", "btn btn-primary btn-sm", "Go to Workbook Management");
    link.href = "/workbooks";
    box.appendChild(link);
    container.appendChild(box);
  }

  function notRecorded(val) {
    return val === null || val === undefined || val === "" ? "Not recorded" : String(val);
  }

  // Boot sidebar collapse & real unread notification count
  document.addEventListener("DOMContentLoaded", () => {
    const sidebar = document.getElementById("riSidebar");
    const toggleBtn = document.getElementById("btnSidebarToggle");
    if (sidebar && toggleBtn) {
      if (window.localStorage.getItem("ri_sidebar_collapsed") === "1") {
        sidebar.classList.add("collapsed");
      }
      toggleBtn.addEventListener("click", () => {
        sidebar.classList.toggle("collapsed");
        window.localStorage.setItem(
          "ri_sidebar_collapsed",
          sidebar.classList.contains("collapsed") ? "1" : "0"
        );
      });
    }

    const searchForm = document.getElementById("globalSearchForm");
    if (searchForm) {
      searchForm.addEventListener("submit", (e) => {
        e.preventDefault();
        const q = (document.getElementById("globalSearchInput").value || "").trim();
        if (q) {
          window.location.href = `/assets?q=${encodeURIComponent(q)}`;
        }
      });
    }

    // Fetch real notification unread/pending count (never fabricate)
    const dot = document.getElementById("navUnreadDot");
    if (dot && window.ApiClient) {
      ApiClient.get("/api/notifications?summary_only=1")
        .then((res) => {
          const count = (res && res.summary && res.summary.unread_count) || 0;
          if (count > 0) {
            dot.textContent = count > 99 ? "99+" : String(count);
            dot.classList.remove("d-none");
          } else {
            dot.classList.add("d-none");
          }
        })
        .catch(() => {
          dot.classList.add("d-none");
        });
    }
  });

  return { el, statusBadge, showGlobalAlert, renderNoActiveWorkbook, notRecorded };
})();
