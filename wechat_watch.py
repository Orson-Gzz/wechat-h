#!/usr/bin/env python3
"""监视本机微信数据库，把启动之后的新消息打到标准输出。

每行一条 JSON：{"to","sender","content"}。to 是微信搜索用的聊天名
（私聊是对方，群聊是群名），sender 是发消息的人。只读，不回写微信。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Dict, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "wechat-exporter-mac"))

from core import constants, db_decryptor, db_reader, locator, message_parser
from core.key_extractor import load_cached_keys
from core.models import Contact, Layout, Message

INTERVAL = 2
ROOT = os.path.dirname(os.path.abspath(__file__))
LOCK = os.path.join(os.path.expanduser(constants.APP_DIR), "watch.lock")
SKIP_CHATS = {
    "weixin", "filehelper", "fmessage", "newsapp", "floatbottle",
    "qmessage", "qqmail", "tmessage", "medianote", "weibo",
    "feedsapp", "notification_messages", "brandsessionholder",
    "masssend", "exmail_tool",
}
SKIP_KINDS = {"system", "recall"}
USER_COLS = ("username", "user_name", "usrname", "m_nsusrname")
TIME_COLS = ("sort_timestamp", "last_timestamp", "last_msg_time", "create_time", "update_time")


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def one_line(value: str) -> str:
    return " ".join((value or "").replace("\0", "").split())


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def signature(path: str) -> tuple:
    parts = []
    for suffix in ("", "-wal"):
        target = path + suffix if suffix else path
        try:
            st = os.stat(target)
        except OSError:
            parts.append(None)
        else:
            parts.append((st.st_mtime_ns, st.st_size))
    return tuple(parts)


def clone(src: str, dst: str) -> None:
    if os.path.exists(dst):
        os.remove(dst)
    if subprocess.run(["/bin/cp", "-c", src, dst], capture_output=True).returncode != 0:
        shutil.copyfile(src, dst)


def snapshot_db(src: str, directory: str) -> str:
    dst = os.path.join(directory, os.path.basename(src))
    clone(src, dst)
    wal = src + "-wal"
    if os.path.exists(wal):
        clone(wal, dst + "-wal")
    return dst


def key_for(path: str, keys: dict) -> str:
    salt = db_decryptor.read_salt(path).hex()
    key = db_decryptor.resolve_key(path, salt, keys)
    if not key:
        raise db_decryptor.DecryptError("未找到密钥: " + os.path.basename(path))
    return key


class OpenDB:
    """打开数据库的只读快照。副本带上 WAL，才能看见还没 checkpoint 的新消息。"""

    def __init__(self, src: str, keys: dict, version: str):
        self.src = src
        self.keys = keys
        self.version = version
        self.tmp = ""
        self.conn = None

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix="wxwatch-")
        dst = snapshot_db(self.src, self.tmp)
        dbapi2 = db_decryptor._import_sqlcipher()
        self.conn = dbapi2.connect(dst)
        cur = self.conn.cursor()
        cur.execute('PRAGMA key = "%s"' % db_decryptor._key_literal(key_for(dst, self.keys), dst))
        db_decryptor._apply_pragmas(cur, self.version)
        cur.execute("SELECT count(*) FROM sqlite_master")
        cur.fetchone()
        return self.conn

    def __exit__(self, *_args):
        if self.conn is not None:
            self.conn.close()
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)


def chat_tables(conn, version: str) -> Dict[str, str]:
    prefix = constants.SCHEMA[version]["chat_table_prefix"].lower()
    found: Dict[str, str] = {}
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        low = name.lower()
        if not low.startswith(prefix) or low.startswith(("chatext", "chatcrypt")):
            continue
        digest = low[len(prefix):]
        if len(digest) == 32 and all(c in "0123456789abcdef" for c in digest):
            found[digest] = name
    return found


def recent_usernames(conn, floor: int) -> Optional[List[str]]:
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    tables.sort(key=lambda name: (name.lower() != "sessiontable", name.lower()))
    chosen = None
    for name in tables:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(%s)" % q(name))]
        low = {col.lower(): col for col in cols}
        user = next((low[c] for c in USER_COLS if c in low), None)
        stamp = next((low[c] for c in TIME_COLS if c in low), None)
        if user and stamp:
            chosen = (name, user, stamp)
            break
    if not chosen:
        return None
    name, user, stamp = chosen
    rows = conn.execute("SELECT %s, %s FROM %s" % (q(user), q(stamp), q(name))).fetchall()
    names = []
    for username, ts in rows:
        if not username:
            continue
        try:
            ts = int(ts or 0)
        except (TypeError, ValueError):
            continue
        if ts > 10_000_000_000:
            ts //= 1000
        if ts >= floor:
            names.append(username)
    return names


def owner_wxid(conn, account_id: str) -> str:
    candidates = []
    if "_" in account_id:
        candidates.append(account_id.rsplit("_", 1)[0])
    candidates.append(account_id)
    try:
        for cand in candidates:
            if conn.execute("SELECT 1 FROM Name2Id WHERE user_name=? LIMIT 1", (cand,)).fetchone():
                return cand
    except sqlite3.Error:
        pass
    return candidates[0]


def read_since(conn, table: str, layout: Layout, contact: Contact, owner: str, since: int) -> List[Message]:
    spec = constants.SCHEMA[layout.version]["cols"]
    actual = [row[1] for row in conn.execute("PRAGMA table_info(%s)" % q(table))]
    cm = db_reader._col_map(actual, spec)
    time_col = cm.get("create_time")
    if not time_col:
        return []
    try:
        name2id = db_reader._load_name2id(conn) if layout.version == "v4" else {}
    except Exception:
        name2id = {}
    wanted = ["local_id", "create_time", "type", "content", "status", "server_id"]
    if contact.is_group:
        wanted.append("source")
    wanted += ["sender_id", "content_ct"] if layout.version == "v4" else ["des"]
    present = [(key, cm.get(key)) for key in wanted]
    sel = ", ".join(q(col) if col else "NULL" for _, col in present)
    sql = "SELECT %s FROM %s WHERE %s >= ? ORDER BY %s ASC" % (sel, q(table), q(time_col), q(time_col))
    idx = {key: i for i, (key, _) in enumerate(present)}
    out: List[Message] = []
    for row in conn.execute(sql, (since,)):
        def cell(key):
            j = idx.get(key)
            return row[j] if j is not None else None

        try:
            mtype = int(cell("type") or 0)
        except (TypeError, ValueError):
            mtype = 0
        msg = Message(
            local_id=int(cell("local_id") or 0),
            timestamp=int(cell("create_time") or 0),
            msg_type=mtype,
            raw_content=db_reader._maybe_decompress(cell("content"), cell("content_ct")),
            server_id=str(cell("server_id") or ""),
            status=int(cell("status") or 0) if cell("status") is not None else 0,
        )
        if layout.version == "v4":
            sid = cell("sender_id")
            try:
                sid_int = int(sid) if sid not in (None, "") else None
            except (TypeError, ValueError):
                sid_int = None
            sender = name2id.get(sid_int, "") if sid_int is not None else ""
            msg.sender_username = sender or ""
            if contact.is_group:
                msg.is_sender = sender == owner if sender else sid_int in (None, 0)
            elif sender:
                msg.is_sender = sender != contact.username
            else:
                msg.is_sender = sid_int in (None, 0)
        else:
            msg.is_sender = bool(cell("des")) if cell("des") is not None else False
        msg = message_parser.parse(msg, contact.is_group)
        if contact.is_group and owner:
            source = db_reader._maybe_decompress(cell("source"), None)
            match = re.search(r"<atuserlist>(.*?)</atuserlist>", source, re.S)
            if match:
                ids = match.group(1).strip().removeprefix("<![CDATA[").removesuffix("]]>")
                if ids.strip():
                    msg.extra["mentioned_me"] = owner in {uid.strip() for uid in ids.split(",")}
        out.append(msg)
    return out


def incoming(msg: Message, contact: Contact, owner: str, version: str) -> bool:
    """只放行能确认是对方发来的消息，避免把自己发出的回复再回一遍。"""
    if version == "v4":
        if contact.is_group:
            return bool(msg.sender_username) and msg.sender_username != owner
        return msg.sender_username == contact.username
    return not msg.is_sender


def load_contacts(conn, layout: Layout) -> Dict[str, Contact]:
    schema = constants.SCHEMA[layout.version]
    tables = schema["contact_tables"] if layout.is_v4 else [schema["contact_table"]]
    contacts: Dict[str, Contact] = {}
    for table in tables:
        try:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(%s)" % q(table))]
        except sqlite3.Error:
            continue
        cm = db_reader._col_map(cols, schema["contact_cols"])
        if not cm.get("username"):
            continue
        select_cols = [cm[k] for k in ("username", "nickname", "remark", "alias")]
        sel = ", ".join(q(col) if col else "NULL" for col in select_cols)
        try:
            rows = conn.execute("SELECT %s FROM %s" % (sel, q(table))).fetchall()
        except sqlite3.Error:
            continue
        for username, nickname, remark, alias in rows:
            if username and username not in contacts:
                contacts[username] = Contact(
                    username=username, nickname=nickname or "",
                    remark=remark or "", alias=alias or "",
                )
    return contacts


def forwardable(chat: str, msg: Message, contact: Contact, owner: str, version: str) -> bool:
    if not incoming(msg, contact, owner, version):
        return False
    if not chat or chat.lower() in SKIP_CHATS or chat.startswith("gh_"):
        return False
    if msg.kind in SKIP_KINDS or not (msg.display_text or "").strip():
        return False
    return True


class Watcher:
    def __init__(self):
        self.floor = int(time.time())
        self.seen = set()
        self.sigs: Dict[str, tuple] = {}
        self.indexes: Dict[str, Dict[str, str]] = {}
        self.index_sigs: Dict[str, tuple] = {}
        self.owners: Dict[str, str] = {}
        self.contacts: Dict[str, Contact] = {}
        self.contact_sigs: Dict[str, tuple] = {}
        self.keys = load_cached_keys()
        self.layouts = locator.discover_accounts()
        self._session_warned = False

    def name_of(self, username: str) -> str:
        contact = self.contacts.get(username)
        return one_line(contact.display_name) if contact else ""

    def refresh_contacts(self, layout: Layout) -> None:
        src = layout.contact_db
        if not src:
            return
        sig = signature(src)
        if self.contact_sigs.get(src) == sig:
            return
        with OpenDB(src, self.keys, layout.version) as conn:
            self.contacts.update(load_contacts(conn, layout))
        self.contact_sigs[src] = sig

    def ensure_index(self, layout: Layout, db: str) -> Dict[str, str]:
        sig = signature(db)
        if db in self.indexes and self.index_sigs.get(db) == sig:
            return self.indexes[db]
        with OpenDB(db, self.keys, layout.version) as conn:
            found = chat_tables(conn, layout.version)
            if layout.account_id not in self.owners:
                self.owners[layout.account_id] = owner_wxid(conn, layout.account_id)
        self.indexes[db] = found
        self.index_sigs[db] = sig
        return found

    def emit(self, layout: Layout, db: str, table: str, username: str) -> None:
        contact = self.contacts.get(username) or Contact(username=username)
        owner = self.owners.get(layout.account_id, "")
        with OpenDB(db, self.keys, layout.version) as conn:
            if not owner and layout.version == "v4":
                owner = owner_wxid(conn, layout.account_id)
                self.owners[layout.account_id] = owner
            messages = read_since(conn, table, layout, contact, owner, self.floor)
        chat_name = self.name_of(username) or one_line(contact.display_name) or username
        for msg in messages:
            key = "%s|%s|%s|%s" % (os.path.basename(db), table, msg.local_id, msg.server_id)
            if key in self.seen:
                continue
            self.seen.add(key)
            if msg.timestamp < self.floor or not forwardable(username, msg, contact, owner, layout.version):
                continue
            sender = username
            if contact.is_group and msg.sender_username:
                sender = msg.sender_username
            sender_name = self.name_of(sender) or one_line(sender)
            content = (msg.display_text or "").replace("\0", "").strip()
            if len(content) > 4000:
                content = content[:4000]
            if not one_line(chat_name) or not sender_name or not content:
                continue
            self.on_message(username, contact, msg, {
                "to": one_line(chat_name),
                "sender": sender_name,
                "content": content,
            })

    def on_message(self, username, contact, msg, event):
        print(json.dumps(event, ensure_ascii=False), flush=True)

    def scan_user(self, layout: Layout, username: str) -> None:
        digest = hashlib.md5(username.encode("utf-8")).hexdigest()
        for db in layout.message_dbs:
            table = self.ensure_index(layout, db).get(digest)
            if table:
                self.emit(layout, db, table, username)
                return

    def watched(self, layout: Layout) -> List[str]:
        return [p for p in [layout.session_db, *layout.message_dbs] if p]

    def read_recent(self, layout: Layout) -> Optional[List[str]]:
        if not layout.session_db:
            return None
        with OpenDB(layout.session_db, self.keys, layout.version) as conn:
            found = recent_usernames(conn, self.floor)
        if found is None and not self._session_warned:
            self._session_warned = True
            log("会话库里没有用户名和时间列，改为扫描消息库")
        return found

    def scan_all(self, layout: Layout) -> None:
        for db in layout.message_dbs:
            for digest, table in self.ensure_index(layout, db).items():
                username = next((u for u in self.contacts
                                 if hashlib.md5(u.encode("utf-8")).hexdigest() == digest), "")
                if username:
                    self.emit(layout, db, table, username)

    def poll(self) -> None:
        fresh = load_cached_keys()
        if fresh:
            self.keys = fresh
        for layout in self.layouts:
            try:
                self.refresh_contacts(layout)
            except (db_decryptor.DecryptError, sqlite3.Error, OSError) as exc:
                log("联系人库读取失败：%s" % exc)
            watched = self.watched(layout)
            before = {p: signature(p) for p in watched}
            if watched and all(before[p] == self.sigs.get(p) for p in watched):
                continue
            try:
                usernames = self.read_recent(layout)
                if usernames is None:
                    self.scan_all(layout)
                else:
                    for username in usernames:
                        self.scan_user(layout, username)
            except (db_decryptor.DecryptError, sqlite3.Error, OSError) as exc:
                log("消息读取失败：%s" % exc)
                continue
            self.sigs.update(before)

    def run(self) -> None:
        if not self.keys:
            raise SystemExit(
                "没有密钥缓存。请先打开微信，再执行 sudo /usr/bin/python3 %s"
                % os.path.join(ROOT, "wechat-exporter-mac", "extract_keys.py")
            )
        if not locator.container_exists():
            raise SystemExit("找不到微信数据目录。请给运行 pi 的程序完全磁盘访问权限。")
        if not self.layouts:
            raise SystemExit("未找到微信消息数据库。")
        log("微信检测已开始，只转发启动之后的新消息")
        while True:
            try:
                self.poll()
            except Exception as exc:
                log("检测出错：%s" % exc)
            time.sleep(INTERVAL)


def main() -> None:
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    lock = open(LOCK, "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("已有微信检测在运行")
    Watcher().run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
    except (db_decryptor.DecryptError, OSError, sqlite3.Error) as exc:
        sys.exit("检测中止：%s" % exc)
