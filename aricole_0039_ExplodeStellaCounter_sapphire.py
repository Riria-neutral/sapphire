import os
import random
import secrets
import threading
import time
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI()

_lock = threading.Lock()
_rooms = {}
ROOM_TTL_SEC = 7200  # 2時間無通信の部屋を自動削除
ROOM_IDLE_EMPTY_SEC = 45  # 全員から45秒以上通信が途絶えた無人部屋を自動削除


class CreateRoomReq(BaseModel):
    host_name: str = "Host"
    max_players: int = 2
    game_id: str = ""
    password: str = ""
    message: str = ""
    meta: dict = {}


class JoinRoomReq(BaseModel):
    room_code: str
    player_name: str = "Player"
    password: str = ""


class SendMsgReq(BaseModel):
    token: str
    payload: dict
    target_slot: int | None = None


class StartRoomReq(BaseModel):
    token: str


def _cleanup_expired_rooms():
    now = time.time()
    expired = []
    for k, v in _rooms.items():
        if now - v["last_active"] > ROOM_TTL_SEC:
            expired.append(k)
            continue
        players = v.get("players") or {}
        if not players:
            expired.append(k)
            continue
        if all(now - p.get("last_seen", v["last_active"]) > ROOM_IDLE_EMPTY_SEC for p in players.values()):
            expired.append(k)
    for k in expired:
        _rooms.pop(k, None)


def _gen_room_code():
    for _ in range(200):
        code = f"{random.randint(1000, 9999)}"
        if code not in _rooms:
            return code
    return f"{random.randint(10000, 99999)}"


@app.get("/")
def health():
    with _lock:
        _cleanup_expired_rooms()
        active_rooms = len(_rooms)
    return {"status": "ok", "service": "sapphire-relay", "rooms": active_rooms}


@app.get("/rooms")
def list_rooms(game_id: str = ""):
    with _lock:
        _cleanup_expired_rooms()
        items = []
        for code, room in _rooms.items():
            if game_id and room.get("game_id", "") != game_id:
                continue
            parts = room.get("participants") or {}
            items.append({
                "room_code": code,
                "host_name": room["players"].get(0, {}).get("name", "Host"),
                "current_players": len(room["players"]),
                "max_players": room["max_players"],
                "message": room.get("message", ""),
                "has_password": bool(room.get("password")),
                "started": bool(room.get("started")),
                "meta": room.get("meta") or {},
                "is_full": len(room["players"]) >= room["max_players"],
                "participant_names": [p.get("name", "") for p in parts.values()],
                "disconnected_names": [p.get("name", "") for s, p in parts.items() if s != 0 and not p.get("connected", True)],
                "created_at": room.get("created_at", 0),
            })
        items.sort(key=lambda x: x["created_at"], reverse=True)
        return {"rooms": items}


@app.post("/rooms/create")
def create_room(req: CreateRoomReq):
    with _lock:
        _cleanup_expired_rooms()
        code = _gen_room_code()
        host_token = secrets.token_urlsafe(16)
        max_p = max(2, min(4, int(req.max_players)))
        host_name = (req.host_name or "Host").strip()[:20] or "Host"
        _rooms[code] = {
            "host_token": host_token,
            "max_players": max_p,
            "game_id": str(req.game_id or "").strip()[:40],
            "password": str(req.password or "").strip()[:20],
            "message": str(req.message or "").strip()[:40],
            "meta": dict(req.meta or {}),
            "started": False,
            "created_at": time.time(),
            "players": {0: {"token": host_token, "name": host_name, "last_seen": time.time()}},
            "participants": {0: {"name": host_name, "connected": True}},
            "queues": {0: []},
            "last_active": time.time(),
        }
        return {"room_code": code, "token": host_token, "player_slot": 0}


@app.post("/rooms/join")
def join_room(req: JoinRoomReq):
    code = str(req.room_code or "").strip()
    pname = (req.player_name or "Player").strip()[:20] or "Player"
    with _lock:
        _cleanup_expired_rooms()
        room = _rooms.get(code)
        if not room:
            raise HTTPException(status_code=404, detail="指定された部屋が見つかりません。")
        if room.get("password") and str(req.password or "").strip() != room["password"]:
            raise HTTPException(status_code=403, detail="パスワードが違います。")
        if room.get("started"):
            parts = room.setdefault("participants", {})
            rejoin_slot = next(
                (s for s, p in parts.items() if s != 0 and p.get("name") == pname and (not p.get("connected", True) or s not in room["players"])),
                None,
            )
            if rejoin_slot is None:
                raise HTTPException(status_code=409, detail="すでに対戦中です（元の参加プレイヤー名のみ再入室できます）。")
            token = secrets.token_urlsafe(16)
            room["players"][rejoin_slot] = {"token": token, "name": pname, "last_seen": time.time()}
            room["queues"][rejoin_slot] = []
            parts[rejoin_slot] = {"name": pname, "connected": True}
            room["last_active"] = time.time()
            room["queues"][0].append({
                "from_slot": rejoin_slot,
                "payload": {"type": "hello", "name": pname, "slot": rejoin_slot, "rejoin": True},
            })
            return {
                "room_code": code,
                "token": token,
                "player_slot": rejoin_slot,
                "max_players": room["max_players"],
                "host_name": room["players"].get(0, {}).get("name", "Host"),
                "message": room.get("message", ""),
                "meta": room["meta"],
                "started": True,
            }
        if len(room["players"]) >= room["max_players"]:
            raise HTTPException(status_code=409, detail="部屋が満員です。")
        used_slots = set(room["players"].keys())
        next_slot = next(i for i in range(room["max_players"]) if i not in used_slots)
        token = secrets.token_urlsafe(16)
        room["players"][next_slot] = {"token": token, "name": pname, "last_seen": time.time()}
        room.setdefault("participants", {})[next_slot] = {"name": pname, "connected": True}
        room["queues"][next_slot] = []
        room["last_active"] = time.time()
        room["queues"][0].append({
            "from_slot": next_slot,
            "payload": {"type": "hello", "name": pname, "slot": next_slot},
        })
        return {
            "room_code": code,
            "token": token,
            "player_slot": next_slot,
            "max_players": room["max_players"],
            "host_name": room["players"].get(0, {}).get("name", "Host"),
            "message": room.get("message", ""),
            "meta": room["meta"],
            "started": False,
        }


@app.post("/rooms/{room_code}/start")
def start_room(room_code: str, req: StartRoomReq):
    with _lock:
        room = _rooms.get(room_code)
        if not room:
            raise HTTPException(status_code=404, detail="部屋が存在しません。")
        if req.token != room["host_token"]:
            raise HTTPException(status_code=403, detail="ホストのみ開始できます。")
        room["started"] = True
        now = time.time()
        room["last_active"] = now
        if 0 in room["players"]:
            room["players"][0]["last_seen"] = now
        return {"ok": True}


@app.post("/rooms/{room_code}/send")
def send_msg(room_code: str, req: SendMsgReq):
    with _lock:
        room = _rooms.get(room_code)
        if not room:
            raise HTTPException(status_code=404, detail="部屋が存在しません。")
        sender_slot = next((s for s, p in room["players"].items() if p["token"] == req.token), None)
        if sender_slot is None:
            raise HTTPException(status_code=403, detail="認証エラーです。")
        now = time.time()
        room["last_active"] = now
        room["players"][sender_slot]["last_seen"] = now
        item = {"from_slot": sender_slot, "payload": req.payload}
        if req.target_slot is not None:
            if req.target_slot in room["queues"]:
                room["queues"][req.target_slot].append(item)
        else:
            for s, q in room["queues"].items():
                if s != sender_slot:
                    q.append(item)
        return {"ok": True}


@app.get("/rooms/{room_code}/poll")
def poll_msgs(room_code: str, token: str):
    with _lock:
        room = _rooms.get(room_code)
        if not room:
            raise HTTPException(status_code=404, detail="部屋が終了しました。")
        slot = next((s for s, p in room["players"].items() if p["token"] == token), None)
        if slot is None:
            raise HTTPException(status_code=403, detail="認証エラーです。")
        now = time.time()
        room["last_active"] = now
        room["players"][slot]["last_seen"] = now
        msgs = list(room["queues"].get(slot, []))
        room["queues"][slot] = []
        return {"messages": msgs}


@app.post("/rooms/{room_code}/close")
def close_room(room_code: str, token: str):
    with _lock:
        room = _rooms.get(room_code)
        if not room:
            return {"ok": True}
        if token == room["host_token"]:
            _rooms.pop(room_code, None)
        else:
            slot = next((s for s, p in room["players"].items() if p["token"] == token), None)
            if slot is not None:
                room["players"].pop(slot, None)
                room["queues"].pop(slot, None)
                if room.get("started"):
                    if slot in room.get("participants", {}):
                        room["participants"][slot]["connected"] = False
                else:
                    room.get("participants", {}).pop(slot, None)
                if 0 in room["queues"]:
                    room["queues"][0].append({"from_slot": slot, "payload": {"type": "_disconnected", "slot": slot}})
                if not room["players"]:
                    _rooms.pop(room_code, None)
        return {"ok": True}


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
