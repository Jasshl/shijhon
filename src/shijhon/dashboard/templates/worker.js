// Only handle dashboard page navigations. All API calls, media, downloads,
// form posts and requests outside this installation go directly to the network.
self.addEventListener("fetch", event => {
  const request = event.request;
  if (request.method !== "GET" || request.mode !== "navigate" ||
      request.destination !== "document" || request.headers.has("Range") ||
      !request.url.startsWith(self.registration.scope)) return;

  event.respondWith(fetch(request).catch(() => new Response({{ offline|tojson }}, {
    status: 503,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store",
      "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
      "Referrer-Policy": "no-referrer"
    }
  })));
});
