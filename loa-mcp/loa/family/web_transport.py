"""One bounded HTTP request. No ambient auth/proxies, redirects, retries or DNS reuse."""

import hashlib
import http.client
import io
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import zlib
from urllib.parse import quote, urlsplit, urlunsplit, urljoin
from .common import Failure, run

METHODS = ("GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE")
FORBIDDEN_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "proxy-connection",
    "proxy-authorization",
    "upgrade",
    "trailer",
    "te",
    "expect",
    "accept-encoding",
}
DEFAULT_HEADERS = {
    "user-agent": "LOA-Web/0.5.1",
    "accept": "text/html, application/json, text/plain, */*;q=0.1",
    "accept-encoding": "identity",
    "connection": "close",
}
RESPONSE_HEADERS = {
    "content-type",
    "content-length",
    "content-encoding",
    "location",
    "etag",
    "last-modified",
    "cache-control",
    "retry-after",
    "content-disposition",
    "date",
    "server",
    "allow",
}


def normalize_url(url):
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 4096
        or any(ord(c) < 33 or ord(c) == 127 for c in url)
        or "\\" in url
    ):
        raise Failure(
            "invalid_url",
            "Use an absolute HTTP(S) URL without whitespace or control characters.",
        )
    try:
        u = urlsplit(url)
        if (
            u.scheme.lower() not in ("http", "https")
            or not u.hostname
            or u.username is not None
            or u.password is not None
        ):
            raise ValueError()
        host = u.hostname.encode("idna").decode("ascii").lower()
        if "%" in host:
            raise ValueError()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if len(host) > 253 or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p)
                for p in host.rstrip(".").split(".")
            ):
                raise ValueError()
        port = (
            u.port
            if u.port is not None
            else (443 if u.scheme.lower() == "https" else 80)
        )
        if not 1 <= port <= 65535:
            raise ValueError()
        authority = "[" + host + "]" if ":" in host else host
        if port != (443 if u.scheme.lower() == "https" else 80):
            authority += ":" + str(port)
        path = quote(u.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = quote(u.query, safe="/%?:@!$&'()*+,;=-._~")
        if re.search(r"%(?![0-9A-Fa-f]{2})", path + query):
            raise ValueError()
        return {
            "url": urlunsplit((u.scheme.lower(), authority, path, query, "")),
            "origin": u.scheme.lower() + "://" + authority,
            "scheme": u.scheme.lower(),
            "host": host,
            "port": port,
            "target": path + ("?" + query if query else ""),
            "has_query": bool(query),
            "authority": authority,
        }
    except (ValueError, UnicodeError):
        raise Failure(
            "invalid_url", "Malformed HTTP(S) URL, port, hostname or userinfo."
        ) from None


def prepare(args):
    u = normalize_url(args["url"])
    method = args.get("method", "GET").upper()
    if method not in METHODS:
        raise Failure(
            "method_unsupported",
            "Only GET, HEAD, OPTIONS, POST, PUT, PATCH and DELETE are supported.",
        )
    headers = {}
    explicit = args.get("headers", {})
    if len(explicit) > 32:
        raise Failure("headers_too_large", "At most 32 explicit headers are supported.")
    for k, v in explicit.items():
        name = k.lower()
        if (
            not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}", k)
            or name in FORBIDDEN_HEADERS
            or name in headers
        ):
            raise Failure(
                "invalid_header", "Header name is reserved, duplicated or invalid."
            )
        if (
            not isinstance(v, str)
            or len(v) > 2048
            or any(ord(c) < 32 or ord(c) > 126 for c in v)
        ):
            raise Failure(
                "invalid_header",
                "Use bounded visible ASCII header values; control characters are forbidden.",
            )
        headers[name] = v
    if sum(len(k) + len(v) for k, v in headers.items()) > 8192:
        raise Failure("headers_too_large", "Explicit headers exceed 8 KiB.")
    if "body_text" in args and "body_json" in args:
        raise Failure("ambiguous_body", "Choose body_text or body_json.")
    has_body = "body_text" in args or "body_json" in args
    if has_body and method in ("GET", "HEAD"):
        raise Failure("body_not_allowed", "GET/HEAD bodies are not supported.")
    body = (
        json.dumps(
            args["body_json"],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        if "body_json" in args
        else args.get("body_text", "")
    )
    try:
        raw = body.encode("utf-8")
    except UnicodeError:
        raise Failure("invalid_body", "Body must be valid UTF-8 text.") from None
    if len(raw) > 16384:
        raise Failure(
            "body_too_large",
            "Bodies are limited to 16 KiB so the exact content can be reviewed.",
        )
    wire = {**DEFAULT_HEADERS, **headers, "host": u["authority"]}
    if has_body:
        wire.setdefault(
            "content-type",
            "application/json" if "body_json" in args else "text/plain; charset=utf-8",
        )
        wire["content-length"] = str(len(raw))
    return {
        **u,
        "method": method,
        "explicit_headers": headers,
        "wire_headers": wire,
        "body": body,
        "has_body": has_body,
        "body_bytes": len(raw),
        "max_bytes": args.get("max_bytes", 1048576),
        "timeout_seconds": args.get("timeout_seconds", 20),
    }


def addresses(request, local_origins, deadline):
    host = request["host"]
    try:
        values = [str(ipaddress.ip_address(host))]
    except ValueError:
        out = run(
            ["getent", "ahosts", host],
            timeout=max(0.1, min(3, deadline - time.monotonic())),
            cap=16384,
            check=False,
        )
        if out["exit_code"] or not out["stdout"]:
            raise Failure(
                "dns_failed", "Hostname resolution failed; no HTTP request was sent."
            )
        try:
            values = sorted(
                set(
                    str(ipaddress.ip_address(line.split()[0]))
                    for line in out["stdout"].splitlines()
                )
            )
        except ValueError:
            raise Failure(
                "dns_failed", "Resolver returned an invalid address."
            ) from None
    for value in values:
        ip = ipaddress.ip_address(value)
        ip = (
            ip.ipv4_mapped
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped
            else ip
        )
        if (
            ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or (ip.is_reserved and not ip.is_loopback)
            or str(ip) == "255.255.255.255"
        ):
            raise Failure(
                "destination_denied",
                "Link-local/metadata, multicast, reserved and unspecified destinations are not supported.",
            )
        if not ip.is_global and request["origin"] not in local_origins:
            raise Failure(
                "destination_denied",
                "Private/loopback destinations require this exact origin in trusted web.local_origins. No HTTP request was sent.",
                "needs_input",
            )
    if not values:
        raise Failure("dns_failed", "No usable address was resolved.")
    return values


class PinnedConnection(http.client.HTTPConnection):
    def __init__(self, request, address, deadline):
        super().__init__(
            request["host"],
            request["port"],
            timeout=max(0.1, deadline - time.monotonic()),
        )
        self.request_spec = request
        self.address = address
        self.deadline = deadline
        self.active_socket = None

    def connect(self):
        ip = ipaddress.ip_address(self.address)
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        raw = socket.socket(family, socket.SOCK_STREAM)
        self.sock = raw
        self.active_socket = raw
        raw.settimeout(max(0.1, min(5, self.deadline - time.monotonic())))
        try:
            raw.connect((self.address, self.port))
            if self.request_spec["scheme"] == "https":
                self.sock = ssl.create_default_context().wrap_socket(
                    raw, server_hostname=self.host
                )
                self.active_socket = self.sock
            self.sock.settimeout(max(0.1, self.deadline - time.monotonic()))
        except BaseException:
            raw.close()
            self.sock = None
            raise


def receive_body(response, request, encoding, sink, check_cancel):
    """Stream retained representation bytes with independent wire and decoded bounds."""
    maximum = request["max_bytes"]
    wire_limit = maximum + 65536 if "destination" in request else 4 * 1048576
    written = encoded = 0
    hasher = hashlib.sha256()
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    limitations = []

    def retain(part):
        nonlocal written
        kept = part[:maximum - written]
        sink.write(kept)
        hasher.update(kept)
        written += len(kept)
        return len(kept) == len(part)

    if request["method"] != "HEAD":
        while not limitations:
            check_cancel()
            packet = response.read1(min(65536, wire_limit - encoded + 1))
            if not packet:
                break
            encoded += len(packet)
            if encoded > wire_limit:
                limitations.append("Encoded response exceeded the wire limit.")
                break
            while packet:
                if decoder is None:
                    chunk, packet = packet, b""
                else:
                    if decoder.eof:
                        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    chunk = decoder.decompress(packet, min(65536, maximum - written + 1))
                    packet = decoder.unused_data if decoder.eof else decoder.unconsumed_tail
                if not retain(chunk):
                    limitations.append("Response body limit reached; remaining bytes were not retained.")
                    break
        if not limitations and response.length:
            limitations.append("Response ended before its advertised Content-Length.")
        if decoder and not decoder.eof and not limitations and response.status not in (204, 304):
            limitations.append("The gzip stream ended before its checksum/trailer.")
    return written, hasher.hexdigest(), limitations


def request_once(request, local_origins, phase, check_cancel, sink=None):
    deadline = time.monotonic() + request["timeout_seconds"]
    phase("resolving")
    check_cancel()
    ips = addresses(request, local_origins, deadline)
    check_cancel()
    # Do not retry another address if the connection/request outcome is uncertain.
    conn = PinnedConnection(request, ips[0], deadline)
    done = threading.Event()
    timed_out = threading.Event()

    def watch():
        while not done.wait(0.05):
            interrupted = False
            try:
                check_cancel()
            except Failure:
                interrupted = True
            if time.monotonic() >= deadline:
                timed_out.set()
                interrupted = True
            if interrupted:
                if conn.active_socket:
                    try:
                        conn.active_socket.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                return

    monitor = threading.Thread(target=watch, daemon=True)
    monitor.start()
    try:
        phase("connecting")
        conn.connect()
        check_cancel()
        phase("sending")  # persist before emitting the request line/headers/body
        conn.putrequest(
            request["method"],
            request["target"],
            skip_host=True,
            skip_accept_encoding=True,
        )
        for k, v in request["wire_headers"].items():
            conn.putheader(k, v)
        conn.endheaders(
            request["body"].encode("utf-8") if request["has_body"] else None
        )
        phase("receiving")
        response = conn.getresponse()
        header_pairs = response.getheaders()
        if sum(len(k) + len(v) for k, v in header_pairs) > 65536:
            raise Failure(
                "response_headers_too_large", "Response headers exceed 64 KiB."
            )
        headers = {
            k.lower(): v for k, v in header_pairs if k.lower() in RESPONSE_HEADERS
        }
        encoding = headers.get("content-encoding", "identity").lower()
        output = io.BytesIO() if sink is None else sink
        body_bytes, body_hash, limitations = receive_body(response, request, encoding, output, check_cancel)
        complete = not limitations
        if encoding not in ("identity", "gzip", ""):
            limitations.append("Unsupported content encoding " + encoding + "; retained bytes are encoded.")
        check_cancel()
        if timed_out.is_set():
            raise Failure("http_timeout", "Overall HTTP deadline exceeded.")
        return {
            "url": request["url"],
            "method": request["method"],
            "status_code": response.status,
            "http_ok": 200 <= response.status < 300,
            "headers": headers,
            "media_type": headers.get("content-type", "application/octet-stream")
            .split(";")[0]
            .strip()
            .lower(),
            **({"body": output.getvalue()} if sink is None else {}),
            "body_sha256": body_hash,
            "body_bytes": body_bytes,
            "complete": complete,
            "limitations": limitations,
            "content_encoding": encoding,
            "decoded": encoding in ("identity", "gzip", ""),
            "redirect_url": (
                urljoin(request["url"], headers["location"])
                if 300 <= response.status < 400 and headers.get("location")
                else None
            ),
            "connected_address": ips[0],
        }
    except (OSError, http.client.HTTPException, zlib.error) as error:
        check_cancel()
        code = (
            "tls_failed"
            if isinstance(error, ssl.SSLError)
            else (
                "http_timeout"
                if timed_out.is_set() or isinstance(error, TimeoutError)
                else "http_transport_failed"
            )
        )
        raise Failure(
            code,
            "HTTP transport did not complete ("
            + type(error).__name__
            + "); inspect the request journal before another send.",
        ) from None
    finally:
        done.set()
        conn.close()
        monitor.join(timeout=0.2)
