"""Read a decrypted Android WhatsApp msgstore.db into a neutral, platform-free model.

Read-only: the source database is opened with mode=ro and never modified.
"""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

# Android message_type values -> neutral kind
KIND = {
    0: "text", 1: "image", 2: "audio", 3: "video", 4: "vcard", 5: "location",
    7: "system", 9: "document", 13: "gif", 15: "deleted", 16: "live_location",
    20: "sticker", 42: "view_once_image", 43: "view_once_video", 90: "call",
    99: "album",
}
MEDIA_KINDS = {"image", "audio", "voice", "video", "document", "gif", "sticker",
               "view_once_image", "view_once_video"}


@dataclass
class Media:
    rel_path: Optional[str]          # relative to the WhatsApp folder, e.g. "Media/WhatsApp Images/IMG-...jpg"
    mime: Optional[str]
    size: Optional[int]
    duration: Optional[int]          # seconds
    width: Optional[int]
    height: Optional[int]
    name: Optional[str]              # document file name
    caption: Optional[str]
    exists: bool = False
    file_hash: Optional[str] = None  # base64 sha256 of the plaintext file (same value iOS keeps in ZVCARDNAME)


@dataclass
class Quote:
    key_id: str
    from_me: bool
    sender: Optional[str]            # phone jid of the quoted message's author (groups/1:1 incoming)
    text: Optional[str]


@dataclass
class Message:
    id: int
    chat_id: int
    key_id: str                      # WhatsApp stanza id, shared by both platforms
    from_me: bool
    sender: Optional[str]            # phone/lid jid of the author in group chats (None in 1:1 or from_me)
    timestamp_ms: int
    kind: str
    text: Optional[str] = None
    media: Optional[Media] = None
    quote: Optional[Quote] = None
    reactions: list = field(default_factory=list)   # [(sender_jid or None if me, emoji, ts_ms)]
    starred: bool = False
    status: int = 0
    lat: Optional[float] = None
    lon: Optional[float] = None
    place: Optional[str] = None
    vcard: Optional[str] = None
    call: Optional[dict] = None
    system_action: Optional[int] = None


@dataclass
class Chat:
    id: int
    jid: str                         # canonical jid (phone@s.whatsapp.net preferred over lid)
    lid: Optional[str]
    is_group: bool
    subject: Optional[str]
    archived: bool
    created_ms: Optional[int]
    messages: list = field(default_factory=list)


class AndroidStore:
    def __init__(self, msgstore_path: str, whatsapp_dir: Optional[str] = None):
        self.db = sqlite3.connect(f"file:{msgstore_path}?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row
        self.wa_dir = whatsapp_dir
        self._jid = {}
        self._lid_to_phone = {}
        self._load_jids()

    # ---- jids -------------------------------------------------------------
    def _load_jids(self):
        for r in self.db.execute("SELECT _id, user, server, raw_string FROM jid"):
            self._jid[r["_id"]] = r["raw_string"] or (f"{r['user']}@{r['server']}" if r["user"] else None)
        try:
            for r in self.db.execute("SELECT lid_row_id, jid_row_id FROM jid_map"):
                lid, phone = self._jid.get(r["lid_row_id"]), self._jid.get(r["jid_row_id"])
                if lid and phone:
                    self._lid_to_phone[lid] = phone
        except sqlite3.OperationalError:
            pass

    def jid(self, row_id) -> Optional[str]:
        return self._jid.get(row_id) if row_id else None

    def canonical(self, jid: Optional[str]) -> Optional[str]:
        """Prefer the phone-number jid when Android knows the lid->phone link."""
        if jid and jid.endswith("@lid"):
            return self._lid_to_phone.get(jid, jid)
        return jid

    # ---- chats ------------------------------------------------------------
    def chats(self) -> list[Chat]:
        out = []
        for r in self.db.execute("SELECT _id, jid_row_id, subject, archived, created_timestamp FROM chat"):
            raw = self.jid(r["jid_row_id"])
            if not raw:
                continue
            server = raw.split("@")[-1]
            if server in ("broadcast", "newsletter", "bot", "status", "call"):
                continue  # status updates, channels, Meta AI, call stubs: not chats on iOS
            canon = self.canonical(raw)
            out.append(Chat(
                id=r["_id"], jid=canon, lid=raw if raw.endswith("@lid") else None,
                is_group=server == "g.us", subject=r["subject"], archived=bool(r["archived"]),
                created_ms=r["created_timestamp"],
            ))
        return out

    # ---- messages ---------------------------------------------------------
    def load_messages(self, chats: list[Chat]) -> None:
        by_id = {c.id: c for c in chats}
        q = """
        SELECT m._id, m.chat_row_id, m.from_me, m.key_id, m.sender_jid_row_id, m.timestamp,
               m.message_type, m.text_data, m.starred, m.status,
               mm.file_path, mm.mime_type, mm.file_size, mm.media_duration, mm.width, mm.height,
               mm.media_name, mm.media_caption, mm.file_hash,
               ms.action_type,
               ml.latitude, ml.longitude, ml.place_name,
               (SELECT vcard FROM message_vcard v WHERE v.message_row_id=m._id LIMIT 1) AS vcard
        FROM message m
        LEFT JOIN message_media mm ON mm.message_row_id = m._id
        LEFT JOIN message_system ms ON ms.message_row_id = m._id
        LEFT JOIN message_location ml ON ml.message_row_id = m._id
        WHERE m.chat_row_id IN (%s)
        ORDER BY m.chat_row_id, m.sort_id, m._id
        """ % ",".join(str(i) for i in by_id) if by_id else None
        if not q:
            return
        msgs = {}
        for r in self.db.execute(q):
            kind = KIND.get(r["message_type"], f"other:{r['message_type']}")
            media = None
            if r["file_path"] or kind in MEDIA_KINDS:
                rel = r["file_path"]
                if rel and "/WhatsApp/" in rel:
                    rel = rel.split("/WhatsApp/", 1)[1]
                if kind == "audio" and rel and "Voice Notes" in rel:
                    kind = "voice"
                exists = bool(self.wa_dir and rel and os.path.isfile(os.path.join(self.wa_dir, rel)))
                media = Media(rel, r["mime_type"], r["file_size"], r["media_duration"], r["width"],
                              r["height"], r["media_name"], r["media_caption"], exists, r["file_hash"])
            m = Message(
                id=r["_id"], chat_id=r["chat_row_id"], key_id=r["key_id"], from_me=bool(r["from_me"]),
                sender=self.canonical(self.jid(r["sender_jid_row_id"])),
                timestamp_ms=r["timestamp"] or 0, kind=kind,
                text=r["text_data"] if kind in ("text",) else (r["media_caption"] or r["text_data"]),
                media=media, starred=bool(r["starred"]), status=r["status"] or 0,
                lat=r["latitude"], lon=r["longitude"], place=r["place_name"], vcard=r["vcard"],
                system_action=r["action_type"],
            )
            by_id[m.chat_id].messages.append(m)
            msgs[m.id] = m
        self._attach_quotes(msgs)
        self._attach_reactions(msgs)
        self._attach_calls(msgs)

    def _attach_quotes(self, msgs):
        for r in self.db.execute("SELECT message_row_id, from_me, sender_jid_row_id, key_id, text_data FROM message_quoted"):
            m = msgs.get(r["message_row_id"])
            if m and r["key_id"]:
                m.quote = Quote(r["key_id"], bool(r["from_me"]), self.canonical(self.jid(r["sender_jid_row_id"])), r["text_data"])

    def _attach_reactions(self, msgs):
        q = """SELECT a.parent_message_row_id pid, a.from_me, a.sender_jid_row_id, a.timestamp, r.reaction
               FROM message_add_on a JOIN message_add_on_reaction r ON r.message_add_on_row_id = a._id"""
        for r in self.db.execute(q):
            m = msgs.get(r["pid"])
            if m and r["reaction"]:
                who = None if r["from_me"] else self.canonical(self.jid(r["sender_jid_row_id"]))
                m.reactions.append((who, r["reaction"], r["timestamp"]))

    def _attach_calls(self, msgs):
        q = """SELECT mcl.message_row_id mid, cl.video_call, cl.duration, cl.call_result
               FROM message_call_log mcl JOIN call_log cl ON cl._id = mcl.call_log_row_id"""
        try:
            for r in self.db.execute(q):
                m = msgs.get(r["mid"])
                if m:
                    m.call = {"video": bool(r["video_call"]), "duration": r["duration"] or 0, "result": r["call_result"]}
        except sqlite3.OperationalError:
            pass


def summarize(store: AndroidStore) -> dict:
    chats = store.chats()
    store.load_messages(chats)
    from collections import Counter
    kinds, media_ok, media_missing = Counter(), 0, 0
    lid_unresolved = sum(1 for c in chats if c.jid.endswith("@lid"))
    for c in chats:
        for m in c.messages:
            kinds[m.kind] += 1
            if m.media and m.media.rel_path:
                media_ok += m.media.exists
                media_missing += not m.media.exists
    return {
        "chats": len(chats), "groups": sum(c.is_group for c in chats),
        "chats_with_messages": sum(1 for c in chats if c.messages),
        "messages": sum(len(c.messages) for c in chats), "kinds": dict(kinds.most_common()),
        "media_found": media_ok, "media_missing": media_missing,
        "quotes": sum(1 for c in chats for m in c.messages if m.quote),
        "reactions": sum(len(m.reactions) for c in chats for m in c.messages),
        "chats_still_lid_only": lid_unresolved,
    }
