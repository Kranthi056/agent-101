/**
 * Renewal Intelligence Agent — Web Push Service Worker (Prompt 12).
 *
 * Responsibilities:
 * - Safely parse incoming Web Push JSON payloads (never executes arbitrary HTML/scripts)
 * - Display background browser/mobile push notifications when permitted
 * - Validate click target URLs to approved same-origin relative dashboard paths only
 */

const ALLOWED_PATH_PREFIXES = [
  "/overview",
  "/assets",
  "/domains",
  "/ssl",
  "/pending",
  "/renewals",
  "/notifications",
  "/workbooks",
  "/settings",
];

function sanitizeTargetUrl(rawUrl) {
  if (typeof rawUrl !== "string") return "/notifications";
  const trimmed = rawUrl.trim();
  if (!trimmed || trimmed.length > 640 || /[\x00-\x1f\x7f]/.test(trimmed)) {
    return "/notifications";
  }
  if (!trimmed.startsWith("/") || trimmed.startsWith("//") || trimmed.includes("\\")) {
    return "/notifications";
  }
  let decoded = trimmed;
  try {
    decoded = decodeURIComponent(trimmed);
  } catch (_decodeErr) {
    return "/notifications";
  }
  if (decoded.startsWith("//") || decoded.includes("\\") || /[\x00-\x1f\x7f]/.test(decoded)) {
    return "/notifications";
  }
  try {
    const parsed = new URL(trimmed, self.location.origin);
    if (parsed.origin !== self.location.origin) return "/notifications";
    if (parsed.username || parsed.password) return "/notifications";
    if (parsed.pathname.includes("@") || parsed.pathname.includes("..")) return "/notifications";
    const ok = ALLOWED_PATH_PREFIXES.some(
      (prefix) => parsed.pathname === prefix || parsed.pathname.startsWith(prefix + "/")
    );
    if (!ok) return "/notifications";
    if (parsed.search && parsed.search.length > 512) return "/notifications";
    return parsed.pathname + parsed.search;
  } catch (_err) {
    return "/notifications";
  }
}

function parsePushPayload(event) {
  const fallback = {
    title: "Renewal Intelligence Alert",
    body: "Open your authorised dashboard to review renewal status.",
    url: "/notifications",
    tag: "ri-renewal-alert",
  };
  if (!event || !event.data) return fallback;
  try {
    const data = event.data.json();
    if (!data || typeof data !== "object") return fallback;
    const title = typeof data.title === "string" && data.title.trim() ? data.title.trim().slice(0, 120) : fallback.title;
    const body = typeof data.body === "string" && data.body.trim() ? data.body.trim().slice(0, 240) : fallback.body;
    const tag = typeof data.tag === "string" && data.tag.trim() ? data.tag.trim().slice(0, 64) : fallback.tag;
    return {
      title,
      body,
      url: sanitizeTargetUrl(data.url),
      tag,
    };
  } catch (_jsonErr) {
    try {
      const text = (event.data.text() || "").trim();
      return {
        title: fallback.title,
        body: text ? text.slice(0, 240) : fallback.body,
        url: fallback.url,
        tag: fallback.tag,
      };
    } catch (_txtErr) {
      return fallback;
    }
  }
}

self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  const payload = parsePushPayload(event);
  event.waitUntil(
    self.registration.showNotification(payload.title, {
      body: payload.body,
      tag: payload.tag,
      renotify: false,
      requireInteraction: false,
      data: { url: payload.url },
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetPath = sanitizeTargetUrl(event.notification.data && event.notification.data.url);
  const fullTarget = new URL(targetPath, self.location.origin).href;

  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((windowClients) => {
      for (const client of windowClients) {
        try {
          const clientUrl = new URL(client.url);
          if (clientUrl.origin === self.location.origin && "focus" in client) {
            if ("navigate" in client && clientUrl.href !== fullTarget) {
              return client.navigate(fullTarget).then((c) => (c && c.focus ? c.focus() : undefined));
            }
            return client.focus();
          }
        } catch (_err) {
          // continue checking remaining windows
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(fullTarget);
      }
      return undefined;
    })
  );
});
