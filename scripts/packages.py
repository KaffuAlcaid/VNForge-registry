"""Inspect bytes only. No extraction, plugin imports, environment proxies or credentials."""

from contextlib import contextmanager
import hashlib
import http.client
import ipaddress
import ntpath
import re
import socket
import ssl
import stat
import struct
import tempfile
import time
import unicodedata
from urllib.parse import urljoin
import zipfile

from schema import Invalid, MAX_ZIP, MIB, decode, public_url

CHUNK = 64 * 1024
MAX_EXPANDED = 512 * MIB
MAX_FILES = 8192
MAX_DESCRIPTOR = MIB
MAX_REDIRECTS = 5


def public_addresses(host):
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for family, _, _, _, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved
                or (family == socket.AF_INET6 and
                    (ip not in ipaddress.IPv6Network("2000::/3") or ip.sixtofour or ip.teredo))):
            raise Invalid(f"{host}: DNS returned a non-public address")
    if not addresses:
        raise Invalid(f"{host}: no addresses")
    return addresses


def remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise Invalid("download timed out")
    return min(15, left)


@contextmanager
def request(p, deadline):
    host = p.hostname
    ctx = ssl.create_default_context()
    addresses = public_addresses(host)
    last = None
    for family, kind, proto, _, addr in addresses:
        with socket.socket(family, kind, proto) as tcp:
            tcp.settimeout(remaining(deadline))
            try:
                tcp.connect(addr)  # Connect to the checked sockaddr, never resolve host again.
            except OSError as exc:
                last = exc
                continue
            with ctx.wrap_socket(tcp, server_hostname=host) as tls:
                conn = http.client.HTTPSConnection(host, context=ctx)
                conn.sock = tls
                conn.auto_open = False
                try:
                    path = (p.path or "/") + ("?" + p.query if p.query else "")
                    conn.request("GET", path, headers={"User-Agent": "VNForge-registry/1", "Accept-Encoding": "identity"})
                    with conn.getresponse() as response:
                        yield response
                finally:
                    conn.close()
                return
    raise OSError(f"{host}: connection failed: {last}")


def check_stream(stream, out, entry, version, deadline=None):
    size = 0
    digest = hashlib.sha256()
    limit = min(version["size"], MAX_ZIP)
    read = getattr(stream, "read1", stream.read)
    while True:
        if deadline is not None:
            remaining(deadline)
        block = read(min(CHUNK, limit - size + 1))
        if not block:
            break
        size += len(block)
        if size > limit:
            raise Invalid(f"size: exceeds declared size or {MAX_ZIP} byte limit")
        digest.update(block)
        out.write(block)
    if size != version["size"]:
        raise Invalid(f"size: expected {version['size']}, received {size}")
    if digest.hexdigest() != version["sha256"].lower():
        raise Invalid("sha256: ZIP digest mismatch")
    out.seek(0)
    inspect_zip(out, entry, version)


def check_online(entry, version):
    url = version["download_url"]
    seen = set()
    deadline = time.monotonic() + 180
    for hop in range(MAX_REDIRECTS + 1):
        p = public_url(url)
        if url in seen:
            raise Invalid("download_url: redirect loop")
        seen.add(url)
        with request(p, deadline) as r:
            if r.status in (301, 302, 303, 307, 308):
                location = r.getheader("Location")
                if not location or hop == MAX_REDIRECTS:
                    raise Invalid("download_url: missing Location or too many redirects")
                if any(ord(c) <= 32 or ord(c) == 127 for c in location) or "\\" in location:
                    raise Invalid("download_url: invalid redirect")
                url = urljoin(url, location)
                continue
            if r.status != 200:
                raise Invalid(f"download_url: {p.hostname} returned HTTP {r.status}")
            length = r.getheader("Content-Length")
            if length is not None and (not re.fullmatch("[0-9]{1,12}", length)
                                       or int(length) != version["size"]):
                raise Invalid("size: Content-Length differs from manifest")
            with tempfile.TemporaryFile() as out:
                check_stream(r, out, entry, version, deadline)
            return


def central_directory(f):
    # Bound ZipFile's central directory allocation before it constructs ZipInfo objects.
    size = f.seek(0, 2)
    start = max(0, size - 65557)
    f.seek(start)
    tail = f.read()
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0 or pos + 22 > len(tail):
        raise Invalid("ZIP: missing end of central directory")
    disk, cd, n1, n2, length, offset, comment = struct.unpack_from("<4H2LH", tail, pos + 4)
    end = start + pos
    if (disk or cd or n1 != n2 or not 0 < n2 <= MAX_FILES
            or length > 4 * MIB or offset + length != end or pos + 22 + comment != len(tail)):
        raise Invalid("ZIP: invalid or oversized central directory")
    if end >= 20:
        f.seek(end - 20)
        if f.read(4) == b"PK\x06\x07":
            raise Invalid("ZIP: ZIP64 directories not supported")
    return n2


def path_parts(name):
    parts = name.removesuffix("/").split("/")
    if ("\\" in name or ":" in name or len(name) > 1024 or len(parts) > 64
            or any(not s or s in (".", "..") or ntpath.isreserved(s)
                   or re.search(r"~[0-9]", s) or "\x00" in s for s in parts)):
        raise Invalid(f"ZIP: unsafe Windows path {name!r}")
    return parts


def inspect_zip(f, entry, version):
    count = central_directory(f)
    with zipfile.ZipFile(f) as z:
        if len(z.infolist()) != count:
            raise Invalid("ZIP: inconsistent member count")
        names = {}
        explicit = set()
        total = 0
        descriptors = []
        for info in z.infolist():
            parts = path_parts(info.orig_filename)
            if info.filename != info.orig_filename:
                raise Invalid(f"ZIP: stored name differs from extraction name: {info.orig_filename!r}")
            directory = info.is_dir()
            mode = stat.S_IFMT(info.external_attr >> 16)
            if (mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
                    or info.external_attr & 0x400 or info.flag_bits & 1
                    or info.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)):
                raise Invalid(f"ZIP: link, special file, encryption or unsupported compression: {info.filename!r}")
            for i in range(1, len(parts) + 1):
                name = "/".join(parts[:i])
                key = unicodedata.normalize("NFC", name).casefold()
                value = name, i < len(parts) or directory
                if key in names and names[key] != value:
                    raise Invalid(f"ZIP: case or file/directory collision: {name!r}")
                names[key] = value
            if key in explicit:
                raise Invalid(f"ZIP: duplicate member: {name!r}")
            explicit.add(key)
            total += info.file_size
            if total > MAX_EXPANDED or (directory and info.file_size):
                raise Invalid("ZIP: expanded size exceeds limit or directory contains data")
            if parts[-1].casefold() == "plugin.json":
                if directory or parts[-1] != "plugin.json" or len(parts) > 2 or info.file_size > MAX_DESCRIPTOR:
                    raise Invalid("ZIP: invalid plugin.json path or size")
                descriptors.append(info)
        if len(descriptors) != 1:
            raise Invalid("ZIP: expected exactly one plugin.json")
        descriptor = descriptors[0]
        prefix = descriptor.filename.removesuffix("plugin.json")
        if prefix and (prefix.startswith(".") or any(not i.filename.startswith(prefix) for i in z.infolist())):
            raise Invalid("ZIP: plugin.json must be at root or inside a single visible wrapper directory")
        raw, _ = decode(z.read(descriptor), descriptor.filename)
        if not isinstance(raw, dict) or type(raw.get("schema")) is not int or raw["schema"] != 1:
            raise Invalid("plugin.json.schema: expected 1")
        for k, expected in (("id", entry["id"]), ("version", version["version"]),
                            ("runtime", entry["runtime"]), ("min_api", version["min_api"])):
            if raw.get(k) != expected:
                raise Invalid(f"plugin.json.{k}: expected {expected!r}, got {raw.get(k)!r}")
        cmd = raw.get("entry", "__init__.py" if entry["runtime"] == "python" else None)
        if isinstance(cmd, dict):
            cmd = cmd.get("command", cmd.get("file"))
        cmd = [cmd] if isinstance(cmd, str) else cmd
        if not isinstance(cmd, list) or not cmd or not all(isinstance(s, str) and s.strip() for s in cmd):
            raise Invalid("plugin.json.entry: missing or invalid entry")
        if entry["runtime"] == "python" and (len(cmd) != 1 or not cmd[0].lower().endswith(".py")):
            raise Invalid("plugin.json.entry: expected one Python file")
        if not (entry["runtime"] == "bridge" and cmd[0] in ("py", "python")):
            path_parts(cmd[0])
            if prefix + cmd[0] not in z.namelist() or cmd[0].endswith("/"):
                raise Invalid("plugin.json.entry: file not in package")
        # Read every local header and payload, including CRC and overlap checks.
        for info in z.infolist():
            with z.open(info) as src:
                while src.read(CHUNK):
                    pass
