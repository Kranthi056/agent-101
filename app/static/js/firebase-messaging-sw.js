/**
 * Firebase Cloud Messaging (FCM) background Service Worker placeholder (Phase 4.7).
 *
 * Zero hardcoded credentials or API keys.
 * Before enabling FCM web background notifications locally, provide your public
 * Firebase Web SDK config safely via runtime registration (see
 * docs/PHASE_4_4_TO_4_8_LOCAL_SETUP.md) and ensure this app runs over HTTPS or localhost.
 */
self.addEventListener("push", function (event) {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (_err) {
    data = {};
  }
  const title = data.title || "Renewal Intelligence Update";
  const body = data.body || "Open your authorized dashboard to view this update.";
  const rawUrl = typeof data.url === "string" ? data.url : "/notifications";
  const safeUrl = rawUrl.startsWith("/") && !rawUrl.startsWith("//") ? rawUrl : "/notifications";

  event.waitUntil(
    self.registration.showNotification(title, {
      body: body,
      data: { url: safeUrl, event_id: data.event_id || null },
      tag: data.event_id || "renewal-intelligence-alert",
    })
  );
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  const rawUrl = (event.notification.data && event.notification.data.url) || "/notifications";
  const safeUrl = rawUrl.startsWith("/") && !rawUrl.startsWith("//") ? rawUrl : "/notifications";
  event.waitUntil(clients.openWindow(safeUrl));
});
