"""wa2ios: move WhatsApp history from an Android phone into an iPhone's WhatsApp (as the main device).

    python -m wa2ios doctor
    python -m wa2ios android-pull   --out work/android
    python -m wa2ios android-decrypt --key-file key.txt --work work/android
    python -m wa2ios ios-backup     --password-file pw.txt --out backups/1-before
    python -m wa2ios space
    python -m wa2ios migrate        --password-file pw.txt --base backups/1-before --target backups/2-after \
                                     --android work/android --out backups/3-restore
    python -m wa2ios restore        --password-file pw.txt --backup backups/3-restore

See README.md for the full walkthrough. Every command only READS its inputs; outputs always go to new folders.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse

WA_DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
ANDROID_WA = "/sdcard/Android/media/com.whatsapp/WhatsApp"
JOURNALS = ("ChatStorage.sqlite-wal", "ChatStorage.sqlite-shm")


# ---------------------------------------------------------------- helpers
def die(msg: str):
    print(f"\n✗ {msg}", file=sys.stderr)
    sys.exit(1)


def ok(msg: str):
    print(f"✓ {msg}", flush=True)


def secret(path: str) -> str:
    if not path or not os.path.isfile(path):
        die(f"secret file not found: {path}")
    with open(path, encoding="utf-8") as f:
        s = f.readline().rstrip("\r\n")
    if not s:
        die(f"{path} is empty")
    return s


def pmd(*args, capture=False):
    """Run pymobiledevice3 from the same Python environment."""
    cmd = [sys.executable, "-m", "pymobiledevice3", *args]
    if capture:
        return subprocess.run(cmd, capture_output=True, text=True)
    return subprocess.run(cmd)


def ro(path: str) -> sqlite3.Connection:
    con = sqlite3.connect("file:" + urllib.parse.quote(path) + "?immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    return con


async def _free_space():
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.afc import AfcService
    ld = await create_using_usbmux()
    async with AfcService(ld) as afc:
        i = await afc.get_device_info()
    return int(i["FSFreeBytes"]), int(i["FSTotalBytes"])


def iphone_free_space() -> tuple[int, int]:
    return asyncio.run(_free_space())


def backup_payload_bytes(backup_root: str, password: str) -> int:
    """Total size of all files in a backup = roughly the free space the iPhone needs to restore it."""
    from .ios_backup import open_backup
    b = open_backup(backup_root, password)
    b._decrypt_manifest_db_file()
    total = 0
    for (blob,) in sqlite3.connect(b._temp_decrypted_manifest_db_path).execute("SELECT file FROM Files WHERE flags=1"):
        p = plistlib.loads(blob)
        total += int(p["$objects"][p["$top"]["root"].data].get("Size", 0))
    return total


def extract_wa(backup_root: str, password: str, out_dir: str) -> dict:
    from .ios_backup import open_backup
    b = open_backup(backup_root, password)
    os.makedirs(out_dir, exist_ok=True)
    got = {}
    for rel in ("ChatStorage.sqlite", "LID.sqlite"):
        dest = os.path.join(out_dir, rel)
        b.extract_file(relative_path=rel, domain_like=WA_DOMAIN, output_filename=dest)
        got[rel] = dest
    return got


def model_fingerprint(db: str):
    con = ro(db)
    meta = plistlib.loads(con.execute("SELECT Z_PLIST FROM Z_METADATA").fetchone()[0])
    ents = dict(con.execute("SELECT Z_NAME, Z_ENT FROM Z_PRIMARYKEY").fetchall())
    return meta.get("NSStoreModelVersionHashesDigest"), ents


# ---------------------------------------------------------------- commands
def cmd_doctor(a):
    problems = 0
    for tool in ("adb",):
        if shutil.which(tool):
            ok(f"{tool} found")
        else:
            print(f"✗ {tool} missing (brew install --cask android-platform-tools)"); problems += 1
    for mod in ("pymobiledevice3", "iphone_backup_decrypt", "wa_crypt_tools", "Crypto"):
        try:
            __import__(mod); ok(f"python module {mod}")
        except ImportError:
            print(f"✗ python module {mod} missing (pip install -r requirements.txt)"); problems += 1
    if shutil.which("adb"):
        out = subprocess.run(["adb", "devices"], capture_output=True, text=True).stdout.strip().splitlines()[1:]
        devs = [l for l in out if l.strip()]
        if any("\tdevice" in l for l in devs):
            ok("Android phone connected and authorized")
        else:
            print(f"• Android: {'unauthorized — tap Allow on the phone' if devs else 'not connected'}")
    r = pmd("usbmux", "list", capture=True)
    print("✓ iPhone connected" if '"DeviceName"' in r.stdout else "• iPhone: not connected / not trusted")
    sys.exit(1 if problems else 0)


def cmd_android_pull(a):
    os.makedirs(a.out, exist_ok=True)
    for src in (f"{ANDROID_WA}/Databases/msgstore.db.crypt15", f"{ANDROID_WA}/Backups/wa.db.crypt15", f"{ANDROID_WA}/Media"):
        r = subprocess.run(["adb", "pull", "-a", src, a.out + "/"], capture_output=True, text=True)
        if r.returncode and "Media" not in src and "wa.db" not in src:
            die(f"adb pull failed for {src}:\n{r.stderr.strip()}\nDid you make a fresh end-to-end encrypted backup with a 64-digit key?")
        print(r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr.strip())
    ok(f"pulled into {a.out}  (media in {a.out}/Media)")


def cmd_android_decrypt(a):
    key = secret(a.key_file).replace(" ", "").replace("-", "").lower()
    if len(key) != 64:
        die("the key file should contain the 64-digit (hex) key WhatsApp showed you")
    src = os.path.join(a.work, "msgstore.db.crypt15")
    dst = os.path.join(a.work, "msgstore.db")
    runner = "import sys; from wa_crypt_tools.wadecrypt import main; sys.argv = ['wadecrypt'] + sys.argv[1:]; sys.exit(main())"
    r = subprocess.run([sys.executable, "-c", runner, key, src, dst], capture_output=True, text=True)
    if r.returncode or not os.path.exists(dst):
        die("decryption failed. Is the backup a fresh one made AFTER turning on the 64-digit key?")
    n, last = sqlite3.connect(dst).execute("SELECT count(*), datetime(max(timestamp)/1000,'unixepoch','localtime') FROM message").fetchone()
    ok(f"decrypted {dst}: {n:,} messages, newest {last}")


def cmd_space(a):
    free, total = iphone_free_space()
    print(f"iPhone free space: {free/1e9:.1f} GB of {total/1e9:.0f} GB")
    if a.backup:
        need = backup_payload_bytes(a.backup, secret(a.password_file))
        print(f"restore needs about {need/1e9:.1f} GB free → "
              + ("✓ enough" if free > need * 1.05 else f"✗ free about {(need*1.05-free)/1e9:.1f} GB more (Settings → General → iPhone Storage → Offload App)"))


def cmd_ios_backup(a):
    pw = secret(a.password_file)
    r = pmd("backup2", "encryption", capture=True)
    if r.stdout.strip().endswith("off"):
        print("• backup encryption is OFF — turning it on (the iPhone will ask for its passcode)")
        if pmd("backup2", "encryption", "on", pw).returncode:
            die("could not turn on backup encryption")
    if os.path.exists(a.out):
        die(f"{a.out} already exists — pick a new folder (backups are never overwritten)")
    if a.start_from:  # instant APFS clone of an older backup → only changes are transferred
        subprocess.run(["cp", "-cR", a.start_from, a.out], check=True)
    else:
        os.makedirs(a.out)
    print("• backing up… keep the iPhone unlocked; enter its passcode if asked")
    pmd("backup2", "backup", *([] if a.start_from else ["--full"]), a.out)
    st = None
    for d in os.listdir(a.out):
        p = os.path.join(a.out, d, "Status.plist")
        if os.path.isfile(p):
            st = plistlib.load(open(p, "rb"))
    if not st or st.get("SnapshotState") != "finished":
        die("backup did not finish (iPhone locked? cable?) — just run the same command again")
    ok(f"backup finished: {a.out}")


def cmd_migrate(a):
    from .backup_editor import BackupEditor
    from .ios_writer import run as write_history
    from .merge_recent import merge_recent

    pw = secret(a.password_file)
    if os.path.exists(a.out):
        die(f"{a.out} already exists")
    work = a.out.rstrip("/") + ".work"
    os.makedirs(work)
    t0 = time.time()

    print("1/6 reading WhatsApp from both iPhone backups …", flush=True)
    base = extract_wa(a.base, pw, os.path.join(work, "base"))
    target = extract_wa(a.target, pw, os.path.join(work, "target"))
    for label, db in (("base", base["ChatStorage.sqlite"]), ("target", target["ChatStorage.sqlite"])):
        try:
            res = ro(db).execute("PRAGMA integrity_check").fetchone()[0]
        except sqlite3.DatabaseError as e:
            res = str(e)
        if res != "ok":
            die(f"the {label} backup's WhatsApp database is incomplete ({res}).\n"
                "  Force-close WhatsApp on the iPhone (swipe it away), then make that backup again.")
    fb, ft = model_fingerprint(base["ChatStorage.sqlite"]), model_fingerprint(target["ChatStorage.sqlite"])
    if fb != ft:
        die("the two backups have different WhatsApp database models (was WhatsApp updated in between?). "
            "Make a fresh 'base' backup with the current WhatsApp version.")
    ok("both databases readable, same WhatsApp data model")

    print("2/6 adding Android-only messages and media …", flush=True)
    out_db = os.path.join(work, "ChatStorage.sqlite")
    rep = write_history(base["ChatStorage.sqlite"], out_db, base["LID.sqlite"],
                        os.path.join(a.android, "msgstore.db"), a.android)
    ok(f"added {sum(rep.added.values())} messages, attached {sum(rep.media_filled.values())} media files; "
       f"{sum(rep.media_unfillable.values())} media had no file on Android")

    print("3/6 carrying over messages that arrived after the base backup …", flush=True)
    since = ro(base["ChatStorage.sqlite"]).execute("SELECT max(ZMESSAGEDATE) FROM ZWAMESSAGE").fetchone()[0] or 0
    recent = merge_recent(out_db, target["ChatStorage.sqlite"], [base["LID.sqlite"], target["LID.sqlite"]], since)
    ok(f"recent: { {k: v for k, v in recent.items() if k != 'checks'} }")

    print("4/6 writing a new backup folder …", flush=True)
    ed = BackupEditor(a.target, a.out, pw)
    q = lambda sql: (ed.db.execute(sql, (WA_DOMAIN,)).fetchone() or [None])[0]
    dir_tpl = (q("SELECT relativePath FROM Files WHERE domain=? AND flags=2 AND relativePath LIKE 'Message/Media/%/%/%' LIMIT 1")
               or q("SELECT relativePath FROM Files WHERE domain=? AND flags=2 AND relativePath LIKE 'Message%' LIMIT 1")
               or q("SELECT relativePath FROM Files WHERE domain=? AND flags=2 AND relativePath<>'' LIMIT 1"))
    file_tpl = q("SELECT relativePath FROM Files WHERE domain=? AND flags=1 AND relativePath LIKE 'Message/Media/%' LIMIT 1") or "ChatStorage.sqlite"

    # media the base database points to but the target backup lost (WhatsApp wipes linked-device media on switch)
    from .ios_backup import open_backup
    src = open_backup(a.base, pw)
    src._decrypt_manifest_db_file()
    have = {r[0] for r in ed.db.execute("SELECT relativePath FROM Files WHERE domain=?", (WA_DOMAIN,))}
    want = [r[0] for r in sqlite3.connect(src._temp_decrypted_manifest_db_path).execute(
        "SELECT relativePath FROM Files WHERE domain=? AND flags=1 AND relativePath LIKE 'Message/%'", (WA_DOMAIN,)) if r[0] not in have]
    carry = os.path.join(work, "carry")
    for i, rel in enumerate(want, 1):
        local = os.path.join(carry, rel)
        os.makedirs(os.path.dirname(local), exist_ok=True)
        src.extract_file(relative_path=rel, domain_like=WA_DOMAIN, output_filename=local)
        ed.add_file(WA_DOMAIN, rel, local, file_tpl, dir_tpl)
        if i % 2000 == 0:
            print(f"    carried {i}/{len(want)}", flush=True)
    for i, (rel, srcpath, _) in enumerate(rep.files, 1):
        ed.add_file(WA_DOMAIN, rel, srcpath, file_tpl, dir_tpl)
    ed.replace_file(WA_DOMAIN, "ChatStorage.sqlite", out_db)
    # IMPORTANT: no -wal/-shm. Backups never contain them; `restore` uses --remove so the iPhone's stale ones are deleted
    # and WhatsApp creates fresh ones. (Shipping empty ones made WhatsApp crash on its first database checkpoint.)
    for j in JOURNALS:
        ed.remove_file(WA_DOMAIN, j)
    ed.save()
    ok(f"wrote {len(want)} carried-over + {len(rep.files)} Android media files and the new database")

    print("5/6 verifying the new backup from scratch …", flush=True)
    v = ed.verify(pw)
    if v["mismatched"] or v["manifest_integrity"] != "ok":
        die(f"verification failed — do NOT restore this backup: {v}")
    ok(f"{v['checked']:,} written files decrypt back byte-for-byte; index OK")

    print("6/6 report …", flush=True)
    report = {"output_backup": a.out, "minutes": round((time.time() - t0) / 60, 1),
              "messages_added": dict(rep.added), "media_attached": dict(rep.media_filled),
              "media_without_file": dict(rep.media_unfillable), "skipped": dict(rep.skipped),
              "recent": recent, "carried_media": len(want), "checks": rep.checks, "verify": v}
    with open(os.path.join(work, "report.json"), "w") as f:
        json.dump(report, f, indent=2, default=str)
    ok(f"done in {report['minutes']} min. Report: {work}/report.json")
    print(f"\nNext: python -m wa2ios space --backup {a.out} --password-file {a.password_file}")


def cmd_restore(a):
    pw = secret(a.password_file)
    free, _ = iphone_free_space()
    need = backup_payload_bytes(a.backup, pw)
    if free < need * 1.05 and not a.skip_space_check:
        die(f"iPhone has {free/1e9:.1f} GB free; restoring needs about {need/1e9:.1f} GB. "
            "Offload apps (Settings → General → iPhone Storage → Offload App) and try again.")
    print("This replaces the iPhone's data with the backup (like Finder → Restore Backup), then reboots it.\n"
          "Find My must be OFF. Keep the cable connected.")
    if input("Type RESTORE to continue: ").strip() != "RESTORE":
        die("cancelled")
    r = pmd("backup2", "restore", "--remove", "--password", pw, a.backup)
    if r.returncode:
        die("restore failed — the iPhone is unchanged if it refused at the start (space / Find My). See the message above.")
    ok("restore sent. The iPhone will reboot; then open WhatsApp.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="wa2ios", description=__doc__.split("\n\n")[0])
    sp = p.add_subparsers(dest="cmd", required=True)
    sp.add_parser("doctor", help="check tools and connected phones").set_defaults(fn=cmd_doctor)
    x = sp.add_parser("android-pull", help="copy WhatsApp backup + media off the Android phone (adb)")
    x.add_argument("--out", required=True); x.set_defaults(fn=cmd_android_pull)
    x = sp.add_parser("android-decrypt", help="decrypt msgstore.db.crypt15 with your 64-digit key")
    x.add_argument("--key-file", required=True); x.add_argument("--work", required=True); x.set_defaults(fn=cmd_android_decrypt)
    x = sp.add_parser("space", help="show iPhone free space (and what a restore needs)")
    x.add_argument("--backup"); x.add_argument("--password-file"); x.set_defaults(fn=cmd_space)
    x = sp.add_parser("ios-backup", help="encrypted iPhone backup into a NEW folder")
    x.add_argument("--password-file", required=True); x.add_argument("--out", required=True)
    x.add_argument("--start-from", help="older backup folder to clone first (faster, only changes are copied)")
    x.set_defaults(fn=cmd_ios_backup)
    x = sp.add_parser("migrate", help="build the restore backup (reads only; writes a new folder)")
    x.add_argument("--password-file", required=True)
    x.add_argument("--base", required=True, help="backup taken while the iPhone was still a LINKED device")
    x.add_argument("--target", required=True, help="backup taken AFTER WhatsApp became main on the iPhone")
    x.add_argument("--android", required=True, help="folder from android-pull/decrypt (msgstore.db + Media/)")
    x.add_argument("--out", required=True)
    x.set_defaults(fn=cmd_migrate)
    x = sp.add_parser("restore", help="restore the built backup onto the iPhone (clean restore)")
    x.add_argument("--password-file", required=True); x.add_argument("--backup", required=True)
    x.add_argument("--skip-space-check", action="store_true"); x.set_defaults(fn=cmd_restore)
    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
