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
function updateButton() { $("search").disabled = !ready || !locationPoint || busy; }
function resetImage() {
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
  status(ready ? "Location selected. Find its freshest usable image." : "Location selected. Connect Copernicus to retrieve satellite imagery.");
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
    badge.textContent = ({unchecked: "Check this acquisition", checking: "Checking…", clear: "Usable image", rejected: "Above quality limit", error: "Retry acquisition"})[item.status];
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
  event.preventDefault(); if (!locationPoint || busy || !ready) return;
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
  ready = config.imagery_ready; $("setup").hidden = ready;
  $("connection").textContent = ready ? "Copernicus connected" : "Copernicus setup needed";
  $("connection").classList.toggle("ready", ready); updateButton();
}).catch(error => status(error.message, "error"));
