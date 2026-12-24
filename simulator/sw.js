"use strict";

// Answers requests under ./app/ (the Web UI iframe) by asking the page, which
// runs the Flask app in the Python worker. Everything else goes to the network.
const APP_PREFIX = new URL("app/", self.registration.scope).pathname;

const NO_NESTED_WORKER = "<script>navigator.serviceWorker.register = () => Promise.resolve();</script>";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

async function simulatorPage() {
  const pages = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  return pages.find((page) => !new URL(page.url).pathname.startsWith(APP_PREFIX));
}

function askPage(page, request, body) {
  return new Promise((resolve, reject) => {
    const channel = new MessageChannel();
    const timer = setTimeout(() => reject(new Error("Simulator did not answer")), 30000);
    channel.port1.onmessage = (event) => { clearTimeout(timer); resolve(event.data); };
    const url = new URL(request.url);
    page.postMessage({
      type: "http",
      method: request.method,
      path: url.pathname.slice(APP_PREFIX.length - 1) + url.search,
      contentType: request.headers.get("Content-Type") || "",
      body,
    }, [channel.port2, body]);
  });
}

async function answer(request) {
  const page = await simulatorPage();
  if (!page) return new Response("Simulator page is not open.", { status: 503 });
  const body = request.method === "GET" || request.method === "HEAD" ? new ArrayBuffer(0) : await request.arrayBuffer();
  try {
    const reply = await askPage(page, request, body);
    const headers = new Headers(reply.headers);
    const location = headers.get("Location");
    if (reply.status >= 300 && reply.status < 400 && location) {
      return Response.redirect(new URL(location, request.url).href, reply.status);
    }
    let payload = reply.body;
    if (/^text\/html/.test(headers.get("Content-Type") || "")) {
      // The Web UI registers its own service worker; inside the simulator this one already covers the scope.
      // Inserted after <head>, never ahead of the doctype (that would put the page into quirks mode).
      const html = new TextDecoder().decode(payload);
      const injected = /<head[^>]*>/i.test(html)
        ? html.replace(/<head[^>]*>/i, (tag) => tag + NO_NESTED_WORKER)
        : html.replace(/^(\s*<!doctype[^>]*>)?/i, (doctype) => doctype + NO_NESTED_WORKER);
      payload = new TextEncoder().encode(injected);
      headers.delete("Content-Length");
    }
    return new Response(request.method === "HEAD" ? null : payload, { status: reply.status, headers });
  } catch (error) {
    console.error("simulator request failed", error);
    return new Response("The simulator did not answer this request.", { status: 504 });
  }
}

self.addEventListener("fetch", (event) => {
  if (new URL(event.request.url).pathname.startsWith(APP_PREFIX)) event.respondWith(answer(event.request));
});
