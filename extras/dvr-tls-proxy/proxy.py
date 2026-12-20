#!/usr/bin/env python3
"""TLS-терминатор для удалённого доступа к регистратору HiWatch.

Слушает 127.0.0.1:19443 (HTTPS, сертификат ha.lastoshka.ru), расшифровывает
трафик и проксирует его на локальный DVR 192.168.1.123:
  * HTTP/ISAPI-запросы (GET/POST/...) -> порт 80;
  * бинарный протокол Hikvision SDK (Hik-Connect / iVMS) -> порт 8000.

Наружу порт публикуется только временным frpc-туннелем по команде из Home
Assistant, поэтому VPS видит лишь шифрованный TLS-поток.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import ssl

LISTEN_HOST = os.environ.get("DVR_TLS_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("DVR_TLS_PORT", "19443"))
UPSTREAM_HOST = os.environ.get("DVR_UPSTREAM_HOST", "192.168.1.123")
UPSTREAM_HTTP_PORT = int(os.environ.get("DVR_UPSTREAM_HTTP_PORT", "80"))
UPSTREAM_SDK_PORT = int(os.environ.get("DVR_UPSTREAM_SDK_PORT", "8000"))
CERT_DIR = os.environ.get(
    "DVR_TLS_CERT_DIR",
    "/var/lib/docker/volumes/lastoshka-web_caddy_data/_data/caddy/certificates/"
    "acme-v02.api.letsencrypt.org-directory/ha.lastoshka.ru",
)
CERT_FILE = os.path.join(CERT_DIR, "ha.lastoshka.ru.crt")
KEY_FILE = os.path.join(CERT_DIR, "ha.lastoshka.ru.key")
CHECK_INTERVAL = 300
HTTP_METHODS = (b"GET ", b"POST ", b"PUT ", b"DELETE ", b"HEAD ", b"OPTIONS ", b"PATCH ", b"CONNECT ", b"TRACE ")

logging.basicConfig(
    level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("dvr-tls-proxy")


def make_ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_alpn_protocols(["http/1.1"])
    ctx.load_cert_chain(CERT_FILE, KEY_FILE)
    return ctx


def upstream_port_for(first: bytes) -> int:
    if first.startswith(HTTP_METHODS):
        return UPSTREAM_HTTP_PORT
    return UPSTREAM_SDK_PORT


async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter, label: str) -> None:
    first = True
    try:
        while True:
            data = await src.read(65536)
            if not data:
                break
            if first:
                first = False
                log.debug("%s -> %r", label, data[:300])
            dst.write(data)
            await dst.drain()
    except (ConnectionError, OSError, asyncio.CancelledError, ssl.SSLError):
        pass


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    peer = writer.get_extra_info("peername")
    sslobj = writer.get_extra_info("ssl_object")
    log.debug(
        "client connected %s alpn=%s tls=%s cipher=%s",
        peer,
        sslobj.selected_alpn_protocol() if sslobj else None,
        sslobj.version() if sslobj else None,
        sslobj.cipher()[0] if sslobj and sslobj.cipher() else None,
    )
    try:
        first = await asyncio.wait_for(reader.read(65536), timeout=8)
    except Exception as err:  # noqa: BLE001
        log.debug("no data from %s: %r", peer, err)
        writer.close()
        return
    if not first:
        writer.close()
        return
    port = upstream_port_for(first)
    log.debug("client %s first bytes %r -> upstream port %s", peer, first[:120], port)
    try:
        up_reader, up_writer = await asyncio.wait_for(
            asyncio.open_connection(UPSTREAM_HOST, port), timeout=10
        )
    except Exception as err:  # noqa: BLE001
        log.warning("upstream %s:%s unavailable: %s", UPSTREAM_HOST, port, err)
        writer.close()
        return
    try:
        up_writer.write(first)
        await up_writer.drain()
    except Exception as err:  # noqa: BLE001
        log.debug("upstream write failed: %r", err)
        writer.close()
        up_writer.close()
        return
    t1 = asyncio.create_task(pump(reader, up_writer, f"client {peer}"))
    t2 = asyncio.create_task(pump(up_reader, writer, f"dvr {peer}"))
    try:
        done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        for w in (writer, up_writer):
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass
        log.debug("closed %s", peer)


async def main() -> None:
    loop = asyncio.get_running_loop()

    def exc_handler(_loop, context):
        exc = context.get("exception")
        if isinstance(exc, (ssl.SSLError, ConnectionError, TimeoutError, OSError)):
            log.debug("connection error: %r", exc)
            return
        loop.default_exception_handler(context)

    loop.set_exception_handler(exc_handler)

    mtimes = (os.path.getmtime(CERT_FILE), os.path.getmtime(KEY_FILE))
    ctx = make_ssl_context()
    server = await asyncio.start_server(handle_client, LISTEN_HOST, LISTEN_PORT, ssl=ctx)
    log.info(
        "listening https://%s:%s -> http://%s:%s (ISAPI) / sdk %s:%s",
        LISTEN_HOST, LISTEN_PORT, UPSTREAM_HOST, UPSTREAM_HTTP_PORT, UPSTREAM_HOST, UPSTREAM_SDK_PORT,
    )

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    async def reload_watch() -> None:
        nonlocal server, ctx, mtimes
        while True:
            await asyncio.sleep(CHECK_INTERVAL)
            try:
                cur = (os.path.getmtime(CERT_FILE), os.path.getmtime(KEY_FILE))
                if cur != mtimes:
                    new_ctx = make_ssl_context()
                    new_server = await asyncio.start_server(handle_client, LISTEN_HOST, LISTEN_PORT, ssl=new_ctx)
                    old = server
                    server, ctx, mtimes = new_server, new_ctx, cur
                    old.close()
                    await old.wait_closed()
                    log.info("certificate reloaded")
            except Exception as err:  # noqa: BLE001
                log.warning("certificate reload failed: %s", err)

    watcher = asyncio.create_task(reload_watch())
    try:
        await stop.wait()
    finally:
        watcher.cancel()
        server.close()
        await server.wait_closed()
        log.info("stopped")


if __name__ == "__main__":
    asyncio.run(main())
