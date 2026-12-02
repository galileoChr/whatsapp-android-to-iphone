"""Edit a COPY of an encrypted iPhone backup: replace / add / remove files, then re-encrypt the index.

Format (same as Finder / pymobiledevice3 backups, iOS 10+):
  * Manifest.plist  -> BackupKeyBag (class keys, wrapped by a key derived from the backup password)
                       ManifestKey  (4-byte LE protection class + RFC 3394-wrapped key for Manifest.db)
  * Manifest.db     -> AES-256-CBC (zero IV, PKCS7) SQLite index: Files(fileID, domain, relativePath, flags, file)
                       `file` is an NSKeyedArchiver MBFile plist; EncryptionKey = class prefix + wrapped per-file key
  * <id[:2]>/<id>   -> each file's bytes, AES-256-CBC (zero IV, PKCS7) under its own per-file key
  * fileID          =  sha1(f"{domain}-{relativePath}")

The source backup is never written to. All edits happen in an APFS clone at `dst`.
"""
from __future__ import annotations

import hashlib
import os
import plistlib
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import time

from Crypto.Cipher import AES
from iphone_backup_decrypt import utils as ibd

BLOCK = 16


def file_id(domain: str, rel: str) -> str:
    return hashlib.sha1(f"{domain}-{rel}".encode()).hexdigest()


def _pad(b: bytes) -> bytes:
    n = BLOCK - len(b) % BLOCK
    return b + bytes([n]) * n


def encrypt_file(src: str, dst: str, key: bytes, chunk: int = 4 * 1024 * 1024) -> int:
    """Stream-encrypt src -> dst. Returns plaintext size."""
    c = AES.new(key, AES.MODE_CBC, iv=b"\0" * BLOCK)
    size = 0
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(src, "rb") as fi, open(dst + ".tmp", "wb") as fo:
        prev = fi.read(chunk)
        while True:
            nxt = fi.read(chunk)
            size += len(prev)
            if not nxt:
                fo.write(c.encrypt(_pad(prev)))
                break
            fo.write(c.encrypt(prev))  # chunk is a multiple of 16
            prev = nxt
    os.replace(dst + ".tmp", dst)
    return size


class BackupEditor:
    def __init__(self, src_root: str, dst_root: str, password: str):
        self.src = self._device_dir(src_root)
        if os.path.exists(dst_root):
            raise FileExistsError(f"{dst_root} already exists; refusing to overwrite")
        os.makedirs(dst_root)
        self.dst = os.path.join(dst_root, os.path.basename(self.src))
        # APFS clone: instant, no extra disk space until files change
        subprocess.run(["cp", "-cR", self.src, self.dst], check=True)
        with open(os.path.join(self.dst, "Manifest.plist"), "rb") as f:
            self.manifest = plistlib.load(f)
        if not self.manifest.get("IsEncrypted"):
            raise ValueError("backup is not encrypted")
        self.keybag = ibd.BackupKeyBag(self.manifest["BackupKeyBag"])
        if not self.keybag.unlock_with_passphrase(password):
            raise ValueError("wrong backup password")
        mk = self.manifest["ManifestKey"]
        self.manifest_key = self.keybag.unwrap_key_for_class(struct.unpack("<l", mk[:4])[0], mk[4:])
        self.tmp = tempfile.mkdtemp(prefix="wa-manifest-")
        self.db_path = os.path.join(self.tmp, "Manifest.db")
        ibd.aes_decrypt_chunked(in_filename=os.path.join(self.dst, "Manifest.db"), out_filepath=self.db_path, key=self.manifest_key)
        self.db = sqlite3.connect(self.db_path)
        self.changed: dict[tuple[str, str], str] = {}   # (domain, rel) -> source path, for verification

    @staticmethod
    def _device_dir(root):
        if os.path.isfile(os.path.join(root, "Manifest.plist")):
            return root
        for n in os.listdir(root):
            if os.path.isfile(os.path.join(root, n, "Manifest.plist")):
                return os.path.join(root, n)
        raise FileNotFoundError(root)

    # ------------------------------------------------------------ records
    def _row(self, domain, rel):
        return self.db.execute("SELECT fileID, flags, file FROM Files WHERE domain=? AND relativePath=?", (domain, rel)).fetchone()

    @staticmethod
    def _root(p):
        return p["$objects"][p["$top"]["root"].data]

    def _blob_path(self, fid):
        return os.path.join(self.dst, fid[:2], fid)

    # ------------------------------------------------------------ operations
    def replace_file(self, domain: str, rel: str, src: str):
        """Replace an existing file's contents, keeping its per-file key and metadata."""
        fid, flags, blob = self._row(domain, rel) or (None, None, None)
        if fid is None or flags != 1:
            raise KeyError(f"{domain}/{rel} is not an existing regular file")
        p = plistlib.loads(blob)
        root = self._root(p)
        wrapped = p["$objects"][root["EncryptionKey"].data]["NS.data"]
        key = self.keybag.unwrap_key_for_class(root["ProtectionClass"], wrapped[4:])
        path = self._blob_path(fid)
        os.unlink(path)  # break the APFS clone link before writing (never touches the source backup)
        size = encrypt_file(src, path, key)
        now = int(time.time())
        root["Size"], root["LastModified"], root["LastStatusChange"] = size, now, now
        self.db.execute("UPDATE Files SET file=? WHERE fileID=?", (plistlib.dumps(p, fmt=plistlib.FMT_BINARY), fid))
        self.changed[(domain, rel)] = src

    def remove_file(self, domain: str, rel: str) -> bool:
        r = self._row(domain, rel)
        if not r:
            return False
        self.db.execute("DELETE FROM Files WHERE fileID=?", (r[0],))
        if os.path.exists(self._blob_path(r[0])):
            os.unlink(self._blob_path(r[0]))
        return True

    def ensure_dir(self, domain: str, rel_dir: str, template_rel: str):
        """Create directory records for rel_dir and any missing parents, cloned from an existing directory record."""
        parts = rel_dir.split("/")
        for i in range(1, len(parts) + 1):
            d = "/".join(parts[:i])
            if self._row(domain, d):
                continue
            _, flags, tblob = self._row(domain, template_rel)
            assert flags == 2, "template must be a directory"
            p = plistlib.loads(tblob)
            root = self._root(p)
            p["$objects"][root["RelativePath"].data] = d
            now = int(time.time())
            root["Birth"] = root["LastModified"] = root["LastStatusChange"] = now
            root.pop("InodeNumber", None)
            self.db.execute("INSERT INTO Files (fileID, domain, relativePath, flags, file) VALUES (?,?,?,2,?)",
                            (file_id(domain, d), domain, d, plistlib.dumps(p, fmt=plistlib.FMT_BINARY)))

    def add_file(self, domain: str, rel: str, src: str, template_rel: str, dir_template_rel: str):
        """Add a new regular file, cloning metadata from an existing file record of the same kind."""
        if self._row(domain, rel):
            raise FileExistsError(rel)
        self.ensure_dir(domain, os.path.dirname(rel), dir_template_rel)
        _, flags, tblob = self._row(domain, template_rel)
        assert flags == 1, "template must be a regular file"
        p = plistlib.loads(tblob)
        root = self._root(p)
        cls = root["ProtectionClass"]
        key = os.urandom(32)
        class_key = self.keybag.classes_keys[cls] if hasattr(self.keybag, "classes_keys") else None
        if class_key is None:
            raise RuntimeError(f"no class key {cls}")
        wrapped = AES.new(class_key, AES.MODE_KW).seal(key)
        p["$objects"][root["EncryptionKey"].data]["NS.data"] = struct.pack("<l", cls) + wrapped
        p["$objects"][root["RelativePath"].data] = rel
        fid = file_id(domain, rel)
        size = encrypt_file(src, self._blob_path(fid), key)
        now = int(time.time())
        root["Size"] = size
        root["Birth"] = root["LastModified"] = root["LastStatusChange"] = now
        root.pop("InodeNumber", None)
        self.db.execute("INSERT INTO Files (fileID, domain, relativePath, flags, file) VALUES (?,?,?,1,?)",
                        (fid, domain, rel, plistlib.dumps(p, fmt=plistlib.FMT_BINARY)))
        self.changed[(domain, rel)] = src

    # ------------------------------------------------------------ finish
    def save(self):
        self.db.commit()
        ok = self.db.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError(f"Manifest.db integrity: {ok}")
        self.db.close()
        out = os.path.join(self.dst, "Manifest.db")
        os.unlink(out)  # break clone link
        encrypt_file(self.db_path, out, self.manifest_key)
        shutil.rmtree(self.tmp, ignore_errors=True)
        return self.dst

    def verify(self, password: str) -> dict:
        """Re-open the edited backup from scratch and check every changed file decrypts to its source bytes."""
        from iphone_backup_decrypt import EncryptedBackup
        b = EncryptedBackup(backup_directory=self.dst, passphrase=password)
        bad, n = [], 0
        for (domain, rel), src in self.changed.items():
            data = b.extract_file_as_bytes(rel, domain_like=domain)
            with open(src, "rb") as f:
                if hashlib.sha256(data).digest() != hashlib.sha256(f.read()).digest():
                    bad.append(rel)
            n += 1
        b._decrypt_manifest_db_file()
        con = sqlite3.connect(b._temp_decrypted_manifest_db_path)
        integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        con.close()
        return {"checked": n, "mismatched": bad, "manifest_integrity": integrity}
