from datetime import datetime, timezone
from io import BytesIO
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import app
import desktop


class AlertRegressionTests(unittest.TestCase):
    CAP_XML = b"""<?xml version="1.0"?>
    <alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">
        <identifier>xml-import-test</identifier>
        <sent>2026-01-01T00:00:00Z</sent>
        <status>Actual</status>
        <msgType>Alert</msgType>
        <info>
            <event>Imported test alert</event>
            <severity>Severe</severity>
            <expires>2026-01-02T00:00:00Z</expires>
            <description>Imported from CAP XML.</description>
            <area>
                <areaDesc>Test region</areaDesc>
                <polygon>40,-75 40,-74 41,-74 40,-75</polygon>
            </area>
        </info>
    </alert>"""


    def test_negative_utc_offset_is_converted_before_sorting(self):
        alert = {"raw_effective": "2026-01-01T10:00:00-05:00"}

        self.assertEqual(
            app.get_alert_start_time(alert).isoformat(),
            "2026-01-01T15:00:00+00:00",
        )

    def test_dateline_longitudes_produce_a_dateline_centroid(self):
        longitude, latitude = app.calculate_coordinate_centroid(
            [(179.0, 10.0), (-179.0, 10.0)]
        )

        self.assertAlmostEqual(abs(longitude), 180.0)
        self.assertAlmostEqual(latitude, 10.0)

    def test_map_feed_centers_alerts_across_the_dateline_correctly(self):
        alert = {
            "id": "dateline",
            "event_type": "Test alert",
            "severity": "Minor",
            "geometries": [{
                "type": "polygon",
                "coords": [(179.0, 10.0), (-179.0, 10.0)],
                "location_name": "Dateline",
            }],
        }

        with (
            patch.dict(app.ALERT_CACHE, {"dateline": alert}, clear=True),
            patch.object(app, "NEW_ALERT_IDS", set()),
            patch.object(app, "load_hidden_alert_ids", return_value=set()),
            patch.object(app, "load_custom_alerts", return_value=[]),
        ):
            result = app.get_web_alerts()

        self.assertAlmostEqual(abs(result[0]["center"][1]), 180.0)
        self.assertAlmostEqual(result[0]["center"][0], 10.0)

    def test_categories_match_event_mapping_on_home_category_and_map_views(self):
        alerts = {
            "gale": {
                "id": "gale",
                "event_type": "Gale Warning",
                "severity": "Severe",
                "geometries": [{
                    "type": "polygon",
                    "event_title": "Gale Warning",
                    "location_name": "North Coast",
                    "coords": [(-75.0, 40.0), (-74.0, 40.0), (-74.0, 41.0)],
                }],
            },
            "ozone": {
                "id": "ozone",
                "event_type": "Ozone Action Day",
                "severity": "Moderate",
                "geometries": [{
                    "type": "polygon",
                    "event_title": "Ozone Action Day",
                    "location_name": "South Coast",
                    "coords": [(-80.0, 30.0), (-79.0, 30.0), (-79.0, 31.0)],
                }],
            },
        }

        with (
            patch.dict(app.ALERT_CACHE, alerts, clear=True),
            patch.object(app, "NEW_ALERT_IDS", set()),
            patch.object(app, "load_hidden_alert_ids", return_value=set()),
            patch.object(app, "load_custom_alerts", return_value=[]),
            patch.object(app, "load_show_category_copy_buttons", return_value=True),
        ):
            client = app.app.test_client()
            homepage = client.get("/")
            category_page = client.get("/categories")
            map_page = client.get(
                "/map?category=Storms%2C%20Tornados%2C%20Floods%20%26%20Winds"
            )
            feed = client.get("/alerts.json").get_json()["alerts"]
        with patch.object(app, "DESKTOP_MODE", True):
            desktop_homepage = client.get("/")

        categories_by_alert = {alert["id"]: alert["categories"] for alert in feed}
        self.assertIn("Storms, Tornados, Floods & Winds", categories_by_alert["gale"])
        self.assertIn("Agricultural & Environmental", categories_by_alert["ozone"])
        self.assertIn(b"Alert categories", homepage.data)
        self.assertIn(b'href="/alerts.json"', homepage.data)
        self.assertNotIn(b"JSON feed", desktop_homepage.data)
        self.assertIn(b"data-fetch-toggle", homepage.data)
        self.assertEqual(homepage.data.count(b'<button type="button" data-fetch-refresh>'), 1)
        self.assertIn(b"Alerts by category", category_page.data)
        self.assertNotIn(b"JSON feed navigation", category_page.data)
        self.assertIn(b"Show on map", category_page.data)
        self.assertIn(b"<details class=\"category\" open>", category_page.data)
        self.assertIn(b"New Alerts", category_page.data)
        self.assertIn(b"Uncategorized Alerts", category_page.data)
        self.assertIn(b"data-fetch-refresh", category_page.data)
        self.assertIn(b"user-select: text", category_page.data)
        self.assertIn(b"data-copy-alert", category_page.data)
        self.assertIn(b"Copy alert text", category_page.data)
        self.assertEqual(category_page.data.count(b'<button type="button" data-fetch-refresh>'), 1)
        self.assertNotIn(b"FOSSWARN / FPAS", map_page.data)
        self.assertNotIn(b"Active alerts from the global CAP feed", map_page.data)
        self.assertIn(b'id="filters-toggle"', map_page.data)
        self.assertIn(b'aria-controls="map-filters"', map_page.data)
        self.assertIn(b'id="map-filters"', map_page.data)
        self.assertIn(b"mapFilters.hidden = expanded", map_page.data)
        self.assertIn(b'id="category"', map_page.data)
        self.assertIn(b"data-fetch-toggle", map_page.data)
        self.assertIn(b"'New Alerts'", map_page.data)
        self.assertEqual(map_page.data.count(b'<button type="button" data-fetch-refresh>'), 1)
        self.assertIn(b"(alert.categories || []).includes(selectedCategory)", map_page.data)
        self.assertIn(b"const MIN_PIN_ZOOM = 5", map_page.data)
        self.assertIn(b"map.getZoom() >= MIN_PIN_ZOOM", map_page.data)
        self.assertIn(b"map.on('zoomend'", map_page.data)

    def test_new_alerts_get_a_dedicated_category(self):
        alert = {
            "id": "new-alert",
            "event_type": "Gale Warning",
            "severity": "Severe",
            "geometries": [{
                "type": "polygon",
                "event_title": "Gale Warning",
                "location_name": "North Coast",
                "coords": [(-75.0, 40.0), (-74.0, 40.0), (-74.0, 41.0)],
            }],
        }

        with (
            patch.dict(app.ALERT_CACHE, {"new-alert": alert}, clear=True),
            patch.object(app, "NEW_ALERT_IDS", {"new-alert"}),
            patch.object(app, "load_hidden_alert_ids", return_value=set()),
            patch.object(app, "load_custom_alerts", return_value=[]),
        ):
            categories = app.get_web_alerts()[0]["categories"]

        self.assertEqual(categories, ["New Alerts"])

    def test_fetch_control_can_pause_resume_and_request_refresh_while_paused(self):
        paused = threading.Event()
        refresh = threading.Event()
        with (
            patch.object(app, "fetching_paused", paused),
            patch.object(app, "refresh_requested", refresh),
            patch.object(app, "sync_in_progress", False),
            patch.object(app, "next_sync_at", 123.0),
        ):
            client = app.app.test_client()

            invalid = client.post("/fetch-control", json={"paused": "yes"})
            pause_response = client.post("/fetch-control", json={"paused": True})
            paused_status = client.get("/sync-status").get_json()
            refresh_response = client.post("/refresh")
            resume_response = client.post("/fetch-control", json={"paused": False})

        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(pause_response.get_json()["paused"], True)
        self.assertTrue(paused_status["paused"])
        self.assertFalse(paused_status["syncing"])
        self.assertTrue(refresh.is_set())
        self.assertEqual(refresh_response.status_code, 200)
        self.assertEqual(resume_response.get_json()["paused"], False)
        self.assertFalse(paused.is_set())

    def test_custom_alert_toggle_keeps_custom_section_open_after_redirect(self):
        custom_alerts = [{
            "id": "custom-1",
            "event_type": "Test Alert",
            "enabled": True,
            "geometries": [{"location_name": "Test Region"}],
        }]
        with (
            patch.object(app, "load_custom_alerts", return_value=custom_alerts),
            patch.object(app, "save_custom_alerts"),
        ):
            client = app.app.test_client()
            response = client.post(
                "/settings",
                data={
                    "action": "toggle_custom",
                    "custom_id": "custom-1",
                    "enabled": "0",
                },
            )
            settings_page = client.get(response.headers["Location"])

        self.assertIn("custom_open=1", response.headers["Location"])
        self.assertIn(b'<details class="custom-section" open>', settings_page.data)

    def test_refresh_interval_setting_is_persisted_and_requests_immediate_refresh(self):
        refresh_requested = threading.Event()
        with tempfile.TemporaryDirectory() as settings_dir:
            settings_path = os.path.join(settings_dir, "visibility.json")
            with (
                patch.object(app, "VISIBILITY_SETTINGS_PATH", settings_path),
                patch.object(app, "refresh_requested", refresh_requested),
                patch.object(app, "sync_in_progress", False),
                patch.object(app, "next_sync_at", 1.0),
            ):
                client = app.app.test_client()
                settings_page = client.get("/settings")
                response = client.post(
                    "/settings",
                    data={
                        "action": "set_refresh_interval",
                        "refresh_interval_seconds": "180",
                    },
                )
                self.assertEqual(app.load_refresh_interval_seconds(), 180)

        self.assertIn(b'name="refresh_interval_seconds"', settings_page.data)
        self.assertEqual(response.status_code, 302)
        self.assertIn("fetch_saved=1", response.headers["Location"])
        self.assertTrue(refresh_requested.is_set())

    def test_save_all_settings_updates_everything_with_one_submission(self):
        refresh_requested = threading.Event()
        with tempfile.TemporaryDirectory() as settings_dir:
            settings_path = os.path.join(settings_dir, "visibility.json")
            with (
                patch.object(app, "VISIBILITY_SETTINGS_PATH", settings_path),
                patch.object(app, "CUSTOM_ALERTS_PATH", os.path.join(settings_dir, "custom.json")),
                patch.object(app, "load_custom_alerts", return_value=[]),
                patch.object(app, "refresh_requested", refresh_requested),
                patch.object(app, "sync_in_progress", False),
                patch.object(app, "next_sync_at", 1.0),
                patch.dict(
                    app.ALERT_CACHE,
                    {"shown-alert": {}, "hidden-alert": {}},
                    clear=True,
                ),
            ):
                client = app.app.test_client()
                settings_page = client.get("/settings")
                response = client.post(
                    "/settings",
                    data={
                        "action": "save_all_settings",
                        "refresh_interval_seconds": "240",
                        "use_radius": "1",
                        "center_lat": "45",
                        "center_lon": "-70",
                        "radius_km": "75",
                        "show_category_copy_buttons": "1",
                        "desktop_wait_for_initial_sync": "1",
                        "visible_alert_ids": ["shown-alert"],
                    },
                )
                saved_settings = app.load_visibility_settings()

        self.assertEqual(settings_page.data.count(b"Save all settings"), 1)
        self.assertNotIn(b"Save refresh interval", settings_page.data)
        self.assertNotIn(b"Save alert area", settings_page.data)
        self.assertNotIn(b"Save visibility settings", settings_page.data)
        self.assertIn(b'name="desktop_wait_for_initial_sync"', settings_page.data)
        self.assertEqual(response.status_code, 302)
        self.assertIn("all_saved=1", response.headers["Location"])
        self.assertIn("fetch_saved=1", response.headers["Location"])
        self.assertEqual(saved_settings["hidden_alert_ids"], ["hidden-alert"])
        self.assertEqual(saved_settings["refresh_interval_seconds"], 240)
        self.assertEqual(saved_settings["alert_area_mode"], "radius")
        self.assertEqual(saved_settings["alert_center_lat"], 45.0)
        self.assertEqual(saved_settings["alert_center_lon"], -70.0)
        self.assertEqual(saved_settings["alert_radius_km"], 75.0)
        self.assertTrue(saved_settings["show_category_copy_buttons"])
        self.assertTrue(saved_settings["desktop_wait_for_initial_sync"])
        self.assertFalse(saved_settings["show_all_custom_alerts"])
        self.assertTrue(refresh_requested.is_set())

    def test_save_all_settings_does_not_partially_save_invalid_values(self):
        refresh_requested = threading.Event()
        with tempfile.TemporaryDirectory() as settings_dir:
            settings_path = os.path.join(settings_dir, "visibility.json")
            with (
                patch.object(app, "VISIBILITY_SETTINGS_PATH", settings_path),
                patch.object(app, "CUSTOM_ALERTS_PATH", os.path.join(settings_dir, "custom.json")),
                patch.object(app, "load_custom_alerts", return_value=[]),
                patch.object(app, "refresh_requested", refresh_requested),
            ):
                client = app.app.test_client()
                response = client.post(
                    "/settings",
                    data={
                        "action": "save_all_settings",
                        "refresh_interval_seconds": "240",
                        "use_radius": "1",
                        "center_lat": "45",
                        "center_lon": "-70",
                        "radius_km": "0",
                        "show_category_copy_buttons": "1",
                    },
                )
                saved_settings = app.load_visibility_settings()

        self.assertIn("setting_error=invalid_alert_area", response.headers["Location"])
        self.assertEqual(saved_settings, {})
        self.assertFalse(refresh_requested.is_set())

    def test_radius_area_settings_query_dateline_boxes_and_persist(self):
        area_settings = app.DEFAULT_ALERT_AREA_SETTINGS.copy()
        area_settings.update({
            "area_mode": "radius",
            "center_lat": 0.0,
            "center_lon": 179.9,
            "radius_km": 50.0,
        })
        bounding_boxes = app.get_alert_search_bounding_boxes(area_settings)
        self.assertEqual(len(bounding_boxes), 2)
        self.assertTrue(any(box["max_lon"] == 180.0 for box in bounding_boxes))
        self.assertTrue(any(box["min_lon"] == -180.0 for box in bounding_boxes))
        self.assertTrue(all(box["min_lat"] < box["max_lat"] for box in bounding_boxes))
        api_responses = []
        for ids in (["west-alert", "shared-alert"], ["east-alert", "shared-alert"]):
            response = Mock(status_code=200)
            response.json.return_value = ids
            api_responses.append(response)
        with patch.object(app.requests, "get", side_effect=api_responses) as api_get:
            active_ids, status_code = app.fetch_active_alert_ids(area_settings)
        self.assertEqual(active_ids, {"west-alert", "east-alert", "shared-alert"})
        self.assertIsNone(status_code)
        self.assertEqual(api_get.call_count, 2)

        with tempfile.TemporaryDirectory() as settings_dir:
            settings_path = os.path.join(settings_dir, "visibility.json")
            refresh_requested = threading.Event()
            with (
                patch.object(app, "VISIBILITY_SETTINGS_PATH", settings_path),
                patch.object(app, "CUSTOM_ALERTS_PATH", os.path.join(settings_dir, "custom.json")),
                patch.object(app, "load_custom_alerts", return_value=[]),
                patch.object(app, "refresh_requested", refresh_requested),
                patch.object(app, "sync_in_progress", False),
                patch.object(app, "next_sync_at", 1.0),
            ):
                client = app.app.test_client()
                settings_page = client.get("/settings")
                response = client.post(
                    "/settings",
                    data={
                        "action": "set_alert_area",
                        "use_radius": "1",
                        "center_lat": "0",
                        "center_lon": "179.9",
                        "radius_km": "50",
                        "min_lat": "-90",
                        "max_lat": "90",
                        "min_lon": "-180",
                        "max_lon": "180",
                    },
                )
                saved_area = app.load_alert_area_settings()
                area_response = client.post(
                    "/settings",
                    data={
                        "action": "set_alert_area",
                        "min_lat": "10",
                        "max_lat": "20",
                        "min_lon": "30",
                        "max_lon": "40",
                    },
                )
                saved_area_mode = app.load_alert_area_settings()
                self.assertEqual(area_response.status_code, 302)
                self.assertEqual(saved_area_mode["area_mode"], "area")
                self.assertEqual(
                    app.get_alert_search_bounding_boxes(saved_area_mode),
                    [{
                        "min_lat": 10.0,
                        "max_lat": 20.0,
                        "min_lon": 30.0,
                        "max_lon": 40.0,
                    }],
                )
                invalid_response = client.post(
                    "/settings",
                    data={
                        "action": "set_alert_area",
                        "use_radius": "1",
                        "center_lat": "0",
                        "center_lon": "0",
                        "radius_km": "0",
                    },
                )

        self.assertIn(b'name="use_radius"', settings_page.data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(saved_area["area_mode"], "radius")
        self.assertEqual(saved_area["center_lon"], 179.9)
        self.assertEqual(saved_area["radius_km"], 50.0)
        self.assertTrue(refresh_requested.is_set())
        self.assertIn("setting_error=invalid_alert_area", invalid_response.headers["Location"])

    def test_kml_generation_routes_are_removed(self):
        client = app.app.test_client()

        self.assertEqual(client.get("/alerts.kml").status_code, 404)
        self.assertEqual(client.get("/kml-pin.png").status_code, 404)

    def test_desktop_launcher_serves_local_home_page_in_embedded_window(self):
        class FakeServer:
            def __init__(self):
                self.shutdown_event = threading.Event()
                self.shutdown_called = False

            def serve_forever(self):
                self.shutdown_event.wait()

            def shutdown(self):
                self.shutdown_called = True
                self.shutdown_event.set()

        server = FakeServer()
        webview = Mock()
        startup_started = threading.Event()
        with (
            patch.dict(sys.modules, {"webview": webview}),
            patch.object(desktop.alert_app, "DESKTOP_MODE", False),
            patch.object(desktop, "set_windows_taskbar_app_id") as set_taskbar_app_id,
            patch.object(desktop, "make_server", return_value=server) as make_server,
            patch.object(
                desktop.alert_app,
                "start_background_services",
                side_effect=startup_started.set,
            ),
            patch.object(
                desktop.alert_app,
                "load_desktop_wait_for_initial_sync",
                return_value=False,
            ),
            patch.object(desktop, "wait_for_initial_sync") as wait_for_initial_sync,
        ):
            desktop.main()
            self.assertTrue(desktop.alert_app.DESKTOP_MODE)

        self.assertTrue(startup_started.wait(timeout=1))
        set_taskbar_app_id.assert_called_once_with()
        self.assertTrue(desktop.APP_ICON_PATH.is_file())
        make_server.assert_called_once_with("127.0.0.1", 5000, app.app)
        webview.create_window.assert_called_once_with(
            "FPAS Alert Viewer",
            "http://127.0.0.1:5000/",
            width=1280,
            height=800,
            min_size=(800, 600),
        )
        webview.start.assert_called_once_with(
            icon=str(desktop.APP_ICON_PATH),
        )
        wait_for_initial_sync.assert_not_called()
        self.assertTrue(server.shutdown_called)

    def test_desktop_launcher_can_wait_for_initial_sync(self):
        class FakeServer:
            def __init__(self):
                self.shutdown_event = threading.Event()
                self.shutdown_called = False

            def serve_forever(self):
                self.shutdown_event.wait()

            def shutdown(self):
                self.shutdown_called = True
                self.shutdown_event.set()

        server = FakeServer()
        webview = Mock()
        with (
            patch.dict(sys.modules, {"webview": webview}),
            patch.object(desktop, "set_windows_taskbar_app_id"),
            patch.object(desktop, "make_server", return_value=server),
            patch.object(desktop.alert_app, "start_background_services"),
            patch.object(
                desktop.alert_app,
                "load_desktop_wait_for_initial_sync",
                return_value=True,
            ),
            patch.object(desktop, "wait_for_initial_sync") as wait_for_initial_sync,
        ):
            desktop.main()

        wait_for_initial_sync.assert_called_once_with()
        webview.create_window.assert_called_once()
        self.assertTrue(server.shutdown_called)

    def test_cap_xml_upload_adds_mappable_custom_alert(self):
        saved_alerts = []
        with (
            patch.object(app, "load_custom_alerts", return_value=[]),
            patch.object(app, "save_custom_alerts", side_effect=lambda alerts: saved_alerts.extend(alerts)),
            patch.object(app, "load_hidden_alert_ids", return_value=set()),
        ):
            client = app.app.test_client()
            settings_response = client.get("/settings")
            response = client.post(
                "/settings",
                data={
                    "action": "add_custom_xml",
                    "cap_xml": (BytesIO(self.CAP_XML), "test-alert.xml"),
                },
                content_type="multipart/form-data",
            )

        self.assertIn(b'name="cap_xml"', settings_response.data)
        self.assertEqual(response.status_code, 302)
        self.assertIn("custom_saved=1", response.headers["Location"])
        self.assertEqual(len(saved_alerts), 1)
        imported = saved_alerts[0]
        self.assertTrue(imported["id"].startswith("custom-"))
        self.assertEqual(imported["event_type"], "Imported test alert")
        self.assertEqual(imported["severity"], "Severe")
        self.assertEqual(imported["geometries"][0]["coords"][0], (-75.0, 40.0))
        self.assertTrue(imported["enabled"])

    def test_cap_xml_upload_rejects_invalid_and_unmappable_files(self):
        unmappable_xml = self.CAP_XML.replace(
            b"<polygon>40,-75 40,-74 41,-74 40,-75</polygon>",
            b"",
        )
        with (
            patch.object(app, "load_custom_alerts", return_value=[]),
            patch.object(app, "save_custom_alerts") as save_custom_alerts,
            patch.object(app, "load_hidden_alert_ids", return_value=set()),
            patch.dict(app.ALERT_CACHE, {}, clear=True),
        ):
            client = app.app.test_client()
            for xml_content, error_message in (
                (b"<alert", b"not valid XML"),
                (unmappable_xml, b"mappable polygons or circles"),
            ):
                with self.subTest(error_message=error_message):
                    response = client.post(
                        "/settings",
                        data={
                            "action": "add_custom_xml",
                            "cap_xml": (BytesIO(xml_content), "invalid.xml"),
                        },
                        content_type="multipart/form-data",
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(error_message, response.data)

        save_custom_alerts.assert_not_called()

    def test_cap_parser_normalizes_unambiguous_longitude_latitude_pairs(self):
        xml_content = self.CAP_XML.replace(
            b"40,-75 40,-74 41,-74 40,-75",
            b"-120,40 -119,40 -119,41 -120,40",
        )

        alert = app.parse_cap_alert_xml(xml_content)

        self.assertEqual(
            alert["geometries"][0]["coords"],
            [(-120.0, 40.0), (-119.0, 40.0), (-119.0, 41.0), (-120.0, 40.0)],
        )

    def test_cap_parser_clamps_minor_dateline_overruns(self):
        xml_content = self.CAP_XML.replace(
            b"40,-75 40,-74 41,-74 40,-75",
            b"51.8585,180.0023 51.9144,179.7417 50.4895,180.0100 51.8585,180.0023",
        )
        alert = app.parse_cap_alert_xml(xml_content)
        self.assertEqual(
            alert["geometries"][0]["coords"],
            [(180.0, 51.8585), (179.7417, 51.9144), (180.0, 50.4895), (180.0, 51.8585)],
        )
        self.assertEqual(app.parse_cap_lat_lon_pair("60.4510,-180.0110"), (-180.0, 60.451))
        with self.assertRaises(ValueError):
            app.parse_cap_lat_lon_pair("51.8585,180.1")
        for longitude, latitude in alert["geometries"][0]["coords"]:
            self.assertGreaterEqual(longitude, -180)
            self.assertLessEqual(longitude, 180)
            self.assertGreaterEqual(latitude, -90)
            self.assertLessEqual(latitude, 90)

    def test_custom_alert_time_toggle_preserves_all_by_default_and_filters_when_disabled(self):
        custom_alerts = [
            {"id": "active", "raw_effective": "2026-01-01T10:00:00Z", "raw_expires": "2026-01-01T14:00:00Z"},
            {"id": "future", "raw_effective": "2026-01-01T13:00:00Z", "raw_expires": "2026-01-01T14:00:00Z"},
            {"id": "expired", "raw_effective": "2026-01-01T09:00:00Z", "raw_expires": "2026-01-01T11:00:00Z"},
            {"id": "open-ended", "raw_effective": "N/A", "raw_expires": "N/A"},
            {"id": "disabled", "enabled": False},
        ]
        now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)

        with (
            patch.object(app, "load_custom_alerts", return_value=custom_alerts),
            patch.object(app, "load_show_all_custom_alerts", return_value=True),
        ):
            all_alerts = app.get_visible_custom_alerts(now)

        with (
            patch.object(app, "load_custom_alerts", return_value=custom_alerts),
            patch.object(app, "load_show_all_custom_alerts", return_value=False),
        ):
            time_filtered_alerts = app.get_visible_custom_alerts(now)

        self.assertEqual(
            {alert["id"] for alert in all_alerts},
            {"active", "future", "expired", "open-ended"},
        )
        self.assertEqual(
            {alert["id"] for alert in time_filtered_alerts},
            {"active", "open-ended"},
        )

    def test_custom_alert_time_filter_applies_to_map_feed(self):
        def custom_alert(alert_id, start, end):
            return {
                "id": alert_id,
                "event_type": alert_id,
                "severity": "Severe",
                "raw_effective": start,
                "effective": start,
                "raw_expires": end,
                "expires": end,
                "custom": True,
                "enabled": True,
                "geometries": [{
                    "type": "polygon",
                    "language": "en-US",
                    "event_title": alert_id,
                    "location_name": "Test region",
                    "description": "Test description",
                    "instruction": "",
                    "links": [],
                    "coords": [(-75.0, 40.0), (-74.0, 40.0), (-74.0, 41.0)],
                }],
            }

        alerts = [
            custom_alert(
                "active",
                "2026-01-01T10:00:00Z",
                "2026-01-01T14:00:00Z",
            ),
            custom_alert(
                "future",
                "2026-01-01T13:00:00Z",
                "2026-01-01T14:00:00Z",
            ),
        ]
        now = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)

        with (
            patch.dict(app.ALERT_CACHE, {}, clear=True),
            patch.object(app, "NEW_ALERT_IDS", set()),
            patch.object(app, "load_hidden_alert_ids", return_value=set()),
            patch.object(app, "load_custom_alerts", return_value=alerts),
            patch.object(app, "load_show_all_custom_alerts", return_value=False),
            patch.object(app, "datetime") as datetime_mock,
        ):
            datetime_mock.now.return_value = now
            datetime_mock.fromisoformat = datetime.fromisoformat
            client = app.app.test_client()
            map_response = client.get("/alerts.json")

        self.assertEqual(
            [alert["id"] for alert in map_response.get_json()["alerts"]],
            ["active"],
        )

    def test_custom_alert_time_toggle_is_saved_without_overwriting_hidden_ids(self):
        with tempfile.TemporaryDirectory() as settings_dir:
            settings_path = os.path.join(settings_dir, "visibility.json")
            with patch.object(app, "VISIBILITY_SETTINGS_PATH", settings_path):
                app.save_show_all_custom_alerts(False)
                app.save_hidden_alert_ids({"hidden-alert"})

                self.assertFalse(app.load_show_all_custom_alerts())
                self.assertEqual(app.load_hidden_alert_ids(), {"hidden-alert"})

    def test_category_copy_button_setting_defaults_off_and_can_be_enabled(self):
        alert = {
            "event_type": "Test Warning",
            "severity": "Severe",
            "categories": ["Test Alerts"],
            "geometries": [{"location_name": "Test Region"}],
        }
        with tempfile.TemporaryDirectory() as settings_dir:
            settings_path = os.path.join(settings_dir, "visibility.json")
            with (
                patch.object(app, "VISIBILITY_SETTINGS_PATH", settings_path),
                patch.object(app, "load_custom_alerts", return_value=[]),
            ):
                client = app.app.test_client()
                settings_page = client.get("/settings")
                self.assertFalse(app.load_show_category_copy_buttons())
                self.assertIn(b'name="show_category_copy_buttons" value="1"', settings_page.data)
                self.assertNotIn(
                    b'name="show_category_copy_buttons" value="1" checked',
                    settings_page.data,
                )

                response = client.post(
                    "/settings",
                    data={
                        "action": "set_category_copy_buttons",
                        "show_category_copy_buttons": "1",
                    },
                )
                self.assertEqual(response.status_code, 302)
                self.assertTrue(app.load_show_category_copy_buttons())

                with patch.object(app, "get_web_alerts", return_value=[alert]):
                    enabled_page = client.get("/categories")
                    app.save_show_category_copy_buttons(False)
                    disabled_page = client.get("/categories")

        self.assertIn(b"data-copy-alert", enabled_page.data)
        self.assertNotIn(b"data-copy-alert", disabled_page.data)
        self.assertIn("display_saved=1", response.headers["Location"])

    def test_custom_alert_time_toggle_form_saves_filter_choice(self):
        with (
            patch.object(app, "load_custom_alerts", return_value=[]),
            patch.object(app, "load_show_all_custom_alerts", return_value=True),
            patch.object(app, "load_hidden_alert_ids", return_value=set()),
            patch.object(app, "save_show_all_custom_alerts") as save_show_all,
        ):
            client = app.app.test_client()
            settings_response = client.get("/settings")
            response = client.post(
                "/settings",
                data={
                    "action": "set_custom_time_filter",
                    "show_all_custom_alerts": "0",
                },
            )

        self.assertIn(b'name="show_all_custom_alerts"', settings_response.data)
        self.assertIn(
            b'name="show_all_custom_alerts" value="1" form="settings-form" checked',
            settings_response.data,
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("custom_saved=1", response.headers["Location"])
        save_show_all.assert_called_once_with(False)



if __name__ == "__main__":
    unittest.main()
