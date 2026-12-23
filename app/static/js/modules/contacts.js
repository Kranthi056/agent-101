/**
 * Authorised Contacts, Identity Verification & Access Control module (Prompt 5).
 * Strict DOM safety: uses textContent / RiUI.el() only; never renders untrusted HTML.
 * Never simulates email/SMS delivery or displays tokens/OTPs.
 */
(function () {
  let cachedCatalog = null;

  function setDeliveryBadge(elId, configured) {
    const el = document.getElementById(elId);
    if (!el) return;
    el.textContent = configured ? "Configured" : "Not Configured";
    el.className = configured
      ? "badge bg-success-subtle text-success-emphasis border extra-small"
      : "badge bg-warning-subtle text-warning-emphasis border extra-small";
  }

  function verificationBadge(verified, label) {
    const cls = verified
      ? "badge bg-success-subtle text-success-emphasis border me-1"
      : "badge bg-light text-secondary border me-1";
    return RiUI.el("span", cls, `${label}: ${verified ? "Verified" : "Unverified"}`);
  }

  function authStatusBadge(status) {
    const map = {
      AUTHORIZED: ["bg-success-subtle text-success-emphasis border", "Authorised"],
      PARTIALLY_VERIFIED: ["bg-warning-subtle text-warning-emphasis border", "Partially Verified"],
      PENDING_VERIFICATION: ["bg-light text-secondary border", "Pending Verification"],
      DISABLED: ["bg-danger-subtle text-danger-emphasis border", "Disabled"],
      EXPIRED: ["bg-secondary-subtle text-secondary border", "Expired"],
    };
    const [cls, label] = map[status] || ["bg-light text-dark border", status || "Unknown"];
    return RiUI.el("span", `badge ${cls}`, label);
  }

  function showInlineAlert(elId, message, type) {
    const el = document.getElementById(elId);
    if (!el) return;
    el.textContent = message;
    el.className = `alert alert-${type} py-2 small`;
  }

  function hideInlineAlert(elId) {
    const el = document.getElementById(elId);
    if (!el) return;
    el.classList.add("d-none");
  }

  function openEditModal(contact) {
    hideInlineAlert("editContactError");
    document.getElementById("editContactId").value = String(contact.id);
    document.getElementById("editContactName").value = contact.contact_name || "";
    const emailInput = document.getElementById("editContactEmail");
    const phoneInput = document.getElementById("editContactPhone");
    emailInput.value = contact.email_address || "";
    phoneInput.value = contact.phone_number || "";
    emailInput.readOnly = Boolean(contact.email_verified);
    phoneInput.readOnly = Boolean(contact.phone_verified);
    document.getElementById("editEmailHint").textContent = contact.email_verified
      ? "Verified email is protected. Use Verify / Replace Identity to change it safely."
      : "Unverified email can be edited directly.";
    document.getElementById("editPhoneHint").textContent = contact.phone_verified
      ? "Verified phone is protected. Use Verify / Replace Identity to change it safely."
      : "Unverified phone can be edited directly.";
    document.getElementById("editContactRole").value = contact.role;
    document.getElementById("editContactScope").value = contact.asset_scope_mode || "ASSIGNED_ONLY";
    bootstrap.Modal.getOrCreateInstance(document.getElementById("editContactModal")).show();
  }

  function renderChallenges(challenges) {
    const tbody = document.getElementById("verifyChallengesBody");
    const empty = document.getElementById("verifyChallengesEmpty");
    tbody.innerHTML = "";
    if (!challenges || challenges.length === 0) {
      empty.classList.remove("d-none");
      return;
    }
    empty.classList.add("d-none");
    challenges.forEach((ch) => {
      const tr = document.createElement("tr");
      tr.appendChild(RiUI.el("td", "extra-small fw-medium", ch.channel));
      tr.appendChild(RiUI.el("td", "extra-small", ch.purpose));
      tr.appendChild(RiUI.el("td", "extra-small ri-mono", ch.target_identity));
      tr.appendChild(
        RiUI.el(
          "td",
          "extra-small",
          ch.delivery_status === "NOT_CONFIGURED" ? "Not Configured" : ch.delivery_status
        )
      );
      tr.appendChild(RiUI.el("td", "extra-small", ch.status));
      tr.appendChild(RiUI.el("td", "extra-small", `${ch.attempt_count}/${ch.max_attempts}`));
      tr.appendChild(RiUI.el("td", "extra-small text-muted", RiUI.notRecorded(ch.challenge_expires_at_display)));
      tbody.appendChild(tr);
    });
  }

  function populateVerifyModal(contact, challenges) {
    document.getElementById("verifyContactId").value = String(contact.id);
    document.getElementById("verifyContactTitle").textContent = `Verify / Replace Identity — ${contact.contact_name}`;
    document.getElementById("verifyCurrentEmail").textContent = `Current: ${RiUI.notRecorded(contact.email_address)}`;
    document.getElementById("verifyCurrentPhone").textContent = `Current: ${RiUI.notRecorded(contact.phone_number)}`;

    const emailBadge = document.getElementById("verifyEmailBadge");
    emailBadge.textContent = contact.email_verified ? "Verified" : "Unverified";
    emailBadge.className = contact.email_verified
      ? "badge bg-success-subtle text-success-emphasis border extra-small"
      : "badge bg-light text-secondary border extra-small";

    const phoneBadge = document.getElementById("verifyPhoneBadge");
    phoneBadge.textContent = contact.phone_verified ? "Verified" : "Unverified";
    phoneBadge.className = contact.phone_verified
      ? "badge bg-success-subtle text-success-emphasis border extra-small"
      : "badge bg-light text-secondary border extra-small";

    const pendingEmailEl = document.getElementById("verifyPendingEmail");
    if (contact.pending_email) {
      pendingEmailEl.textContent = `Pending replacement (unverified): ${contact.pending_email}`;
      pendingEmailEl.classList.remove("d-none");
    } else {
      pendingEmailEl.classList.add("d-none");
    }

    const pendingPhoneEl = document.getElementById("verifyPendingPhone");
    if (contact.pending_phone) {
      pendingPhoneEl.textContent = `Pending replacement (unverified): ${contact.pending_phone}`;
      pendingPhoneEl.classList.remove("d-none");
    } else {
      pendingPhoneEl.classList.add("d-none");
    }

    document.getElementById("btnRequestEmailVerify").disabled = !contact.email_address || contact.email_verified || !contact.is_active;
    document.getElementById("btnRequestPhoneVerify").disabled = !contact.phone_number || contact.phone_verified || !contact.is_active;
    document.getElementById("btnRequestEmailReplace").disabled = !contact.is_active;
    document.getElementById("btnRequestPhoneReplace").disabled = !contact.is_active;
    document.getElementById("btnConfirmPhoneOtp").disabled = !contact.is_active;

    renderChallenges(challenges);
  }

  async function openVerifyModal(contact) {
    hideInlineAlert("verifyFeedback");
    document.getElementById("replacementEmailInput").value = "";
    document.getElementById("replacementPhoneInput").value = "";
    document.getElementById("phoneOtpInput").value = "";
    try {
      const data = await ApiClient.get(`/api/contacts/${contact.id}`);
      populateVerifyModal(data.contact, data.challenges || []);
      bootstrap.Modal.getOrCreateInstance(document.getElementById("verifyContactModal")).show();
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to load verification details.", "danger");
    }
  }

  async function requestVerification(channel, replacementValue) {
    const contactId = document.getElementById("verifyContactId").value;
    if (!contactId) return;
    hideInlineAlert("verifyFeedback");
    try {
      const body = { channel };
      if (replacementValue !== undefined && replacementValue.trim()) {
        body.replacement_value = replacementValue.trim();
      }
      const res = await ApiClient.post(`/api/contacts/${contactId}/verify/request`, body);
      showInlineAlert("verifyFeedback", res.message, res.delivery_configured ? "success" : "warning");
      const detail = await ApiClient.get(`/api/contacts/${contactId}`);
      populateVerifyModal(detail.contact, detail.challenges || []);
      loadContacts();
    } catch (err) {
      showInlineAlert("verifyFeedback", err.message || "Could not request verification.", "danger");
    }
  }

  async function confirmPhoneOtp() {
    const contactId = document.getElementById("verifyContactId").value;
    const otp = document.getElementById("phoneOtpInput").value.trim();
    if (!contactId) return;
    hideInlineAlert("verifyFeedback");
    try {
      const res = await ApiClient.post(`/api/contacts/${contactId}/verify/phone`, { otp });
      document.getElementById("phoneOtpInput").value = "";
      showInlineAlert("verifyFeedback", res.message || "Phone verified.", "success");
      const detail = await ApiClient.get(`/api/contacts/${contactId}`);
      populateVerifyModal(detail.contact, detail.challenges || []);
      loadContacts();
    } catch (err) {
      showInlineAlert("verifyFeedback", err.message || "OTP verification failed.", "danger");
      const detail = await ApiClient.get(`/api/contacts/${contactId}`).catch(() => null);
      if (detail) populateVerifyModal(detail.contact, detail.challenges || []);
    }
  }

  async function loadAssetCatalog() {
    if (cachedCatalog !== null) return cachedCatalog;
    cachedCatalog = await ApiClient.get("/api/access/assets-catalog");
    return cachedCatalog;
  }

  async function openAssignAssetsModal(contact) {
    hideInlineAlert("assignAssetsError");
    document.getElementById("assignAssetsContactId").value = String(contact.id);
    document.getElementById("assignAssetsTitle").textContent = `Assign Asset Access — ${contact.contact_name}`;
    const scopeSelect = document.getElementById("assignScopeMode");
    scopeSelect.value = contact.asset_scope_mode || "ASSIGNED_ONLY";
    toggleAssignListVisibility();

    const listEl = document.getElementById("assignAssetsList");
    const noticeEl = document.getElementById("assignAssetsNotice");
    listEl.innerHTML = "";

    try {
      const catalog = await loadAssetCatalog();
      const assignedSet = new Set(contact.assigned_assets || []);
      if (!catalog.has_active_workbook || !catalog.items.length) {
        noticeEl.textContent = "No active workbook loaded. You can still save the scope mode; asset assignments will populate after importing a workbook.";
        noticeEl.classList.remove("d-none");
      } else {
        noticeEl.classList.add("d-none");
        catalog.items.forEach((asset) => {
          const wrap = RiUI.el("div", "form-check py-1 border-bottom");
          const input = document.createElement("input");
          input.type = "checkbox";
          input.className = "form-check-input";
          input.value = asset.asset_id;
          input.id = `asset-chk-${asset.asset_id}`;
          input.checked = assignedSet.has(asset.asset_id);
          const label = document.createElement("label");
          label.className = "form-check-label small d-flex justify-content-between gap-2 w-100";
          label.htmlFor = input.id;
          label.appendChild(RiUI.el("span", "fw-medium ri-mono", asset.asset_id));
          label.appendChild(RiUI.el("span", "text-muted", asset.domain_or_subdomain));
          wrap.appendChild(input);
          wrap.appendChild(label);
          listEl.appendChild(wrap);
        });
      }
      bootstrap.Modal.getOrCreateInstance(document.getElementById("assignAssetsModal")).show();
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to load asset catalog.", "danger");
    }
  }

  function toggleAssignListVisibility() {
    const mode = document.getElementById("assignScopeMode").value;
    document.getElementById("assignAssetsListWrap").classList.toggle("d-none", mode === "ALL");
  }

  function openDisableModal(contact) {
    hideInlineAlert("disableContactError");
    document.getElementById("disableContactId").value = String(contact.id);
    document.getElementById("disableReasonInput").value = "";
    document.getElementById("disableConfirmCheck").checked = false;
    const isVerified = contact.email_verified || contact.phone_verified;
    document.getElementById("disableContactTitle").textContent = isVerified
      ? `Emergency Disable — ${contact.contact_name}`
      : `Disable Contact — ${contact.contact_name}`;
    document.getElementById("disableContactWarning").textContent = isVerified
      ? "This contact has verified identity channels. Disabling will immediately revoke their authorisation and invalidate any open verification challenges."
      : "Disabling this contact will prevent verification and block any future agent actions.";
    bootstrap.Modal.getOrCreateInstance(document.getElementById("disableContactModal")).show();
  }

  async function enableContact(contact) {
    try {
      await ApiClient.post(`/api/contacts/${contact.id}/enable`, {});
      RiUI.showGlobalAlert(`Re-enabled contact "${contact.contact_name}".`, "success");
      loadContacts();
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to enable contact.", "danger");
    }
  }

  async function openActivityModal(contact) {
    document.getElementById("activityContactTitle").textContent = `Activity Log — ${contact.contact_name}`;
    const tbody = document.getElementById("activityLogBody");
    const empty = document.getElementById("activityLogEmpty");
    tbody.innerHTML = "";
    try {
      const data = await ApiClient.get(`/api/contacts/${contact.id}/activity`);
      if (!data.items || data.items.length === 0) {
        empty.classList.remove("d-none");
      } else {
        empty.classList.add("d-none");
        data.items.forEach((log) => {
          const tr = document.createElement("tr");
          tr.appendChild(RiUI.el("td", "extra-small text-muted", RiUI.notRecorded(log.timestamp_display)));
          tr.appendChild(RiUI.el("td", "extra-small fw-medium", log.action));
          tr.appendChild(RiUI.el("td", "extra-small", RiUI.notRecorded(log.actor_identity)));
          tr.appendChild(RiUI.el("td", "extra-small", log.status));
          tr.appendChild(RiUI.el("td", "extra-small", RiUI.notRecorded(log.action_summary)));
          tbody.appendChild(tr);
        });
      }
      bootstrap.Modal.getOrCreateInstance(document.getElementById("activityContactModal")).show();
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to load contact activity.", "danger");
    }
  }

  async function loadContacts() {
    const host = document.getElementById("contactsContentHost");
    const canManage = host.getAttribute("data-can-manage") === "1";
    const tbody = document.getElementById("contactsTableBody");
    const empty = document.getElementById("contactsEmpty");

    try {
      const data = await ApiClient.get("/api/contacts");
      if (data.delivery_status) {
        setDeliveryBadge("emailDeliveryBadge", data.delivery_status.email_provider_configured);
        setDeliveryBadge("phoneDeliveryBadge", data.delivery_status.sms_provider_configured);
      }
      document.getElementById("contactsTotalBadge").textContent = `${data.total} contact${data.total === 1 ? "" : "s"}`;
      tbody.innerHTML = "";
      if (!data.items || data.items.length === 0) {
        empty.classList.remove("d-none");
        return;
      }
      empty.classList.add("d-none");
      data.items.forEach((c) => {
        const tr = document.createElement("tr");
        tr.appendChild(RiUI.el("td", "extra-small ri-mono text-muted", `#${c.id}`));
        tr.appendChild(RiUI.el("td", "fw-medium", c.contact_name));

        const tdId = document.createElement("td");
        if (c.email_address) tdId.appendChild(RiUI.el("div", "small", c.email_address));
        if (c.pending_email) tdId.appendChild(RiUI.el("div", "extra-small text-warning-emphasis", `Pending: ${c.pending_email}`));
        if (c.phone_number) tdId.appendChild(RiUI.el("div", "small ri-mono", c.phone_number));
        if (c.pending_phone) tdId.appendChild(RiUI.el("div", "extra-small text-warning-emphasis ri-mono", `Pending: ${c.pending_phone}`));
        tr.appendChild(tdId);

        const tdRole = document.createElement("td");
        tdRole.appendChild(RiUI.el("span", "badge bg-light text-dark border", c.role));
        tr.appendChild(tdRole);

        const tdVer = document.createElement("td");
        if (c.email_address) tdVer.appendChild(verificationBadge(c.email_verified, "Email"));
        if (c.phone_number) tdVer.appendChild(verificationBadge(c.phone_verified, "Phone"));
        tr.appendChild(tdVer);

        const tdAuth = document.createElement("td");
        tdAuth.appendChild(authStatusBadge(c.overall_auth_status));
        tr.appendChild(tdAuth);

        const tdScope = document.createElement("td");
        const scopeLabel = c.asset_scope_mode === "ALL"
          ? "All Assets"
          : `${(c.assigned_assets || []).length} Assigned`;
        tdScope.appendChild(RiUI.el("span", "extra-small text-muted", scopeLabel));
        tr.appendChild(tdScope);

        tr.appendChild(RiUI.el("td", "extra-small text-muted", RiUI.notRecorded(c.expires_at_display)));

        if (canManage) {
          const tdAct = RiUI.el("td", "text-end text-nowrap");
          const mkBtn = (label, cls, handler) => {
            const b = RiUI.el("button", `btn ${cls} btn-sm py-0 px-2 me-1`, label);
            b.type = "button";
            b.addEventListener("click", handler);
            return b;
          };
          tdAct.appendChild(mkBtn("Verify", "btn-outline-primary", () => openVerifyModal(c)));
          tdAct.appendChild(mkBtn("Assets", "btn-outline-secondary", () => openAssignAssetsModal(c)));
          tdAct.appendChild(mkBtn("Edit", "btn-outline-secondary", () => openEditModal(c)));
          tdAct.appendChild(mkBtn("Log", "btn-outline-dark", () => openActivityModal(c)));
          const toggleBtn = RiUI.el(
            "button",
            c.is_active ? "btn btn-outline-danger btn-sm py-0 px-2" : "btn btn-outline-success btn-sm py-0 px-2",
            c.is_active ? "Disable" : "Enable"
          );
          toggleBtn.type = "button";
          toggleBtn.addEventListener("click", () => (c.is_active ? openDisableModal(c) : enableContact(c)));
          tdAct.appendChild(toggleBtn);
          tr.appendChild(tdAct);
        }
        tbody.appendChild(tr);
      });
    } catch (err) {
      RiUI.showGlobalAlert(err.message || "Failed to load authorised contacts.", "danger");
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const addForm = document.getElementById("addContactForm");
    if (addForm) {
      addForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        hideInlineAlert("addContactError");
        try {
          await ApiClient.post("/api/contacts", {
            contact_name: document.getElementById("contactName").value.trim(),
            email_address: document.getElementById("contactEmail").value.trim(),
            phone_number: document.getElementById("contactPhone").value.trim(),
            role: document.getElementById("contactRole").value,
            asset_scope_mode: document.getElementById("contactScope").value,
          });
          addForm.reset();
          bootstrap.Modal.getOrCreateInstance(document.getElementById("addContactModal")).hide();
          RiUI.showGlobalAlert("Contact added as Unverified (10-day retention applied).", "success");
          loadContacts();
        } catch (err) {
          showInlineAlert("addContactError", err.message || "Could not save contact.", "danger");
        }
      });
    }

    const editForm = document.getElementById("editContactForm");
    if (editForm) {
      editForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        hideInlineAlert("editContactError");
        const id = document.getElementById("editContactId").value;
        const emailInput = document.getElementById("editContactEmail");
        const phoneInput = document.getElementById("editContactPhone");
        const payload = {
          contact_name: document.getElementById("editContactName").value.trim(),
          role: document.getElementById("editContactRole").value,
          asset_scope_mode: document.getElementById("editContactScope").value,
        };
        if (!emailInput.readOnly) payload.email_address = emailInput.value.trim();
        if (!phoneInput.readOnly) payload.phone_number = phoneInput.value.trim();
        try {
          await ApiClient.patch(`/api/contacts/${id}`, payload);
          bootstrap.Modal.getOrCreateInstance(document.getElementById("editContactModal")).hide();
          RiUI.showGlobalAlert("Contact updated.", "success");
          loadContacts();
        } catch (err) {
          showInlineAlert("editContactError", err.message || "Could not update contact.", "danger");
        }
      });
    }

    const assignForm = document.getElementById("assignAssetsForm");
    if (assignForm) {
      document.getElementById("assignScopeMode").addEventListener("change", toggleAssignListVisibility);
      assignForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        hideInlineAlert("assignAssetsError");
        const id = document.getElementById("assignAssetsContactId").value;
        const mode = document.getElementById("assignScopeMode").value;
        const selected = Array.from(
          document.querySelectorAll("#assignAssetsList input[type='checkbox']:checked")
        ).map((cb) => cb.value);
        try {
          await ApiClient.post(`/api/contacts/${id}/assets`, {
            asset_scope_mode: mode,
            assigned_assets: mode === "ALL" ? [] : selected,
          });
          bootstrap.Modal.getOrCreateInstance(document.getElementById("assignAssetsModal")).hide();
          RiUI.showGlobalAlert("Asset access permissions saved.", "success");
          loadContacts();
        } catch (err) {
          showInlineAlert("assignAssetsError", err.message || "Could not save asset access.", "danger");
        }
      });
    }

    const disableForm = document.getElementById("disableContactForm");
    if (disableForm) {
      disableForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        hideInlineAlert("disableContactError");
        const id = document.getElementById("disableContactId").value;
        try {
          await ApiClient.post(`/api/contacts/${id}/disable`, {
            confirmed: document.getElementById("disableConfirmCheck").checked,
            reason: document.getElementById("disableReasonInput").value.trim(),
          });
          bootstrap.Modal.getOrCreateInstance(document.getElementById("disableContactModal")).hide();
          RiUI.showGlobalAlert("Contact disabled and open challenges invalidated.", "success");
          loadContacts();
        } catch (err) {
          showInlineAlert("disableContactError", err.message || "Could not disable contact.", "danger");
        }
      });
    }

    const reqEmailBtn = document.getElementById("btnRequestEmailVerify");
    if (reqEmailBtn) {
      reqEmailBtn.addEventListener("click", () => requestVerification("EMAIL"));
      document.getElementById("btnRequestPhoneVerify").addEventListener("click", () => requestVerification("PHONE"));
      document.getElementById("btnRequestEmailReplace").addEventListener("click", () =>
        requestVerification("EMAIL", document.getElementById("replacementEmailInput").value)
      );
      document.getElementById("btnRequestPhoneReplace").addEventListener("click", () =>
        requestVerification("PHONE", document.getElementById("replacementPhoneInput").value)
      );
      document.getElementById("btnConfirmPhoneOtp").addEventListener("click", confirmPhoneOtp);
    }

    loadContacts();
  });
})();
