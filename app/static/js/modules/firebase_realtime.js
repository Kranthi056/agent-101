/**
 * Optional Firebase Auth custom-token & RTDB real-time listener helper (Phase 4.6).
 *
 * Security invariants:
 * - Zero embedded API keys or secrets; loads public config from `/api/firebase/config`.
 * - MySQL / Flask remains authoritative for identity and data; RTDB delivers minimal
 *   event IDs only, triggering authorized Flask API fetches.
 * - Handles token refresh, reconnect recovery, and clean presence expiry.
 */
(function (window) {
  "use strict";

  let activeCleanup = null;

  async function safeJson(url, opts) {
    const res = await fetch(url, Object.assign({ credentials: "same-origin" }, opts || {}));
    if (!res.ok) return null;
    return res.json();
  }

  function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : "";
  }

  async function postPresence(state) {
    try {
      await fetch("/api/firebase/presence", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": getCsrfToken(),
        },
        body: JSON.stringify({ state }),
      });
    } catch (_err) {
      /* best-effort presence update */
    }
  }

  async function connectRealtime(onEvent) {
    if (typeof activeCleanup === "function") {
      activeCleanup();
      activeCleanup = null;
    }
    if (!window.firebase || !window.firebase.auth || !window.firebase.database) {
      return { connected: false, reason: "FIREBASE_WEB_SDK_NOT_LOADED" };
    }
    const cfgResp = await safeJson("/api/firebase/config");
    if (!cfgResp || !cfgResp.configured || !cfgResp.config) {
      return { connected: false, reason: "NOT_CONFIGURED" };
    }
    const tokenResp = await safeJson("/api/firebase/custom-token", {
      method: "POST",
      headers: { "X-CSRFToken": getCsrfToken() },
    });
    if (!tokenResp || !tokenResp.custom_token || !tokenResp.firebase_uid) {
      return { connected: false, reason: "CUSTOM_TOKEN_UNAVAILABLE" };
    }

    const app = window.firebase.apps && window.firebase.apps.length
      ? window.firebase.app()
      : window.firebase.initializeApp(cfgResp.config);
    await window.firebase.auth(app).signInWithCustomToken(tokenResp.custom_token);

    const db = window.firebase.database(app);
    const uid = tokenResp.firebase_uid;
    const eventsRef = db.ref("users/" + uid + "/events").limitToLast(20);
    const connectedRef = db.ref(".info/connected");

    const seen = new Set();
    const handleAdded = (snap) => {
      const val = snap.val();
      if (!val || !val.event_id || seen.has(val.event_id)) return;
      seen.add(val.event_id);
      if (typeof onEvent === "function") {
        onEvent({
          event_id: val.event_id,
          event_type: val.event_type,
          meta: val.meta || {},
          created_at: val.created_at,
        });
      }
    };

    const handleConnected = (snap) => {
      if (snap.val() === true) {
        postPresence("ONLINE");
      }
    };

    eventsRef.on("child_added", handleAdded);
    connectedRef.on("value", handleConnected);
    const onVisChange = () => postPresence(document.hidden ? "AWAY" : "ONLINE");
    document.addEventListener("visibilitychange", onVisChange);

    activeCleanup = () => {
      eventsRef.off("child_added", handleAdded);
      connectedRef.off("value", handleConnected);
      document.removeEventListener("visibilitychange", onVisChange);
      postPresence("OFFLINE");
    };
    return { connected: true, firebase_uid: uid };
  }

  window.AgentFirebaseRealtime = {
    connect: connectRealtime,
    disconnect: () => {
      if (typeof activeCleanup === "function") {
        activeCleanup();
        activeCleanup = null;
      }
    },
  };
})(window);
