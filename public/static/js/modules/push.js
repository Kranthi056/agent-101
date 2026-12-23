/**
 * Browser Notifications API & Web Push client helper (Prompt 12).
 *
 * Strict guarantees:
 * - NEVER requests Notification permission automatically on page load.
 * - NEVER re-prompts users whose permission is DENIED.
 * - Clearly distinguishes browser-local foreground notifications from server-delivered Web Push.
 * - Strictly isolates Preview/mock mode: never registers a Service Worker or touches PushManager
 *   when `window.RI_PREVIEW_CONFIG?.mockMode === true`.
 */
(function (global) {
  function isMockMode() {
    return Boolean(global.RI_PREVIEW_CONFIG && global.RI_PREVIEW_CONFIG.mockMode);
  }

  function detectBrowserInfo() {
    const ua = (global.navigator && global.navigator.userAgent) || "";
    let browser = "Unknown Browser";
    if (/Edg\//i.test(ua)) browser = "Microsoft Edge";
    else if (/OPR\//i.test(ua)) browser = "Opera";
    else if (/Chrome\//i.test(ua) && !/Edg\//i.test(ua)) browser = "Chrome";
    else if (/Firefox\//i.test(ua)) browser = "Firefox";
    else if (/Safari\//i.test(ua) && !/Chrome\//i.test(ua)) browser = "Safari";

    let platform = "Desktop";
    if (/iPhone|iPad|iPod/i.test(ua)) platform = "iOS / iPadOS";
    else if (/Android/i.test(ua)) platform = "Android";
    else if (/Windows/i.test(ua)) platform = "Windows";
    else if (/Mac OS X|Macintosh/i.test(ua)) platform = "macOS";
    else if (/Linux/i.test(ua)) platform = "Linux";

    return {
      browser_name: browser,
      platform_label: platform,
      device_label: `${browser} on ${platform}`,
    };
  }

  function getSupportFlags() {
    if (isMockMode()) {
      return {
        notificationsApi: false,
        serviceWorker: false,
        pushManager: false,
        isSecureContext: true,
        isMock: true,
      };
    }
    return {
      notificationsApi: typeof global.Notification !== "undefined",
      serviceWorker: Boolean(global.navigator && "serviceWorker" in global.navigator),
      pushManager: typeof global.PushManager !== "undefined",
      isSecureContext: Boolean(global.isSecureContext),
      isMock: false,
    };
  }

  function isSupported() {
    const flags = getSupportFlags();
    if (flags.isMock) return true;
    return Boolean(flags.notificationsApi && flags.serviceWorker && flags.pushManager);
  }

  function getPermissionState() {
    if (isMockMode()) return "DEFAULT";
    if (typeof global.Notification === "undefined") return "NOT_SUPPORTED";
    const raw = String(global.Notification.permission || "default").toUpperCase();
    if (raw === "GRANTED" || raw === "DENIED") return raw;
    return "DEFAULT";
  }

  function urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const rawData = global.atob(base64);
    const outputArray = new Uint8Array(rawData.length);
    for (let i = 0; i < rawData.length; i += 1) {
      outputArray[i] = rawData.charCodeAt(i);
    }
    return outputArray;
  }

  function showForegroundLocalNotification(title, body, targetUrl) {
    if (isMockMode()) {
      return { shown: false, reason: "MOCK_MODE" };
    }
    if (getPermissionState() !== "GRANTED") {
      return { shown: false, reason: "PERMISSION_NOT_GRANTED" };
    }
    try {
      const n = new global.Notification(String(title || "Renewal Alert").slice(0, 120), {
        body: String(body || "Open your authorised dashboard.").slice(0, 240),
        tag: "ri-foreground-local",
      });
      n.onclick = () => {
        global.focus();
        if (typeof targetUrl === "string" && targetUrl.startsWith("/") && !targetUrl.startsWith("//")) {
          global.location.href = targetUrl;
        }
        n.close();
      };
      return { shown: true, mode: "BROWSER_LOCAL" };
    } catch (err) {
      return { shown: false, reason: err && err.message ? err.message : "SHOW_FAILED" };
    }
  }

  async function requestPermissionUserInitiated() {
    if (isMockMode()) {
      throw new Error("Permission prompts are simulated in Preview mode.");
    }
    const support = getSupportFlags();
    if (!support.notificationsApi) {
      throw new Error("This browser does not support the Web Notifications API.");
    }
    const current = getPermissionState();
    if (current === "DENIED") {
      throw new Error(
        "Browser notifications are blocked (DENIED). Re-enable notifications in your browser site settings."
      );
    }
    if (current === "GRANTED") return "GRANTED";
    const result = await global.Notification.requestPermission();
    return String(result || "default").toUpperCase();
  }

  async function subscribeCurrentBrowser(publicVapidKey) {
    if (isMockMode()) {
      return ApiClient.post("/api/push/subscriptions", {
        demo_action: "SIMULATE_SUBSCRIBE",
        ...detectBrowserInfo(),
      });
    }
    const support = getSupportFlags();
    if (!support.isSecureContext) {
      throw new Error("HTTPS (or localhost) is required to enable Web Push notifications.");
    }
    if (!support.notificationsApi || !support.serviceWorker || !support.pushManager) {
      throw new Error("This browser or device does not support Web Push with Service Workers.");
    }
    if (!publicVapidKey) {
      throw new Error("Server Web Push VAPID public key is not configured.");
    }

    const perm = await requestPermissionUserInitiated();
    if (perm !== "GRANTED") {
      throw new Error(
        perm === "DENIED"
          ? "Permission denied. Notifications remain disabled until allowed in browser settings."
          : "Notification permission was dismissed."
      );
    }

    let registration;
    try {
      registration = await global.navigator.serviceWorker.register("/sw.js", { scope: "/" });
      await global.navigator.serviceWorker.ready;
    } catch (swErr) {
      throw new Error(
        `Service Worker registration failed (${swErr && swErr.message ? swErr.message : "unavailable"}). ` +
          "Dashboard and email alerts continue to work normally."
      );
    }

    let sub = await registration.pushManager.getSubscription();
    if (!sub) {
      sub = await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(publicVapidKey),
      });
    }
    const json = sub.toJSON();
    const info = detectBrowserInfo();
    return ApiClient.post("/api/push/subscriptions", {
      endpoint: json.endpoint,
      expirationTime: json.expirationTime === undefined ? null : json.expirationTime,
      keys: {
        p256dh: json.keys && json.keys.p256dh,
        auth: json.keys && json.keys.auth,
      },
      device_label: info.device_label,
      browser_name: info.browser_name,
      platform_label: info.platform_label,
      permission_state: "GRANTED",
      is_enabled: true,
    });
  }

  async function unsubscribeBrowserLocal() {
    if (isMockMode() || !getSupportFlags().serviceWorker) return false;
    try {
      const reg = await global.navigator.serviceWorker.getRegistration("/");
      if (!reg || !reg.pushManager) return false;
      const sub = await reg.pushManager.getSubscription();
      if (!sub) return false;
      return await sub.unsubscribe();
    } catch (_err) {
      return false;
    }
  }

  function pushStatusBadgeClass(status) {
    const map = {
      CONNECTED: "bg-success-subtle text-success-emphasis border border-success-subtle",
      NOT_CONFIGURED: "bg-secondary-subtle text-secondary border border-secondary-subtle",
      NOT_SUPPORTED: "bg-secondary-subtle text-secondary border border-secondary-subtle",
      PERMISSION_DENIED: "bg-danger-subtle text-danger-emphasis border border-danger-subtle",
      DISABLED: "bg-warning-subtle text-warning-emphasis border border-warning-subtle",
      EXPIRED: "bg-warning-subtle text-warning-emphasis border border-warning-subtle",
      FAILED: "bg-danger-subtle text-danger-emphasis border border-danger-subtle",
    };
    return map[status] || map.NOT_CONFIGURED;
  }

  global.RiPush = {
    isMockMode,
    isSupported,
    detectBrowserInfo,
    getSupportFlags,
    getPermissionState,
    showForegroundLocalNotification,
    requestPermissionUserInitiated,
    subscribeCurrentBrowser,
    unsubscribeBrowserLocal,
    pushStatusBadgeClass,
  };
})(window);
