import os, time, json, math, sqlite3, hashlib, hmac, threading
from flask import Flask, request
from flask_socketio import SocketIO, emit

app = Flask(__name__)
sio = SocketIO(app, cors_allowed_origins="*", async_mode="threading", max_http_buffer_size=2_000_000)
db = sqlite3.connect(os.environ.get("DB", "zombix.db"), check_same_thread=False)
lock = threading.RLock()
db.execute("CREATE TABLE IF NOT EXISTS users(login TEXT PRIMARY KEY, salt BLOB, pw BLOB, nick TEXT, save TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS bases(id INTEGER PRIMARY KEY, owner TEXT)")
db.commit()
players = {}   # sid -> состояние
DMG = {"pistol": 10, "shotgun": 8, "rpg": 35, "acid": 15, "mech": 25, "dog": 7}
BASES = [(2000, 500), (2000, 2000), (500, 2000)]

def q(sql, *a):
    with lock:
        r = db.execute(sql, a).fetchall(); db.commit(); return r

def is_safe(p):
    if p["loc"] == "home": return True
    return p["loc"] == "bases" and 500 <= p["x"] <= 1500 and 500 <= p["y"] <= 1500

def inside(p, i):
    bx, by = BASES[i]
    return p["loc"] == "bases" and bx <= p["x"] <= bx + 1000 and by <= p["y"] <= by + 1000

def bases_info():
    own = dict(q("SELECT b.id, u.login FROM bases b JOIN users u ON u.login=b.owner"))
    nick = dict(q("SELECT login, nick FROM users"))
    return {str(i): {"login": l, "nick": nick[l]} for i, l in own.items()}

def set_owner(i, p):
    q("REPLACE INTO bases VALUES(?,?)", i, p["login"])
    sio.emit("bases", bases_info())
    sio.emit("chat", {"name": "Сервер", "text": f"{p['name']} захватил базу {i+1}"})

@sio.on("auth")
def auth(d):
    login = str(d.get("login", "")).strip().lower()[:20]
    pw = str(d.get("password", ""))[:64]
    if len(login) < 3 or len(pw) < 4:
        return {"error": "Логин от 3, пароль от 4 символов"}
    row = q("SELECT salt, pw, nick, save FROM users WHERE login=?", login)
    if d.get("register"):
        if row: return {"error": "Логин занят"}
        salt = os.urandom(16)
        h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 100_000)
        q("INSERT INTO users VALUES(?,?,?,?,NULL)", login, salt, h, login)
        row = [(salt, h, login, None)]
    if not row or not hmac.compare_digest(row[0][1], hashlib.pbkdf2_hmac("sha256", pw.encode(), row[0][0], 100_000)):
        return {"error": "Неверный логин или пароль"}
    for sid, p in list(players.items()):
        if p["login"] == login and sid != request.sid:  # вход с другого устройства
            players.pop(sid, None); sio.server.disconnect(sid)
    players[request.sid] = {"login": login, "name": row[0][2], "x": 0, "y": 0, "loc": "home", "cap": {}, "hits": {}}
    emit("bases", bases_info())
    return {"nick": row[0][2], "login": login, "save": json.loads(row[0][3]) if row[0][3] else None}

@sio.on("save")
def save(d):
    p = players.get(request.sid)
    if p and isinstance(d, dict):
        q("UPDATE users SET save=? WHERE login=?", json.dumps(d), p["login"])
        return True
    return False

@sio.on("nick")
def nick(n):
    p = players.get(request.sid)
    n = str(n).strip()[:16]
    if not p or len(n) < 3: return {"error": "Ник от 3 символов"}
    if q("SELECT 1 FROM users WHERE lower(nick)=lower(?) AND login<>?", n, p["login"]):
        return {"error": "Ник занят"}
    q("UPDATE users SET nick=? WHERE login=?", n, p["login"])
    p["name"] = n
    sio.emit("bases", bases_info())
    return {"nick": n}

@sio.on("state")
def state(d):
    p = players.get(request.sid)
    if not p: return
    for k in ("x", "y", "dir", "anim", "loc", "char", "bike", "rolling", "pet"):
        p[k] = d.get(k)
    emit("player_update", {**{k: v for k, v in p.items() if k not in ("cap", "hits", "login")},
                           "sid": request.sid}, broadcast=True, include_self=False)
    # захват чужой базы: 10 секунд внутри без владельца
    own, now = bases_info(), time.time()
    for i in range(3):
        o = own.get(str(i))
        if (o and o["login"] != p["login"] and inside(p, i)
                and not any(e["login"] == o["login"] and inside(e, i) for e in players.values())):
            if now - p["cap"].setdefault(i, now) >= 10:
                p["cap"].pop(i); set_owner(i, p)
        else:
            p["cap"].pop(i, None)

@sio.on("claim")
def claim(i):
    p = players.get(request.sid)
    if p and i in (0, 1, 2) and inside(p, i) and str(i) not in bases_info():
        set_owner(i, p)

@sio.on("hit")
def hit(d):
    a, t = players.get(request.sid), players.get(d.get("target"))
    w = d.get("weapon")
    if not a or not t or a is t or w not in DMG: return
    if a["loc"] != t["loc"] or is_safe(a) or is_safe(t): return
    reach = {"mech": 160, "dog": 350}.get(w, 900)
    now = time.time()
    if math.hypot(a["x"] - t["x"], a["y"] - t["y"]) > reach or now - a["hits"].get(w, 0) < 0.1: return
    a["hits"][w] = now
    sio.emit("damaged", {"dmg": DMG[w], "by": a["name"]}, to=d["target"])

@sio.on("chat")
def chat(d):
    p = players.get(request.sid)
    text = str(d.get("text", ""))[:200].strip()
    if p and text:
        sio.emit("chat", {"sid": request.sid, "name": p["name"], "text": text})

@sio.on("disconnect")
def bye():
    players.pop(request.sid, None)
    sio.emit("player_left", {"sid": request.sid})

@app.route("/")
def index():
    return f"Zombix Server. Players online: {len(players)}"

if __name__ == "__main__":
    sio.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 10000)), allow_unsafe_werkzeug=True)
