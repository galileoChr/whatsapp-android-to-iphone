# Transfer WhatsApp from Android to iPhone, without a factory reset (free, open source)

**No factory reset. No paid tools. Your chats, photos, videos and voice notes end up in WhatsApp on the iPhone, as the *main* device.**

WhatsApp's official Android → iPhone transfer only works while setting up a *brand-new or erased* iPhone. If your iPhone is already set up, the only options have been paid "transfer" apps. wa2ios is a free, open-source alternative that runs on your Mac and that you can read line by line.

> ⚠️ **Read this first.** wa2ios edits WhatsApp's private database inside an encrypted iPhone backup and restores it. That is not supported by WhatsApp, Meta or Apple, and their formats can change without notice. The method below is careful: it never modifies your originals, verifies everything it writes, and has a rollback. It has still been tested on **one Android → iPhone migration** (Galaxy S25 → iPhone 13, iOS 27.2, December 2026). Use it at your own risk and keep your backups until you're happy.

![How wa2ios works](docs/img/pipeline.svg)

## What you get

All of your WhatsApp history that's still on the Android phone ends up in WhatsApp on the iPhone: one-to-one and group chats, group senders, replies, reactions, photos, videos, voice notes and documents. How much that is depends entirely on your own history.

*For example:* in the migration this tool was built and tested on, about 20,000 messages and 3,000 photos, videos and voice notes went across. The only media missing afterwards were files that had already been deleted from the Android phone. The whole process took about two hours, mostly backups and the restore.

**Not transferred:** call history, view-once media, polls/events, Meta AI chats, status updates, and media files you'd already deleted on Android. Those still appear as a blurred preview if WhatsApp had one.

## How it works, in one paragraph

When an iPhone is a **linked device** of your Android WhatsApp, WhatsApp syncs your chat history onto it, *in the iPhone's own format*. The catch is that the moment you make the iPhone your *main* device, WhatsApp wipes that synced history. So wa2ios captures it in an iPhone backup **before** the switch, tops it up with anything only the Android phone has (newer messages and missing media files), and then puts it back into WhatsApp **after** the switch through a restore. Because ~98% of the history was written by WhatsApp itself, very little has to be "converted". That's what makes this reliable. For the internals see [docs/how-it-works.md](docs/how-it-works.md).

## What you need

- A **Mac** (Apple silicon or Intel) with [Homebrew](https://brew.sh) and Python 3.11+. *For now a Mac is required; see the FAQ about Windows/Linux.*
- USB cables for **both** phones
- WhatsApp working on the **Android** phone (it's your main device until the switch)
- The **iPhone** already set up, with enough free space. The restore temporarily needs roughly as much free space as the backup's size (≈30 GB on a typical phone). You can free it by *offloading* apps, which is safe and temporary.
- Your iPhone **passcode**, your **Apple ID** password, and about **2 hours** when you can be without WhatsApp for a while

## Step 0 · Install

```bash
brew install --cask android-platform-tools      # adb, to read the Android phone
git clone https://github.com/galileoChr/whatsapp-android-to-iphone.git && cd whatsapp-android-to-iphone
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m wa2ios doctor                          # checks tools + connected phones
```

Create two small **secret files**. They're ignored by git and never printed:

```bash
mkdir -p ~/wa2ios-secrets && chmod 700 ~/wa2ios-secrets
touch ~/wa2ios-secrets/whatsapp-key.txt ~/wa2ios-secrets/iphone-backup-password.txt
chmod 600 ~/wa2ios-secrets/*.txt
```

- `iphone-backup-password.txt`: the password for **encrypted** iPhone backups. If you've never set one, **make one up now** and save it in your password manager. Encrypted backups keep your saved passwords, Wi-Fi and Health data on restore; unencrypted ones lose them.
- `whatsapp-key.txt`: filled in at step 2.

## Step 1 · Link the iPhone as a companion device (and let history sync)

Skip this if WhatsApp on your iPhone is **already** a linked device of your Android WhatsApp.

1. On the iPhone, install WhatsApp. On the welcome screen choose **Link to existing account** (or ⋯ → *Link a device*). It shows a QR code.
2. On Android: WhatsApp → ⋮ → **Linked devices** → **Link a device** → scan it.
3. Keep both phones open, on Wi-Fi and charging until the iPhone has synced. Scroll back in a few chats to see how far the history goes. Wait until it stops growing.

## Step 2 · Android: encrypted backup with a 64-digit key

1. Android WhatsApp → **Settings → Chats → Chat backup → End-to-end encrypted backup → Turn on**.
2. Choose **"Use 64-digit encryption key instead"**. **Save the key in your password manager** too. Paste it into `~/wa2ios-secrets/whatsapp-key.txt` (spaces are fine).
3. Back on the *Chat backup* screen tap **Back up** and wait for "Last backup: just now".
4. Plug in the Android phone and enable **USB debugging** (*Settings → About phone → Software information → tap Build number 7×*, then *Developer options → USB debugging*). Tap **Allow** when asked.

```bash
python -m wa2ios android-pull    --out work/android
python -m wa2ios android-decrypt --key-file ~/wa2ios-secrets/whatsapp-key.txt --work work/android
# ✓ decrypted work/android/msgstore.db: 21,110 messages, newest 2026-12-01 16:18:00
```

**Don't use WhatsApp from here until step 9 is done.** Anything sent or received in between may not make it.

## Step 3 · iPhone: backup A ("base"), while it's still linked

Plug in the iPhone, unlock it, tap **Trust**. Set **Settings → Display & Brightness → Auto-Lock → Never** for the session.

```bash
python -m wa2ios ios-backup --password-file ~/wa2ios-secrets/iphone-backup-password.txt --out backups/A-base
```

The iPhone asks for its passcode (once to enable encryption, once to allow the backup). A first backup takes ~15–45 min. If it says *Device locked*, unlock it and run the same command again.

## Step 4 · Turn off Stolen Device Protection, then Find My

Apple refuses to restore any backup while **Find My** is on, and **Find My can't be turned off while Stolen Device Protection is on** (the switch is greyed out). So:

1. **Settings → Face ID & Passcode → Stolen Device Protection → Off.** At a familiar location it's immediate; elsewhere it may impose a **1-hour security delay**.
2. **Settings → [your name] → Find My → Find My iPhone → Off.**

You'll turn both back on at the end.

## Step 5 · The switch: make the iPhone your main WhatsApp

1. iPhone WhatsApp → **Settings → Log out** (ends linked mode; the synced history disappears, which is expected, it's in backup A).
2. Register with **your phone number** and the SMS code. Your Android phone asks to **Allow** the move. Allow it (Android WhatsApp logs out).
3. When offered **Restore from iCloud** or **Transfer from old device**, choose **neither**. Look for *Skip*. ("Transfer" is iPhone-to-iPhone only.)
4. Finish setup. Then: **Airplane mode on, Wi-Fi off** (so nothing new arrives), and **force-close WhatsApp** (swipe it away).

> **Why force-close?** iPhone backups copy WhatsApp's database *without* its journal file. Closing the app folds the journal in first; otherwise the backup's copy is incomplete and `migrate` will refuse it.

## Step 6 · Backup B ("target")

```bash
python -m wa2ios ios-backup --password-file ~/wa2ios-secrets/iphone-backup-password.txt \
    --start-from backups/A-base --out backups/B-target
```

`--start-from` clones backup A instantly (APFS copy-on-write) so only changes are transferred: a few minutes.

## Step 7 · Build the restore backup

```bash
python -m wa2ios migrate --password-file ~/wa2ios-secrets/iphone-backup-password.txt \
    --base backups/A-base --target backups/B-target --android work/android --out backups/C-restore
```

```
1/6 reading WhatsApp from both iPhone backups …
✓ both databases readable, same WhatsApp data model
2/6 adding Android-only messages and media …
✓ added 318 messages, attached 1476 media files; 71 media had no file on Android
3/6 carrying over messages that arrived after the base backup …
4/6 writing a new backup folder …
✓ wrote 14110 carried-over + 1506 Android media files and the new database
5/6 verifying the new backup from scratch …
✓ 15,617 written files decrypt back byte-for-byte; index OK
6/6 report …
✓ done in 9.8 min. Report: backups/C-restore.work/report.json
```

It never touches A or B; C is a new folder. If any of the 11 database checks or the byte-for-byte verification fails, it stops and tells you not to restore.

## Step 8 · Free up space on the iPhone

```bash
python -m wa2ios space --backup backups/C-restore --password-file ~/wa2ios-secrets/iphone-backup-password.txt
# iPhone free space: 26.8 GB of 118 GB
# restore needs about 32.0 GB free → ✗ free about 6.8 GB more
```

During a restore the iPhone holds the incoming backup alongside its current data, so it needs that much **temporarily**. Free it with **Settings → General → iPhone Storage → (big app) → Offload App**. *Offload*, not *Delete*: the app's data stays and the restore re-downloads it. **Don't** delete photos or messages to make room (iCloud Photos would delete them everywhere). Re-run `space` until it says ✓.

## Step 9 · Restore

Check: Airplane mode on, WhatsApp closed, Find My off, cable connected.

```bash
python -m wa2ios restore --password-file ~/wa2ios-secrets/iphone-backup-password.txt --backup backups/C-restore
```

This is a **clean** restore (`--remove`), the same as Finder's *Restore Backup*: the iPhone ends up exactly like backup C, without leftover files. That's essential (see [the journal trap](#troubleshooting)). It takes 15–30 min; the screen may go dark and the phone reboots.

## Step 10 · After the restore

1. Sign in to your Apple ID if asked (connect Wi-Fi first if it loops, or choose *Set up later*).
2. Apps re-download. Press and hold WhatsApp → **Prioritize Download**.
3. Open WhatsApp: your chats should be there. Open a few, scroll back, open some photos.
4. Airplane mode off → messages that waited on WhatsApp's servers arrive.
5. Turn **Find My** back on, then **Stolen Device Protection**.
6. Turn on WhatsApp's **iCloud chat backup** so your new history is protected.
7. Keep backups A/B/C until you're sure; then delete them and the secret files.

## Troubleshooting

![The journal trap](docs/img/journal-pitfall.svg)

| Symptom | Cause | Fix |
|---|---|---|
| Restore refused: *Insufficient free disk space* | the iPhone needs ~backup size free during restore | offload apps (step 8); nothing changed on the phone |
| *Find My iPhone* switch greyed out | Stolen Device Protection requires Find My | turn off Stolen Device Protection first (step 4) |
| *"WhatsApp seems to be having trouble reading your chat history"* | a stale `-wal` journal on the phone was replayed over the restored database | restore again with `wa2ios restore` (it uses `--remove`); don't ship journal files |
| History shows, but WhatsApp crashes within seconds | restored `-shm` file can't be memory-mapped (SIGBUS *FS pagein error 22* in `sqlite3_wal_checkpoint`) | same: no journal files in the backup + clean restore |
| `migrate`: *database is incomplete / malformed* | the backup was taken while WhatsApp was open | force-close WhatsApp and make that backup again |
| Blurry photos that won't open | the file was never on either phone | nothing to recover; WhatsApp's servers only keep media for a while |

You can read crash reports over USB with `python -m pymobiledevice3 crash ls` / `crash pull`.

## Rolling back

Nothing is lost at any point:

- **iPhone:** `python -m wa2ios restore --backup backups/A-base …` puts the iPhone back exactly as it was before the switch.
- **WhatsApp:** register WhatsApp on the Android phone again and choose **Restore**. It finds its local backup from step 2, with the full history. You can then link the iPhone again and retry.

## FAQ

**Is my data sent anywhere?** No. Everything runs locally between your Mac and the two phones over USB. Your WhatsApp key and backup password are read from files and never printed.

**Windows/Linux?** The libraries work there, but wa2ios relies on macOS's instant APFS copies (`cp -c`) and has only been tested on a Mac.

**Can I skip linking (step 1)?** Not with the current version. It only adds Android messages into chats the iPhone already has. Converting a whole history from scratch is possible, but much less proven.

**Why not use the paid tools?** You can. This exists for people who'd rather read the code that touches their messages, or whose paid tool didn't work.

## Engineering highlights

What it took to make this work, for the curious (details in [docs/how-it-works.md](docs/how-it-works.md)):

- **Reverse-engineered two undocumented databases.** Mapped Android's `msgstore.db` onto WhatsApp for iOS's Core Data store (`ChatStorage.sqlite`): entities, primary-key counters, per-chat sort order, Apple-epoch dates, `@lid` ↔ phone-number identities, and media paths and hashes. Every value written is learned from the target database's own conventions, not hard-coded.
- **Turned a hard problem into a small one.** Instead of converting 20k messages across schemas, it captures the iPhone's own linked-device copy (~98% of history, native format) before WhatsApp wipes it, and only tops up the difference.
- **Wrote an encrypted iOS backup editor.** It does keybag unlocking, RFC 3394 key wrapping, per-file AES-256-CBC, `Manifest.db` re-encryption and NSKeyedArchiver records, then verifies every written file by decrypting it again from scratch. Originals are never modified (APFS copy-on-write clones).
- **Debugged a production crash from iPhone crash logs.** WhatsApp crashed with `SIGBUS / FS pagein error 22` inside `sqlite3_wal_checkpoint_v2`. Pulling `.ips` reports over USB pinned it to restored SQLite `-shm` files, which led to the root cause (backups omit WAL files, and a non-clean restore leaves stale ones behind) and the fix.
- **Safety by design.** It is read-only on inputs, uses 11 database invariants with rollback, keeps secrets in files and out of the logs, and checks space and data-model compatibility before it touches a phone.

## Credits

Built on the shoulders of: [wa-crypt-tools](https://github.com/ElDavoo/wa-crypt-tools) (Android backup decryption), [iphone_backup_decrypt](https://github.com/jsharkey13/iphone_backup_decrypt) (encrypted iOS backups), [pymobiledevice3](https://github.com/doronz88/pymobiledevice3) (backup/restore over USB), and [WhatsApp-Chat-Exporter](https://github.com/KnugiHK/WhatsApp-Chat-Exporter). Earlier explorations of the same problem informed the approach: [watoi](https://github.com/residentsummer/watoi), [wamerge](https://github.com/theetherGit/wamerge), [whatferry](https://github.com/ariamis-be/whatferry), [wabridge](https://github.com/64n35h4/wabridge).

## License

MIT. Not affiliated with or endorsed by WhatsApp, Meta, Apple, Samsung or Google. "WhatsApp" is a trademark of its owner, used here only to describe compatibility.
