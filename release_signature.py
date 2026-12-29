"""Is this release tree the one the maintainer signed?

Every release ships two extra files at its top level:

  RELEASE-MANIFEST          the version and the sha256 of every file
  RELEASE-MANIFEST.minisig  a minisign signature of RELEASE-MANIFEST

check_tree() verifies the signature against PUBLIC_KEYS, then every file
against the manifest: a changed, missing, extra or symlinked file fails.
Because the signature covers a list of files and not the zip, it still holds
after the zip is unpacked, however the files got there.

Verify only: nothing here can sign. The signature format is minisign's
(https://jedisct1.github.io/minisign/), so `minisign -Vm RELEASE-MANIFEST
-P <key>` checks the same thing by hand. Standard library only, because
scripts/bootstrap.sh runs this before a venv exists; that script carries a
copy of this file, and test_release_signature.py keeps the two identical.

Command line:
  python3 release_signature.py verify DIR            exit 0 signed, 1 not
  python3 release_signature.py manifest DIR X.Y.Z    prints DIR's manifest
"""
import base64
import binascii
import hashlib
import os
import re
import stat
import sys

# minisign public keys (the second line of a .pub file). A release signed by
# any of them is accepted: the one in use, and a spare kept offline.
PUBLIC_KEYS = (
    "RWQ3uMDLgy8de0xkC/Jw21Rvegf3VbTKSwMS1kJd/pf5rKAnDkOxiomC",
    "RWTdqeKCthbsrWPPOg/B/kIMVH36gNDf5XmhTsEXqxqIQqaDt0uX9isZ",
)

# False: an unsigned release is reported, and still installs. True: refused.
ENFORCE = False

MANIFEST = "RELEASE-MANIFEST"
SIGNATURE = "RELEASE-MANIFEST.minisig"
_HEADER = "Aerodrome release manifest 1"
_MAX_MANIFEST = 4 * 1024 * 1024
_MAX_SIGNATURE = 4096
_LINE = re.compile(r"([0-9a-f]{64})  (.+)")
_VERSION = re.compile(r"Version: ([0-9]+\.[0-9]+\.[0-9]+)")


class SignatureError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# --- Ed25519 verification (RFC 8032, section 5.1) ---------------------------
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _add(a, b):
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    e = (y1 - x1) * (y2 - x2) % _P
    f = (y1 + x1) * (y2 + x2) % _P
    c = 2 * t1 * t2 * _D % _P
    d = 2 * z1 * z2 % _P
    p, q, r, s = f - e, d - c, d + c, f + e
    return p * q % _P, r * s % _P, q * r % _P, p * s % _P


def _mul(n, a):
    out = (0, 1, 1, 0)
    while n:
        if n & 1:
            out = _add(out, a)
        a = _add(a, a)
        n >>= 1
    return out


def _same(a, b):
    return (a[0] * b[2] - b[0] * a[2]) % _P == 0 and (a[1] * b[2] - b[1] * a[2]) % _P == 0


def _decode(raw):
    """The curve point for 32 bytes, or None when they don't encode one."""
    y = int.from_bytes(raw, "little")
    sign, y = y >> 255, y & ((1 << 255) - 1)
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P or (x == 0 and sign):
        return None
    if x & 1 != sign:
        x = _P - x
    return x, y, 1, x * y % _P


_BASE = _decode((4 * pow(5, _P - 2, _P) % _P).to_bytes(32, "little"))


def ed25519_verify(public, message, signature):
    if len(public) != 32 or len(signature) != 64:
        return False
    a, r = _decode(public), _decode(signature[:32])
    s = int.from_bytes(signature[32:], "little")
    if a is None or r is None or s >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public + message).digest(), "little") % _L
    return _same(_mul(s, _BASE), _add(r, _mul(h, a)))


# --- minisign ---------------------------------------------------------------
def _b64(text, size):
    raw = base64.b64decode(text.strip(), validate=True)
    if len(raw) != size:
        raise ValueError("wrong length")
    return raw


def verify_minisign(data, signature_text, public_keys):
    """The key (base64) that signed `data`; SignatureError if none did."""
    try:
        lines = signature_text.splitlines()
        if len(lines) != 4 or not lines[0].startswith("untrusted comment: ") \
                or not lines[2].startswith("trusted comment: "):
            raise ValueError("not a minisign signature")
        sig = _b64(lines[1], 74)
        comment_sig = _b64(lines[3], 64)
        if sig[:2] != b"ED":
            raise ValueError("unsupported signature type")
    except (ValueError, binascii.Error):
        raise SignatureError("bad_signature", "Its signature file can't be read.")
    comment = lines[2][len("trusted comment: "):].encode("utf-8")
    for text in public_keys:
        key = _b64(text, 42)
        if key[2:10] != sig[2:10]:
            continue
        digest = hashlib.blake2b(data, digest_size=64).digest()
        if ed25519_verify(key[10:], digest, sig[10:]) \
                and ed25519_verify(key[10:], sig[10:] + comment, comment_sig):
            return text
        raise SignatureError("bad_signature", "Its signature doesn't match its file list.")
    raise SignatureError("unknown_key", "It was signed with a key Aerodrome doesn't know.")


# --- the manifest -----------------------------------------------------------
def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _files(root, skip=()):
    """(regular files, anything else that isn't a folder), as paths relative
    to root. `skip` names top-level entries to leave out."""
    root = os.fspath(root)
    regular, other = [], []

    def fail(e):
        raise e

    for folder, dirs, names in os.walk(root, onerror=fail):
        rel = os.path.relpath(folder, root)
        prefix = "" if rel == "." else rel.replace(os.sep, "/") + "/"
        if not prefix:
            dirs[:] = [d for d in dirs if d not in skip]
            names = [n for n in names if n not in skip]
        for d in list(dirs):
            if os.path.islink(os.path.join(folder, d)):
                other.append(prefix + d)
        for n in names:
            mode = os.lstat(os.path.join(folder, n)).st_mode
            (regular if stat.S_ISREG(mode) else other).append(prefix + n)
    return sorted(regular), sorted(other)


def build_manifest(root, version):
    regular, other = _files(root, skip=(MANIFEST, SIGNATURE))
    if other:
        raise ValueError(f"not a regular file: {other[0]}")
    lines = [_HEADER, f"Version: {version}"]
    for rel in regular:
        if "\n" in rel or "\r" in rel:
            raise ValueError(f"line break in a file name: {rel!r}")
        lines.append(f"{_sha256(os.path.join(root, rel))}  {rel}")
    return "\n".join(lines) + "\n"


def parse_manifest(data):
    """(version, {path: sha256}) — anything not exactly right is refused."""
    bad = SignatureError("bad_manifest", "Its file list can't be read.")
    try:
        lines = data.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        raise bad
    version = _VERSION.fullmatch(lines[1]) if len(lines) > 3 else None
    if lines[0] != _HEADER or not version or lines[-1] != "":
        raise bad
    files = {}
    for line in lines[2:-1]:
        m = _LINE.fullmatch(line)
        if not m or m.group(2) in files:
            raise bad
        files[m.group(2)] = m.group(1)
    return version.group(1), files


def _read(root, name, limit):
    path = os.path.join(root, name)
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise SignatureError("bad_signature", f"{name} isn't a regular file.")
        with open(path, "rb") as f:
            data = f.read(limit + 1)
    except FileNotFoundError:
        raise SignatureError("unsigned", "It has no signature.")
    if len(data) > limit:
        raise SignatureError("bad_signature", f"{name} is too big.")
    return data


def check_tree(root, skip=(), public_keys=None):
    """{"signed", "code", "message", "files", "key"} for a release tree.

    `skip` names top-level entries that aren't part of this copy of the
    release: neither extra nor missing. Never raises."""
    root = os.fspath(root)
    out = {"signed": False, "code": "ok", "message": "Signed release.", "files": [], "key": None}
    try:
        manifest = _read(root, MANIFEST, _MAX_MANIFEST)
        signature = _read(root, SIGNATURE, _MAX_SIGNATURE).decode("utf-8", "replace")
        key = verify_minisign(manifest, signature,
                              PUBLIC_KEYS if public_keys is None else public_keys)
        version, want = parse_manifest(manifest)      # only once the signature holds
        want = {p: h for p, h in want.items() if p.split("/", 1)[0] not in skip}
        regular, other = _files(root, skip=set(skip) | {MANIFEST, SIGNATURE})
        have = set(regular)
        wrong = {p: "extra" for p in regular + other if p not in want}
        for p, digest in want.items():
            if p not in have:
                wrong[p] = "missing"
            elif _sha256(os.path.join(root, p)) != digest:
                wrong[p] = "changed"
        if wrong:
            out["files"] = [f"{p} ({what})" for p, what in sorted(wrong.items())][:20]
            raise SignatureError("files_differ", (
                "One of its files doesn't" if len(wrong) == 1
                else f"{len(wrong)} of its files don't") + " match the signed list.")
        with open(os.path.join(root, "VERSION"), encoding="utf-8") as f:
            if f.read(64).strip() != version:
                raise SignatureError("wrong_version", "It was signed as another version.")
        out.update(signed=True, key=key)
    except SignatureError as e:
        out.update(code=e.code, message=str(e))
    except (OSError, ValueError) as e:
        out.update(code="unreadable", message=f"Its signature couldn't be checked: {e}")
    return out


def main(argv):
    if len(argv) == 3 and argv[0] == "manifest":
        sys.stdout.write(build_manifest(argv[1], argv[2]))
        return 0
    if len(argv) == 2 and argv[0] == "verify":
        result = check_tree(argv[1])
        print(result["message"])
        for line in result["files"]:
            print(f"  {line}")
        return 0 if result["signed"] else 1
    print("usage: release_signature.py verify DIR | manifest DIR X.Y.Z", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
