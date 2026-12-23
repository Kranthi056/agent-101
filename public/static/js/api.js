/**
 * Shared fetch helper with automatic CSRF token header and structured JSON error handling.
 */
window.ApiClient = (function () {
  function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : "";
  }

  async function request(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = new Headers(options.headers || {});
    headers.set("X-Requested-With", "XMLHttpRequest");

    if (method !== "GET" && method !== "HEAD" && method !== "OPTIONS") {
      const token = getCsrfToken();
      if (token) {
        headers.set("X-CSRFToken", token);
      }
    }

    let body = options.body;
    if (body && !(body instanceof FormData) && typeof body === "object") {
      headers.set("Content-Type", "application/json");
      body = JSON.stringify(body);
    }

    const response = await fetch(url, {
      ...options,
      method,
      headers,
      body,
      credentials: "same-origin",
    });

    const contentType = response.headers.get("content-type") || "";
    const data = contentType.includes("application/json") ? await response.json() : null;

    if (!response.ok) {
      const error = new Error((data && data.error) || `Request failed (${response.status}).`);
      error.status = response.status;
      error.data = data;
      throw error;
    }

    return data;
  }

  return {
    get: (url) => request(url, { method: "GET" }),
    post: (url, body) => request(url, { method: "POST", body }),
    patch: (url, body) => request(url, { method: "PATCH", body }),
    del: (url, body) => request(url, { method: "DELETE", body }),
    upload: (url, formData) => request(url, { method: "POST", body: formData }),
  };
})();
