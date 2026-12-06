"""VNForge registry v1. A public record must not depend on client defaults."""

import json
import ntpath
import re
from urllib.parse import urlsplit

MIB = 1024 * 1024
MAX_INDEX = 16 * MIB
MAX_ZIP = 256 * MIB
ID = re.compile(r"[a-z0-9][a-z0-9_-]{1,63}")
FIELDS = "id name author description homepage license runtime trust_tier tags versions".split()
RELEASE = "version min_api download_url sha256 size changelog".split()


class Invalid(ValueError):
    pass


def public_url(url):
    # Keep the URL unambiguous to WinHTTP, urllib and the TLS connection below.
    if (not url.isascii() or len(url) > 8192 or any(ord(c) <= 32 or ord(c) == 127 for c in url)
            or any(c in url for c in "\\#") or not url.startswith("https://")):
        raise Invalid("expected an ASCII HTTPS URL without whitespace, backslash or fragment")
    p = urlsplit(url)
    host = p.hostname or ""
    if (not re.fullmatch(r"[A-Za-z0-9.-]+(?::443)?", p.netloc)
            or len(host) > 253 or "." not in host
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s)
                   for s in host.split("."))
            or host.endswith((".localhost", ".local", ".internal", ".home.arpa"))
            or not re.fullmatch(r"[a-z][a-z0-9-]+", host.split(".")[-1])):
        raise Invalid("expected a public DNS hostname on HTTPS port 443 without credentials")
    return p


def version_key(s):
    return tuple(map(int, re.findall(r"\d+", s)))


def decode(data, label):
    def unique(pairs):
        obj = {}
        for k, v in pairs:
            if k in obj:
                raise Invalid(f"duplicate key {k!r}")
            obj[k] = v
        return obj

    def constant(token):
        raise Invalid(f"invalid JSON constant {token}")

    try:
        source = data.decode("utf-8")
        obj = json.loads(source, object_pairs_hook=unique, parse_constant=constant)
        return obj, source
    except json.JSONDecodeError as exc:
        raise Invalid(f"{label}:{exc.lineno}:{exc.colno}: {exc.msg}") from exc
    except (ValueError, RecursionError) as exc:
        raise Invalid(f"{label}: {exc}") from exc


def field_location(source, label, path):
    # Walk valid JSON only on failure. Missing keys point to the enclosing object.
    decoder = json.JSONDecoder()
    def ws(i):
        while source[i:i+1] in (" ", "\n", "\r", "\t"):
            i += 1
        return i

    i = ws(0)
    for key in path:
        j = ws(i + 1)
        if isinstance(key, int):
            for _ in range(key):
                _, end = decoder.raw_decode(source, j)
                j = ws(ws(end) + 1)
            i = j
        else:
            while source[j:j+1] == '"':
                name, end = decoder.raw_decode(source, j)
                start = ws(ws(end) + 1)
                if name == key:
                    i = start
                    break
                _, end = decoder.raw_decode(source, start)
                j = ws(end)
                if source[j:j+1] != ",":
                    break
                j = ws(j + 1)
    field = "".join(f"[{x}]" if isinstance(x, int) else f".{x}" for x in path)
    return f"{label}:{source.count(chr(10), 0, i)+1}: {field.lstrip('.') or '$'}"


def field_error(source, label, path, message):
    raise Invalid(f"{field_location(source, label, path)}: {message}")


def manifest(data, label, filename):
    item, source = decode(data, label)
    def fail(path, msg):
        field_error(source, label, path, msg)

    def keys(obj, required, path):
        if not isinstance(obj, dict):
            fail(path, "expected object")
        for k in required:
            if k not in obj:
                fail((*path, k), "required field missing")
        for k in obj:
            if k not in required:
                fail((*path, k), "unknown field")

    def string(s, path, empty=False):
        if (not isinstance(s, str) or (not empty and not s) or s != s.strip()
                or re.search(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]", s)):
            fail(path, "expected a trimmed UTF-8 string")

    keys(item, FIELDS, ())
    for k in FIELDS[:-2]:
        string(item[k], (k,))
    pid = item["id"]
    if not ID.fullmatch(pid) or ntpath.isreserved(pid) or filename != pid + ".json":
        fail(("id",), "invalid Windows plugin ID or filename does not match")
    if item["runtime"] not in ("bridge", "python"):
        fail(("runtime",), "expected bridge or python")
    if item["trust_tier"] not in ("official", "verified", "community"):
        fail(("trust_tier",), "unknown tier")
    try:
        public_url(item["homepage"])
    except ValueError as exc:
        fail(("homepage",), str(exc))
    if not isinstance(item["tags"], list):
        fail(("tags",), "expected array")
    for i, tag in enumerate(item["tags"]):
        string(tag, ("tags", i))
    versions = item["versions"]
    if not isinstance(versions, list) or not versions:
        fail(("versions",), "expected non-empty array")
    seen = set()
    for i, v in enumerate(versions):
        root = ("versions", i)
        keys(v, RELEASE, root)
        for k in RELEASE:
            if k != "size":
                string(v[k], (*root, k), empty=k == "changelog")
        if len(v["version"]) > 100 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*(?:[-+][0-9A-Za-z.-]+)?", v["version"]):
            fail((*root, "version"), "invalid MDK version")
        key = version_key(v["version"])
        if key in seen:
            fail((*root, "version"), "duplicate numeric version in VNForge sort order")
        seen.add(key)
        if not re.fullmatch(r"[0-9]{1,9}\.[0-9]{1,9}", v["min_api"]):
            fail((*root, "min_api"), "expected major.minor")
        try:
            public_url(v["download_url"])
        except ValueError as exc:
            fail((*root, "download_url"), str(exc))
        if not re.fullmatch(r"[0-9a-fA-F]{64}", v["sha256"]):
            fail((*root, "sha256"), "expected 64 hexadecimal digits")
        if type(v["size"]) is not int or not 0 < v["size"] <= MAX_ZIP:
            fail((*root, "size"), "expected 1..268435456 ZIP bytes")
    return item


def index_bytes(records):
    plugins = []
    for item in sorted(records, key=lambda m: m["id"]):
        canonical = {k: item[k] for k in FIELDS}
        canonical["versions"] = [
            {k: v[k] for k in RELEASE}
            for v in sorted(item["versions"], key=lambda v: version_key(v["version"]), reverse=True)
        ]
        plugins.append(canonical)
    raw = (json.dumps({"schema": 1, "plugins": plugins}, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(raw) > MAX_INDEX:
        raise Invalid("dist/index.json: exceeds 16 MiB")
    return raw
