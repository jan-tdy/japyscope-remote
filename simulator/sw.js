"use strict";

// Answers requests under ./app/<page id>/ (the Web UI iframe) by asking the page
// that owns that id, which runs the Flask app in its own Python worker. Every
// simulator tab picks a random id, so two tabs (each with its own database and
// cookies) never answer for each other. Everything else goes to the network.
const APP_PREFIX = new URL("app/", self.registration.scope).pathname;

const NO_NESTED_WORKER = "<script>navigator.serviceWorker.register = () => Promise.resolve();</script>";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

// "/japyscope-remote/simulator/app/3fa9.../status?x=1" -> { pageId: "3fa9...", path: "/status?x=1" }
function parseAppUrl(url) {
  const rest = url.pathname.slice(APP_PREFIX.length);
  const slash = rest.indexOf("/");
  return {
    pageId: slash < 0 ? rest : rest.slice(0, slash),
    path: (slash < 0 ? "/" : rest.slice(slash)) + url.search,
  };
}

async function candidatePages() {
  const pages = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  return pages.filter((page) => !new URL(page.url).pathname.startsWith(APP_PREFIX));
}

// Resolves with the reply of the page that owns `pageId`; a page with another id answers
// "not mine" at once and a page that is not a simulator never answers at all.
function askPage(page, { pageId, path }, request, body) {
  return new Promise((resolve, reject) => {
    const channel = new MessageChannel();
    const timer = setTimeout(() => reject(new Error("Simulator did not answer")), 30000);
    channel.port1.onmessage = (event) => {
      clearTimeout(timer);
      if (event.data && event.data.notMine) reject(new Error("Another simulator page"));
      else resolve(event.data);
    };
    page.postMessage({
      type: "http",
      pageId,
      method: request.method,
      path,
      contentType: request.headers.get("Content-Type") || "",
      body: body.slice(0),
    }, [channel.port2]);
  });
}

async function answer(request) {
  const target = parseAppUrl(new URL(request.url));
  const pages = target.pageId ? await candidatePages() : [];
  if (!pages.length) return new Response("Simulator page is not open.", { status: 503 });
  const body = request.method === "GET" || request.method === "HEAD" ? new ArrayBuffer(0) : await request.arrayBuffer();
  try {
    const reply = await Promise.any(pages.map((page) => askPage(page, target, request, body)));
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
