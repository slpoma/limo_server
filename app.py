import os, sqlite3, hashlib, base64, re
from datetime import datetime
from flask import Flask, request, session, jsonify, g
from flask_socketio import SocketIO
from werkzeug.security import generate_password_hash, check_password_hash
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "messenger.db")
SECRET = "messenger2026-secret-key"
AES_KEY = hashlib.sha256((SECRET + "-aes").encode()).digest()

app = Flask(__name__)
app.secret_key = SECRET
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB, check_same_thread=False)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(e=None):
    d = g.pop("db", None)
    if d: d.close()

def init_db():
    c = sqlite3.connect(DB)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        phone TEXT UNIQUE,
        password_hash TEXT NOT NULL,
        first_name TEXT,
        created TEXT
    );
    CREATE TABLE IF NOT EXISTS chats(
        id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT DEFAULT 'private', name TEXT, pinned INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS chat_members(chat_id INTEGER, user_id INTEGER);
    CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, sender_id INTEGER,
        text BLOB, pinned INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0, created TEXT
    );
    CREATE TABLE IF NOT EXISTS reactions(
        message_id INTEGER, user_id INTEGER, emoji TEXT,
        PRIMARY KEY(message_id, user_id, emoji)
    );
    """)
    c.commit(); c.close()

init_db()

def enc(t):
    ci = AES.new(AES_KEY, AES.MODE_CBC)
    ct = ci.encrypt(pad(t.encode(), AES.block_size))
    return base64.b64encode(ci.iv + ct)
def dec(b):
    try:
        raw = base64.b64decode(b); iv, ct = raw[:16], raw[16:]
        return unpad(AES.new(AES_KEY, AES.MODE_CBC, iv).decrypt(ct), AES.block_size).decode()
    except: return ""

def valid_phone(phone):
    # Простая валидация: только цифры, +, длина 10-15
    if not phone: return True  # телефон необязателен
    cleaned = re.sub(r'[^\d+]', '', phone)
    return 7 <= len(cleaned) <= 15

@app.route("/api/login", methods=["POST"])
def api_login():
    d = request.json
    row = db().execute("SELECT * FROM users WHERE username=?", (d["username"],)).fetchone()
    if row and check_password_hash(row["password_hash"], d["password"]):
        session["uid"] = row["id"]
        return jsonify(ok=True, uid=row["id"], name=row["first_name"])
    return jsonify(ok=False, error="Неверный логин/пароль")

@app.route("/api/register", methods=["POST"])
def api_register():
    d = request.json
    phone = d.get("phone", "").strip()
    if not valid_phone(phone):
        return jsonify(ok=False, error="Неверный формат телефона")
    try:
        cur = db().execute("INSERT INTO users(username, phone, password_hash, first_name, created) VALUES(?,?,?,?,?)",
                           (d["username"], phone or None, generate_password_hash(d["password"]),
                            d["first_name"], datetime.now().isoformat()))
        uid = cur.lastrowid
        # Автоматически создаём "Избранное"
        c = db().execute("INSERT INTO chats(type, name) VALUES('saved', 'Избранное')")
        db().execute("INSERT INTO chat_members VALUES(?,?)", (c.lastrowid, uid))
        db().commit()
        # Авто-вход после регистрации
        session["uid"] = uid
        return jsonify(ok=True, uid=uid, name=d["first_name"])
    except sqlite3.IntegrityError:
        return jsonify(ok=False, error="Логин или телефон занят")

@app.route("/api/chats")
def api_chats():
    if "uid" not in session: return jsonify([])
    uid = session["uid"]
    rows = db().execute("SELECT c.id, c.name, c.pinned FROM chats c JOIN chat_members m ON m.chat_id=c.id WHERE m.user_id=? ORDER BY c.pinned DESC, c.id DESC", (uid,)).fetchall()
    return jsonify([{"id": r["id"], "title": r["name"], "pinned": bool(r["pinned"])} for r in rows])

@app.route("/api/messages/<int:cid>")
def api_messages(cid):
    if "uid" not in session: return jsonify([])
    rows = db().execute("SELECT * FROM messages WHERE chat_id=? AND deleted=0 ORDER BY id ASC", (cid,)).fetchall()
    out = []
    for r in rows:
        reacts = db().execute("SELECT emoji, COUNT(*) c, MAX(CASE WHEN user_id=? THEN 1 ELSE 0 END) mine FROM reactions WHERE message_id=? GROUP BY emoji",(session["uid"],r["id"])).fetchall()
        sender = db().execute("SELECT first_name FROM users WHERE id=?", (r["sender_id"],)).fetchone()
        out.append({
            "id": r["id"], "sender_id": r["sender_id"], "sender_name": sender["first_name"] if sender else "?",
            "text": dec(r["text"]), "time": r["created"][11:16], "pinned": r["pinned"],
            "reactions": [{"emoji": x["emoji"], "count": x["c"], "mine": bool(x["mine"])} for x in reacts]
        })
    return jsonify(out)

@app.route("/api/send", methods=["POST"])
def api_send():
    if "uid" not in session: return jsonify(ok=False)
    d = request.json
    db().execute("INSERT INTO messages(chat_id, sender_id, text, created) VALUES(?,?,?,?)",
                 (d["chat_id"], session["uid"], enc(d["text"]), datetime.now().isoformat()))
    db().commit()
    socketio.emit("new_message", {"chat_id": d["chat_id"]})
    return jsonify(ok=True)

@app.route("/api/delete_msg", methods=["POST"])
def api_delete_msg():
    if "uid" not in session: return jsonify(ok=False)
    d = request.json
    db().execute("UPDATE messages SET deleted=1 WHERE id=? AND sender_id=?", (d["message_id"], session["uid"]))
    db().commit()
    socketio.emit("new_message", {"chat_id": d["chat_id"]})
    return jsonify(ok=True)

@app.route("/api/pin_msg", methods=["POST"])
def api_pin_msg():
    if "uid" not in session: return jsonify(ok=False)
    d = request.json
    db().execute("UPDATE messages SET pinned=1 WHERE id=?", (d["message_id"],))
    db().commit()
    socketio.emit("new_message", {"chat_id": d["chat_id"]})
    return jsonify(ok=True)

@app.route("/api/reaction", methods=["POST"])
def api_reaction():
    if "uid" not in session: return jsonify(ok=False)
    d = request.json
    ex = db().execute("SELECT 1 FROM reactions WHERE message_id=? AND user_id=? AND emoji=?", (d["message_id"], session["uid"], d["emoji"])).fetchone()
    if ex:
        db().execute("DELETE FROM reactions WHERE message_id=? AND user_id=? AND emoji=?", (d["message_id"], session["uid"], d["emoji"]))
    else:
        db().execute("INSERT INTO reactions VALUES(?,?,?)", (d["message_id"], session["uid"], d["emoji"]))
    db().commit()
    socketio.emit("new_message", {"chat_id": d["chat_id"]})
    return jsonify(ok=True)

@app.route("/api/find_user")
def api_find_user():
    if "uid" not in session: return jsonify(error="auth")
    u = request.args.get("u", "").strip()
    row = db().execute("SELECT id, username, first_name FROM users WHERE username=?", (u,)).fetchone()
    if not row: return jsonify(error="Не найден")
    if row["id"] == session["uid"]: return jsonify(error="Это ты")
    return jsonify(user={"id": row["id"], "username": row["username"], "first_name": row["first_name"]})

@app.route("/api/start_chat", methods=["POST"])
def api_start_chat():
    if "uid" not in session: return jsonify(error="auth")
    d = request.json
    other = d["user_id"]
    me = session["uid"]
    existing = db().execute("""SELECT c.id FROM chats c
        JOIN chat_members a ON a.chat_id=c.id AND a.user_id=?
        JOIN chat_members b ON b.chat_id=c.id AND b.user_id=?
        WHERE c.type='private' LIMIT 1""", (me, other)).fetchone()
    if existing: return jsonify(chat_id=existing["id"])
    c = db().execute("INSERT INTO chats(type, name) VALUES('private', 'Диалог')")
    cid = c.lastrowid
    db().execute("INSERT INTO chat_members VALUES(?,?)", (cid, me))
    db().execute("INSERT INTO chat_members VALUES(?,?)", (cid, other))
    db().commit()
    return jsonify(chat_id=cid)

@app.route("/api/create_group", methods=["POST"])
def api_create_group():
    if "uid" not in session: return jsonify(ok=False)
    d = request.json
    c = db().execute("INSERT INTO chats(type, name) VALUES('group', ?)", (d["name"],))
    cid = c.lastrowid
    db().execute("INSERT INTO chat_members VALUES(?,?)", (cid, session["uid"]))
    db().commit()
    return jsonify(ok=True, chat_id=cid)

if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5000, allow_unsafe_werkzeug=True, debug=False)
