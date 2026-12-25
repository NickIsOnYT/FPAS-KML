from flask import Flask, jsonify, redirect, render_template_string, request, url_for
import requests
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
import time
import sys
import math
import gc         # Memory optimization
import os         # Local directory path mapping
import json       # Local disk alert persistence
import re         # Detect links in alert text
import html       # Escape popup link content safely
import uuid
import socket
from datetime import datetime, timezone

import translations

app = Flask(__name__)
API_BASE_URL = "https://alerts.kde.org"

# Local database cache
ALERT_CACHE = {}
cache_lock = threading.Lock()

# Delta Tracking Sets for "New Alerts" folder
NEW_ALERT_IDS = set()
PREVIOUSLY_SEEN_IDS = set()

# Configure persistent local disk cache directory in AppData/Roaming
CACHE_DIR = os.path.join(os.environ.get('APPDATA', os.path.expanduser('~')), 'FPAS_KML_Cache')
os.makedirs(CACHE_DIR, exist_ok=True)
VISIBILITY_SETTINGS_PATH = os.path.join(CACHE_DIR, 'visibility_settings.json')
CUSTOM_ALERTS_PATH = os.path.join(CACHE_DIR, 'custom_alerts.json')
settings_lock = threading.Lock()
refresh_requested = threading.Event()
fetching_paused = threading.Event()
sync_in_progress = False
sync_generation = 0
DEFAULT_REFRESH_INTERVAL_SECONDS = 60
MIN_REFRESH_INTERVAL_SECONDS = 30
MAX_REFRESH_INTERVAL_SECONDS = 86400
MAX_ALERT_RADIUS_KM = 20000
EARTH_MEAN_RADIUS_KM = 6371.0088
DESKTOP_MODE = False
DEFAULT_ALERT_AREA_SETTINGS = {
    "area_mode": "area",
    "min_lat": -90.0,
    "max_lat": 90.0,
    "min_lon": -180.0,
    "max_lon": 180.0,
    "center_lat": 0.0,
    "center_lon": 0.0,
    "radius_km": 100.0,
}
MAX_CAP_XML_UPLOAD_BYTES = 5 * 1024 * 1024
CAP_LONGITUDE_TOLERANCE = 0.02
sync_state_lock = threading.Lock()
initial_sync_complete = threading.Event()
next_sync_at = time.time() + DEFAULT_REFRESH_INTERVAL_SECONDS
FETCH_CONTROLS_HTML = """
<div class="fetch-controls" aria-label="Alert fetching controls">
    <button type="button" data-fetch-refresh>Refresh now</button>
    <button type="button" data-fetch-toggle aria-pressed="false">Pause fetching</button>
    <span class="fetch-status" data-fetch-status>Loading fetch status...</span>
</div>
"""
FETCH_CONTROLS_SCRIPT = """
<script>
(() => {
    const refreshButton = document.querySelector('[data-fetch-refresh]');
    const pauseButton = document.querySelector('[data-fetch-toggle]');
    const status = document.querySelector('[data-fetch-status]');
    let lastSyncing = false;
    let lastSyncGeneration = null;
    let requestedSyncGeneration = null;
    let requestPending = false;

    async function updateFetchStatus() {
        try {
            const response = await fetch('/sync-status', { cache: 'no-store' });
            if (!response.ok) throw new Error(`Status unavailable (${response.status})`);
            const state = await response.json();
            const paused = Boolean(state.paused);
            const syncing = Boolean(state.syncing);
            const generation = Number(state.sync_generation);
            pauseButton.textContent = paused ? 'Resume fetching' : 'Pause fetching';
            pauseButton.setAttribute('aria-pressed', String(paused));
            refreshButton.disabled = syncing || requestPending;
            status.textContent = syncing
                ? (paused ? 'Finishing current fetch...' : 'Fetching alerts...')
                : paused
                    ? 'Automatic fetching paused'
                    : `Next fetch in ${state.seconds_until_sync ?? '--'}s`;
            if (
                requestedSyncGeneration !== null &&
                generation >= requestedSyncGeneration &&
                !syncing
            ) {
                window.dispatchEvent(new CustomEvent('alerts-server-sync-complete'));
                requestedSyncGeneration = null;
            } else if (lastSyncing && !syncing) {
                window.dispatchEvent(new CustomEvent('alerts-server-sync-complete'));
            }
            lastSyncing = syncing;
            lastSyncGeneration = generation;
        } catch (error) {
            console.error('Unable to read fetch status:', error);
            status.textContent = 'Fetch status unavailable';
        }
    }

    refreshButton.addEventListener('click', async () => {
        if (lastSyncGeneration === null) await updateFetchStatus();
        const generationBeforeRequest = lastSyncGeneration;
        requestPending = true;
        refreshButton.disabled = true;
        status.textContent = 'Refresh requested...';
        try {
            const response = await fetch('/refresh', { method: 'POST' });
            if (!response.ok) throw new Error(`Refresh request failed (${response.status})`);
            if (Number.isFinite(generationBeforeRequest)) {
                requestedSyncGeneration = generationBeforeRequest + 1;
            }
        } catch (error) {
            console.error('Unable to request alert refresh:', error);
            status.textContent = 'Refresh request failed';
        } finally {
            requestPending = false;
            updateFetchStatus();
        }
    });

    pauseButton.addEventListener('click', async () => {
        pauseButton.disabled = true;
        const paused = pauseButton.getAttribute('aria-pressed') !== 'true';
        try {
            const response = await fetch('/fetch-control', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ paused })
            });
            if (!response.ok) throw new Error(`Fetch control failed (${response.status})`);
            await updateFetchStatus();
        } catch (error) {
            console.error('Unable to update fetch control:', error);
            status.textContent = 'Unable to update fetch control';
        } finally {
            pauseButton.disabled = false;
        }
    });

    updateFetchStatus();
    setInterval(updateFetchStatus, 2000);
})();
</script>
"""

def load_hidden_alert_ids():
    settings = load_visibility_settings()
    hidden_ids = settings.get("hidden_alert_ids", [])
    return {str(alert_id) for alert_id in hidden_ids}

def load_visibility_settings():
    try:
        with open(VISIBILITY_SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError, AttributeError):
        return {}

def save_hidden_alert_ids(hidden_ids):
    update_visibility_settings(hidden_alert_ids=sorted(hidden_ids))

def load_show_all_custom_alerts():
    value = load_visibility_settings().get("show_all_custom_alerts", True)
    return value if isinstance(value, bool) else True

def save_show_all_custom_alerts(show_all):
    update_visibility_settings(show_all_custom_alerts=bool(show_all))

def load_show_category_copy_buttons():
    value = load_visibility_settings().get("show_category_copy_buttons", False)
    return value if isinstance(value, bool) else False

def save_show_category_copy_buttons(show_buttons):
    update_visibility_settings(show_category_copy_buttons=bool(show_buttons))

def load_desktop_wait_for_initial_sync():
    value = load_visibility_settings().get("desktop_wait_for_initial_sync", False)
    return value if isinstance(value, bool) else False

def save_desktop_wait_for_initial_sync(wait_for_sync):
    update_visibility_settings(desktop_wait_for_initial_sync=bool(wait_for_sync))

def load_refresh_interval_seconds():
    value = load_visibility_settings().get(
        "refresh_interval_seconds",
        DEFAULT_REFRESH_INTERVAL_SECONDS,
    )
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and MIN_REFRESH_INTERVAL_SECONDS <= value <= MAX_REFRESH_INTERVAL_SECONDS
    ):
        return value
    return DEFAULT_REFRESH_INTERVAL_SECONDS

def save_refresh_interval_seconds(interval_seconds):
    update_visibility_settings(refresh_interval_seconds=interval_seconds)

def load_alert_area_settings():
    saved_settings = load_visibility_settings()
    defaults = DEFAULT_ALERT_AREA_SETTINGS

    def setting_number(key, minimum, maximum):
        value = saved_settings.get(f"alert_{key}", defaults[key])
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and minimum <= value <= maximum
        ):
            return float(value)
        return defaults[key]

    min_lat = setting_number("min_lat", -90.0, 90.0)
    max_lat = setting_number("max_lat", -90.0, 90.0)
    min_lon = setting_number("min_lon", -180.0, 180.0)
    max_lon = setting_number("max_lon", -180.0, 180.0)
    if min_lat >= max_lat or min_lon >= max_lon:
        min_lat = defaults["min_lat"]
        max_lat = defaults["max_lat"]
        min_lon = defaults["min_lon"]
        max_lon = defaults["max_lon"]

    area_mode = saved_settings.get("alert_area_mode", defaults["area_mode"])
    if area_mode not in ("area", "radius"):
        area_mode = defaults["area_mode"]

    return {
        "area_mode": area_mode,
        "min_lat": min_lat,
        "max_lat": max_lat,
        "min_lon": min_lon,
        "max_lon": max_lon,
        "center_lat": setting_number("center_lat", -90.0, 90.0),
        "center_lon": setting_number("center_lon", -180.0, 180.0),
        "radius_km": setting_number("radius_km", 1.0, MAX_ALERT_RADIUS_KM),
    }

def save_alert_area_settings(area_settings):
    update_visibility_settings(
        alert_area_mode=area_settings["area_mode"],
        alert_min_lat=area_settings["min_lat"],
        alert_max_lat=area_settings["max_lat"],
        alert_min_lon=area_settings["min_lon"],
        alert_max_lon=area_settings["max_lon"],
        alert_center_lat=area_settings["center_lat"],
        alert_center_lon=area_settings["center_lon"],
        alert_radius_km=area_settings["radius_km"],
    )

def get_alert_search_bounding_boxes(area_settings):
    if area_settings["area_mode"] == "area":
        return [{
            "min_lat": area_settings["min_lat"],
            "max_lat": area_settings["max_lat"],
            "min_lon": area_settings["min_lon"],
            "max_lon": area_settings["max_lon"],
        }]

    center_lat = area_settings["center_lat"]
    center_lon = area_settings["center_lon"]
    angular_radius = min(
        math.pi,
        area_settings["radius_km"] / EARTH_MEAN_RADIUS_KM,
    )
    center_lat_radians = math.radians(center_lat)
    latitude_delta = math.degrees(angular_radius)
    min_lat = max(-90.0, center_lat - latitude_delta)
    max_lat = min(90.0, center_lat + latitude_delta)
    includes_pole = min_lat <= -90.0 or max_lat >= 90.0

    if includes_pole or angular_radius >= math.pi:
        longitude_delta = 180.0
    else:
        longitude_ratio = min(
            1.0,
            math.sin(angular_radius) / math.cos(center_lat_radians),
        )
        longitude_delta = math.degrees(math.asin(longitude_ratio))

    if longitude_delta >= 180.0:
        longitude_segments = [(-180.0, 180.0)]
    else:
        west = center_lon - longitude_delta
        east = center_lon + longitude_delta
        if west < -180.0:
            longitude_segments = [(west + 360.0, 180.0), (-180.0, east)]
        elif east > 180.0:
            longitude_segments = [(west, 180.0), (-180.0, east - 360.0)]
        else:
            longitude_segments = [(west, east)]

    return [
        {
            "min_lat": min_lat,
            "max_lat": max_lat,
            "min_lon": min_lon,
            "max_lon": max_lon,
        }
        for min_lon, max_lon in longitude_segments
    ]

def fetch_active_alert_ids(area_settings):
    active_ids = set()
    url = f"{API_BASE_URL}/alert/area"
    for bounding_box in get_alert_search_bounding_boxes(area_settings):
        response = requests.get(url, params=bounding_box, timeout=10)
        if response.status_code != 200:
            return None, response.status_code
        response_ids = response.json()
        if not isinstance(response_ids, list):
            raise ValueError("The alert service returned an invalid alert ID list.")
        active_ids.update(str(alert_id) for alert_id in response_ids)
    return active_ids, None

def parse_setting_number(form, name, minimum, maximum):
    try:
        value = float(form.get(name, ""))
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be a number.") from error
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name} is outside its allowed range.")
    return value

def parse_alert_area_settings(form):
    area_settings = load_alert_area_settings()
    area_mode = "radius" if form.get("use_radius") == "1" else "area"
    if area_mode == "area":
        min_lat = parse_setting_number(form, "min_lat", -90.0, 90.0)
        max_lat = parse_setting_number(form, "max_lat", -90.0, 90.0)
        min_lon = parse_setting_number(form, "min_lon", -180.0, 180.0)
        max_lon = parse_setting_number(form, "max_lon", -180.0, 180.0)
        if min_lat >= max_lat or min_lon >= max_lon:
            raise ValueError("Area minimums must be less than their maximums.")
        area_settings.update({
            "area_mode": "area",
            "min_lat": min_lat,
            "max_lat": max_lat,
            "min_lon": min_lon,
            "max_lon": max_lon,
        })
    else:
        area_settings.update({
            "area_mode": "radius",
            "center_lat": parse_setting_number(
                form, "center_lat", -90.0, 90.0
            ),
            "center_lon": parse_setting_number(
                form, "center_lon", -180.0, 180.0
            ),
            "radius_km": parse_setting_number(
                form, "radius_km", 1.0, MAX_ALERT_RADIUS_KM
            ),
        })
    return area_settings

def update_visibility_settings(**updates):
    temporary_path = f"{VISIBILITY_SETTINGS_PATH}.tmp"
    with settings_lock:
        settings = load_visibility_settings()
        settings.update(updates)
        with open(temporary_path, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
        os.replace(temporary_path, VISIBILITY_SETTINGS_PATH)

def load_custom_alerts():
    try:
        with open(CUSTOM_ALERTS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []

def save_custom_alerts(alerts):
    temporary_path = f"{CUSTOM_ALERTS_PATH}.tmp"
    with settings_lock:
        with open(temporary_path, "w", encoding="utf-8") as f:
            json.dump(alerts, f, indent=2, ensure_ascii=False)
        os.replace(temporary_path, CUSTOM_ALERTS_PATH)

def parse_custom_polygon(polygon_text):
    coordinates = []
    for line_number, line in enumerate(polygon_text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 2:
            raise ValueError(f"Polygon line {line_number} must be latitude,longitude.")
        latitude, longitude = float(parts[0]), float(parts[1])
        if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            raise ValueError(f"Polygon line {line_number} has coordinates outside valid ranges.")
        coordinates.append((longitude, latitude))
    if len(coordinates) < 3:
        raise ValueError("A polygon needs at least three coordinate lines.")
    return coordinates

def build_custom_alert(form):
    title = form.get("custom_title", "").strip()
    region = form.get("custom_region", "").strip() or "Custom Region"
    if not title:
        raise ValueError("A custom alert title is required.")
    coordinates = parse_custom_polygon(form.get("custom_polygon", ""))
    start = form.get("custom_start", "").strip() or "N/A"
    end = form.get("custom_end", "").strip() or "N/A"
    urls = [line.strip() for line in form.get("custom_urls", "").splitlines() if line.strip()]
    source_url = form.get("custom_source_url", "").strip()
    geometry = {
        "type": "polygon",
        "language": "en-CA",
        "event_title": title,
        "location_name": region,
        "description": form.get("custom_description", "").strip() or "No description available.",
        "instruction": form.get("custom_instructions", "").strip(),
        "links": urls,
        "coords": coordinates
    }
    return {
        "id": f"custom-{uuid.uuid4().hex}",
        "event_type": title,
        "severity": form.get("custom_severity", "Unknown").strip() or "Unknown",
        "raw_effective": start,
        "effective": start,
        "raw_expires": end,
        "expires": end,
        "source_url": source_url,
        "custom": True,
        "enabled": True,
        "geometries": [geometry]
    }

def parse_cap_lat_lon_pair(coordinate_pair):
    parts = coordinate_pair.split(',')
    if len(parts) != 2:
        raise ValueError("The CAP alert contains invalid coordinates.")
    try:
        first, second = map(float, parts)
    except ValueError as error:
        raise ValueError("The CAP alert contains invalid coordinates.") from error

    if -90 <= first <= 90 and -180 - CAP_LONGITUDE_TOLERANCE <= second <= 180 + CAP_LONGITUDE_TOLERANCE:
        return min(180.0, max(-180.0, second)), first
    if -90 <= second <= 90 and -180 - CAP_LONGITUDE_TOLERANCE <= first <= 180 + CAP_LONGITUDE_TOLERANCE:
        return min(180.0, max(-180.0, first)), second
    raise ValueError("The CAP alert contains coordinates outside valid ranges.")

def parse_cap_alert_xml(xml_content):
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as error:
        raise ValueError("The uploaded file is not valid XML.") from error

    if root.tag.rsplit("}", 1)[-1] != "alert":
        raise ValueError("The uploaded XML must be a CAP alert.")

    identifier = (root.findtext('{*}identifier') or "").strip()
    if not identifier:
        raise ValueError("The CAP alert is missing its identifier.")

    info_main = root.find('.//{*}info')
    if info_main is None:
        raise ValueError("The CAP alert does not contain any info.")

    event = (info_main.findtext('{*}event') or "Alert").strip()
    severity = (info_main.findtext('{*}severity') or "Unknown").strip()
    raw_effective = (
        info_main.findtext('{*}effective')
        or root.findtext('{*}sent')
        or ""
    ).strip()
    raw_expires = (info_main.findtext('{*}expires') or "").strip()
    effective_time = format_cap_timestamp(raw_effective)
    expires_time = format_cap_timestamp(raw_expires)

    geometries = []
    for info_block in root.findall('.//{*}info'):
        lang = info_block.findtext('{*}language', 'en-CA')
        local_event = info_block.findtext('{*}event', event)
        base_description = (info_block.findtext('{*}description') or "No description.").strip()
        local_instruction = (info_block.findtext('{*}instruction') or "").strip()

        info_links = []
        for link_field in ['web', 'contact']:
            link_value = (info_block.findtext(f'{{*}}{link_field}') or '').strip()
            for display_text, full_url in extract_links_from_text(link_value):
                if full_url not in {url for _, url in info_links}:
                    info_links.append((display_text, full_url))

        for resource in info_block.findall('{*}resource'):
            uri_value = (resource.findtext('{*}uri') or '').strip()
            for display_text, full_url in extract_links_from_text(uri_value):
                if full_url not in {url for _, url in info_links}:
                    info_links.append((display_text, full_url))

        cmam_long, cmam_short = None, None
        for param in info_block.findall('{*}parameter'):
            value_name = (param.findtext('{*}valueName') or '').strip()
            value = (param.findtext('{*}value') or '').strip()
            if value_name == 'CMAMlongtext':
                cmam_long = value
            elif value_name == 'CMAMtext':
                cmam_short = value
        local_description = cmam_long or cmam_short or base_description

        for area in info_block.findall('{*}area'):
            area_desc = area.findtext('{*}areaDesc', 'Unknown Location')

            for polygon_node in area.findall('{*}polygon'):
                if not polygon_node.text:
                    continue
                polygon_coords = []
                for pair in polygon_node.text.split():
                    try:
                        polygon_coords.append(parse_cap_lat_lon_pair(pair))
                    except ValueError as error:
                        raise ValueError(
                            f"The CAP alert contains invalid polygon coordinates: {pair}."
                        ) from error
                if len(polygon_coords) < 3:
                    raise ValueError("A CAP polygon needs at least three coordinate pairs.")
                geometries.append({
                    "type": "polygon",
                    "language": lang,
                    "event_title": local_event,
                    "location_name": area_desc,
                    "description": local_description,
                    "instruction": local_instruction,
                    "links": info_links,
                    "coords": polygon_coords
                })

            for circle_node in area.findall('{*}circle'):
                if not circle_node.text:
                    continue
                parts = circle_node.text.strip().split()
                if len(parts) < 2:
                    raise ValueError("The CAP alert contains an invalid circle.")
                try:
                    longitude, latitude = parse_cap_lat_lon_pair(parts[0])
                    radius_meters = float(parts[1])
                except ValueError as error:
                    raise ValueError("The CAP alert contains an invalid circle.") from error
                if radius_meters < 0:
                    raise ValueError("The CAP alert contains a circle outside valid ranges.")
                geometries.append({
                    "type": "circle",
                    "language": lang,
                    "event_title": local_event,
                    "location_name": area_desc,
                    "description": local_description,
                    "instruction": local_instruction,
                    "links": info_links,
                    "coords": [(longitude, latitude)],
                    "radius_meters": radius_meters
                })

    if not geometries:
        raise ValueError("The CAP alert does not contain any mappable polygons or circles.")

    return {
        "id": identifier,
        "event_type": event,
        "severity": severity,
        "raw_effective": raw_effective or "0000-00-00",
        "effective": effective_time,
        "raw_expires": raw_expires,
        "expires": expires_time,
        "geometries": geometries
    }

def build_uploaded_cap_alert(xml_content):
    alert = parse_cap_alert_xml(xml_content)
    cap_identifier = alert["id"]
    alert.update({
        "id": f"custom-{uuid.uuid4().hex}",
        "source_url": f"{API_BASE_URL}/alert/{cap_identifier}",
        "custom": True,
        "enabled": True,
    })
    return alert

def get_alert_display_name(alert):
    event_name = str(alert.get("event_type", "Alert")).strip() or "Alert"
    locations = sorted({
        str(geometry.get("location_name", "Unknown Location")).strip()
        for geometry in alert.get("geometries", [])
        if geometry.get("location_name")
    })
    if locations:
        return f"{event_name} - {', '.join(locations)}"
    return event_name

def get_alert_start_time(alert):
    value = str(alert.get("raw_effective") or alert.get("effective") or "")
    try:
        parsed_time = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed_time.tzinfo is None:
            return parsed_time.replace(tzinfo=timezone.utc)
        return parsed_time.astimezone(timezone.utc)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)

def custom_alert_is_within_time_window(alert, now):
    def parse_time(value):
        if not value or str(value).strip().upper() == "N/A":
            return None
        try:
            parsed_time = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed_time.tzinfo is None:
            return parsed_time.replace(tzinfo=timezone.utc)
        return parsed_time.astimezone(timezone.utc)

    start = parse_time(alert.get("raw_effective") or alert.get("effective"))
    end = parse_time(alert.get("raw_expires") or alert.get("expires"))
    return (start is None or now >= start) and (end is None or now <= end)

def get_visible_custom_alerts(now=None):
    custom_alerts = [
        alert for alert in load_custom_alerts()
        if alert.get("enabled", True)
    ]
    if load_show_all_custom_alerts():
        return custom_alerts

    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    else:
        current_time = current_time.astimezone(timezone.utc)
    return [
        alert for alert in custom_alerts
        if custom_alert_is_within_time_window(alert, current_time)
    ]

def get_unique_alert_links(alert):
    links = []
    seen_urls = set()
    for geometry in alert.get("geometries", []):
        for link in geometry.get("links", []):
            if isinstance(link, (tuple, list)) and len(link) >= 2:
                url = str(link[1]).strip()
            else:
                url = str(link).strip()
            if url and url not in seen_urls:
                seen_urls.add(url)
                links.append(url)
    return links

def get_web_alerts():
    hidden_ids = load_hidden_alert_ids()
    with cache_lock:
        alerts = [
            alert for alert_id, alert in ALERT_CACHE.items()
            if str(alert_id) not in hidden_ids
        ]
    alerts.extend(get_visible_custom_alerts())

    web_alerts = []
    with cache_lock:
        current_new_ids = set(NEW_ALERT_IDS)
    for alert in alerts:
        polygon_color, pin_color = get_alert_color_palette(alert.get("severity", "Unknown"))
        geometries = []
        all_coordinates = []
        for geometry in alert.get("geometries", []):
            coordinates = geometry.get("coords", [])
            all_coordinates.extend(coordinates)
            geometries.append({
                "type": geometry.get("type"),
                "coords": coordinates,
                "radius_meters": geometry.get("radius_meters", 0),
                "event_title": geometry.get("event_title", alert.get("event_type", "Alert")),
                "location_name": geometry.get("location_name", "Unknown Location")
            })

        center_lon, center_lat = calculate_coordinate_centroid(all_coordinates)
        is_new = str(alert.get("id", "")) in current_new_ids
        if is_new:
            categories = ["New Alerts"]
        else:
            categories = list(dict.fromkeys(
                get_alert_category(geometry["event_title"], alert.get("event_type", "Alert"))
                for geometry in geometries
            ))
            if not categories:
                categories = [get_alert_category(alert.get("event_type", "Alert"), alert.get("event_type", "Alert"))]

        web_alerts.append({
            "id": str(alert.get("id", "")),
            "event_type": alert.get("event_type", "Alert"),
            "severity": alert.get("severity", "Unknown"),
            "effective": alert.get("effective", "N/A"),
            "expires": alert.get("expires", "N/A"),
            "description": next((
                geometry.get("description", "") for geometry in alert.get("geometries", [])
                if geometry.get("description")
            ), "No description available."),
            "instruction": next((
                geometry.get("instruction", "") for geometry in alert.get("geometries", [])
                if geometry.get("instruction")
            ), ""),
            "source_url": alert.get("source_url") or f"{API_BASE_URL}/alert/{alert.get('id', '')}",
            "is_new": is_new,
            "categories": categories,
            "links": [
                link for link in get_unique_alert_links(alert)
                if link != (alert.get("source_url") or f"{API_BASE_URL}/alert/{alert.get('id', '')}")
            ],
            "center": [center_lat, center_lon],
            "polygon_color": polygon_color,
            "pin_color": pin_color,
            "geometries": geometries
        })

    return sorted(
        web_alerts,
        key=lambda alert: (alert.get("is_new", False), get_alert_start_time(alert)),
        reverse=True
    )

def load_local_disk_cache():
    """Scans files to determine the total count and renders an active progress counter in console."""
    global ALERT_CACHE, PREVIOUSLY_SEEN_IDS
    print(f"[Initialization] Scanning local disk cache: {CACHE_DIR}", flush=True)
    try:
        json_files = [f for f in os.listdir(CACHE_DIR) if f.endswith(".json")]
        total_files = len(json_files)
        print(f"[Initialization] Found {total_files} cached alerts on disk to load.", flush=True)
        
        if total_files > 0:
            loaded_count = 0
            for filename in json_files:
                file_path = os.path.join(CACHE_DIR, filename)
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if data and "id" in data:
                            ALERT_CACHE[data["id"]] = data
                            # Baseline disk alerts as already seen so they aren't tagged as 'New' on boot
                            PREVIOUSLY_SEEN_IDS.add(data["id"])
                except Exception as file_err:
                    print(f"\n[Initialization] Failed to load cache file {filename}: {file_err}", flush=True)
                
                loaded_count += 1
                if loaded_count % 50 == 0 or loaded_count == total_files:
                    percent = (loaded_count / total_files) * 100
                    sys.stdout.write(f"\r[Initialization] Progress: {percent:.1f}% ({loaded_count}/{total_files} completed)")
                    sys.stdout.flush()
            print("", flush=True) 
            
        print(f"[Initialization] Loaded {len(ALERT_CACHE)} alerts from disk into memory successfully.", flush=True)
    except Exception as dir_err:
        print(f"[Initialization] Error accessing cache directory: {dir_err}", flush=True)

def get_alert_color_palette(severity):
    sev_clean = str(severity).strip().lower()

    if 'extreme' in sev_clean:
        return "#800080", "#ff00ff"
    elif 'severe' in sev_clean:
        return "#ff0000", "#ff8080"
    elif 'moderate' in sev_clean:
        return "#ffa500", "#ffd700"
    elif 'minor' in sev_clean:
        return "#00aeef", "#00d8e6"
    return "#aaaaaa", "#ffffff"

def get_alert_category(event_title, fallback_event):
    lookup_event = str(event_title).strip().lower()
    if lookup_event in translations.CATEGORY_MAPPING:
        return translations.CATEGORY_MAPPING[lookup_event]
    fallback = str(fallback_event).strip().lower()
    if fallback in translations.CATEGORY_MAPPING:
        return translations.CATEGORY_MAPPING[fallback]
    return "Uncategorized Alerts"

def calculate_coordinate_centroid(coordinates):
    if not coordinates:
        return (0.0, 0.0)

    longitude_sin = sum(math.sin(math.radians(coord[0])) for coord in coordinates)
    longitude_cos = sum(math.cos(math.radians(coord[0])) for coord in coordinates)
    if math.isclose(longitude_sin, 0.0, abs_tol=1e-12) and math.isclose(longitude_cos, 0.0, abs_tol=1e-12):
        longitude = sum(coord[0] for coord in coordinates) / len(coordinates)
    else:
        longitude = math.degrees(math.atan2(longitude_sin, longitude_cos))
    latitude = sum(coord[1] for coord in coordinates) / len(coordinates)
    return (longitude, latitude)

def format_cap_timestamp(ts_str):
    if not ts_str:
        return "N/A"
    try:
        parts = ts_str.replace('T', ' ').split(':')
        if len(parts) >= 2:
            return f"{parts[0]}:{parts[1]}"
    except Exception:
        pass
    return ts_str

def extract_links_from_text(text):
    if not text:
        return []

    links = []
    seen = set()
    for match in re.finditer(r'(?i)\b(?:https?://|www\.)[^\s<>"\']+', text):
        raw_link = match.group(0).rstrip(".,;:!?)]")
        if raw_link.endswith(")") and raw_link.count("(") < raw_link.count(")"):
            raw_link = raw_link[:-1]

        full_url = raw_link if "://" in raw_link else f"https://{raw_link}"
        if full_url not in seen:
            seen.add(full_url)
            links.append((raw_link, full_url))

    return links

def build_sources_html(title, cap_url, body_text, extra_links=None):
    items = [
        f'<div><b>{html.escape(title)}:</b> <a href="{html.escape(cap_url, quote=True)}" target="_blank">View CAP JSON</a></div>'
    ]

    seen_urls = {cap_url} if cap_url else set()
    for source in extra_links or []:
        if isinstance(source, (tuple, list)) and len(source) >= 2:
            display_text, full_url = source[0], source[1]
        else:
            display_text, full_url = source, source

        if full_url and isinstance(full_url, str) and full_url not in seen_urls:
            seen_urls.add(full_url)
            items.append(
                f'<div><a href="{html.escape(full_url, quote=True)}" target="_blank">{html.escape(str(display_text))}</a></div>'
            )

    for display_text, full_url in extract_links_from_text(body_text):
        if full_url not in seen_urls:
            seen_urls.add(full_url)
            items.append(
                f'<div><a href="{html.escape(full_url, quote=True)}" target="_blank">{html.escape(display_text)}</a></div>'
            )

    return f'<div style="padding-bottom: 40px;">{"".join(items)}</div>'

def fetch_single_alert(alert_id):
    try:
        r = requests.get(f"{API_BASE_URL}/alert/{alert_id}", timeout=5)
        if r.status_code != 200:
            return alert_id, None

        alert = parse_cap_alert_xml(r.content)
        alert["id"] = alert_id
        return alert_id, alert
    except (requests.RequestException, ValueError) as error:
        print(f"[Alert Fetch] Failed to parse alert {alert_id}: {error}", flush=True)
        return alert_id, None

def background_alert_harvester():
    global ALERT_CACHE, NEW_ALERT_IDS, PREVIOUSLY_SEEN_IDS, next_sync_at, sync_in_progress, sync_generation
    first_sync_pending = True
    print("[Background Thread] Started alert harvester worker.", flush=True)
    while True:
        if fetching_paused.is_set():
            with sync_state_lock:
                next_sync_at = None
            refresh_requested.wait()
        refresh_requested.clear()

        with sync_state_lock:
            next_sync_at = None
            sync_in_progress = True
        try:
            print("\n[Background Thread] Syncing with global server...", flush=True)
            active_ids, api_status = fetch_active_alert_ids(load_alert_area_settings())
            
            if active_ids is not None:
                print(f"[Background Thread] Server has {len(active_ids)} active alerts.", flush=True)
                
                with cache_lock:
                    PREVIOUSLY_SEEN_IDS.update(NEW_ALERT_IDS)
                    NEW_ALERT_IDS.clear()

                    cached_ids = list(ALERT_CACHE.keys())
                    for cid in cached_ids:
                        if cid not in active_ids:
                            del ALERT_CACHE[cid]
                            PREVIOUSLY_SEEN_IDS.discard(cid)
                            disk_path = os.path.join(CACHE_DIR, f"{cid}.json")
                            if os.path.exists(disk_path):
                                try: os.remove(disk_path)
                                except Exception: pass
                
                new_ids = [aid for aid in active_ids if aid not in ALERT_CACHE]
                total_new = len(new_ids)
                print(f"[Background Thread] Found {total_new} brand new alerts to parse.", flush=True)
                
                if total_new > 0:
                    processed_count = 0
                    with ThreadPoolExecutor(max_workers=25) as executor:
                        futures = {executor.submit(fetch_single_alert, aid): aid for aid in new_ids}
                        for future in as_completed(futures):
                            aid, data = future.result()
                            processed_count += 1
                            if data:
                                disk_path = os.path.join(CACHE_DIR, f"{aid}.json")
                                try:
                                    with open(disk_path, "w", encoding="utf-8") as f:
                                        json.dump(data, f, ensure_ascii=False)
                                except Exception: pass
                                
                                with cache_lock:
                                    ALERT_CACHE[aid] = data
                                    if aid not in PREVIOUSLY_SEEN_IDS:
                                        NEW_ALERT_IDS.add(aid)
                            
                            if processed_count % 10 == 0 or processed_count == total_new:
                                percent = (processed_count / total_new) * 100
                                sys.stdout.write(f"\r[Background Thread] Progress: {percent:.1f}% ({processed_count}/{total_new} completed)")
                                sys.stdout.flush()
                    print("", flush=True)
                                
                print(f"[Background Thread] Sync complete. Local database holds {len(ALERT_CACHE)} valid mapped alerts.", flush=True)
                gc.collect()
            else:
                print(f"[Background Thread] API error ({api_status}), retrying later.", flush=True)
        except Exception as e:
            print(f"[Background Thread] Error during harvesting: {e}", flush=True)
            
        refresh_interval_seconds = load_refresh_interval_seconds()
        with sync_state_lock:
            sync_in_progress = False
            sync_generation += 1
            next_sync_at = None if fetching_paused.is_set() else time.time() + refresh_interval_seconds
        if first_sync_pending:
            initial_sync_complete.set()
            first_sync_pending = False
        refresh_requested.wait(
            None if fetching_paused.is_set() else refresh_interval_seconds
        )

def start_background_services():
    initial_sync_complete.clear()
    load_local_disk_cache()
    worker = threading.Thread(target=background_alert_harvester, daemon=True)
    worker.start()
    return worker

@app.route('/')
def serve_home():
    return render_template_string("""
<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>FPAS Alerts</title>
    <style>
        :root { --ink: #eef4f5; --muted: #91a4a8; --panel: #111b1d; --panel-2: #172427; --line: #2a3b3f; --accent: #43d6bd; }
        * { box-sizing: border-box; }
        html, body { margin: 0; min-height: 100%; }
        body { background: #0c1315; color: var(--ink); font-family: "Trebuchet MS", "Segoe UI", sans-serif; padding: 2.5rem 1rem; }
        main { margin: 0 auto; max-width: 760px; }
        .eyebrow { color: var(--accent); font-size: 11px; font-weight: 700; letter-spacing: .16em; text-transform: uppercase; }
        h1 { font-size: clamp(2rem, 6vw, 3.6rem); margin: .35rem 0 .5rem; }
        .intro { color: var(--muted); font-size: 1rem; margin: 0 0 2rem; }
        .links { display: grid; gap: 10px; grid-template-columns: repeat(2, minmax(0, 1fr)); }
        a { background: var(--panel); border: 1px solid var(--line); border-left: 4px solid var(--accent); color: var(--ink); display: block; padding: 1.1rem 1.2rem; text-decoration: none; }
        a:hover, a:focus { background: var(--panel-2); border-color: var(--accent); outline: none; }
        .name { display: block; font-size: 1.1rem; font-weight: 700; margin-bottom: .25rem; }
        .detail { color: var(--muted); font-size: .85rem; }
        .fetch-controls { align-items: center; background: var(--panel); border: 1px solid var(--line); display: flex; flex-wrap: wrap; gap: 9px; margin: 1.25rem 0; max-width: 100%; padding: 8px; }
        .fetch-controls button { background: var(--panel-2); border: 1px solid var(--line); border-radius: 3px; color: var(--ink); cursor: pointer; flex: 0 1 150px; font: inherit; font-weight: 700; min-height: 36px; padding: 7px 10px; }
        .fetch-controls button:hover { border-color: var(--accent); color: var(--accent); }
        .fetch-controls button:focus { border-color: var(--accent); outline: 2px solid #43d6bd33; }
        .fetch-controls button:disabled { cursor: wait; opacity: .65; }
        .fetch-status { color: var(--muted); font-size: 14px; }
        footer { color: var(--muted); font-size: .8rem; margin-top: 2rem; }
        @media (max-width: 560px) { body { padding: 1.25rem .75rem; } h1 { font-size: 2.25rem; } .intro { font-size: .9rem; margin-bottom: 1.25rem; } .links { grid-template-columns: 1fr; } a { padding: .95rem 1rem; } .name { font-size: 1rem; } .detail { font-size: .8rem; } .fetch-controls { margin: 1rem 0; } .fetch-controls button { flex-basis: 130px; } .fetch-status { font-size: 13px; } }
    </style>
</head>
<body>
    <main>
        <div class="eyebrow">FOSSWARN / FPAS</div>
        <h1>FPAS Alerts</h1>
        <p class="intro">Live alerts hosted by this server.</p>
        {{ fetch_controls_html|safe }}
        <nav class="links" aria-label="Hosted pages and feeds">
            <a href="{{ url_for('serve_map') }}"><span class="name">Live alert map</span><span class="detail">OpenStreetMap view with filters and alert details</span></a>
            <a href="{{ url_for('serve_categories') }}"><span class="name">Alert categories</span><span class="detail">Browse current alerts using their event categories</span></a>
            <a href="{{ url_for('visibility_settings') }}"><span class="name">Alert settings</span><span class="detail">Choose visible alerts and manage custom alerts</span></a>
            {% if not desktop_mode %}
            <a href="{{ url_for('serve_alerts_json') }}"><span class="name">JSON feed</span><span class="detail">Machine-readable alert data for integrations</span></a>
            {% endif %}
        </nav>
        <footer>Map and feeds use the locally harvested FPAS alert cache.</footer>
    </main>
    {{ fetch_controls_script|safe }}
</body>
</html>
""",
        desktop_mode=DESKTOP_MODE,
        fetch_controls_html=FETCH_CONTROLS_HTML,
        fetch_controls_script=FETCH_CONTROLS_SCRIPT,
    )

@app.route('/categories')
def serve_categories():
    alerts_by_category = {}
    alerts_by_category["New Alerts"] = []
    alerts_by_category["Uncategorized Alerts"] = []
    for alert in get_web_alerts():
        for category in alert["categories"]:
            alerts_by_category.setdefault(category, []).append(alert)

    categories = [
        {"name": name, "alerts": alerts_by_category[name]}
        for name in sorted(alerts_by_category)
    ]
    return render_template_string("""
<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Alert Categories</title>
    <style>
        :root { --ink: #eef4f5; --muted: #91a4a8; --panel: #111b1d; --panel-2: #172427; --line: #2a3b3f; --accent: #43d6bd; }
        * { box-sizing: border-box; }
        body { background: #0c1315; color: var(--ink); font-family: "Trebuchet MS", "Segoe UI", sans-serif; margin: 0; padding: 2rem 1rem; user-select: text; -webkit-user-select: text; }
        main { margin: 0 auto; max-width: 900px; }
        a { color: var(--accent); text-decoration: none; }
        a:hover { text-decoration: underline; }
        .category { background: var(--panel); border: 1px solid var(--line); margin: 1rem 0; padding: 0 1.25rem; }
        .category, .category * { user-select: text; -webkit-user-select: text; }
        .category summary { align-items: center; cursor: pointer; display: flex; gap: .65rem; list-style: none; padding: 1rem 0; }
        .category summary::-webkit-details-marker { display: none; }
        .category summary::before { border-bottom: 2px solid var(--accent); border-right: 2px solid var(--accent); content: ""; height: 7px; transform: rotate(-45deg); transition: transform .15s ease; width: 7px; }
        .category[open] summary::before { transform: rotate(45deg); }
        .category-heading { align-items: baseline; display: flex; flex: 1; flex-wrap: wrap; gap: .75rem; justify-content: space-between; }
        h1 { margin-bottom: .4rem; }
        h2 { font-size: 1.15rem; margin: 0; }
        .muted, .meta { color: var(--muted); }
        .alert { border-top: 1px solid var(--line); margin-top: .8rem; padding-top: .8rem; }
        .alert-title { font-weight: 700; }
        .copy-alert { background: var(--panel-2); border: 1px solid var(--line); border-radius: 3px; color: var(--ink); cursor: pointer; font: inherit; margin-top: .5rem; padding: .35rem .6rem; }
        .copy-alert:hover, .copy-alert:focus { border-color: var(--accent); color: var(--accent); }
        .empty { color: var(--muted); padding: 1rem 0; }
        .fetch-controls { align-items: center; background: var(--panel); border: 1px solid var(--line); display: flex; flex-wrap: wrap; gap: 8px; margin: 1rem 0; padding: 8px; }
        .fetch-controls button { background: var(--panel-2); border: 1px solid var(--line); border-radius: 3px; color: var(--ink); cursor: pointer; font: inherit; font-weight: 700; min-height: 36px; padding: 7px 10px; }
        .fetch-controls button:hover { border-color: var(--accent); color: var(--accent); }
        .fetch-controls button:focus { border-color: var(--accent); outline: 2px solid #43d6bd33; }
        .fetch-status { color: var(--muted); font-size: 14px; }
    </style>
</head>
<body>
    <main>
        <a href="{{ url_for('serve_home') }}">&larr; Home</a>
        <h1>Alerts by category</h1>
        <p class="muted">Alerts are grouped by their event categories.</p>
        {{ fetch_controls_html|safe }}
        {% for category in categories %}
        <details class="category" open>
            <summary>
                <h2>{{ category.name }} <span class="muted">({{ category.alerts|length }})</span></h2>
            </summary>
            <p><a href="{{ url_for('serve_map', category=category.name) }}">Show on map</a></p>
            {% if not category.alerts %}<p class="empty">No alerts in this category.</p>{% endif %}
            {% for alert in category.alerts %}
            <article class="alert">
                <div class="alert-title">{{ alert.event_type }}</div>
                <div class="meta">{{ alert.severity }} · {{ alert.geometries|map(attribute='location_name')|unique|join(', ') }}</div>
                {% if show_category_copy_buttons %}
                <button class="copy-alert" type="button" data-copy-alert>Copy alert text</button>
                {% endif %}
            </article>
            {% endfor %}
        </details>
        {% else %}
        <p class="empty">No visible alerts are available yet.</p>
        {% endfor %}
    </main>
{% if show_category_copy_buttons %}
<script>
async function copyTextToClipboard(text) {
    try {
        if (navigator.clipboard?.writeText) {
            await navigator.clipboard.writeText(text);
            return;
        }
    } catch (error) {
        console.warn('Clipboard API unavailable; trying the compatibility copy method:', error);
    }

    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.setAttribute('readonly', '');
    textarea.style.position = 'fixed';
    textarea.style.opacity = '0';
    document.body.appendChild(textarea);
    textarea.select();
    const copied = document.execCommand('copy');
    textarea.remove();
    if (!copied) throw new Error('The system clipboard rejected the copy request.');
}

document.querySelectorAll('[data-copy-alert]').forEach(button => {
    button.addEventListener('click', async () => {
        const alert = button.closest('.alert');
        const text = [...alert.querySelectorAll('.alert-title, .meta')]
            .map(element => element.textContent.trim())
            .filter(Boolean)
            .join('\\n');
        try {
            await copyTextToClipboard(text);
            button.textContent = 'Copied';
            setTimeout(() => { button.textContent = 'Copy alert text'; }, 1500);
        } catch (error) {
            console.error('Unable to copy alert text:', error);
            button.textContent = 'Copy failed';
        }
    });
});
</script>
{% endif %}
{{ fetch_controls_script|safe }}
</body>
</html>
""", categories=categories, show_category_copy_buttons=load_show_category_copy_buttons(), fetch_controls_html=FETCH_CONTROLS_HTML, fetch_controls_script=FETCH_CONTROLS_SCRIPT)

@app.route('/refresh', methods=['POST'])
def request_server_refresh():
    global next_sync_at
    with sync_state_lock:
        if sync_in_progress:
            return jsonify({"status": "sync_in_progress", "sync_generation": sync_generation})
        next_sync_at = None
        refresh_requested.set()
    return jsonify({"status": "refresh_requested", "sync_generation": sync_generation})

def queue_alert_refresh():
    global next_sync_at
    with sync_state_lock:
        if not sync_in_progress:
            next_sync_at = None
        refresh_requested.set()

@app.route('/fetch-control', methods=['POST'])
def set_fetch_paused():
    global next_sync_at
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("paused"), bool):
        return jsonify({"error": "A boolean 'paused' value is required."}), 400

    paused = payload["paused"]
    if paused:
        fetching_paused.set()
    else:
        fetching_paused.clear()
        refresh_requested.set()

    with sync_state_lock:
        if not sync_in_progress:
            next_sync_at = None
    return jsonify({"status": "paused" if paused else "resumed", "paused": paused})

@app.route('/alerts.json')
def serve_alerts_json():
    with sync_state_lock:
        server_next_sync_at = next_sync_at
    return jsonify({
        "alerts": get_web_alerts(),
        "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "next_sync_at": server_next_sync_at
    })

@app.route('/sync-status')
def serve_sync_status():
    with sync_state_lock:
        server_next_sync_at = next_sync_at
        server_syncing = sync_in_progress
        server_sync_generation = sync_generation
    seconds_until_sync = None
    if server_next_sync_at is not None:
        seconds_until_sync = max(0, math.ceil(server_next_sync_at - time.time()))
    return jsonify({
        "next_sync_at": server_next_sync_at,
        "seconds_until_sync": seconds_until_sync,
        "paused": fetching_paused.is_set(),
        "syncing": server_syncing,
        "sync_generation": server_sync_generation
    })

@app.route('/map')
def serve_map():
    return render_template_string("""
<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>FPAS Live Alert Map</title>
    <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
    <style>
        :root { --ink: #eef4f5; --muted: #91a4a8; --panel: #111b1d; --panel-2: #172427; --line: #2a3b3f; --accent: #43d6bd; }
        * { box-sizing: border-box; }
        html, body { height: 100%; margin: 0; background: #0c1315; color: var(--ink); font-family: "Trebuchet MS", "Segoe UI", sans-serif; }
        .app { display: grid; grid-template-columns: minmax(270px, 330px) 1fr; height: 100%; min-height: 0; }
        aside { background: var(--panel); border-right: 1px solid var(--line); display: flex; flex-direction: column; min-height: 0; min-width: 0; overflow: hidden; z-index: 500; }
        header { padding: 14px 16px 10px; border-bottom: 1px solid var(--line); }
        .home-link { color: var(--accent); display: inline-block; font-size: 11px; font-weight: 700; margin-bottom: 7px; text-decoration: none; }
        .home-link:hover { text-decoration: underline; }
        h1 { font-size: 22px; letter-spacing: .01em; margin: 3px 0 0; }
        .filters-toggle { align-items: center; display: flex; justify-content: space-between; margin: 9px 12px 0; min-height: 34px; text-align: left; }
        .filters-toggle::after { content: "+"; font-size: 17px; }
        .filters-toggle[aria-expanded="true"]::after { content: "-"; }
        .toolbar { display: grid; gap: 7px; padding: 9px 14px 11px; }
        .toolbar[hidden] { display: none; }
        input, select, button { background: var(--panel-2); border: 1px solid var(--line); border-radius: 3px; color: var(--ink); font: inherit; min-height: 34px; padding: 6px 9px; }
        input:focus, select:focus, button:focus { border-color: var(--accent); outline: 2px solid #43d6bd33; }
        .toolbar-row { display: grid; grid-template-columns: 1fr; gap: 7px; }
        button { cursor: pointer; font-weight: 700; }
        button:hover { border-color: var(--accent); color: var(--accent); }
        .fetch-toolbar { padding: 0 14px 8px; }
        .fetch-controls { display: grid; gap: 8px; grid-template-columns: 1fr 1fr; }
        .fetch-controls button { min-width: 0; }
        .fetch-controls button:disabled { cursor: wait; opacity: .65; }
        .fetch-status { color: var(--muted); font-size: 11px; grid-column: 1 / -1; }
        .stats { display: flex; justify-content: space-between; color: var(--muted); font-size: 12px; padding: 8px 14px 4px; }
        #alert-list { flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 5px 10px 20px; scrollbar-color: var(--accent) var(--panel-2); scrollbar-width: thin; }
        #alert-list::-webkit-scrollbar, .leaflet-popup-content::-webkit-scrollbar { width: 8px; }
        #alert-list::-webkit-scrollbar-track, .leaflet-popup-content::-webkit-scrollbar-track { background: var(--panel-2); border-radius: 4px; }
        #alert-list::-webkit-scrollbar-thumb, .leaflet-popup-content::-webkit-scrollbar-thumb { background: #347f76; border: 2px solid var(--panel-2); border-radius: 4px; }
        #alert-list::-webkit-scrollbar-thumb:hover, .leaflet-popup-content::-webkit-scrollbar-thumb:hover { background: var(--accent); }
        .alert-row { border-left: 4px solid var(--severity); border-bottom: 1px solid var(--line); cursor: pointer; padding: 10px 9px 9px; transition: background .15s ease; }
        .alert-row:hover, .alert-row.active { background: #1b2a2d; }
        .alert-title { font-size: 14px; font-weight: 700; line-height: 1.3; }
        .new-label { background: var(--accent); color: #0c1315; display: inline-block; font-size: 9px; font-weight: 800; letter-spacing: .1em; margin-left: 7px; padding: 2px 5px; vertical-align: 2px; }
        .alert-meta { color: var(--muted); font-size: 11px; margin-top: 5px; }
        .severity { color: var(--severity); font-size: 10px; font-weight: 700; letter-spacing: .12em; margin-top: 8px; text-transform: uppercase; }
        .empty { color: var(--muted); font-size: 13px; padding: 18px 8px; }
        .map-wrap { position: relative; min-width: 0; }
        #map { height: 100%; width: 100%; background: #a9c4c8; }
        .map-status { background: #101a1ddd; border: 1px solid var(--line); bottom: 16px; color: var(--muted); font-size: 11px; padding: 7px 10px; position: absolute; right: 16px; z-index: 400; }
        .leaflet-popup-content-wrapper, .leaflet-popup-tip { background: #172427; color: var(--ink); }
        .leaflet-popup-content-wrapper { max-height: min(360px, calc(100vh - 32px)); overflow: hidden; }
        .leaflet-popup-content { font-family: "Trebuchet MS", "Segoe UI", sans-serif; font-size: 13px; line-height: 1.45; margin: 14px 16px; max-height: min(332px, calc(100vh - 60px)); max-width: 320px; overflow-y: auto; padding-right: 7px; scrollbar-color: var(--accent) var(--panel-2); scrollbar-width: thin; }
        .popup-title { border-left: 4px solid var(--popup-color); font-size: 17px; font-weight: 700; padding-left: 8px; }
        .popup-alert { border-top: 1px solid var(--line); margin-top: 12px; padding-top: 12px; }
        .popup-alert-heading { border-left: 4px solid var(--popup-color); font-size: 15px; font-weight: 700; padding-left: 8px; }
        .popup-meta { color: var(--muted); font-size: 11px; margin: 8px 0; }
        .popup-section { border-top: 1px solid var(--line); margin-top: 9px; padding-top: 9px; }
        .popup-label { color: var(--accent); font-size: 10px; font-weight: 700; letter-spacing: .12em; margin-bottom: 4px; text-transform: uppercase; }
        .popup-source { border-top: 1px solid var(--line); margin-top: 11px; padding-top: 10px; }
        .popup-source a { color: var(--accent); font-weight: 700; text-decoration: none; }
        .popup-source a:hover { text-decoration: underline; }
        .alert-pin { background: var(--pin-color); border: 2px solid #fff; border-radius: 50% 50% 50% 0; box-shadow: 0 2px 6px #000b; height: 22px; transform: rotate(-45deg); width: 22px; }
        .alert-pin::after { background: #172427; border-radius: 50%; content: ""; height: 6px; left: 6px; position: absolute; top: 6px; width: 6px; }
        @media (max-width: 700px) { .app { grid-template-columns: 1fr; grid-template-rows: 47vh 53vh; } aside { border-bottom: 1px solid var(--line); border-right: 0; grid-row: 2; } .map-wrap { grid-row: 1; } header { padding: 13px 16px 10px; } h1 { font-size: 21px; } .leaflet-popup-content { max-width: calc(100vw - 48px); } }
    </style>
</head>
<body>
<main class="app">
    <aside>
        <header>
            <a class="home-link" href="{{ url_for('serve_home') }}">&larr; Main page</a>
            <h1>Live alert map</h1>
        </header>
        <button id="filters-toggle" class="filters-toggle" type="button" aria-expanded="true" aria-controls="map-filters">Hide search &amp; filters</button>
        <section id="map-filters" class="toolbar" aria-label="Map search and filters">
            <input id="search" type="search" placeholder="Search event or region">
            <select id="category"><option value="all">All categories</option></select>
            <div class="toolbar-row">
                <select id="severity"><option value="all">All severities</option><option value="extreme">Extreme</option><option value="severe">Severe</option><option value="moderate">Moderate</option><option value="minor">Minor</option><option value="unknown">Other</option></select>
            </div>
        </section>
        <div class="fetch-toolbar">{{ fetch_controls_html|safe }}</div>
        <div class="stats"><span id="count">Loading alerts...</span><span id="updated"></span></div>
        <section id="alert-list" aria-live="polite"></section>
    </aside>
    <section class="map-wrap"><div id="map"></div><div class="map-status" id="map-status">Connecting to alert feed...</div></section>
</main>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const map = L.map('map', { zoomControl: false, preferCanvas: true }).setView([25, 0], 2);
L.control.zoom({ position: 'bottomright' }).addTo(map);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { attribution: '&copy; OpenStreetMap contributors', maxZoom: 19 }).addTo(map);
const layers = L.layerGroup().addTo(map);
const MIN_PIN_ZOOM = 5;
let alerts = [];
let hasFitted = false;
let hasLoadedAlerts = false;
let mapRefreshInProgress = false;
let pinsVisible = map.getZoom() >= MIN_PIN_ZOOM;
let layerGroupsById = {};
let pendingPopupAlertId = null;
let requestedCategory = new URLSearchParams(location.search).get('category') || 'all';

function severityKey(value) {
    const severity = String(value || '').toLowerCase();
    return ['extreme', 'severe', 'moderate', 'minor'].find(key => severity.includes(key)) || 'unknown';
}
function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, character => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[character]));
}
function popupForAlerts(alertsAtCenter) {
    const sections = alertsAtCenter.map((alert, index) => {
        const regions = [...new Set((alert.geometries || []).map(geometry => geometry.location_name).filter(Boolean))].join(', ');
        const region = regions ? `<div class="popup-section"><div class="popup-label">Region</div>${escapeHtml(regions)}</div>` : '';
        const instructions = alert.instruction ? `<div class="popup-section"><div class="popup-label">Instructions</div>${escapeHtml(alert.instruction).replace(/\\n/g, '<br>')}</div>` : '';
        const urls = (alert.links || []).map(url => `<a href="${escapeHtml(url)}" target="_blank" rel="noopener">${escapeHtml(url)}</a>`).join('<br>');
        const links = urls ? `<div class="popup-section"><div class="popup-label">Additional links</div>${urls}</div>` : '';
        return `<section class="popup-alert" style="--popup-color:${alert.polygon_color}"><div class="popup-alert-heading">#${index + 1} &middot; ${escapeHtml(alert.event_type)}</div><div class="popup-meta">${escapeHtml(alert.severity)} &middot; Active ${escapeHtml(alert.effective)} to ${escapeHtml(alert.expires)}</div>${region}<div class="popup-section"><div class="popup-label">Description</div>${escapeHtml(alert.description).replace(/\\n/g, '<br>')}</div>${instructions}${links}<div class="popup-source"><a href="${escapeHtml(alert.source_url)}" target="_blank" rel="noopener">View source CAP</a></div></section>`;
    }).join('');
    const heading = alertsAtCenter.length > 1 ? `${alertsAtCenter.length} alerts at this location` : escapeHtml(alertsAtCenter[0].event_type);
    return `<div class="popup-card"><div class="popup-title">${heading}</div>${sections}</div>`;
}
function drawAlert(alert, markerPosition, popupContent) {
    const group = L.layerGroup();
    alert.geometries.forEach(geometry => {
        if (geometry.type === 'polygon' && geometry.coords.length > 1) {
            const latLngs = geometry.coords.map(point => [point[1], point[0]]);
            L.polygon(latLngs, { color: alert.polygon_color, weight: 3, opacity: .95, fillColor: alert.polygon_color, fillOpacity: .18 }).bindPopup(popupContent, { maxHeight: 360, maxWidth: 360 }).addTo(group);
        } else if (geometry.type === 'circle' && geometry.coords.length) {
            L.circle([geometry.coords[0][1], geometry.coords[0][0]], { color: alert.polygon_color, weight: 3, opacity: .95, fillColor: alert.polygon_color, fillOpacity: .18, radius: geometry.radius_meters || 0 }).bindPopup(popupContent, { maxHeight: 360, maxWidth: 360 }).addTo(group);
        }
    });
    if (map.getZoom() >= MIN_PIN_ZOOM) {
        const marker = L.marker(markerPosition || alert.center, { icon: L.divIcon({ className: '', html: `<div class="alert-pin" style="--pin-color:${alert.pin_color}"></div>`, iconSize: [22, 22], iconAnchor: [11, 22] }) }).bindPopup(popupContent, { maxHeight: 360, maxWidth: 360 });
        marker.addTo(group);
    }
    return group;
}
function openAlertPopups(alertId) {
    layerGroupsById[alertId]?.eachLayer(layer => layer.openPopup?.());
}
function visibleAlerts() {
    const query = document.querySelector('#search').value.toLowerCase().trim();
    const selectedSeverity = document.querySelector('#severity').value;
    const selectedCategory = document.querySelector('#category').value;
    return alerts.filter(alert => {
        const searchable = `${alert.event_type} ${alert.geometries.map(geometry => geometry.location_name).join(' ')}`.toLowerCase();
        const categoryMatches = selectedCategory === 'all' || (alert.categories || []).includes(selectedCategory);
        return categoryMatches && (!query || searchable.includes(query)) && (selectedSeverity === 'all' || severityKey(alert.severity) === selectedSeverity);
    });
}
function updateCategoryOptions() {
    const select = document.querySelector('#category');
    const selected = select.value === 'all' && requestedCategory !== 'all'
        ? requestedCategory
        : select.value;
    const categories = [...new Set([
        'New Alerts',
        'Uncategorized Alerts',
        ...alerts.flatMap(alert => alert.categories || [])
    ])].sort();
    select.replaceChildren(new Option('All categories', 'all'));
    categories.forEach(category => select.add(new Option(category, category)));
    select.value = categories.includes(selected) ? selected : 'all';
    requestedCategory = 'all';
}
function render() {
    layers.clearLayers();
    layerGroupsById = {};
    pinsVisible = map.getZoom() >= MIN_PIN_ZOOM;
    const filtered = visibleAlerts();
    const list = document.querySelector('#alert-list');
    list.innerHTML = filtered.length ? filtered.map(alert => `<article class="alert-row" data-id="${escapeHtml(alert.id)}" style="--severity:${alert.pin_color}"><div class="alert-title">${escapeHtml(alert.event_type)}${alert.is_new ? '<span class="new-label">NEW</span>' : ''}</div><div class="alert-meta">${escapeHtml([...new Set(alert.geometries.map(geometry => geometry.location_name))].join(', '))}</div><div class="severity">${escapeHtml(alert.severity)}</div></article>`).join('') : '<div class="empty">No alerts match the current filters.</div>';
    const centerCounts = {};
    filtered.forEach(alert => { const key = alert.center.join(','); centerCounts[key] = (centerCounts[key] || 0) + 1; });
    const centerIndexes = {};
    const alertsByCenter = {};
    filtered.forEach(alert => { const key = alert.center.join(','); (alertsByCenter[key] ||= []).push(alert); });
    filtered.forEach(alert => {
        const centerKey = alert.center.join(',');
        const index = centerIndexes[centerKey] || 0;
        centerIndexes[centerKey] = index + 1;
        const count = centerCounts[centerKey];
        const angle = count > 1 ? (index / count) * Math.PI * 2 : 0;
        const radius = count > 1 ? 0.0015 : 0;
        const markerPosition = [alert.center[0] + Math.sin(angle) * radius, alert.center[1] + Math.cos(angle) * radius];
        const group = drawAlert(alert, markerPosition, popupForAlerts(alertsByCenter[centerKey])).addTo(layers);
        layerGroupsById[alert.id] = group;
        const row = Array.from(list.querySelectorAll('.alert-row')).find(item => item.dataset.id === alert.id);
        row?.addEventListener('click', () => {
            document.querySelectorAll('.alert-row').forEach(item => item.classList.remove('active'));
            row.classList.add('active');
            const targetZoom = Math.max(map.getZoom(), 6);
            if (map.getZoom() === targetZoom) {
                openAlertPopups(alert.id);
            } else {
                pendingPopupAlertId = alert.id;
            }
            map.flyTo(alert.center, targetZoom, { duration: .7 });
        });
    });
    document.querySelector('#count').textContent = `${filtered.length} of ${alerts.length} alerts shown`;
    document.querySelector('#map-status').textContent = `${filtered.length} mapped alerts`;
    if (!hasFitted && filtered.length) { const bounds = L.latLngBounds(filtered.map(alert => alert.center)); if (bounds.isValid()) map.fitBounds(bounds.pad(.12), { maxZoom: 8 }); hasFitted = true; }
}
async function loadAlerts() {
    if (mapRefreshInProgress) return;
    mapRefreshInProgress = true;
    try {
        const response = await fetch('/alerts.json', { cache: 'no-store' });
        if (!response.ok) throw new Error(`Feed unavailable (${response.status})`);
        const data = await response.json();
        alerts = data.alerts || [];
        updateCategoryOptions();
        hasLoadedAlerts = true;
        document.querySelector('#updated').textContent = `Updated ${new Date(data.updated).toLocaleTimeString()}`;
    } catch (error) {
        console.error('Unable to fetch alert feed:', error);
        document.querySelector('#map-status').textContent = hasLoadedAlerts ? 'Refresh failed; showing previous data' : 'Alert feed unavailable';
        document.querySelector('#count').textContent = hasLoadedAlerts ? `${alerts.length} alerts shown` : 'Unable to load alerts';
        mapRefreshInProgress = false;
        return;
    }
    try {
        render();
    } catch (error) {
        console.error('Unable to render alert feed:', error);
        document.querySelector('#map-status').textContent = 'Alert data loaded; map display failed';
        document.querySelector('#count').textContent = `${alerts.length} alerts loaded`;
    }
    finally {
        mapRefreshInProgress = false;
    }
}
document.querySelector('#search').addEventListener('input', render);
document.querySelector('#category').addEventListener('change', render);
document.querySelector('#severity').addEventListener('change', render);
const filtersToggle = document.querySelector('#filters-toggle');
const mapFilters = document.querySelector('#map-filters');
filtersToggle.addEventListener('click', () => {
    const expanded = filtersToggle.getAttribute('aria-expanded') === 'true';
    filtersToggle.setAttribute('aria-expanded', String(!expanded));
    mapFilters.hidden = expanded;
    filtersToggle.textContent = expanded ? 'Show search & filters' : 'Hide search & filters';
});
map.on('zoomend', () => {
    const showPins = map.getZoom() >= MIN_PIN_ZOOM;
    if (showPins !== pinsVisible) render();
    if (pendingPopupAlertId !== null) {
        const alertId = pendingPopupAlertId;
        pendingPopupAlertId = null;
        openAlertPopups(alertId);
    }
});
window.addEventListener('alerts-server-sync-complete', loadAlerts);
loadAlerts();
</script>
{{ fetch_controls_script|safe }}
</body>
</html>
""", fetch_controls_html=FETCH_CONTROLS_HTML, fetch_controls_script=FETCH_CONTROLS_SCRIPT)

@app.route('/settings', methods=['GET', 'POST'])
def visibility_settings():
    if request.method == 'POST':
        custom_alerts = load_custom_alerts()
        action = request.form.get("action")
        if action == "save_all_settings":
            try:
                interval_seconds = int(request.form.get("refresh_interval_seconds", ""))
            except ValueError:
                return redirect(url_for(
                    'visibility_settings',
                    setting_error='invalid_refresh_interval',
                ))
            if not MIN_REFRESH_INTERVAL_SECONDS <= interval_seconds <= MAX_REFRESH_INTERVAL_SECONDS:
                return redirect(url_for(
                    'visibility_settings',
                    setting_error='invalid_refresh_interval',
                ))
            try:
                area_settings = parse_alert_area_settings(request.form)
            except ValueError:
                return redirect(url_for(
                    'visibility_settings',
                    setting_error='invalid_alert_area',
                ))

            with cache_lock:
                active_ids = {str(alert_id) for alert_id in ALERT_CACHE}
            selected_ids = set(request.form.getlist('visible_alert_ids'))
            hidden_ids = load_hidden_alert_ids()
            hidden_ids.difference_update(active_ids)
            hidden_ids.update(active_ids - selected_ids)

            fetch_settings_changed = (
                interval_seconds != load_refresh_interval_seconds()
                or area_settings != load_alert_area_settings()
            )
            updates = {
                "hidden_alert_ids": sorted(hidden_ids),
                "refresh_interval_seconds": interval_seconds,
                "show_all_custom_alerts": (
                    request.form.get("show_all_custom_alerts") == "1"
                ),
                "show_category_copy_buttons": (
                    request.form.get("show_category_copy_buttons") == "1"
                ),
                "desktop_wait_for_initial_sync": (
                    request.form.get("desktop_wait_for_initial_sync") == "1"
                ),
            }
            updates.update({
                f"alert_{key}": value
                for key, value in area_settings.items()
            })
            update_visibility_settings(**updates)
            if fetch_settings_changed:
                queue_alert_refresh()

            redirect_args = {"all_saved": "1"}
            if fetch_settings_changed:
                redirect_args["fetch_saved"] = "1"
            return redirect(url_for('visibility_settings', **redirect_args))
        elif action == "add_custom":
            try:
                custom_alerts.append(build_custom_alert(request.form))
                save_custom_alerts(custom_alerts)
                return redirect(url_for('visibility_settings', custom_saved='1', custom_open='1'))
            except ValueError as error:
                custom_error = str(error)
        elif action == "add_custom_xml":
            try:
                if (
                    request.content_length is not None
                    and request.content_length > MAX_CAP_XML_UPLOAD_BYTES + 65536
                ):
                    raise ValueError("CAP XML files must be 5 MB or smaller.")
                uploaded_file = request.files.get("cap_xml")
                if uploaded_file is None or not uploaded_file.filename:
                    raise ValueError("Choose a CAP XML file to import.")
                xml_content = uploaded_file.stream.read(MAX_CAP_XML_UPLOAD_BYTES + 1)
                if len(xml_content) > MAX_CAP_XML_UPLOAD_BYTES:
                    raise ValueError("CAP XML files must be 5 MB or smaller.")
                custom_alerts.append(build_uploaded_cap_alert(xml_content))
                save_custom_alerts(custom_alerts)
                return redirect(url_for('visibility_settings', custom_saved='1', custom_open='1'))
            except ValueError as error:
                custom_error = str(error)
        elif action == "set_custom_time_filter":
            save_show_all_custom_alerts(
                request.form.get("show_all_custom_alerts") == "1"
            )
            return redirect(url_for('visibility_settings', custom_saved='1', custom_open='1'))
        elif action == "set_category_copy_buttons":
            save_show_category_copy_buttons(
                request.form.get("show_category_copy_buttons") == "1"
            )
            return redirect(url_for('visibility_settings', display_saved='1'))
        elif action == "set_refresh_interval":
            try:
                interval_seconds = int(request.form.get("refresh_interval_seconds", ""))
            except ValueError:
                return redirect(url_for('visibility_settings', setting_error='invalid_refresh_interval'))
            if not MIN_REFRESH_INTERVAL_SECONDS <= interval_seconds <= MAX_REFRESH_INTERVAL_SECONDS:
                return redirect(url_for('visibility_settings', setting_error='invalid_refresh_interval'))
            save_refresh_interval_seconds(interval_seconds)
            queue_alert_refresh()
            return redirect(url_for('visibility_settings', fetch_saved='1'))
        elif action == "set_alert_area":
            try:
                area_settings = parse_alert_area_settings(request.form)
            except ValueError:
                return redirect(url_for('visibility_settings', setting_error='invalid_alert_area'))

            save_alert_area_settings(area_settings)
            queue_alert_refresh()
            return redirect(url_for('visibility_settings', fetch_saved='1'))
        elif action in {"toggle_custom", "delete_custom"}:
            custom_id = request.form.get("custom_id")
            if action == "delete_custom":
                custom_alerts = [alert for alert in custom_alerts if alert.get("id") != custom_id]
            else:
                for alert in custom_alerts:
                    if alert.get("id") == custom_id:
                        alert["enabled"] = request.form.get("enabled") == "1"
            save_custom_alerts(custom_alerts)
            return redirect(url_for('visibility_settings', custom_saved='1', custom_open='1'))

        if action in {"add_custom", "add_custom_xml"} and custom_error:
            pass
        else:
            custom_error = None

        if action in {"add_custom", "add_custom_xml"} and custom_error:
            with cache_lock:
                active_alerts = sorted(list(ALERT_CACHE.values()), key=get_alert_start_time, reverse=True)
            if action == "add_custom_xml":
                invalid_field = "custom_xml"
            else:
                invalid_field = "custom_polygon" if "polygon" in custom_error.lower() else "custom_title"
            custom_alerts = sorted(custom_alerts, key=get_alert_start_time, reverse=True)
            return render_template_string(SETTINGS_TEMPLATE, active_alerts=active_alerts, hidden_ids=load_hidden_alert_ids(), custom_alerts=custom_alerts, get_alert_display_name=get_alert_display_name, custom_error=custom_error, custom_form=request.form.to_dict(), invalid_field=invalid_field, show_all_custom_alerts=load_show_all_custom_alerts(), show_category_copy_buttons=load_show_category_copy_buttons(), refresh_interval_seconds=load_refresh_interval_seconds(), desktop_wait_for_initial_sync=load_desktop_wait_for_initial_sync(), alert_area_settings=load_alert_area_settings())

        with cache_lock:
            active_ids = {str(alert_id) for alert_id in ALERT_CACHE}

        selected_ids = set(request.form.getlist('visible_alert_ids'))
        hidden_ids = load_hidden_alert_ids()
        hidden_ids.difference_update(active_ids)
        hidden_ids.update(active_ids - selected_ids)
        save_hidden_alert_ids(hidden_ids)
        return redirect(url_for('visibility_settings', saved='1'))

    with cache_lock:
        active_alerts = sorted(
            list(ALERT_CACHE.values()),
            key=get_alert_start_time,
            reverse=True
        )

    hidden_ids = load_hidden_alert_ids()
    custom_alerts = sorted(load_custom_alerts(), key=get_alert_start_time, reverse=True)
    return render_template_string(SETTINGS_TEMPLATE,
        active_alerts=active_alerts, hidden_ids=hidden_ids, custom_alerts=custom_alerts,
        get_alert_display_name=get_alert_display_name, custom_error=None, custom_form={}, invalid_field=None,
        show_all_custom_alerts=load_show_all_custom_alerts(),
        show_category_copy_buttons=load_show_category_copy_buttons(),
        refresh_interval_seconds=load_refresh_interval_seconds(),
        desktop_wait_for_initial_sync=load_desktop_wait_for_initial_sync(),
        alert_area_settings=load_alert_area_settings())

SETTINGS_TEMPLATE = """
<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>FPAS alert visibility</title>
    <style>
        :root { --ink: #eef4f5; --muted: #91a4a8; --panel: #111b1d; --panel-2: #172427; --line: #2a3b3f; --accent: #43d6bd; }
        * { box-sizing: border-box; }
        body { background: #0c1315; color: var(--ink); font-family: "Trebuchet MS", "Segoe UI", sans-serif; line-height: 1.45; margin: 0 auto; max-width: 58rem; padding: 2rem 1rem; }
        h1 { margin-bottom: .4rem; }
        .home-link { color: var(--accent); display: inline-block; font-size: .8rem; font-weight: 700; margin-bottom: 1.1rem; text-decoration: none; }
        .home-link:hover { text-decoration: underline; }
        details { background: var(--panel); border: 1px solid var(--line); border-radius: 4px; padding: .7rem 1rem; }
        summary { cursor: pointer; font-weight: 600; }
        .alert { border-top: 1px solid var(--line); padding: .7rem 0; }
        .alert:first-of-type { margin-top: .6rem; }
        .alert label { display: block; cursor: pointer; }
        .alert-name { font-weight: 600; }
        .metadata { color: var(--muted); font-size: .9rem; margin-left: 1.6rem; }
        button { background: var(--panel-2); border: 1px solid var(--line); border-radius: 3px; color: var(--ink); cursor: pointer; font-size: 1rem; margin-top: 1rem; padding: .55rem 1rem; }
        button:hover { border-color: var(--accent); color: var(--accent); }
        .saved { color: var(--accent); font-weight: 600; }
        .error { color: #ff8a80; font-weight: 600; }
        .empty { color: var(--muted); margin-top: 1rem; }
        .custom-section { margin-top: 1.5rem; }
        .custom-form { display: grid; gap: .7rem; margin-top: 1rem; }
        .custom-form label { font-weight: 600; }
        .custom-form input, .custom-form select, .custom-form textarea { background: var(--panel-2); border: 1px solid var(--line); border-radius: 3px; color: var(--ink); display: block; margin-top: .25rem; width: 100%; }
        .custom-form textarea { min-height: 80px; resize: vertical; }
        .custom-form .custom-option { align-items: center; display: flex; gap: .55rem; }
        .custom-form .custom-option input { display: inline-block; flex: 0 0 auto; margin: 0; width: auto; }
        .custom-time-help { color: var(--muted); font-size: .9rem; }
        .field-label { align-items: center; display: flex; gap: .35rem; }
        .help-mark { align-items: center; background: #f1f3f4; border: 1px solid #9aa0a6; border-radius: 50%; color: #3c4043; cursor: help; display: inline-flex; font-size: .75rem; font-weight: 700; height: 1.25rem; justify-content: center; line-height: 1.1rem; width: 1.25rem; }
        .help-tip { background: #202124; border-radius: 3px; color: #fff; display: inline-block; font-size: .75rem; font-weight: 400; margin-left: .4rem; max-width: 260px; padding: .35rem .5rem; vertical-align: middle; }
        .invalid input, .invalid textarea, .invalid select { border: 2px solid #b3261e; }
        .invalid .help-mark { border-color: #b3261e; color: #b3261e; }
        .custom-grid { display: grid; gap: .7rem; grid-template-columns: 1fr 1fr; }
        .custom-item { border-top: 1px solid var(--line); margin-top: .7rem; padding: .7rem 0; }
        .custom-item form { display: inline; margin-right: .5rem; }
        .disabled { color: #777; }
        .save-all { margin: .25rem 0 1rem; }
        code { background: var(--panel-2); color: var(--accent); padding: .1rem .25rem; }
        @media (max-width: 600px) {
            body { margin: 1rem auto; padding: 0 .75rem; }
            h1 { font-size: 1.55rem; }
            details { padding: .6rem .7rem; }
            .custom-grid { grid-template-columns: 1fr; }
            .custom-form button, body > button { width: 100%; }
            .custom-item form { display: block; margin: .45rem 0 0; }
            .custom-item form button { margin-top: 0; width: 100%; }
            .metadata { font-size: .8rem; margin-left: 0; }
        }
    </style>
</head>
<body>
    <a class="home-link" href="{{ url_for('serve_home') }}">&larr; Main page</a>
    <h1>Alert visibility</h1>
    <p>Choose which active alerts should appear in the map and alert feed.</p>
    {% if request.args.get('saved') %}<p class="saved">Visibility settings saved.</p>{% endif %}
    {% if request.args.get('custom_saved') %}<p class="saved">Custom alert settings saved.</p>{% endif %}
    {% if request.args.get('display_saved') %}<p class="saved">Display settings saved.</p>{% endif %}
    {% if request.args.get('fetch_saved') %}<p class="saved">Fetch settings saved. Refreshing alerts now.</p>{% endif %}
    {% if request.args.get('all_saved') %}<p class="saved">All settings saved.</p>{% endif %}
    {% if request.args.get('setting_error') == 'invalid_refresh_interval' %}<p class="error">Refresh interval must be a whole number between 30 and 86400 seconds.</p>{% endif %}
    {% if request.args.get('setting_error') == 'invalid_alert_area' %}<p class="error">Area settings are invalid. Check the coordinate ranges, ensure minimums are below maximums, and use a radius from 1 to 20000 km.</p>{% endif %}
    {% if custom_error %}<p class="error">{{ custom_error }}</p>{% endif %}
    <button class="save-all" type="submit" form="settings-form">Save all settings</button>
    <form id="settings-form" method="post">
        <input type="hidden" name="action" value="save_all_settings">
        <div class="custom-form">
            <label>
                Alert refresh interval (seconds)
                <input type="number" name="refresh_interval_seconds" min="30" max="86400" step="1" value="{{ refresh_interval_seconds }}" required>
            </label>
            <small class="custom-time-help">The default is 60 seconds. Saving changes triggers a refresh immediately.</small>
            <label class="custom-option">
                <input id="use-radius" type="checkbox" name="use_radius" value="1"{% if alert_area_settings.area_mode == 'radius' %} checked{% endif %}>
                <span>Use radius instead of a rectangular area</span>
            </label>
            <div id="area-fields"{% if alert_area_settings.area_mode == 'radius' %} hidden{% endif %}>
                <div class="custom-grid">
                    <label>Minimum latitude<input type="number" name="min_lat" min="-90" max="90" step="any" value="{{ alert_area_settings.min_lat }}" required></label>
                    <label>Maximum latitude<input type="number" name="max_lat" min="-90" max="90" step="any" value="{{ alert_area_settings.max_lat }}" required></label>
                    <label>Minimum longitude<input type="number" name="min_lon" min="-180" max="180" step="any" value="{{ alert_area_settings.min_lon }}" required></label>
                    <label>Maximum longitude<input type="number" name="max_lon" min="-180" max="180" step="any" value="{{ alert_area_settings.max_lon }}" required></label>
                </div>
            </div>
            <div id="radius-fields"{% if alert_area_settings.area_mode != 'radius' %} hidden{% endif %}>
                <div class="custom-grid">
                    <label>Center latitude<input type="number" name="center_lat" min="-90" max="90" step="any" value="{{ alert_area_settings.center_lat }}" required></label>
                    <label>Center longitude<input type="number" name="center_lon" min="-180" max="180" step="any" value="{{ alert_area_settings.center_lon }}" required></label>
                    <label>Radius (km)<input type="number" name="radius_km" min="1" max="20000" step="any" value="{{ alert_area_settings.radius_km }}" required></label>
                </div>
                <small class="custom-time-help">The alert service accepts rectangular searches only. Radius mode queries the enclosing rectangle, so alerts in its corners may also be included.</small>
            </div>
            <label class="custom-option">
                <input type="checkbox" name="show_category_copy_buttons" value="1"{% if show_category_copy_buttons %} checked{% endif %}>
                <span>Show copy alert buttons on the alert categories page</span>
            </label>
            <label class="custom-option">
                <input type="checkbox" name="desktop_wait_for_initial_sync" value="1"{% if desktop_wait_for_initial_sync %} checked{% endif %}>
                <span>Desktop app: wait for the first alert sync before opening the window</span>
            </label>
            <small class="custom-time-help">This option only affects the desktop launcher. The local web server always starts immediately.</small>
        </div>
        <details>
            <summary>Active alerts ({{ active_alerts|length }})</summary>
            {% for alert in active_alerts %}
            <div class="alert">
                <label>
                    <input type="checkbox" name="visible_alert_ids" value="{{ alert['id'] }}"{% if alert['id']|string not in hidden_ids %} checked{% endif %}>
                    <span class="alert-name">{{ get_alert_display_name(alert) }}</span>
                </label>
                <div class="metadata">ID: {{ alert['id'] }} | Severity: {{ alert.get('severity', 'Unknown') }} | Expires: {{ alert.get('expires', 'N/A') }}</div>
            </div>
            {% else %}
            <p class="empty">No active alerts have been fetched yet.</p>
            {% endfor %}
        </details>
    </form>
    <details class="custom-section"{% if request.args.get('custom_open') or custom_error %} open{% endif %}>
        <summary>Custom alerts ({{ custom_alerts|length }})</summary>
        <p>Create map-only alerts for testing or demonstrations. They are stored separately from FPAS alerts.</p>
        <div class="custom-form">
            <label class="custom-option">
                <input type="checkbox" name="show_all_custom_alerts" value="1" form="settings-form"{% if show_all_custom_alerts %} checked{% endif %}>
                <span>Show all custom alerts regardless of start/end time</span>
            </label>
            <small class="custom-time-help">Uncheck to show only custom alerts within their configured time window. Missing or invalid time boundaries are treated as unlimited.</small>
        </div>
        <form class="custom-form" method="post" enctype="multipart/form-data">
            <input type="hidden" name="action" value="add_custom_xml">
            <label class="{% if invalid_field == 'custom_xml' %}invalid{% endif %}">
                <span class="field-label">Import CAP alert XML</span>
                <input type="file" name="cap_xml" accept=".xml,application/xml,text/xml" required>
            </label>
            <button type="submit">Import XML alert</button>
        </form>
        <p>Or create a custom alert manually:</p>
        <form class="custom-form" method="post">
            <input type="hidden" name="action" value="add_custom">
            <label class="{% if invalid_field == 'custom_title' %}invalid{% endif %}"><span class="field-label">Title <span class="help-mark" title="Example: Demonstration Flood Warning">?</span></span><input name="custom_title" required value="{{ custom_form.get('custom_title', '') }}" placeholder="Example: Demonstration Flood Warning"></label>
            <div class="custom-grid">
                <label><span class="field-label">Region <span class="help-mark" title="Example: Test Valley">?</span></span><input name="custom_region" value="{{ custom_form.get('custom_region', '') }}" placeholder="Example: Test Valley"></label>
                <label><span class="field-label">Severity <span class="help-mark" title="Choose the severity shown by the map color">?</span></span><select name="custom_severity">{% for option in ['Extreme', 'Severe', 'Moderate', 'Minor', 'Unknown'] %}<option{% if custom_form.get('custom_severity', 'Moderate') == option %} selected{% endif %}>{{ option }}</option>{% endfor %}</select></label>
                <label><span class="field-label">Start date/time <span class="help-mark" title="Example: 2026-09-02 14:00">?</span></span><input name="custom_start" value="{{ custom_form.get('custom_start', '') }}" placeholder="2026-09-02 14:00"></label>
                <label><span class="field-label">End date/time <span class="help-mark" title="Example: 2026-09-02 18:00">?</span></span><input name="custom_end" value="{{ custom_form.get('custom_end', '') }}" placeholder="2026-09-02 18:00"></label>
            </div>
            <label><span class="field-label">Description <span class="help-mark" title="Example: Heavy rain is expected in the valley.">?</span></span><textarea name="custom_description" placeholder="What is happening?">{{ custom_form.get('custom_description', '') }}</textarea></label>
            <label><span class="field-label">Instructions <span class="help-mark" title="Example: Avoid low-lying roads and follow local guidance.">?</span></span><textarea name="custom_instructions" placeholder="What should people do?">{{ custom_form.get('custom_instructions', '') }}</textarea></label>
            <label class="{% if invalid_field == 'custom_polygon' %}invalid{% endif %}"><span class="field-label">Polygon coordinates <span class="help-mark" title="One latitude,longitude point per line. Example: 45.0000,-70.0000">?</span></span><textarea name="custom_polygon" required placeholder="45.0000,-70.0000&#10;45.0000,-70.1000&#10;45.1000,-70.0000">{{ custom_form.get('custom_polygon', '') }}</textarea></label>
            <label><span class="field-label">Custom URLs <span class="help-mark" title="Example: https://example.com/info, one complete URL per line">?</span></span><textarea name="custom_urls" placeholder="One URL per line">{{ custom_form.get('custom_urls', '') }}</textarea></label>
            <label><span class="field-label">Custom source URL <span class="help-mark" title="Example: https://example.com/source">?</span></span><input name="custom_source_url" type="url" value="{{ custom_form.get('custom_source_url', '') }}" placeholder="https://example.com/source"></label>
            <button type="submit">Add custom alert</button>
        </form>
        {% for alert in custom_alerts %}
        <div class="custom-item{% if not alert.get('enabled', True) %} disabled{% endif %}">
            <b>{{ alert.get('event_type', 'Custom alert') }}</b> - {{ alert.get('geometries', [{}])[0].get('location_name', 'Custom Region') }}<br>
            <small>{{ alert.get('severity', 'Unknown') }} | {{ alert.get('effective', 'N/A') }} to {{ alert.get('expires', 'N/A') }}</small><br>
            <form method="post"><input type="hidden" name="action" value="toggle_custom"><input type="hidden" name="custom_id" value="{{ alert['id'] }}"><input type="hidden" name="enabled" value="{{ 0 if alert.get('enabled', True) else 1 }}"><button type="submit">{{ 'Disable' if alert.get('enabled', True) else 'Enable' }}</button></form>
            <form method="post"><input type="hidden" name="action" value="delete_custom"><input type="hidden" name="custom_id" value="{{ alert['id'] }}"><button type="submit">Delete</button></form>
        </div>
        {% else %}<p class="empty">No custom alerts created.</p>{% endfor %}
    </details>
<script>
const radiusToggle = document.querySelector('#use-radius');
const areaFields = document.querySelector('#area-fields');
const radiusFields = document.querySelector('#radius-fields');
function updateAreaModeFields() {
    areaFields.hidden = radiusToggle.checked;
    radiusFields.hidden = !radiusToggle.checked;
    areaFields.querySelectorAll('input').forEach(input => {
        input.disabled = radiusToggle.checked;
    });
    radiusFields.querySelectorAll('input').forEach(input => {
        input.disabled = !radiusToggle.checked;
    });
}
radiusToggle.addEventListener('change', updateAreaModeFields);
updateAreaModeFields();

document.querySelectorAll('.help-mark').forEach(mark => {
    mark.setAttribute('role', 'button');
    mark.setAttribute('tabindex', '0');
    const showHelp = () => {
        document.querySelectorAll('.help-tip').forEach(tip => tip.remove());
        const tip = document.createElement('span');
        tip.className = 'help-tip';
        tip.textContent = mark.title;
        mark.after(tip);
    };
    mark.addEventListener('click', showHelp);
    mark.addEventListener('keydown', event => {
        if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); showHelp(); }
    });
});
</script>
</body>
</html>
"""

if __name__ == "__main__":
    print("[Boot] Initializing system modules...", flush=True)
    start_background_services()
    print("[Boot] System baseline ready.\n", flush=True)
    
    print("Starting FPAS alert server on local network...", flush=True)
    print("(Internal) Home page: http://localhost:5000/", flush=True)
    try:
        network_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        network_socket.connect(("10.255.255.255", 1))
        lan_ip = network_socket.getsockname()[0]
        network_socket.close()
        print(f"External URL: http://{lan_ip}:5000/", flush=True)
    except OSError:
        print("External URL: use this computer's IPv4 address with port 5000", flush=True)
    app.run(host='0.0.0.0', port=5000)