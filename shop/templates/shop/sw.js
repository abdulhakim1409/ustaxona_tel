{% load static %}
/* Service worker: oflayn sahifa va statik fayllarni keshlaydi */
const VERSION = "ustaxona-v2";
const PRECACHE = ["/offline/", "{% static 'shop/style.css' %}", "{% static 'shop/icons/icon-192.png' %}"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(VERSION).then((c) => c.addAll(PRECACHE)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== VERSION).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;               // formalar (POST) hech qachon keshlanmaydi
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  if (url.pathname.startsWith("/admin") || url.pathname.startsWith("/owner") || url.pathname.startsWith("/api") || url.pathname.includes("/panel") || url.pathname.includes("/billing")) return;

  if (req.mode === "navigate") {                  // sahifalar: avval tarmoq, bo'lmasa oflayn sahifa
    e.respondWith(fetch(req).catch(() => caches.match("/offline/")));
    return;
  }
  if (url.pathname.startsWith("/static/")) {      // statik fayllar: avval kesh
    e.respondWith(
      caches.match(req).then((hit) => hit || fetch(req).then((res) => {
        const copy = res.clone();
        caches.open(VERSION).then((c) => c.put(req, copy));
        return res;
      }))
    );
  }
});
