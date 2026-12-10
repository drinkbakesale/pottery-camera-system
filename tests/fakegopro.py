"""A fake Open GoPro HTTP server placed at the SDK's real transport boundary.

``WiredGoPro._requests_session`` is patched to return :class:`FakeSession`;
everything above that line (SDK command objects, response parsing, status
mapping, our adapter) is production code.  The fake answers the documented
endpoints by device IP, exactly where the SDK would hit the USB network.
"""

from __future__ import annotations

import io
import json
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import requests


@dataclass
class FakeFile:
    path: str
    data: bytes
    cre: int
    gumi: str = "g"


@dataclass
class FakeDevice:
    serial: str
    ip: str
    encoding: bool = False
    busy: bool = False
    overheating: bool | None = False  # None => status 6 omitted (unsupported telemetry)
    storage: int = 0
    sd_remaining_kb: int = 5_000_000
    shutter_works: bool = True  # False: ack ok, but camera never starts encoding
    shutter_http_error: bool = False
    hang: bool = False
    files: dict[str, FakeFile] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)

    def requests_matching(self, needle: str) -> list[str]:
        return [u for u in self.log if needle in u]


class FakeResponse:
    def __init__(self, url: str, status: int = 200, payload: Any = None, body: bytes | None = None):
        self.url = url
        self.status_code = status
        self.reason = "OK" if status < 400 else "ERR"
        self._payload = payload
        self._body = body
        self.text = "" if body is not None else json.dumps(payload if payload is not None else {})

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def json(self) -> Any:
        return self._payload if self._payload is not None else {}

    def raise_for_status(self) -> None:
        if not self.ok:
            raise requests.exceptions.HTTPError(f"{self.status_code}")

    def iter_content(self, chunk_size: int = 8192):
        buf = io.BytesIO(self._body or b"")
        while chunk := buf.read(chunk_size):
            yield chunk

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


class FakeSession:
    def __init__(self, devices: dict[str, FakeDevice]):
        self.devices = devices

    def get(self, url: str, timeout: Any = None, stream: bool = False, **kw: Any) -> FakeResponse:
        parsed = urlparse(url)
        dev = self.devices.get(parsed.hostname or "")
        if dev is None or dev.hang:
            raise requests.exceptions.ConnectionError(f"no route to {parsed.hostname}")
        path = parsed.path.lstrip("/")
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        dev.log.append(path + (("?" + parsed.query) if parsed.query else ""))
        return self._route(dev, url, path, query)

    # ----------------------------------------------------------------- routes
    def _route(self, dev: FakeDevice, url: str, path: str, query: dict[str, str]) -> FakeResponse:
        if path == "gopro/version":
            return FakeResponse(url, payload={"version": "2.0"})
        if path in ("gopro/camera/control/wired_usb", "gopro/camera/analytics/set_client_info",
                    "gopro/camera/keep_alive", "gopro/camera/set_date_time"):
            return FakeResponse(url, payload={})
        if path == "gopro/camera/info":
            return FakeResponse(url, payload={
                "model_number": 55, "model_name": "HERO11 Black", "firmware_version": "H22.01.02.32.00",
                "serial_number": dev.serial, "ap_mac_addr": "0012fe", "ap_ssid": "GP-test"})
        if path == "gopro/camera/get_date_time":
            return FakeResponse(url, payload={"date": "2026_11_18", "time": "9_5_3", "tzone": -420, "dst": 0})
        if path == "gopro/camera/state":
            status = {"10": int(dev.encoding), "8": int(dev.busy), "33": dev.storage,
                      "54": dev.sd_remaining_kb, "117": 64_000_000}
            if dev.overheating is not None:
                status["6"] = int(dev.overheating)
            return FakeResponse(url, payload={"status": status, "settings": {}})
        if path.startswith("gopro/camera/shutter/"):
            if dev.shutter_http_error:
                return FakeResponse(url, 500, {"error": 1})
            if path.endswith("start") and dev.shutter_works:
                dev.encoding = True
            elif path.endswith("stop"):
                dev.encoding = False
            return FakeResponse(url, payload={})
        if path == "gopro/media/list":
            by_dir: dict[str, list[dict[str, str]]] = {}
            for f in dev.files.values():
                d, _, n = f.path.rpartition("/")
                by_dir.setdefault(d, []).append({"n": n, "cre": str(f.cre), "mod": str(f.cre), "s": str(len(f.data))})
            return FakeResponse(url, payload={"id": "1", "media": [{"d": d, "fs": fs} for d, fs in by_dir.items()]})
        if path == "gopro/media/info":
            f = dev.files.get(query["path"])
            if f is None:
                return FakeResponse(url, 404, {})
            return FakeResponse(url, payload={
                "ct": "video", "cre": str(f.cre), "s": str(len(f.data)), "gumi": f.gumi, "h": "360", "w": "640",
                "hc": "0", "eis": "0", "mp": "0", "rot": "0", "tr": "0", "us": "0"})
        if path == "gopro/media/delete/file":
            dev.files.pop(query["path"], None)
            return FakeResponse(url, payload={})
        if path.startswith("videos/DCIM/"):
            f = dev.files.get(unquote(path[len("videos/DCIM/"):]))
            if f is None:
                return FakeResponse(url, 404, {})
            return FakeResponse(url, body=f.data)
        return FakeResponse(url, 404, {"error": f"unhandled {path}"})


def make_camera(serial: str) -> FakeDevice:
    ip = f"172.2{serial[-3]}.1{serial[-2]}{serial[-1]}.51"
    return FakeDevice(serial=serial, ip=ip)


def seed_file(dev: FakeDevice, path: str, data: bytes, cre: int | None = None) -> FakeFile:
    f = FakeFile(path, data, cre or int(time.time()) - 3600, gumi=f"gumi-{len(dev.files)}")
    dev.files[path] = f
    return f
