#!/usr/bin/env python3
"""Zero-dependency local LAN proxy and PWA server for Roku TVs via ECP."""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ALLOWED_KEYS = frozenset(
    {
        "VolumeUp",
        "VolumeDown",
        "VolumeMute",
        "PowerOff",
        "PowerOn",
        "Home",
        "Back",
        "Up",
        "Down",
        "Left",
        "Right",
        "Select",
        "ChannelUp",
        "ChannelDown",
        "Play",
        "Info",
    }
)

SAFE_NUMBER_RE = re.compile(r"^[0-9A-Za-z._-]{1,32}$")
SSDP_ADDR = ("239.255.255.250", 1900)
SSDP_REQUEST = (
    "M-SEARCH * HTTP/1.1\r\n"
    "Host: 239.255.255.250:1900\r\n"
    'Man: "ssdp:discover"\r\n'
    "ST: roku:ecp\r\n"
    "MX: 2\r\n"
    "\r\n"
).encode("ascii")


def discover_roku_ip(timeout: float = 2.5) -> str | None:
    """Discover a Roku TV on the local network via SSDP (ST: roku:ecp)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.settimeout(timeout)
        sock.sendto(SSDP_REQUEST, SSDP_ADDR)
        while True:
            data, _ = sock.recvfrom(4096)
            text = data.decode("utf-8", errors="ignore")
            match = re.search(r"(?im)^LOCATION:\s*https?://([^:/\s]+)", text)
            if match:
                return match.group(1)
    except OSError:
        return None
    finally:
        sock.close()


def load_channels(path: Path) -> list[dict[str, Any]]:
    """Load channel definitions from channels.json."""
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("channels", [])
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    return [item for item in items if isinstance(item, dict) and "number" in item]


ROKU_WEB = "https://app.roku.com"
LIVE_PAGE_FALLBACK = "w.xWvaD8v8B1HPbvLeY9pWCq4VZGGwoktG5NA1w1WgCVYNBL8D2M"
PROGRAM_CACHE_SECONDS = 90
_program_cache_lock = threading.Lock()
_program_cache: dict[str, Any] = {"at": 0.0, "by_id": {}}


def find_channel(channels: list[dict[str, Any]], number: str) -> dict[str, Any] | None:
    """Find a channel entry by its fixed custom number."""
    target = str(number).strip()
    for entry in channels:
        if str(entry.get("number", "")).strip() == target:
            return entry
    return None


def _format_until(end: float) -> str:
    stamp = datetime.fromtimestamp(end)
    hour = stamp.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{stamp.strftime('%M %p').lower()}"


def program_from_live_item(item: dict[str, Any], now: float) -> dict[str, str] | None:
    """Pick the program airing now on one Live TV listing."""
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    meta = content.get("meta") if isinstance(content.get("meta"), dict) else {}
    content_id = str(meta.get("id") or "").strip()
    if not content_id:
        return None

    features = item.get("features") if isinstance(item.get("features"), dict) else {}
    schedule = features.get("linearSchedule") if isinstance(features.get("linearSchedule"), list) else []
    chosen: dict[str, Any] | None = None
    for entry in schedule:
        if not isinstance(entry, dict):
            continue
        start = entry.get("start")
        end = entry.get("end")
        if isinstance(start, (int, float)) and isinstance(end, (int, float)) and start <= now < end:
            chosen = entry
            break
    if chosen is None:
        for entry in schedule:
            if isinstance(entry, dict):
                chosen = entry
                break
    if chosen is None:
        return None

    program_content = chosen.get("content") if isinstance(chosen.get("content"), dict) else {}
    title = str(program_content.get("title") or "").strip()
    if not title:
        return None
    end = chosen.get("end")
    until = _format_until(float(end)) if isinstance(end, (int, float)) else ""
    line = f"{title}  ·  until {until}" if until else title
    return {"contentId": content_id, "title": title, "until": until, "line": line}


def index_live_page(page: dict[str, Any], now: float) -> dict[str, dict[str, str]]:
    """Map a Roku livefeed id to the program on now."""
    found: dict[str, dict[str, str]] = {}
    collections = page.get("collections") if isinstance(page.get("collections"), list) else []
    for collection in collections:
        if not isinstance(collection, dict):
            continue
        view = collection.get("view") if isinstance(collection.get("view"), list) else []
        for item in view:
            if not isinstance(item, dict):
                continue
            program = program_from_live_item(item, now)
            if program is None:
                continue
            found.setdefault(program["contentId"], program)
    return found


def _live_page_id(menu: dict[str, Any]) -> str:
    def walk(node: Any) -> str | None:
        if isinstance(node, dict):
            meta = node.get("meta") if isinstance(node.get("meta"), dict) else {}
            if node.get("title") == "Live TV" and meta.get("type") == "page" and meta.get("id"):
                return str(meta["id"])
            for child in node.get("view") or []:
                found = walk(child)
                if found:
                    return found
        elif isinstance(node, list):
            for child in node:
                found = walk(child)
                if found:
                    return found
        return None

    return walk(menu) or LIVE_PAGE_FALLBACK


def _roku_web_json(opener: urllib.request.OpenerDirector, url: str, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": "roku-simple-remote"})
    with opener.open(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise RokuECPError("Roku live guide returned an unexpected response")
    return payload


def fetch_live_program_index(now: float | None = None) -> dict[str, dict[str, str]]:
    """Download the home-screen Live TV page and index the current program on each channel."""
    moment = time.time() if now is None else now
    with _program_cache_lock:
        cached_at = float(_program_cache["at"])
        cached = _program_cache["by_id"]
        if cached and moment - cached_at < PROGRAM_CACHE_SECONDS:
            return cached

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    try:
        _roku_web_json(opener, f"{ROKU_WEB}/api/v2/init", 15)
        menu = _roku_web_json(opener, f"{ROKU_WEB}/api/v1/navigation/menu", 15)
        page_id = urllib.parse.quote(_live_page_id(menu), safe=".")
        page = _roku_web_json(
            opener,
            f"{ROKU_WEB}/api/v2/homescreen/pages/{page_id}/rendered?limit=40",
            30,
        )
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RokuECPError(f"Could not read the Roku live guide: {exc}") from exc

    indexed = index_live_page(page, moment)
    with _program_cache_lock:
        _program_cache["at"] = moment
        _program_cache["by_id"] = indexed
    return indexed


def programs_for_channels(channels: list[dict[str, Any]], now: float | None = None) -> list[dict[str, str]]:
    """Current program line for each configured streaming channel."""
    by_id = fetch_live_program_index(now)
    programs: list[dict[str, str]] = []
    for entry in channels:
        content_id = str(entry.get("contentId") or "").strip()
        program = by_id.get(content_id)
        if program is None:
            continue
        programs.append(
            {
                "number": str(entry.get("number", "")).strip(),
                "name": str(entry.get("name") or ""),
                "title": program["title"],
                "until": program["until"],
                "line": program["line"],
            }
        )
    return programs


class RokuECPError(RuntimeError):
    """Raised when a Roku ECP request fails."""


class RokuClient:
    """Talks to a real Roku TV over ECP on port 8060."""

    def __init__(self, ip: str, port: int = 8060, timeout: float = 3.0) -> None:
        self.ip = ip
        self.port = port
        self.timeout = timeout
        self.base_url = f"http://{ip}:{port}"
        self.demo = False

    def _request(self, method: str, path: str) -> bytes:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(url, data=b"" if method == "POST" else None, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RokuECPError(f"Roku ECP {method} {path} failed: {exc}") from exc

    def tune_dtv(self, channel: str) -> dict[str, Any]:
        q = urllib.parse.urlencode({"ch": channel, "chan": channel, "lcn": channel})
        path = f"/launch/tvinput.dtv?{q}"
        self._request("POST", path)
        return {"action": "tune_dtv", "channel": channel, "path": path}

    def launch_app(
        self,
        app_id: str,
        content_id: str | None = None,
        media_type: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {}
        if content_id:
            params["contentId"] = str(content_id)
        if media_type:
            params["mediaType"] = str(media_type)
        suffix = f"?{urllib.parse.urlencode(params)}" if params else ""
        path = f"/launch/{urllib.parse.quote(str(app_id), safe='')}{suffix}"
        self._request("POST", path)
        return {"action": "launch_app", "appId": str(app_id), "path": path}

    def keypress(self, key: str) -> dict[str, Any]:
        path = f"/keypress/{urllib.parse.quote(key, safe='')}"
        self._request("POST", path)
        return {"action": "keypress", "key": key, "path": path}

    def _get_xml(self, path: str) -> ET.Element | None:
        try:
            raw = self._request("GET", path)
            return ET.fromstring(raw)
        except (RokuECPError, ET.ParseError):
            return None

    def get_status(self) -> dict[str, Any]:
        active_app_xml = self._get_xml("/query/active-app")
        tv_chan_xml = self._get_xml("/query/tv-active-channel")
        audio_xml = self._get_xml("/query/audio-device")

        app_name: str | None = None
        app_id: str | None = None
        if active_app_xml is not None:
            app_el = active_app_xml.find("app")
            if app_el is not None:
                app_name = (app_el.text or "").strip() or None
                app_id = app_el.attrib.get("id")

        channel_number: str | None = None
        channel_name: str | None = None
        program_title: str | None = None
        if tv_chan_xml is not None:
            ch_el = tv_chan_xml.find("channel")
            if ch_el is not None:
                channel_number = (ch_el.findtext("number") or "").strip() or None
                channel_name = (ch_el.findtext("name") or "").strip() or None
                program_title = (ch_el.findtext("program-title") or "").strip() or None

        volume: int | None = None
        muted: bool | None = None
        if audio_xml is not None:
            vol_text = (audio_xml.findtext("volume") or "").strip()
            if vol_text.isdigit():
                volume = int(vol_text)
            mute_text = (
                audio_xml.findtext("muted")
                or audio_xml.findtext("mute")
                or ""
            ).strip().lower()
            if mute_text in ("true", "false"):
                muted = mute_text == "true"

        if app_id == "tvinput.dtv" or (channel_number and (app_name or "").lower().startswith("live tv")):
            parts = [p for p in [f"Ch {channel_number}" if channel_number else None, channel_name] if p]
            now_playing = " · ".join(parts) if parts else (app_name or "Live TV")
            if program_title:
                now_playing = f"{now_playing} — {program_title}"
        else:
            now_playing = app_name or (f"Ch {channel_number}" if channel_number else "Unknown")

        reachable = active_app_xml is not None or tv_chan_xml is not None
        return {
            "reachable": reachable,
            "nowPlaying": now_playing if reachable else "TV Unreachable",
            "channelNumber": channel_number,
            "channelName": channel_name,
            "appName": app_name,
            "volume": volume,
            "muted": muted,
            "power": "on" if reachable else "unknown",
            "demo": False,
            "rokuIp": self.ip,
        }

    def discover_lineup(self) -> dict[str, Any]:
        tv_channels: list[dict[str, Any]] = []
        apps: list[dict[str, Any]] = []

        tv_xml = self._get_xml("/query/tv-channels")
        if tv_xml is not None:
            for ch in tv_xml.findall("channel"):
                tv_channels.append(
                    {
                        "number": (ch.findtext("number") or "").strip(),
                        "name": (ch.findtext("name") or "").strip(),
                        "type": (ch.findtext("type") or "").strip(),
                        "userHidden": (ch.findtext("user-hidden") or "").strip().lower() == "true",
                    }
                )

        apps_xml = self._get_xml("/query/apps")
        if apps_xml is not None:
            for app in apps_xml.findall("app"):
                apps.append(
                    {
                        "id": app.attrib.get("id", ""),
                        "name": (app.text or "").strip(),
                        "type": app.attrib.get("type", ""),
                        "version": app.attrib.get("version", ""),
                    }
                )

        return {"rokuIp": self.ip, "demo": False, "tvChannels": tv_channels, "apps": apps}


class DemoRokuClient:
    """In-memory simulated Roku TV for testing without hardware."""

    DEMO_CHANNELS = {
        "2.1": "PBS",
        "4.1": "CBS",
        "5.1": "ABC",
        "7.1": "NBC",
        "25.1": "FOX",
    }
    DEMO_APPS = {
        "23353": "PBS",
        "12": "Netflix",
        "837": "YouTube",
    }

    def __init__(self) -> None:
        self.demo = True
        self.ip = "demo"
        self._lock = threading.Lock()
        self._channel_number: str | None = "2.1"
        self._channel_name: str | None = "PBS"
        self._app_name: str = "Live TV"
        self._volume: int = 35
        self._muted: bool = False
        self._power: str = "on"

    def tune_dtv(self, channel: str) -> dict[str, Any]:
        with self._lock:
            self._power = "on"
            self._app_name = "Live TV"
            self._channel_number = str(channel)
            self._channel_name = self.DEMO_CHANNELS.get(str(channel), f"Channel {channel}")
        return {"action": "tune_dtv", "channel": str(channel)}

    def launch_app(
        self,
        app_id: str,
        content_id: str | None = None,
        media_type: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._power = "on"
            self._channel_number = None
            self._channel_name = None
            self._app_name = self.DEMO_APPS.get(str(app_id), f"App {app_id}")
        return {"action": "launch_app", "appId": str(app_id)}

    def keypress(self, key: str) -> dict[str, Any]:
        with self._lock:
            if key == "VolumeUp":
                self._muted = False
                self._volume = min(100, self._volume + 2)
            elif key == "VolumeDown":
                self._muted = False
                self._volume = max(0, self._volume - 2)
            elif key == "VolumeMute":
                self._muted = not self._muted
            elif key == "PowerOff":
                self._power = "off"
            elif key == "PowerOn":
                self._power = "on"
            elif key == "Home":
                self._power = "on"
                self._app_name = "Home"
                self._channel_number = None
                self._channel_name = None
            elif key in ("ChannelUp", "ChannelDown"):
                keys = list(self.DEMO_CHANNELS.keys())
                idx = keys.index(self._channel_number) if self._channel_number in keys else 0
                idx = (idx + (1 if key == "ChannelUp" else -1)) % len(keys)
                self._channel_number = keys[idx]
                self._channel_name = self.DEMO_CHANNELS[self._channel_number]
                self._app_name = "Live TV"
                self._power = "on"
        return {"action": "keypress", "key": key}

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            if self._power == "off":
                now_playing = "TV Off (Demo)"
            elif self._app_name == "Live TV" and self._channel_number:
                now_playing = f"Ch {self._channel_number} · {self._channel_name}"
            else:
                now_playing = self._app_name
            return {
                "reachable": True,
                "nowPlaying": now_playing,
                "channelNumber": self._channel_number,
                "channelName": self._channel_name,
                "appName": self._app_name,
                "volume": self._volume,
                "muted": self._muted,
                "power": self._power,
                "demo": True,
                "rokuIp": None,
            }

    def discover_lineup(self) -> dict[str, Any]:
        return {
            "rokuIp": None,
            "demo": True,
            "tvChannels": [
                {"number": num, "name": name, "type": "air-digital", "userHidden": False}
                for num, name in self.DEMO_CHANNELS.items()
            ],
            "apps": [
                {"id": app_id, "name": name, "type": "appl", "version": "1.0"}
                for app_id, name in self.DEMO_APPS.items()
            ],
        }


STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}


class RemoteHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        client: RokuClient | DemoRokuClient,
        channels_path: Path,
        static_dir: Path,
    ) -> None:
        self.client = client
        self.channels_path = channels_path
        self.static_dir = static_dir
        super().__init__(server_address, RemoteRequestHandler)


class RemoteRequestHandler(BaseHTTPRequestHandler):
    server: RemoteHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("ROKU_REMOTE_QUIET") == "1":
            return
        super().log_message(format, *args)

    def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, filename: str, content_type: str) -> None:
        target = self.server.static_dir / filename
        if not target.is_file():
            self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path

        if path in STATIC_FILES:
            filename, content_type = STATIC_FILES[path]
            self._send_static(filename, content_type)
            return

        if path == "/api/channels":
            channels = load_channels(self.server.channels_path)
            self._send_json({"channels": channels})
            return

        if path == "/api/status":
            self._send_json(self.server.client.get_status())
            return

        if path == "/api/discover-lineup":
            self._send_json(self.server.client.discover_lineup())
            return

        if path == "/api/programs":
            try:
                programs = programs_for_channels(load_channels(self.server.channels_path))
            except RokuECPError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_GATEWAY)
                return
            self._send_json({"ok": True, "programs": programs})
            return

        self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path

        if path.startswith("/api/tune/"):
            raw_number = urllib.parse.unquote(path[len("/api/tune/") :]).strip()
            if not SAFE_NUMBER_RE.match(raw_number):
                self._send_json(
                    {"ok": False, "error": f"Invalid channel number: {raw_number!r}"},
                    HTTPStatus.BAD_REQUEST,
                )
                return

            channels = load_channels(self.server.channels_path)
            entry = find_channel(channels, raw_number)
            try:
                if entry is not None:
                    entry_type = entry.get("type", "dtv")
                    if entry_type == "app":
                        app_id = str(entry.get("appId", "")).strip()
                        if not app_id:
                            self._send_json(
                                {"ok": False, "error": "Channel entry missing appId"},
                                HTTPStatus.INTERNAL_SERVER_ERROR,
                            )
                            return
                        result = self.server.client.launch_app(
                            app_id,
                            content_id=entry.get("contentId"),
                            media_type=entry.get("mediaType"),
                        )
                    else:
                        dtv_channel = str(entry.get("channel", raw_number)).strip()
                        result = self.server.client.tune_dtv(dtv_channel)
                    self._send_json(
                        {
                            "ok": True,
                            "matched": True,
                            "entry": entry,
                            "result": result,
                            "status": self.server.client.get_status(),
                        }
                    )
                else:
                    result = self.server.client.tune_dtv(raw_number)
                    self._send_json(
                        {
                            "ok": True,
                            "matched": False,
                            "channel": raw_number,
                            "result": result,
                            "status": self.server.client.get_status(),
                        }
                    )
            except RokuECPError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_GATEWAY)
            return

        if path.startswith("/api/key/"):
            key = urllib.parse.unquote(path[len("/api/key/") :]).strip()
            if key not in ALLOWED_KEYS:
                self._send_json(
                    {"ok": False, "error": f"Key {key!r} is not in allowlist"},
                    HTTPStatus.BAD_REQUEST,
                )
                return
            try:
                result = self.server.client.keypress(key)
                self._send_json(
                    {
                        "ok": True,
                        "key": key,
                        "result": result,
                        "status": self.server.client.get_status(),
                    }
                )
            except RokuECPError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_GATEWAY)
            return

        self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)


def create_server(
    host: str,
    port: int,
    client: RokuClient | DemoRokuClient,
    channels_path: Path,
    static_dir: Path,
) -> RemoteHTTPServer:
    return RemoteHTTPServer((host, port), client, channels_path, static_dir)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    base_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="Big-button Phone-as-Remote server for Roku TVs via ECP."
    )
    parser.add_argument(
        "--roku-ip",
        default=os.environ.get("ROKU_IP"),
        help="Roku TV IP address (or set ROKU_IP env var).",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Auto-discover Roku TV on LAN via SSDP (ST: roku:ecp).",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run in simulated TV mode without a Roku TV.",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Bind host (default: 0.0.0.0).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Listen port (default: 8080).",
    )
    parser.add_argument(
        "--channels",
        type=Path,
        default=base_dir / "channels.json",
        help="Path to channels.json (default: ./channels.json).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    base_dir = Path(__file__).resolve().parent
    static_dir = base_dir / "static"

    if args.demo:
        client: RokuClient | DemoRokuClient = DemoRokuClient()
        print("Running in DEMO mode (simulated Roku TV).")
    else:
        roku_ip = args.roku_ip
        if args.discover or not roku_ip:
            print("Searching for Roku TV on LAN via SSDP...")
            roku_ip = discover_roku_ip()
        if not roku_ip:
            raise SystemExit(
                "Could not find a Roku TV. Pass --roku-ip <IP>, set ROKU_IP, or run with --demo."
            )
        client = RokuClient(roku_ip)
        print(f"Connected to Roku TV at http://{roku_ip}:8060")

    server = create_server(args.host, args.port, client, args.channels, static_dir)
    print(f"Simple TV Remote listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
