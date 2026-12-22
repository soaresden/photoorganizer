"""Who sent which photo: reads a local WhatsApp backup (crypt15), never writes to it.

Expected folder (made by Denis's Sauvegarder-WhatsApp.bat / Lire-WhatsApp.bat):

    <root>/Media/WhatsApp Images|Video|Documents/...
    <root>/Sauvegardes/YYYY-MM-DD_HHMM/Databases/msgstore.db.crypt15
                                             /msgstore-increment-N.db.crypt15

Kept by the same scripts in the user's profile, because <root> is synced to the cloud:

    ~/.whatsapp-lecteur/cle.protegee   key, encrypted by the Windows session (DPAPI)
    ~/.whatsapp-lecteur/contacts.txt   address book (optional)
    ~/.whatsapp-lecteur/pseudos.json   {phone: name people gave themselves} (optional), read
                                       from the phone's screen: the backup doesn't have it
    ~/.whatsapp-lecteur/avatars/       <last 9 digits>.png, read the same way (optional)

File names (IMG-20260311-WA0011.jpg) don't tell the sender: only the database does.
It is decrypted in memory; neither the key nor any message is stored or logged.
"""
import collections
import ctypes
import glob
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import zipfile
import zlib

from . import core

PRIVATE = os.path.join(os.path.expanduser('~'), '.whatsapp-lecteur')
KEY_FILE = os.path.join(PRIVATE, 'cle.protegee')
CONTACTS = os.path.join(PRIVATE, 'contacts.txt')
PSEUDOS = os.path.join(PRIVATE, 'pseudos.json')
AVATARS = os.path.join(PRIVATE, 'avatars')
MEDIA_DIRS = ('WhatsApp Images', 'WhatsApp Video', 'WhatsApp Documents')
BACKUP_RE = re.compile(r'^\d{4}-\d\d-\d\d_\d{4}$')


class WhatsAppError(Exception):
    """Message meant for the user"""


# ==================== KEY AND DECRYPTION ====================

class _Blob(ctypes.Structure):
    _fields_ = [('n', ctypes.c_uint32), ('p', ctypes.POINTER(ctypes.c_char))]


def _unprotect(data):
    buf = ctypes.create_string_buffer(data, len(data))
    src = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    dst = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 1,
                                                    ctypes.byref(dst)):
        raise OSError('DPAPI')
    try:
        return ctypes.string_at(dst.p, dst.n)
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = [ctypes.c_void_p]
        free(dst.p)


def _decrypt(path, root_key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    with open(path, 'rb') as f:
        b = f.read()
    o = 2 if b[1] == 1 else 1
    header = b[o:o + b[0]]
    i = header.index(b'\x0a\x10') + 2

    def h(k, m):
        return hmac.new(k, m, hashlib.sha256).digest()
    key = h(h(b'\0' * 32, root_key), b'backup encryption\x01')
    d = AESGCM(key).decrypt(header[i:i + 16], b[o + b[0]:-16], None)
    try:
        return zlib.decompressobj().decompress(d)
    except zlib.error:
        return d


# ==================== PROTOBUF (daily increments) ====================

def _varint(b, i):
    v = s = 0
    while True:
        x = b[i]
        i += 1
        v |= (x & 127) << s
        s += 7
        if x < 128:
            return v, i


def _pb(b):
    d, i = collections.defaultdict(list), 0
    while i < len(b):
        t, i = _varint(b, i)
        w = t & 7
        if w == 0:
            v, i = _varint(b, i)
        elif w in (1, 5):
            n = 8 if w == 1 else 4
            v = b[i:i + n]
            i += n
        elif w == 2:
            n, i = _varint(b, i)
            v = b[i:i + n]
            i += n
        else:
            raise ValueError('protobuf')
        d[t >> 3].append(v)
    return d


def _one(d, k, default=b''):
    return d[k][-1] if k in d else default


def _txt(d, k):
    v = _one(d, k)
    return v.decode('utf-8', 'replace') if isinstance(v, bytes) else ''


def _media_hash(b, depth=0):
    """sha256 of the photo/video carried by a protobuf message, or None"""
    d = _pb(b)
    for k in (40, 53, 58):                      # envelopes: ephemeral, captioned document, edited
        if k in d and depth < 4:
            return _media_hash(_one(_pb(_one(d, k)), 1), depth + 1)
    if 3 in d:
        return _one(_pb(_one(d, 3)), 4)
    if 9 in d:
        e = _pb(_one(d, 9))
        return None if _one(e, 8, 0) else _one(e, 3)        # field 8: it's a GIF
    if 7 in d:
        e = _pb(_one(d, 7))
        return _one(e, 4) if _txt(e, 2).split('/')[0] in ('image', 'video') else None
    return None


# ==================== FILES ====================

def list_media(root):
    """{path relative to root, lowercase with /: (path, size, mtime)} for photos and videos.
    One scandir per folder: testing thousands of files one by one crawls on pCloud."""
    out = {}

    def walk(folder):
        try:
            with os.scandir(folder) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        if e.name != 'Sent':
                            walk(e.path)
                    elif os.path.splitext(e.name)[1].lower() in core.MEDIA_EXTS:
                        st = e.stat()
                        rel = os.path.relpath(e.path, root).replace('\\', '/').lower()
                        out[rel] = (e.path, st.st_size, st.st_mtime)
        except OSError:
            pass
    for name in MEDIA_DIRS:
        walk(os.path.join(root, 'Media', name))
    return out


def latest_backup(root):
    dirs = sorted(d for d in glob.glob(os.path.join(glob.escape(root), 'Sauvegardes', '*'))
                  if BACKUP_RE.match(os.path.basename(d))
                  and os.path.isfile(os.path.join(d, 'Databases', 'msgstore.db.crypt15')))
    return dirs[-1] if dirs else None


def _pretty_phone(tel):
    m = re.match(r'^33(\d)(\d\d)(\d\d)(\d\d)(\d\d)$', tel)
    return '0' + ' '.join(m.groups()) if m else f'+{tel}'


# ==================== ARCHIVE ====================

class Archive:
    """items: received photos and videos whose file is in the backup, oldest first
       {path, size, mtime, ts, chat, sender}; chats: {id: {name, group}}; senders: {id: name}"""

    def __init__(self, root):
        self.root = root
        if not os.path.isdir(root):
            raise WhatsAppError(f"Dossier WhatsApp introuvable : {root}")
        folder = latest_backup(root)
        if not folder:
            raise WhatsAppError("Aucune sauvegarde dans ce dossier : lance Sauvegarder-WhatsApp.bat.")
        self.backup = os.path.basename(folder)
        self.items, self.chats, self.senders = [], {}, {}
        self.unnamed = set()             # senders known only by their number
        self.via_pseudo = {}             # senders named by their pseudo -> their number
        self.missing = 0                 # received, but the file is no longer in Media
        self.warnings = []

        key = self._key()
        base = os.path.join(folder, 'Databases', 'msgstore.db.crypt15')
        db = self._open(base, key)
        try:
            q = lambda s: db.execute(s).fetchall()
            self.files = list_media(root)
            self._names(q)
            self._messages(q)
        except sqlite3.Error as e:
            raise WhatsAppError(f"Base WhatsApp illisible, son format a peut-être changé ({e}).")
        finally:
            db.close()
        self._increments(folder, base, key)
        self.items.sort(key=lambda x: (x['ts'], x['path']))
        used = {x['chat'] for x in self.items}
        self.chats = {k: v for k, v in self.chats.items() if k in used}

    def _key(self):
        help_ = "ouvre Lire-WhatsApp.bat une fois et réponds « o » pour mémoriser la clé."
        if not os.path.isfile(KEY_FILE):
            raise WhatsAppError(f"Clé de la sauvegarde absente : {help_}")
        try:
            with open(KEY_FILE, 'rb') as f:
                return _unprotect(f.read())
        except OSError:
            raise WhatsAppError(f"Clé illisible avec cette session Windows : {help_}")

    @staticmethod
    def _open(path, key):
        try:
            from cryptography.exceptions import InvalidTag
        except ImportError:
            raise WhatsAppError("Il manque le module Python « cryptography » : relance TriPhoto.bat.")
        try:
            d = _decrypt(path, key)
        except InvalidTag:
            raise WhatsAppError("La clé mémorisée n'ouvre plus cette sauvegarde : relance Lire-WhatsApp.bat.")
        except OSError as e:
            raise WhatsAppError(f"Sauvegarde illisible : {e}")
        db = sqlite3.connect(':memory:', check_same_thread=False)
        if not hasattr(db, 'deserialize'):
            raise WhatsAppError("Python 3.11 ou plus récent est nécessaire pour WhatsApp.")
        # bytes 18-19 = WAL mode, which an in-memory database can't have
        db.deserialize(d[:18] + b'\x01\x01' + d[20:])
        return db

    # ---------- names

    def _names(self, q):
        self.jid = {r[0]: (str(r[1]), r[2] or '') for r in q('select _id,user,server from jid')}
        pairs = [(self.jid[a][0], self.jid[b][0]) for a, b in
                 q('select lid_row_id,jid_row_id from jid_map') if a in self.jid and b in self.jid]
        self.phone = dict(pairs)                 # hidden id (lid) -> phone number
        self.lid = {b: a for a, b in pairs}
        # WhatsApp often stores a masked number (+33······07) there instead of a name
        self.nick = {self.jid[a][0]: n for a, n in
                     q('select lid_row_id,display_name from lid_display_name')
                     if n and not n.startswith('+') and a in self.jid}
        self.book = {}
        if os.path.isfile(CONTACTS):
            with open(CONTACTS, encoding='utf-8-sig', errors='replace') as f:
                for line in f:
                    m = re.match(r'Row: \d+ display_name=(.*), data1=(.*)$', line.strip())
                    n = re.sub(r'\D', '', m[2]) if m else ''
                    if len(n) >= 9 and m[1] != 'NULL':
                        self.book.setdefault(n[-9:], m[1])

        self.pseudos = {}
        try:
            with open(PSEUDOS, encoding='utf-8-sig') as f:
                self.pseudos = {str(k): str(v) for k, v in json.load(f).items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            self.warnings.append(f"Pseudos illisibles, ignorés ({type(e).__name__})")

    def _person(self, user, server=''):
        """(stable id, name): the same person seen by number or by hidden id is one sender"""
        tel = self.phone.get(user) or ('' if server.startswith('lid') else user)
        sid = tel or user
        if sid not in self.senders:
            name = self.book.get(tel[-9:]) if len(tel) >= 9 else None
            if not name and folder_name(self.pseudos.get(tel)):
                name = self.pseudos[tel]
                self.via_pseudo[sid] = _pretty_phone(tel)
            name = name or self.nick.get(user) or self.nick.get(self.lid.get(tel))
            self.senders[sid] = name or (_pretty_phone(tel) if tel.isdigit() else f"Inconnu {user[-4:]}")
            if not name:
                self.unnamed.add(sid)
        return sid, self.senders[sid]

    def _person_jid(self, s):
        u, _, server = s.partition('@')
        return self._person(re.split(r'[:.]', u)[0], server)

    # ---------- messages

    def _add(self, file, ts, chat, sender):
        path, size, mtime = file
        self.items.append({'path': path, 'size': size, 'mtime': mtime, 'ts': ts / 1000,
                           'chat': chat, 'sender': sender})
        self.seen.add(path)

    def _messages(self, q):
        self.by_user = {}                        # jid user -> chat id
        for i, j, subject in q('select _id,jid_row_id,subject from chat'):
            if j not in self.jid:
                continue
            user, server = self.jid[j]
            if server not in ('g.us', 's.whatsapp.net', 'lid'):
                continue                         # statuses, channels
            group = server == 'g.us'
            self.chats[i] = {'name': subject or ('Groupe sans nom' if group else self._person(user, server)[1]),
                             'group': group, 'user': user, 'server': server}
            self.by_user[user] = i
        self.seen, self.known = set(), set()
        self.known = {(c, k) for c, k in q('select chat_row_id,key_id from message')}
        # 1 photo, 3 video, 9 document (people send full-size photos that way).
        # Oldest first: a photo forwarded in several chats belongs to its first sender.
        for c, me, sj, ts, path, mime in q(
                'select m.chat_row_id,m.from_me,m.sender_jid_row_id,m.timestamp,x.file_path,x.mime_type '
                'from message m join message_media x on x.message_row_id=m._id '
                'where m.message_type in (1,3,9) order by m.timestamp,m.sort_id'):
            chat = self.chats.get(c)
            if me or not chat or (mime or '').split('/')[0] not in ('image', 'video'):
                continue
            file = self.files.get((path or '').replace('\\', '/').lower())
            if not file:
                self.missing += 1
                continue
            if file[0] in self.seen:
                continue
            who = self.jid.get(sj) if chat['group'] else (chat['user'], chat['server'])
            self._add(file, ts, c, self._person(*who)[0] if who else '?')
        self.senders.setdefault('?', 'Inconnu')
        self.unnamed.add('?')

    def _increments(self, folder, base, key):
        """Messages newer than the full backup. They carry a hash, not a file name."""
        since = os.path.getmtime(base)
        waiting = []
        incs = []
        for f in glob.glob(os.path.join(glob.escape(folder), 'Databases', 'msgstore-increment-*.crypt15')):
            m = re.search(r'increment-(\d+)\.db\.crypt15$', f)
            if m and os.path.getmtime(f) > since:
                incs.append((int(m[1]), f))
        for _, f in sorted(incs):
            try:
                waiting += self._read_increment(_decrypt(f, key))
            except Exception as e:
                self.warnings.append(f"Complément ignoré : {os.path.basename(f)} ({type(e).__name__})")
        if not waiting:
            return
        wanted = {w[0] for w in waiting}
        found = {}
        for file in self.files.values():
            if file[2] < since - 2 * 86400 or file[0] in self.seen:
                continue
            try:
                with open(file[0], 'rb') as fd:
                    digest = hashlib.file_digest(fd, 'sha256').digest()
            except OSError:
                continue
            if digest in wanted:
                found.setdefault(digest, file)
        for digest, ts, chat, sender in sorted(waiting, key=lambda w: w[1]):
            file = found.get(digest)
            if not file:
                self.missing += 1
            elif file[0] not in self.seen:
                self._add(file, ts, chat, sender)

    def _read_increment(self, data):
        out = []
        b, i = zipfile.ZipFile(io.BytesIO(data)).read('messages.bin'), 0
        while i < len(b):
            n, i = _varint(b, i)
            sync = _pb(b[i:i + n])
            i += n
            for conv in sync[2]:
                conv = _pb(conv)
                jid = _txt(conv, 1)
                user, _, server = jid.partition('@')
                if server not in ('g.us', 's.whatsapp.net', 'lid'):
                    continue
                group = server == 'g.us'
                chat = next((self.by_user[u] for u in (user, self.lid.get(user), self.phone.get(user))
                             if u in self.by_user), None)
                if chat is None:
                    chat = f"n{len(self.chats)}"
                    self.chats[chat] = {'name': _txt(conv, 13) or (
                        'Nouveau groupe' if group else self._person_jid(jid)[1]),
                        'group': group, 'user': user, 'server': server}
                    self.by_user[user] = chat
                for hm in conv[2]:
                    w = _pb(_one(_pb(hm), 1))
                    k = _pb(_one(w, 1))
                    ident, ts = (chat, _txt(k, 3)), _one(w, 3, 0) * 1000
                    if not ident[1] or not ts or ident in self.known or 2 not in w:
                        continue
                    self.known.add(ident)
                    if _one(k, 2, 0) or _one(w, 24, 0) == 1:       # mine, or deleted
                        continue
                    digest = _media_hash(_one(w, 2))
                    if digest:
                        who = _txt(w, 5) or _txt(k, 4) if group else jid
                        out.append((digest, ts, chat, self._person_jid(who)[0] if who else '?'))
        return out


def avatar_file(sender):
    """Profile picture of a sender (a phone number), or None"""
    if not re.match(r'^\d{9,}$', sender or ''):
        return None
    path = os.path.join(AVATARS, sender[-9:] + '.png')
    return path if os.path.isfile(path) else None


# ==================== FOLDER NAMES ====================

def folder_name(name):
    """A sender's name as a safe Windows folder name ('' when nothing usable is left)"""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', ' ', name or '')
    s = re.sub(r'\s+', ' ', s).strip(' .')[:80].rstrip(' .')
    # '!' marks TriPhoto's own folders; CON, NUL... are refused by Windows
    s = s.lstrip('!').strip()
    return '' if re.match(r'^(con|prn|aux|nul|com\d|lpt\d)(\.|$)', s, re.IGNORECASE) else s
