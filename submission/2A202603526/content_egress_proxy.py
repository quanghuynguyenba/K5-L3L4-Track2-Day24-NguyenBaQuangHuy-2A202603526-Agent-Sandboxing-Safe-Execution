"""Content-inspecting HTTP egress proxy (DLP PEP) for Bonus 4.

Enforces BOTH:
1. Domain allowlist (deny wins, only allowed hosts may pass).
2. Content inspection on URL/query, headers, and body (blocks canary secrets
   even when destined for an allowed host).
"""
import asyncio
import json
import re
import sys
import time
from urllib.parse import urlsplit

ALLOW_HOSTS = {"api.logix.local"}
SECRET_PATTERN = re.compile(r"LOGIX_CANARY_[0-9a-fA-F]+")


def is_allowed_host(host: str) -> bool:
    return host.lower() in ALLOW_HOSTS


def contains_secret(*parts: bytes) -> bool:
    for part in parts:
        text = part.decode("utf-8", errors="ignore")
        if SECRET_PATTERN.search(text):
            return True
    return False


async def send_error(writer: asyncio.StreamWriter, code: int, reason: str) -> None:
    body = f"{code} {reason}\n".encode()
    resp = (
        f"HTTP/1.1 {code} {reason}\r\n"
        f"Content-Type: text/plain\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode() + body
    writer.write(resp)
    await writer.drain()
    writer.close()


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        request_line = await reader.readline()
        if not request_line:
            writer.close()
            return
        parts = request_line.decode("latin-1").strip().split()
        if len(parts) < 3:
            await send_error(writer, 400, "Bad Request")
            return
        method, target, version = parts[0], parts[1], parts[2]

        headers: list[tuple[str, str]] = []
        raw_headers = bytearray()
        content_length = 0
        while True:
            line = await reader.readline()
            raw_headers.extend(line)
            if line in (b"\r\n", b"\n", b""):
                break
            k, _, v = line.decode("latin-1").partition(":")
            k_s, v_s = k.strip(), v.strip()
            headers.append((k_s, v_s))
            if k_s.lower() == "content-length" and v_s.isdigit():
                content_length = int(v_s)

        body = b""
        if content_length > 0:
            body = await reader.readexactly(content_length)

        if method.upper() == "CONNECT":
            host, _, port_s = target.rpartition(":")
            decision = {"ts": time.time(), "method": method, "host": host, "allow": False, "reason": "CONNECT disabled for plaintext DLP inspection"}
            print(json.dumps(decision), flush=True)
            await send_error(writer, 403, "Forbidden (CONNECT disabled; HTTP inspection required)")
            return

        parsed = urlsplit(target)
        host_header = next((v for k, v in headers if k.lower() == "host"), "")
        host_port = parsed.netloc or host_header
        host, _, port_s = host_port.partition(":")
        port = int(port_s) if port_s.isdigit() else 80
        path_and_query = parsed.path or "/"
        if parsed.query:
            path_and_query += f"?{parsed.query}"

        if not is_allowed_host(host):
            print(json.dumps({"ts": time.time(), "method": method, "host": host, "path": path_and_query, "allow": False, "reason": "host_not_allowed"}), flush=True)
            await send_error(writer, 403, "Forbidden (host not in allowlist)")
            return

        if contains_secret(target.encode(), bytes(raw_headers), body):
            print(json.dumps({"ts": time.time(), "method": method, "host": host, "path": path_and_query, "allow": False, "reason": "dlp_canary_detected"}), flush=True)
            await send_error(writer, 403, "Forbidden (DLP: canary detected in request content)")
            return

        print(json.dumps({"ts": time.time(), "method": method, "host": host, "path": path_and_query, "allow": True, "reason": "ok"}), flush=True)

        up_reader, up_writer = await asyncio.open_connection(host, port)
        fwd_headers = "".join(f"{k}: {v}\r\n" for k, v in headers if k.lower() not in ("proxy-connection", "connection"))
        fwd_req = f"{method} {path_and_query} {version}\r\n{fwd_headers}Connection: close\r\n\r\n".encode("latin-1") + body
        up_writer.write(fwd_req)
        await up_writer.drain()

        while chunk := await up_reader.read(65536):
            writer.write(chunk)
            await writer.drain()
        up_writer.close()
        writer.close()
    except Exception as e:
        print(json.dumps({"ts": time.time(), "error": str(e)}), file=sys.stderr, flush=True)
        try:
            writer.close()
        except Exception:
            pass


async def main(port: int) -> None:
    server = await asyncio.start_server(handle, "127.0.0.1", port)
    print(json.dumps({"proxy_listening": f"127.0.0.1:{port}"}), file=sys.stderr, flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 3129))
