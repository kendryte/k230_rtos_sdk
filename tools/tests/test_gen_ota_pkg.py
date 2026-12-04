import importlib.util
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PACKER = Path(__file__).resolve().parents[1] / "gen_ota_pkg.py"


def _load_packer():
    spec = importlib.util.spec_from_file_location("gen_ota_pkg", PACKER)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class GenOtaPkgTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "rtt.bin").write_bytes(b"OTA host test image")

    def packer(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-I", str(PACKER), *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, success, output)
        return output

    def test_component_digest_checked_on_inspection(self):
        self.packer("-o", "update.kota", "--rtt", "rtt.bin")
        self.packer("--inspect", "update.kota")
        image = self.root / "update.kota"
        data = bytearray(image.read_bytes())
        payload = (self.root / "rtt.bin").read_bytes()
        self.assertIn(payload, data)
        data[data.index(payload)] ^= 1
        image.write_bytes(data)
        self.assertIn(
            "SHA-256 mismatch",
            self.packer("--inspect", "update.kota", success=False),
        )

    def test_unsigned_package_rejected_when_verification_is_requested(self):
        self.packer("-o", "update.kota", "--rtt", "rtt.bin")
        output = self.packer(
            "--inspect", "update.kota", "--pubkey", "trusted.pub", success=False
        )
        self.assertIn("package is unsigned", output)

    @unittest.skipUnless(importlib.util.find_spec("cryptography"), "needs cryptography")
    def test_ecdsa_signed_package_roundtrip_and_tamper(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        for name in ("trusted", "other"):
            key = ec.generate_private_key(ec.SECP256R1())
            (self.root / f"{name}.pem").write_bytes(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
            self.packer(
                "-o", f"{name}.kota",
                "--rtt", "rtt.bin",
                "--sign-algo", "ecdsa-p256",
                "--key", f"{name}.pem",
                "--export-pubkey-bin", f"{name}.pub",
            )
        self.packer("--inspect", "trusted.kota", "--pubkey", "trusted.pub")
        self.assertIn(
            "signature does not verify",
            self.packer("--inspect", "trusted.kota", "--pubkey", "other.pub", success=False),
        )

        image = self.root / "trusted.kota"
        data = bytearray(image.read_bytes())
        data[100] ^= 1
        image.write_bytes(data)
        self.assertIn(
            "signature does not verify",
            self.packer("--inspect", "trusted.kota", "--pubkey", "trusted.pub", success=False),
        )

    def test_sm3_standard_vectors_with_python_fallback(self):
        pkg = _load_packer()
        vectors = (
            (b"abc", "66c7f0f462eeedd9d1f2d46bdc10e4e2"
                     "4167c4875cf2f7a2297da02b8f4ba8e0"),
            (b"abcd" * 16, "debe9ff92275b8a138604889c18e5a4"
                           "d6fdb70e5387e5765293dcba39c0c5732"),
        )
        for data, expected in vectors:
            self.assertEqual(pkg.sm3_digest(data).hex(), expected)
            with mock.patch.object(pkg.hashlib, "new", side_effect=ValueError):
                self.assertEqual(pkg.sm3_digest(data).hex(), expected)

    def test_sm2_signature_roundtrip_and_tamper(self):
        pkg = _load_packer()
        key = self.root / "sm2.key"
        pub = self.root / "sm2.pub"
        key.write_bytes((1).to_bytes(32, "big"))
        pkg.export_pubkey_blob(str(key), pkg.KOTA_SIG_SM2, str(pub))
        message = b"KOTA manifest" * 32
        sig = pkg.sm2_sign_raw(message, str(key))
        self.assertTrue(pkg.sm2_verify_raw(message, sig, str(pub)))
        self.assertFalse(pkg.sm2_verify_raw(message + b"!", sig, str(pub)))
        self.assertFalse(pkg.sm2_verify_raw(message, sig[:-1], str(pub)))

    def test_truncated_package_and_header_tamper(self):
        self.packer("-o", "update.kota", "--rtt", "rtt.bin")
        image = self.root / "update.kota"
        data = image.read_bytes()
        image.write_bytes(data[:-1])
        self.assertIn(
            "total_pkg_size",
            self.packer("--inspect", "update.kota", success=False),
        )
        image.write_bytes(data[:200])
        self.assertIn(
            "smaller than 4096B",
            self.packer("--inspect", "update.kota", success=False),
        )
        corrupt = bytearray(data)
        corrupt[100] ^= 1
        image.write_bytes(corrupt)
        self.assertIn(
            "header CRC mismatch",
            self.packer("--inspect", "update.kota", success=False),
        )

    def test_fixed_string_and_relative_path_boundaries(self):
        pkg = _load_packer()
        self.assertEqual(pkg.pad_str("abc", 4), b"abc\0")
        with self.assertRaises(ValueError):
            pkg.pad_str("abc", 3)
        with self.assertRaises(ValueError):
            pkg.pad_str("ab\u00e9", 4)
        for path in ("", "/a", "a//b", "a/../b", "a/.", "a\\b", "a\n", "a. "):
            with self.subTest(path=path), self.assertRaises(ValueError):
                pkg.check_rel_path(path, "test")
        pkg.check_rel_path("/".join(["a"] * pkg.KFS1_MAX_DEPTH), "test")
        with self.assertRaises(ValueError):
            pkg.check_rel_path("/".join(["a"] * (pkg.KFS1_MAX_DEPTH + 1)), "test")

    def test_cromfs_empty_file_and_directory_offsets(self):
        pkg = _load_packer()
        source = self.root / "cromfs"
        source.mkdir()
        (source / "empty-dir").mkdir()
        (source / "empty-file").touch()
        image = pkg.pack_cromfs_image(str(source))
        magic, _, _, total, pos, size = struct.unpack("<8sIIIII", image[:28])
        self.assertEqual(magic, pkg.CROMFS_MAGIC)
        self.assertEqual(total, len(image))
        entries = []
        end = pos + size
        while pos < end:
            attrs, name_len, stored, plain, offset = struct.unpack(
                "<HHIII", image[pos:pos + 16]
            )
            entries.append((attrs, stored, plain, offset))
            pos += 16 + pkg.roundup(name_len, pkg.CROMFS_ALIGN)
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(stored == plain == 0 for _, stored, plain, _ in entries))
        self.assertNotEqual(entries[0][3], entries[1][3])

    def test_kfs1_nested_paths_and_symlinks_rejected(self):
        first = self.root / "first"
        second = self.root / "second"
        first.mkdir()
        second.mkdir()
        (first / "foo").write_bytes(b"file")
        (second / "bar").write_bytes(b"nested")
        self.assertIn(
            "below",
            self.packer(
                "-o", "update.kota",
                "--fs-overlay", f"/sdcard={first}",
                "--fs-overlay", f"/sdcard/foo={second}",
                success=False,
            ),
        )
        (first / "foo").unlink()
        (first / "link").symlink_to(second / "bar")
        self.assertIn(
            "does not support symlinks",
            self.packer(
                "-o", "update.kota",
                "--fs-overlay", f"/sdcard={first}",
                success=False,
            ),
        )
        (first / "link").unlink()
        (first / "dir-link").symlink_to(second, target_is_directory=True)
        self.assertIn(
            "does not support symlinks",
            self.packer(
                "-o", "update.kota",
                "--fs-overlay", f"/sdcard={first}",
                success=False,
            ),
        )


if __name__ == "__main__":
    unittest.main()
