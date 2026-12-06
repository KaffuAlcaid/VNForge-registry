import copy
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_index
import packages
import schema
import validate


def plugin(pid="demo", version="1.0"):
    return dict(schema=1, id=pid, name=pid, version=version, min_api="1.0", runtime="python",
                entry="entry.py")


def make_zip(descriptor=None, *, wrapper="", extra=()):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(wrapper + "plugin.json", json.dumps(descriptor or plugin()))
        z.writestr(wrapper + "entry.py", b"# inert test fixture\n")
        for name, content in extra:
            z.writestr(name, content)
    return data.getvalue()


def record(pid="demo", version="1.0", data=None):
    if data is None:
        data = make_zip(plugin(pid, version))
    home = "https://github.com/example/" + pid
    return dict(id=pid, name=pid, author="example", description="test plugin", homepage=home,
                license="MIT", runtime="python", trust_tier="community", tags=[],
                versions=[dict(version=version, min_api="1.0", sha256=hashlib.sha256(data).hexdigest(),
                               size=len(data), download_url=f"{home}/releases/download/v{version}/plugin.zip",
                               changelog="")])


def save(root, m):
    path = root / "manifests" / (m["id"] + ".json")
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(m, indent=2), encoding="utf-8")
    return path


class SchemaTests(unittest.TestCase):
    def parse(self, m, filename="demo.json"):
        return schema.manifest(json.dumps(m, indent=2).encode(), "manifests/" + filename, filename)

    def test_schema_and_field_locations(self):
        self.assertEqual(self.parse(record())["runtime"], "python")
        for key, value in [("id", "con"), ("id", "Demo"), ("runtime", "native"), ("tags", "bad"),
                           ("tags", [None]), ("trust_tier", "owner"), ("name", ""), ("versions", [])]:
            with self.subTest(key=key, value=value), self.assertRaisesRegex(schema.Invalid, r"\.json:\d+:"):
                self.parse({**record(), key: value})
        with self.assertRaisesRegex(schema.Invalid, "filename"):
            self.parse(record(), "other.json")
        for field, bad in [("size", True), ("size", 0), ("size", schema.MAX_ZIP + 1), ("sha256", "0"*63),
                           ("min_api", "1.0garbage"), ("version", "../1"), ("download_url", "file:///example.zip")]:
            m = record()
            m["versions"][0][field] = bad
            with self.subTest(field=field), self.assertRaisesRegex(schema.Invalid, rf"versions\[0\]\.{field}"):
                self.parse(m)
        m = record()
        del m["versions"][0]["sha256"]
        with self.assertRaisesRegex(schema.Invalid, r"versions\[0\]\.sha256: required"):
            self.parse(m)
        for data in [b'{"id":1,"id":2}', b'{"value":NaN}', b'\xef\xbb\xbf{}', b'{"x":\n}']:
            with self.subTest(data=data), self.assertRaises(schema.Invalid):
                schema.decode(data, "x")

    def test_determinism_and_index_limit(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            m = record("zzz", "1.9")
            m["versions"] += record("zzz", "1.10")["versions"]
            save(root, m)
            save(root, record("aaa"))
            path = build_index.build(root)
            raw = path.read_bytes()
            self.assertTrue(raw.startswith(b'{\n  "schema": 1,'))
            self.assertNotIn(b"\r", raw)
            items = json.loads(raw)["plugins"]
            self.assertEqual([x["id"] for x in items], ["aaa", "zzz"])
            self.assertEqual([v["version"] for v in items[1]["versions"]], ["1.10", "1.9"])
            m["versions"].reverse()
            save(root, dict(reversed(m.items())))
            self.assertEqual(build_index.build(root).read_bytes(), raw)
            m["versions"].append({**m["versions"][0], "version": "01.10"})
            with self.assertRaisesRegex(schema.Invalid, "duplicate numeric"):
                self.parse(m, "zzz.json")
            with patch("schema.MAX_INDEX", len(raw) - 1), self.assertRaisesRegex(schema.Invalid, "16 MiB"):
                build_index.build(root)
            self.assertEqual(path.read_bytes(), raw)


class PackageTests(unittest.TestCase):
    def verify(self, data, edit=None):
        m = record(data=data)
        v = m["versions"][0]
        if edit:
            v.update(edit)
        packages.check_stream(io.BytesIO(data), io.BytesIO(), m, v)

    def test_real_zip_bytes_and_wrapper(self):
        for wrapper in ("", "demo/"):
            self.verify(make_zip(wrapper=wrapper))

    def test_digest_size_crc_and_truncation(self):
        data = make_zip()
        for edit, msg in [({"sha256": "0"*64}, "sha256"), ({"size": len(data)-1}, "size"),
                          ({"size": len(data)+1}, "size")]:
            with self.subTest(edit=edit), self.assertRaisesRegex(schema.Invalid, msg):
                self.verify(data, edit)
        with self.assertRaisesRegex(schema.Invalid, "central directory"):
            self.verify(data[:-22])
        stored = io.BytesIO()
        with zipfile.ZipFile(stored, "w") as z:
            z.writestr("plugin.json", json.dumps(plugin()))
            z.writestr("entry.py", b"payload A")
        with self.assertRaisesRegex(zipfile.BadZipFile, "CRC"):
            self.verify(stored.getvalue().replace(b"payload A", b"payload B"))

    def test_paths_and_windows_collisions(self):
        # Windows' ZIP writer normalizes backslashes before serializing them.
        with self.assertRaises(schema.Invalid):
            packages.path_parts("a\\marker")
        for name in ("../marker", "/marker", "C:/marker", "file:stream", "aux.txt",
                     "trailing.", "ENTRY.py", "entry.py/sub", "Plugin.JSON"):
            with self.subTest(name=name), self.assertRaises(schema.Invalid):
                self.verify(make_zip(extra=[(name, b"")]))
        for extra in [[("Dir/a", b""), ("dir/b", b"")], [("sub/plugin.json", b"{}")]]:
            with self.subTest(extra=extra), self.assertRaises(schema.Invalid):
                self.verify(make_zip(extra=extra))
        link = zipfile.ZipInfo("link")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        with self.assertRaisesRegex(schema.Invalid, "link"):
            self.verify(make_zip(extra=[(link, b"entry.py")]))

    def test_descriptor_contract(self):
        for k, v in [("id", "other"), ("version", "2.0"), ("runtime", "bridge"), ("min_api", "2.0"),
                     ("schema", True), ("entry", "missing.py")]:
            with self.subTest(field=k), self.assertRaisesRegex(schema.Invalid, "plugin.json." + k):
                self.verify(make_zip({**plugin(), k: v}))

    def test_expansion_and_stream_limits(self):
        data = make_zip(extra=[("zeros", bytes(2000))])
        with patch("packages.MAX_EXPANDED", 1000), self.assertRaisesRegex(schema.Invalid, "expanded size"):
            self.verify(data)
        src = io.BytesIO(bytes(1000))
        m = record()
        with patch("packages.MAX_ZIP", 100), self.assertRaisesRegex(schema.Invalid, "size"):
            packages.check_stream(src, io.BytesIO(), m, {**m["versions"][0], "size": 999})
        self.assertEqual(src.tell(), 101)
        with patch("packages.MAX_FILES", 1), self.assertRaisesRegex(schema.Invalid, "central directory"):
            self.verify(data)


class Reply(io.BytesIO):
    def __init__(self, status, body=b"", **headers):
        super().__init__(body)
        self.status = status
        self.getheader = headers.get


class NetworkTests(unittest.TestCase):
    def test_dns_and_scheme_policy(self):
        for url in ["http://example.org/a", "file:///test", "https://localhost/", "https://127.0.0.1/",
                    "https://a.example:8080/", "https://user@a.example/", "https://a.example\\foo",
                    "https://[::1]/", "https://a.example/#frag"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                schema.public_url(url)
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        for ip in ("127.0.0.1", "169.254.169.254", "192.168.1.1", "100.64.0.1", "224.0.0.1", "::1"):
            row = (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
            with patch("socket.getaddrinfo", return_value=[public, row]), self.subTest(ip=ip), self.assertRaises(schema.Invalid):
                packages.public_addresses("cdn.example")

    def test_each_redirect_and_remote_stream(self):
        data = make_zip()
        m = record(data=data)
        version = m["versions"][0]
        seen = []
        def fetch(p, deadline):
            seen.append(p.hostname)
            if len(seen) == 1:
                return Reply(302, Location="https://cdn.example/pkg?sig=123")
            return Reply(200, data, **{"Content-Length": str(len(data))})
        with patch("packages.request", side_effect=fetch):
            packages.check_online(m, version)
        self.assertEqual(seen, ["github.com", "cdn.example"])
        for replies, msg in [([Reply(302, Location="/next"), Reply(302, Location="/next")], "loop"),
                             ([Reply(302, Location="http://cdn.example/x")], "HTTPS"),
                             ([Reply(302, Location="https://127.0.0.1/x")], "public"),
                             ([Reply(302, Location=f"/hop{i}") for i in range(6)], "redirects"),
                             ([Reply(404)], "404"), ([Reply(200, **{"Content-Length": "999999999"})], "size"),
                             ([Reply(200, data+b"x")], "size")]:
            with patch("packages.request", side_effect=replies), self.subTest(msg=msg), self.assertRaisesRegex(schema.Invalid, msg):
                packages.check_online(m, version)

    def test_connection_uses_validated_address_and_original_tls_name(self):
        row = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        with (patch("socket.getaddrinfo", return_value=[row]) as lookup, patch("socket.socket") as sock,
              patch("ssl.create_default_context") as ctx, patch("http.client.HTTPSConnection") as conn):
            with packages.request(schema.public_url("https://cdn.example/p"), packages.time.monotonic()+5):
                pass
            tcp = sock.return_value.__enter__.return_value
            tcp.connect.assert_called_once_with(row[-1])
            lookup.assert_called_once()
            ctx.return_value.wrap_socket.assert_called_once_with(tcp, server_hostname="cdn.example")
            self.assertIs(conn.return_value.auto_open, False)


class GitPolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "commit.gpgsign", "false")
        self.original = record()
        save(self.root, self.original)
        self.base = self.snapshot()

    def git(self, *args):
        return validate.git(self.root, *args).decode().strip()

    def snapshot(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def compare(self, *, owner=False):
        return validate.pr_policy(self.root, self.base, self.snapshot(), owner)

    def test_normal_multiple_and_committed_tree(self):
        m = copy.deepcopy(self.original)
        m["versions"] += record(version="1.10")["versions"]
        save(self.root, m)
        save(self.root, record("another"))
        candidate = self.snapshot()
        save(self.root, {**m, "trust_tier": "official"})
        after, ids = validate.pr_policy(self.root, self.base, candidate, False)
        self.assertEqual(ids, {"another", "demo"})
        self.assertEqual(len(after["demo"]["versions"]), 2)

    def test_privilege_and_relabel(self):
        for tier in ("verified", "official"):
            save(self.root, {**record("third"), "trust_tier": tier})
            with self.subTest(tier=tier), self.assertRaisesRegex(schema.Invalid, "trust_tier"):
                self.compare()
        save(self.root, {**self.original, "trust_tier": "verified"})
        self.compare(owner=True)
        self.base = self.git("rev-parse", "HEAD")
        m = {**self.original, "trust_tier": "verified", "description": "changed"}
        save(self.root, m)
        with self.assertRaisesRegex(schema.Invalid, "protected tier"):
            self.compare()
        save(self.root, {**m, "trust_tier": "community"})
        with self.assertRaisesRegex(schema.Invalid, "protected tier"):
            self.compare()

    def test_history_fields_never_change_even_for_owner(self):
        for k, value in [("download_url", "https://different.example/file.zip"), ("size", 17),
                         ("sha256", "0"*64), ("min_api", "2.0"), ("changelog", "replaced")]:
            m = copy.deepcopy(self.original)
            m["versions"][0][k] = value
            save(self.root, m)
            with self.subTest(k=k), self.assertRaisesRegex(schema.Invalid, f"{k}: published version"):
                self.compare(owner=True)
        save(self.root, record(version="2.0"))
        with self.assertRaisesRegex(schema.Invalid, "removed"):
            self.compare()
        (self.root / "manifests/demo.json").unlink()
        with self.assertRaisesRegex(schema.Invalid, "deleting"):
            self.compare()

    def test_direct_index_and_infrastructure_edits(self):
        p = self.root / "dist/index.json"
        p.parent.mkdir()
        p.write_text("{}")
        head = self.snapshot()
        for owner in (False, True):
            with self.assertRaisesRegex(schema.Invalid, "only the main"):
                validate.pr_policy(self.root, self.base, head, owner)
        self.base = head
        for name in ("scripts/validate.py", "example.ZIP", "example.exe", "example.DLL", "a.pyc",
                     "__pycache__/example.pyc", ".github/workflows/review.yml"):
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text("fixture")
            with self.subTest(name=name), self.assertRaisesRegex(schema.Invalid, "PR path"):
                self.compare()
            self.base = self.git("rev-parse", "HEAD")

    def test_publisher_and_runtime(self):
        m = copy.deepcopy(self.original)
        m["versions"] += record("unrelated", "2.0")["versions"]
        save(self.root, m)
        with self.assertRaisesRegex(schema.Invalid, "publishing location"):
            self.compare()
        save(self.root, {**self.original, "runtime": "bridge"})
        with self.assertRaisesRegex(schema.Invalid, "reinterpret"):
            self.compare(owner=True)

    def test_shared_host_does_not_establish_publisher_identity(self):
        old = {"version": "1.0", "download_url": "https://cdn.example/team/demo-v1.0.zip"}
        for location, ok in [("team/demo-v2.0.zip", True), ("other/demo-v2.0.zip", False),
                             ("team/demo-v2.0.zip?tenant=other", False)]:
            self.assertEqual(validate.same_publisher(old, {"version": "2.0",
                             "download_url": "https://cdn.example/" + location}), ok)


class MarketplaceIntegration(unittest.TestCase):
    @unittest.skipUnless(os.getenv("VNFORGE_SOURCE") or os.getenv("VNFORGE_PSB_ZIP"),
                         "set VNFORGE_SOURCE and VNFORGE_PSB_ZIP for the real host integration")
    def test_real_marketplace(self):
        # Only redirect portable state. Fetching, parsing, installing, QSettings and reload are real.
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(Path(os.environ["VNFORGE_SOURCE"]).resolve()))
        from vnforge import loader, marketplace, media
        from vnforge.api.v1 import check_api_compatibility
        asset = Path(os.environ["VNFORGE_PSB_ZIP"]).resolve()
        index = build_index.build(ROOT)
        stop = Event()
        entries = marketplace.fetch_registry(index.as_uri(), stop)
        entry = next(e for e in entries if e.id == "psb-emote")
        chosen = entry.latest_compatible()
        self.assertEqual((chosen.version, entry.runtime, entry.trust_tier), ("0.1.1", "bridge", "community"))
        self.assertTrue(check_api_compatibility(chosen.min_api)[0])
        public = next(m for m in json.loads(index.read_bytes())["plugins"] if m["id"] == entry.id)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mirror = root / "local-index.json"
            def read_variant(records):
                mirror.write_text(json.dumps({"schema": 1, "plugins": [dict(public, versions=records)]}), encoding="utf-8")
                return marketplace.fetch_registry(mirror.as_uri(), stop)[0]
            local = next(dict(v, download_url=asset.as_uri()) for v in public["versions"] if v["version"] == chosen.version)
            probe = read_variant([dict(local, version="1.9"), dict(local, version="2", min_api="2.0"),
                                  dict(local, version="1.10")])
            self.assertEqual([v.version for v in probe.versions], ["2", "1.10", "1.9"])
            self.assertEqual(probe.latest_compatible().version, "1.10")
            unavailable = read_variant([dict(local, min_api="2.0")]).latest_compatible()
            self.assertFalse(check_api_compatibility(unavailable.min_api)[0])
            def install(candidate):
                v = candidate.latest_compatible()
                self.assertTrue(check_api_compatibility(v.min_api)[0])
                raw = marketplace.fetch_url_bytes(v.download_url, stop)
                return marketplace.install_plugin_from_zip_bytes(raw, expected_id=candidate.id,
                    expected_sha256=v.sha256, expected_runtime=candidate.runtime, expected_version=v.version)
            with (patch.object(loader, "app_dir", return_value=root), patch.object(media, "app_dir", return_value=root),
                  patch.dict(os.environ, VNFORGE_EXTRA_PLUGINS="")):
                result = install(read_variant([local]))
                actual = loader.MANAGER.records[result.id]
                self.assertEqual(actual.folder, root / "plugins" / entry.id)
                self.assertTrue(actual.enabled and actual.compatible and actual.decoders and not actual.error)
                self.assertTrue((root / "data/settings.ini").is_file())
                exe = actual.folder / result.entry[0]
                digest = hashlib.sha256(exe.read_bytes()).digest()
                bad = ("1" if local["sha256"][0] == "0" else "0") + local["sha256"][1:]
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    install(read_variant([dict(local, sha256=bad)]))
                self.assertEqual(hashlib.sha256(exe.read_bytes()).digest(), digest)
                print(f"VNForge file index: {index.as_uri()}; real ZIP: {asset.name}; installed {result.id} "
                      f"{result.version} ({result.runtime}, API {result.min_api}); decoder loaded; "
                      "1.10 selected over 1.9; API 2.0 rejected; altered SHA-256 refused, installed file unchanged.")


if __name__ == "__main__":
    unittest.main()
