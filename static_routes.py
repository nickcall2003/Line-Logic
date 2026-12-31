"""
static_routes.py — favicon, app icons, PWA manifest and service worker.

Tiny static responses split out of main.py to keep it lean. No app state; just
bytes and a couple of small documents. URLs unchanged.
"""
from fastapi import APIRouter
from fastapi.responses import Response, JSONResponse, FileResponse

from app_icons import FAVICON_ICO as _FAVICON_ICO, ICON_180 as _ICON_180
try:
    from app_icons import OG_IMAGE as _OG_IMAGE
except Exception:
    _OG_IMAGE = b""

router = APIRouter()


@router.get("/app.css")
def _app_css():
    return FileResponse("app.css", media_type="text/css", headers={
        "Cache-Control": "no-cache, must-revalidate"})


@router.get("/ll-enhance.js")
def _ll_enhance_js():
    return FileResponse("ll-enhance.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache, must-revalidate"})


@router.get("/ll-stocks.js")
def _ll_stocks_js():
    return FileResponse("ll-stocks.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache, must-revalidate"})


@router.get("/favicon.ico")
def _favicon():
    import os as _os
    if _os.path.exists("favicon.ico"):
        return FileResponse("favicon.ico", media_type="image/x-icon",
                            headers={"Cache-Control": "no-cache, must-revalidate"})
    return Response(content=_FAVICON_ICO, media_type="image/x-icon",
                    headers={"Cache-Control": "no-cache, must-revalidate"})


@router.get("/logo.PNG")
@router.get("/logo.png")
def _logo():
    import os as _os
    for p in ("logo.PNG", "logo.png"):
        if _os.path.exists(p):
            return FileResponse(p, media_type="image/png",
                                headers={"Cache-Control": "no-cache, must-revalidate"})
    return Response(status_code=404)


def _png_file(*names):
    import os as _os
    for p in names:
        if _os.path.exists(p):
            return FileResponse(p, media_type="image/png",
                                headers={"Cache-Control": "no-cache, must-revalidate"})
    return Response(content=_ICON_180, media_type="image/png",
                    headers={"Cache-Control": "no-cache, must-revalidate"})


@router.get("/favicon-32x32.png")
def _favicon_png():
    return _png_file("favicon-32x32.png", "favicon-16x16.png")


@router.get("/favicon-16x16.png")
def _favicon_png16():
    return _png_file("favicon-16x16.png", "favicon-32x32.png")


@router.get("/icon-192.png")
def _icon192():
    return _png_file("icon-192.png", "apple-touch-icon.png")


@router.get("/icon-512.png")
def _icon512():
    return _png_file("icon-512.png", "icon-192.png")

@router.get("/og-image.png")
def _og_image():
    return Response(content=_OG_IMAGE, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


@router.get("/icon-180.png")
def _icon180():
    return _png_file("icon-180.png", "apple-touch-icon.png")


@router.get("/apple-touch-icon.png")
@router.get("/apple-touch-icon-precomposed.png")
def _apple_icon():
    import os as _os
    for p in ("apple-touch-icon.png", "icon-180.png"):
        if _os.path.exists(p):
            return FileResponse(p, media_type="image/png",
                                headers={"Cache-Control": "no-cache, must-revalidate"})
    return Response(content=_ICON_180, media_type="image/png",
                    headers={"Cache-Control": "no-cache, must-revalidate"})


@router.get("/manifest.json")
def _manifest():
    """PWA manifest so Line Logic installs to the home screen and launches
    full-screen like a native app."""
    return JSONResponse({
        "id": "/", "name": "Line Logic", "short_name": "Line Logic",
        "description": "Model picks, live scores and a public, locked betting record across every major sport.",
        "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#111211", "theme_color": "#111211",
        "orientation": "any", "categories": ["sports", "news"],
        "shortcuts": [
            {"name": "Today's Plays", "short_name": "Plays", "url": "/#plays",
             "icons": [{"src": "/icon-192.png", "sizes": "192x192"}]},
            {"name": "Recent Results", "short_name": "Results", "url": "/#results",
             "icons": [{"src": "/icon-192.png", "sizes": "192x192"}]},
            {"name": "Track Record", "short_name": "Record", "url": "/#record",
             "icons": [{"src": "/icon-192.png", "sizes": "192x192"}]},
        ],
        "icons": [
            {"src": "/icon-180.png", "sizes": "180x180", "type": "image/png"},
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png",
             "purpose": "any maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png",
             "purpose": "any maskable"},
        ],
    }, headers={"Cache-Control": "public, max-age=3600"})


@router.get("/sw.js")
def _service_worker():
    """Service worker: caches the app shell so it opens instantly and works
    offline, but NEVER caches /api or websocket traffic (live data stays fresh).

    v9 -> v10: the redesign (charcoal & gold, new home layout) kept showing the
    OLD cached shell on phones that had installed an earlier version — the SW was
    serving its stored copy of "/" instead of the freshly deployed index.html.
    Bumping the CACHE name forces the activate handler to delete every old cache,
    so every client fetches the new shell once and the redesign finally appears.
    """
    js = """
const CACHE = "ll-shell-v249";   // bumped: home tiles show all-time records; current NHL photos

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(["/"])).catch(()=>{}));
  self.skipWaiting();
});

self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks =>
    Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))));
  self.clients.claim();
});

// Play alerts (Web Push): one notification per batch of newly posted plays.
self.addEventListener("push", e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) { d = { body: e.data ? e.data.text() : "" }; }
  e.waitUntil(self.registration.showNotification(d.title || "Line Logic", {
    body: d.body || "New plays are posted.",
    icon: "/icon-180.png", badge: "/icon-180.png",
    tag: d.tag || "plays", renotify: true,
    data: { url: d.url || "/#plays" }
  }));
});

self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || "/#plays";
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(cs => {
    for (const c of cs) {
      if ("focus" in c) { try { c.navigate(url); } catch (_) {} return c.focus(); }
    }
    return self.clients.openWindow(url);
  }));
});

function put(key, res) {
  if (!res || !res.ok || res.type === "opaque") return;
  const copy = res.clone();
  caches.open(CACHE).then(c => c.put(key, copy)).catch(()=>{});
}

self.addEventListener("fetch", e => {
  const req = e.request;
  if (req.method !== "GET") return;

  let u;
  try { u = new URL(req.url); } catch (_) { return; }
  if (u.origin !== self.location.origin) return;
  if (u.pathname.startsWith("/api/") || u.pathname.startsWith("/ws")) return;

  const accept = req.headers.get("accept") || "";
  const isNav = req.mode === "navigate" || accept.includes("text/html");

  if (isNav) {
    e.respondWith(
      fetch(req).then(r => { put("/", r); return r; })
                .catch(() => caches.match("/").then(r => r || Response.error()))
    );
    return;
  }

  e.respondWith(
    fetch(req).then(r => { put(req, r); return r; })
              .catch(() => caches.match(req).then(r => r || Response.error()))
  );
});
"""
    return Response(content=js, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache"})
