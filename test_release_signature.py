"""release_signature.py: is this tree the release that was signed?

  TestEd25519     the RFC 8032 test vectors, and what must not verify.
  TestMinisign    signatures made here and, when it is installed, by minisign.
  TestTree        a signed release tree, then every way it can be altered.
  TestCommandLine, TestCopies   the two commands; the copy in bootstrap.sh.

Other tests import make_key() and sign_tree() to build signed releases, or
allow_unsigned() when they are about something else. The keys are made from
fixed seeds here and sign nothing real.
"""
import base64
import contextlib
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import release_signature as rs

REPO = Path(__file__).resolve().parent


class TestKey:
    """A minisign key pair for tests. Signing here is not constant-time and
    must never be used for a real key."""
    __test__ = False

    def __init__(self, name):
        seed = hashlib.sha256(b"aerodrome test key " + name.encode()).digest()
        h = hashlib.sha512(seed).digest()
        a = int.from_bytes(h[:32], "little")
        self._a = (a & ((1 << 254) - 8)) | (1 << 254)
        self._prefix = h[32:]
        self.raw = self._encode(rs._mul(self._a, rs._BASE))
        self.id = hashlib.sha256(self.raw).digest()[:8]
        self.public = base64.b64encode(b"Ed" + self.id + self.raw).decode()

    @staticmethod
    def _encode(p):
        inv = pow(p[2], rs._P - 2, rs._P)
        x, y = p[0] * inv % rs._P, p[1] * inv % rs._P
        return (y | ((x & 1) << 255)).to_bytes(32, "little")

    def ed25519(self, msg):
        r = int.from_bytes(hashlib.sha512(self._prefix + msg).digest(), "little") % rs._L
        big_r = self._encode(rs._mul(r, rs._BASE))
        h = int.from_bytes(hashlib.sha512(big_r + self.raw + msg).digest(), "little") % rs._L
        return big_r + ((r + h * self._a) % rs._L).to_bytes(32, "little")

    def minisign(self, data, comment="Aerodrome test"):
        sig = self.ed25519(hashlib.blake2b(data, digest_size=64).digest())
        both = self.ed25519(sig + comment.encode())
        return ("untrusted comment: test signature\n"
                + base64.b64encode(b"ED" + self.id + sig).decode() + "\n"
                + f"trusted comment: {comment}\n"
                + base64.b64encode(both).decode() + "\n")


def make_key(name="main"):
    return TestKey(name)


def allow_unsigned(case):
    """For a test about something else, whose releases aren't signed."""
    p = mock.patch.object(rs, "ENFORCE", False)
    p.start()
    case.addCleanup(p.stop)


def sign_tree(root, version, key):
    """Add RELEASE-MANIFEST and its signature to a release tree."""
    text = rs.build_manifest(root, version)
    (Path(root) / rs.MANIFEST).write_text(text, encoding="utf-8")
    (Path(root) / rs.SIGNATURE).write_text(key.minisign(text.encode()), encoding="utf-8")


class TestEd25519(unittest.TestCase):
    # RFC 8032, section 7.1, tests 1-3: public key, message, signature
    VECTORS = (
        ("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
         "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
         "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
        ("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
         "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
         "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
        ("fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
         "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
         "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
    )

    def test_rfc_vectors(self):
        for pub, msg, sig in self.VECTORS:
            pub, msg, sig = (bytes.fromhex(x) for x in (pub, msg, sig))
            self.assertTrue(rs.ed25519_verify(pub, msg, sig))
            self.assertFalse(rs.ed25519_verify(pub, msg + b"x", sig))
            for i in (0, 31, 32, 63):
                bad = bytearray(sig)
                bad[i] ^= 1
                self.assertFalse(rs.ed25519_verify(pub, msg, bytes(bad)), i)

    def test_s_must_be_reduced(self):
        pub, msg, sig = (bytes.fromhex(x) for x in self.VECTORS[1])
        s = int.from_bytes(sig[32:], "little") + rs._L      # same residue, other bytes
        self.assertFalse(rs.ed25519_verify(pub, msg, sig[:32] + s.to_bytes(32, "little")))

    def test_junk(self):
        good = bytes.fromhex(self.VECTORS[0][0])
        self.assertFalse(rs.ed25519_verify(b"", b"", b""))
        self.assertFalse(rs.ed25519_verify(b"\xff" * 32, b"", b"\0" * 64))
        self.assertFalse(rs.ed25519_verify(good, b"", b"\xff" * 64))


class TestMinisign(unittest.TestCase):
    def setUp(self):
        self.key, self.spare = make_key(), make_key("spare")

    def refused(self, data, text, keys):
        with self.assertRaises(rs.SignatureError) as cm:
            rs.verify_minisign(data, text, keys)
        return cm.exception.code

    def test_either_key(self):
        keys = (self.key.public, self.spare.public)
        for k in (self.key, self.spare):
            self.assertEqual(rs.verify_minisign(b"data", k.minisign(b"data"), keys), k.public)

    def test_refusals(self):
        text, keys = self.key.minisign(b"data"), (self.key.public,)
        self.assertEqual(self.refused(b"datA", text, keys), "bad_signature")
        self.assertEqual(self.refused(b"data", text, (self.spare.public,)), "unknown_key")
        self.assertEqual(self.refused(b"data", text, ()), "unknown_key")
        self.assertEqual(self.refused(b"data", text.replace("Aerodrome test", "other"), keys),
                         "bad_signature")
        for junk in ("", "x", text.replace("\n", ""), text + "more\n", "\n\n\n\n",
                     text.replace("untrusted", "un"), re.sub(r"(?m)^RU", "!!", text)):
            self.assertEqual(self.refused(b"data", junk, keys), "bad_signature", junk)

    def test_a_key_id_alone_proves_nothing(self):
        other = make_key("other")
        other.id = self.key.id
        self.assertEqual(self.refused(b"data", other.minisign(b"data"), (self.key.public,)),
                         "bad_signature")

    @unittest.skipUnless(shutil.which("minisign"), "minisign isn't installed")
    def test_real_minisign_agrees_both_ways(self):
        with tempfile.TemporaryDirectory(prefix="aerodrome-sig-test-") as d:
            def mini(*a):
                return subprocess.run(["minisign", *a], cwd=d, capture_output=True, text=True,
                                      stdin=subprocess.DEVNULL, timeout=60)
            self.assertEqual(mini("-G", "-W", "-p", "k.pub", "-s", "k.key").returncode, 0)
            pub = Path(d, "k.pub").read_text().splitlines()[1]
            Path(d, "f").write_bytes(b"file list\n")
            r = mini("-S", "-s", "k.key", "-m", "f", "-x", "f.sig", "-t", "Aerodrome v9.9.9")
            self.assertEqual(r.returncode, 0, r.stderr)
            text = Path(d, "f.sig").read_text()
            self.assertEqual(rs.verify_minisign(b"file list\n", text, (pub,)), pub)
            Path(d, "f.sig").write_text(self.key.minisign(b"file list\n"))
            r = mini("-V", "-m", "f", "-x", "f.sig", "-P", self.key.public)
            self.assertEqual(r.returncode, 0, r.stderr)


class TestTree(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(prefix="aerodrome-sig-test-")
        self.addCleanup(d.cleanup)
        self.root = Path(d.name) / "release"
        for rel, text in {"VERSION": "9.9.9\n", "main.py": "# main\n", "static/a b.js": "x\n",
                          "docs/é.md": "é\n", "update/UPDATE_README.md": "docs\n"}.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        self.key = make_key()
        sign_tree(self.root, "9.9.9", self.key)

    def check(self, **kw):
        return rs.check_tree(self.root, **{"public_keys": (self.key.public,), **kw})

    def assertRefused(self, code, *files, **kw):
        r = self.check(**kw)
        self.assertFalse(r["signed"], r)
        self.assertEqual((r["code"], r["files"]), (code, list(files)), r)

    def test_signed(self):
        self.assertEqual(self.check(), {"signed": True, "code": "ok", "message": "Signed release.",
                                        "files": [], "key": self.key.public})

    def test_changed_missing_extra(self):
        (self.root / "main.py").write_text("# other\n")
        self.assertRefused("files_differ", "main.py (changed)")
        (self.root / "main.py").unlink()
        self.assertRefused("files_differ", "main.py (missing)")
        (self.root / "json.py").write_text("")
        (self.root / "static" / "__pycache__").mkdir()
        (self.root / "static" / "__pycache__" / "a.pyc").write_text("")
        self.assertRefused("files_differ", "json.py (extra)", "main.py (missing)",
                           "static/__pycache__/a.pyc (extra)")

    def test_symlinks(self):
        same = self.root.parent / "same.py"
        same.write_text("# main\n")
        (self.root / "main.py").unlink()
        (self.root / "main.py").symlink_to(same)          # same bytes, still refused
        (self.root / "lib").symlink_to(self.root.parent)
        r = self.check()
        self.assertEqual(r["code"], "files_differ")
        self.assertIn("lib (extra)", r["files"])
        self.assertIn("main.py (missing)", r["files"])

    def test_symlinked_folder_with_the_right_files(self):
        shutil.move(self.root / "static", self.root.parent / "elsewhere")
        (self.root / "static").symlink_to(self.root.parent / "elsewhere")
        r = self.check()
        self.assertFalse(r["signed"])
        self.assertIn("static/a b.js (missing)", r["files"])

    def test_skip_is_neither_extra_nor_missing(self):
        (self.root / "config.yaml").write_text("mine\n")
        shutil.rmtree(self.root / "update")
        self.assertRefused("files_differ", "config.yaml (extra)", "update/UPDATE_README.md (missing)")
        self.assertTrue(self.check(skip={"config.yaml", "update"})["signed"])

    def test_no_signature(self):
        (self.root / rs.SIGNATURE).unlink()
        self.assertRefused("unsigned")
        (self.root / rs.MANIFEST).unlink()
        self.assertRefused("unsigned")

    def test_edited_manifest(self):
        p = self.root / rs.MANIFEST
        (self.root / "main.py").write_text("# other\n")
        p.write_text(rs.build_manifest(self.root, "9.9.9"), encoding="utf-8")
        self.assertRefused("bad_signature")

    def test_another_versions_signature(self):
        other = self.root.parent / "other"
        shutil.copytree(self.root, other)
        (other / "VERSION").write_text("9.9.8\n")
        for n in (rs.MANIFEST, rs.SIGNATURE):
            (other / n).unlink()
        sign_tree(other, "9.9.8", self.key)
        for n in (rs.MANIFEST, rs.SIGNATURE):
            shutil.copy(other / n, self.root / n)
        self.assertRefused("files_differ", "VERSION (changed)")

    def test_version_line_must_match_the_version_file(self):
        for n in (rs.MANIFEST, rs.SIGNATURE):
            (self.root / n).unlink()
        sign_tree(self.root, "9.9.8", self.key)
        self.assertRefused("wrong_version")

    def test_unreadable_never_raises(self):
        self.assertEqual(rs.check_tree(self.root / "nope")["code"], "unsigned")
        (self.root / rs.MANIFEST).unlink()
        (self.root / rs.MANIFEST).symlink_to(self.root / "VERSION")
        self.assertRefused("bad_signature")
        (self.root / rs.MANIFEST).unlink()
        with open(self.root / rs.MANIFEST, "wb") as f:
            f.truncate(rs._MAX_MANIFEST + 1)
        self.assertRefused("bad_signature")

    def test_strict_manifest(self):
        good = rs.build_manifest(self.root, "9.9.9")
        self.assertEqual(rs.parse_manifest(good.encode())[0], "9.9.9")
        line = good.splitlines()[2]
        for bad in ("", "\n\n\n\n", good[:-1], good + "\n", good + line + "\n", good + "x  y\n",
                    good.replace("manifest 1", "manifest 2"), good.replace("Version: ", "Version:"),
                    good.replace("\n", "\r\n")):
            with self.assertRaises(rs.SignatureError):
                rs.parse_manifest(bad.encode())
        with self.assertRaises(rs.SignatureError):
            rs.parse_manifest(b"\xff\xfe\n\n\n\n")


class TestCommandLine(unittest.TestCase):
    def test_commands(self):
        with tempfile.TemporaryDirectory(prefix="aerodrome-sig-test-") as d:
            Path(d, "VERSION").write_text("9.9.9\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(rs.main(["manifest", d, "9.9.9"]), 0)
            self.assertEqual(out.getvalue(), rs.build_manifest(d, "9.9.9"))
            r = subprocess.run([sys.executable, "-I", str(REPO / "release_signature.py"), "verify", d],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual((r.returncode, r.stdout), (1, "It has no signature.\n"))


class TestCopies(unittest.TestCase):
    def test_bootstrap_carries_this_exact_file(self):
        text = (REPO / "scripts" / "bootstrap.sh").read_text(encoding="utf-8")
        copies = re.findall(r"<<'RELEASE_SIGNATURE_PY'\n(.*?)^RELEASE_SIGNATURE_PY$", text, re.S | re.M)
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0], (REPO / "release_signature.py").read_text(encoding="utf-8"),
                         "copy release_signature.py into scripts/bootstrap.sh again")

    def test_public_keys_are_well_formed(self):
        for k in rs.PUBLIC_KEYS:
            raw = base64.b64decode(k, validate=True)
            self.assertEqual((len(raw), raw[:2]), (42, b"Ed"))
            self.assertIsNotNone(rs._decode(raw[10:]))
        self.assertEqual(len(set(rs.PUBLIC_KEYS)), len(rs.PUBLIC_KEYS))

    def test_unsigned_releases_are_refused(self):
        self.assertIs(rs.ENFORCE, True)
        self.assertGreaterEqual(len(rs.PUBLIC_KEYS), 2, "enforcing needs a spare key")


if __name__ == "__main__":
    unittest.main()
