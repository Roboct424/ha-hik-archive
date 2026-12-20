"""Hik Archive — просмотр архива записей Hikvision/HiWatch DVR через ISAPI.

Работает напрямую с DVR по HTTP Digest (локальная сеть Pi), поэтому не нужен
Hik-Connect и нативный плагин браузера. Запись забирается через
ISAPI ContentMgmt/download (IMKH + MPEG-PS) и на лету ремуксится ffmpeg в
fragmented MP4, который играет браузер.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlparse

from aiohttp import ClientTimeout, web

from homeassistant.components import frontend
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.const import KEY_AUTHENTICATED
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

DOMAIN = "hik_archive"
PANEL_TAG = "hik-archive-panel"
PANEL_URL_PATH = "archive"
PANEL_JS_PATH = "/hik_archive/panel.js"
MAX_CLIP_SECONDS = 1800


def _to_int(value, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def entry_config(entry) -> dict:
    data = dict(entry.data)
    data.update(entry.options or {})
    return {
        "name": data.get("name") or entry.title or "Архив камер",
        "url": str(data["url"]).rstrip("/"),
        "username": data.get("username") or "admin",
        "password": data.get("password") or "",
        "vps_host": str(data.get("vps_host") or "141.133.172.9"),
        "vps_port": _to_int(data.get("vps_port"), 7000),
        "vps_token": str(data.get("vps_token") or ""),
        "remote_port": _to_int(data.get("remote_port"), 8444),
        "local_port": _to_int(data.get("local_port"), 19443),
        "access_minutes": max(1, _to_int(data.get("access_minutes"), 15)),
    }


# ---------------- Digest auth ----------------
def _digest_auth(header_value: str, method: str, path: str, username: str, password: str) -> str | None:
    if not header_value or not header_value.lower().startswith("digest "):
        return None
    params: dict[str, str] = {}
    for m in re.finditer(r'(\w+)=(?:"([^"]*)"|([^,\s]+))', header_value[7:]):
        params[m.group(1).lower()] = m.group(2) if m.group(2) is not None else m.group(3)
    realm = params.get("realm", "")
    nonce = params.get("nonce", "")
    opaque = params.get("opaque")
    qop = params.get("qop", "")
    algo = params.get("algorithm", "MD5").upper()
    hfn = hashlib.sha256 if "256" in algo else hashlib.md5

    def H(s: str) -> str:
        return hfn(s.encode("utf-8")).hexdigest()

    cnonce = secrets.token_hex(8)
    nc = "00000001"
    ha1 = H(f"{username}:{realm}:{password}")
    ha2 = H(f"{method}:{path}")
    qops = [q.strip() for q in qop.split(",") if q.strip()]
    if "auth" in qops:
        response = H(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")
        parts = [
            f'username="{username}"', f'realm="{realm}"', f'nonce="{nonce}"',
            f'uri="{path}"', f'response="{response}"', "qop=auth",
            f"nc={nc}", f'cnonce="{cnonce}"',
        ]
    else:
        response = H(f"{ha1}:{nonce}:{ha2}")
        parts = [
            f'username="{username}"', f'realm="{realm}"', f'nonce="{nonce}"',
            f'uri="{path}"', f'response="{response}"',
        ]
    if opaque:
        parts.append(f'opaque="{opaque}"')
    return "Digest " + ", ".join(parts)


async def dvr_request(hass, cfg, method: str, path: str, data=None, headers=None, timeout=None):
    """HTTP-запрос к DVR с Digest-авторизацией. Возвращает открытый ClientResponse."""
    session = async_get_clientsession(hass)
    url = cfg["url"] + path
    h = dict(headers or {})
    tmo = timeout or ClientTimeout(total=30)
    resp = await session.request(method, url, data=data, headers=h, timeout=tmo)
    if resp.status == 401:
        wa = resp.headers.get("WWW-Authenticate", "")
        resp.release()
        auth = _digest_auth(wa, method, path, cfg["username"], cfg["password"])
        if auth:
            h["Authorization"] = auth
            resp = await session.request(method, url, data=data, headers=h, timeout=tmo)
    return resp


# ---------------- ISAPI ----------------
def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1]


async def get_channels(hass, cfg) -> list[dict]:
    resp = await dvr_request(hass, cfg, "GET", "/ISAPI/ContentMgmt/InputProxy/channels")
    try:
        body = await resp.read()
        status = resp.status
    finally:
        resp.release()
    if status != 200:
        raise RuntimeError(f"ISAPI channels HTTP {status}: {body[:160]!r}")
    root = ET.fromstring(body)
    out = []
    for el in root.iter():
        if _strip_ns(el.tag) != "InputProxyChannel":
            continue
        cid = name = ""
        for ch in el:
            t = _strip_ns(ch.tag)
            if t == "id":
                cid = (ch.text or "").strip()
            elif t == "name":
                name = (ch.text or "").strip()
        if cid.isdigit():
            out.append({"id": int(cid), "name": name or f"Канал {cid}"})
    out.sort(key=lambda x: x["id"])
    return out


def _parse_search_xml(body: bytes) -> dict:
    root = ET.fromstring(body)
    status_strg = ""
    num = 0
    matches = []
    for el in root:
        tag = _strip_ns(el.tag)
        if tag == "responseStatusStrg":
            status_strg = (el.text or "").strip()
        elif tag == "numOfMatches":
            try:
                num = int(el.text or 0)
            except ValueError:
                num = 0
        elif tag == "matchList":
            for item_el in el:
                if _strip_ns(item_el.tag) != "searchMatchItem":
                    continue
                item = {"track": "", "start": "", "end": "", "uri": ""}
                for ch in item_el:
                    t = _strip_ns(ch.tag)
                    if t == "trackID":
                        item["track"] = (ch.text or "").strip()
                    elif t == "timeSpan":
                        for c2 in ch:
                            t2 = _strip_ns(c2.tag)
                            if t2 == "startTime":
                                item["start"] = (c2.text or "").strip()
                            elif t2 == "endTime":
                                item["end"] = (c2.text or "").strip()
                    elif t == "mediaSegmentDescriptor":
                        for c2 in ch:
                            if _strip_ns(c2.tag) == "playbackURI":
                                item["uri"] = (c2.text or "").strip()
                qs = parse_qs(urlparse(item["uri"]).query)
                item["name"] = (qs.get("name") or [""])[0]
                item["size"] = (qs.get("size") or [""])[0]
                item["start_hik"] = (qs.get("starttime") or [""])[0]
                item["end_hik"] = (qs.get("endtime") or [""])[0]
                matches.append(item)
    return {"status": status_strg, "num": num, "matches": matches}


async def search_channel(hass, cfg, channel: int, date_str: str) -> list[dict]:
    tz = dt_util.get_time_zone(hass.config.time_zone) or timezone.utc
    try:
        y, m, d = (int(x) for x in date_str.split("-"))
        start = datetime(y, m, d, 0, 0, 0, tzinfo=tz)
    except Exception as err:
        raise ValueError("bad date") from err
    end = start + timedelta(days=1) - timedelta(seconds=1)
    track = f"{int(channel)}01"
    search_id = str(uuid.uuid4())
    all_matches: list[dict] = []
    position = 0
    for _page in range(5):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<CMSearchDescription>"
            f"<searchID>{search_id}</searchID>"
            f"<trackList><trackID>{track}</trackID></trackList>"
            f"<timeSpanList><timeSpan><startTime>{start.isoformat()}</startTime>"
            f"<endTime>{end.isoformat()}</endTime></timeSpan></timeSpanList>"
            "<maxResults>100</maxResults>"
            f"<searchResultPostion>{position}</searchResultPostion>"
            "<metadataList><metadataDescriptor>//recordType.meta.std-cgi.com</metadataDescriptor></metadataList>"
            "</CMSearchDescription>"
        ).encode("utf-8")
        resp = await dvr_request(
            hass, cfg, "POST", "/ISAPI/ContentMgmt/search", data=xml,
            headers={"Content-Type": "application/xml"},
        )
        try:
            body = await resp.read()
            status = resp.status
        finally:
            resp.release()
        if status != 200:
            raise RuntimeError(f"ISAPI search HTTP {status}: {body[:160]!r}")
        parsed = _parse_search_xml(body)
        matches = parsed["matches"]
        all_matches.extend(matches)
        if parsed["status"] != "MORE" or not matches or len(all_matches) >= parsed["num"]:
            break
        position += len(matches)
    # сортировка по времени начала
    def _key(it):
        try:
            return datetime.fromisoformat(it["start"].replace("Z", "+00:00"))
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)

    all_matches.sort(key=_key)
    return all_matches


def find_ffmpeg() -> str | None:
    candidates = [os.environ.get("FFMPEG_BINARY"), shutil.which("ffmpeg"),
                  "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/config/ffmpeg"]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def find_frpc() -> str | None:
    candidates = [os.environ.get("FRPC_BINARY"), shutil.which("frpc"),
                  "/config/bin/frpc", "/usr/local/bin/frpc"]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


class HikTunnelManager:
    """Временный frpc-туннель: VPS:remote_port -> Pi 127.0.0.1:local_port (TLS-прокси)."""

    def __init__(self, hass: HomeAssistant, cfg: dict) -> None:
        self.hass = hass
        self.cfg = cfg
        self.entry_id = (hass.data.get(DOMAIN) or {}).get("entry_id") or "hik_archive"
        self.proc: asyncio.subprocess.Process | None = None
        self.expires_at = None
        self._config_path: str | None = None
        self._unsub_expire = None
        self._drain_task: asyncio.Task | None = None
        self._listener = None
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def set_listener(self, listener) -> None:
        self._listener = listener

    def _notify(self) -> None:
        if self._listener is not None:
            try:
                self._listener()
            except Exception:  # noqa: BLE001
                pass

    def public_urls(self) -> list[str]:
        port = int(self.cfg.get("remote_port") or 8444)
        return [f"https://{self.cfg.get('vps_host')}:{port}", f"https://ha.lastoshka.ru:{port}"]

    @staticmethod
    def _toml(value) -> str:
        return json.dumps(str(value))

    def _build_config(self) -> str:
        return (
            f'serverAddr = {self._toml(self.cfg["vps_host"])}\n'
            f'serverPort = {int(self.cfg["vps_port"])}\n'
            'auth.method = "token"\n'
            f'auth.token = {self._toml(self.cfg["vps_token"])}\n'
            "loginFailExit = false\n\n"
            "[[proxies]]\n"
            'name = "hik-dvr-access"\n'
            'type = "tcp"\n'
            'localIP = "127.0.0.1"\n'
            f'localPort = {int(self.cfg["local_port"])}\n'
            f'remotePort = {int(self.cfg["remote_port"])}\n'
        )

    async def _wait_ready(self, proc, timeout: float = 20.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        tail: list[str] = []
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise RuntimeError("frpc не подключился за 20 с" + (": " + " | ".join(tail[-3:]) if tail else ""))
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
            except asyncio.TimeoutError as err:
                raise RuntimeError("frpc не подключился за 20 с" + (": " + " | ".join(tail[-3:]) if tail else "")) from err
            if not line:
                raise RuntimeError("frpc завершился" + (": " + " | ".join(tail[-3:]) if tail else ""))
            clean = re.sub(r"\x1b\[[0-9;]*m", "", line.decode("utf-8", "replace")).strip()
            if clean:
                tail.append(clean)
                _LOGGER.debug("hik_archive frpc: %s", clean)
            if "start proxy success" in clean:
                return

    async def _drain(self, proc) -> None:
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                clean = re.sub(r"\x1b\[[0-9;]*m", "", line.decode("utf-8", "replace")).strip()
                if clean:
                    _LOGGER.debug("hik_archive frpc: %s", clean)
        except Exception:  # noqa: BLE001
            pass
        if self.proc is proc and proc.returncode is not None:
            self.hass.async_create_task(self._unexpected_exit(proc))

    async def _unexpected_exit(self, proc) -> None:
        if self.proc is not proc:
            return
        _LOGGER.warning("hik_archive: frpc tunnel exited unexpectedly")
        await self.async_stop()

    async def async_start(self) -> None:
        async with self._lock:
            if self.is_running:
                return
            if not self.cfg.get("vps_token"):
                raise RuntimeError("не задан токен VPS (Настройки → Hik Archive → Настроить)")
            frpc = find_frpc()
            if not frpc:
                raise RuntimeError("frpc не найден (ожидается /config/bin/frpc)")
            fd, path = tempfile.mkstemp(prefix="hik_frpc_", suffix=".toml", dir="/tmp")
            try:
                os.write(fd, self._build_config().encode("utf-8"))
            finally:
                os.close(fd)
            os.chmod(path, 0o600)
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    frpc, "-c", path,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    limit=256 * 1024,
                )
                await self._wait_ready(proc)
            except Exception:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    os.unlink(path)
                except OSError:
                    pass
                raise
            self.proc = proc
            self._config_path = path
            self._drain_task = asyncio.create_task(self._drain(proc))
            minutes = max(1, int(self.cfg.get("access_minutes") or 15))
            self.expires_at = dt_util.utcnow() + timedelta(minutes=minutes)
            self._unsub_expire = async_call_later(self.hass, minutes * 60, self._expired)
            _LOGGER.info(
                "hik_archive: remote access opened on %s:%s for %s min",
                self.cfg.get("vps_host"), self.cfg.get("remote_port"), minutes,
            )
            self._notify()

    async def _expired(self, now) -> None:
        self._unsub_expire = None
        _LOGGER.info("hik_archive: remote access timeout expired, closing tunnel")
        await self.async_stop()

    async def async_stop(self) -> None:
        async with self._lock:
            if self._unsub_expire is not None:
                try:
                    self._unsub_expire()
                except Exception:  # noqa: BLE001
                    pass
                self._unsub_expire = None
            proc = self.proc
            self.proc = None
            self.expires_at = None
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3)
                    except Exception:  # noqa: BLE001
                        pass
            if self._drain_task is not None:
                self._drain_task.cancel()
                self._drain_task = None
            if self._config_path:
                try:
                    os.unlink(self._config_path)
                except OSError:
                    pass
                self._config_path = None
            self._notify()


# ---------------- views ----------------
class PanelJsView(HomeAssistantView):
    url = PANEL_JS_PATH
    name = f"{DOMAIN}:panel_js"
    requires_auth = False

    async def get(self, request):
        path = os.path.join(os.path.dirname(__file__), "panel.js")
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            return web.Response(status=404, text="panel.js not found")
        return web.Response(text=text, content_type="application/javascript")


class HikChannelsView(HomeAssistantView):
    url = "/api/hik_archive/channels"
    name = f"{DOMAIN}:channels"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request):
        if not request.get(KEY_AUTHENTICATED, False):
            return web.json_response({"error": "unauthorized"}, status=401)
        cfg = (self.hass.data.get(DOMAIN) or {}).get("config")
        if not cfg:
            return web.json_response({"error": "not configured"}, status=404)
        try:
            channels = await get_channels(self.hass, cfg)
            ffmpeg = find_ffmpeg()
            return web.json_response({"channels": channels, "ffmpeg": bool(ffmpeg), "name": cfg["name"]})
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("hik_archive channels error: %s", err)
            return web.json_response({"error": str(err)}, status=502)


class HikSearchView(HomeAssistantView):
    url = "/api/hik_archive/search"
    name = f"{DOMAIN}:search"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request):
        if not request.get(KEY_AUTHENTICATED, False):
            return web.json_response({"error": "unauthorized"}, status=401)
        cfg = (self.hass.data.get(DOMAIN) or {}).get("config")
        if not cfg:
            return web.json_response({"error": "not configured"}, status=404)
        try:
            channel = int(request.query.get("channel", "1"))
            date_str = request.query.get("date", "")
            matches = await search_channel(self.hass, cfg, channel, date_str)
            return web.json_response({"channel": channel, "date": date_str, "matches": matches})
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("hik_archive search error: %s", err)
            return web.json_response({"error": str(err)}, status=502)


class HikStreamView(HomeAssistantView):
    url = "/api/hik_archive/stream"
    name = f"{DOMAIN}:stream"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request):
        if not request.get(KEY_AUTHENTICATED, False):
            return web.Response(status=401, text="unauthorized")
        cfg = (self.hass.data.get(DOMAIN) or {}).get("config")
        if not cfg:
            return web.Response(status=404, text="not configured")
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            return web.Response(status=500, text="ffmpeg не найден в контейнере Home Assistant")

        q = request.query
        try:
            track = q.get("track", "")
            name = q.get("name", "")
            size = q.get("size", "")
            seg_start_hik = q.get("seg_start", "")
            seg_end_hik = q.get("seg_end", "")
            offset = max(0, int(q.get("offset", "0")))
            duration = max(1, min(MAX_CLIP_SECONDS, int(q.get("duration", "120"))))
            if not re.fullmatch(r"\d{3,4}", track) or not re.fullmatch(r"[A-Za-z0-9]+", name) or not re.fullmatch(r"\d+", size):
                raise ValueError("bad params")
            if not re.fullmatch(r"\d{8}T\d{6}Z", seg_start_hik) or not re.fullmatch(r"\d{8}T\d{6}Z", seg_end_hik):
                raise ValueError("bad times")
            parse_hik = lambda s: datetime.strptime(s, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            s0 = parse_hik(seg_start_hik)
            s1 = parse_hik(seg_end_hik)
            start = s0 + timedelta(seconds=offset)
            end = min(start + timedelta(seconds=duration), s1)
            if end <= start:
                raise ValueError("empty range")
        except Exception as err:  # noqa: BLE001
            return web.Response(status=400, text=f"bad request: {err}")

        host = urlparse(cfg["url"]).hostname or "192.168.1.0"
        start_hik = start.strftime("%Y%m%dT%H%M%SZ")
        end_hik = end.strftime("%Y%m%dT%H%M%SZ")
        playback_uri = f"rtsp://{host}/Streaming/tracks/{track}/?starttime={start_hik}&endtime={end_hik}&name={name}&size={size}"
        uri_xml = playback_uri.replace("&", "&amp;")
        dl_xml = f'<?xml version="1.0" encoding="UTF-8"?><downloadRequest><playbackURI>{uri_xml}</playbackURI></downloadRequest>'.encode("utf-8")

        try:
            up = await dvr_request(
                self.hass, cfg, "POST", "/ISAPI/ContentMgmt/download", data=dl_xml,
                headers={"Content-Type": "application/xml"},
                timeout=ClientTimeout(total=None, sock_connect=15, sock_read=60),
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("hik_archive download connect error: %s", err)
            return web.Response(status=502, text=f"DVR download error: {err}")
        if up.status != 200:
            body = await up.read()
            up.release()
            _LOGGER.warning("hik_archive download HTTP %s: %r", up.status, body[:200])
            return web.Response(status=502, text=f"DVR download HTTP {up.status}: {body[:200]!r}")

        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-fflags", "+genpts",
            "-f", "mpeg", "-i", "pipe:0", "-map", "0:v:0", "-c:v", "copy", "-an",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=1024 * 1024,
            )
        except Exception as err:  # noqa: BLE001
            up.release()
            return web.Response(status=500, text=f"ffmpeg start error: {err}")

        resp = web.StreamResponse(status=200)
        resp.headers["Content-Type"] = "video/mp4"
        resp.headers["Cache-Control"] = "no-store"
        if q.get("download") in ("1", "true"):
            resp.headers["Content-Disposition"] = f'attachment; filename="clip_{track}_{start_hik}.mp4"'
        await resp.prepare(request)

        async def feed():
            buf = b""
            started = False
            try:
                async for chunk in up.content.iter_chunked(65536):
                    if not started:
                        buf += chunk
                        idx = buf.find(b"\x00\x00\x01\xba")
                        if idx < 0:
                            if len(buf) > 131072:
                                started = True
                                data = buf
                            else:
                                continue
                        else:
                            started = True
                            data = buf[idx:]
                        proc.stdin.write(data)
                        await proc.stdin.drain()
                    else:
                        proc.stdin.write(chunk)
                        await proc.stdin.drain()
                if not started and buf:
                    proc.stdin.write(buf)
                    await proc.stdin.drain()
            except (asyncio.CancelledError, ConnectionError, Exception):  # noqa: BLE001
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    up.release()
                except Exception:  # noqa: BLE001
                    pass

        feeder = asyncio.create_task(feed())
        try:
            while True:
                out = await proc.stdout.read(65536)
                if not out:
                    break
                await resp.write(out)
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            if not feeder.done():
                feeder.cancel()
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:  # noqa: BLE001
                pass
            try:
                err = await asyncio.wait_for(proc.stderr.read(), timeout=1)
                if err:
                    _LOGGER.warning("hik_archive ffmpeg: %s", err.decode("utf-8", "replace")[:400])
            except Exception:  # noqa: BLE001
                pass
            try:
                await feeder
            except Exception:  # noqa: BLE001
                pass
        return resp


def _register_panel(hass: HomeAssistant, cfg: dict) -> None:
    config = {
        "_panel_custom": {
            "name": PANEL_TAG,
            "embed_iframe": False,
            "trust_external": False,
            "module_url": PANEL_JS_PATH,
        },
        "title": cfg["name"],
    }
    frontend.async_register_built_in_panel(
        hass, component_name="custom", sidebar_title=cfg["name"],
        sidebar_icon="mdi:cctv", frontend_url_path=PANEL_URL_PATH,
        config=config, require_admin=False, update=True,
    )


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    hass.data.setdefault(DOMAIN, {})
    hass.http.register_view(PanelJsView())
    return True


async def async_setup_entry(hass: HomeAssistant, entry) -> bool:
    data = hass.data.setdefault(DOMAIN, {})
    cfg = entry_config(entry)
    data["config"] = cfg
    data["entry_id"] = entry.entry_id
    if not data.get("views"):
        hass.http.register_view(HikChannelsView(hass))
        hass.http.register_view(HikSearchView(hass))
        hass.http.register_view(HikStreamView(hass))
        data["views"] = True
    _register_panel(hass, cfg)
    await hass.config_entries.async_forward_entry_setups(entry, ["switch"])
    return True


async def async_unload_entry(hass: HomeAssistant, entry) -> bool:
    data = hass.data.get(DOMAIN) or {}
    manager = data.get("tunnel")
    if manager is not None:
        await manager.async_stop()
        data.pop("tunnel", None)
    unload_ok = await hass.config_entries.async_unload_platforms(entry, ["switch"])
    data.pop("config", None)
    frontend.async_remove_panel(hass, PANEL_URL_PATH, warn_if_unknown=False)
    return unload_ok
