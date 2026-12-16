from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

import pytest

import app as central
from file_share_browser import FileShareVerificationRequired, VERIFICATION_MESSAGE


@pytest.fixture()
def client(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    mount.mkdir()
    state = tmp_path / "state"
    monkeypatch.setattr(central, "MOUNT_ROOT", mount.resolve())
    monkeypatch.setattr(central, "STATE_DIR", state.resolve())
    monkeypatch.setattr(central, "SETTINGS_PATH", (state / "settings.json").resolve())
    central.set_embedded_services({})
    central.app.config.update(TESTING=True)
    return central.app.test_client()


def test_index_contains_all_tabs(client):
    response = client.get("/")
    assert response.status_code == 200
    for label in (b"Files", b"HLS", b"YouTube", b"Health & settings"):
        assert label in response.data


def test_index_exposes_uniform_job_controls_and_persistent_logs(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b'url=j.url||j.source_url||""' in response.data
    assert b"bindJobActions(service)" in response.data
    assert b"captureJobUiState(service)" in response.data
    assert b"restoreJobUiState(service)" in response.data
    assert b"qualityHtml(service,j)" in response.data
    assert b"Selected video stream" in response.data
    assert b"Selected audio stream" in response.data
    assert b"setting-youtube-resolution" in response.data
    assert b"preferenceEditorHtml(service,j)" in response.data
    assert b"Open share pages in browser" in response.data


def test_capture_route_serves_fragment_receiver(client):
    response = client.get("/capture")
    assert response.status_code == 200
    assert b"function takeCaptureRequest()" in response.data
    assert b"const pendingCapture=takeCaptureRequest();" in response.data


def test_settings_reject_path_outside_mount(client):
    response = client.post(
        "/api/settings",
        json={"paths": {"files": "/tmp/files", "hls": "/tmp/hls", "youtube": "/tmp/youtube"}},
    )
    assert response.status_code == 400
    assert "inside" in response.get_json()["error"] or "stay" in response.get_json()["error"]


def test_index_has_no_admin_token_prompt(client):
    response = client.get("/")
    assert b"adminToken" not in response.data
    assert b"X-Admin-Token" not in response.data


def test_youtube_preferences_are_persisted_with_paths(client, monkeypatch):
    mount = Path(central.MOUNT_ROOT)
    monkeypatch.setattr(
        central.subprocess,
        "run",
        lambda *args, **kwargs: central.subprocess.CompletedProcess(args[0], 0, "", ""),
    )
    paths = {name: str(mount / name) for name in central.SERVICES}
    preferences = {"resolution": "1440", "codec": "h265", "container": "mkv"}

    response = client.post(
        "/api/settings",
        json={"paths": paths, "youtube_preferences": preferences},
    )

    assert response.status_code == 200
    assert response.get_json()["youtube_preferences"] == preferences
    saved = json.loads(central.SETTINGS_PATH.read_text(encoding="utf-8"))
    assert saved["youtube_preferences"] == preferences
    assert client.get("/api/settings").get_json()["youtube_preferences"] == preferences


def test_proxy_forwards_to_selected_backend(client, monkeypatch):
    seen = {}

    class FakeResponse:
        status_code = 202
        content = b'{"ok":true}'
        headers = {"Content-Type": "application/json"}

    def fake_request(method, url, **kwargs):
        seen.update(method=method, url=url, kwargs=kwargs)
        return FakeResponse()

    monkeypatch.setattr(central.requests, "request", fake_request)
    response = client.post("/backend/hls/api/download", json={"url": "https://example.test/a.m3u8"})
    assert response.status_code == 202
    assert seen["url"] == "http://127.0.0.1:99/api/download"
    assert json.loads(seen["kwargs"]["data"])["url"].endswith(".m3u8")


def test_file_discovery_still_uses_the_embedded_engine_for_regular_links(client, monkeypatch):
    from flask import Flask, request

    engine = Flask("files")

    @engine.post("/api/discover")
    def discover():
        return request.get_json()

    monkeypatch.setattr(central, "embedded_services", {"files": engine})
    payload = {"url": "https://drive.google.com/drive/folders/example", "recursive": True}
    response = client.post("/api/files/discover", json=payload)

    assert response.status_code == 200
    assert response.get_json() == payload


def test_file_share_uses_the_download_button_and_keeps_the_part_filename(client, monkeypatch):
    share = "https://fuckingfast.co/0123456789ab"
    direct = "https://dl.fuckingfast.co/dl/example?token=a%2Bb"
    landing = "https://fuckingfast.co/f/0123456789ab"
    action = f"{landing}/go"
    calls = []

    def host_request(session, method, url, **options):
        calls.append((method.upper(), url))
        assert not options["allow_redirects"]
        response = central.requests.Response()
        response.url = url
        response.status_code = 200
        response.raw = BytesIO()
        if url == share:
            response.status_code = 302
            response.headers["Location"] = landing
        elif url == landing:
            response.raw = BytesIO(b'<button hx-post="/f/0123456789ab/go">Download</button>')
        else:
            assert url == action
            assert options["headers"]["Referer"] == landing
            response.headers["HX-Redirect"] = direct
        return response

    monkeypatch.setattr(central.requests.Session, "request", host_request)
    response = client.post("/api/files/discover", json={"url": f"{share}#Test%20Archive.part04.rar"})

    assert response.status_code == 200
    assert calls == [("GET", share), ("GET", landing), ("POST", action)]
    assert response.get_json()["items"] == [
        {"url": direct, "title": "Test Archive.part04.rar", "filename": "Test Archive.part04.rar"}
    ]


def test_file_share_reports_verification_without_returning_a_download(client, monkeypatch):
    def host_request(session, method, url, **options):
        response = central.requests.Response()
        response.status_code = 403
        response.raw = BytesIO()
        response.headers["CF-Mitigated"] = "challenge"
        return response

    def verify_in_browser(page_url, file_id):
        raise FileShareVerificationRequired(VERIFICATION_MESSAGE)

    monkeypatch.setattr(central.requests.Session, "request", host_request)
    monkeypatch.setattr(central.file_share_browser, "resolve", verify_in_browser)
    response = client.post("/api/files/discover", json={"url": "https://fuckingfast.co/0123456789ab#file.rar"})

    assert response.status_code == 502
    assert response.get_json()["code"] == "file_share_verification"
    assert "Open share pages in browser" in response.get_json()["error"]


def test_file_share_uses_the_browser_after_http_is_blocked(client, monkeypatch):
    share = "https://fuckingfast.co/0123456789ab"
    direct = "https://dl.fuckingfast.co/dl/example"

    def blocked(page_url, file_id):
        raise central.FileShareBrowserRequired()

    def browser_download(page_url, file_id):
        assert page_url == share
        assert file_id == "0123456789ab"
        return direct

    monkeypatch.setattr(central, "resolve_file_share", blocked)
    monkeypatch.setattr(central.file_share_browser, "resolve", browser_download)
    response = client.post("/api/files/discover", json={"url": f"{share}#file.part01.rar"})

    assert response.status_code == 200
    assert response.get_json()["items"][0]["url"] == direct
    assert response.get_json()["items"][0]["filename"] == "file.part01.rar"


def test_directory_browser_stays_below_mount(client, tmp_path):
    mount = Path(central.MOUNT_ROOT)
    (mount / "Videos").mkdir()
    response = client.get("/api/directories", query_string={"path": str(mount)})
    assert response.status_code == 200
    assert response.get_json()["children"][0]["name"] == "Videos"


def test_health_aggregates_all_services(client, monkeypatch):
    def fake_backend(service, path, timeout=None):
        values = {
            "files": {"ok": True, "workers": 2},
            "hls": {"ok": True, "ffmpeg": "/usr/bin/ffmpeg"},
            "youtube": {"ok": False, "yt_dlp_ok": False, "yt_dlp_error": "missing"},
        }
        return values[service], None

    monkeypatch.setattr(central, "backend_json", fake_backend)
    monkeypatch.setattr(central, "command_version", lambda command: {"ok": True, "version": "ffmpeg test", "error": None})
    response = client.get("/api/health")
    payload = response.get_json()
    assert response.status_code == 200
    assert payload["ok"] is False
    assert payload["services"]["files"]["ok"] is True
    assert payload["services"]["youtube"]["ok"] is False


def test_embedded_health_does_not_use_network(client, monkeypatch):
    engine = central.Flask("test-embedded-engine")

    @engine.get("/api/health")
    def embedded_health():
        return {"ok": True, "workers": 2}

    central.set_embedded_services({"files": engine})
    monkeypatch.setattr(central.requests, "get", lambda *args, **kwargs: pytest.fail("network should not be used"))
    payload, error = central.backend_json("files", "api/health")
    assert error is None
    assert payload == {"ok": True, "workers": 2}


def test_resource_summary_contains_pi_metrics(client, monkeypatch):
    monkeypatch.setattr(central, "cpu_usage_percent", lambda sample_seconds=0.1: 37.5)
    monkeypatch.setattr(
        central,
        "network_summary",
        lambda: {
            "rx_bytes": 1000,
            "tx_bytes": 500,
            "received_bytes_per_second": 125.0,
            "sent_bytes_per_second": 50.0,
            "interfaces": [{"name": "eth0", "state": "up"}],
        },
    )
    response = client.get("/api/resources")
    payload = response.get_json()
    assert response.status_code == 200
    assert payload["cpu"]["usage_percent"] == 37.5
    assert "temperature_celsius" in payload["cpu"]
    assert "usage_percent" in payload["memory"]
    assert payload["network"]["interfaces"][0]["name"] == "eth0"
    assert len(payload["storage"]["destinations"]) == 3
    assert payload["process"]["pid"] > 0
