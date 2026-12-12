// The page's language: index.html is compiled per language (geofed/i18n.py), with the script's own
// texts in <script id="i18n">. t(key, {name: …}) fills {name}; values may hold HTML, so pass
// what came from outside through esc() as before. tn() picks key.one or key.other by n (also {n}).
const I18N = JSON.parse(document.getElementById("i18n")?.textContent || "{}");
const t = (key, vars = {}) => (I18N[key] ?? key).replace(/\{(\w+)\}/g, (m, k) => k in vars ? String(vars[k]) : m);
const tn = (key, n, vars = {}) => t(`${key}.${n === 1 ? "one" : "other"}`, { n, ...vars });
// light, dark or the system's (theme.js); a stand-in that keeps the page working if it did not load
const theme = window.geofedTheme ?? { choice: () => "system", isDark: () => true, set() {}, onChange() {} };
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;" }[c]));
const errText = r => typeof r?.detail === "string" ? r.detail
  : Array.isArray(r?.detail) ? r.detail.map(d => `${d.loc?.at(-1)}: ${d.msg}`).join("; ") : t("error.request_failed");
// the page's language, for dates and numbers; and its decimal separator, for numbers formatted by hand
const LOCALE = document.documentElement.lang || "nl-NL";
const decimal = s => String(s).replace(".", t("format.decimal"));

// ---------------------------------------------------------------- map
// Basemap: OpenFreeMap (free vector tiles from OpenStreetMap data, no API key): dark, or positron
// in the light theme. Other styles: liberty, bright, fiord. Search still works if MapLibre can't load
// (offline, blocked CDN).
const mapStyle = () => `https://tiles.openfreemap.org/styles/${theme.isDark() ? "dark" : "positron"}`;
// The colours of what geofed draws on the map: the page's --bg and --accent per theme, and the
// regions' and the results' colours (--region, --hit: the theme's, or the ones the operator set).
// The map cannot read CSS variables, so it reads them from hidden elements (app.css: #map-colors),
// resolved for the theme that is showing.
function mapColors() {
  let probe = $("map-colors");
  if (!probe) {
    probe = document.createElement("div");
    probe.id = "map-colors"; probe.innerHTML = '<i class="c-region"></i><i class="c-hit"></i>';
    document.body.append(probe);
  }
  const css = sel => getComputedStyle(probe.querySelector(sel)).color;
  return { ...(theme.isDark() ? { bg: "#0f1418", accent: "#5fd3a6" } : { bg: "#ffffff", accent: "#11815b" }),
           region: css(".c-region"), hit: css(".c-hit") };
}
function mapPaint(m) {
  const { bg, accent, region, hit } = mapColors();
  const set = (layer, prop, v) => { if (m.getLayer(layer)) m.setPaintProperty(layer, prop, v); };
  // each region and its results in the colours its own node set (gossip: colors), else this page's
  const own = fallback => ["to-color", ["coalesce", ["get", "color"], fallback]];
  set("region-fill", "fill-color", own(region)); set("region-line", "line-color", own(region)); set("region-line-down", "line-color", own(region));
  set("hit-circle", "circle-color", own(hit)); set("hit-circle", "circle-stroke-color", bg);
  set("edit-fill", "fill-color", accent); set("edit-line", "line-color", accent);
  set("edit-mid", "circle-color", bg); set("edit-mid", "circle-stroke-color", accent);
  set("edit-vert", "circle-color", accent); set("edit-vert", "circle-stroke-color", bg);
  set("g-fill", "fill-color", accent); set("g-line", "line-color", accent);
}
// Dutch place names where OpenStreetMap has them, otherwise the local name
const dutchNames = layers => layers.map(l => l.type === "symbol" && l.layout?.["text-field"]
  ? { ...l, layout: { ...l.layout, "text-field": ["coalesce", ["get", "name:nl"], ["get", "name"]] } } : l);
// Another theme: the other basemap, with geofed's own sources and layers (and their data) carried
// over. They are taken from the last style that had finished loading, so switching again while the
// new basemap still loads (clicking through the themes) keeps them too.
const OWN_SOURCES = new Set(["regions", "hits", "edit-shape", "edit-verts", "edit-mids", "area"]);
const ownStyle = new WeakMap();
function restyle(m) {
  if (!m) return;
  const st = m.getStyle();  // tiles may still be loading: what counts is that geofed's layers are in it
  if (st?.layers?.some(l => OWN_SOURCES.has(l.source)))
    ownStyle.set(m, { sources: Object.fromEntries(Object.entries(st.sources).filter(([k]) => OWN_SOURCES.has(k))),
                      layers: st.layers.filter(l => OWN_SOURCES.has(l.source)) });
  const own = ownStyle.get(m);
  m.once("style.load", () => mapPaint(m));
  m.setStyle(mapStyle(), { diff: false, transformStyle: (_, next) => own
    ? { ...next, sources: { ...next.sources, ...own.sources }, layers: [...dutchNames(next.layers), ...own.layers] }
    : next });
}
const HAS_MAP = !!window.maplibregl;
const empty = () => ({ type: "FeatureCollection", features: [] });
let map = null, mapReady = Promise.resolve();
let view = "search";
if (HAS_MAP) {
  map = new maplibregl.Map({ container: "map", style: mapStyle(), center: [10, 30], zoom: 0.4, attributionControl: { compact: true } });
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
  // The OpenFreeMap style references a few icons its sprite lacks; fill them with a blank image to silence warnings.
  map.on("styleimagemissing", e => map.addImage(e.id, { width: 1, height: 1, data: new Uint8Array(4) }));
  mapReady = new Promise(resolve => map.on("load", () => {
    // the map card is small: start with the attribution collapsed to its (i) button
    document.querySelector(".maplibregl-ctrl-attrib")?.classList.remove("maplibregl-compact-show");
    for (const l of dutchNames(map.getStyle().layers))
      if (l.type === "symbol" && l.layout?.["text-field"]) map.setLayoutProperty(l.id, "text-field", l.layout["text-field"]);
    map.addSource("regions", { type: "geojson", data: empty() });
    map.addSource("hits", { type: "geojson", data: empty() });
    map.addLayer({ id: "region-fill", type: "fill", source: "regions",
      paint: { "fill-opacity": ["case", ["get", "alive"], 0.07, 0.02] } });
    map.addLayer({ id: "region-line", type: "line", source: "regions", filter: ["get", "alive"],
      paint: { "line-width": ["case", ["get", "self"], 2.6, 1.2] } });
    map.addLayer({ id: "region-line-down", type: "line", source: "regions", filter: ["!", ["get", "alive"]],
      paint: { "line-width": 1.2, "line-dasharray": [3, 3] } });
    map.addLayer({ id: "hit-circle", type: "circle", source: "hits",
      paint: { "circle-radius": 6, "circle-opacity": 0.85, "circle-stroke-width": 1.5 } });

    // Region tooltip on hover. Regions nest (e.g. vught inside noord-brabant), so list every region under the cursor.
    const tip = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 12 });
    map.on("mousemove", "region-fill", e => {
      if (edit || isCrawlNode(selfId)) { tip.remove(); return; }  // a crawl node: no region info box
      if (map.queryRenderedFeatures(e.point, { layers: ["hit-circle"] }).length) { tip.remove(); return; }
      const seen = new Set(), lines = [];
      for (const f of e.features) {
        const p = f.properties; if (seen.has(p.id)) continue; seen.add(p.id);
        const info = { name: esc(regionName(peers[p.id])), state: p.alive ? t("map.tip.online") : t("map.tip.offline"), docs: p.doc_count };
        lines.push(`<span class="dot" style="background:${nodeColor(p.id, "region") || "var(--region)"}"></span>` + (isCrawlNode(p.id) ? t("map.tip.crawl", info)
          : t("map.tip.aggregator", { ...info, nodes: leavesUnder(p.id).length })));
      }
      tip.setLngLat(e.lngLat).setHTML(lines.join("<br>")).addTo(map);
    });
    map.on("mouseleave", "region-fill", () => tip.remove());

    // clicking a result dot highlights that result in the list
    map.on("click", "hit-circle", e => {
      const p = e.features[0].properties;
      showPopup(e.features[0].geometry.coordinates, hitPopupHtml(p));
      const el = $("hit-" + p.idx);
      if (el) { el.scrollIntoView({ behavior: "smooth", block: "center" }); flash(el); }
    });
    map.on("mouseenter", "hit-circle", () => map.getCanvas().style.cursor = "pointer");
    map.on("mouseleave", "hit-circle", () => map.getCanvas().style.cursor = "");
    // region editor (Instellingen): the outline being edited, its corners and the midpoints between them
    for (const s of ["edit-shape", "edit-verts", "edit-mids"]) map.addSource(s, { type: "geojson", data: empty() });
    map.addLayer({ id: "edit-fill", type: "fill", source: "edit-shape", paint: { "fill-opacity": 0.12 } });
    map.addLayer({ id: "edit-line", type: "line", source: "edit-shape", paint: { "line-width": 2 } });
    map.addLayer({ id: "edit-mid", type: "circle", source: "edit-mids", paint: { "circle-radius": 3.5, "circle-stroke-width": 1.5 } });
    map.addLayer({ id: "edit-vert", type: "circle", source: "edit-verts", paint: { "circle-radius": 6, "circle-stroke-width": 1.5 } });
    mapPaint(map);  // the colours, in the current theme
    // Grabbing a corner: decided before MapLibre sees the press (capture phase), so the map's own
    // drag-to-pan never starts; panning elsewhere on the map keeps working.
    const grab = ev => {
      if (!edit || (ev.button !== undefined && ev.button !== 0)) return;
      const pt = ev.touches ? ev.touches[0] : ev;
      const box = map.getCanvas().getBoundingClientRect(), x = pt.clientX - box.left, y = pt.clientY - box.top;
      const hit = map.queryRenderedFeatures([[x - 7, y - 7], [x + 7, y + 7]], { layers: ["edit-vert"] })[0];
      if (!hit) return;
      map.dragPan.disable();
      const f = hit.properties;
      dragging = { p: f.p, r: f.r, i: f.i };
      map.getCanvas().style.cursor = "grabbing";
    };
    const release = () => {
      if (!dragging) return;
      dragging = null;
      map.getCanvas().style.cursor = "";
      map.dragPan.enable();
    };
    map.getContainer().addEventListener("mousedown", grab, true);
    map.getContainer().addEventListener("touchstart", grab, { capture: true, passive: true });
    addEventListener("mouseup", release);
    addEventListener("touchend", release);
    const move = e => {
      if (!dragging || !edit) return;
      edit.polys[dragging.p][dragging.r][dragging.i] = [+e.lngLat.lng.toFixed(7), +e.lngLat.lat.toFixed(7)];
      drawEdit();
    };
    map.on("mousemove", move);
    map.on("touchmove", move);
    map.on("click", "edit-mid", e => {
      if (!edit) return;
      const f = e.features[0].properties, [lon, lat] = e.features[0].geometry.coordinates;
      edit.polys[f.p][f.r].splice(f.i + 1, 0, [+lon.toFixed(7), +lat.toFixed(7)]);
      drawEdit();
    });
    map.on("contextmenu", "edit-vert", e => {
      if (!edit) return;
      e.preventDefault(); e.originalEvent.preventDefault();  // no browser menu
      const f = e.features[0].properties, ring = edit.polys[f.p][f.r];
      if (ring.length <= 3) { rmsg(t("region.min_vertices"), "err"); return; }
      ring.splice(f.i, 1);
      drawEdit();
    });
    for (const layer of ["edit-vert", "edit-mid"]) {
      map.on("mouseenter", layer, () => { if (!dragging) map.getCanvas().style.cursor = layer === "edit-vert" ? "grab" : "copy"; });
      map.on("mouseleave", layer, () => { if (!dragging) map.getCanvas().style.cursor = ""; });
    }
    resolve();
  }));
} else {
  $("map").innerHTML = '<p style="padding:20px;color:var(--mute)">' + t("map.unavailable") + '</p>';
}
let popup = null;
function showPopup(lngLat, html) {
  popup?.remove();
  popup = new maplibregl.Popup({ offset: 10, maxWidth: "260px" }).setLngLat(lngLat).setHTML(html).addTo(map);
}
const hitPopupHtml = p => p.url
  ? `<a href="${esc(p.url)}" target="_blank" rel="noopener"><b>${esc(p.title)}</b></a><br>${esc(p.owner)}`
  : `<b>${esc(p.title)}</b><br>${esc(p.owner)}`;
const flash = el => { el.classList.add("flash"); setTimeout(() => el.classList.remove("flash"), 1200); };
// A peer's region may be a Feature, FeatureCollection or bare geometry.
const featuresOf = g => !g ? [] : g.type === "FeatureCollection" ? g.features
  : g.type === "Feature" ? [g] : [{ type: "Feature", geometry: g, properties: {} }];
function boundsOf(coordsOrGeojson) {
  let w = 180, s = 90, e = -180, n = -90;
  const walk = c => typeof c[0] === "number"
    ? (w = Math.min(w, c[0]), e = Math.max(e, c[0]), s = Math.min(s, c[1]), n = Math.max(n, c[1])) : c.forEach(walk);
  if (Array.isArray(coordsOrGeojson)) walk(coordsOrGeojson);
  else featuresOf(coordsOrGeojson).forEach(f => walk(f.geometry.coordinates));
  return [[w, s], [e, n]];
}

// ---------------------------------------------------------------- views & URL state
// The page state lives in the URL (?q=… or ?view=sites), so back/forward and shared links work.
function align() {
  if (document.body.classList.contains("home")) return;
  const m = document.querySelector("main");
  m.style.marginLeft = innerWidth > 1150 ? Math.max(0, $("f").getBoundingClientRect().left - 28) + "px" : "";
}
addEventListener("resize", align);
function setView(v) {
  view = v;
  const home = v === "search" && !$("q").value.trim() && !type;
  document.body.classList.toggle("home", home);
  align();
  if (home && selfName) document.title = `${selfName} — geofed`;
  document.body.classList.toggle("v-sites", v === "sites");
  document.body.classList.toggle("v-contact", v === "contact");
  document.body.classList.toggle("v-settings", v === "settings");
  if (v !== "settings") stopEdit();
  $("v-search").hidden = v !== "search";
  $("v-sites").hidden = v !== "sites";
  $("v-status").hidden = v !== "status";
  $("v-settings").hidden = v !== "settings";
  $("v-contact").hidden = v !== "contact";
  $("nav-contact").classList.toggle("on", v === "contact");
  if (v === "contact") { document.title = `${t("nav.contact")}${selfName ? " · " + selfName : ""} — geofed`; loadContact(); }
  $("nav-settings").classList.toggle("on", v === "settings");
  if (v === "settings") { document.title = `${t("nav.settings")}${selfName ? " · " + selfName : ""} — geofed`; loadSettings(); }
  $("nav-status").classList.toggle("on", v === "status");
  if (v === "status") { document.title = `${t("nav.status")}${selfName ? " · " + selfName : ""} — geofed`; loadStatus(); }
  $("nav-search").classList.toggle("on", v === "search");
  $("nav-sites").classList.toggle("on", v === "sites");
  if (HAS_MAP) mapReady.then(() => {
    map.resize();
    map.setLayoutProperty("hit-circle", "visibility", v === "search" ? "visible" : "none");
  });
  if (v === "sites") loadSites();
}
// "All", "News" or "Events": which kind of result the search returns
let type = "";
const searchUrl = (q, t) => {
  const p = new URLSearchParams();
  if (q) p.set("q", q);
  if (t) p.set("type", t);
  return "/" + (p.toString() ? "?" + p : "");
};
// a phone (same width as the CSS media query): search and read only, without the map
const phone = matchMedia("(max-width: 820px)");
phone.addEventListener("change", () => {
  if (phone.matches && view === "settings") { history.replaceState(null, "", "/"); fromUrl(); }
  if (HAS_MAP && !phone.matches) mapReady.then(() => map.resize());  // the map was hidden: it has no size yet
});
function fromUrl() {
  const p = new URLSearchParams(location.search);
  $("q").value = p.get("q") || "";
  type = ["news", "event"].includes(p.get("type")) ? p.get("type") : "";
  document.querySelectorAll("#types a").forEach(a => a.classList.toggle("on", a.dataset.type === type));
  if (location.pathname === "/contact" || p.get("view") === "contact") setView("contact");
  else if (p.get("view") === "sites") setView("sites");
  else if (p.get("view") === "status") setView("status");
  else if (p.get("view") === "settings" && !phone.matches && !document.body.classList.contains("locked")) setView("settings");  // no managing the node on a phone
  else if (p.get("view") === "settings" && !phone.matches) {  // only for the operator: log in first, then it opens
    history.replaceState(null, "", "/"); setView("search");
    login(t("login.why.settings")).then(ok => {
      if (ok) { history.replaceState(null, "", "/?view=settings"); fromUrl(); }
    });
  }
  else { setView("search"); k = want = PAGE; if ($("q").value.trim() || type) search(null, true); }
}
document.querySelectorAll("#types a, .quick a").forEach(a => a.addEventListener("click", ev => {
  ev.preventDefault();
  history.pushState(null, "", searchUrl($("q").value.trim(), a.dataset.type)); fromUrl();
}));
window.addEventListener("popstate", fromUrl);
for (const [id, url] of [["logo", "/"], ["nav-search", null], ["nav-sites", "/?view=sites"], ["nav-status", "/?view=status"], ["nav-settings", "/?view=settings"], ["nav-contact", "/contact"]]) {
  $(id).addEventListener("click", ev => {
    ev.preventDefault();
    const target = url ?? searchUrl($("q").value.trim(), type);
    if (id === "logo") $("q").value = "";
    history.pushState(null, "", target); fromUrl();
  });
}
// "/" focuses the search box, like most search engines
document.addEventListener("keydown", e => {
  if (e.key === "/" && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) { e.preventDefault(); $("q").focus(); }
});

// ---------------------------------------------------------------- regions
let peers = {}, selfId = null, selfName = "", hitsFramed = false;
let crawlOnly = false;  // a crawl node: its status page only has the missed searches, for its operator
const statusNav = () => $("nav-status").hidden = crawlOnly && document.body.classList.contains("locked");
const regionName = p => p?.name || featuresOf(p?.region).map(f => f.properties?.name).find(Boolean) || p?.id || "";
// The outlines, by version: the peer list says each one's version (region_v), and an outline is
// fetched only when that changes. Until it is here a region is drawn as its bounding box.
const outlines = {};  // id -> {v, region, at}
const boxOf = b => ({ type: "Polygon", coordinates: [[[b[0], b[1]], [b[2], b[1]], [b[2], b[3]], [b[0], b[3]], [b[0], b[1]]]] });
async function fetchOutlines(list) {
  const now = Date.now();
  await Promise.all(list.filter(p => outlines[p.id]?.v !== p.region_v || (!outlines[p.id].region && now - outlines[p.id].at > 30000))
    .map(async p => {
      outlines[p.id] = { v: p.region_v, region: outlines[p.id]?.region || null, at: now };
      try {
        const res = await fetch(`/federation/region/${encodeURIComponent(p.id)}`);
        if (!res.ok) return;
        const o = await res.json();
        outlines[p.id] = { v: o.region_v, region: o.region, at: now };
      } catch { /* the box until next time */ }
    }));
}
// Which region this node serves: shown next to the logo, in the tab title and on the map.
// the crawl nodes below an aggregator (they hold the documents)
function leavesUnder(id, seen = new Set()) {
  const p = peers[id];
  if (seen.has(id)) return [];
  if (!p) return [id];  // configured but never seen: a crawl node that is not running
  seen.add(id);
  return p.role === "aggregator" ? (p.children || []).flatMap(c => leavesUnder(c, seen)) : [id];
}
// a crawl node holds an index; "gemeente" is its role as older nodes still report it
const isCrawlRole = role => !role || role === "crawl" || role === "gemeente";
const isCrawlNode = id => isCrawlRole(peers[id]?.role);
const isCrawlNodeRole = r => isCrawlRole(r.peers.find(p => p.id === r.self)?.role);
function showSelf(p) {
  if (selfId && regionName(p) === selfName) return;
  const first = !selfId;
  selfId = p.id; selfName = regionName(p);
  if (view === "contact") loadContact();  // now with the region's name
  const here = $("here");
  here.innerHTML = `<span class="dot"></span>${esc(selfName)}`;
  const n = isCrawlNode(p.id) ? 0 : leavesUnder(p.id).length;
  here.title = n ? t("here.title.aggregator", { name: selfName }) : t("here.title.crawl", { name: selfName });
  crawlOnly = !n && isCrawlNode(p.id); statusNav();
  here.hidden = false;
  const online = leavesUnder(p.id).filter(id => peers[id]?.alive).length;
  $("tagline").textContent = n ? t("tagline.aggregator", { name: selfName, online, n }) : t("tagline.crawl", { name: selfName });
  document.title = !$("q").value.trim() && !type && view === "search" ? `${selfName} — geofed`
    : document.title.replace(/— geofed$/, `— geofed ${selfName}`);
  align();
  if (HAS_MAP) mapReady.then(() => {
    const [[w, s], [e, n]] = boundsOf(p.region);
    if (first && !hitsFramed && e - w < 300) map.fitBounds([[w, s], [e, n]], { padding: 30, maxZoom: 12, duration: 0 });
  });
}
$("here").addEventListener("click", ev => {
  ev.preventDefault();
  if (HAS_MAP && selfId && peers[selfId]) map.fitBounds(boundsOf(peers[selfId].region), { padding: 30, maxZoom: 12 });
});
async function loadPeers() {
  try {
    const r = await (await fetch("/federation/peers?outlines=false")).json();
    const features = [];
    // the outlines this page draws: a crawl node only its own, an aggregator all of them
    await fetchOutlines(isCrawlNodeRole(r) ? r.peers.filter(p => p.id === r.self) : r.peers);
    peers = {};
    for (const p of r.peers.sort((a, b) => a.id.localeCompare(b.id))) {
      p.region = outlines[p.id]?.v === p.region_v && outlines[p.id].region ? outlines[p.id].region
        : outlines[p.id]?.region || (p.bbox ? boxOf(p.bbox) : null);
      peers[p.id] = p;
    }
    // a crawl node is about itself only: no count of other regions under its map
    $("who").hidden = isCrawlNode(r.self);
    $("who").textContent = t("map.who", { name: regionName(peers[r.self]) || r.self, online: r.peers.filter(p => p.alive).length, total: r.peers.length });
    // a crawl node shows only its own region; an aggregator shows the regions around and below it
    const shown = isCrawlNode(r.self) ? r.peers.filter(p => p.id === r.self) : r.peers;
    for (const p of shown) {
      if (p.id === r.self && !nodeReady) continue;  // not set up: its "region" is the whole world
      for (const f of featuresOf(p.region))
        features.push({ type: "Feature", geometry: f.geometry,
          properties: { id: p.id, alive: p.alive, doc_count: p.doc_count, self: p.id === r.self, color: nodeColor(p.id, "region") } });
    }
    if (peers[r.self]) showSelf(peers[r.self]);
    fillRegionSelect(r.self);
    if (HAS_MAP) { await mapReady; map.getSource("regions").setData({ type: "FeatureCollection", features }); }
  } catch (e) { $("who").hidden = false; $("who").textContent = t("error.unreachable"); }
}

// ---------------------------------------------------------------- search
const PAGE = 10;
let k = PAGE;      // results asked for
let want = PAGE;   // results to show: more than k when a place's pages go into its card
// a search that found little: sent along with the next one within a minute, so the node's
// missed log knows what people searched instead (the node itself does not link searches)
const FEW = 3, FOLLOW_MS = 60_000;
let lastMiss = null;

// A snippet around the first query word, with the query words in bold.
function snippet(body, terms, len = 260) {
  const text = String(body || "").replace(/\s+/g, " ").trim();
  const norm = s => s.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
  const lower = norm(text);
  let at = -1;
  for (const t of terms) { const i = lower.indexOf(t); if (i >= 0 && (at < 0 || i < at)) at = i; }
  let start = at > 80 ? text.lastIndexOf(" ", at - 60) + 1 : 0;
  let out = text.slice(start, start + len);
  if (start + len < text.length) out = out.replace(/\s+\S*$/, "") + " …";
  if (start > 0) out = "… " + out;
  let html = esc(out);
  if (terms.length) {
    const re = new RegExp("(" + terms.map(t => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")", "gi");
    // match on the accent-stripped text, then bold the same spans of the original
    const plain = norm(out), marks = [];
    for (const m of plain.matchAll(re)) marks.push([m.index, m.index + m[0].length]);
    if (marks.length) {
      let res = "", pos = 0;
      for (const [a, b] of marks) { res += esc(out.slice(pos, a)) + "<mark>" + esc(out.slice(a, b)) + "</mark>"; pos = b; }
      html = res + esc(out.slice(pos));
    }
  }
  return html;
}

// ---- dates on results
const dayOf = iso => new Date(iso.slice(0, 10) + "T12:00:00");
const hasTime = iso => iso.length > 10;
const fmtDate = iso => dayOf(iso).toLocaleDateString(LOCALE, { day: "numeric", month: "short", year: "numeric" });
const fmtTime = iso => iso.slice(11, 16);
const isoDay = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const todayIso = () => isoDay(new Date());  // the local day, not UTC's
// When an event really ends: an end at midnight on a later day is the end of the day before
// (visitvught.nl: a run on 20 Dec "ends" 21 Dec 00:00), so that day, without a time.
function endOf(h) {
  if (!h.ends) return null;
  if (fmtTime(h.ends) === "00:00" && h.ends.slice(0, 10) > h.date.slice(0, 10)) {
    const d = dayOf(h.ends); d.setDate(d.getDate() - 1); return isoDay(d);
  }
  return h.ends;
}
const lastDay = h => (endOf(h) || h.date).slice(0, 10);
function dateTile(h) {
  const start = h.date.slice(0, 10), last = lastDay(h), today = todayIso();
  // started and still running (an exhibition, a market until February): until when, not a day gone by
  const running = start < today && last >= today;
  const d = dayOf(running ? last : start), month = esc(d.toLocaleDateString(LOCALE, { month: "short" }).replace(".", ""));
  return `<div class="tile${last < today ? " past" : ""}" title="${esc(last > start ? t("date.range", { from: fmtDate(start), to: fmtDate(last) }) : fmtDate(start))}">
    <div class="m">${running ? t("date.until") : month}</div>
    <div class="d">${d.getDate()}</div>
    <div class="w">${running ? month : esc(d.toLocaleDateString(LOCALE, { weekday: "short" }))}</div></div>`;
}
function eventLine(h) {
  const parts = [], end = endOf(h);
  const allDay = fmtTime(h.date) === "00:00" && (!end || !hasTime(end) || fmtTime(end) === "23:59");
  let when = fmtDate(h.date) + (allDay ? " · " + t("event.all_day") : hasTime(h.date) ? " · " + fmtTime(h.date) : "");
  if (allDay) { if (end && end.slice(0, 10) !== h.date.slice(0, 10)) when += " – " + fmtDate(end); }
  else if (end && end !== h.date && hasTime(end)) when += (end.slice(0, 10) === h.date.slice(0, 10) ? "–" : " – " + fmtDate(end) + " ") + fmtTime(end);
  else if (end && end.slice(0, 10) !== h.date.slice(0, 10)) when += " – " + fmtDate(end);
  parts.push(esc(when));
  if (h.venue) parts.push(esc(h.venue));
  const cancelled = (h.tags || []).includes("cancelled") ? `<span class="badge">${t("event.cancelled")}</span> · ` : "";
  return cancelled + parts.join(" · ");
}

// the crawl node a result comes from, as a link to it with the same search (?q=…&type=…)
// the colour a node set for its region or its results (gossip: colors), or null: this page's
const nodeColor = (id, which) => { const c = peers[id]?.colors?.[which]; return /^#[0-9a-f]{6}$/i.test(c || "") ? c : null; };
function nodeLink(id) {
  const c = nodeColor(id, "hit");
  const name = `<span class="dot hit-dot"${c ? ` style="background:${c}"` : ""}></span>${esc(regionName(peers[id]) || id)}`;
  const url = peers[id]?.url;
  if (!url || id === selfId) return `<span>${name}</span>`;
  return `<a class="node" href="${esc(url.replace(/\/$/, "") + "/" + location.search)}" title="${t("hit.node_link", { name: esc(regionName(peers[id]) || id) })}">${name}</a>`;
}
function crumb(url) {
  try {
    const u = new URL(url);
    const host = u.hostname.replace(/^www\./, "");
    const path = (u.pathname + u.search).replace(/\/$/, "").split("/").filter(Boolean).map(decodeURIComponent).join(" › ");
    return { host, path: path ? " › " + path : "" };
  } catch { return { host: url, path: "" }; }
}

async function search(ev, frame = !!ev) {
  if (ev) { ev.preventDefault(); k = want = PAGE; }
  const q = $("q").value.trim();
  if (!q && !type) { history.pushState(null, "", "/"); fromUrl(); return; }
  if (ev) {
    const url = searchUrl(q, type);
    if (location.pathname + location.search !== url) history.pushState(null, "", url);
  }
  if (view !== "search" || document.body.classList.contains("home")) setView("search");
  const label = type === "news" ? t("search.label.news") : type === "event" ? t("search.label.event") : "";
  document.title = `${q || label}${q && label ? " · " + label : ""} — geofed${selfName ? " " + selfName : ""}`;
  const params = new URLSearchParams({ q, k: q ? k : PAGE });
  if (type) params.set("kind", type);
  // events: upcoming, the next one first; news: the most recent first, also when searching (the
  // words only choose which). All: relevance, with fresh news and near events boosted.
  if (type === "event") { params.set("upcoming", "true"); params.set("sort", "soonest"); }
  if (type === "news") params.set("sort", "newest");
  if (q && lastMiss && lastMiss.q !== q && Date.now() - lastMiss.t < FOLLOW_MS) params.set("prev", lastMiss.q);
  let res, r;
  try { res = await fetch("/search?" + params); r = await res.json(); }
  catch { $("meta").textContent = t("search.unreachable"); $("meta").className = "meta err"; return; }
  if (!res.ok) { $("meta").textContent = errText(r); $("meta").className = "meta err"; $("hits").innerHTML = ""; return; }

  $("meta").className = "meta";
  if (q && q !== lastMiss?.q) lastMiss = r.hits.length < FEW ? { q, t: Date.now() } : null;
  const n = r.hits.length;
  const browsing = !q;  // a tab without a search: just the latest items, no paging
  const count = browsing ? tn(type === "event" ? "search.browse.event" : "search.browse.news", n)
    : tn(type === "event" ? "search.count.event" : type === "news" ? "search.count.news" : "search.count.all", n, { plus: n >= k ? "+" : "" });
  const searched = Object.values(r.nodes).filter(n => n.status === "ok").length;
  // slow: it is up, but the search did not wait for it (its usual answer time had long passed)
  const slow = Object.values(r.nodes).filter(n => n.status === "slow").length;
  const offline = Object.keys(r.nodes).length - searched - slow;
  $("meta").innerHTML = t("search.meta", { count, secs: decimal((r.took_ms / 1000).toFixed(2)),
      scope: isCrawlNode(r.coordinator) ? t("search.meta.only", { name: esc(selfName || r.coordinator) }) : tn("search.meta.searched", searched) }) +
    (slow ? ` · ${tn("search.meta.slow", slow)}` : "") +
    (offline ? ` · <a href="/?view=status" class="to-status">${t("search.meta.offline", { n: offline })}</a>` : "");

  popup?.remove();
  // bold the query words and the variants the search also matched (spelling, compound words)
  const terms = [...(r.terms || []), ...Object.values(r.expanded || {}).flat()];
  // a word that occurs nowhere was matched by its spelling variant: say so, like search engines do
  const spell = r.spelling || {};
  if (Object.keys(spell).length) {
    const fixed = (r.terms || []).map(t => spell[t]?.[0] ?? t).join(" ");
    $("meta").insertAdjacentHTML("afterbegin",
      `<span class="spell">${t("search.spelling", { q: `<a id="spell-fix"><b>${esc(fixed)}</b></a>` })}</span>`);
    $("spell-fix").onclick = () => { $("q").value = fixed; search(new Event("submit")); };
  }
  const hitFeatures = [];
  const list = $("hits");
  if (!r.hits.length) {
    const what = type === "event" ? "event" : type === "news" ? "news" : "all";  // search.empty.{event,news,all}[_q]
    list.innerHTML = `<div class="empty"><p>${t(`search.empty.${what}${q ? "_q" : ""}`, { q: esc(q) })}</p>` +
      `<p>${t("search.empty.hint")}</p>` +
      (q && isCrawlNode(selfId) ? `<p>${t("search.empty.propose", { link: `<a href="/?view=sites#voorstellen" class="to-propose">${t("search.empty.propose_link")}</a>` })}</p>` : "") + `</div>`;
  } else {
  // a place is shown once, as a card, with its first result; its other pages in the results go
  // into that card (placePages) instead of each being a result of its own
  const asPlace = h => h.site_place && !(h.kind === "event" && h.date) && h.kind !== "news";
  const pagesOf = new Map();  // place url → its results, best first
  for (const h of r.hits) if (asPlace(h)) pagesOf.set(h.site_place.url, [...(pagesOf.get(h.site_place.url) || []), h]);
  const cards = new Set();
  list.innerHTML = r.hits.map((h, i) => {
    const c = h.url ? crumb(h.url) : null;
    const title = h.url ? `<a href="${esc(h.url)}" target="_blank" rel="noopener">${esc(h.title)}</a>` : `<span class="nolink">${esc(h.title)}</span>`;
    const ev = h.kind === "event" && h.date;
    const when = h.kind === "news" && h.date
      ? `<div class="when"><span class="badge">${t("hit.news")}</span><span>${esc(fmtDate(h.date))}</span><span class="ago">${esc(ago(h.date))}</span></div>` : "";
    const hmeta = `<div class="hmeta" title="${t("hit.meta", { score: h.score.toFixed(3), node: esc(h.served_by) })}">
        ${nodeLink(h.owner)}
        ${!h.location ? `<span title="${t("hit.whole_area.title")}">${t("hit.whole_area")}</span>` : ""}
        ${h.distance_km != null ? `<span>${t("hit.distance", { km: decimal(h.distance_km) })}</span>` : ""}
        ${h.location && HAS_MAP ? `<button class="onmap" data-i="${i}">${t("hit.show_on_map")}</button>` : ""}
      </div>`;
    if (asPlace(h)) {
      if (cards.has(h.site_place.url)) return "";  // in its place's card already
      cards.add(h.site_place.url);
      return `<div class="hit biz" id="hit-${i}">${placeCard(h)}
        <div class="found"><span class="f">${t("place.found_on")}</span> ${title}</div>
        <div class="snip">${snippet(h.body, terms)}</div>
        ${placePages(pagesOf.get(h.site_place.url).slice(1))}${hmeta}</div>`;
    }
    return `<div class="hit${ev ? " event" : ""}" id="hit-${i}">
      ${ev ? dateTile(h) : ""}
      ${c ? `<a class="crumb" href="${esc(h.url)}" target="_blank" rel="noopener" tabindex="-1">
               <span class="fav">${esc(c.host[0]?.toUpperCase() || "?")}</span>
               <span class="cw"><span class="site">${esc(c.host)}${kindBadges(h.site_tags)}</span><span class="path">${esc(c.path)}</span></span></a>` : ""}
      <h3>${title}</h3>
      ${ev ? `<div class="evmeta">${eventLine(h)}</div>` : ""}
      ${when}<div class="snip">${snippet(h.body, terms)}</div>
      ${hmeta}</div>`;
  }).join("");
  }
  // a place's pages went into its card: ask for more until the page shows as many results as wanted
  const shown = list.querySelectorAll("#hits > .hit").length;
  if (r.hits.length && !browsing && shown < want && r.hits.length >= k && k < 100) {
    k = Math.min(100, k + want - shown);
    return search(null, frame);
  }
  r.hits.forEach((h, i) => {
    if (!h.location || !$(`hit-${i}`)) return;  // in its place's card: the card's own dot stands for it
    const lngLat = [h.location.lon, h.location.lat];
    hitFeatures.push({ type: "Feature", geometry: { type: "Point", coordinates: lngLat },
      properties: { idx: i, title: h.title, url: h.url || "", owner: h.owner, color: nodeColor(h.owner, "hit") } });
    const btn = list.querySelector(`button[data-i="${i}"]`);
    if (btn) btn.onclick = () => {
      map.flyTo({ center: lngLat, zoom: Math.max(map.getZoom(), 12) });
      showPopup(lngLat, hitPopupHtml({ title: h.title, url: h.url, owner: h.owner }));
    };
  });
  $("more").hidden = browsing || r.hits.length < k || k >= 100;

  if (HAS_MAP) {
    await mapReady;
    map.getSource("hits").setData({ type: "FeatureCollection", features: hitFeatures });
    // frame the results
    if (hitFeatures.length && frame) hitsFramed = true;
    if (hitFeatures.length && frame)
      map.fitBounds(boundsOf(hitFeatures.map(f => f.geometry.coordinates)), { padding: 40, maxZoom: 11, duration: 600 });
  }
}
$("f").addEventListener("submit", search);
$("more").onclick = () => { want += PAGE; k = Math.min(100, k + PAGE); search(); };

// ---------------------------------------------------------------- hand-picked sites
// Each crawl node keeps its own crawl list and crawls it. A page gets a position only from
// clear evidence (its own coordinates, the site's pin or address); otherwise it is about the whole region.
let region = null;
const msg = (text, cls = "") => { $("s-msg").textContent = text; $("s-msg").className = "meta " + cls; };
// "… wordt gecrawld": shown until those crawls are over (ids null: every crawl), then gone (loadSites)
let crawlMsg = null;
const msgWhileCrawling = (text, ids = null) => { msg(text, "ok"); crawlMsg = { text, ids }; };
// a visitor proposes a website: it joins the operator's suggestions; nothing is crawled until they add it
const pmsg = (text, cls = "") => { $("p-msg").textContent = text; $("p-msg").className = "meta " + cls; };
$("voorstellen").addEventListener("submit", async ev => {
  ev.preventDefault();
  const body = { url: $("p-url").value.trim(), name: $("p-name").value.trim(), note: $("p-note").value.trim(), website: $("p-website").value };
  $("p-send").disabled = true;
  try {
    const res = await fetch(`/regions/${encodeURIComponent(region)}/sites/proposals`,
      { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const r = await res.json();
    if (!res.ok) { pmsg(errText(r), "err"); return; }
    if (r.status === "listed") { pmsg(t("propose.listed", { name: r.name })); return; }
    pmsg(r.status === "again" ? t("propose.again") : r.status === "known" ? t("propose.known") : t("propose.thanks"));
    $("voorstellen").reset();
  } catch { pmsg(t("propose.unreachable"), "err"); }
  finally { $("p-send").disabled = false; }
});

// A node manages and crawls only its own sites: a crawl node its own, an aggregator none.
function fillRegionSelect(self) {
  const own = isCrawlNode(self), first = region === null && own;
  region = own ? self : null;
  if (first && view === "sites") loadSites();  // the page opened on Sites before this node knew its region
  $("nav-sites").hidden = !own;
  $("s-new").hidden = !own;
  $("s-lead").hidden = !own;
  $("s-title").textContent = own ? t("sites.title.own", { name: regionName(peers[self]) }) : t("sites.title.none");
  const el = $("s-elsewhere");
  el.hidden = own;
  if (!own) {
    const links = leavesUnder(self).filter(id => peers[id]?.url)
      .map(id => `<a href="${esc(peers[id].url)}/?view=sites" target="_blank" rel="noopener">${esc(regionName(peers[id]))}</a>`);
    const name = esc(regionName(peers[self]));
    const html = links.length ? t("sites.elsewhere.links", { name, links: links.join(", ") }) : t("sites.elsewhere", { name });
    if (el.dataset.html !== html) { el.innerHTML = html; el.dataset.html = html; }
  }
}

// coordinates → "Taalstraat 1, 5261 BD Vught" (the node looks it up once and caches it)
const addresses = new Map();
const addrKey = loc => `${loc.lat.toFixed(5)},${loc.lon.toFixed(5)}`;
function addressOf(loc) {
  const k = addrKey(loc);
  if (!addresses.has(k))
    addresses.set(k, fetch(`/geo/reverse?lat=${loc.lat}&lon=${loc.lon}`).then(r => r.json()).then(r => r.address || null)
      .catch(() => { addresses.delete(k); return null; }));
  return addresses.get(k);
}
const coords = loc => `${loc.lat.toFixed(5)}, ${loc.lon.toFixed(5)}`;
// shows a spot as its address (coordinates as a fallback)
async function showAddress(loc, out, prefix = "") {
  out.textContent = prefix + coords(loc);
  const a = await addressOf(loc);
  if (a && out.dataset.loc === addrKey(loc)) out.innerHTML = `${esc(prefix)}${esc(a)} <span class="c-mute">(${coords(loc)})</span>`;
}

// says where a location lies: a site must be in this node's region (one elsewhere is added on that region's node).
// Returns true when the spot belongs to this node.
async function checkLoc(loc, out) {
  if (!loc) { out.dataset.loc = ""; out.textContent = t("loc.whole_area"); return true; }
  out.dataset.loc = addrKey(loc);
  showAddress(loc, out);
  try {
    const r = await (await fetch(`/federation/route?lat=${loc.lat}&lon=${loc.lon}`)).json();
    if (r.owner === region) return true;
    out.dataset.loc = "";  // stop the address replacing the warning
    out.innerHTML = `${coords(loc)} — <span class="err">` + (r.owner
      ? t("loc.elsewhere", { link: `<a href="${esc(r.url)}/?view=sites" target="_blank" rel="noopener">${esc(regionName(peers[r.owner]))}</a>` })
      : t("loc.outside")) + "</span>";
    return false;
  } catch { return true; }  // the node will check again when saving
}

// An address typed by hand → spots in this node's region to choose from (the node asks Nominatim, cached)
function addressSearch(input, button, results, onPick) {
  const go = async () => {
    const q = input.value.trim();
    if (q.length < 3) { results.innerHTML = `<div class="f">${t("addr.too_short")}</div>`; return; }
    button.disabled = true;
    results.innerHTML = `<div class="f">${t("addr.searching")}</div>`;
    try {
      const res = await fetch(`/geo/search?q=${encodeURIComponent(q)}`);
      const r = await res.json();
      if (!res.ok) { results.innerHTML = `<div class="f err">${esc(errText(r))}</div>`; return; }
      if (!r.results.length) {
        results.innerHTML = `<div class="f">${r.elsewhere ? t("addr.none_elsewhere", { n: r.elsewhere }) : t("addr.none")}</div>`;
        return;
      }
      results.innerHTML = r.results.map((x, i) => `<button type="button" data-i="${i}">${esc(x.address)}</button>`).join("");
      results.querySelectorAll("button").forEach(b => b.onclick = () => {
        const x = r.results[+b.dataset.i];
        results.innerHTML = ""; input.value = x.address;
        onPick({ lat: x.lat, lon: x.lon });
      });
    } catch { results.innerHTML = `<div class="f err">${t("error.unreachable")}</div>`; }
    finally { button.disabled = false; }
  };
  button.onclick = go;
  input.addEventListener("keydown", ev => { if (ev.key === "Enter") { ev.preventDefault(); go(); } });  // not: submit the form
}

// The location picker: a map in a modal. Resolves {lat, lon}, null (no fixed spot) or undefined (cancelled).
let lmMap = null, lmMarker = null, lmChoice = null, lmResolve = null;
function pickLocation(current, label) {
  const dlg = $("loc-modal");
  $("lm-for").textContent = label || "";
  lmChoice = current || null;
  $("lm-ok").disabled = !lmChoice;
  $("lm-out").dataset.loc = "";
  $("lm-addr").value = ""; $("lm-addr-res").innerHTML = "";
  $("lm-out").textContent = lmChoice ? coords(lmChoice) : t("loc.none_yet");
  dlg.showModal();
  if (!HAS_MAP) { $("lm-map").innerHTML = '<p style="padding:20px;color:var(--mute)">' + t("loc.no_map") + '</p>'; }
  else {
    if (!lmMap) {
      lmMap = new maplibregl.Map({ container: "lm-map", style: mapStyle(), center: [5.3, 51.65], zoom: 11, attributionControl: { compact: true } });
      lmMap.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
      lmMap.dragRotate.disable(); lmMap.touchZoomRotate.disableRotation();
      lmMap.on("styleimagemissing", e => lmMap.addImage(e.id, { width: 1, height: 1, data: new Uint8Array(4) }));
      lmMap.on("load", () => {
        for (const l of dutchNames(lmMap.getStyle().layers))
          if (l.type === "symbol" && l.layout?.["text-field"]) lmMap.setLayoutProperty(l.id, "text-field", l.layout["text-field"]);
        lmMap.addSource("area", { type: "geojson", data: empty() });
        lmMap.addLayer({ id: "g-fill", type: "fill", source: "area", paint: { "fill-opacity": 0.06 } });
        lmMap.addLayer({ id: "g-line", type: "line", source: "area", paint: { "line-width": 2 } });
        mapPaint(lmMap);
        lmShowArea();
      });
      lmMap.on("click", e => lmSet({ lat: +e.lngLat.lat.toFixed(6), lon: +e.lngLat.wrap().lng.toFixed(6) }));
    }
    lmMap.resize();
    if (lmMap.isStyleLoaded()) lmShowArea();
    if (lmChoice) lmSet(lmChoice, false); else { lmMarker?.remove(); lmMarker = null; }
  }
  return new Promise(resolve => { lmResolve = resolve; });
}
function lmShowArea() {
  const g = peers[region]?.region;
  if (!g || !lmMap.getSource("area")) return;
  lmMap.getSource("area").setData(g);
  lmMap.fitBounds(lmChoice ? [[lmChoice.lon - 0.02, lmChoice.lat - 0.012], [lmChoice.lon + 0.02, lmChoice.lat + 0.012]]
                           : boundsOf(g), { padding: 30, duration: 0 });
}
async function lmSet(loc, check = true) {
  lmChoice = loc;
  if (!lmMap) {  // no map: an address found by search still works
  } else if (!lmMarker) {
    lmMarker = new maplibregl.Marker({ color: mapColors().accent, draggable: true }).setLngLat([loc.lon, loc.lat]).addTo(lmMap);
    lmMarker.on("dragend", () => { const p = lmMarker.getLngLat().wrap(); lmSet({ lat: +p.lat.toFixed(6), lon: +p.lng.toFixed(6) }); });
  } else lmMarker.setLngLat([loc.lon, loc.lat]);
  $("lm-ok").disabled = true;
  const ok = await checkLoc(loc, $("lm-out"));
  if (lmChoice === loc) $("lm-ok").disabled = !ok;  // a spot in another node's region cannot be chosen here
}
function lmClose(value) {
  $("loc-modal").close();
  const r = lmResolve; lmResolve = null;
  r?.(value);
}
$("lm-ok").onclick = () => lmClose(lmChoice);
$("lm-none").onclick = () => lmClose(null);
$("lm-cancel").onclick = () => lmClose(undefined);
$("loc-modal").addEventListener("cancel", ev => { ev.preventDefault(); lmClose(undefined); });  // Esc
// an address found by search: the pin goes there, and the map follows
addressSearch($("lm-addr"), $("lm-addr-go"), $("lm-addr-res"), loc => {
  lmSet(loc);
  lmMap?.flyTo({ center: [loc.lon, loc.lat], zoom: Math.max(lmMap.getZoom(), 16) });
});

let sitesTimer = null;
async function loadSites() {
  clearTimeout(sitesTimer);
  if (view !== "sites" || !region) return;
  const want = region;
  let busy = false;
  try {
    const res = await fetch(`/regions/${encodeURIComponent(want)}/sites`);
    const r = await res.json();
    if (want !== region) return;
    if (!res.ok) { $("s-list").innerHTML = `<div class="f err">${esc(errText(r))}</div>`; return; }
    busy = r.sites.some(s => s.state === "crawling" || s.state === "queued");
    if (crawlMsg && $("s-msg").textContent !== crawlMsg.text) crawlMsg = null;  // another message since
    if (crawlMsg && !r.sites.some(s => (s.state === "crawling" || s.state === "queued") && (!crawlMsg.ids || crawlMsg.ids.includes(s.id)))) {
      msg(""); crawlMsg = null;
    }
    lastDismissed = r.dismissed || [];
    lastOsmImport = r.osm_import || null;
    renderSites(r.sites, r.excluded || [], false, r.suggestions || []);
    const firstShow = $("voorstellen").hidden;
    $("voorstellen").hidden = false;  // a crawl node: visitors can propose a website
    if (firstShow && location.hash === "#voorstellen") { $("voorstellen").scrollIntoView({ block: "start" }); $("p-url").focus(); }
  } catch { $("s-list").innerHTML = `<div class="f err">${t("error.unreachable")}</div>`; }
  finally {
    if (want === region) sitesTimer = setTimeout(loadSites, busy ? 2000 : 10000);
  }
}

function ago(iso) {
  const d = Math.round((new Date(new Date().toDateString()) - new Date(new Date(iso.slice(0, 10)).toDateString())) / 864e5);
  return d <= 0 ? t("ago.today") : d === 1 ? t("ago.yesterday") : d < 14 ? t("ago.days", { n: d }) : d < 60 ? t("ago.weeks", { n: Math.round(d / 7) }) : "";
}

const STATE_NL = { alias: t("site.state.alias"), done: t("site.state.done"), crawling: t("site.state.crawling"),
  queued: t("site.state.queued"), error: t("site.state.error"), interrupted: t("site.state.interrupted"),
  cancelled: t("site.state.cancelled"), new: t("site.state.new") };

// ---------------------------------------------------------------- status (aggregator nodes)
// The tree below this node, checked live by the node on every load: each crawl node is asked now.
const ST = { up: [t("status.state.up"), "ok"], down: [t("status.state.down"), "bad"], unknown: [t("status.state.unknown"), "off"],
  loop: [t("status.state.loop"), "bad"] };
const errNl = e => /timeout/i.test(e) ? t("status.error.timeout") : /Connect/i.test(e) ? t("status.error.connect") : t("status.error.other");
const secsAgo = s => s < 90 ? t("status.ago.s", { n: Math.round(s) }) : s < 5400 ? t("status.ago.min", { n: Math.round(s / 60) })
  : t("status.ago.h", { n: Math.round(s / 3600) });
const crawlNodes = n => n.role === "aggregator" ? (n.children || []).flatMap(crawlNodes) : [n];
let statusTimer = null, statusTree = null;

async function loadStatus() {
  clearTimeout(statusTimer);
  if (view !== "status") return;
  try {
    statusTree = await (await fetch("/federation/status")).json();
    renderStatus(statusTree);
    if (statusTree.role === "aggregator") renderRequests((await (await fetch("/children")).json()).requests || []);
    else $("st-req").hidden = true;
    loadMissed();
  } catch { $("st-tree").innerHTML = `<div class="f err">${t("error.unreachable")}</div>`; }
  statusTimer = setTimeout(loadStatus, 5000);
}

function statusRow(n, depth) {
  const [label, cls] = ST[n.status] || [n.status, "off"];
  const agg = n.role === "aggregator";
  const kids = agg ? crawlNodes(n) : [];
  const facts = [
    esc(n.id),
    agg ? t("status.nodes_online", { up: kids.filter(k => k.status === "up").length, total: kids.length })
        : n.status === "up" ? t("status.docs", { n: n.docs }) : null,
    n.status === "up" && n.ms != null ? `${Math.round(n.ms)} ms` : null,
    !agg && n.status === "up" && n.url ? `<a href="${esc(n.url)}/?view=sites" target="_blank" rel="noopener">${t("status.manage_sites")}</a>` : null,
    n.url ? esc(n.url) : t("status.no_address"),
    n.status === "down" ? errNl(n.error || "") : null,
    n.status !== "up" && n.last_seen_s != null ? t("status.last_seen", { ago: secsAgo(n.last_seen_s) }) : null,
  ].filter(Boolean).join(" · ");
  const c = n.contact || {};
  const who = [c.name, c.organisation].filter(Boolean).map(esc).join(", ");
  const reach = [c.email ? `<a href="mailto:${esc(c.email)}">${esc(c.email)}</a>` : null, c.phone ? esc(c.phone) : null].filter(Boolean).join(" · ");
  const contact = n.status === "up" ? (who || reach ? `<div class="f">${t("status.contact", { who: [who, reach].filter(Boolean).join(" · ") })}</div>`
                                                     : `<div class="f">${t("status.no_contact")}</div>`) : "";
  const acts = depth === 1 ? `<div class="acts admin">
      <button class="sec" data-edit="${esc(n.id)}">${t("common.change")}</button>
      <button class="sec danger" data-del="${esc(n.id)}">${t("common.remove")}</button></div>` : "";
  return `<div class="strow" style="--d:${depth - 1}"><span class="sdot ${cls}"></span>
      <div class="sbody"><div class="t">${n.url && n.status === "up" ? `<a href="${esc(n.url)}/" target="_blank" rel="noopener">${esc(n.name || n.id)}</a>` : esc(n.name || n.id)} <span class="state ${esc(n.status)}">${label}</span>
        <span class="kind">${agg ? t("status.kind.region") : isCrawlRole(n.role) ? t("status.kind.node") : ""}</span></div>
        <div class="f">${facts}</div>${contact}</div>${acts}</div>` +
    (n.children || []).map(c => statusRow(c, depth + 1)).join("");
}

function renderStatus(tree) {
  $("st-title").textContent = t("status.title", { name: tree.name });
  $("st-lead").hidden = tree.role !== "aggregator";  // "all regions under this node": a crawl node has none
  if (tree.role !== "aggregator") {
    $("st-sum").innerHTML = t("status.crawl_node");
    $("st-tree").innerHTML = ""; $("c-form").hidden = true; return;
  }
  $("c-form").hidden = false;
  const all = crawlNodes(tree), up = all.filter(n => n.status === "up").length;
  $("st-sum").innerHTML = t("status.summary", { up, total: all.length });
  $("st-tree").innerHTML = (tree.children || []).map(c => statusRow(c, 1)).join("") ||
    `<div class="f">${t("status.no_children", { name: esc(tree.name) })}</div>`;
  $("st-tree").querySelectorAll("[data-edit]").forEach(b => b.onclick = () => editChild(b.dataset.edit));
  $("st-tree").querySelectorAll("[data-del]").forEach(b => b.onclick = () => removeChild(b.dataset.del));
}

async function loadMissed() {
  if (document.body.classList.contains("locked")) { $("st-missed").hidden = true; return; }
  const res = await fetch("/admin/missed");
  if (!res.ok) { $("st-missed").hidden = true; return; }
  const m = await res.json();
  $("st-missed").hidden = false;
  const times = n => tn("missed.times", n);
  $("st-missed-list").innerHTML = m.queries.map(q => {
    const facts = [q.zero === q.searches ? t("missed.zero", { times: times(q.zero) })
                   : t("missed.searched", { times: times(q.searches), detail: q.zero ? t("missed.zero", { times: times(q.zero) }) : t("missed.few", { few: m.few }) }),
                   q.next.length ? t("missed.next", { list: q.next.map(x => `<a href="${esc(searchUrl(x.query, ""))}">${esc(x.query)}</a>${x.times > 1 ? ` (${x.times}×)` : ""}`).join(", ") }) : null];
    return `<div class="strow"><div class="sbody"><div class="t"><a href="${esc(searchUrl(q.query, ""))}">${esc(q.query)}</a></div>
      <div class="f">${facts.filter(Boolean).join(" · ")}</div></div></div>`;
  }).join("") || `<div class="f">${t("missed.none", { days: m.days })}</div>`;
}

function renderRequests(reqs) {
  $("st-req").hidden = !reqs.length;
  $("st-req-list").innerHTML = reqs.map(r => `<div class="req"><div class="sbody">
      <div class="t">${esc(r.name)} <span class="kind">${r.role === "aggregator" ? t("status.kind.region") : t("status.kind.node")}</span></div>
      <div class="f">${esc(r.id)} · <a href="${esc(r.url)}/" target="_blank" rel="noopener">${esc(r.url)}</a></div></div>
      <button class="btn admin" data-admit="${esc(r.id)}">${t("common.add")}</button>
      <button class="sec danger admin" data-decline="${esc(r.id)}">${t("requests.decline")}</button></div>`).join("");
  $("st-req-list").querySelectorAll("[data-admit]").forEach(b => b.onclick = async () => {
    const res = await fetch("/children", { method: "POST", headers: { "content-type": "application/json" },
                                           body: JSON.stringify({ id: b.dataset.admit }) });
    cmsg(res.ok ? t("children.added", { id: b.dataset.admit, name: selfName }) : errText(await res.json()), res.ok ? "ok" : "err");
    loadStatus();
  });
  $("st-req-list").querySelectorAll("[data-decline]").forEach(b => b.onclick = async () => {
    if (!confirm(t("requests.decline.confirm", { id: b.dataset.decline }))) return;
    await fetch(`/children/${encodeURIComponent(b.dataset.decline)}/decline`, { method: "POST" });
    loadStatus();
  });
}
const cmsg = (text, cls = "") => { $("c-msg").textContent = text; $("c-msg").className = "meta " + cls; };
async function editChild(id) {
  const r = await (await fetch("/children")).json();
  const c = r.children.find(x => x.id === id);
  if (!c) return;
  $("c-id").value = c.id; $("c-id").readOnly = true;
  $("c-name").value = c.name || ""; $("c-url").value = c.url || ""; derivedHint();
  $("c-title").textContent = t("children.edit_title", { name: c.display_name }); $("c-save").textContent = t("common.save"); $("c-cancel").hidden = false;
  $("c-form").scrollIntoView({ behavior: "smooth", block: "center" });
}
function resetChildForm() {
  ["c-id", "c-name", "c-url"].forEach(id => $(id).value = ""); $("c-id").readOnly = false; derivedHint();
  $("c-title").textContent = t("children.add_title"); $("c-save").textContent = t("common.add"); $("c-cancel").hidden = true;
}
$("c-cancel").onclick = resetChildForm;
async function removeChild(id) {
  const n = statusTree?.children?.find(c => c.id === id);
  if (!confirm(t("children.remove.confirm", { name: n?.name || id, parent: selfName }))) return;
  const res = await fetch(`/children/${encodeURIComponent(id)}`, { method: "DELETE" });
  const r = await res.json();
  if (!res.ok) cmsg(errText(r), "err"); else cmsg(t("children.removed", { name: n?.name || id }), "ok");
  loadStatus();
}
$("c-form").addEventListener("submit", async ev => {
  ev.preventDefault();
  const body = { id: $("c-id").value.trim(), name: $("c-name").value.trim(), url: $("c-url").value.trim() || null };
  const editing = $("c-id").readOnly;
  $("c-save").disabled = true;
  try {
    const res = await fetch("/children", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
    const r = await res.json();
    if (!res.ok) { cmsg(errText(r), "err"); return; }
    cmsg(editing ? t("children.saved", { id: r.id }) : t("children.added", { id: r.id, name: selfName }), "ok");
    resetChildForm(); loadStatus();
  } catch { cmsg(t("error.unreachable"), "err"); }
  finally { $("c-save").disabled = false; }
});
document.addEventListener("click", ev => {
  const a = ev.target.closest("a.to-status");
  if (a) { ev.preventDefault(); history.pushState(null, "", "/?view=status"); fromUrl(); }
});

// The crawl list of this crawl node: one list, every entry alike
// where an entry is: its pin, its own address (found on its pages), or the whole region
const sitePlace = s => s.pinned ? t("site.place.pin", { lat: s.lat.toFixed(4), lon: s.lon.toFixed(4) })
  : s.address && s.lat != null ? t("site.place.address", { address: s.address })
  : s.lat != null ? t("site.place.address_coords", { lat: s.lat.toFixed(4), lon: s.lon.toFixed(4) }) : t("loc.whole_area");
// crawl profiles (sitetypes.py): set by hand, else they follow from the site's OSM tags.
// They steer the crawl and are shown with every result.
// They are the operator's: visitors see what a place is (its OSM tags, in words), not how it is crawled.
const PROFILES = {
  website: [t("profile.website"), t("profile.website.help")],
  business: [t("profile.business"), t("profile.business.help")],
  news: [t("profile.news"), t("profile.news.help")],
  events: [t("profile.events"), t("profile.events.help")],
};
// older keys: Dutch ones from before OSM tags, and those that became website
const OLD_PROFILES = { overheid: "website", bedrijf: "business", vereniging: "website", nieuws: "news",
                       evenementen: "events", persoonlijk: "website", government: "website", association: "website", personal: "website" };
const profilesOf = list => [...new Set((list || []).map(p => OLD_PROFILES[p] || p))];
const profileNames = list => profilesOf(list).map(p => PROFILES[p]?.[0] || p);
const typeChips = (name, chosen = []) => Object.entries(PROFILES).map(([k, [label, help]]) =>
  `<label class="tchip" title="${esc(help)}"><input type="checkbox" name="${name}" value="${k}" ${chosen.includes(k) ? "checked" : ""}>${label}</label>`).join("");
const typeBadges = types => profilesOf(types).map(p => `<span class="stype crawl admin" title="${t("site.crawl_type")}: ${esc(PROFILES[p]?.[1] || "")}">${esc(PROFILES[p]?.[0] || p)}</span>`).join("");
// OSM tags as text ("amenity=doctors; healthcare=doctor"), and as small badges linking to the OSM object
const tagText = tags => Object.entries(tags || {}).map(([k, v]) => `${k}=${v}`).join("; ");
// the main tags (what the place is) as badges; the others as "+12", listed when hovered
const MAIN_KEYS = ["amenity", "shop", "craft", "office", "healthcare", "tourism", "leisure", "club", "sport", "historic", "emergency"];
// what a place is, in words, from its main OSM tags (locales/<lang>/osm.json): "shop=bakery" → "Bakker";
// a value without a name gets its key's word ("Winkel: fishing"). At most two, each once.
const OSM_NAMES = JSON.parse(document.getElementById("osm-names")?.textContent || "{}");
function osmKinds(tags) {
  const out = [];
  for (const k of MAIN_KEYS) {
    const raw = tags?.[k];
    if (!raw || (k === "healthcare" && tags.amenity)) continue;  // a practice is tagged twice: amenity=doctors, healthcare=doctor
    const v = raw.split(";")[0].trim();
    const name = OSM_NAMES[`${k}=${v}`] || (OSM_NAMES[k] && (v === "yes" ? OSM_NAMES[k] : `${OSM_NAMES[k]}: ${v.replace(/_/g, " ")}`));
    if (name && !out.some(x => x.name === name)) out.push({ name, tag: `${k}=${raw}` });
  }
  return out.slice(0, 2);
}
const kindNames = tags => osmKinds(tags).map(x => x.name).join(" ");
const kindBadges = tags => osmKinds(tags).map(x => `<span class="stype kind" title="${esc(x.tag)}">${esc(x.name)}</span>`).join("");
// A business as a search result: the place itself, with its contact details and opening hours
// (the website's own, the tags the operator set, OpenStreetMap's: sites.place_card) and what its
// tags say about it (a terrace, wheelchair access, its cuisine).
const OH_DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"];
const OH_DAY = "(?:Mo|Tu|We|Th|Fr|Sa|Su)";
const OH_RULE = new RegExp(`^(${OH_DAY}(?:-${OH_DAY})?(?:,${OH_DAY}(?:-${OH_DAY})?)*)?\\s*(.*)$`);
// OSM's opening_hours → per weekday (0: Monday) the times it is open, in minutes since midnight.
// null when it says more than this reads (holidays, months, weeks): the text is shown as it is.
function openingHours(text) {
  if (!text?.trim()) return null;
  if (text.trim() === "24/7") return OH_DAYS.map(() => [[0, 1440]]);
  const week = OH_DAYS.map(() => []);
  // "Mo-Fr 08:00-17:00, Sa 10:00-12:00": a comma before days often means a new rule
  for (const raw of text.replace(new RegExp(`,\\s*(?=${OH_DAY}\\b|PH\\b)`, "g"), ";").split(";")) {
    const rule = raw.trim();
    if (!rule || /^(PH|SH)\b/.test(rule)) continue;  // public and school holidays: not shown
    const m = rule.match(OH_RULE);
    if (!m || !m[2]) return null;
    const days = [];
    for (const part of (m[1] || "Mo-Su").split(",")) {
      const [a, b] = part.split("-").map(d => OH_DAYS.indexOf(d));
      for (let d = a; ; d = (d + 1) % 7) { days.push(d); if (d === (b ?? a)) break; }  // Sa-Mo wraps
    }
    const spans = [];
    if (!/^(off|closed)$/i.test(m[2].trim())) for (const span of m[2].split(",")) {
      const x = span.trim().match(/^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$/);
      if (!x) return null;
      const from = +x[1] * 60 + +x[2];
      let to = +x[3] * 60 + +x[4];
      if (to <= from) to += 1440;  // open past midnight
      spans.push([from, to]);
    }
    for (const d of days) week[d] = spans.slice().sort((p, q) => p[0] - q[0]);  // a later rule replaces its days, as in OSM
  }
  return week;
}
const hhmm = min => `${String(Math.floor(min / 60) % 24).padStart(2, "0")}:${String(min % 60).padStart(2, "0")}`;
const dayName = d => new Date(2024, 0, 1 + d).toLocaleDateString(LOCALE, { weekday: "long" });  // 1 Jan 2024: a Monday
// open now? Until when; or when it opens next
function openStatus(week, now = new Date()) {
  const d = (now.getDay() + 6) % 7, m = now.getHours() * 60 + now.getMinutes();
  for (const [a, b] of week[d]) if (m >= a && m < b)
    return { open: true, text: b === 1440 && week[(d + 1) % 7][0]?.[0] === 0 ? t("place.open") : t("place.open_until", { time: hhmm(b) }) };
  for (const [, b] of week[(d + 6) % 7]) if (b > 1440 && m < b - 1440) return { open: true, text: t("place.open_until", { time: hhmm(b) }) };
  for (let i = 0; i < 7; i++) {
    const next = week[(d + i) % 7].find(([a]) => i > 0 || a > m);
    if (next) return { open: false, text: i === 0 ? t("place.opens_today", { time: hhmm(next[0]) })
      : i === 1 ? t("place.opens_tomorrow", { time: hhmm(next[0]) }) : t("place.opens_day", { day: dayName((d + i) % 7), time: hhmm(next[0]) }) };
  }
  return { open: false, text: t("place.closed") };
}
function hoursBlock(text) {
  const week = openingHours(text);
  if (!week) return `<div class="ph-raw">${esc(text)}</div>`;  // as OSM writes it
  const today = (new Date().getDay() + 6) % 7, st = openStatus(week);
  const rows = week.map((spans, d) => `<tr${d === today ? ' class="today"' : ""}><td>${esc(dayName(d))}</td>
    <td>${spans.length ? spans.map(([a, b]) => a === 0 && b === 1440 ? t("place.all_day") : `${hhmm(a)}–${hhmm(b)}`).join(", ") : t("place.closed_day")}</td></tr>`).join("");
  return `<details class="ph"><summary><span class="${st.open ? "open" : "shut"}">${esc(st.text)}</span></summary>
    <table>${rows}</table></details>`;
}
// what the tags say about the place, besides what it is
const PLACE_EXTRAS = [
  ["wheelchair", { yes: t("place.wheelchair.yes"), limited: t("place.wheelchair.limited"), no: t("place.wheelchair.no") }],
  ["outdoor_seating", { yes: t("place.outdoor_seating") }],
  ["takeaway", { yes: t("place.takeaway"), only: t("place.takeaway.only") }],
  ["delivery", { yes: t("place.delivery") }],
  ["reservation", { yes: t("place.reservation.yes"), recommended: t("place.reservation.yes"), required: t("place.reservation.required") }],
  ["diet:vegetarian", { yes: t("place.vegetarian"), only: t("place.vegetarian.only") }],
  ["diet:vegan", { yes: t("place.vegan"), only: t("place.vegan.only") }],
  ["diet:gluten_free", { yes: t("place.gluten_free") }],
  ["internet_access", { wlan: t("place.wifi"), yes: t("place.wifi") }],
];
function placeExtras(tags = {}) {
  const out = [];
  if (tags.cuisine) out.push(t("place.cuisine", { cuisine: tags.cuisine.split(";").map(v => v.trim()).filter(Boolean)
    .map(v => OSM_NAMES[`cuisine=${v}`] || v.replace(/_/g, " ")).join(", ") }));
  for (const [k, says] of PLACE_EXTRAS) if (says[tags[k]]) out.push(says[tags[k]]);
  return out;
}
function placeCard(h) {
  const p = h.site_place, c = p.contact || {}, host = p.url.replace(/^https?:\/\//, "").replace(/\/$/, "");
  const rows = [
    c.address && [t("site.contact.address"), esc(c.address)],
    c.phone && [t("site.contact.phone"), `<a href="tel:${esc(c.phone.replace(/[^\d+]/g, ""))}">${esc(c.phone)}</a>`],
    c.email && [t("site.contact.email"), `<a href="mailto:${esc(c.email)}">${esc(c.email)}</a>`],
    [t("place.website"), `<a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(host)}</a>`],
    c.opening_hours && [t("site.contact.opening_hours"), hoursBlock(c.opening_hours)],
  ].filter(Boolean).map(([k, v]) => `<div class="pk">${k}</div><div class="pv">${v}</div>`).join("");
  const extras = placeExtras(h.site_tags);
  return `<div class="place">
    <h3><a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.name)}</a>${kindBadges(h.site_tags)}</h3>
    <div class="pgrid">${rows}</div>
    ${extras.length ? `<div class="pextra">${extras.map(x => `<span class="stype">${esc(x)}</span>`).join("")}</div>` : ""}
    ${p.osm ? `<a class="posm" href="https://www.openstreetmap.org/${esc(p.osm)}" target="_blank" rel="noopener">${t("place.on_osm")}</a>` : ""}
  </div>`;
}
// a place's other pages in the results, in its card: the kinds people look for (contact, menu,
// reviews…) as labelled links, by their address or title; the rest by their title, a few shown
const PAGE_KINDS = [
  ["contact", /contact|bereikba|route|locatie|adres/],
  ["booking", /reserve|booking|boeken|afspraak/],
  ["hours", /openingstijd|openingsuren/],
  ["menu", /menu|kaart|gerechten/],
  ["prices", /prijs|prijzen|tarie/],
  ["offer", /assortiment|aanbod|producten|diensten|behandeling/],
  ["reviews", /review|recensie|beoordeling|ervaring/],
  ["about", /over-ons|over ons|about|wie-zijn|ons-team|ons team/],
  ["jobs", /vacature|werken-bij|werken bij|jobs|carriere/],
];
// "Contact - De Rouw - L'art de la Patisserie" → "Contact"; else the address's last part
const pageName = h => {
  const first = (h.title || "").split(/\s[-|–—·:]\s/)[0].trim();
  return first || decodeURIComponent((h.url || "").replace(/\/$/, "").split("/").pop() || "").replace(/[-_]/g, " ");
};
function placePages(more) {
  if (!more.length) return "";
  const kinds = new Map(), rest = [];
  for (const h of more) {
    const said = `${(h.url || "").toLowerCase()} ${pageName(h).toLowerCase()}`;
    const kind = PAGE_KINDS.find(([k, re]) => !kinds.has(k) && re.test(said))?.[0];
    if (kind) kinds.set(kind, h); else rest.push(h);
  }
  const link = (h, text) => `<a href="${esc(h.url)}" target="_blank" rel="noopener">${esc(text)}</a>`;
  const chips = PAGE_KINDS.filter(([k]) => kinds.has(k)).map(([k]) => link(kinds.get(k), t(`place.page.${k}`)));
  const SHOWN = 4, names = rest.map(h => link(h, pageName(h)));
  return `<div class="ppages">
    ${chips.length ? `<div class="pchips">${chips.join("")}</div>` : ""}
    ${names.length ? `<div class="pmore"><span class="f">${t("place.pages")}</span> ${names.slice(0, SHOWN).join(" · ")}${names.length > SHOWN
      ? ` <details><summary>${t("place.pages.more", { n: names.length - SHOWN })}</summary> · ${names.slice(SHOWN).join(" · ")}</details>` : ""}</div>` : ""}
  </div>`;
}
// what the place is, in words, for everyone; the raw tags for the operator (the rest as "+12", listed when hovered)
const tagBadges = s => {
  const all = Object.entries(s.tags || {}).map(([k, v]) => `${k}=${v}`);
  if (!all.length && !s.osm) return "";
  const kinds = osmKinds(s.tags), shown = kinds.map(x => x.tag);
  const raw = kinds.length ? [] : all.length ? all.slice(0, 2) : [s.osm];
  const rest = all.filter(x => !shown.includes(x) && !raw.includes(x));
  const badges = kindBadges(s.tags) + raw.map(x => `<span class="stype osm admin">${esc(x)}</span>`).join("") +
    (rest.length ? `<span class="stype osm more admin" title="${esc(rest.join("\n"))}">+${rest.length}</span>` : "");
  return s.osm ? `<a class="osmlink" href="https://www.openstreetmap.org/${esc(s.osm)}" target="_blank" rel="noopener" title="${t("site.osm.title")}">${badges}</a>` : badges;
};
// contact details and opening hours: the crawl's first (the website itself), OpenStreetMap's where it differs or fills a gap
const contactLabel = () => ({ phone: t("site.contact.phone"), email: t("site.contact.email"), address: t("site.contact.address"),
  opening_hours: t("site.contact.opening_hours") });
const shortDate = at => new Date(at * 1000).toLocaleDateString(LOCALE, { dateStyle: "short" });
// the website changed its contact details or opening hours lately (30 days): which, and when
function recentChange(s) {
  const last = (s.contact_changes || []).at(-1);
  if (!last || Date.now() / 1000 - last.at > 30 * 86400) return "";
  const label = contactLabel(), fields = [...new Set(s.contact_changes.filter(x => x.at === last.at).map(x => label[x.field]))];
  return `<div class="full f admin changed">${t("site.contact.recent", { fields: fields.join(", "), when: shortDate(last.at) })}</div>`;
}
function contactBlock(s) {
  const label = contactLabel();
  const rows = Object.keys(label).filter(f => s.contact?.[f]).map(f => {
    const c = s.contact[f];
    return `<div class="crow"><span class="ck">${label[f]}</span><span>${esc(c.value)}
      <span class="f">${c.source === "crawl" ? t("site.contact.crawl") : c.source === "tags" ? t("site.contact.tags") : t("site.contact.osm")}</span>
      ${c.changed ? `<div class="f changed">${t("site.contact.changed", { when: shortDate(c.changed), was: esc(c.was) })}</div>` : ""}
      ${c.osm ? `<div class="f">${t("site.contact.differs", { value: esc(c.osm) })}</div>` : ""}</span></div>`;
  }).join("");
  const places = s.osm_places || [];
  return `<fieldset><legend>${t("site.contact.title")}</legend>
    ${rows ? `<div class="contact">${rows}</div>` : `<div class="hint">${t("site.contact.none")}</div>`}
    ${places.length ? `<div class="hint">${tn("site.osm_places", places.length)}</div>
      <div class="badges">${places.map(p => `<a class="osmlink" href="https://www.openstreetmap.org/${esc(p.osm)}" target="_blank" rel="noopener"><span class="stype osm">${esc(p.name || p.osm)}</span></a>`).join("")}</div>` : ""}
  </fieldset>`;
}
// OSM tags, edited as in OpenStreetMap's editor: a key and a value per row, an empty row at the
// end for a new one, or all of them as text (key=value per line). box.getTags(), box.setTags(tags)
const COMMON_KEYS = [...MAIN_KEYS, "name", "cuisine", "opening_hours", "phone", "email", "website", "wheelchair",
  "addr:street", "addr:housenumber", "addr:postcode", "addr:city", "operator", "brand", "description", "outdoor_seating",
  "takeaway", "delivery", "diet:vegetarian", "level", "check_date"];
document.body.insertAdjacentHTML("beforeend", `<datalist id="tag-keys">${COMMON_KEYS.map(k => `<option value="${k}">`).join("")}</datalist>`);
function tagEditor(box, tags = {}) {
  box.classList.add("tagedit");
  box.innerHTML = `<div class="trows"></div>
    <textarea class="ttext" rows="6" spellcheck="false" placeholder="${t("tags.text.hint")}" hidden></textarea>
    <button type="button" class="sec tmode">${t("tags.as_text")}</button>`;
  const rows = box.querySelector(".trows"), text = box.querySelector(".ttext"), mode = box.querySelector(".tmode");
  const fill = () => {  // always one empty row at the end, for a new tag
    const last = rows.lastElementChild;
    if (!last || last.querySelector(".tk").value || last.querySelector(".tv").value) addRow();
  };
  const addRow = (k = "", v = "") => {
    const r = document.createElement("div");
    r.className = "trow";
    r.innerHTML = `<input class="tk" list="tag-keys" placeholder="${t("tags.key")}" value="${esc(k)}" autocomplete="off" spellcheck="false">` +
      `<input class="tv" placeholder="${t("tags.value")}" value="${esc(v)}" autocomplete="off">` +
      `<button type="button" class="tdel" title="${t("tags.remove")}" aria-label="${t("tags.remove")}">×</button>`;
    r.querySelector(".tdel").onclick = () => { r.remove(); fill(); };
    r.querySelectorAll("input").forEach(i => i.addEventListener("input", fill));
    rows.append(r);
  };
  const fromRows = () => Object.fromEntries([...rows.children]
    .map(r => [r.querySelector(".tk").value.trim().toLowerCase(), r.querySelector(".tv").value.trim()]).filter(([k, v]) => k && v));
  const lines = tags => Object.entries(tags).map(([k, v]) => `${k}=${v}`).join("\n");
  const fromText = () => Object.fromEntries(text.value.split("\n").map(l => l.split("="))
    .filter(p => p.length > 1).map(([k, ...v]) => [k.trim().toLowerCase(), v.join("=").trim()]).filter(([k, v]) => k && v));
  box.setTags = tags => { rows.innerHTML = ""; Object.entries(tags || {}).forEach(([k, v]) => addRow(k, v)); fill(); text.value = lines(tags || {}); };
  // as text, what was typed goes to the server as it is, one tag per line (a ";" belongs to the
  // value, as in OSM): it says which line isn't a tag
  box.getTags = () => text.hidden ? fromRows() : text.value + "\n";
  mode.onclick = () => {
    if (text.hidden) { text.value = lines(fromRows()); } else { box.setTags(fromText()); }
    text.hidden = !text.hidden; rows.hidden = !text.hidden;
    mode.textContent = text.hidden ? t("tags.as_text") : t("tags.as_list");
  };
  box.setTags(tags);
  return box;
}
const profileHint = s => Object.keys(s.tags || {}).length
  ? t("site.form.profiles.auto", { profiles: profileNames(s.tag_profiles).join(", ") || "–" }) : t("site.form.profiles.none");
const checkedTypes = root => [...root.querySelectorAll('input[name="type"]:checked')].map(i => i.value);
const everyNl = h => !h ? null : h <= 24 ? t("site.every.day") : h <= 24 * 7 ? t("site.every.week") : h <= 24 * 14 ? t("site.every.two_weeks") : t("site.every.month");
// a source is local (the whole website belongs to the region) or general (nos.nl: only its articles about the region)
const KIND_HINT = {
  local: t("sites.kind_hint.local"),
  general: t("sites.kind_hint.general"),
};

// two entries in the list that are one website (one redirects to the other): said on both
function sameText(host, o) {
  const other = `<a data-same="${esc(o.host)}">${esc(o.name)}</a>`;
  const plain = host.replace(/^www\./, "").split("/")[0];
  return o.how === "redirects" ? t("site.same.redirects", { other, plain: esc(plain), host: esc(o.host) }) + `<span class="admin"> ${t("site.same.removable")}</span>`
    : o.how === "redirected" ? t("site.same.redirected", { other })
    : t("site.same.plain", { other });
}
// the other addresses of this website that are not in the list themselves (bezoekvught.nl → visitvught.nl)
function alsoAt(s) {
  const listed = new Set(lastSites.map(x => x.host));
  const hosts = (s.redirected_from || []).filter(h => !listed.has(h));
  return hosts.length ? `<div class="full also">${tn("site.also", hosts.length, { hosts: hosts.map(esc).join(", ") })}</div>` : "";
}
function siteRow(s) {
  const place = sitePlace(s);
  const host = s.url.replace(/^https?:\/\//, "").replace(/\/$/, "");
  const st = s.stats || s.last_stats;
  const when = s.last_crawl ? new Date(s.last_crawl * 1000).toLocaleString(LOCALE, { dateStyle: "short", timeStyle: "short" }) : null;
  const running = s.state === "crawling" || s.state === "queued";
  const pages = s.state === "crawling" && st ? `${st.indexed} <span class="c-mute">/ ${st.fetched}</span>` : `${s.doc_count}`;
  const settings = [
    s.local === false ? t("site.settings.general")
      : t("site.settings.local") + " · " + (s.pinned ? t("site.settings.pin") : s.lat != null ? t("site.settings.address") : t("site.settings.whole_area")),
    s.scope ? (s.local === false ? t("site.settings.scope_page", { scope: esc(s.scope) }) : t("site.settings.scope_only", { scope: esc(s.scope) })) : null,
    t("site.settings.max", { n: s.max_pages || s.profile?.max_pages || 50 }),
    everyNl(s.profile?.every_h) ? t("site.settings.every", { every: everyNl(s.profile.every_h) }) : null,
  ].filter(Boolean).join(" · ");
  const look = s.last_stats?.lookup;
  const where = s.local === false
    ? t("site.where.general") +
      (look ? " · " + t("site.where.lookup", { seen: look.seen, candidates: look.candidates }) : "")
    : place;
  return `<div class="srow site" data-id="${esc(s.id)}">
    <div class="c-name"><div class="t" title="${esc(s.name || host)}">${esc(s.name || host)}</div>
      <div class="u"><a href="${esc(s.url)}" target="_blank" rel="noopener" title="${esc(s.url)}">${esc(host)}</a></div>
      ${s.crawl_profiles?.length || s.osm || tagText(s.tags) ? `<div class="badges">${typeBadges(s.crawl_profiles)}${tagBadges(s)}</div>` : ""}</div>
    <div><span class="state ${esc(s.state)}">${esc(STATE_NL[s.state] || s.state)}</span></div>
    <div class="c-num" title="${t("site.pages.title")}">${pages}</div>
    <div class="c-when c-mute">${when && s.state !== "crawling" ? when : s.state === "crawling" ? t("site.when.crawling") : t("site.when.never")}</div>
    <div class="c-set c-mute" title="${esc(where)}">${settings}</div>
    <div class="acts admin">
      ${s.alias_of ? "" : `<button class="sec" data-act="crawl" ${running ? "disabled" : ""}>${s.last_crawl || s.doc_count ? t("site.reindex") : t("site.index")}</button>`}
      <button class="sec" data-act="edit">${t("site.edit")}</button>
      <button class="sec danger" data-act="remove">${t("common.remove")}</button>
    </div>
    ${s.error ? `<div class="full err">${esc(s.error)}</div>` : ""}
    ${s.notice && !s.error ? `<div class="full f">${esc(s.notice)}</div>` : ""}
    ${(s.same_as || []).map(o => `<div class="full same">${sameText(host, o)}</div>`).join("")}
    ${alsoAt(s)}
    ${recentChange(s)}
  </div>`;
}

// three lists in tabs (the crawl list, suggested and excluded websites), each sorted by a column
// and in pages; the filter works on all three. Page and sort survive the refreshes during a crawl.
let lastSites = [], lastExcluded = [], lastSuggestions = [], lastDismissed = [], lastOsmImport = null, siteTab = "sites";
const SIZE_KEY = { sites: "sitePageSize", busy: "busyPageSize", sugg: "suggPageSize", dis: "disPageSize", ex: "exPageSize" };
const isBusy = s => s.state === "crawling" || s.state === "queued";
const LISTS = {
  sites: { page: 0, sort: "name", dir: 1 },
  busy: { page: 0, sort: "state", dir: 1 },  // crawling first, then the queue
  sugg: { page: 0, sort: "from", dir: -1 },  // proposed by visitors first, then by how many sites link
  dis: { page: 0, sort: "host", dir: 1 },
  ex: { page: 0, sort: "at", dir: -1 },
};
for (const n in LISTS) LISTS[n].size = +(localStorage.getItem(SIZE_KEY[n]) || 10);
const SORT_KEYS = {
  sites: { name: s => (s.name || s.url.replace(/^https?:\/\/(www\.)?/, "")).toLowerCase(), state: s => STATE_NL[s.state] || s.state,
           pages: s => s.doc_count || 0, crawled: s => s.last_crawl || 0,
           settings: s => `${s.local === false ? 1 : 0} ${(s.crawl_profiles || []).join(",")}` },
  busy: { name: s => (s.name || s.url.replace(/^https?:\/\/(www\.)?/, "")).toLowerCase(),
          state: s => s.state === "crawling" ? 0 : 1, pages: s => s.stats?.fetched || 0,
          crawled: s => s.last_crawl || 0, settings: s => `${s.local === false ? 1 : 0} ${(s.crawl_profiles || []).join(",")}` },
  sugg: { host: x => x.host, from: x => (x.visitor ? 1e6 + 1e3 * x.visitor.times : 0) + (x.osm ? 5e5 : 0) + x.from.length * 1e2 + Math.min(x.links, 99), links: x => x.links },
  dis: { host: x => x.host, from: x => x.from.length, links: x => x.links, reason: x => reasonText(x).toLowerCase() || "\uffff" },
  ex: { name: e => (e.name || e.url.replace(/^https?:\/\/(www\.)?/, "")).toLowerCase(), url: e => e.url, at: e => e.at || 0 },
};
const DESC_FIRST = new Set(["pages", "crawled", "from", "links", "at"]);  // numbers and dates: highest first
function sortList(name, items) {
  const L = LISTS[name], key = SORT_KEYS[name][L.sort] || Object.values(SORT_KEYS[name])[0];
  return [...items].sort((a, b) => { const x = key(a), y = key(b); return (x < y ? -1 : x > y ? 1 : 0) * L.dir; });
}
function th(name, key, label) {
  const L = LISTS[name], on = L.sort === key;
  return `<button class="th${on ? " on" : ""}" data-list="${name}" data-sort="${key}" title="${t("list.sort_by", { label: esc(label.toLowerCase()) })}">${esc(label)}${on ? (L.dir > 0 ? " ▲" : " ▼") : ""}</button>`;
}
function inPages(name, items) {
  const L = LISTS[name], pages = Math.max(1, Math.ceil(items.length / L.size));
  L.page = Math.min(Math.max(0, L.page), pages - 1);
  const from = L.page * L.size, slice = items.slice(from, from + L.size);
  return { slice, pager: pager(name, L.page, pages, from + 1, from + slice.length, items.length) };
}
$("s-filter").addEventListener("input", () => { for (const n in LISTS) LISTS[n].page = 0; renderSites(lastSites, lastExcluded, true); });
document.querySelectorAll("#s-tabs a").forEach(a => a.addEventListener("click", () => {
  siteTab = a.dataset.tab; renderSites(lastSites, lastExcluded, true);
}));
function pager(name, page, pages, from, to, total) {
  if (total <= 10) return "";
  const nums = [];
  for (let i = 0; i < pages; i++)
    if (i === 0 || i === pages - 1 || Math.abs(i - page) <= 1) nums.push(i);
    else if (nums.at(-1) !== "…") nums.push("…");
  return `<div class="spager">
    <button class="sec" data-list="${name}" data-page="${page - 1}" ${page === 0 ? "disabled" : ""}>${t("pager.prev")}</button>
    ${nums.map(i => i === "…" ? `<span class="gap">…</span>`
      : `<button class="sec${i === page ? " on" : ""}" data-list="${name}" data-page="${i}" ${i === page ? 'aria-current="page"' : ""}>${i + 1}</button>`).join("")}
    <button class="sec" data-list="${name}" data-page="${page + 1}" ${page >= pages - 1 ? "disabled" : ""}>${t("pager.next")}</button>
    <span class="f">${t("pager.range", { from, to, total })}</span>
    <label class="f">${t("pager.per_page")} <select class="psize" data-list="${name}">${[10, 20, 50, 100].map(n => `<option ${n === LISTS[name].size ? "selected" : ""}>${n}</option>`).join("")}</select></label>
  </div>`;
}
// the OpenStreetMap objects that link to a website: name, tags, opening hours and phone of the first
const osmName = x => x.osm?.find(p => p.name)?.name || "";
const osmNote = p => [p.opening_hours ? t("sugg.hours", { hours: esc(p.opening_hours) }) : "", esc(p.contact?.phone || "")].filter(Boolean).join(" · ");
function suggRow(x) {
  const v = x.visitor, place = x.osm?.[0];
  const name = v?.name || osmName(x);
  const from = [v ? (v.times > 1 ? t("sugg.from.visitors", { n: v.times }) : t("sugg.from.visitor")) : "",
    x.osm?.length ? (x.osm.length > 1 ? tn("sugg.osm.places", x.osm.length) : t("sugg.from.osm")) : "", ...x.from].filter(Boolean).join(", ");
  const notes = (v?.notes || []).map(n => `<div class="vnote">“${esc(n)}”</div>`).join("");
  const osm = (place ? `<div class="badges">${tagBadges(place)}</div>${osmNote(place) ? `<div class="vnote">${osmNote(place)}</div>` : ""}` : "") +
    (x.scope ? `<div class="vnote">${t("sugg.page", { scope: esc(x.scope) })}</div>` : "");
  return `<div class="srow site">
    <div class="c-name"><div class="t"><a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(name || x.host)}</a></div>
      ${name ? `<div class="vnote">${esc(x.host)}</div>` : ""}${osm}${notes}</div>
    <div class="c-mute c-clip" title="${esc(from)}">${esc(from)}</div>
    <div class="c-num">${x.links}</div>
    <div class="acts admin"><button class="sec" data-suggest="${esc(x.url)}" data-key="${esc(x.host)}" data-name="${esc(name)}" data-scope="${esc(x.scope || "")}">${t("sugg.add")}</button>
      ${reasonPick(x.host, t("sugg.dismiss"))}</div>
  </div>`;
}
// why a suggestion is dismissed: picking a reason dismisses it (sites.DISMISS_REASONS; "other" asks for a note)
const DISMISS_REASONS = ["broad", "brand", "elsewhere", "platform", "webmaker", "cookies", "cdn", "dead", "duplicate", "other"];
const reasonPick = (host, label) => `<select class="sec" data-dismiss="${esc(host)}" title="${t("dismiss.pick")}">
  <option value="" selected disabled>${esc(label)}</option>
  ${DISMISS_REASONS.map(r => `<option value="${r}">${t(`dismiss.reason.${r}`)}</option>`).join("")}</select>`;
// with "Anders" the note is the reason
const reasonText = x => [x.reason && x.reason !== "other" ? t(`dismiss.reason.${x.reason}`) : "", x.note ? `“${x.note}”` : ""].filter(Boolean).join(" · ");
// how often visitors proposed it, and their notes (Voorgestelde websites, Genegeerd, Verwijderd)
const wanted = v => v ? `<div class="vnote">${tn("sugg.wanted", v.times)}</div>` +
  (v.notes || []).map(n => `<div class="vnote">“${esc(n)}”</div>`).join("") : "";
function disRow(x) {
  // dismissed before the links were kept: known again after the next crawl of the sites linking to it
  const from = x.from.join(", ") || (x.links ? "" : t("dismissed.from_unknown"));
  return `<div class="srow site">
    <div class="c-name"><div class="t"><a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.host)}</a></div>${wanted(x.visitor)}</div>
    <div class="c-mute c-clip" title="${esc(from)}">${esc(from)}</div>
    <div class="c-num">${x.links || ""}</div>
    <div class="c-mute" title="${esc(reasonText(x))}">${esc(reasonText(x)) || `<i>${t("dismiss.reason.none")}</i>`}</div>
    <div class="acts admin">${reasonPick(x.host, t("dismissed.change"))}
      <button class="sec" data-undismiss="${esc(x.host)}">${t("dismissed.restore")}</button></div>
  </div>`;
}
function exRow(e) {
  const at = e.at ? new Date(e.at * 1000).toLocaleString(LOCALE, { dateStyle: "short", timeStyle: "short" }) : "";
  return `<div class="srow site">
    <div class="c-name"><div class="t">${esc(e.name || e.url.replace(/^https?:\/\//, ""))}</div>${wanted(e.visitor)}</div>
    <div class="c-mute c-clip" title="${esc(e.url)}">${esc(e.url)}${e.scope ? " · " + t("site.settings.scope_only", { scope: esc(e.scope) }) : ""}</div>
    <div class="c-mute">${esc(at)}</div>
    <div class="acts admin"><button class="sec" data-include="${esc(e.url)}">${t("excluded.include")}</button>
      <button class="sec danger" data-forget="${esc(e.url)}">${t("excluded.forget")}</button></div>
    ${e.error ? `<div class="full err">${esc(e.error)}</div>` : ""}
  </div>`;
}

// The lists are refreshed every few seconds (loadSites): only what changed is replaced, so a row
// being hovered, clicked or chosen in stays as it is. Each element remembers the HTML it came from.
function patchChildren(parent, fresh) {
  const old = [...parent.childNodes];
  const html = n => n.nodeType === 1 ? n.outerHTML : n.textContent;
  const nested = n => n.classList?.contains("stable") || n.classList?.contains("srow");  // a table, a row: cell by cell
  const mark = n => { n._html = html(n); if (nested(n)) n.childNodes.forEach(mark); };
  if (old.length !== fresh.length) { fresh.forEach(mark); parent.replaceChildren(...fresh); return; }
  fresh.forEach((n, i) => {
    const o = old[i], h = html(n);
    if (o._html === h) return;
    if (n.nodeType === 1 && o.nodeType === 1 && n.className === o.className && nested(n)
        && [...n.attributes].every(a => o.getAttribute(a.name) === a.value)) {
      patchChildren(o, [...n.childNodes]); o._html = h;
    } else { mark(n); o.replaceWith(n); }
  });
}
let listWaiting = false;  // a refresh held back while a menu in the list is in use
$("s-list").addEventListener("focusout", () => setTimeout(() => {
  if (listWaiting && !$("s-list").contains(document.activeElement)) renderSites(lastSites, lastExcluded);
}));

function renderSites(sites, excluded = [], force = false, suggestions = lastSuggestions) {
  const list = $("s-list");
  if (document.body.classList.contains("locked")) siteTab = "sites";  // the other tabs are the operator's
  lastSites = sites; lastExcluded = excluded; lastSuggestions = suggestions;
  const busy = sites.filter(isBusy).length;
  const q = $("s-filter").value.trim().toLowerCase();
  const match = text => !q || text.toLowerCase().includes(q);
  const lists = {
    sites: sites.filter(s => match(`${s.name} ${s.url} ${profileNames(s.crawl_profiles).join(" ")} ${kindNames(s.tags)} ${tagText(s.tags)} ${s.osm || ""}`)),
    busy: [],  // the sites list's matches that are crawling or queued (below)
    sugg: suggestions.filter(x => match(`${x.host} ${x.url} ${x.from.join(" ")} ${(x.osm || []).map(p => `${p.name} ${kindNames(p.tags)} ${tagText(p.tags)}`).join(" ")}`)),
    dis: lastDismissed.filter(x => match(`${x.host} ${x.url} ${x.from.join(" ")} ${reasonText(x)}`)),
    ex: excluded.filter(e => match(`${e.name || ""} ${e.url}`)),
  };
  lists.busy = lists.sites.filter(isBusy);
  const totals = { sites: sites.length, busy, sugg: suggestions.length, dis: lastDismissed.length, ex: excluded.length };
  $("s-head").hidden = false;
  $("s-tabs").hidden = false;  // the other tabs are for managing (.manage): always there, also when empty
  for (const n in LISTS) $("t-" + n).textContent = q ? `${lists[n].length}/${totals[n]}` : totals[n] || "";
  document.querySelectorAll("#s-tabs a").forEach(a => a.classList.toggle("on", a.dataset.tab === siteTab));
  const shown = lists[siteTab];  // sites.{empty,not_found}.{sites,busy,sugg,dis,ex}
  const count = totals[siteTab];
  $("s-all").hidden = siteTab !== "sites" || !sites.length; $("s-all").disabled = busy === sites.length;
  $("s-osm").hidden = siteTab !== "sites" && siteTab !== "sugg";
  $("s-osm-last").textContent = lastOsmImport?.at && !$("s-osm").hidden ? t("sites.osm.last", { when: new Date(lastOsmImport.at * 1000).toLocaleString(LOCALE, { dateStyle: "short", timeStyle: "short" }) }) : "";
  $("s-busy").textContent = siteTab === "sites" && busy ? t("sites.busy", { n: busy }) : "";
  const { slice, pager: pg } = inPages(siteTab, sortList(siteTab, shown));
  const empty = !count ? `<div class="f">${t(`sites.empty.${siteTab}`)}</div>`
    : !shown.length ? `<div class="f">${t(`sites.not_found.${siteTab}`, { q: esc(q) })}</div>` : "";
  let html;
  if (siteTab === "sites" || siteTab === "busy") {  // the active crawls: the same rows, with their progress
    const n = siteTab;
    const head = `<div class="stable-head">${th(n, "name", t("list.col.website"))}${th(n, "state", t("list.col.status"))}${th(n, "pages", t("list.col.pages"))}${th(n, "crawled", t("list.col.crawled"))}${th(n, "settings", t("list.col.settings"))}<div></div></div>`;
    html = empty || `<div class="stable">${head}${slice.map(siteRow).join("")}</div>` + pg;
  } else if (siteTab === "sugg") {
    const head = `<div class="stable-head">${th("sugg", "host", t("list.col.website"))}${th("sugg", "from", t("list.col.proposed_by"))}${th("sugg", "links", t("list.col.links"))}<div></div></div>`;
    html = `<div class="hint">${t("sites.hint.sugg")}</div>` +
      (empty || `<div class="stable t-sugg">${head}${slice.map(suggRow).join("")}</div>` + pg);
  } else if (siteTab === "dis") {
    const head = `<div class="stable-head">${th("dis", "host", t("list.col.website"))}${th("dis", "from", t("list.col.linked_from"))}${th("dis", "links", t("list.col.links"))}${th("dis", "reason", t("list.col.reason"))}<div></div></div>`;
    html = `<div class="hint">${t("sites.hint.dis")}</div>` +
      (empty || `<div class="stable t-dis">${head}${slice.map(disRow).join("")}</div>` + pg);
  } else {
    const head = `<div class="stable-head">${th("ex", "name", t("list.col.website"))}${th("ex", "url", t("list.col.address"))}${th("ex", "at", t("list.col.excluded_at"))}<div></div></div>`;
    html = `<div class="hint">${t("sites.hint.ex")}</div>` +
      (empty || `<div class="stable t-ex">${head}${slice.map(exRow).join("")}</div>` + pg);
  }
  // a menu being chosen in (a reason to dismiss, the page size): the refresh waits until it is left
  listWaiting = !force && document.activeElement?.tagName === "SELECT" && list.contains(document.activeElement);
  if (listWaiting) return;
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  patchChildren(list, [...tpl.content.childNodes]);
  list.querySelectorAll("[data-sort]").forEach(b => b.onclick = () => {
    const L = LISTS[b.dataset.list], key = b.dataset.sort;
    if (L.sort === key) L.dir = -L.dir; else { L.sort = key; L.dir = DESC_FIRST.has(key) ? -1 : 1; }
    L.page = 0; renderSites(lastSites, lastExcluded, true);
  });
  list.querySelectorAll("[data-suggest]").forEach(b => b.onclick = () => {
    // what OpenStreetMap says it is: one place, its tags and object; several, the tags they share
    const places = lastSuggestions.find(x => x.host === b.dataset.key)?.osm || [];
    const shared = places.length ? Object.fromEntries(Object.entries(places[0].tags || {})
      .filter(([k, v]) => places.every(p => p.tags?.[k] === v))) : {};
    openSite(null, { url: b.dataset.suggest, name: b.dataset.name || "",
      scope: b.dataset.scope || "",  // a page of a website: only it and what is under it
      tags: shared, osm: places.length === 1 ? places[0].osm : "" });
  });
  list.querySelectorAll("[data-same]").forEach(a => a.onclick = () => {  // show the other one
    $("s-filter").value = a.dataset.same; LISTS.sites.page = 0; renderSites(lastSites, lastExcluded, true);
  });
  list.querySelectorAll("[data-dismiss]").forEach(sel => sel.onchange = async () => {
    sel.blur();  // chosen: the list may refresh again
    const host = sel.dataset.dismiss, reason = sel.value;
    // a reason from the list says enough; with "Anders" the operator writes it
    const note = reason === "other" ? prompt(t("dismiss.note", { host }), "") : "";
    if (note === null || (reason === "other" && !note.trim())) { sel.value = ""; return; }
    const res = await fetch(`/regions/${encodeURIComponent(region)}/sites/suggestions/dismiss`, {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ host, reason, note }) });
    if (!res.ok) msg(errText(await res.json()), "err");
    loadSites();
  });
  list.querySelectorAll("[data-undismiss]").forEach(b => b.onclick = async () => {
    const res = await fetch(`/regions/${encodeURIComponent(region)}/sites/suggestions/undismiss`, {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ host: b.dataset.undismiss }) });
    if (!res.ok) msg(errText(await res.json()), "err"); else msg(t("dismissed.restored", { host: b.dataset.undismiss }), "ok");
    loadSites();
  });
  list.querySelectorAll("[data-page]").forEach(b => b.onclick = () => {
    LISTS[b.dataset.list].page = +b.dataset.page; renderSites(lastSites, lastExcluded, true);
    $("s-tabs").scrollIntoView({ block: "nearest" });
  });
  list.querySelectorAll(".psize").forEach(sel => sel.onchange = () => {
    const L = LISTS[sel.dataset.list];
    L.size = +sel.value; localStorage.setItem(SIZE_KEY[sel.dataset.list], L.size);
    L.page = 0; renderSites(lastSites, lastExcluded, true);
  });
  $("s-osm").onclick = async () => {
    const b = $("s-osm");
    b.disabled = true; msg(t("sites.osm.busy"));
    try {
      const res = await fetch(`/regions/${encodeURIComponent(region)}/sites/osm-import`, { method: "POST" });
      const r = await res.json();
      if (!res.ok) msg(errText(r), "err");
      else msg(t("sites.osm.done", { places: r.places, websites: r.websites, sites: r.sites, new: r.suggested_new }), "ok");
    } catch { msg(t("error.unreachable"), "err"); }
    finally { b.disabled = false; loadSites(); }
  };
  $("s-all").onclick = async () => {
    const res = await fetch(`/regions/${encodeURIComponent(region)}/sites/crawl`, { method: "POST" });
    const r = await res.json();
    if (!res.ok) msg(errText(r), "err"); else msgWhileCrawling(tn("sites.crawl_all", r.started));
    loadSites();
  };
  list.querySelectorAll(".srow[data-id]").forEach(el => {
    const s = sites.find(x => x.id === el.dataset.id);
    const on = (act, fn) => { const b = el.querySelector(`[data-act="${act}"]`); if (b) b.onclick = fn; };
    on("crawl", () => siteAction(s, "crawl"));
    on("remove", () => siteAction(s, "remove"));
    on("edit", () => openSite(s));
    const set = el.querySelector(".c-set");  // where it is, as an address when hovered
    if (s.address && !s.pinned && s.lat != null) set.title = t("site.place.address", { address: s.address });  // found on the website itself
    else if (s.lat != null) addressOf({ lat: s.lat, lon: s.lon })
      .then(a => { if (a) set.title = s.pinned ? t("site.title.pin", { address: a }) : t("site.place.address", { address: a }); });
  });
  list.querySelectorAll("[data-include]").forEach(b => b.onclick = async () => {
    const res = await fetch(`/regions/${encodeURIComponent(region)}/sites/include`, {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ url: b.dataset.include }) });
    const r = await res.json();
    if (!res.ok) msg(errText(r), "err"); else msg(t("excluded.included", { url: b.dataset.include }), "ok");
    loadSites();
  });
  list.querySelectorAll("[data-forget]").forEach(b => b.onclick = async () => {
    const url = b.dataset.forget;
    if (!confirm(t("excluded.forget.confirm", { url }))) return;
    const res = await fetch(`/regions/${encodeURIComponent(region)}/sites/excluded?url=${encodeURIComponent(url)}`, { method: "DELETE" });
    const r = await res.json();
    if (!res.ok) msg(errText(r), "err"); else msg(t("excluded.forgotten", { url }), "ok");
    loadSites();
  });
}

async function siteAction(s, act) {
  const base = `/regions/${encodeURIComponent(region)}/sites/${encodeURIComponent(s.id)}`;
  let res;
  if (act === "remove") {
    const what = { url: s.url, region: regionName(peers[region]) || region, n: s.doc_count };
    if (!confirm(s.doc_count ? t("site.remove.confirm_docs", what) : t("site.remove.confirm", what))) return;
    res = await fetch(base, { method: "DELETE" });
  } else {
    res = await fetch(base + "/crawl", { method: "POST" });
  }
  const r = await res.json();
  if (!res.ok) msg(errText(r), "err");
  else if (act === "remove") msg(r.docs_removed ? t("site.removed_docs", { url: s.url, n: r.docs_removed }) : t("site.removed", { url: s.url }), "ok");
  else msgWhileCrawling(t("site.crawl_started", { url: s.url }), [s.id]);
  loadSites();
}

// One form, in a modal, to add a website (empty, or filled in from a suggestion) and to edit one.
// The address of a website in the list can't be changed: remove it and add the other one.
const siteForm = $("site-form");
function openSite(s = null, pre = {}) {
  const add = !s;
  const v = s || { url: "", name: "", scope: "", tags: {}, osm: "", local: true, profiles: [], ...pre };
  const host = v.url.replace(/^https?:\/\//, "").replace(/\/$/, "");
  siteForm.innerHTML = `
    <div class="lm-head"><h3>${add ? t("site.form.title.add") : t("site.form.title.edit")}</h3>
      ${add ? "" : `<a class="f" href="${esc(v.url)}" target="_blank" rel="noopener">${esc(host)}</a>`}</div>
    <div class="sedit-grid">
      <fieldset><legend>${t("site.form.general")}</legend>
        ${add ? `<label class="fld">${t("site.form.url")}<input type="text" name="url" placeholder="${t("site.form.url.placeholder")}" value="${esc(v.url)}" autocomplete="off" required></label>` : ""}
        <label class="fld">${t("site.form.name")}<input type="text" name="name" placeholder="${add ? t("site.form.name.placeholder") : esc(host)}" value="${esc(v.name || "")}" autocomplete="off"></label>
        <div class="fld">${t("site.form.tags")}<div class="tagbox"></div></div>
        <label class="fld">${t("site.form.osm")}<input type="text" name="osm" placeholder="${t("site.form.osm.placeholder")}" value="${esc(v.osm || "")}" autocomplete="off"></label>
        <div class="hint">${t("site.form.osm.hint")}</div>
        <div class="fld">${t("site.form.profiles")}<div class="tpick">${typeChips("type", v.profiles || [])}</div></div>
        <div class="hint">${add ? t("site.form.profiles.hint") : profileHint(s)}</div>
      </fieldset>
      <div class="sedit-col">
        <fieldset><legend>${t("site.form.source")}</legend>
          <div class="tpick">
            <label class="tchip"><input type="radio" name="kind" value="local" ${v.local === false ? "" : "checked"}>${t("site.form.source.local")}</label>
            <label class="tchip"><input type="radio" name="kind" value="general" ${v.local === false ? "checked" : ""}>${t("site.form.source.general")}</label></div>
          <div class="hint kind-hint"></div>
          <div class="row">
            <label class="fld"><span class="scope-lbl"></span><input type="text" name="scope" value="${esc(v.scope || "")}" autocomplete="off"></label>
            <label class="fld">${t("site.form.max_pages")}<input type="number" name="max_pages" min="1" max="5000" placeholder="${t("site.form.max_pages.placeholder", { n: s?.profile?.max_pages || 50 })}" value="${v.max_pages || ""}"></label>
          </div>
        </fieldset>
        <fieldset class="where"><legend>${t("site.form.location")}</legend>
          <div class="pin"><b class="where-out"></b></div>
          <div class="acts"><button type="button" class="sec" data-act="pick">${t("site.form.pick")}</button>
            <button type="button" class="sec" data-act="nofix">${t("site.form.nofix")}</button></div>
          <div class="hint">${t("site.form.nofix.hint")}</div>
        </fieldset>
        ${add ? "" : contactBlock(s)}
      </div>
    </div>
    <div class="acts"><span class="meta" id="sm-msg"></span><button class="btn" id="sm-save">${add ? t("site.form.add") : t("common.save")}</button>
      <button type="button" class="sec" data-act="close">${t("common.cancel")}</button></div>`;
  const e = siteForm.elements;
  const field = name => /** @type {HTMLInputElement} */ (e.namedItem(name));
  const smsg = (text, cls = "") => { $("sm-msg").textContent = text; $("sm-msg").className = "meta " + cls; };
  const box = tagEditor(siteForm.querySelector(".tagbox"), v.tags || {});
  const act = (name, fn) => { siteForm.querySelector(`[data-act="${name}"]`).onclick = fn; };
  // local: the whole website belongs to the region, at a spot; general (nos.nl): only its articles about the region
  const showKind = () => {
    const local = siteForm.querySelector('input[name="kind"]:checked').value === "local";
    siteForm.querySelector(".kind-hint").textContent = KIND_HINT[local ? "local" : "general"];
    siteForm.querySelector(".where").hidden = !local;
    siteForm.querySelector(".scope-lbl").textContent = local ? t("site.form.scope.local") : t("site.form.scope.general");
    field("scope").placeholder = local ? t("site.form.scope.local.placeholder") : t("site.form.scope.general.placeholder");
  };
  siteForm.querySelectorAll('input[name="kind"]').forEach(r => r.onchange = showKind);
  showKind();
  // where it is: its pin, the address the crawl found on the website, or no fixed spot
  let picked;  // undefined: unchanged; null: no fixed spot; {lat, lon}: a pin
  const out = siteForm.querySelector(".where-out");
  if (s?.lat != null) {
    const loc = { lat: s.lat, lon: s.lon };
    out.dataset.loc = addrKey(loc);
    showAddress(loc, out, s.pinned ? t("site.prefix.pin") : t("site.prefix.address"));
  } else out.textContent = add ? t("site.nofix") : sitePlace(s);
  const choose = loc => {
    picked = loc;
    if (loc) checkLoc(loc, out);
    else { out.dataset.loc = ""; out.textContent = t("site.nofix"); }
  };
  act("pick", async () => {
    const here = picked !== undefined ? picked : s?.lat != null ? { lat: s.lat, lon: s.lon } : null;  // its pin or its address
    const loc = await pickLocation(here, s ? s.name || s.url : field("url").value.trim() || t("sites.new_site"));
    if (loc !== undefined) choose(loc);
  });
  act("nofix", () => choose(null));
  act("close", () => $("site-modal").close());
  siteForm.onsubmit = async ev => {
    ev.preventDefault();
    const body = { name: field("name").value.trim(), max_pages: field("max_pages").value ? +field("max_pages").value : null,
                   scope: field("scope").value.trim() || null, local: field("kind").value === "local",
                   profiles: checkedTypes(siteForm), tags: box.getTags(), osm: field("osm").value.trim() || null };
    if (add) {
      Object.assign(body, { url: field("url").value.trim(), crawl: true });
      if (picked && body.local) Object.assign(body, picked);
    } else if (picked !== undefined) Object.assign(body, picked || { lat: null, lon: null });  // only a changed location is sent
    const base = `/regions/${encodeURIComponent(region)}/sites`;
    $("sm-save").disabled = true;
    try {
      const res = await fetch(add ? base : `${base}/${encodeURIComponent(s.id)}`, {
        method: add ? "POST" : "PATCH", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
      const r = await res.json();
      if (!res.ok) { smsg(errText(r), "err"); return; }
      $("site-modal").close();
      if (add && body.crawl) msgWhileCrawling(t("sites.added", { url: r.url, region: regionName(peers[region]) || region }), [r.id]);
      else msg(t("site.saved", { url: s.url }), "ok");
      loadSites();
    } catch { smsg(t("error.unreachable"), "err"); }
    finally { $("sm-save").disabled = false; }
  };
  $("site-modal").showModal();
  (add && !v.url ? field("url") : field("name")).focus();
}
$("s-new").onclick = () => openSite();

// ---------------------------------------------------------------- contact: who runs this node (the User-Agent links here)
async function loadContact() {
  let s;
  try { s = await (await fetch("/settings")).json(); }
  catch { $("ct-who").innerHTML = `<dd class="err">${t("error.unreachable")}</dd>`; return; }
  const name = selfName || t("contact.this_region");
  $("ct-title").textContent = selfName ? t("contact.title", { name: selfName }) : t("nav.contact");
  // [label, value, value is HTML already]
  const rows = [[t("contact.person"), s.name, false], [t("contact.organisation"), s.organisation, false],
    [t("contact.email"), s.email && `<a href="mailto:${esc(s.email)}">${esc(s.email)}</a>`, true],
    [t("contact.phone"), s.phone && `<a href="tel:${esc(s.phone.replace(/\s/g, ""))}">${esc(s.phone)}</a>`, true],
    [t("contact.website"), s.website && `<a href="${esc(s.website)}" target="_blank" rel="noopener">${esc(s.website)}</a>`, true]]
    .filter(([, v]) => v).map(([k, v, html]) => `<dt>${k}</dt><dd>${html ? v : esc(v)}</dd>`);
  $("ct-who").innerHTML = rows.length ? rows.join("") : `<dd class="f" style="grid-column:1/-1">${t("contact.none")}</dd>`;
  const token = (s.effective_user_agent.split(" ")[0] || "geofed-crawler").split("/")[0];
  $("ct-crawler").innerHTML = s.crawls ? `<h3>${t("contact.crawler.title")}</h3>
    <p>${t("contact.crawler.intro", { name: esc(name) })}</p>
    <div class="codebox">${esc(s.effective_user_agent)}</div>
    <p>${t("contact.crawler.optout")}</p>
    <div class="codebox">User-agent: ${esc(token)}\nDisallow: /</div>`
    : `<p class="f">${t("contact.no_crawl", { name: esc(name) })}</p>`;
}

// ---------------------------------------------------------------- settings: the node's owner and its crawler
const smsg = (text, cls) => { $("set-msg").textContent = text; $("set-msg").className = "meta " + cls; };
const SET_FIELDS = ["name", "organisation", "email", "phone", "website"];
// The map's colours: a colour field per setting. A colour field is never empty, so data-set says
// whether the operator chose it; not chosen, the node uses the theme's (sent as "").
const COLOR_FIELDS = { region_color: ["set-region-color", "region"], hit_color: ["set-hit-color", "hit"] };
const toHex = rgb => "#" + (rgb.match(/\d+/g) || [0, 0, 0]).slice(0, 3).map(n => (+n).toString(16).padStart(2, "0")).join("");
// the theme's colours: what the page shows without the operator's (<style id="node-colors">)
function themeColors() {
  const own = $("node-colors");
  if (own) own.disabled = true;
  try { return mapColors(); } finally { if (own) own.disabled = false; }
}
function colorField(id, chosen, value) {
  $(id).dataset.set = chosen ? "1" : "";
  if (value) $(id).value = value;
  $(id + "-why").textContent = chosen ? t("settings.colors.own") : t("settings.colors.theme");
}
function showColors(s) {
  const defaults = themeColors();
  for (const [k, [id, which]] of Object.entries(COLOR_FIELDS)) colorField(id, !!s[k], s[k] || toHex(defaults[which]));
}
// the colours just saved: on this page at once, the map included
function applyColors(s) {
  let own = $("node-colors");
  if (!own) { own = document.createElement("style"); own.id = "node-colors"; document.head.append(own); }
  const decls = [["--region", s.region_color], ["--hit", s.hit_color]].filter(([, v]) => v).map(([k, v]) => `${k}:${v}`);
  own.textContent = decls.length ? `:root{${decls.join(";")}}` : "";
  for (const m of [map, lmMap]) if (m) mapPaint(m);
}
for (const [id] of Object.values(COLOR_FIELDS)) $(id).addEventListener("input", () => colorField(id, true));
document.querySelectorAll("[data-color-reset]").forEach(b => b.addEventListener("click", () => {
  const id = b.dataset.colorReset, which = Object.values(COLOR_FIELDS).find(([i]) => i === id)[1];
  colorField(id, false, toHex(themeColors()[which]));
}));
function showSettings(s) {
  $("set-ua").placeholder = s.generated_user_agent || t("settings.ua.placeholder");
  $("set-ua-now").textContent = s.effective_user_agent;
  $("set-ua-why").textContent = { custom: t("settings.ua.source.custom"), contact: t("settings.ua.source.contact"),
    config: t("settings.ua.source.config") }[s.user_agent_source] || "";
  $("set-crawler").hidden = !s.crawls;
  loadPlaces(s.crawls);
  $("set-contact-link").href = "/contact";
}
// ---------------------------------------------------------------- system: versions, storage, metrics (operator only)
const bytes = n => n == null ? "–" : n < 1e3 ? `${n} B` : n < 1e6 ? `${(n / 1e3).toFixed(0)} kB` : n < 1e9 ? `${decimal((n / 1e6).toFixed(1))} MB` : `${decimal((n / 1e9).toFixed(2))} GB`;
const dur = s => s < 120 ? t("duration.s", { n: s }) : s < 7200 ? t("duration.min", { n: Math.round(s / 60) })
  : s < 172800 ? t("duration.h", { n: Math.round(s / 3600) }) : t("duration.d", { n: Math.round(s / 86400) });
const num = n => n == null ? "–" : Number(n).toLocaleString(LOCALE);
const ms = v => v == null ? "–" : `${num(v)} ms`;
let systemTimer = null;
async function loadSystem() {
  clearTimeout(systemTimer);
  if (view !== "settings" || document.body.classList.contains("locked")) { $("sys").hidden = true; return; }
  let x;
  try { const res = await fetch("/admin/system"); if (!res.ok) { $("sys").hidden = true; return; } x = await res.json(); }
  catch { return; }
  $("sys").hidden = false;
  const dl = rows => `<dl class="ct">${rows.filter(r => r[1] != null && r[1] !== "").map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`;
  const sw = x.software, st = x.storage, pr = x.process, se = x.search, fe = x.federation, cr = x.crawl;
  const fromCache = se.searches ? " " + t("sys.from_cache", { pct: Math.round(100 * (se.cached + se.not_modified) / se.searches) }) : "";
  $("sys-body").innerHTML =
    `<h4>${t("sys.software")}</h4>` + dl([
      ["geofed", esc(sw.geofed) + (sw.commit ? ` · <code>${esc(sw.commit)}</code>` : "")],
      ["Python", esc(sw.python)], ["SQLite", esc(sw.sqlite)], [t("sys.platform"), esc(sw.platform)],
      [t("sys.libraries"), Object.entries(sw.libraries).map(([k, v]) => `${esc(k)} ${esc(v || "?")}`).join(", ")]]) +
    `<h4>${t("sys.storage")}</h4>` + dl([
      [t("sys.index"), st.index === "sqlite" ? "SQLite (index.sqlite)" : st.index === "memory" ? t("sys.index.memory") : t("sys.index.none")],
      [t("sys.documents"), x.node.role === "aggregator" ? null : num(st.documents)],
      [t("sys.data_dir"), st.data_dir ? `<code>${esc(st.data_dir)}</code> · ${bytes(st.bytes)}` : t("sys.data_dir.none")],
      [t("sys.files"), st.files.length ? st.files.map(f => `${esc(f.name)} ${bytes(f.bytes)}`).join(", ") : null]]) +
    `<h4>${t("sys.process")}</h4>` + dl([
      [t("sys.uptime"), dur(pr.uptime_s)], [t("sys.memory"), pr.memory_mb == null ? null : `${num(pr.memory_mb)} MB`],
      [t("sys.cpu"), `${num(pr.cpu_s)} s`], [t("sys.threads"), num(pr.threads)]]) +
    `<h4>${t("sys.search")}</h4>` + dl([
      [t("sys.searches"), num(se.searches) + fromCache],
      [t("sys.response_time"), se.measured ? t("sys.response_time.value", { median: ms(se.median_ms), p95: ms(se.p95_ms), n: num(se.measured) }) : t("sys.response_time.none")],
      [t("sys.partial"), se.partial ? t("sys.partial.value", { n: num(se.partial) }) : null],
      [t("sys.cache"), t("sys.cache.value", { entries: num(se.cache.entries), size: num(se.cache.size), ttl: dur(se.cache.ttl_s) })]]) +
    `<h4>${t("sys.federation")}</h4>` + dl([
      [t("sys.role"), x.node.role === "aggregator" ? t("sys.role.aggregator") : t("sys.role.crawl")],
      [t("sys.peers"), t("sys.peers.value", { peers: num(fe.peers), alive: num(fe.alive) })],
      [t("sys.children"), fe.children.length ? fe.children.map(c => `${esc(c.id)}${c.p95_ms != null ? ` (p95 ${ms(c.p95_ms)})` : ""}`).join(", ") : null],
      [t("sys.gossip"), t("sys.gossip.value", { interval: num(fe.gossip_interval_s), timeout: num(fe.timeout_s) })]]) +
    (cr ? `<h4>${t("sys.crawl")}</h4>` + dl([
      [t("sys.sites"), num(cr.sites)], [t("sys.pages"), num(cr.pages)],
      [t("sys.running"), cr.running.length ? cr.running.map(esc).join(", ") : t("sys.running.none")],
      ["User-Agent", `<code>${esc(cr.user_agent)}</code>`]]) : "");
  systemTimer = setTimeout(loadSystem, 10_000);
}

async function loadSettings() {
  $("set-title").textContent = `${t("nav.settings")}${selfName ? " · " + selfName : ""}`;
  loadRegion(); loadParent(); loadSystem();
  try {
    const s = await (await fetch("/settings")).json();
    SET_FIELDS.forEach(k => $("set-" + k).value = s[k] || "");
    $("set-ua").value = s.user_agent || "";
    showColors(s);
    showSettings(s);
  } catch { smsg(t("error.unreachable"), "err"); }
}
$("set-form").addEventListener("submit", async ev => {
  ev.preventDefault();
  const body = Object.fromEntries(SET_FIELDS.map(k => [k, $("set-" + k).value.trim()]));
  body.user_agent = $("set-ua").value.trim();
  for (const [k, [id]] of Object.entries(COLOR_FIELDS)) body[k] = $(id).dataset.set ? $(id).value : "";
  $("set-save").disabled = true;
  try {
    const name = $("set-nodename").value.trim();
    if (regionInfo && name !== regionInfo.name) {
      const res = await fetch("/region", { method: "PUT", headers: { "content-type": "application/json" }, body: JSON.stringify({ name }) });
      const r = await res.json();
      if (!res.ok) { smsg(errText(r), "err"); return; }
      showRegion(r); loadPeers();
    }
    const res = await fetch("/settings", { method: "PUT", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
    const r = await res.json();
    if (!res.ok) { smsg(errText(r), "err"); return; }
    showSettings(r);
    applyColors(r); showColors(r);
    smsg(t("common.saved"), "ok");
  } catch { smsg(t("error.unreachable"), "err"); }
  finally { $("set-save").disabled = false; }
});

// ---------------------------------------------------------------- region: outline and name, edited on the map
let regionInfo = null, edit = null, dragging = null, drawQueued = false;
const rmsg = (text, cls) => { $("rg-msg").textContent = text; $("rg-msg").className = "meta " + (cls || ""); };
let nodeReady = true;
function showRegion(r) {
  regionInfo = r;
  const was = nodeReady;
  nodeReady = r.configured !== false;
  $("setup").hidden = nodeReady;
  $("rg-edit").textContent = nodeReady ? t("region.button.edit") : t("region.button.draw");
  if (was !== nodeReady) { loadPeers(); if (view === "settings") loadParent(); }
  $("set-nodename").value = r.name;
  $("set-nodename-reset").hidden = !r.custom || !r.original_name || r.original_name === r.name;
  $("rg-info").innerHTML = `${t("region.vertices", { n: r.vertices })} · ${tn("region.polygons", r.polygons)} · ` +
    (r.osm ? `${t("region.source.osm")} (<a href="https://www.openstreetmap.org/${esc(r.osm)}" target="_blank" rel="noopener">${esc(r.osm)}</a>)`
      : r.custom ? t("region.source.custom") : t("region.source.file"));
  $("rg-reset").hidden = !r.custom;
}
async function loadRegion() {
  try { showRegion(await (await fetch("/region")).json()); }
  catch { rmsg(t("error.unreachable"), "err"); }
}
// polygons as lists of open rings ([lon, lat] corners, without the closing repeat)
function polysOf(g) {
  const out = [];
  const add = poly => out.push(poly.map(ring => {
    const r = ring.map(c => [c[0], c[1]]);
    if (r.length > 1 && r[0][0] === r.at(-1)[0] && r[0][1] === r.at(-1)[1]) r.pop();
    return r;
  }).filter(r => r.length >= 3));
  const walk = x => {
    if (!x || typeof x !== "object") return;
    if (x.type === "FeatureCollection") (x.features || []).forEach(walk);
    else if (x.type === "Feature") walk(x.geometry);
    else if (x.type === "GeometryCollection") (x.geometries || []).forEach(walk);
    else if (x.type === "Polygon") add(x.coordinates);
    else if (x.type === "MultiPolygon") x.coordinates.forEach(add);
  };
  walk(g);
  return out.filter(p => p.length);
}
function editGeometry() {
  const close = r => [...r, r[0]];
  const polys = edit.polys.map(p => p.map(close));
  return polys.length === 1 ? { type: "Polygon", coordinates: polys[0] } : { type: "MultiPolygon", coordinates: polys };
}
function drawEdit() {
  if (drawQueued) return;
  drawQueued = true;
  requestAnimationFrame(() => {
    drawQueued = false;
    if (!edit || !HAS_MAP) return;
    const verts = [], mids = [];
    edit.polys.forEach((poly, p) => poly.forEach((ring, r) => ring.forEach((c, i) => {
      const n = ring[(i + 1) % ring.length];
      verts.push({ type: "Feature", geometry: { type: "Point", coordinates: c }, properties: { p, r, i } });
      mids.push({ type: "Feature", geometry: { type: "Point", coordinates: [(c[0] + n[0]) / 2, (c[1] + n[1]) / 2] }, properties: { p, r, i } });
    })));
    map.getSource("edit-shape").setData({ type: "Feature", geometry: editGeometry(), properties: {} });
    map.getSource("edit-verts").setData({ type: "FeatureCollection", features: verts });
    map.getSource("edit-mids").setData({ type: "FeatureCollection", features: mids });
    $("rg-count").textContent = t("region.vertices", { n: verts.length });
  });
}
function hideOwnRegion(hide) {
  const not = ["!=", ["get", "id"], selfId];
  map.setFilter("region-fill", hide ? not : null);
  map.setFilter("region-line", hide ? ["all", ["get", "alive"], not] : ["get", "alive"]);
  map.setFilter("region-line-down", hide ? ["all", ["!", ["get", "alive"]], not] : ["!", ["get", "alive"]]);
}
async function startEdit(geojson, what) {
  if (!HAS_MAP) { rmsg(t("region.no_map"), "err"); return; }
  const polys = polysOf(geojson);
  if (!polys.length) { rmsg(t("region.no_polygon"), "err"); return; }
  await mapReady;
  edit = { polys };
  $("rg-what").textContent = what;
  $("rg-editing").hidden = false; $("rg-acts").hidden = true;
  rmsg("");
  hideOwnRegion(true);
  map.dragRotate.disable(); map.doubleClickZoom.disable(); map.touchZoomRotate.disableRotation();
  drawEdit();
  map.fitBounds(boundsOf(polys), { padding: 30, maxZoom: 14 });
}
function stopEdit() {
  if (!edit) return;
  edit = null; dragging = null;
  $("rg-editing").hidden = true; $("rg-acts").hidden = false;
  if (HAS_MAP) mapReady.then(() => {
    for (const s of ["edit-shape", "edit-verts", "edit-mids"]) map.getSource(s).setData(empty());
    hideOwnRegion(false);
    map.dragPan.enable(); map.dragRotate.enable(); map.doubleClickZoom.enable(); map.touchZoomRotate.enableRotation();
  });
}
$("rg-edit").onclick = () => {
  if (!regionInfo) return;
  if (nodeReady || !HAS_MAP) return startEdit(regionInfo.geojson, t("region.what.edit"));
  // not set up yet: start from a rectangle in the middle of the map view, to be dragged into shape
  const b = map.getBounds(), w = b.getWest(), e = b.getEast(), s = b.getSouth(), n = b.getNorth();
  const x = (e - w) / 4, y = (n - s) / 4;
  startEdit({ type: "Polygon", coordinates: [[[w + x, s + y], [e - x, s + y], [e - x, n - y], [w + x, n - y], [w + x, s + y]]] },
            t("region.what.draw"));
};
$("rg-upload").onclick = () => $("rg-file").click();
$("rg-file").onchange = async () => {
  const file = $("rg-file").files[0];
  $("rg-file").value = "";
  if (!file) return;
  if (file.size > 150e6) { rmsg(t("region.file.too_big"), "err"); return; }
  rmsg(t("region.file.reading", { file: file.name }));
  let g;
  try { g = JSON.parse(await file.text()); } catch { rmsg(t("region.file.invalid", { file: file.name }), "err"); return; }
  rmsg("");
  // a file with several areas (e.g. every gemeente of PDOK): use one, never all of them merged
  const areas = featuresOf(g).filter(f => ["Polygon", "MultiPolygon"].includes(f.geometry?.type));
  if (areas.length <= 1) { startEdit(areas[0] || g, t("region.what.uploaded", { file: file.name })); return; }
  const nameOf = f => { const p = f.properties || {}; return String(p.naam || p.name || p.gemeentenaam || p.statnaam || p.NAME || p.id || ""); };
  const plain = s => s.toLowerCase().replace(/^(gemeente|provincie)\s+/, "").trim();
  const want = plain(regionInfo?.name || selfName || "");
  const match = areas.filter(f => plain(nameOf(f)) === want);
  if (match.length === 1) {
    startEdit(match[0], t("region.what.match", { name: nameOf(match[0]), file: file.name, n: areas.length }));
    return;
  }
  const order = areas.map((f, i) => [nameOf(f) || t("region.area_n", { n: i + 1 }), i]).sort((a, b) => a[0].localeCompare(b[0], LOCALE));
  $("rg-feature").innerHTML = order.map(([n, i]) => `<option value="${i}">${esc(n)}</option>`).join("");
  $("rg-choose-why").textContent = t("region.choose", { file: file.name, n: areas.length });
  $("rg-choose").hidden = false; $("rg-acts").hidden = true;
  $("rg-use").onclick = () => {
    const f = areas[+$("rg-feature").value];
    $("rg-choose").hidden = true;
    startEdit(f, t("region.what.chosen", { name: nameOf(f), file: file.name }));
  };
};
$("rg-choose-cancel").onclick = () => { $("rg-choose").hidden = true; $("rg-acts").hidden = false; rmsg(t("region.not_uploaded")); };
$("rg-cancel").onclick = () => { stopEdit(); rmsg(t("region.not_saved")); };
// the region from an OpenStreetMap boundary: search a name, pick one of the boundaries found
const osmPick = open => { $("rg-osm").hidden = !open; $("rg-acts").hidden = open; if (open) $("rg-osm-q").focus(); };
$("rg-osm-open").onclick = () => { stopEdit(); osmPick(true); $("rg-osm-q").value ||= regionInfo?.name || ""; };
$("rg-osm-cancel").onclick = () => { osmPick(false); $("rg-osm-list").innerHTML = ""; rmsg(""); };
async function findOsmBoundaries() {
  const q = $("rg-osm-q").value.trim();
  if (q.length < 2) return;
  rmsg(t("region.osm.searching"));
  $("rg-osm-find").disabled = true;
  try {
    const res = await fetch(`/region/osm?q=${encodeURIComponent(q)}`);
    const r = await res.json();
    if (!res.ok) { rmsg(errText(r), "err"); return; }
    rmsg(r.boundaries.length ? "" : t("region.osm.none", { q }), r.boundaries.length ? "" : "err");
    $("rg-osm-list").innerHTML = r.boundaries.map(b => `<button type="button" class="sec osm-pick" data-osm="${esc(b.osm)}" data-name="${esc(b.name)}">
      <b>${esc(b.name)}</b> <span class="f">${esc(b.description)}</span></button>`).join("");
    $("rg-osm-list").querySelectorAll("[data-osm]").forEach(b => b.onclick = () => useOsmBoundary(b.dataset.osm, b.dataset.name));
  } catch { rmsg(t("error.unreachable"), "err"); }
  finally { $("rg-osm-find").disabled = false; }
}
async function useOsmBoundary(ref, name) {
  rmsg(t("region.osm.saving"));
  try {
    const res = await fetch("/region/osm", { method: "PUT", headers: { "content-type": "application/json" }, body: JSON.stringify({ osm: ref }) });
    const r = await res.json();
    if (!res.ok) { rmsg(errText(r), "err"); return; }
    osmPick(false); $("rg-osm-list").innerHTML = "";
    showRegion(r); loadPeers();
    rmsg(t("region.osm.saved", { name }), "ok");
  } catch { rmsg(t("error.unreachable"), "err"); }
}
$("rg-osm-find").onclick = findOsmBoundaries;
$("rg-osm-q").addEventListener("keydown", ev => { if (ev.key === "Enter") { ev.preventDefault(); findOsmBoundaries(); } });
$("rg-save").onclick = async () => {
  if (!edit) return;
  $("rg-save").disabled = true;
  try {
    const res = await fetch("/region", { method: "PUT", headers: { "content-type": "application/json" },
                                         body: JSON.stringify({ geojson: editGeometry() }) });
    const r = await res.json();
    if (!res.ok) { rmsg(errText(r), "err"); return; }
    stopEdit(); showRegion(r); loadPeers();
    rmsg(t("region.saved"), "ok");
  } catch { rmsg(t("error.unreachable"), "err"); }
  finally { $("rg-save").disabled = false; }
};
$("rg-reset").onclick = async () => {
  if (!confirm(t("region.reset.confirm"))) return;
  const r = await (await fetch("/region", { method: "DELETE" })).json();
  stopEdit(); showRegion(r); loadPeers();
  rmsg(t("region.reset.done"), "ok");
};
$("set-nodename-reset").onclick = () => { if (regionInfo) $("set-nodename").value = regionInfo.original_name; };

// ---------------------------------------------------------------- places: which articles of general websites are about the region
let places = [];
const plmsg = (text, cls = "") => { $("pl-msg").textContent = text; $("pl-msg").className = "meta " + cls; };
const SOURCE_NL = { gemeente: t("places.source.gemeente"), woonplaats: t("places.source.woonplaats"), wijk: t("places.source.wijk"),
  buurt: t("places.source.buurt"), eigen: t("places.source.eigen") };
function showPlaces(p) {
  places = p.names.map(n => ({ ...n }));
  $("pl-code").value = p.code || "";
  $("pl-pc").value = (p.postcodes || []).join(", ");
  $("pl-info").textContent = p.default
    ? t("places.default")
    : `${p.gemeente || ""}${p.code ? " (" + p.code + ")" : ""} · ` +
      t("places.counts", { strong: places.filter(n => n.strength === "strong").length, weak: places.filter(n => n.strength === "weak").length }) +
      (p.fetched ? " · " + t("places.fetched", { date: new Date(p.fetched * 1000).toLocaleDateString(LOCALE) }) : "");
  renderPlaces();
}
function renderPlaces() {
  $("pl-list").innerHTML = places.map((n, i) => `<div class="plrow"><span>${esc(n.name)}</span><span class="src">${esc(SOURCE_NL[n.source] || n.source || "")}</span>
      <select data-i="${i}">${[["strong", t("places.strength.strong")], ["weak", t("places.strength.weak")], ["off", t("places.strength.off")]].map(([v, l]) =>
        `<option value="${v}" ${n.strength === v ? "selected" : ""}>${l}</option>`).join("")}</select>
      ${n.source === "eigen" ? `<button type="button" class="sec admin" data-rm="${i}" title="${t("places.remove")}">×</button>` : "<span></span>"}</div>`).join("");
  $("pl-list").querySelectorAll("select").forEach(sel => sel.onchange = () => places[+sel.dataset.i].strength = sel.value);
  $("pl-list").querySelectorAll("[data-rm]").forEach(b => b.onclick = () => { places.splice(+b.dataset.rm, 1); renderPlaces(); });
  $("pl-list").querySelectorAll("select").forEach(sel => sel.disabled = document.body.classList.contains("locked"));
}
async function loadPlaces(crawls) {
  $("pl").hidden = !crawls;
  if (!crawls) return;
  try { showPlaces(await (await fetch("/places")).json()); } catch { plmsg(t("error.unreachable"), "err"); }
}
$("pl-add").onclick = () => {
  const name = $("pl-new").value.trim();
  if (!name) return;
  if (!places.some(n => n.name.toLowerCase() === name.toLowerCase())) places.push({ name, strength: "strong", source: "eigen" });
  $("pl-new").value = ""; renderPlaces();
};
$("pl-fetch").onclick = async () => {
  $("pl-fetch").disabled = true; plmsg(t("places.fetching"));
  try {
    const res = await fetch("/places/fetch", { method: "POST", headers: { "content-type": "application/json" },
                                               body: JSON.stringify({ code: $("pl-code").value.trim() || null }) });
    const r = await res.json();
    if (!res.ok) { plmsg(errText(r), "err"); return; }
    showPlaces(r); plmsg(t("places.fetched_msg"), "ok");
  } catch { plmsg(t("error.unreachable"), "err"); }
  finally { $("pl-fetch").disabled = false; }
};
$("pl-save").onclick = async () => {
  const res = await fetch("/places", { method: "PUT", headers: { "content-type": "application/json" },
    body: JSON.stringify({ names: places, postcodes: $("pl-pc").value.split(/[\s,;]+/).filter(Boolean) }) });
  const r = await res.json();
  if (!res.ok) { plmsg(errText(r), "err"); return; }
  showPlaces(r); plmsg(t("places.saved"), "ok");
};

// ---------------------------------------------------------------- federation: the parent this node hangs under
const fmsg = (text, cls = "") => { $("fed-msg").textContent = text; $("fed-msg").className = "meta " + cls; };
const FED_STATE = {
  // templates: {url} and {name} are filled in by showParent
  none: t("fed.state.none"),
  setup: t("fed.state.setup"),
  waiting: t("fed.state.waiting"),
  requested: t("fed.state.requested"),
  member: t("fed.state.member"),
};
function showParent(p) {
  const role = p.node.role === "aggregator"
    ? t("fed.role.aggregator") : t("fed.role.crawl");
  $("fed-role").innerHTML = role + " " + t("fed.id", { id: `<code>${esc(p.node.id)}</code>` });
  const name = p.parent ? esc(p.parent.name) : esc(p.url || "");
  $("fed-state").innerHTML = (FED_STATE[p.state] || "").replace("{url}", esc(p.url || "")).replace("{name}", name);
  $("fed-form").hidden = p.derived;
  if (p.derived) $("fed-state").innerHTML += p.url
    ? ` <span class="f">${t("fed.derived.parent")}</span>`
    : ` <span class="f">${t("fed.derived.top")}</span>`;
  $("fed-url").value = p.url || "";
  $("fed-leave").hidden = !p.url;
  $("fed-go").textContent = p.url ? t("common.change") : t("fed.join");
}
async function loadParent() {
  try { showParent(await (await fetch("/federation/parent")).json()); } catch { fmsg(t("error.unreachable"), "err"); }
}
$("fed-form").addEventListener("submit", async ev => {
  ev.preventDefault();
  $("fed-go").disabled = true; fmsg(t("fed.connecting"));
  try {
    const res = await fetch("/federation/parent", { method: "PUT", headers: { "content-type": "application/json" },
                                                    body: JSON.stringify({ url: $("fed-url").value.trim() }) });
    const r = await res.json();
    if (!res.ok) { fmsg(errText(r), "err"); return; }
    showParent(r); fmsg(t("fed.joined"), "ok");
  } catch { fmsg(t("error.unreachable"), "err"); }
  finally { $("fed-go").disabled = false; }
});
$("fed-leave").onclick = async () => {
  if (!confirm(t("fed.leave.confirm"))) return;
  const res = await fetch("/federation/parent", { method: "DELETE" });
  const r = await res.json();
  if (res.ok) { showParent(r); fmsg(t("fed.left"), "ok"); } else fmsg(errText(r), "err");
};
setInterval(() => { if (view === "settings" && !$("fed-url").matches(":focus")) loadParent(); }, 5000);

// ---------------------------------------------------------------- admin login
// Searching and reading are public; changing this node needs its operator's password
// (a session cookie set by /admin/login). Without a password on a test setup it stays open.
let admin = { required: false, logged_in: true, domain: null, child_suffix: null };
function applyAdmin() {
  const locked = admin.required && !admin.logged_in;
  document.body.classList.toggle("locked", locked);
  statusNav();
  if (view === "settings") loadSystem();
  $("nav-login").hidden = !admin.required;
  $("nav-login").textContent = admin.logged_in ? t("nav.logout") : t("nav.login");
  $("set-form").querySelectorAll("input").forEach(i => i.disabled = locked);
  $("fed-url").disabled = locked;
  // in a federation with a domain a child's address follows from its id: no address field
  $("c-url").hidden = !!admin.domain; derivedHint();
}
function derivedHint() {
  const d = $("c-derived");
  if (!admin.domain) { d.hidden = true; return; }
  const id = $("c-id").value.trim().toLowerCase() || "<id>";
  d.hidden = false;
  d.textContent = t("children.derived", { url: `https://${id}.${admin.child_suffix}`, domain: admin.domain });
}
$("c-id").addEventListener("input", derivedHint);
async function loadAdmin() {
  try { admin = await (await realFetch("/admin/session")).json(); } catch { /* old node: stay open */ }
  applyAdmin();
}
let loginDone = null;
function login(why) {
  $("login-why").textContent = why || (admin.has_password === false ? t("login.why.no_password") : t("login.why.default"));
  $("login-msg").textContent = ""; $("login-pw").value = "";
  if (!$("login-modal").open) $("login-modal").showModal();
  $("login-pw").focus();
  return new Promise(r => loginDone = r);
}
$("login-form").addEventListener("submit", async ev => {
  ev.preventDefault();
  $("login-go").disabled = true;
  try {
    const res = await realFetch("/admin/login", { method: "POST", headers: { "content-type": "application/json" },
                                                   body: JSON.stringify({ password: $("login-pw").value }) });
    if (!res.ok) { $("login-msg").textContent = res.status === 401 ? t("login.wrong_password") : errText(await res.json()); return; }
    $("login-modal").close(); addresses.clear();
    await loadAdmin(); fromUrl(); loginDone?.(true);
  } catch { $("login-msg").textContent = t("error.unreachable"); }
  finally { $("login-go").disabled = false; }
});
$("login-cancel").onclick = () => { $("login-modal").close(); loginDone?.(false); };
$("nav-login").onclick = async ev => {
  ev.preventDefault();
  if (!admin.logged_in) return login();
  await realFetch("/admin/logout", { method: "POST" });
  if (view === "settings") history.replaceState(null, "", "/");  // Instellingen is only for the operator
  await loadAdmin(); fromUrl();
};
document.addEventListener("click", ev => { if (ev.target.closest("[data-login]")) { ev.preventDefault(); login(); } });
// a change refused for want of a login (session expired, other tab logged out): ask for the password
const realFetch = window.fetch.bind(window);
window.fetch = async (url, opts = {}) => {
  const res = await realFetch(url, opts);
  if (res.status === 401 && (opts.method || "GET") !== "GET") {
    admin.logged_in = false; applyAdmin();
    login(t("login.why.expired"));
  }
  return res;
};

// ---------------------------------------------------------------- theme switch: system → light → dark
const THEME_NEXT = { system: "light", light: "dark", dark: "system" };
const THEME_NAME = { system: t("theme.system"), light: t("theme.light"), dark: t("theme.dark") };
const svg = d => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
const THEME_ICON = {
  system: svg('<circle cx="12" cy="12" r="9"/><path d="M12 3a9 9 0 0 0 0 18z" fill="currentColor"/>'),
  light: svg('<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>'),
  dark: svg('<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>'),
};
function themeButton() {
  const cur = theme.choice(), b = $("theme");
  b.innerHTML = THEME_ICON[cur];
  b.title = t("theme.title", { now: THEME_NAME[cur], next: THEME_NAME[THEME_NEXT[cur]] });
  b.setAttribute("aria-label", b.title);
}
$("theme").addEventListener("click", () => theme.set(THEME_NEXT[theme.choice()]));
theme.onChange(() => { themeButton(); restyle(map); restyle(lmMap); });
themeButton();

loadPeers();
// an aggregator's map shows the regions below it live (online, documents); a crawl node shows
// only itself, which changes only when its operator changes it, and that loads it again then.
// Nobody looks at a hidden tab: asked again as soon as it is shown.
const peersLive = () => !isCrawlNode(selfId);
setInterval(() => { if (peersLive() && !document.hidden) loadPeers(); }, 3000);
document.addEventListener("visibilitychange", () => { if (peersLive() && !document.hidden) loadPeers(); });
loadAdmin().then(fromUrl);
fetch("/region").then(r => r.json()).then(r => { if (view !== "settings") showRegion(r); }).catch(() => {});
