from flask import Flask, request
from flask_socketio import SocketIO, emit
from werkzeug.security import generate_password_hash, check_password_hash
import json, math, os, sqlite3, threading, time

app = Flask(__name__)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')

DB_PATH = os.environ.get("ZOMBIX_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "zombix.db"))
db = sqlite3.connect(DB_PATH, check_same_thread=False)
lock = threading.RLock()
db.executescript("""
CREATE TABLE IF NOT EXISTS users(login TEXT PRIMARY KEY, pw TEXT, nick TEXT, nick_key TEXT UNIQUE, save TEXT);
CREATE TABLE IF NOT EXISTS bases(id INTEGER PRIMARY KEY, owner TEXT, captured REAL);
""")

players = {}          # sid -> состояние вошедшего игрока
SHIELD = 120          # секунд захваченную базу нельзя отбить
MAX_SAVE = 500_000
# урон, дальность, пауза между ударами, ударов за паузу
WEAPONS = {"pistol": (8, 900, 0.12, 1), "shotgun": (6, 700, 0.3, 5),
           "rpg": (30, 1100, 0.3, 1), "sniper": (45, 1600, 0.3, 1),
           "acid": (20, 900, 0.3, 1), "mech": (25, 160, 0.3, 1),
           "pet": (5, 500, 0.4, 1)}
STATE_KEYS = ("x", "y", "px", "py", "dir", "anim", "loc", "char", "bike", "rolling", "pet", "safe")


def query(sql, args=()):
    with lock:
        cur = db.execute(sql, args)
        rows = cur.fetchall()
        db.commit()
        return rows


def clean_nick(nick):
    nick = " ".join(str(nick).split())
    return nick if 3 <= len(nick) <= 16 else None


def nick_taken(nick, login):
    return bool(query("SELECT 1 FROM users WHERE nick_key=? AND login<>?", (nick.casefold(), login)))


def bases_info():
    out = [None, None, None]
    for i, owner, nick, at in query("SELECT b.id, b.owner, u.nick, b.captured FROM bases b "
                                    "JOIN users u ON u.login=b.owner"):
        out[i] = {"login": owner, "nick": nick, "shield": max(0, int(at + SHIELD - time.time()))}
    return out


def public(p):
    return {k: p.get(k) for k in STATE_KEYS + ("name",)}


def system(text, to=None):
    socketio.emit("chat", {"name": "Сервер", "text": text, "ts": time.time()}, to=to)


@socketio.on("auth")
def on_auth(data):
    login = str(data.get("login", "")).strip().lower()
    password = str(data.get("password", ""))
    if not (3 <= len(login) <= 20) or not (4 <= len(password) <= 64):
        return {"ok": False, "error": "Логин от 3 символов, пароль от 4"}
    with lock:
        row = query("SELECT pw, nick, save FROM users WHERE login=?", (login,))
        if data.get("register"):
            if row:
                return {"ok": False, "error": "Такой логин уже занят"}
            nick = clean_nick(data.get("nick") or login)
            if not nick or nick_taken(nick, login):
                return {"ok": False, "error": "Ник занят или не 3-16 символов"}
            query("INSERT INTO users VALUES(?,?,?,?,NULL)",
                  (login, generate_password_hash(password), nick, nick.casefold()))
            save = None
        else:
            if not row or not check_password_hash(row[0][0], password):
                time.sleep(1)         # замедляет подбор пароля
                return {"ok": False, "error": "Неверный логин или пароль"}
            nick, save = row[0][1], row[0][2]
    for sid, p in list(players.items()):       # второй вход выбивает первый
        if p["login"] == login and sid != request.sid:
            players.pop(sid, None)
            socketio.emit("kicked", {}, to=sid)
            socketio.emit("player_left", {"sid": sid})
    players[request.sid] = {"login": login, "name": nick, "last_seen": 0, "hits": {}}
    emit("all_players", {s: public(p) for s, p in players.items() if s != request.sid and p["last_seen"]})
    emit("bases", bases_info())
    return {"ok": True, "login": login, "nick": nick, "save": json.loads(save) if save else None}


@socketio.on("save")
def on_save(data):
    p = players.get(request.sid)
    if not p or not isinstance(data, dict):
        return {"ok": False}
    text = json.dumps(data)
    if len(text) > MAX_SAVE:
        return {"ok": False}
    query("UPDATE users SET save=? WHERE login=?", (text, p["login"]))
    return {"ok": True}


@socketio.on("rename")
def on_rename(data):
    p = players.get(request.sid)
    if not p:
        return
    nick = clean_nick(data.get("nick", ""))
    with lock:
        if not nick or nick_taken(nick, p["login"]):
            return system("Ник занят или не 3-16 символов", request.sid)
        query("UPDATE users SET nick=?, nick_key=? WHERE login=?", (nick, nick.casefold(), p["login"]))
    system(f"{p['name']} теперь {nick}")
    p["name"] = nick
    emit("nick", {"nick": nick})
    socketio.emit("bases", bases_info())


@socketio.on("state")
def on_state(data):
    p = players.get(request.sid)
    if not p:
        return
    p.update({k: data.get(k) for k in STATE_KEYS})
    p["last_seen"] = time.time()
    emit("player_update", dict(public(p), sid=request.sid), broadcast=True, include_self=False)


@socketio.on("hit")
def on_hit(data):
    a, t = players.get(request.sid), players.get(data.get("target"))
    weapon = data.get("weapon")
    if not a or not t or a is t or weapon not in WEAPONS:
        return
    dmg, reach, pause, burst = WEAPONS[weapon]
    now = time.time()
    if now - a["last_seen"] > 3 or now - t["last_seen"] > 3:
        return
    if a["loc"] != t["loc"] or a["loc"] in ("arena", "private") or a["safe"] or t["safe"]:
        return
    part = "pet" if data.get("part") == "pet" and t.get("pet") else "player"
    tx, ty = (t["px"], t["py"]) if part == "pet" else (t["x"], t["y"])
    ax, ay = (a["px"], a["py"]) if weapon == "pet" else (a["x"], a["y"])
    if math.hypot(ax - tx, ay - ty) > reach:
        return
    start, count = a["hits"].get(weapon, (0, 0))
    if now - start >= pause:
        start, count = now, 0
    if count >= burst:
        return
    a["hits"][weapon] = (start, count + 1)
    mult = 2 if data.get("mult", 1) >= 2 else 1
    socketio.emit("damaged", {"amount": dmg * mult, "part": part, "from": a["name"]},
                  to=data["target"])


@socketio.on("died")
def on_died(data):
    p = players.get(request.sid)
    if p:
        system(f"{str(data.get('by', '?'))[:16]} убил игрока {p['name']}")


@socketio.on("capture")
def on_capture(data):
    p, i = players.get(request.sid), data.get("base")
    if not p or i not in (0, 1, 2) or p.get("loc") != "bases":
        return
    with lock:
        old = bases_info()[i]
        if old and old["login"] == p["login"]:
            return
        if old and old["shield"]:
            return system(f"База под защитой ещё {old['shield']} с", request.sid)
        query("REPLACE INTO bases VALUES(?,?,?)", (i, p["login"], time.time()))
    socketio.emit("bases", bases_info())
    system(f"{p['name']} захватил базу {i + 1}" + (f" у игрока {old['nick']}" if old else ""))


@socketio.on("chat")
def on_chat(data):
    p = players.get(request.sid)
    msg = str(data.get("text", ""))[:200]
    if p and msg.strip():
        emit("chat", {"sid": request.sid, "name": p["name"], "text": msg, "ts": time.time()}, broadcast=True)


@socketio.on("disconnect")
def on_disconnect():
    if players.pop(request.sid, None):
        emit("player_left", {"sid": request.sid}, broadcast=True)


@app.route("/")
def index():
    return "Zombix Server. Players online: " + str(len(players))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    print("Server starting on port", port)
    socketio.run(app, host="0.0.0.0", port=port, allow_unsafe_werkzeug=True)
