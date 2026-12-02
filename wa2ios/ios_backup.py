"""Read-only helpers for an encrypted iPhone backup (Finder / pymobiledevice3 format).

Extracts WhatsApp's shared-container files (ChatStorage.sqlite and friends) to a work folder.
The backup itself is never modified by this module.
"""
from __future__ import annotations

import os
import sqlite3
import sys

from iphone_backup_decrypt import EncryptedBackup

WA_DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
def read_password(path: str) -> str:
    """First line of a text file. Keeping secrets in files (not command lines) keeps them out of shell history."""
    with open(path, encoding="utf-8") as f:
        return f.readline().rstrip("\r\n")


def find_backup(root: str) -> str:
    """Return the per-device backup folder (the one containing Manifest.db) under root."""
    if os.path.isfile(os.path.join(root, "Manifest.db")):
        return root
    for name in os.listdir(root):
        p = os.path.join(root, name)
        if os.path.isfile(os.path.join(p, "Manifest.db")):
            return p
    raise FileNotFoundError(f"No Manifest.db under {root}")


def open_backup(root: str, password: str) -> EncryptedBackup:
    return EncryptedBackup(backup_directory=find_backup(root), passphrase=password)


def list_whatsapp_files(backup: EncryptedBackup) -> list[tuple[str, str, int]]:
    """(fileID, relativePath, flags) for every WhatsApp shared-container entry."""
    backup._decrypt_manifest_db_file()  # library helper: decrypts Manifest.db to a temp file
    con = sqlite3.connect(backup._temp_decrypted_manifest_db_path)
    rows = con.execute(
        "SELECT fileID, relativePath, flags FROM Files WHERE domain = ? ORDER BY relativePath",
        (WA_DOMAIN,)).fetchall()
    con.close()
    return rows


def extract_databases(backup: EncryptedBackup, out_dir: str) -> list[str]:
    """Extract every *.sqlite (+ -wal/-shm) in WhatsApp's shared container."""
    os.makedirs(out_dir, exist_ok=True)
    got = []
    for file_id, rel, flags in list_whatsapp_files(backup):
        if flags != 1:  # 1 = regular file
            continue
        base = os.path.basename(rel)
        if not (base.endswith(".sqlite") or base.endswith(".sqlite-wal") or base.endswith(".sqlite-shm")):
            continue
        dest = os.path.join(out_dir, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        backup.extract_file(relative_path=rel, domain_like=WA_DOMAIN, output_filename=dest)
        got.append(rel)
    return got
