# Fresh Earth

Enter an address or latitude/longitude, or drop a map pin, to find the newest
usable **Sentinel-2 L2A** image, or inspect much finer **free aerial photography**
of that location.

## Detailed aerial imagery

The default **Detailed aerial** view searches public aerial catalogs with no API
key, account, or payment. Switch **Imagery view** to **Recent satellite** for the
existing Sentinel-2 workflow. Both views use the same selected location and area.

- **NAIP**: U.S. aerial photography from the public Microsoft Planetary Computer
  STAC catalog and Data API. Resolution and capture dates come from each item;
  this mirror can lag the newest USDA releases. All available years are searched,
  independently of the satellite look-back period. Collections are grouped by
  acquisition year, with the date range of intersecting source tiles displayed.
- **MassGIS 2025**: public Massachusetts imagery, shown only when the official
  tile index covers the selected point. The statewide collection window is
  March 18–April 23, 2025; the app does not invent an exact capture day. The
  statewide source is 15 cm, with 7.5 cm originals on Cape Cod; web tiles are
  limited to the service's published zoom levels. Original JP2 ZIP links are
  provided for index tiles covering the point.
- Results rank by source resolution, then collection date. A provider failure
  stays visible even when the other provider returns images. Coverage is limited
  to these connected catalogs, not a claim to the best or latest imagery anywhere.
- The viewer opens at detail zoom. **Whole area** shows the selected crop;
  **Property detail** returns to the pin. Collection cards and the selector expose
  older years. Missing coverage stays transparent, with no unrelated basemap
  imagery underneath. There is no AI enhancement or browser overzoom beyond the
  available detail levels. Cloud/shadow percentages are **not measured** for
  aerial images, rather than falsely reported as zero.
- **Download this view** assembles the selected viewport from the same dated
  source tiles at detail zoom without resizing. Zoom in if it exceeds 4,000 pixels
  per side or 144 tiles. The PNG is a display raster in Web Mercator, not a GeoTIFF;
  its JSON sidecar records WGS84 bounds, pixel dimensions, source resolution,
  output pixel size at the center, capture windows, attribution, and source items.
  MassGIS's published tiles are JPEG-compressed upstream; PNG export cannot
  recover detail lost by the source service. Original source downloads are separate.

Tile requests go through the app, with six concurrent upstream requests, bounded
retries, and the existing persistent cache. Search sessions expire after an hour
and are bounded to 32; exports run at most two at once. The browser supplies only
session IDs and tile coordinates, never upstream URLs. Search boundaries go to
Microsoft Planetary Computer and, for Massachusetts, MassGIS. No new secrets or
infrastructure configuration are needed.

## Satellite imagery

- Address geocoding with disambiguation, coordinates, and Leaflet map selection.
- Configurable 0.5–20 km square crops and 30/90/180 day searches.
- All catalog pages are read before acquisitions are sorted newest first.
- The newest usable crop is selected automatically, with acquisition date,
  image age, local cloud and shadow percentages, valid-data coverage, satellite
  source, native 10 m RGB resolution, and price (free).
- Previous acquisitions can be selected, checked, and viewed, including rejected
  images clearly labeled as reference imagery. Toggle the image onto the map.
- Download the displayed PNG and a JSON sidecar with bounding box, quality,
  acquisition, and source-tile metadata.
- Server-side OAuth token reuse, limited retries, bounded persistent image and
  geocoding caches, and explicit errors for quota, setup, and empty-result cases.

## Image selection

Catalog tile-cloud percentages cover a much larger area than the requested
crop. We keep potentially useful tiles and check the actual crop, newest
acquisition first, using Sentinel-2's 20 m scene classification (SCL) and data
mask. Clouds (classes 8, 9, 10) plus cloud shadows (3) must stay under the chosen
limit. At least 95% of pixels must have valid, nondefective data. Snow is reported
separately and does not automatically reject a scene. SCL class 7 (unclassified)
is not assumed cloudy. Classification is an estimate, so visual inspection
still matters.

Adjacent/reprocessed tiles within two minutes are grouped as one overpass.
Each render uses only a four-minute interval centered on that acquisition, with
the same chosen samples used for both RGB and quality. It does not combine
different days into a seemingly fresh image. RGB is contrast-stretched true
color with nominal 10 m pixels. The crop uses WGS84 geodesic bounds; geographic
resampling means the output pixel footprint varies slightly within the crop.
The downloaded PNG is a display image, not a georeferenced scientific raster;
the JSON sidecar records its bounds.

By default, each search checks at most the newest 24 acquisitions. If none
qualifies within that budget, the UI states that limit and lets you inspect
older dates. A failed newer render stops automatic selection rather than
claiming an older image is the newest usable acquisition. Searches expire
after an hour or when the server restarts; the image cache survives deployments.

Sentinel-2 is useful for landscapes, fields, coastlines, and neighborhood-level
change. A 10 m pixel does not provide commercial sub-meter building detail.

## Run locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Set CDSE_CLIENT_ID and CDSE_CLIENT_SECRET in .env.
uvicorn app.main:app --host 127.0.0.1 --port 8790 --workers 1
```

Or run `docker compose up --build -d`. Compose binds to localhost by default;
set `BIND_IP` to a LAN address when network access is intended. Keep **one
Uvicorn worker**: background searches and the shared geocoder rate limiter
live in that process.

When using a reverse proxy, set `FORWARDED_ALLOW_IPS` to the trusted proxy address.

## Copernicus credentials

1. Register for a free [Copernicus Data Space account](https://dataspace.copernicus.eu/).
2. Open the [Sentinel Hub dashboard](https://shapps.dataspace.copernicus.eu/dashboard/).
3. Under **User settings → OAuth clients**, create a client and save its ID and secret.
4. Set `CDSE_CLIENT_ID` and `CDSE_CLIENT_SECRET` in your local `.env` file.

Free accounts have processing/request quotas. This app never buys imagery or
tasks a satellite. Tokens and credentials stay on the server, are excluded
from Git and Docker contexts, and are not sent to the browser.

## Development

```bash
pip install -r requirements-dev.txt
ruff check app tests
ruff format --check app tests
pytest -q
docker build -t fresh-earth .
```

Tests cover catalog pagination/order/deduplication, acquisition-specific renders,
cloud/shadow/no-data screening, bounded selection, caching, credential failures,
geocoding, API validation, downloads, and previous-acquisition selection. Aerial
tests cover catalog pagination, spatial filtering, date windows, resolution
ranking, partial provider failures, RGB/alpha tile mosaics, pixel-preserving
exports, size bounds, cache reuse, no-key access, and session expiry.
CI runs these checks and builds the container without secrets or live API calls.

`ImageryProvider` in `app/providers/base.py` separates discovery/rendering from
the app. New providers implement `search` and `render`, returning normalized
`Scene`, `Quality`, and `RenderedImage` records. `Scene` already carries age via
acquisition time, resolution, cloud estimate, provider, price, and currency.

Aerial providers extend this contract with `tile` for progressive map rendering.
The aerial coordinator handles coverage, per-year collections, and downloads;
Sentinel cloud screening retains its own provider-specific workflow.

Next: Landsat and Sentinel-1 adapters (with modality-specific quality checks),
before/after comparison, and multi-provider ranking. Later: optional paid archive
providers and explicit purchase/tasking flows. Those integrations are not part
of this MVP.

## Data and API references

- [NAIP catalog](https://planetarycomputer.microsoft.com/dataset/naip)
- [Public Planetary Computer Data API](https://planetarycomputer.microsoft.com/docs/quickstarts/using-the-data-api/)
- [MassGIS 2025 imagery](https://www.mass.gov/info-details/massgis-data-2025-aerial-imagery)

- [Copernicus authentication](https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Authentication.html)
- [Catalog and pagination](https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Catalog.html)
- [Sentinel-2 L2A bands and SCL](https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Data/S2L2A.html)
- [Processing API](https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Process.html)
- [Nominatim usage policy](https://operations.osmfoundation.org/policies/nominatim/)

The app identifies itself to Nominatim, geocodes only on explicit submission,
caches results, and serializes requests at less than one per second. The
geocoder endpoint is configurable without a code change. Address queries go to
the configured geocoder; map tiles go to OpenStreetMap; imagery bounds go to
Copernicus. These are data requests, not publication of your app.

Contains modified Copernicus Sentinel data. Map and geocoding data
© OpenStreetMap contributors, ODbL. Leaflet 1.9.4 is vendored with its license.
