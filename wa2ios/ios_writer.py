"""Top up an iPhone WhatsApp ChatStorage.sqlite with Samsung-only data.

Strategy (see README): the iPhone's own database is the base. We only
  1. attach Samsung media files to iPhone media items that have no local file, and
  2. add Samsung messages the iPhone never received (matched to chats by shared stanza ids).
Every value we write is copied from the iPhone's own most common conventions.

Never touches the input file: works on a copy and returns a plan of media files to add to the backup.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .android_reader import AndroidStore, Message

APPLE_EPOCH = 978307200
IOS_TYPE = {"text": 0, "image": 1, "video": 2, "voice": 3, "audio": 3, "document": 8, "gif": 11, "sticker": 15}
MEDIA_TYPES = {1, 2, 3, 8, 11, 15}
EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "video/mp4": "mp4",
       "audio/ogg; codecs=opus": "opus", "audio/ogg": "opus", "audio/mpeg": "mp3", "audio/mp4": "m4a",
       "application/pdf": "pdf"}


def apple(ms: int) -> float:
    return float(ms // 1000 - APPLE_EPOCH)


@dataclass
class Report:
    media_filled: Counter = field(default_factory=Counter)
    media_unfillable: Counter = field(default_factory=Counter)
    added: Counter = field(default_factory=Counter)
    skipped: Counter = field(default_factory=Counter)
    new_group_members: int = 0
    chats_touched: int = 0
    checks: dict = field(default_factory=dict)
    files: list = field(default_factory=list)   # (backup relativePath, source path, size)


class Writer:
    def __init__(self, base_db: str, out_db: str, lid_db: str | None, android: AndroidStore, wa_dir: str):
        shutil.copyfile(base_db, out_db)
        self.db = sqlite3.connect(out_db)
        self.db.row_factory = sqlite3.Row
        self.a = android
        self.wa_dir = wa_dir
        self.r = Report()
        self.ent = {r["Z_NAME"]: r["Z_ENT"] for r in self.db.execute("SELECT Z_ENT, Z_NAME FROM Z_PRIMARYKEY")}
        if self.db.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger'").fetchone()[0]:
            raise RuntimeError("ChatStorage has triggers; refusing to write blindly")
        self.next_pk = {}
        for name, table in (("WAMessage", "ZWAMESSAGE"), ("WAMediaItem", "ZWAMEDIAITEM"), ("WAGroupMember", "ZWAGROUPMEMBER")):
            e = self.ent[name]
            zmax = self.db.execute("SELECT Z_MAX FROM Z_PRIMARYKEY WHERE Z_ENT=?", (e,)).fetchone()[0] or 0
            real = self.db.execute(f"SELECT coalesce(max(Z_PK),0) FROM {table}").fetchone()[0]
            self.next_pk[name] = max(zmax, real)
        self.lid2pn, self.pn2lid = {}, {}
        if lid_db and os.path.exists(lid_db):
            import urllib.parse
            l = sqlite3.connect("file:" + urllib.parse.quote(lid_db) + "?immutable=1", uri=True)
            for ident, phone in l.execute("SELECT ZIDENTIFIER, ZPHONENUMBER FROM ZWAZACCOUNT WHERE ZIDENTIFIER IS NOT NULL AND ZPHONENUMBER IS NOT NULL"):
                lid = ident if "@" in ident else f"{ident}@lid"
                pn = phone if "@" in phone else f"{phone.lstrip('+')}@s.whatsapp.net"
                self.lid2pn[lid] = pn
                self.pn2lid[pn] = lid
        self.a_lid2pn = android._lid_to_phone
        self.fingerprint_before = self._fingerprint()
        self.orig_max_pk = self.db.execute("SELECT coalesce(max(Z_PK),0) FROM ZWAMESSAGE").fetchone()[0]

    # ---------------------------------------------------------------- helpers
    def alloc(self, name):
        self.next_pk[name] += 1
        return self.next_pk[name]

    def forms(self, jid):
        if not jid:
            return set()
        out = {jid}
        for m in (self.lid2pn, self.pn2lid, self.a_lid2pn, {v: k for k, v in self.a_lid2pn.items()}):
            if jid in m:
                out.add(m[jid])
        return out

    def _fingerprint(self):
        return self.db.execute("SELECT count(*), total(Z_PK), total(ZMESSAGEDATE), total(length(ZTEXT)) FROM ZWAMESSAGE").fetchone()[:]

    def _conventions(self):
        """Modal column values per (session type, from_me, message type), learned from this very database."""
        cols = ("ZFLAGS", "ZMESSAGESTATUS", "ZDATAITEMVERSION", "ZSPOTLIGHTSTATUS", "ZGROUPEVENTTYPE")
        conv = {}
        for st in (0, 1):
            for fm in (0, 1):
                for t in set(IOS_TYPE.values()):
                    vals = {}
                    for c in cols:
                        row = None
                        for where, args in (("s.ZSESSIONTYPE=? AND m.ZISFROMME=? AND m.ZMESSAGETYPE=?", (st, fm, t)),
                                            ("m.ZISFROMME=? AND m.ZMESSAGETYPE=?", (fm, t)),
                                            ("s.ZSESSIONTYPE=? AND m.ZISFROMME=? AND m.ZMESSAGETYPE=0", (st, fm))):
                            row = self.db.execute(
                                f"SELECT m.{c} FROM ZWAMESSAGE m JOIN ZWACHATSESSION s ON s.Z_PK=m.ZCHATSESSION "
                                f"WHERE {where} AND m.{c} IS NOT NULL GROUP BY 1 ORDER BY count(*) DESC LIMIT 1", args).fetchone()
                            if row:
                                break
                        vals[c] = row[0] if row else 0
                    conv[(st, fm, t)] = vals
        return conv

    # ------------------------------------------------------------ media path
    def _place_media(self, chat_jid: str, src_rel: str, mime: str | None) -> tuple[str, str, int]:
        src = os.path.join(self.wa_dir, src_rel)
        ext = os.path.splitext(src_rel)[1].lstrip(".").lower() or EXT.get((mime or "").lower(), "bin")
        u = str(uuid.uuid4())
        rel = f"Media/{chat_jid}/{u[0]}/{u[1]}/{u}.{ext}"     # ZMEDIALOCALPATH form
        size = os.path.getsize(src)
        self.r.files.append((f"Message/{rel}", src, size))   # backup relativePath form
        return rel, src, size

    # ------------------------------------------------------------- 1. media
    def fill_media(self, by_key: dict[str, Message]):
        q = """SELECT m.Z_PK mpk, m.ZSTANZAID sid, m.ZMESSAGETYPE t, mi.Z_PK ipk, mi.ZFILESIZE size, s.ZCONTACTJID jid
               FROM ZWAMESSAGE m JOIN ZWAMEDIAITEM mi ON mi.Z_PK = m.ZMEDIAITEM
               JOIN ZWACHATSESSION s ON s.Z_PK = m.ZCHATSESSION
               WHERE m.ZMESSAGETYPE IN (1,2,3,8,11,15) AND (mi.ZMEDIALOCALPATH IS NULL OR mi.ZMEDIALOCALPATH = '')"""
        for row in self.db.execute(q).fetchall():
            am = by_key.get(row["sid"])
            if not (am and am.media and am.media.exists):
                self.r.media_unfillable[row["t"]] += 1
                continue
            rel, _, size = self._place_media(row["jid"], am.media.rel_path, am.media.mime)
            self.db.execute("UPDATE ZWAMEDIAITEM SET ZMEDIALOCALPATH=?, ZFILESIZE=coalesce(ZFILESIZE, ?), Z_OPT=coalesce(Z_OPT,1)+1 WHERE Z_PK=?",
                            (rel, size, row["ipk"]))
            self.r.media_filled[row["t"]] += 1

    # ------------------------------------------------------- 2. new messages
    def add_messages(self, chats):
        conv = self._conventions()
        sid2sess = dict(self.db.execute("SELECT ZSTANZAID, ZCHATSESSION FROM ZWAMESSAGE WHERE ZSTANZAID IS NOT NULL").fetchall())
        sessions = {r["Z_PK"]: r for r in self.db.execute("SELECT Z_PK, ZSESSIONTYPE, ZCONTACTJID FROM ZWACHATSESSION")}
        members = defaultdict(dict)
        for r in self.db.execute("SELECT Z_PK, ZCHATSESSION, ZMEMBERJID FROM ZWAGROUPMEMBER"):
            members[r["ZCHATSESSION"]][r["ZMEMBERJID"]] = r["Z_PK"]
        touched = set()
        for c in chats:
            votes = Counter(sid2sess[m.key_id] for m in c.messages if m.key_id in sid2sess)
            if len(votes) != 1:
                for m in c.messages:
                    if m.key_id not in sid2sess:
                        self.r.skipped["chat not on iPhone" if not votes else "chat ambiguous"] += 1
                continue
            spk = next(iter(votes))
            sess = sessions[spk]
            st, jid = sess["ZSESSIONTYPE"], sess["ZCONTACTJID"]
            for m in c.messages:
                if m.key_id in sid2sess or not m.key_id:
                    continue
                t = IOS_TYPE.get(m.kind)
                if t is None:
                    self.r.skipped[m.kind] += 1
                    continue
                if t in MEDIA_TYPES and not (m.media and m.media.exists):
                    self.r.skipped[f"{m.kind} (file missing)"] += 1
                    continue
                v = conv[(st if st in (0, 1) else 0, int(m.from_me), t)]
                pk = self.alloc("WAMessage")
                gm = None
                if st == 1 and not m.from_me and m.sender:
                    gm = next((members[spk][f] for f in self.forms(m.sender) if f in members[spk]), None)
                    if gm is None:
                        gm = self.alloc("WAGroupMember")
                        self.db.execute("""INSERT INTO ZWAGROUPMEMBER (Z_PK, Z_ENT, Z_OPT, ZCONTACTABID, ZISACTIVE, ZISADMIN,
                                           ZSENDERKEYSENT, ZCHATSESSION, ZMEMBERJID) VALUES (?,?,1,0,0,0,0,?,?)""",
                                        (gm, self.ent["WAGroupMember"], spk, m.sender))
                        members[spk][m.sender] = gm
                        self.r.new_group_members += 1
                pushname = self.db.execute(
                    "SELECT ZPUSHNAME FROM ZWAMESSAGE WHERE ZCHATSESSION=? AND ZISFROMME=? AND coalesce(ZGROUPMEMBER,0)=coalesce(?,0) "
                    "AND ZPUSHNAME IS NOT NULL ORDER BY abs(ZMESSAGEDATE-?) LIMIT 1", (spk, int(m.from_me), gm, apple(m.timestamp_ms))).fetchone()
                date = apple(m.timestamp_ms)
                text = m.text if t == 0 else (m.media.name if t == 8 else None)
                self.db.execute("""INSERT INTO ZWAMESSAGE (Z_PK, Z_ENT, Z_OPT, ZCHILDMESSAGESDELIVEREDCOUNT, ZCHILDMESSAGESPLAYEDCOUNT,
                    ZCHILDMESSAGESREADCOUNT, ZDATAITEMVERSION, ZDOCID, ZENCRETRYCOUNT, ZFILTEREDRECIPIENTCOUNT, ZFLAGS, ZGROUPEVENTTYPE,
                    ZISFROMME, ZMESSAGEERRORSTATUS, ZMESSAGESTATUS, ZMESSAGETYPE, ZSORT, ZSPOTLIGHTSTATUS, ZSTARRED, ZCHATSESSION,
                    ZGROUPMEMBER, ZMESSAGEDATE, ZSENTDATE, ZFROMJID, ZPUSHNAME, ZSTANZAID, ZTEXT, ZTOJID)
                    VALUES (?,?,1,0,0,0,?,0,0,0,?,?,?,0,?,?,0,?,?,?,?,?,?,?,?,?,?,?)""",
                    (pk, self.ent["WAMessage"], v["ZDATAITEMVERSION"], v["ZFLAGS"], v["ZGROUPEVENTTYPE"], int(m.from_me),
                     v["ZMESSAGESTATUS"], t, v["ZSPOTLIGHTSTATUS"], 1 if m.starred else None, spk, gm, date, date,
                     None if m.from_me else jid, pushname[0] if pushname else None, m.key_id, text, jid if m.from_me else None))
                if t in MEDIA_TYPES:
                    rel, _, size = self._place_media(jid, m.media.rel_path, m.media.mime)
                    ipk = self.alloc("WAMediaItem")
                    self.db.execute("""INSERT INTO ZWAMEDIAITEM (Z_PK, Z_ENT, Z_OPT, ZFILESIZE, ZMEDIAORIGIN, ZMOVIEDURATION, ZMESSAGE,
                        ZASPECTRATIO, ZMEDIALOCALPATH, ZTITLE, ZVCARDNAME, ZVCARDSTRING) VALUES (?,?,1,?,?,?,?,0.0,?,?,?,?)""",
                        (ipk, self.ent["WAMediaItem"], size, 1 if m.kind == "voice" else 0, int(m.media.duration or 0), pk,
                         rel, m.media.caption, m.media.file_hash, m.media.mime))
                    self.db.execute("UPDATE ZWAMESSAGE SET ZMEDIAITEM=? WHERE Z_PK=?", (ipk, pk))
                self.r.added[m.kind] += 1
                touched.add(spk)
        for spk in touched:
            self._resort(spk)
        self.r.chats_touched = len(touched)

    def _resort(self, spk):
        """Renumber ZSORT by date, keeping the chat's highest ZSORT where it was (so ZMESSAGECOUNTER stays valid)."""
        rows = self.db.execute("SELECT Z_PK, ZSORT, ZMESSAGEDATE FROM ZWAMESSAGE WHERE ZCHATSESSION=?", (spk,)).fetchall()
        old_max = max((r["ZSORT"] for r in rows if r["ZSORT"] is not None and r["ZSORT"] != 0), default=len(rows))
        # existing rows keep their relative order; new rows (ZSORT=0) slot in by date
        existing = sorted([r for r in rows if r["ZSORT"] != 0], key=lambda r: r["ZSORT"])
        new = sorted([r for r in rows if r["ZSORT"] == 0], key=lambda r: r["ZMESSAGEDATE"] or 0)
        merged, i = [], 0
        for r in existing:
            while i < len(new) and (r["ZMESSAGEDATE"] is not None and (new[i]["ZMESSAGEDATE"] or 0) < r["ZMESSAGEDATE"]):
                merged.append(new[i]); i += 1
            merged.append(r)
        merged.extend(new[i:])
        top = max(old_max, 1)
        n = len(merged)
        for idx, r in enumerate(merged):
            self.db.execute("UPDATE ZWAMESSAGE SET ZSORT=? WHERE Z_PK=?", (top - (n - 1 - idx), r["Z_PK"]))
        last = merged[-1]
        cur = self.db.execute("SELECT ZLASTMESSAGE, ZMESSAGECOUNTER FROM ZWACHATSESSION WHERE Z_PK=?", (spk,)).fetchone()
        if cur["ZLASTMESSAGE"] != last["Z_PK"]:
            lm = self.db.execute("SELECT ZTEXT, ZMESSAGEDATE FROM ZWAMESSAGE WHERE Z_PK=?", (last["Z_PK"],)).fetchone()
            self.db.execute("UPDATE ZWAMESSAGE SET ZLASTSESSION=NULL WHERE ZLASTSESSION=?", (spk,))
            self.db.execute("UPDATE ZWAMESSAGE SET ZLASTSESSION=? WHERE Z_PK=?", (spk, last["Z_PK"]))
            self.db.execute("""UPDATE ZWACHATSESSION SET ZLASTMESSAGE=?, ZLASTMESSAGETEXT=?,
                               ZLASTMESSAGEDATE=CASE WHEN ZLASTMESSAGEDATE > 3124137600 THEN ZLASTMESSAGEDATE ELSE ? END WHERE Z_PK=?""",
                            (last["Z_PK"], lm["ZTEXT"], lm["ZMESSAGEDATE"], spk))
        self.db.execute("UPDATE ZWACHATSESSION SET ZMESSAGECOUNTER=max(coalesce(ZMESSAGECOUNTER,0), ?), Z_OPT=coalesce(Z_OPT,1)+1 WHERE Z_PK=?",
                        (top + 1, spk))

    # --------------------------------------------------------------- finish
    def finish(self):
        for name in ("WAMessage", "WAMediaItem", "WAGroupMember"):
            self.db.execute("UPDATE Z_PRIMARYKEY SET Z_MAX=? WHERE Z_ENT=?", (self.next_pk[name], self.ent[name]))
        c = self.r.checks
        q1 = lambda sql: self.db.execute(sql).fetchone()[0]
        c["messages pointing at missing chat"] = q1("SELECT count(*) FROM ZWAMESSAGE m LEFT JOIN ZWACHATSESSION s ON s.Z_PK=m.ZCHATSESSION WHERE m.ZCHATSESSION IS NOT NULL AND s.Z_PK IS NULL")
        c["media pointing at missing message"] = q1("SELECT count(*) FROM ZWAMEDIAITEM i LEFT JOIN ZWAMESSAGE m ON m.Z_PK=i.ZMESSAGE WHERE i.ZMESSAGE IS NOT NULL AND m.Z_PK IS NULL")
        c["group sender from another chat"] = q1("SELECT count(*) FROM ZWAMESSAGE m JOIN ZWAGROUPMEMBER g ON g.Z_PK=m.ZGROUPMEMBER WHERE g.ZCHATSESSION<>m.ZCHATSESSION")
        c["duplicate ZSORT within a chat"] = q1("SELECT count(*) FROM (SELECT ZCHATSESSION, ZSORT FROM ZWAMESSAGE GROUP BY 1,2 HAVING count(*)>1)")
        c["chat counter not above highest ZSORT"] = q1("SELECT count(*) FROM ZWACHATSESSION s WHERE ZMESSAGECOUNTER <= (SELECT max(ZSORT) FROM ZWAMESSAGE m WHERE m.ZCHATSESSION=s.Z_PK)")
        c["duplicate stanza id within a chat"] = q1("SELECT count(*) FROM (SELECT ZCHATSESSION, ZSTANZAID FROM ZWAMESSAGE WHERE ZSTANZAID IS NOT NULL GROUP BY 1,2 HAVING count(*)>1)")
        c["chats with >1 preview message"] = q1("SELECT count(*) FROM (SELECT ZLASTSESSION FROM ZWAMESSAGE WHERE ZLASTSESSION IS NOT NULL GROUP BY 1 HAVING count(*)>1)")
        c["Z_MAX behind real rows"] = sum(q1(f"SELECT count(*) FROM {t} WHERE Z_PK > (SELECT Z_MAX FROM Z_PRIMARYKEY WHERE Z_ENT={self.ent[n]})")
                                          for n, t in (("WAMessage", "ZWAMESSAGE"), ("WAMediaItem", "ZWAMEDIAITEM"), ("WAGroupMember", "ZWAGROUPMEMBER")))
        before_n, before_pk, before_date, _ = self.fingerprint_before
        after = self.db.execute("SELECT count(*), total(Z_PK), total(ZMESSAGEDATE) FROM ZWAMESSAGE WHERE Z_PK <= ?",
                                (self.orig_max_pk,)).fetchone()
        c["original messages changed or missing"] = 0 if tuple(after) == (before_n, before_pk, before_date) else 1
        c["message count != original + added"] = q1("SELECT count(*) FROM ZWAMESSAGE") - (before_n + sum(self.r.added.values()))
        bad = [k for k, v in c.items() if v]
        if bad:
            self.db.rollback()
            raise RuntimeError(f"Integrity checks failed, nothing written: {bad}")
        self.db.commit()
        ic = self.db.execute("PRAGMA integrity_check").fetchone()[0]
        if ic != "ok":
            raise RuntimeError(f"sqlite integrity_check: {ic}")
        c["sqlite integrity_check"] = ic
        self.db.close()
        return self.r


def run(base_db, out_db, lid_db, msgstore, wa_dir):
    a = AndroidStore(msgstore, wa_dir)
    chats = a.chats()
    a.load_messages(chats)
    by_key = {m.key_id: m for c in chats for m in c.messages if m.key_id}
    w = Writer(base_db, out_db, lid_db, a, wa_dir)
    w.fill_media(by_key)
    w.add_messages(chats)
    return w.finish()
