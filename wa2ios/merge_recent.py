"""Carry messages that arrived on the iPhone AFTER the base snapshot into the output ChatStorage.

Source and target are both iPhone WhatsApp databases (same Core Data model), so rows are copied column-for-column;
only foreign keys are remapped (chat, group sender, media item) and ordering/preview fields are recomputed.
Only well-understood kinds are copied: text (0), image (1), video (2), audio/voice (3), document (8), GIF (11), sticker (15).
"""
from __future__ import annotations

import sqlite3
import urllib.parse
from collections import Counter

KINDS = (0, 1, 2, 3, 8, 11, 15)
SKIP_MSG_COLS = {"Z_PK", "ZCHATSESSION", "ZGROUPMEMBER", "ZLASTSESSION", "ZMEDIAITEM", "ZMESSAGEINFO",
                 "ZPARENTMESSAGE", "ZSORT", "ZDOCID"}
SKIP_MEDIA_COLS = {"Z_PK", "ZMESSAGE"}


def _ro(path):
    con = sqlite3.connect("file:" + urllib.parse.quote(path) + "?immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _lid_maps(*lid_dbs):
    l2p, p2l = {}, {}
    for p in lid_dbs:
        if not p:
            continue
        for ident, phone in _ro(p).execute("SELECT ZIDENTIFIER, ZPHONENUMBER FROM ZWAZACCOUNT WHERE ZIDENTIFIER IS NOT NULL AND ZPHONENUMBER IS NOT NULL"):
            lid = ident if "@" in ident else f"{ident}@lid"
            pn = phone if "@" in phone else f"{phone.lstrip('+')}@s.whatsapp.net"
            l2p[lid], p2l[pn] = pn, lid
    return l2p, p2l


def merge_recent(target_db: str, source_db: str, lid_dbs: list[str], since_apple: float) -> dict:
    src = _ro(source_db)
    dst = sqlite3.connect(target_db)
    dst.row_factory = sqlite3.Row
    l2p, p2l = _lid_maps(*lid_dbs)
    forms = lambda j: {x for x in (j, l2p.get(j), p2l.get(j)) if x}
    ent = {r["Z_NAME"]: r["Z_ENT"] for r in dst.execute("SELECT Z_ENT, Z_NAME FROM Z_PRIMARYKEY")}

    def next_pk(name, table):
        zmax = dst.execute("SELECT Z_MAX FROM Z_PRIMARYKEY WHERE Z_ENT=?", (ent[name],)).fetchone()[0] or 0
        real = dst.execute(f"SELECT coalesce(max(Z_PK),0) FROM {table}").fetchone()[0]
        return max(zmax, real)
    pk = {"WAMessage": next_pk("WAMessage", "ZWAMESSAGE"), "WAMediaItem": next_pk("WAMediaItem", "ZWAMEDIAITEM"),
          "WAGroupMember": next_pk("WAGroupMember", "ZWAGROUPMEMBER")}

    def alloc(n):
        pk[n] += 1
        return pk[n]

    dst_sessions = {r["ZCONTACTJID"]: r["Z_PK"] for r in dst.execute("SELECT Z_PK, ZCONTACTJID FROM ZWACHATSESSION WHERE ZCONTACTJID IS NOT NULL")}
    have_sid = {r[0] for r in dst.execute("SELECT ZSTANZAID FROM ZWAMESSAGE WHERE ZSTANZAID IS NOT NULL")}
    msg_cols = [r[1] for r in src.execute("PRAGMA table_info(ZWAMESSAGE)") if r[1] not in SKIP_MSG_COLS]
    med_cols = [r[1] for r in src.execute("PRAGMA table_info(ZWAMEDIAITEM)") if r[1] not in SKIP_MEDIA_COLS]
    rep = Counter()
    touched = set()
    rows = src.execute(f"""SELECT m.*, s.ZCONTACTJID AS _jid, g.ZMEMBERJID AS _member FROM ZWAMESSAGE m
                           JOIN ZWACHATSESSION s ON s.Z_PK = m.ZCHATSESSION
                           LEFT JOIN ZWAGROUPMEMBER g ON g.Z_PK = m.ZGROUPMEMBER
                           WHERE m.ZMESSAGEDATE > ? ORDER BY m.ZMESSAGEDATE""", (since_apple,)).fetchall()
    for m in rows:
        if m["ZMESSAGETYPE"] not in KINDS:
            rep[f"skipped type {m['ZMESSAGETYPE']}"] += 1
            continue
        if m["ZSTANZAID"] in have_sid:
            rep["already present"] += 1
            continue
        spk = next((dst_sessions[f] for f in forms(m["_jid"]) if f in dst_sessions), None)
        if spk is None:
            rep["chat not in history (skipped)"] += 1
            continue
        gm = None
        if m["_member"]:
            gm_row = None
            for f in forms(m["_member"]):
                gm_row = dst.execute("SELECT Z_PK FROM ZWAGROUPMEMBER WHERE ZCHATSESSION=? AND ZMEMBERJID=?", (spk, f)).fetchone()
                if gm_row:
                    break
            if gm_row:
                gm = gm_row[0]
            else:
                gm = alloc("WAGroupMember")
                dst.execute("INSERT INTO ZWAGROUPMEMBER (Z_PK, Z_ENT, Z_OPT, ZCONTACTABID, ZISACTIVE, ZISADMIN, ZSENDERKEYSENT, ZCHATSESSION, ZMEMBERJID) VALUES (?,?,1,0,1,0,0,?,?)",
                            (gm, ent["WAGroupMember"], spk, m["_member"]))
                rep["group members created"] += 1
        new_pk = alloc("WAMessage")
        cols = ["Z_PK", "ZCHATSESSION", "ZGROUPMEMBER", "ZSORT", "ZDOCID"] + msg_cols
        vals = [new_pk, spk, gm, 0, 0] + [m[c] for c in msg_cols]
        dst.execute(f"INSERT INTO ZWAMESSAGE ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
        if m["ZMEDIAITEM"]:
            mi = src.execute("SELECT * FROM ZWAMEDIAITEM WHERE Z_PK=?", (m["ZMEDIAITEM"],)).fetchone()
            if mi:
                ipk = alloc("WAMediaItem")
                c2 = ["Z_PK", "ZMESSAGE"] + med_cols
                dst.execute(f"INSERT INTO ZWAMEDIAITEM ({','.join(c2)}) VALUES ({','.join('?' * len(c2))})",
                            [ipk, new_pk] + [mi[c] for c in med_cols])
                dst.execute("UPDATE ZWAMESSAGE SET ZMEDIAITEM=? WHERE Z_PK=?", (ipk, new_pk))
        rep[f"copied type {m['ZMESSAGETYPE']}"] += 1
        have_sid.add(m["ZSTANZAID"])
        touched.add(spk)

    # these are the newest messages: append after each chat's current last message
    for spk in touched:
        top = dst.execute("SELECT coalesce(max(ZSORT),0) FROM ZWAMESSAGE WHERE ZCHATSESSION=? AND ZSORT<>0", (spk,)).fetchone()[0]
        new = dst.execute("SELECT Z_PK FROM ZWAMESSAGE WHERE ZCHATSESSION=? AND ZSORT=0 ORDER BY ZMESSAGEDATE, Z_PK", (spk,)).fetchall()
        for i, (p,) in enumerate(new, 1):
            dst.execute("UPDATE ZWAMESSAGE SET ZSORT=? WHERE Z_PK=?", (top + i, p))
        last = new[-1][0]
        lm = dst.execute("SELECT ZTEXT, ZMESSAGEDATE FROM ZWAMESSAGE WHERE Z_PK=?", (last,)).fetchone()
        dst.execute("UPDATE ZWAMESSAGE SET ZLASTSESSION=NULL WHERE ZLASTSESSION=?", (spk,))
        dst.execute("UPDATE ZWAMESSAGE SET ZLASTSESSION=? WHERE Z_PK=?", (spk, last))
        dst.execute("""UPDATE ZWACHATSESSION SET ZLASTMESSAGE=?, ZLASTMESSAGETEXT=?, ZMESSAGECOUNTER=?, Z_OPT=coalesce(Z_OPT,1)+1,
                       ZLASTMESSAGEDATE=CASE WHEN ZLASTMESSAGEDATE > 3124137600 THEN ZLASTMESSAGEDATE ELSE ? END WHERE Z_PK=?""",
                    (last, lm["ZTEXT"], top + len(new) + 1, lm["ZMESSAGEDATE"], spk))
    for n in pk:
        dst.execute("UPDATE Z_PRIMARYKEY SET Z_MAX=? WHERE Z_ENT=?", (pk[n], ent[n]))
    q1 = lambda s: dst.execute(s).fetchone()[0]
    checks = {
        "duplicate ZSORT within a chat": q1("SELECT count(*) FROM (SELECT ZCHATSESSION, ZSORT FROM ZWAMESSAGE GROUP BY 1,2 HAVING count(*)>1)"),
        "chat counter not above highest ZSORT": q1("SELECT count(*) FROM ZWACHATSESSION s WHERE ZMESSAGECOUNTER <= (SELECT max(ZSORT) FROM ZWAMESSAGE m WHERE m.ZCHATSESSION=s.Z_PK)"),
        "chats with >1 preview message": q1("SELECT count(*) FROM (SELECT ZLASTSESSION FROM ZWAMESSAGE WHERE ZLASTSESSION IS NOT NULL GROUP BY 1 HAVING count(*)>1)"),
        "media pointing at missing message": q1("SELECT count(*) FROM ZWAMEDIAITEM i LEFT JOIN ZWAMESSAGE m ON m.Z_PK=i.ZMESSAGE WHERE i.ZMESSAGE IS NOT NULL AND m.Z_PK IS NULL"),
        "group sender from another chat": q1("SELECT count(*) FROM ZWAMESSAGE m JOIN ZWAGROUPMEMBER g ON g.Z_PK=m.ZGROUPMEMBER WHERE g.ZCHATSESSION<>m.ZCHATSESSION"),
    }
    if any(checks.values()):
        dst.rollback()
        raise RuntimeError(f"merge_recent checks failed: {checks}")
    dst.commit()
    ic = dst.execute("PRAGMA integrity_check").fetchone()[0]
    dst.close()
    if ic != "ok":
        raise RuntimeError(ic)
    rep_d = dict(rep)
    rep_d["checks"] = checks
    return rep_d
