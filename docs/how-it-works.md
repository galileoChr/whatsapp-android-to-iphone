# How wa2ios works (for developers)

## Why start from a linked-device snapshot

A full Android → iOS conversion has to translate between two undocumented schemas: Android's `msgstore.db` (plain SQLite) and iOS's `ChatStorage.sqlite` (a Core Data store). That's where paid tools and earlier projects struggle. wa2ios avoids most of it:

1. While the iPhone is a **linked companion** of the Android account, WhatsApp history-syncs onto it, written by WhatsApp itself in native iOS format (in our run: 19,057 of 19,401 Android messages, plus thumbnails/media metadata).
2. Becoming the **main** device wipes that container, so we capture it first in an encrypted backup (**A**).
3. We only *top up* A's database, then put it into a backup taken after the switch (**B**) and restore.

## Modules

| File | Role |
|---|---|
| `android_reader.py` | Reads decrypted `msgstore.db` (read-only) into neutral `Chat`/`Message`/`Media` objects. Resolves `@lid` → phone JIDs via `jid_map`. |
| `ios_writer.py` | Copies A's `ChatStorage.sqlite`, (1) sets `ZMEDIALOCALPATH` on media items whose file is missing using the Android file with the same stanza id, (2) inserts Android-only messages into the matching chat. |
| `merge_recent.py` | Copies messages that reached the iPhone after A (from B's database) column-for-column, remapping foreign keys. |
| `backup_editor.py` | Edits a **copy** of an encrypted iOS backup: replace/add/remove files, re-encrypt `Manifest.db`. |
| `ios_backup.py` | Read helpers for encrypted backups (via `iphone_backup_decrypt`). |
| `cli.py` | The commands in the README; `migrate` orchestrates all of the above. |

## Matching and conventions

- **Chat matching by stanza id.** Android `message.key_id` == iOS `ZWAMESSAGE.ZSTANZAID`. Each Android chat is mapped to the iOS chat that contains its known stanza ids (no guessing between `@lid` and `@s.whatsapp.net` sessions). Chats with zero overlap are skipped (in practice: only encryption banners/calls).
- **Media matching by stanza id**, then the file is copied to `Message/Media/<chat jid>/<u0>/<u1>/<uuid>.<ext>`, the same layout WhatsApp uses. `ZVCARDNAME` holds the base64 SHA-256 of the plaintext file (same as Android's `message_media.file_hash`); `ZVCARDSTRING` holds the MIME type; captions live in `ZWAMEDIAITEM.ZTITLE`.
- **Copy conventions, don't invent them.** For new rows, `ZFLAGS`, `ZMESSAGESTATUS`, `ZDATAITEMVERSION`, `ZSPOTLIGHTSTATUS`, `ZGROUPEVENTTYPE` are the modal values the same database uses for that (session type, from-me, message type). `ZPUSHNAME` is copied from the nearest message by the same sender.
- **Dates:** Android ms since 1970 → iOS seconds since 2001 (`- 978307200`).
- **Ordering:** `ZSORT` is per chat; history-synced rows use negative values. New rows are interleaved by date and the chat is renumbered so its **highest ZSORT stays where it was** (keeps `ZMESSAGECOUNTER` valid). Preview fields (`ZLASTMESSAGE*`, `ZLASTSESSION`) are updated if the last message changes.
- **Core Data bookkeeping:** `Z_PRIMARYKEY.Z_MAX` advanced for every entity written; entity ids are read from the table, not hard-coded; refuses if the store has triggers.
- **Checks (rollback on any failure):** orphan messages/media, group sender in the wrong chat, duplicate `ZSORT` or stanza id, counter ≤ max `ZSORT`, multiple previews, `Z_MAX` behind rows, original rows unchanged (count/PK/date fingerprint), expected row count, `PRAGMA integrity_check`.

## Encrypted backup format (iOS 10+)

- `Manifest.plist` → `BackupKeyBag` (class keys, wrapped by PBKDF2(SHA-256, DPSL/DPIC) → PBKDF2(SHA-1, SALT/ITER) of the password) and `ManifestKey` (4-byte LE class + RFC 3394-wrapped key).
- `Manifest.db` is AES-256-CBC (zero IV, PKCS#7) under the manifest key. `Files(fileID, domain, relativePath, flags, file)`; `fileID = sha1(f"{domain}-{relativePath}")`; `flags` 1 = file, 2 = directory; `file` is an NSKeyedArchiver `MBFile` plist with `EncryptionKey` (class prefix + wrapped per-file key), `ProtectionClass`, `Size`, `Mode`, … No content digest is required.
- Each file is AES-256-CBC (zero IV, PKCS#7) under its own random key. Empty files are a 16-byte padding block.
- New files clone metadata from an existing record of the same kind; missing parent **directory records** are created too.
- Two backups of the same phone can have **different keybags**, so files moved between backups must be decrypted and re-encrypted.

## The journal trap (and why `restore` uses `--remove`)

iOS backups never contain SQLite `-wal`/`-shm` files. Both restore modes we tried before the final one failed:

1. **Keep-existing restore** (`pymobiledevice3 backup2 restore` default `--no-remove`): the phone kept the `-wal` of the database it had before the restore; SQLite replayed it over our database → WhatsApp: *"trouble reading your chat history"*, recovery fails, it creates an empty database.
2. **Shipping empty `-wal`/`-shm` in the backup:** history loads, but the restored `-shm` can't be grown through `mmap`; the first `sqlite3_wal_checkpoint_v2` after a save dies with `EXC_BAD_ACCESS / SIGBUS — KERN_MEMORY_ERROR, "FS pagein error: 22 Invalid argument"`.
3. **Working:** remove all `ChatStorage.sqlite-wal/-shm` entries from the backup and restore with **`--remove`** (what Finder's *Restore Backup* does). No journal files exist on the phone afterwards; WhatsApp creates fresh ones.

Related: backups also copy a live database *without* its `-wal`, so a backup taken while WhatsApp is open can contain a malformed `ChatStorage.sqlite`. Force-close WhatsApp before backing up; `migrate` checks integrity and refuses otherwise.

## Restore needs free space

The device stages the incoming files before swapping: a 29 GB backup needed ~32 GB free (`MBErrorDomain/106`, *Insufficient free disk space on device to restore*). Offloading apps is the safest way to get it temporarily.

## Known gaps / ideas

- Chats that exist only on Android (no overlap with the linked-device history) are not created yet.
- Android-only *new* media get no `ZMEDIAKEY`/`ZMETADATA` (can't be re-downloaded, but display from the local file).
- Message types not copied: calls, system notices, view-once, polls/events (iOS type 76), Meta AI.
- A "from scratch" mode (no linked-device snapshot) would need full chat/session creation.
