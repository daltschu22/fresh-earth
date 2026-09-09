"use strict";
const $ = id => document.getElementById(id);
let locationPoint = null, marker = null, crop = null, overlay = null;
let currentJob = null, displayedIndex = null, generation = 0, ready = false, busy = false;
const map = L.map("map", {worldCopyJump: true, minZoom: 2}).setView([30, 0], 2);
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
}).addTo(map);
L.control.scale({imperial: false}).addTo(map);
const markerIcon = L.divIcon({className: "location-marker", iconSize: [18, 18], iconAnchor: [9, 9]});

async function api(path, method = "GET", body) {
  const response = await fetch(path, {method, headers: body ? {"Content-Type": "application/json"} : {}, body: body ? JSON.stringify(body) : undefined});
  if (response.status === 204) return null;
  const payload = await response.json();
  if (!response.ok) throw new Error(typeof payload.detail === "string" ? payload.detail : "Check the location and search settings, then try again.");
  return payload;
}
function status(text, kind = "") { $("status").textContent = text; $("status").className = `status ${kind}`; }
function isAerial() { return $("imagery-mode").value === "aerial"; }
function updateButton() { $("search").disabled = (!ready && !isAerial()) || !locationPoint || busy; }
function resetImage() {
  resetAerial();
  displayedIndex = null;
  ["satellite-image", "download", "metadata", "image-detail"].forEach(id => $(id).hidden = true);
  $("empty-preview").hidden = false;
  $("preview-title").textContent = "Your next perspective.";
  $("overlay-toggle").disabled = true;
  $("overlay-toggle").checked = false;
  if (overlay) map.removeLayer(overlay);
  overlay = null;
}
function areaBounds() {
  if (!locationPoint) return null;
  const delta = Number($("area").value) / 2 / 111.32;
  const dx = delta / Math.cos(locationPoint.lat * Math.PI / 180);
  return [[locationPoint.lat - delta, locationPoint.lon - dx], [locationPoint.lat + delta, locationPoint.lon + dx]];
}
function drawCrop(fit = false) {
  $("area-value").value = `${$("area").value} km`;
  const bounds = areaBounds();
  if (!bounds) return;
  if (crop) map.removeLayer(crop);
  crop = L.rectangle(bounds, {color: "#315d38", weight: 2, fillColor: "#95b365", fillOpacity: .12, dashArray: "6 4"}).addTo(map);
  $("crop-caption").textContent = `${Number($("area").value).toFixed(1)} × ${Number($("area").value).toFixed(1)} km search area`;
  if (fit) map.fitBounds(bounds, {padding: [35, 35], maxZoom: 15});
}
function invalidate() {
  generation++;
  if (currentJob && ["searching", "checking"].includes(currentJob.status)) api(`/api/search/${currentJob.id}`, "DELETE").catch(() => {});
  currentJob = null; busy = false; resetImage(); updateButton();
  $("history-count").textContent = "0";
  $("history-list").replaceChildren();
  const p = document.createElement("p"); p.className = "history-empty"; p.textContent = "Run a search to see acquisitions for these settings."; $("history-list").append(p);
}
function setLocation(point, fit = true) {
  invalidate(); locationPoint = point;
  if (marker) map.removeLayer(marker);
  marker = L.marker([point.lat, point.lon], {icon: markerIcon}).addTo(map);
  $("location-label").textContent = point.label;
  $("coordinates").textContent = `${point.lat.toFixed(5)}, ${point.lon.toFixed(5)}`;
  $("locations").replaceChildren(); $("recenter").disabled = false;
  drawCrop(fit); updateButton();
  status(isAerial() ? "Location selected. Find detailed aerial imagery." : ready ? "Location selected. Find its freshest usable image." : "Location selected. Connect Copernicus to retrieve satellite imagery.");
}
map.on("click", event => {
  const lat = event.latlng.lat, lon = ((event.latlng.lng + 180) % 360 + 360) % 360 - 180;
  if (lat < -80 || lat > 84) { status("Select a location between 80° south and 84° north.", "error"); return; }
  setLocation({lat, lon, label: "Pinned location"}, false);
});
$("geocode-form").addEventListener("submit", async event => {
  event.preventDefault(); $("find-location").disabled = true;
  status("Finding your location…", "busy");
  try {
    const {locations} = await api("/api/geocode", "POST", {query: $("query").value});
    $("locations").replaceChildren();
    if (!locations.length) { status("No matching address. Try a nearby place or select a point on the map.", "error"); return; }
    if (locations.length === 1) { setLocation(locations[0]); return; }
    for (const point of locations) {
      const button = document.createElement("button"); button.type = "button"; button.textContent = point.label;
      button.addEventListener("click", () => setLocation(point)); $("locations").append(button);
    }
    status("Choose the matching location from the results.");
  } catch (error) { status(error.message, "error"); }
  finally { $("find-location").disabled = false; }
});
$("area").addEventListener("input", () => { invalidate(); drawCrop(); });
for (const id of ["days", "cloud"]) $(id).addEventListener("change", () => { invalidate(); status("Search settings changed. Run a new search."); });
$("recenter").addEventListener("click", () => drawCrop(true));
$("overlay-toggle").addEventListener("change", () => { if (overlay) $("overlay-toggle").checked ? overlay.addTo(map) : map.removeLayer(overlay); });

const dateText = value => new Date(value).toLocaleDateString(undefined, {day: "numeric", month: "short", year: "numeric", timeZone: "UTC"});
function ageText(value) {
  const hours = Math.max(0, (Date.now() - new Date(value).getTime()) / 3600000);
  return hours < 24 ? `${Math.floor(hours)} hours old` : `${Math.floor(hours / 24)} days old`;
}
function showImage(item, index) {
  if (!item.image_id || !currentJob) return;
  displayedIndex = index;
  const imageUrl = `/api/images/${item.image_id}.png`, quality = item.quality;
  $("satellite-image").src = imageUrl;
  $("satellite-image").alt = `Sentinel-2 true-color image of ${currentJob.request.label}, acquired ${dateText(item.scene.acquired_at)}. Cloud coverage ${quality.cloud_percent.toFixed(1)}%.`;
  $("satellite-image").hidden = false; $("empty-preview").hidden = true;
  $("preview-title").textContent = `${dateText(item.scene.acquired_at)} · ${ageText(item.scene.acquired_at)}`;
  $("download").href = `${imageUrl}?download=true`; $("download").hidden = false;
  $("metadata").replaceChildren();
  for (const [label, value] of [["Acquired (UTC)", dateText(item.scene.acquired_at)], ["Local cloud", `${quality.cloud_percent.toFixed(1)}%`], ["Resolution", `${item.scene.resolution_m} m / pixel`], ["Source", item.scene.source]]) {
    const div = document.createElement("div"); div.className = "metric";
    const title = document.createElement("label"); title.textContent = label;
    const strong = document.createElement("strong"); strong.textContent = value; div.append(title, strong); $("metadata").append(div);
  }
  $("metadata").hidden = false;
  const details = $("image-detail"); details.replaceChildren(); details.hidden = false;
  details.append(`Valid data ${quality.coverage_percent.toFixed(1)}% · Shadow ${quality.shadow_percent.toFixed(1)}% · Snow ${quality.snow_percent.toFixed(1)}% · Tile cloud ${item.scene.tile_cloud_percent === null ? "unknown" : item.scene.tile_cloud_percent.toFixed(1) + "%"} · Free`);
  const link = document.createElement("a"); link.href = `/api/images/${item.image_id}.json`; link.textContent = "Download metadata"; details.append(link);
  if (overlay) map.removeLayer(overlay);
  const [west, south, east, north] = currentJob.bbox;
  overlay = L.imageOverlay(imageUrl, [[south, west], [north, east]], {opacity: .9});
  $("overlay-toggle").disabled = false;
  if ($("overlay-toggle").checked) overlay.addTo(map);
  if (crop) { map.removeLayer(crop); crop = L.rectangle([[south, west], [north, east]], {color: "#315d38", weight: 2, fillOpacity: 0, dashArray: "6 4"}).addTo(map); }
  renderHistory();
}
$("satellite-image").addEventListener("error", () => { status("The image could not load. Select this acquisition again to reload it.", "error"); $("download").hidden = true; });
function renderHistory() {
  if (isAerial() && aerialSession) { renderAerialHistory(); return; }
  $("history-list").replaceChildren();
  const acquisitions = currentJob?.acquisitions || [];
  $("history-count").textContent = String(acquisitions.length);
  if (!acquisitions.length) { const p = document.createElement("p"); p.className = "history-empty"; p.textContent = "No acquisitions to display yet."; $("history-list").append(p); return; }
  acquisitions.forEach((item, index) => {
    const button = document.createElement("button"); button.type = "button"; button.className = `acquisition ${displayedIndex === index ? "active" : ""}`; button.disabled = busy;
    button.setAttribute("aria-pressed", String(displayedIndex === index));
    const date = document.createElement("strong"); date.textContent = dateText(item.scene.acquired_at);
    const small = document.createElement("small"); small.textContent = `${new Date(item.scene.acquired_at).toISOString().slice(11, 16)} UTC · ${item.scene.source}`;
    const badge = document.createElement("span"); badge.className = `badge ${item.status}`;
    badge.textContent = ({unchecked: "Check this acquisition", checking: "Checking…", clear: "Usable image", rejected: "Doesn’t meet quality filters", error: "Retry acquisition"})[item.status];
    const arrow = document.createElement("span"); arrow.className = "arrow"; arrow.textContent = "↗";
    button.append(date, small, badge, arrow); button.addEventListener("click", () => inspect(index)); $("history-list").append(button);
  });
}
async function inspect(index) {
  const token = generation, job = currentJob;
  busy = true; updateButton(); renderHistory(); status("Rendering the selected acquisition and checking local clouds…", "busy");
  try {
    const item = await api(`/api/search/${job.id}/acquisitions/${index}`, "POST");
    if (token !== generation) return;
    currentJob.acquisitions[index] = item; showImage(item, index);
    status(item.status === "clear" ? "Selected acquisition meets your quality limits." : item.reason + " Shown for reference.", item.status === "clear" ? "" : "error");
  } catch (error) { if (token === generation) status(error.message, "error"); }
  finally { if (token === generation) { busy = false; updateButton(); renderHistory(); } }
}
$("search-form").addEventListener("submit", async event => {
  event.preventDefault(); if (!locationPoint || busy || (!ready && !isAerial())) return;
  if (isAerial()) { await searchAerial(); return; }
  invalidate(); const token = generation; busy = true; updateButton();
  status("Searching recent Sentinel-2 acquisitions…", "busy");
  try {
    const job = await api("/api/search", "POST", {...locationPoint, area_km: Number($("area").value), days: Number($("days").value), max_cloud: Number($("cloud").value)});
    if (token !== generation) { api(`/api/search/${job.id}`, "DELETE").catch(() => {}); return; }
    currentJob = job;
    while (token === generation) {
      const latest = await api(`/api/search/${job.id}`);
      if (token !== generation) return;
      currentJob = latest; status(latest.message, ["searching", "checking"].includes(latest.status) ? "busy" : latest.status === "error" ? "error" : ""); renderHistory();
      if (["complete", "error"].includes(latest.status)) {
        if (latest.selected_index !== null) showImage(latest.acquisitions[latest.selected_index], latest.selected_index);
        break;
      }
      await new Promise(resolve => setTimeout(resolve, 1200));
    }
  } catch (error) { if (token === generation) status(error.message, "error"); }
  finally { if (token === generation) { busy = false; updateButton(); renderHistory(); } }
});
api("/api/config").then(config => {
  ready = config.imagery_ready; $("setup").hidden = ready || isAerial();
  $("connection").textContent = ready ? "Copernicus connected" : "Copernicus setup needed";
  $("connection").classList.toggle("ready", ready); updateButton();
}).catch(error => status(error.message, "error"));

let aerialSession = null, aerialMap = null, aerialLayer = null, aerialMarker = null, aerialIndex = 0;
let aerialTileErrors = 0, aerialTileCount = 0, aerialTilesLoading = false;
function resetAerial() {
  aerialSession = null;
  if (aerialMap && aerialLayer) aerialMap.removeLayer(aerialLayer);
  aerialLayer = null;
  $("aerial-view").hidden = true;
  $("aerial-metadata").hidden = true;
}
function updateMode() {
  const aerial = isAerial();
  $("satellite-filters").hidden = aerial;
  $("satellite-quality-hint").hidden = aerial;
  $("setup").hidden = aerial || ready;
  $("mode-hint").textContent = aerial ? "Inspect property detail with NAIP and MassGIS. Aerial captures may be several years old." : "Find the newest clear Sentinel-2 capture. Each pixel covers about 10 × 10 meters.";
  $("search").textContent = aerial ? "Find detailed imagery →" : "Find freshest image →";
  $("preview-eyebrow").textContent = aerial ? "DETAILED AERIAL VIEW" : "SATELLITE PREVIEW";
  $("history-title").textContent = aerial ? "Aerial collections" : "Acquisition history";
  $("history-hint").textContent = aerial ? "Sharpest first · Capture dates included" : "Newest first · Select a date to inspect the same area";
  $("resolution-note").replaceChildren();
  const p = document.createElement("p");
  p.textContent = aerial ? "Zoom to inspect buildings and roads. Resolution varies by collection. Aerial photography is an older reference view; use Recent satellite to check more recent conditions." : "A landscape-level view. Sentinel-2’s 10 m pixels show fields, coastlines, and urban change. Individual building details are limited.";
  $("resolution-note").append(p);
  updateButton();
}
$("imagery-mode").addEventListener("change", () => { invalidate(); updateMode(); status("View changed. Search the selected location."); });
function captureRange(scene) {
  const start = dateText(scene.acquired_at), end = dateText(scene.acquired_until);
  return start === end ? start : `${start} – ${end}`;
}
function aerialAge(scene) {
  const newest = Math.max(0, Math.floor((Date.now() - new Date(scene.acquired_until).getTime()) / 86400000));
  const oldest = Math.max(0, Math.floor((Date.now() - new Date(scene.acquired_at).getTime()) / 86400000));
  return newest === oldest ? `${newest} days old` : `${newest}–${oldest} days old`;
}
function resolutionText(value) { return value < 1 ? `${Math.round(value * 100)} cm / pixel` : `${value} m / pixel`; }
function aerialBounds() { const [w,s,e,n] = aerialSession.bbox; return [[s,w],[n,e]]; }
function downloadBounds() {
  const b = aerialMap.getBounds(), [w,s,e,n] = aerialSession.bbox;
  return [Math.max(w, b.getWest()), Math.max(s, b.getSouth()), Math.min(e, b.getEast()), Math.min(n, b.getNorth())];
}
function updateDownloadSize() {
  if (!aerialSession || !aerialMap) return;
  const [w,s,e,n] = downloadBounds(), scene = aerialSession.scenes[aerialIndex];
  const lat = (n + s) / 2;
  const z = Math.min(scene.max_native_zoom, Math.ceil(Math.log2(156543.033928 * Math.cos(lat * Math.PI / 180) / scene.resolution_m)));
  const a = aerialMap.project([n,w], z), b = aerialMap.project([s,e], z);
  const width = Math.ceil(b.x) - Math.floor(a.x), height = Math.ceil(b.y) - Math.floor(a.y);
  const count = (Math.floor((b.x - 1) / 256) - Math.floor(a.x / 256) + 1) * (Math.floor((b.y - 1) / 256) - Math.floor(a.y / 256) + 1);
  const tooLarge = Math.max(width,height) > 4000 || count > 144;
  $("aerial-download").disabled = tooLarge;
  $("aerial-download-note").textContent = tooLarge ? "Zoom in to download this view at full tile detail (up to 4,000 px per side)." : `${width} × ${height} px · Source ${resolutionText(scene.resolution_m)} · PNG without resizing`;
}
function setAerialTileStatus() {
  if (!aerialSession) return;
  $("aerial-loading").textContent = aerialTilesLoading ? "Loading image tiles…" : aerialTileErrors ? `${aerialTileErrors} tiles could not load. Use Reload tiles to retry, or search again if this session expired.` : aerialTileCount ? "Imagery loaded. Blank areas have no coverage in this collection. Pan to explore; use + and − to zoom." : "Loading image tiles…";
}
function showAerial(index) {
  aerialIndex = index;
  const scene = aerialSession.scenes[index];
  $("aerial-collection").value = String(index);
  $("empty-preview").hidden = true; $("satellite-image").hidden = true; $("aerial-view").hidden = false;
  $("preview-title").textContent = `${scene.source} · ${aerialAge(scene)}`;
  $("metadata").replaceChildren();
  for (const [label,value] of [["Capture window",captureRange(scene)],["Source resolution",resolutionText(scene.resolution_m)],["Cloud coverage","Not measured"],["Price","Free"]]) {
    const div = document.createElement("div"); div.className = "metric";
    const title = document.createElement("label"); title.textContent = label;
    const strong = document.createElement("strong"); strong.textContent = value;
    div.append(title,strong); $("metadata").append(div);
  }
  $("metadata").hidden = false;
  $("image-detail").replaceChildren(); $("image-detail").hidden = false;
  $("image-detail").append(`${scene.date_note} ${scene.attribution}. `);
  for (const tile of scene.original_downloads) {
    const link = document.createElement("a"); link.href = tile.url; link.textContent = `Original tile ${tile.name} (ZIP)`; link.rel = "noopener";
    $("image-detail").append(link);
  }
  $("aerial-metadata").hidden = true;
  if (!aerialMap) {
    aerialMap = L.map("aerial-map", {minZoom: 7, maxZoom: 22, maxBoundsViscosity: 1, scrollWheelZoom: false});
    L.control.scale({imperial: false}).addTo(aerialMap);
    aerialMap.on("moveend", updateDownloadSize);
  }
  if (aerialLayer) aerialMap.removeLayer(aerialLayer);
  if (aerialMarker) aerialMap.removeLayer(aerialMarker);
  aerialMap.setMaxBounds(aerialBounds()); aerialMap.setMaxZoom(scene.max_native_zoom); aerialMap.invalidateSize();
  aerialMap.setView([locationPoint.lat,locationPoint.lon],scene.max_native_zoom);
  aerialMarker = L.marker([locationPoint.lat,locationPoint.lon], {icon: markerIcon, interactive: false}).addTo(aerialMap);
  aerialTileErrors = 0; aerialTileCount = 0; aerialTilesLoading = true; setAerialTileStatus();
  const layer = L.tileLayer(`/api/aerial/${aerialSession.id}/${index}/tiles/{z}/{x}/{y}.png`, {
    minZoom: scene.min_zoom, maxZoom: scene.max_native_zoom, maxNativeZoom: scene.max_native_zoom,
    bounds: aerialBounds(), noWrap: true, keepBuffer: 1, attribution: scene.attribution,
  });
  aerialLayer = layer;
  layer.on("loading", () => { if (layer === aerialLayer) { aerialTilesLoading = true; setAerialTileStatus(); } });
  layer.on("load", () => { if (layer === aerialLayer) { aerialTilesLoading = false; setAerialTileStatus(); } });
  layer.on("tileload", () => { if (layer === aerialLayer) { aerialTileCount++; setAerialTileStatus(); } });
  layer.on("tileerror", () => { if (layer === aerialLayer) { aerialTileErrors++; setAerialTileStatus(); } });
  layer.addTo(aerialMap);
  updateDownloadSize(); renderAerialHistory();
  status(`${index === 0 ? "Showing the sharpest collection found in the connected catalogs." : "Viewing the selected aerial collection."} ${aerialSession.warnings.join(" ")}`, aerialSession.warnings.length ? "error" : "");
}
function renderAerialHistory() {
  $("history-list").replaceChildren();
  $("history-count").textContent = String(aerialSession.scenes.length);
  for (const [index,scene] of aerialSession.scenes.entries()) {
    const button = document.createElement("button"); button.type = "button"; button.className = `acquisition ${index === aerialIndex ? "active" : ""}`;
    button.setAttribute("aria-pressed", String(index === aerialIndex));
    const title = document.createElement("strong"); title.textContent = scene.source;
    const date = document.createElement("small"); date.textContent = captureRange(scene);
    const detail = document.createElement("span"); detail.className = "badge"; detail.textContent = resolutionText(scene.resolution_m);
    button.append(title,date,detail); button.addEventListener("click", () => showAerial(index)); $("history-list").append(button);
  }
}
async function searchAerial() {
  invalidate(); const token = generation; busy = true; updateButton(); status("Searching free aerial collections and capture dates…", "busy");
  try {
    const result = await api("/api/aerial/search", "POST", {...locationPoint, area_km: Number($("area").value)});
    if (token !== generation) return;
    aerialSession = result;
    if (!result.scenes.length) {
      status(result.warnings.length ? `Aerial search incomplete. ${result.warnings.join(" ")}` : "No aerial coverage found here in these catalogs. Try Recent satellite, which also covers locations outside the U.S.", "error");
      return;
    }
    $("aerial-collection").replaceChildren();
    result.scenes.forEach((scene,index) => {
      const option = document.createElement("option"); option.value = String(index); option.textContent = `${scene.source} · ${resolutionText(scene.resolution_m)}`; $("aerial-collection").append(option);
    });
    showAerial(0);
    status(`Showing the sharpest collection found in the connected catalogs. ${result.warnings.join(" ")}`, result.warnings.length ? "error" : "");
  } catch (error) { if (token === generation) status(error.message, "error"); }
  finally { if (token === generation) { busy = false; updateButton(); } }
}
$("aerial-collection").addEventListener("change", () => showAerial(Number($("aerial-collection").value)));
$("aerial-detail").addEventListener("click", () => aerialMap.setView([locationPoint.lat,locationPoint.lon],aerialSession.scenes[aerialIndex].max_native_zoom));
$("aerial-area").addEventListener("click", () => aerialMap.fitBounds(aerialBounds()));
$("aerial-retry").addEventListener("click", () => { aerialTileErrors = 0; aerialTileCount = 0; setAerialTileStatus(); aerialLayer.redraw(); });
$("aerial-download").addEventListener("click", async () => {
  const session = aerialSession, index = aerialIndex, token = generation;
  $("aerial-download").disabled = true; $("aerial-download-note").textContent = "Preparing your view at full tile detail…";
  try {
    const result = await api(`/api/aerial/${session.id}/${index}/download`, "POST", {bbox: downloadBounds()});
    if (token !== generation || index !== aerialIndex) return;
    const link = document.createElement("a"); link.href = result.image_url; link.download = ""; document.body.append(link); link.click(); link.remove();
    $("aerial-metadata").href = result.metadata_url; $("aerial-metadata").hidden = false;
    $("aerial-download-note").textContent = `Downloaded ${result.width} × ${result.height} px. Source dates and bounds are in the metadata.`;
  } catch (error) { if (token === generation && index === aerialIndex) $("aerial-download-note").textContent = error.message; }
  finally { if (token === generation && index === aerialIndex) $("aerial-download").disabled = false; }
});
updateMode();
