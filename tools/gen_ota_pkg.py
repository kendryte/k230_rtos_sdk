#!/usr/bin/env python3
"""K230 OTA v2 (.kota) signed package generator and inspector.

Generates a 4 KB manifest header + 4 KB-aligned component payloads supporting:
  - AB raw partitions:   rtt, rtapp, bin (when bin_a/b exists in TOC)
  - Guarded SPL update:  spl
  - FS/model overlays:   KFS1 archives targeting /sdcard, /data, /bin
  - Manifest signatures: none, ecdsa-p256, rsa2048-pss, sm2
"""

import argparse
import base64
import gzip
import hashlib
import os
import secrets
import struct
import sys
import zlib
from dataclasses import dataclass
from typing import List, Optional, Tuple

KOTA_HDR_MAGIC = 0x41544F4B  # 'KOTA'
KOTA_FORMAT_VERSION = 2
KOTA_HDR_SIZE = 4096
KOTA_MAX_COMPS = 16
KOTA_COMP_ENTRY_SIZE = 128
KOTA_SIG_MAX_LEN = 256
KOTA_ALIGN = 4096

KOTA_COMP_AB_RAW = 1
KOTA_COMP_FS_BUNDLE = 2
KOTA_COMP_SPL = 3

KOTA_SIG_NONE = 0
KOTA_SIG_ECDSA_P256 = 1
KOTA_SIG_RSA2048_PSS = 2
KOTA_SIG_SM2 = 3

KOTA_HDR_FLAG_REQUIRE_AB_PAIR = 1 << 0
KOTA_HDR_FLAG_ALLOW_SPL = 1 << 1

KFS1_MAGIC = 0x3153464B  # 'KFS1'
KFS1_VERSION = 1
KFS1_FLAG_DELETE = 1 << 0
KFS1_FLAG_GZIP = 1 << 1

CROMFS_MAGIC = b"CROMFSMG"
CROMFS_HEAD_SIZE = 256
CROMFS_ALIGN = 16
CROMFS_ATTR_FILE = 0
CROMFS_ATTR_DIR = 1

COMP_TYPE_NAMES = {
    KOTA_COMP_AB_RAW: "AB_RAW",
    KOTA_COMP_FS_BUNDLE: "FS_BUNDLE",
    KOTA_COMP_SPL: "SPL",
}

SIG_ALGO_MAP = {
    "none": KOTA_SIG_NONE,
    "ecdsa-p256": KOTA_SIG_ECDSA_P256,
    "rsa2048-pss": KOTA_SIG_RSA2048_PSS,
    "sm2": KOTA_SIG_SM2,
}
SIG_ALGO_NAMES = {v: k for k, v in SIG_ALGO_MAP.items()}


def roundup(val: int, align: int) -> int:
    return (val + align - 1) & ~(align - 1)


def pad_str(s: str, length: int, what: str = "string") -> bytes:
    """NUL-padded fixed-size field; refuses (never truncates) values that do not fit."""
    raw = s.encode("utf-8")
    if len(raw) >= length:
        raise ValueError(f"{what} '{s}' is {len(raw)} bytes; the field holds at most {length - 1}")
    return raw.ljust(length, b"\x00")


# Mount roots the device-side overlay accepts (libk230_ota ota_fs_overlay.c)
FS_OVERLAY_ROOTS = ("/sdcard", "/data", "/bin")
K230_FW_MAGICS = {b"K230": "plain (SD/eMMC)", b"032K": "word-swapped (SPI NOR/NAND)"}


KFS1_MAX_FILES = 4096        # OTA_FS_MAX_FILES: entries per package, all bundles
KFS1_MAX_DEPTH = 64          # OTA_FS_MAX_DEPTH
CROMFS_NAME_MAX = 255        # d_name[256] in RT-Smart getdents


def check_rel_path(path: str, what: str) -> None:
    """Same rules as relpath_ok() in libk230_ota ota_fs_overlay.c."""
    parts = path.split("/")
    if not path or path.startswith("/") or "" in parts or "." in parts or ".." in parts:
        raise ValueError(f"Unsafe {what}: '{path}' (no leading '/', '//', '.' or '..' components)")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in path):
        raise ValueError(f"Unsafe {what}: {path!r} (control characters and '\\' are not allowed)")
    if any(p.endswith(".") or p.endswith(" ") for p in parts):
        # FAT drops trailing dots/spaces, so "a." would name the same file as "a"
        raise ValueError(f"Unsafe {what}: '{path}' (components must not end with '.' or ' ')")
    if len(parts) > KFS1_MAX_DEPTH:
        raise ValueError(f"Unsafe {what}: '{path}' (deeper than {KFS1_MAX_DEPTH} levels)")


def overlay_root_rel(mount_pt: str, rel: str) -> Tuple[str, str]:
    """(root, path relative to that root) for an entry of mount `mount_pt`."""
    for r in FS_OVERLAY_ROOTS:
        if mount_pt == r or mount_pt.startswith(r + "/"):
            sub = mount_pt[len(r):].lstrip("/")
            return r, (f"{sub}/{rel}" if sub else rel)
    raise ValueError(f"Overlay mount '{mount_pt}' must be {', '.join(FS_OVERLAY_ROOTS)} or below")


def check_root_rel(root_rel: str, what: str) -> None:
    """The device reserves <root>/.ota (any case: /sdcard, /data and eMMC/SD /bin are FAT)
    and limits the depth below the root, mount sub-path included."""
    if root_rel.split("/", 1)[0].casefold() == ".ota":
        raise ValueError(f"Unsafe {what}: '{root_rel}' (the .ota directory is reserved)")
    if len(root_rel.split("/")) > KFS1_MAX_DEPTH:
        raise ValueError(f"Unsafe {what}: '{root_rel}' (deeper than {KFS1_MAX_DEPTH} levels "
                         "below the overlay root, mount sub-path included)")


def nested_entry_problems(keys, written) -> List[str]:
    """Entries below a written file, as the device's seen_add() refuses them.

    `keys` are (root, casefolded root-relative path) of every KFS1 entry in the
    package, `written` the subset that installs a file. A path cannot be both a
    file and a directory holding another entry; below a deleted path is fine
    (file -> directory migration: delete `foo`, write `foo/bar`)."""
    out: List[str] = []
    for root, rel in keys:
        parts = rel.split("/")
        for i in range(1, len(parts)):
            anc = (root, "/".join(parts[:i]))
            if anc in written:
                out.append(f"{root}/{rel} is below {root}/{anc[1]}, which the package writes as a file")
                break
    return out


def check_overlay_mount(mount_pt: str) -> None:
    if not any(mount_pt == r or mount_pt.startswith(r + "/") for r in FS_OVERLAY_ROOTS):
        raise ValueError(f"Overlay mount '{mount_pt}' must be {', '.join(FS_OVERLAY_ROOTS)} or below")
    check_rel_path(mount_pt[1:], "overlay mount point")
    _, sub = overlay_root_rel(mount_pt, "x")
    check_root_rel(sub, "overlay mount point")
    pad_str(f"fs:{mount_pt}", 32, "overlay component name (fs:<mount>)")


def pack_kfs1_archive(
    root_dir: Optional[str],
    delete_paths: Optional[List[str]] = None,
    compress: bool = False,
    mount_pt: str = "/sdcard",
    seen: Optional[dict] = None,
) -> bytes:
    """Pack a directory tree and/or explicit delete entries into a deterministic KFS1 archive.

    `seen` maps (root, casefolded root-relative path) -> description across all
    bundles of one package: the device keeps one entry per path, and FAT roots
    are case-insensitive.
    """
    # Each entry: (rel_path, mode, flags, stored_data, uncomp_size, uncomp_sha256)
    entries: List[Tuple[str, int, int, bytes, int, bytes]] = []
    if seen is None:
        seen = {}

    def claim(rel: str, what: str) -> None:
        root, root_rel = overlay_root_rel(mount_pt, rel)
        check_root_rel(root_rel, what)
        key = (root, root_rel.casefold())
        if key in seen:
            raise ValueError(f"{root}/{root_rel}: listed twice ({seen[key]} and {what}); "
                             "paths differing only in case name one file on FAT")
        seen[key] = f"{what} in {mount_pt}"

    for rel in sorted(delete_paths or []):
        check_rel_path(rel, "delete file path")
        if len(rel.encode("utf-8")) >= 128:
            raise ValueError(f"Delete relative path too long (>=128B): {rel}")
        claim(rel, "--fs-delete")
        entries.append((rel, 0, KFS1_FLAG_DELETE, b"", 0, hashlib.sha256(b"").digest()))

    if root_dir is not None:
        root_dir = os.path.abspath(root_dir)
        if os.path.islink(root_dir):
            raise ValueError(f"KFS1 does not support symlinks: {root_dir}")
        if not os.path.isdir(root_dir):
            raise ValueError(f"FS overlay directory does not exist: {root_dir}")

        for cur_root, dirs, files in os.walk(root_dir):
            dirs.sort()
            files.sort()
            for name in dirs:
                full = os.path.join(cur_root, name)
                if os.path.islink(full):
                    raise ValueError(f"KFS1 does not support symlinks: {full}")
            for fname in files:
                full = os.path.join(cur_root, fname)
                if os.path.islink(full):
                    raise ValueError(f"KFS1 does not support symlinks: {full}")
                rel = os.path.relpath(full, root_dir)
                if os.sep != "/":
                    rel = rel.replace(os.sep, "/")
                check_rel_path(rel, "overlay file path")
                if len(rel.encode("utf-8")) >= 128:
                    raise ValueError(f"Relative path too long (>=128B): {rel}")
                claim(rel, "--fs-overlay")
                with open(full, "rb") as f:
                    data = f.read()
                st = os.stat(full)
                digest = hashlib.sha256(data).digest()
                eflags = 0
                stored = data
                uncomp_sz = 0
                if compress and len(data) > 0:
                    gz = bytearray(gzip.compress(data, compresslevel=9, mtime=0))
                    gz[9] = 0xFF  # OS = unknown: identical output on every host / Python
                    gz = bytes(gz)
                    if len(gz) < len(data):
                        eflags = KFS1_FLAG_GZIP
                        stored = gz
                        uncomp_sz = len(data)
                entries.append((rel, 0o755 if st.st_mode & 0o111 else 0o644, eflags, stored,
                                uncomp_sz, digest))

    if len(seen) > KFS1_MAX_FILES:
        raise ValueError(f"Too many KFS1 entries in the package ({len(seen)} > {KFS1_MAX_FILES})")

    out = bytearray()
    out += struct.pack("<III5I", KFS1_MAGIC, KFS1_VERSION, len(entries), 0, 0, 0, 0, 0)
    assert len(out) == 32

    for rel, mode, eflags, stored, uncomp_sz, digest in entries:
        ent = struct.pack(
            "<128sIIQ32sQ8s",
            pad_str(rel, 128, "overlay file path"),
            mode,
            eflags,
            len(stored),
            digest,
            uncomp_sz,
            b"\x00" * 8,
        )
        assert len(ent) == 192
        out += ent
        out += stored

    return bytes(out)


def pack_cromfs_image(root_dir: str) -> bytes:
    """Pack a directory tree into an RT-Smart CROMFS ('CROMFSMG') read-only image."""
    root_dir = os.path.abspath(root_dir)
    if not os.path.isdir(root_dir):
        raise ValueError(f"CROMFS source directory does not exist: {root_dir}")

    body = bytearray(CROMFS_HEAD_SIZE)

    def emit_blob(blob: bytes) -> int:
        pos = len(body)
        if blob:
            body.extend(blob)
            pad = roundup(len(body), CROMFS_ALIGN) - len(body)
            if pad:
                body.extend(b"\x00" * pad)
        else:
            # Reserve a unique aligned offset so dfs_cromfs's AVL tree
            # (keyed solely by partition_pos) never collides on empty entries.
            body.extend(b"\x00" * CROMFS_ALIGN)
        return pos

    def emit_dir(cur_dir: str) -> Tuple[int, int]:
        names = sorted(os.listdir(cur_dir))
        tbl = bytearray()
        for name in names:
            full = os.path.join(cur_dir, name)
            if os.path.islink(full):
                raise ValueError(f"CROMFS does not support symlinks: {full}")
            name_b = name.encode("utf-8")
            if len(name_b) == 0 or len(name_b) > CROMFS_NAME_MAX:
                raise ValueError(f"Invalid CROMFS entry name (1..{CROMFS_NAME_MAX} bytes): {name}")
            name_padded = name_b + b"\x00" * (roundup(len(name_b), CROMFS_ALIGN) - len(name_b))
            if os.path.isdir(full):
                cpos, csize = emit_dir(full)
                tbl += struct.pack("<HHIII", CROMFS_ATTR_DIR, len(name_b), csize, 0, cpos)
                tbl += name_padded
            elif os.path.isfile(full):
                with open(full, "rb") as f:
                    raw = f.read()
                if raw:
                    comp = zlib.compress(raw, level=9)
                    fpos = emit_blob(comp)
                    csize = len(comp)
                else:
                    fpos = emit_blob(b"")
                    csize = 0
                tbl += struct.pack("<HHIII", CROMFS_ATTR_FILE, len(name_b), csize, len(raw), fpos)
                tbl += name_padded
        return emit_blob(bytes(tbl)), len(tbl)

    root_pos, root_size = emit_dir(root_dir)
    # Pad image to 512-byte sector boundary for block-device reads
    pad_sec = roundup(len(body), 512) - len(body)
    if pad_sec:
        body.extend(b"\x00" * pad_sec)

    hdr = struct.pack("<8sIIIII", CROMFS_MAGIC, 1, 0, len(body), root_pos, root_size)
    body[: len(hdr)] = hdr
    return bytes(body)


@dataclass
class CompSpec:
    name: str
    comp_type: int
    data: bytes
    flags: int = 0
    payload_offset: int = 0
    sha256: bytes = b""

    def pack_entry(self) -> bytes:
        raw = struct.pack(
            "<32sBBHIQQQ32s32s",
            pad_str(self.name, 32, "component name"),
            self.comp_type,
            self.flags,
            0,
            0,
            self.payload_offset,
            len(self.data),
            len(self.data),
            self.sha256,
            b"\x00" * 32,
        )
        assert len(raw) == KOTA_COMP_ENTRY_SIZE
        return raw


# ==================== GM/T 0003-2012 SM2 (sm2p256v1) + SM3 ====================

SM2_P = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFF
SM2_A = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFC
SM2_B = 0x28E9FA9E9D9F5E344D5A9E4BCF6509A7F39789F515AB8F92DDBCBD414D940E93
SM2_N = 0xFFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFF7203DF6B21C6052B53BBF40939D54123
SM2_GX = 0x32C4AE2C1F1981195F9904466A39C9948FE30BBFF2660BE1715A4589334C74C7
SM2_GY = 0xBC3736A2F4F6779C59BDCEE36B692153D0A9877CC62A474002DF32E52139F0A0
SM2_DEFAULT_ID = b"1234567812345678"  # matches kernel ota_verify.c
SM2_OID_BYTES = b"\x2a\x81\x1c\xcf\x55\x01\x82\x2d"  # 1.2.156.10197.1.301


def _rotl32(x: int, n: int) -> int:
    n &= 31
    return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF


def sm3_digest(data: bytes) -> bytes:
    """GM/T 0004-2012 SM3 hash (uses hashlib OpenSSL SM3 when available, else pure Python)."""
    try:
        return hashlib.new("sm3", data).digest()
    except ValueError:
        pass

    iv = [
        0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
        0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E,
    ]
    bit_len = len(data) * 8
    padded = data + b"\x80"
    padded += b"\x00" * ((56 - len(padded) % 64) % 64)
    padded += struct.pack(">Q", bit_len)

    for off in range(0, len(padded), 64):
        w = list(struct.unpack(">16I", padded[off : off + 64]))
        for j in range(16, 68):
            x = w[j - 16] ^ w[j - 9] ^ _rotl32(w[j - 3], 15)
            p1 = x ^ _rotl32(x, 15) ^ _rotl32(x, 23)
            w.append((p1 ^ _rotl32(w[j - 13], 7) ^ w[j - 6]) & 0xFFFFFFFF)
        w1 = [w[j] ^ w[j + 4] for j in range(64)]

        a, b, c, d, e, f, g, h = iv
        for j in range(64):
            t_j = 0x79CC4519 if j < 16 else 0x7A879D8A
            ss1 = _rotl32((_rotl32(a, 12) + e + _rotl32(t_j, j)) & 0xFFFFFFFF, 7)
            ss2 = ss1 ^ _rotl32(a, 12)
            if j < 16:
                ff = a ^ b ^ c
                gg = e ^ f ^ g
            else:
                ff = (a & b) | (a & c) | (b & c)
                gg = (e & f) | ((~e & 0xFFFFFFFF) & g)
            tt1 = (ff + d + ss2 + w1[j]) & 0xFFFFFFFF
            tt2 = (gg + h + ss1 + w[j]) & 0xFFFFFFFF
            d = c
            c = _rotl32(b, 9)
            b = a
            a = tt1
            h = g
            g = _rotl32(f, 19)
            f = e
            e = tt2 ^ _rotl32(tt2, 9) ^ _rotl32(tt2, 17)
        iv = [(iv[i] ^ v) & 0xFFFFFFFF for i, v in enumerate((a, b, c, d, e, f, g, h))]

    return struct.pack(">8I", *iv)


def _sm2_on_curve(pt: Tuple[int, int]) -> bool:
    x, y = pt
    return 0 <= x < SM2_P and 0 <= y < SM2_P and (y * y - (x * x * x + SM2_A * x + SM2_B)) % SM2_P == 0


def _sm2_add(p1: Optional[Tuple[int, int]], p2: Optional[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % SM2_P == 0:
            return None
        lam = ((3 * x1 * x1 + SM2_A) * pow(2 * y1, -1, SM2_P)) % SM2_P
    else:
        lam = ((y2 - y1) * pow(x2 - x1, -1, SM2_P)) % SM2_P
    x3 = (lam * lam - x1 - x2) % SM2_P
    y3 = (lam * (x1 - x3) - y1) % SM2_P
    return (x3, y3)


def _sm2_mul(k: int, pt: Tuple[int, int]) -> Optional[Tuple[int, int]]:
    res: Optional[Tuple[int, int]] = None
    addend: Optional[Tuple[int, int]] = pt
    while k > 0:
        if k & 1:
            res = _sm2_add(res, addend)
        addend = _sm2_add(addend, addend)
        k >>= 1
    return res


def _sm2_hash_e(msg: bytes, pub: Tuple[int, int], user_id: bytes = SM2_DEFAULT_ID) -> int:
    entla = struct.pack(">H", len(user_id) * 8)
    z_in = (
        entla
        + user_id
        + SM2_A.to_bytes(32, "big")
        + SM2_B.to_bytes(32, "big")
        + SM2_GX.to_bytes(32, "big")
        + SM2_GY.to_bytes(32, "big")
        + pub[0].to_bytes(32, "big")
        + pub[1].to_bytes(32, "big")
    )
    za = sm3_digest(z_in)
    return int.from_bytes(sm3_digest(za + msg), "big")


def _der_read_tlv(data: bytes, off: int = 0) -> Tuple[int, bytes, int]:
    if off + 2 > len(data):
        raise ValueError("Truncated DER element")
    tag = data[off]
    lb = data[off + 1]
    pos = off + 2
    if lb < 0x80:
        length = lb
    else:
        nbytes = lb & 0x7F
        if nbytes == 0 or pos + nbytes > len(data):
            raise ValueError("Invalid DER length")
        length = int.from_bytes(data[pos : pos + nbytes], "big")
        pos += nbytes
    if pos + length > len(data):
        raise ValueError("DER element overflows buffer")
    return tag, data[pos : pos + length], pos + length


def _der_children(seq: bytes) -> List[Tuple[int, bytes]]:
    out: List[Tuple[int, bytes]] = []
    pos = 0
    while pos < len(seq):
        tag, val, pos = _der_read_tlv(seq, pos)
        out.append((tag, val))
    return out


def _pem_blocks(raw: bytes) -> List[Tuple[str, bytes]]:
    blocks: List[Tuple[str, bytes]] = []
    label = None
    body: List[str] = []
    for ln in raw.decode("ascii").splitlines():
        ln = ln.strip()
        if ln.startswith("-----BEGIN ") and ln.endswith("-----"):
            label, body = ln[len("-----BEGIN ") : -len("-----")], []
        elif ln.startswith("-----END ") and label is not None:
            blocks.append((label, base64.b64decode("".join(body))))
            label = None
        elif label is not None:
            body.append(ln)
    if not blocks:
        raise ValueError("Invalid PEM file")
    return blocks


def _pem_decode(raw: bytes, prefer=("PRIVATE KEY", "EC PRIVATE KEY", "PUBLIC KEY")) -> Tuple[str, bytes]:
    """First key block; parameter blocks (e.g. SM2 PARAMETERS) are skipped."""
    blocks = _pem_blocks(raw)
    for label, der in blocks:
        if label in prefer:
            return label, der
    return blocks[0]


def _sm2_parse_ec_private_der(der: bytes, require_oid: bool) -> int:
    tag, seq, end = _der_read_tlv(der, 0)
    if tag != 0x30 or end != len(der):
        raise ValueError("Invalid SEC1 ECPrivateKey DER")
    items = _der_children(seq)
    if len(items) < 2 or items[0][0] != 0x02 or items[1][0] != 0x04:
        raise ValueError("Malformed SEC1 ECPrivateKey")
    if require_oid:
        found = any(t == 0xA0 and SM2_OID_BYTES in v for t, v in items[2:])
        if not found:
            raise ValueError("EC private key does not specify SM2 curve (OID 1.2.156.10197.1.301)")
    d = int.from_bytes(items[1][1], "big")
    if not (1 <= d <= SM2_N - 2):  # 1 + d must be invertible mod n
        raise ValueError("SM2 private scalar out of range [1, n-2]")
    return d


def _sm2_load_private_key(path: str) -> Tuple[int, Tuple[int, int]]:
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"-----BEGIN"):
        label, der = _pem_decode(raw)
        if label == "EC PRIVATE KEY":
            d = _sm2_parse_ec_private_der(der, require_oid=True)
        elif label == "PRIVATE KEY":
            tag, seq, end = _der_read_tlv(der, 0)
            if tag != 0x30 or end != len(der):
                raise ValueError("Invalid PKCS#8 DER")
            items = _der_children(seq)
            if len(items) < 3 or items[1][0] != 0x30 or items[2][0] != 0x04:
                raise ValueError("Malformed PKCS#8 PrivateKeyInfo")
            if SM2_OID_BYTES not in items[1][1]:
                raise ValueError("PKCS#8 private key is not an SM2 key (OID 1.2.156.10197.1.301)")
            d = _sm2_parse_ec_private_der(items[2][1], require_oid=False)
        else:
            raise ValueError(f"Unsupported SM2 private key PEM type: {label}")
    elif len(raw) == 32:
        d = int.from_bytes(raw, "big")
        if not (1 <= d <= SM2_N - 2):  # 1 + d must be invertible mod n
            raise ValueError("Raw 32-byte SM2 private key out of range [1, n-2]")
    else:
        raise ValueError(f"Unrecognised SM2 private key file: {path} (expected PEM or 32-byte raw scalar)")
    pub = _sm2_mul(d, (SM2_GX, SM2_GY))
    if pub is None or not _sm2_on_curve(pub):
        raise ValueError("Derived SM2 public key is invalid")
    return d, pub


def _sm2_load_public_key(path: str) -> Tuple[int, int]:
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"-----BEGIN"):
        label, der = _pem_decode(raw)
        if label in ("PRIVATE KEY", "EC PRIVATE KEY"):
            _, pub = _sm2_load_private_key(path)
            return pub
        if label != "PUBLIC KEY":
            raise ValueError(f"Unsupported SM2 public key PEM type: {label}")
        tag, seq, end = _der_read_tlv(der, 0)
        if tag != 0x30 or end != len(der):
            raise ValueError("Invalid SubjectPublicKeyInfo DER")
        items = _der_children(seq)
        if len(items) < 2 or items[0][0] != 0x30 or items[1][0] != 0x03:
            raise ValueError("Malformed SubjectPublicKeyInfo")
        if SM2_OID_BYTES not in items[0][1]:
            raise ValueError("Public key is not an SM2 key (OID 1.2.156.10197.1.301)")
        bits = items[1][1]
        if len(bits) != 66 or bits[0] != 0x00 or bits[1] != 0x04:
            raise ValueError("Expected uncompressed 65-byte SM2 public point (0x04 || x || y)")
        pub = (int.from_bytes(bits[2:34], "big"), int.from_bytes(bits[34:66], "big"))
    elif len(raw) == 64:
        pub = (int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    elif len(raw) == 32:
        _, pub = _sm2_load_private_key(path)  # raw private scalar
    else:
        raise ValueError(f"Unrecognised SM2 public key file: {path} "
                         "(expected PEM, 64-byte raw x||y or 32-byte raw private key)")
    if not _sm2_on_curve(pub):
        raise ValueError("SM2 public key point is not on curve sm2p256v1")
    return pub


def sm2_sign_raw(msg: bytes, key_path: str) -> bytes:
    """Sign `msg` with SM2 (GM/T 0003-2012, default ID) -> 64-byte r || s."""
    d, pub = _sm2_load_private_key(key_path)
    e = _sm2_hash_e(msg, pub)
    inv_1pd = pow(1 + d, -1, SM2_N)
    while True:
        k = secrets.randbelow(SM2_N - 1) + 1
        pt = _sm2_mul(k, (SM2_GX, SM2_GY))
        if pt is None:
            continue
        r = (e + pt[0]) % SM2_N
        if r == 0 or r + k == SM2_N:
            continue
        s = (inv_1pd * (k - r * d)) % SM2_N
        if s == 0:
            continue
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def sm2_verify_raw(msg: bytes, sig: bytes, pubkey_path: str) -> bool:
    """Verify 64-byte raw SM2 signature r || s (GM/T 0003-2012, default ID)."""
    if len(sig) != 64:
        return False
    pub = _sm2_load_public_key(pubkey_path)
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    if not (1 <= r < SM2_N and 1 <= s < SM2_N):
        return False
    t = (r + s) % SM2_N
    if t == 0:
        return False
    p1 = _sm2_mul(s, (SM2_GX, SM2_GY))
    p2 = _sm2_mul(t, pub)
    pt = _sm2_add(p1, p2)
    if pt is None:
        return False
    e = _sm2_hash_e(msg, pub)
    return ((e + pt[0]) % SM2_N) == r


def _require_p256(key, key_path: str) -> None:
    """The device verifies ecdsa-p256 on NIST P-256 only; any other curve fails there."""
    from cryptography.hazmat.primitives.asymmetric import ec

    if not isinstance(key, (ec.EllipticCurvePrivateKey, ec.EllipticCurvePublicKey)):
        raise ValueError(f"{key_path}: expected an EC key for ecdsa-p256")
    if not isinstance(key.curve, ec.SECP256R1):
        raise ValueError(f"{key_path}: ecdsa-p256 needs a NIST P-256 (secp256r1/prime256v1) key, "
                         f"not {key.curve.name}")


def sign_manifest(signed_bytes: bytes, algo: int, key_path: str) -> bytes:
    if algo == KOTA_SIG_SM2:
        return sm2_sign_raw(signed_bytes, key_path)

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils

    with open(key_path, "rb") as f:
        priv = serialization.load_pem_private_key(f.read(), password=None)

    if algo == KOTA_SIG_ECDSA_P256:
        _require_p256(priv, key_path)
        der_sig = priv.sign(signed_bytes, ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(der_sig)
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")
    elif algo == KOTA_SIG_RSA2048_PSS:
        if not isinstance(priv, rsa.RSAPrivateKey) or priv.key_size != 2048:
            raise ValueError("Expected RSA-2048 private key for rsa2048-pss")
        return priv.sign(
            signed_bytes,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=32,  # SHA-256 digest length (matches PUFS RSA PSS)
            ),
            hashes.SHA256(),
        )
    else:
        raise ValueError(f"Unsupported sign algorithm: {algo}")


def export_pubkey_blob(key_path: str, algo: int, out_path: str) -> None:
    """Export raw public key bytes matching K230 PUFS / OTA_IOC_SET_PUBKEY layout."""
    if algo == KOTA_SIG_SM2:
        pub = _sm2_load_public_key(key_path)
        blob = pub[0].to_bytes(32, "big") + pub[1].to_bytes(32, "big")
        with open(out_path, "wb") as f:
            f.write(blob)
        print(f"Exported raw {SIG_ALGO_NAMES[algo]} pubkey ({len(blob)} B) -> {out_path}")
        return

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    with open(key_path, "rb") as f:
        raw = f.read()
    try:
        key = serialization.load_pem_private_key(raw, password=None).public_key()
    except ValueError:
        key = serialization.load_pem_public_key(raw)

    if algo == KOTA_SIG_ECDSA_P256:
        _require_p256(key, key_path)
        nums = key.public_numbers()
        blob = nums.x.to_bytes(32, "big") + nums.y.to_bytes(32, "big")
    elif algo == KOTA_SIG_RSA2048_PSS:
        if not isinstance(key, rsa.RSAPublicKey) or key.key_size != 2048:
            raise ValueError("Expected RSA-2048 key for rsa2048-pss")
        nums = key.public_numbers()
        blob = nums.n.to_bytes(256, "big") + struct.pack("<I", nums.e)
    else:
        raise ValueError(f"Unsupported pubkey export algorithm: {algo}")

    with open(out_path, "wb") as f:
        f.write(blob)
    print(f"Exported raw {SIG_ALGO_NAMES[algo]} pubkey ({len(blob)} B) -> {out_path}")


def _read_component(path: str, opt: str) -> bytes:
    with open(path, "rb") as f:
        data = f.read()
    if not data:
        raise ValueError(f"{opt} {path}: file is empty; the device refuses 0-byte components")
    return data


def build_kota(args: argparse.Namespace) -> None:
    comps: List[CompSpec] = []

    if args.export_pubkey_bin and SIG_ALGO_MAP[args.sign_algo] == KOTA_SIG_NONE:
        raise ValueError("--export-pubkey-bin needs --sign-algo and --key; "
                         "an unsigned package has no key to export")

    # 'bin' goes first: the device checks its first 8 bytes (CROMFS magic on
    # SPI flash) when they arrive, so a refused image is caught before the
    # rtt/rtapp target partitions are erased.
    if args.bin_image and args.bin_dir:
        raise ValueError("Specify at most one of --bin-image or --bin-dir")
    if args.bin_image:
        comps.append(CompSpec("bin", KOTA_COMP_AB_RAW, _read_component(args.bin_image, "--bin-image")))
    elif args.bin_dir:
        cromfs_img = pack_cromfs_image(args.bin_dir)
        print(f"Packed CROMFS A/B /bin image from {args.bin_dir} ({len(cromfs_img)} B)")
        comps.append(CompSpec("bin", KOTA_COMP_AB_RAW, cromfs_img))
    if args.rtt:
        comps.append(CompSpec("rtt", KOTA_COMP_AB_RAW, _read_component(args.rtt, "--rtt")))
    if args.rtapp:
        comps.append(CompSpec("rtapp", KOTA_COMP_AB_RAW, _read_component(args.rtapp, "--rtapp")))
    if args.spl:
        spl_data = _read_component(args.spl, "--spl")
        fmt = K230_FW_MAGICS.get(spl_data[:4])
        if fmt is None:
            raise ValueError(f"{args.spl}: not a K230 firmware image (magic {spl_data[:4]!r})")
        print(f"SPL image format: {fmt}; the device rejects it unless this matches its boot medium")
        comps.append(CompSpec("spl", KOTA_COMP_SPL, spl_data))

    overlay_dirs = {}
    overlay_order: List[str] = []
    for spec in args.fs_overlay or []:
        if "=" not in spec:
            raise ValueError(f"--fs-overlay must be MOUNT=DIR, got: {spec}")
        mount_pt, local_dir = spec.split("=", 1)
        check_overlay_mount(mount_pt)
        if mount_pt in overlay_dirs:
            raise ValueError(f"Duplicate --fs-overlay mount: {mount_pt}")
        overlay_dirs[mount_pt] = local_dir
        overlay_order.append(mount_pt)

    delete_map = {}
    for spec in args.fs_delete or []:
        if ":" not in spec:
            raise ValueError(f"--fs-delete must be MOUNT:REL_PATH, got: {spec}")
        mount_pt, rel_path = spec.split(":", 1)
        check_overlay_mount(mount_pt)
        check_rel_path(rel_path, "delete file path")
        if mount_pt not in delete_map:
            delete_map[mount_pt] = []
        delete_map[mount_pt].append(rel_path)
        if mount_pt not in overlay_order:
            overlay_order.append(mount_pt)

    kfs1_seen: dict = {}
    for mount_pt in overlay_order:
        archive = pack_kfs1_archive(
            overlay_dirs.get(mount_pt),
            delete_map.get(mount_pt),
            compress=bool(args.fs_compress),
            mount_pt=mount_pt,
            seen=kfs1_seen,
        )
        comps.append(CompSpec(f"fs:{mount_pt}", KOTA_COMP_FS_BUNDLE, archive))
    nested = nested_entry_problems(
        kfs1_seen.keys(), {k for k, d in kfs1_seen.items() if d.startswith("--fs-overlay")})
    if nested:
        raise ValueError(f"{nested[0]} (the device refuses this package)")

    if not comps:
        raise ValueError("No components provided (specify --rtt, --rtapp, --bin-image, --spl, --fs-overlay, or --fs-delete)")
    if len(comps) > KOTA_MAX_COMPS:
        raise ValueError(f"Too many components ({len(comps)} > {KOTA_MAX_COMPS})")
    names = [c.name for c in comps]
    if len(set(names)) != len(names):
        raise ValueError(f"Duplicate component names: {names}")
    for field, val in (("--fw-version", args.fw_version), ("--rollback-index", args.rollback_index),
                       ("--hw-rev-min", args.hw_rev_min), ("--hw-rev-max", args.hw_rev_max)):
        if not 0 <= val <= 0xFFFFFFFF:
            raise ValueError(f"{field} {val} does not fit in 32 bits")

    # Compute 4KB-aligned payload offsets and SHA256
    offset = KOTA_HDR_SIZE
    for c in comps:
        c.payload_offset = offset
        c.sha256 = hashlib.sha256(c.data).digest()
        offset += roundup(len(c.data), KOTA_ALIGN)
    total_pkg_size = offset

    flags = 0
    if args.require_ab_pair:
        flags |= KOTA_HDR_FLAG_REQUIRE_AB_PAIR
    if args.spl:
        flags |= KOTA_HDR_FLAG_ALLOW_SPL

    sig_algo = SIG_ALGO_MAP[args.sign_algo]
    sig_len = 0
    if sig_algo in (KOTA_SIG_ECDSA_P256, KOTA_SIG_SM2):
        sig_len = 64
    elif sig_algo == KOTA_SIG_RSA2048_PSS:
        sig_len = 256

    prefix = struct.pack(
        "<IHH32s64sIIII32sIIQ88s",
        KOTA_HDR_MAGIC,
        KOTA_FORMAT_VERSION,
        KOTA_HDR_SIZE,
        pad_str(args.chip, 32, "--chip"),
        pad_str(args.board, 64, "--board"),
        args.hw_rev_min,
        args.hw_rev_max,
        args.fw_version,
        args.rollback_index,
        pad_str(args.fw_ver_str, 32, "--fw-ver-str"),
        flags,
        len(comps),
        total_pkg_size,
        b"\x00" * 88,
    )
    assert len(prefix) == 256

    comp_tbl = bytearray()
    for c in comps:
        comp_tbl += c.pack_entry()
    comp_tbl += b"\x00" * ((KOTA_MAX_COMPS - len(comps)) * KOTA_COMP_ENTRY_SIZE)
    assert len(comp_tbl) == 2048

    sig_meta = struct.pack("<II", sig_algo, sig_len)
    signed_region = prefix + bytes(comp_tbl) + sig_meta
    assert len(signed_region) == 2312

    if sig_algo != KOTA_SIG_NONE:
        if not args.key:
            raise ValueError(f"--key is required for --sign-algo {args.sign_algo}")
        sig_bytes = sign_manifest(signed_region, sig_algo, args.key)
        assert len(sig_bytes) == sig_len
    else:
        sig_bytes = b""

    sig_padded = sig_bytes.ljust(KOTA_SIG_MAX_LEN, b"\x00")
    hdr_no_crc = signed_region + sig_padded + (b"\x00" * (KOTA_HDR_SIZE - 2312 - KOTA_SIG_MAX_LEN - 4))
    assert len(hdr_no_crc) == KOTA_HDR_SIZE - 4

    hdr_crc32 = zlib.crc32(hdr_no_crc) & 0xFFFFFFFF
    header = hdr_no_crc + struct.pack("<I", hdr_crc32)
    assert len(header) == KOTA_HDR_SIZE

    if args.export_pubkey_bin and args.key and sig_algo != KOTA_SIG_NONE:
        export_pubkey_blob(args.key, sig_algo, args.export_pubkey_bin)

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "wb") as out:
        out.write(header)
        for c in comps:
            out.seek(c.payload_offset)
            out.write(c.data)
            pad = roundup(len(c.data), KOTA_ALIGN) - len(c.data)
            if pad:
                out.write(b"\x00" * pad)

    print(f"Generated KOTA v2 package: {args.output} ({total_pkg_size} B, comps={len(comps)}, sig={args.sign_algo})")
    for c in comps:
        print(f"  - {c.name:<16s} type={COMP_TYPE_NAMES[c.comp_type]:<9s} off=0x{c.payload_offset:x} size={len(c.data)} sha256={c.sha256.hex()[:16]}...")


def _cstr(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def verify_signature(signed: bytes, sig_algo: int, sig: bytes, pubkey_path: str) -> bool:
    """Verify the manifest signature with a PEM key or a raw blob from --export-pubkey-bin."""
    if sig_algo == KOTA_SIG_SM2:
        return sm2_verify_raw(signed, sig, pubkey_path)

    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils

    with open(pubkey_path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"-----BEGIN"):
        try:
            key = serialization.load_pem_private_key(raw, password=None).public_key()
        except (ValueError, TypeError):
            key = serialization.load_pem_public_key(raw)
    elif sig_algo == KOTA_SIG_ECDSA_P256 and len(raw) == 64:
        try:
            key = ec.EllipticCurvePublicNumbers(int.from_bytes(raw[:32], "big"),
                                                int.from_bytes(raw[32:], "big"),
                                                ec.SECP256R1()).public_key()
        except ValueError:
            raise ValueError(f"{pubkey_path}: 64-byte blob is not a point on NIST P-256") from None
    elif sig_algo == KOTA_SIG_RSA2048_PSS and len(raw) == 260:
        key = rsa.RSAPublicNumbers(struct.unpack("<I", raw[256:])[0],
                                   int.from_bytes(raw[:256], "big")).public_key()
    else:
        raise ValueError(f"Unrecognised public key file {pubkey_path} for {SIG_ALGO_NAMES.get(sig_algo, sig_algo)}")

    if sig_algo == KOTA_SIG_ECDSA_P256:
        _require_p256(key, pubkey_path)
    elif sig_algo == KOTA_SIG_RSA2048_PSS and not isinstance(key, rsa.RSAPublicKey):
        raise ValueError(f"{pubkey_path}: expected an RSA key for rsa2048-pss")

    try:
        if sig_algo == KOTA_SIG_ECDSA_P256:
            der = utils.encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:64], "big"))
            key.verify(der, signed, ec.ECDSA(hashes.SHA256()))
        elif sig_algo == KOTA_SIG_RSA2048_PSS:
            key.verify(sig, signed, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32),
                       hashes.SHA256())
        else:
            raise ValueError(f"Cannot verify {SIG_ALGO_NAMES.get(sig_algo, sig_algo)} signatures here")
    except InvalidSignature:
        return False
    return True


def inspect_kota(path: str, pubkey: Optional[str] = None) -> int:
    """Print the package and exit non-zero on anything the device would reject."""
    problems: List[str] = []
    kfs1_seen: dict = {}
    kfs1_written: set = set()
    kfs1_total = 0
    file_size = os.path.getsize(path)
    with open(path, "rb") as f:
        hdr = f.read(KOTA_HDR_SIZE)
        if len(hdr) != KOTA_HDR_SIZE:
            print("ERROR: file smaller than 4096B header")
            return 1
        magic, ver, hsz, chip, board, hw_min, hw_max, fw_ver, rb_idx, fw_str, flags, count, total_sz, _ = struct.unpack(
            "<IHH32s64sIIII32sIIQ88s", hdr[:256]
        )
        crc_calc = zlib.crc32(hdr[:-4]) & 0xFFFFFFFF
        (crc_img,) = struct.unpack("<I", hdr[-4:])
        sig_algo, sig_len = struct.unpack("<II", hdr[2304:2312])

        print(f"KOTA Package : {path}")
        print(f"  magic      : 0x{magic:08x} ({'OK' if magic == KOTA_HDR_MAGIC else 'BAD'})")
        print(f"  format_ver : {ver}  header_size={hsz}")
        print(f"  header_crc : 0x{crc_img:08x} ({'OK' if crc_calc == crc_img else f'MISMATCH calc=0x{crc_calc:08x}'})")
        print(f"  chip/board : {_cstr(chip)} / {_cstr(board)}")
        print(f"  fw_version : {fw_ver} ('{_cstr(fw_str)}') rollback_index={rb_idx}")
        print(f"  sig_algo   : {SIG_ALGO_NAMES.get(sig_algo, sig_algo)} (len={sig_len})")
        print(f"  total_size : {total_sz} (actual={file_size})")
        print(f"  components : {count}")

        if magic != KOTA_HDR_MAGIC:
            problems.append("bad magic")
        if ver != KOTA_FORMAT_VERSION or hsz != KOTA_HDR_SIZE:
            problems.append(f"unsupported format_version={ver} header_size={hsz}")
        if crc_calc != crc_img:
            problems.append("header CRC mismatch")
        if not 1 <= count <= KOTA_MAX_COMPS:
            problems.append(f"comp_count {count} outside 1..{KOTA_MAX_COMPS}")
        if total_sz != file_size:
            problems.append(f"total_pkg_size {total_sz} != file size {file_size}")
        expect_len = {KOTA_SIG_NONE: 0, KOTA_SIG_ECDSA_P256: 64, KOTA_SIG_RSA2048_PSS: 256, KOTA_SIG_SM2: 64}
        if expect_len.get(sig_algo) != sig_len:
            problems.append(f"sig_algo {sig_algo} with sig_len {sig_len}")
        elif sig_algo == KOTA_SIG_NONE:
            if pubkey:
                print("  signature  : MISSING (package is unsigned)")
                problems.append("package is unsigned, but --pubkey asks for a signed one")
        else:
            if pubkey:
                good = verify_signature(hdr[:2312], sig_algo, hdr[2312:2312 + sig_len], pubkey)
                print(f"  signature  : {'OK' if good else 'BAD'}")
                if not good:
                    problems.append("signature does not verify")
            else:
                print("  signature  : not checked (pass --pubkey)")

        for i in range(min(count, KOTA_MAX_COMPS)):
            off = 256 + i * KOTA_COMP_ENTRY_SIZE
            name, ctype, cflags, _, _, poff, psize, usize, sha, _ = struct.unpack(
                "<32sBBHIQQQ32s32s", hdr[off : off + KOTA_COMP_ENTRY_SIZE]
            )
            cname = _cstr(name)
            if poff < KOTA_HDR_SIZE or psize == 0 or poff + psize > file_size:
                problems.append(f"comp '{cname}' payload [0x{poff:x}, +{psize}) outside the file")
                print(f"    [{i}] {cname:<16s} off=0x{poff:x} size={psize} OUT OF BOUNDS")
                continue
            if ctype not in COMP_TYPE_NAMES:
                problems.append(f"comp '{cname}' unknown type {ctype}")
            f.seek(poff)
            pdata = f.read(psize)
            match = hashlib.sha256(pdata).digest() == sha
            if not match:
                problems.append(f"comp '{cname}' SHA-256 mismatch")
            extra = ""
            if ctype == KOTA_COMP_FS_BUNDLE and len(pdata) < 32:
                problems.append(f"comp '{cname}' KFS1 bundle is {len(pdata)} B, shorter than its 32 B header")
            elif ctype == KOTA_COMP_FS_BUNDLE:
                kmagic, kver, kcnt = struct.unpack("<III", pdata[:12])
                if kmagic != KFS1_MAGIC or kver != KFS1_VERSION:
                    problems.append(f"comp '{cname}' bad KFS1 header (magic 0x{kmagic:08x}, version {kver})")
                else:
                    kpos, nw, ngz, nd = 32, 0, 0, 0
                    mount_pt = cname[3:] if cname.startswith("fs:") else ""
                    kfs1_total += kcnt
                    for _ in range(kcnt):
                        if kpos + 192 > len(pdata):
                            problems.append(f"comp '{cname}' truncated KFS1 entry")
                            break
                        erel, _, eflags, esz, esha, eusz, _ = struct.unpack(
                            "<128sIIQ32sQ8s", pdata[kpos : kpos + 192]
                        )
                        kpos += 192
                        if kpos + esz > len(pdata):
                            problems.append(f"comp '{cname}' truncated KFS1 payload for '{_cstr(erel)}'")
                            break
                        epayload = pdata[kpos : kpos + esz]
                        kpos += esz
                        # The device applies these path rules; report what it would refuse
                        try:
                            erel_s = erel.split(b"\x00", 1)[0].decode("utf-8")
                            check_rel_path(erel_s, "KFS1 entry path")
                            eroot, eroot_rel = overlay_root_rel(mount_pt, erel_s)
                            check_root_rel(eroot_rel, "KFS1 entry path")
                            ekey = (eroot, eroot_rel.casefold())
                            if ekey in kfs1_seen:
                                raise ValueError(f"{eroot}/{eroot_rel}: duplicate entry (FAT is case-insensitive)")
                            kfs1_seen[ekey] = cname
                            if not (eflags & KFS1_FLAG_DELETE):
                                kfs1_written.add(ekey)
                        except (UnicodeDecodeError, ValueError) as exc:
                            problems.append(f"comp '{cname}': {exc}")
                        if eflags & KFS1_FLAG_DELETE:
                            nd += 1
                        elif eflags & KFS1_FLAG_GZIP:
                            nw += 1
                            ngz += 1
                            try:
                                # One gzip member and nothing after it, as the device requires
                                d = zlib.decompressobj(wbits=31)
                                raw = d.decompress(epayload) + d.flush()
                                if not d.eof or d.unused_data:
                                    raise ValueError("data after the gzip trailer or truncated stream")
                                if eusz > esz * 1032 + 1024:
                                    raise ValueError(f"uncompressed_size {eusz} exceeds what {esz} B can encode")
                            except Exception as exc:
                                problems.append(f"comp '{cname}' bad gzip for '{_cstr(erel)}': {exc}")
                            else:
                                if len(raw) != eusz or hashlib.sha256(raw).digest() != esha:
                                    problems.append(f"comp '{cname}' gzip size/SHA mismatch for '{_cstr(erel)}'")
                        else:
                            nw += 1
                            if hashlib.sha256(epayload).digest() != esha:
                                problems.append(f"comp '{cname}' SHA mismatch for '{_cstr(erel)}'")
                    else:
                        # The device accepts only zero padding after the last entry
                        if any(pdata[kpos:]):
                            problems.append(f"comp '{cname}' has non-zero data after its last KFS1 entry")
                    gz_note = f" [{ngz} gzip]" if ngz else ""
                    extra = f" (KFS1: {nw} write{gz_note}, {nd} del)"
            print(f"    [{i}] {cname:<16s} {COMP_TYPE_NAMES.get(ctype, str(ctype)):<9s} off=0x{poff:x} size={psize} sha256={'OK' if match else 'BAD'}{extra}")

    if kfs1_total > KFS1_MAX_FILES:
        problems.append(f"{kfs1_total} KFS1 entries; the device accepts at most {KFS1_MAX_FILES}")
    problems += nested_entry_problems(kfs1_seen.keys(), kfs1_written)
    for p in problems:
        print(f"ERROR: {p}")
    return 1 if problems else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="K230 OTA v2 (.kota) package tool")
    ap.add_argument("--inspect", metavar="FILE", help="Inspect and verify an existing .kota file")
    ap.add_argument("--mkcromfs", metavar="DIR", help="Build a standalone RT-Smart CROMFS image from DIR to -o OUTPUT")
    ap.add_argument("--pubkey", help="With --inspect: verify the signature (PEM key or raw blob)")
    ap.add_argument("-o", "--output", help="Output .kota path")
    ap.add_argument("--chip", default="k230", help="Target chip (k230 / k230d)")
    ap.add_argument("--board", default="none", help="Target board (CONFIG_BOARD)")
    ap.add_argument("--hw-rev-min", type=int, default=0)
    ap.add_argument("--hw-rev-max", type=int, default=0)
    ap.add_argument("--fw-version", type=int, default=0, help="Numeric fw version (default: 0)")
    ap.add_argument("--fw-ver-str", default="v2.0.0", help="Firmware version string")
    ap.add_argument("--rollback-index", type=int, default=0, help="Anti-rollback index")
    ap.add_argument("--rtt", help="OpenSBI + RT-Smart image path")
    ap.add_argument("--rtapp", help="rtapp.elf.gz path")
    ap.add_argument("--bin-image", help="Optional A/B bin image path (FAT or CROMFS)")
    ap.add_argument("--bin-dir", help="Pack directory as read-only CROMFS A/B /bin image (SPI NOR/NAND; eMMC/SD only "
                         "if the kernel enables RT_USING_DFS_CROMFS)")
    ap.add_argument("--spl", help="Optional SPL image path (fn_u-boot-spl.bin)")
    ap.add_argument("--fs-overlay", action="append", help="FS overlay MOUNT=LOCAL_DIR (repeatable)")
    ap.add_argument("--fs-delete", action="append", help="FS delete entry MOUNT:REL_PATH (repeatable)")
    ap.add_argument("--fs-compress", action="store_true", help="Gzip-compress compressible KFS1 overlay files (KFS1_FLAG_GZIP)")
    ap.add_argument("--require-ab-pair", action="store_true", help="Require rtt+rtapp pair")
    ap.add_argument("--sign-algo", choices=list(SIG_ALGO_MAP.keys()), default="none")
    ap.add_argument("--key", help="PEM private key path for signing")
    ap.add_argument("--export-pubkey-bin", help="Also export raw public key binary for PUFS")
    args = ap.parse_args()

    if args.inspect:
        try:
            return inspect_kota(args.inspect, args.pubkey)
        except ValueError as e:
            print(f"gen_ota_pkg: error: {e}", file=sys.stderr)
            return 1

    if args.mkcromfs:
        if not args.output:
            ap.error("--output is required with --mkcromfs")
        try:
            img = pack_cromfs_image(args.mkcromfs)
            os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
            with open(args.output, "wb") as f:
                f.write(img)
            print(f"Generated CROMFS image: {args.output} ({len(img)} B)")
            return 0
        except ValueError as e:
            print(f"gen_ota_pkg: error: {e}", file=sys.stderr)
            return 1

    if not args.output:
        ap.error("--output is required when building a package")

    try:
        build_kota(args)
    except ValueError as e:
        print(f"gen_ota_pkg: error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
