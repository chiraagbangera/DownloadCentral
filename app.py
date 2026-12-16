from __future__ import annotations

import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from flask import Flask, Response, jsonify, render_template, request

from engine_controls import YOUTUBE_DEFAULT_PREFERENCES, normalize_youtube_preferences
from file_share_browser import FileShareVerificationRequired, file_share_browser


APP_NAME = "Download Central"
MOUNT_ROOT = Path(os.environ.get("MOUNT_ROOT", "/mnt")).resolve()
STATE_DIR = Path(os.environ.get("STATE_DIR", "/var/lib/download-central")).resolve()
SETTINGS_PATH = Path(os.environ.get("SETTINGS_PATH", str(STATE_DIR / "settings.json"))).resolve()
ADMIN_HELPER = os.environ.get("ADMIN_HELPER", "/usr/local/sbin/download-central-admin")
REQUEST_TIMEOUT = max(2, int(os.environ.get("BACKEND_TIMEOUT", "15")))
FILE_SHARE_HOSTS = {"fuckingfast.co", "www.fuckingfast.co"}
FILE_SHARE_PATH = re.compile(r"/(?:f/)?([a-zA-Z0-9]{12})/?")
FILE_SHARE_PAGE_LIMIT = 512 * 1024

SERVICES = {
    "files": {
        "name": "File downloader",
        "base_url": os.environ.get("FILES_SERVICE_URL", "http://127.0.0.1:98/"),
        "path_key": "download_root",
        "default_path": "/mnt/Scratch Disk 8TB/Downloads",
    },
    "hls": {
        "name": "HLS downloader",
        "base_url": os.environ.get("HLS_SERVICE_URL", "http://127.0.0.1:99/"),
        "path_key": "download_dir",
        "default_path": "/mnt/Videos/HLS Videos",
    },
    "youtube": {
        "name": "YouTube downloader",
        "base_url": os.environ.get("YOUTUBE_SERVICE_URL", "http://127.0.0.1:100/"),
        "path_key": "download_dir",
        "default_path": "/mnt/Videos/Youtube Videos",
    },
}

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}

app = Flask(__name__)
settings_lock = threading.RLock()
update_lock = threading.Lock()
update_jobs: dict[str, dict] = {}
embedded_services: dict[str, Flask] = {}
resource_lock = threading.Lock()
last_network_sample: tuple[float, dict[str, int]] | None = None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None


def cpu_times() -> tuple[int, int] | None:
    payload = read_text(Path("/proc/stat"))
    if not payload:
        return None
    first_line = payload.splitlines()[0].split()
    if not first_line or first_line[0] != "cpu":
        return None
    try:
        values = [int(value) for value in first_line[1:]]
    except ValueError:
        return None
    if len(values) < 4:
        return None
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


def cpu_usage_percent(sample_seconds: float = 0.1) -> float | None:
    before = cpu_times()
    if before is None:
        return None
    time.sleep(sample_seconds)
    after = cpu_times()
    if after is None:
        return None
    total_delta = after[0] - before[0]
    idle_delta = after[1] - before[1]
    if total_delta <= 0:
        return None
    return round(max(0.0, min(100.0, 100.0 * (total_delta - idle_delta) / total_delta)), 1)


def cpu_temperature() -> tuple[float | None, str | None]:
    readings: list[tuple[float, str]] = []
    thermal_root = Path("/sys/class/thermal")
    try:
        zones = sorted(thermal_root.glob("thermal_zone*"))
    except OSError:
        zones = []
    for zone in zones:
        raw = read_text(zone / "temp")
        if raw is None:
            continue
        try:
            value = float(raw)
        except ValueError:
            continue
        if abs(value) >= 1000:
            value /= 1000.0
        label = read_text(zone / "type") or zone.name
        if -20 <= value <= 150:
            readings.append((value, label))
    if not readings:
        return None, None
    preferred = [item for item in readings if any(token in item[1].lower() for token in ("cpu", "soc", "bcm"))]
    value, label = max(preferred or readings, key=lambda item: item[0])
    return round(value, 1), label


def memory_summary() -> dict[str, int | float | None]:
    values: dict[str, int] = {}
    payload = read_text(Path("/proc/meminfo"))
    if payload:
        for line in payload.splitlines():
            if ":" not in line:
                continue
            key, raw = line.split(":", 1)
            parts = raw.strip().split()
            try:
                amount = int(parts[0])
            except (IndexError, ValueError):
                continue
            values[key] = amount * 1024 if len(parts) > 1 and parts[1].lower() == "kb" else amount
    total = values.get("MemTotal")
    available = values.get("MemAvailable", values.get("MemFree"))
    used = total - available if total is not None and available is not None else None
    swap_total = values.get("SwapTotal")
    swap_free = values.get("SwapFree")
    swap_used = swap_total - swap_free if swap_total is not None and swap_free is not None else None
    return {
        "total_bytes": total,
        "available_bytes": available,
        "used_bytes": used,
        "usage_percent": round(used * 100 / total, 1) if used is not None and total else None,
        "swap_total_bytes": swap_total,
        "swap_used_bytes": swap_used,
    }


def network_counters() -> tuple[dict[str, int], list[dict[str, object]]]:
    totals = {key: 0 for key in ("rx_bytes", "rx_packets", "rx_errors", "rx_dropped", "tx_bytes", "tx_packets", "tx_errors", "tx_dropped")}
    interfaces: list[dict[str, object]] = []
    payload = read_text(Path("/proc/net/dev"))
    if not payload:
        return totals, interfaces
    for line in payload.splitlines()[2:]:
        if ":" not in line:
            continue
        name, raw = line.split(":", 1)
        name = name.strip()
        if name == "lo":
            continue
        fields = raw.split()
        if len(fields) < 16:
            continue
        try:
            values = [int(value) for value in fields]
        except ValueError:
            continue
        counters = {
            "rx_bytes": values[0], "rx_packets": values[1], "rx_errors": values[2], "rx_dropped": values[3],
            "tx_bytes": values[8], "tx_packets": values[9], "tx_errors": values[10], "tx_dropped": values[11],
        }
        for key, value in counters.items():
            totals[key] += value
        state = read_text(Path("/sys/class/net") / name / "operstate")
        interfaces.append({"name": name, "state": state or "unknown", **counters})
    return totals, interfaces


def network_summary() -> dict[str, object]:
    global last_network_sample
    counters, interfaces = network_counters()
    now = time.monotonic()
    received_per_second = None
    sent_per_second = None
    sample_seconds = None
    with resource_lock:
        if last_network_sample is not None:
            previous_time, previous = last_network_sample
            sample_seconds = now - previous_time
            if sample_seconds > 0:
                received_per_second = max(0, counters["rx_bytes"] - previous["rx_bytes"]) / sample_seconds
                sent_per_second = max(0, counters["tx_bytes"] - previous["tx_bytes"]) / sample_seconds
        last_network_sample = now, dict(counters)
    return {
        **counters,
        "received_bytes_per_second": round(received_per_second, 1) if received_per_second is not None else None,
        "sent_bytes_per_second": round(sent_per_second, 1) if sent_per_second is not None else None,
        "sample_seconds": round(sample_seconds, 2) if sample_seconds is not None else None,
        "interfaces": interfaces,
    }


def filesystem_summary(path: Path, label: str) -> dict[str, object]:
    result: dict[str, object] = {"label": label, "path": str(path), "available": False}
    try:
        if not path.exists() or not path.is_dir():
            return result
        usage = shutil.disk_usage(path)
        result.update({
            "available": True,
            "writable": os.access(path, os.W_OK),
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "usage_percent": round(usage.used * 100 / usage.total, 1) if usage.total else None,
        })
    except OSError as error:
        result["error"] = str(error)
    return result


def uptime_seconds() -> float | None:
    payload = read_text(Path("/proc/uptime"))
    if not payload:
        return None
    try:
        return round(float(payload.split()[0]), 1)
    except (IndexError, ValueError):
        return None


def process_summary() -> dict[str, int | None]:
    rss_bytes = None
    os_threads = None
    payload = read_text(Path("/proc/self/status"))
    if payload:
        for line in payload.splitlines():
            if line.startswith("VmRSS:"):
                try:
                    rss_bytes = int(line.split()[1]) * 1024
                except (IndexError, ValueError):
                    pass
            elif line.startswith("Threads:"):
                try:
                    os_threads = int(line.split()[1])
                except (IndexError, ValueError):
                    pass
    return {"pid": os.getpid(), "rss_bytes": rss_bytes, "threads": os_threads or threading.active_count()}


def resource_summary() -> dict[str, object]:
    try:
        load_average = [round(value, 2) for value in os.getloadavg()]
    except OSError:
        load_average = []
    temperature, temperature_source = cpu_temperature()
    settings = read_settings()
    destinations = [filesystem_summary(Path(settings[name]), SERVICES[name]["name"]) for name in SERVICES]
    return {
        "checked_at": utc_now(),
        "system": {
            "hostname": platform.node(),
            "kernel": platform.release(),
            "architecture": platform.machine(),
            "uptime_seconds": uptime_seconds(),
        },
        "cpu": {
            "usage_percent": cpu_usage_percent(),
            "temperature_celsius": temperature,
            "temperature_source": temperature_source,
            "logical_cores": os.cpu_count(),
            "load_average": load_average,
        },
        "memory": memory_summary(),
        "network": network_summary(),
        "storage": {
            "system": filesystem_summary(Path("/"), "Pi system"),
            "temporary": filesystem_summary(Path("/var/tmp"), "Pi temporary"),
            "destinations": destinations,
        },
        "process": process_summary(),
    }


def default_settings() -> dict[str, str]:
    return {name: str(definition["default_path"]) for name, definition in SERVICES.items()}


def read_settings_document() -> dict[str, object]:
    try:
        payload = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def read_settings() -> dict[str, str]:
    result = default_settings()
    payload = read_settings_document()
    for name in SERVICES:
        if isinstance(payload.get(name), str):
            result[name] = payload[name]
    return result


def read_youtube_preferences() -> dict[str, str]:
    try:
        return normalize_youtube_preferences(read_settings_document().get("youtube_preferences"))
    except ValueError:
        return dict(YOUTUBE_DEFAULT_PREFERENCES)


def path_inside_mount(value: object) -> Path:
    raw = str(value or "").strip()
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError("Choose a folder inside /mnt.")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise ValueError("Download folders must be absolute paths inside /mnt.")
    resolved = candidate.resolve(strict=False)
    try:
        resolved.relative_to(MOUNT_ROOT)
    except ValueError as error:
        raise ValueError(f"Download folders must stay inside {MOUNT_ROOT}.") from error
    if resolved == MOUNT_ROOT:
        raise ValueError("Choose a folder below /mnt, not /mnt itself.")
    return resolved


def write_settings(settings: dict[str, object]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temporary = SETTINGS_PATH.with_suffix(f".{secrets.token_hex(4)}.tmp")
    temporary.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, SETTINGS_PATH)


def backend_url(service: str, path: str = "") -> str:
    base = str(SERVICES[service]["base_url"]).rstrip("/") + "/"
    return urljoin(base, path.lstrip("/"))


def set_embedded_services(services: dict[str, Flask]) -> None:
    """Use downloader apps mounted in this WSGI process instead of HTTP ports."""
    embedded_services.clear()
    embedded_services.update(services)


def backend_json(service: str, path: str, timeout: int | None = None) -> tuple[dict | None, str | None]:
    embedded = embedded_services.get(service)
    if embedded is not None:
        try:
            with embedded.test_client() as client:
                response = client.get("/" + path.lstrip("/"), headers={"Accept": "application/json"})
                if response.status_code >= 400:
                    return None, f"Embedded service returned HTTP {response.status_code}"
                value = response.get_json(silent=True)
                return (value if isinstance(value, dict) else {"data": value}), None
        except Exception as error:
            return None, str(error)
    try:
        response = requests.get(
            backend_url(service, path),
            timeout=timeout or REQUEST_TIMEOUT,
            headers={"Accept": "application/json"},
        )
        response.raise_for_status()
        value = response.json()
        return (value if isinstance(value, dict) else {"data": value}), None
    except (requests.RequestException, ValueError) as error:
        return None, str(error)


def command_version(command: list[str]) -> dict[str, object]:
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
        lines = (completed.stdout or completed.stderr).strip().splitlines()
        return {
            "ok": completed.returncode == 0,
            "version": lines[0] if lines else None,
            "error": None if completed.returncode == 0 else (lines[-1] if lines else f"Exit {completed.returncode}"),
        }
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"ok": False, "version": None, "error": str(error)}


@app.get("/")
@app.get("/capture")
def index():
    return render_template(
        "index.html",
        app_name=APP_NAME,
        mount_root=str(MOUNT_ROOT),
    )


@app.route("/backend/<service>/", defaults={"path": ""}, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
@app.route("/backend/<service>/<path:path>", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
def proxy_backend(service: str, path: str):
    if service not in SERVICES:
        return jsonify({"error": "Unknown downloader service."}), 404
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() not in HOP_BY_HOP_HEADERS | {"host", "content-length"}
    }
    try:
        upstream = requests.request(
            request.method,
            backend_url(service, path),
            params=request.args,
            data=request.get_data(),
            headers=headers,
            allow_redirects=False,
            timeout=300 if path == "api/discover" else REQUEST_TIMEOUT,
        )
    except requests.RequestException as error:
        return jsonify({"error": f"{SERVICES[service]['name']} is unavailable: {error}"}), 502

    response_headers = [
        (key, value)
        for key, value in upstream.headers.items()
        if key.lower() not in HOP_BY_HOP_HEADERS | {"content-length", "content-encoding"}
    ]
    return Response(upstream.content, status=upstream.status_code, headers=response_headers)


def file_share_download_url(page_url: str, href: str) -> str | None:
    try:
        candidate = urlsplit(urljoin(page_url, href.strip()))
    except ValueError:
        return None
    if (
        candidate.scheme == "https"
        and candidate.netloc.lower() in FILE_SHARE_HOSTS | {"dl.fuckingfast.co"}
        and candidate.path.startswith("/dl/")
        and len(candidate.path) > len("/dl/")
    ):
        return candidate._replace(fragment="").geturl()
    return None


class FileShareBrowserRequired(ValueError):
    pass


def check_file_share_response(response: requests.Response) -> None:
    if response.headers.get("CF-Mitigated", "").lower() == "challenge" or response.status_code == 403:
        raise FileShareBrowserRequired("The file host blocked the HTTP request.")
    response.raise_for_status()


def resolve_file_share(page_url: str, file_id: str) -> str:
    with requests.Session() as session:
        for _ in range(3):
            with session.get(page_url, timeout=REQUEST_TIMEOUT, allow_redirects=False, stream=True) as response:
                check_file_share_response(response)
                if not response.is_redirect:
                    html = bytearray()
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        html.extend(chunk)
                        if len(html) > FILE_SHARE_PAGE_LIMIT:
                            raise ValueError("The file host returned a page that is too large to inspect.")
                    break
                location = response.headers["Location"]
                direct_url = file_share_download_url(page_url, location)
                if direct_url:
                    return direct_url
                next_page = urlsplit(urljoin(page_url, location))
                match = FILE_SHARE_PATH.fullmatch(next_page.path)
                if (
                    next_page.scheme != "https"
                    or next_page.netloc.lower() not in FILE_SHARE_HOSTS
                    or not match
                    or match[1] != file_id
                ):
                    raise ValueError("The file host redirected outside the share page.")
                page_url = next_page._replace(fragment="").geturl()
        else:
            raise ValueError("The file host redirected too many times.")

        page = BeautifulSoup(bytes(html), "html.parser")
        for link in page.select("a[href]"):
            direct_url = file_share_download_url(page_url, link["href"])
            if direct_url:
                return direct_url
        for match in re.finditer(rb"window\.open\(\s*(['\"])([^'\"]+)\1", html):
            direct_url = file_share_download_url(page_url, match[2].decode("utf-8", errors="replace"))
            if direct_url:
                return direct_url

        for method in ("post", "get"):
            attribute = f"hx-{method}"
            for button in page.select(f"[{attribute}], [data-{attribute}]"):
                href = button.get(attribute) or button.get(f"data-{attribute}", "")
                action = urlsplit(urljoin(page_url, href))
                if (
                    action.scheme != "https"
                    or action.netloc != urlsplit(page_url).netloc
                    or action.path != f"/f/{file_id}/go"
                ):
                    continue
                headers = {"HX-Request": "true", "HX-Current-URL": page_url, "Referer": page_url}
                if method == "post":
                    headers["Origin"] = f"{action.scheme}://{action.netloc}"
                with session.request(
                    method, action.geturl(), headers=headers, timeout=REQUEST_TIMEOUT,
                    allow_redirects=False, stream=True,
                ) as response:
                    check_file_share_response(response)
                    location = response.headers.get("HX-Redirect") or response.headers.get("Location", "")
                    direct_url = file_share_download_url(page_url, location)
                    if direct_url:
                        return direct_url
                break

    raise FileShareBrowserRequired("The share page did not return a direct download link.")


@app.post("/api/files/discover")
def discover_file():
    payload = request.get_json(silent=True)
    url = payload.get("url") if isinstance(payload, dict) else None
    if not isinstance(url, str):
        return jsonify({"error": "Enter a valid HTTP or HTTPS address."}), 400
    try:
        source = urlsplit(url.strip())
    except ValueError:
        return jsonify({"error": "Enter a valid HTTP or HTTPS address."}), 400
    share = FILE_SHARE_PATH.fullmatch(source.path)
    if share and source.scheme in {"http", "https"} and source.netloc.lower() in FILE_SHARE_HOSTS:
        page_url = source._replace(scheme="https", fragment="").geturl()
        try:
            try:
                direct_url = resolve_file_share(page_url, share[1])
            except FileShareBrowserRequired:
                browser_url = file_share_browser.resolve(page_url, share[1])
                direct_url = file_share_download_url(page_url, browser_url)
                if direct_url is None:
                    raise ValueError("The Download button returned an invalid file URL.")
        except FileShareVerificationRequired as error:
            return jsonify({"error": str(error), "code": "file_share_verification"}), 502
        except ValueError as error:
            return jsonify({"error": str(error)}), 502
        except (requests.RequestException, OSError) as error:
            return jsonify({"error": f"Could not read the file share: {error}"}), 502
        filename = unquote(source.fragment).strip()
        return jsonify({"items": [{"url": direct_url, "title": filename or share[1], "filename": filename}]})

    engine = embedded_services.get("files")
    if engine is not None:
        with engine.test_client() as client:
            return client.post("/api/discover", json=payload)
    return proxy_backend("files", "api/discover")


@app.get("/api/settings")
def get_settings():
    return jsonify({
        "mount_root": str(MOUNT_ROOT),
        "paths": read_settings(),
        "youtube_preferences": read_youtube_preferences(),
    })


@app.post("/api/settings")
def save_settings():
    payload = request.get_json(silent=True) or {}
    paths = payload.get("paths")
    if not isinstance(paths, dict):
        return jsonify({"error": "A paths object is required."}), 400
    try:
        normalized = {name: str(path_inside_mount(paths.get(name))) for name in SERVICES}
        youtube_preferences = normalize_youtube_preferences(
            payload.get("youtube_preferences"),
            read_youtube_preferences(),
        )
    except ValueError as error:
        return jsonify({"error": str(error)}), 400

    for value in normalized.values():
        path = Path(value)
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            # A root-owned share may be usable after the privileged helper restarts
            # services; preserve the exact error from that helper if it is not.
            pass
    with settings_lock:
        try:
            write_settings({**normalized, "youtube_preferences": youtube_preferences})
            completed = subprocess.run(
                ["sudo", "-n", ADMIN_HELPER, "apply-settings"],
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return jsonify({"error": f"Settings were saved but could not be applied: {error}"}), 500
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout).strip() or f"Helper exited with {completed.returncode}"
        return jsonify({"error": f"Settings were saved but could not be applied: {message}"}), 500
    return jsonify({
        "ok": True,
        "paths": normalized,
        "youtube_preferences": youtube_preferences,
        "message": "Settings saved; Download Central is restarting.",
    })


@app.get("/api/directories")
def list_mount_directories():
    raw = request.args.get("path", str(MOUNT_ROOT))
    try:
        current = MOUNT_ROOT if raw in {"", str(MOUNT_ROOT)} else path_inside_mount(raw)
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    if not current.is_dir():
        return jsonify({"error": "That folder is not currently mounted or does not exist."}), 404
    children = []
    try:
        for child in current.iterdir():
            try:
                if child.is_dir() and not child.name.startswith("."):
                    resolved = child.resolve()
                    resolved.relative_to(MOUNT_ROOT)
                    children.append({"name": child.name, "path": str(resolved), "writable": os.access(resolved, os.W_OK)})
            except (OSError, ValueError):
                continue
    except PermissionError:
        return jsonify({"error": "That folder cannot be read by Download Central."}), 403
    children.sort(key=lambda item: item["name"].lower())
    parent = current.parent if current != MOUNT_ROOT else None
    return jsonify({
        "current": str(current),
        "parent": str(parent) if parent and parent.is_relative_to(MOUNT_ROOT) else None,
        "children": children,
    })


@app.get("/api/health")
def aggregate_health():
    settings = read_settings()
    services = {}
    for name, definition in SERVICES.items():
        health, error = backend_json(name, "api/health")
        services[name] = {
            "name": definition["name"],
            "ok": bool(health and health.get("ok")),
            "reachable": health is not None,
            "error": error,
            "health": health,
            "configured_path": settings[name],
        }
    yt_health = (services["youtube"].get("health") or {})
    ytdlp = {
        "ok": bool(yt_health.get("yt_dlp_ok")),
        "version": yt_health.get("yt_dlp_version"),
        "path": yt_health.get("yt_dlp"),
        "error": yt_health.get("yt_dlp_error"),
    }
    hls_health = services["hls"].get("health") or {}
    ffmpeg_path = str(hls_health.get("ffmpeg") or "/usr/bin/ffmpeg")
    ffmpeg = command_version([ffmpeg_path, "-version"])
    return jsonify({
        "ok": all(item["ok"] for item in services.values()),
        "checked_at": utc_now(),
        "central": {"ok": True, "version": "1.0.0", "port": request.host.split(":")[-1] if ":" in request.host else None},
        "services": services,
        "tools": {"yt_dlp": ytdlp, "ffmpeg": ffmpeg},
    })


@app.get("/api/resources")
def resources():
    return jsonify(resource_summary())


def set_update_job(job_id: str, **values: object) -> None:
    with update_lock:
        if job_id in update_jobs:
            update_jobs[job_id].update(values)


def run_update(job_id: str, tool: str) -> None:
    set_update_job(job_id, status="running", started_at=utc_now(), message=f"Updating {tool}…")
    try:
        if tool == "yt-dlp":
            health, _ = backend_json("youtube", "api/health")
            binary = Path(str((health or {}).get("yt_dlp") or "/opt/pi-ytdlp-web/.venv/bin/yt-dlp"))
            python = binary.with_name("python")
            command = [str(python), "-m", "pip", "install", "--upgrade", "yt-dlp"]
        elif tool == "ffmpeg":
            command = ["sudo", "-n", ADMIN_HELPER, "update-ffmpeg"]
        else:
            raise ValueError("Unsupported tool update.")
        completed = subprocess.run(command, capture_output=True, text=True, timeout=900, check=False)
        output = "\n".join(part.strip() for part in (completed.stdout, completed.stderr) if part.strip())
        if completed.returncode != 0:
            raise RuntimeError(output or f"Updater exited with {completed.returncode}")
        set_update_job(job_id, status="completed", finished_at=utc_now(), message=f"{tool} updated successfully.", output=output[-12000:])
    except Exception as error:
        set_update_job(job_id, status="failed", finished_at=utc_now(), message=str(error), output="")


@app.post("/api/tools/<tool>/update")
def update_tool(tool: str):
    if tool not in {"yt-dlp", "ffmpeg"}:
        return jsonify({"error": "Only yt-dlp and ffmpeg can be updated."}), 404
    with update_lock:
        if any(job["status"] in {"queued", "running"} for job in update_jobs.values()):
            return jsonify({"error": "Another tool update is already running."}), 409
        job_id = secrets.token_hex(6)
        update_jobs[job_id] = {"id": job_id, "tool": tool, "status": "queued", "created_at": utc_now(), "message": "Queued", "output": ""}
    threading.Thread(target=run_update, args=(job_id, tool), daemon=True, name=f"update-{tool}").start()
    return jsonify({"ok": True, "job": update_jobs[job_id]}), 202


@app.get("/api/tools/updates/<job_id>")
def update_status(job_id: str):
    with update_lock:
        job = update_jobs.get(job_id)
        if not job:
            return jsonify({"error": "Update job not found."}), 404
        return jsonify(dict(job))


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "service": APP_NAME}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "100")), threaded=True)
