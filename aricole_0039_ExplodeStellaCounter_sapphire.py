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


class CreateRoomReq(BaseModel):
    host_name: str = "Host"
    max_players: int = 2
    meta: dict = {}


class JoinRoomReq(BaseModel):
    room_code: str
    player_name: str = "Player"


class SendMsgReq(BaseModel):
    token: str
    payload: dict
    target_slot: int | None = None


def _cleanup_expired_rooms():
    now = time.time()
    expired = [k for k, v in _rooms.items() if now - v["last_active"] > ROOM_TTL_SEC]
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
    return {"status": "ok", "service": "stella-relay", "rooms": active_rooms}


@app.post("/rooms/create")
def create_room(req: CreateRoomReq):
    with _lock:
        _cleanup_expired_rooms()
        code = _gen_room_code()
        host_token = secrets.token_urlsafe(16)
        max_p = max(2, min(4, int(req.max_players)))
        _rooms[code] = {
            "host_token": host_token,
            "max_players": max_p,
            "meta": dict(req.meta or {}),
            "players": {0: {"token": host_token, "name": req.host_name[:20]}},
            "queues": {0: []},
            "last_active": time.time(),
        }
        return {"room_code": code, "token": host_token, "player_slot": 0}


@app.post("/rooms/join")
def join_room(req: JoinRoomReq):
    code = str(req.room_code or "").strip()
    with _lock:
        _cleanup_expired_rooms()
        room = _rooms.get(code)
        if not room:
            raise HTTPException(status_code=404, detail="指定された合言葉の部屋が見つかりません。")
        if len(room["players"]) >= room["max_players"]:
            raise HTTPException(status_code=409, detail="部屋が満員です。")
        used_slots = set(room["players"].keys())
        next_slot = next(i for i in range(room["max_players"]) if i not in used_slots)
        token = secrets.token_urlsafe(16)
        room["players"][next_slot] = {"token": token, "name": req.player_name[:20]}
        room["queues"][next_slot] = []
        room["last_active"] = time.time()
        room["queues"][0].append({
            "from_slot": next_slot,
            "payload": {"type": "hello", "name": req.player_name[:20], "slot": next_slot},
        })
        return {
            "room_code": code,
            "token": token,
            "player_slot": next_slot,
            "max_players": room["max_players"],
            "meta": room["meta"],
        }


@app.post("/rooms/{room_code}/send")
def send_msg(room_code: str, req: SendMsgReq):
    with _lock:
        room = _rooms.get(room_code)
        if not room:
            raise HTTPException(status_code=404, detail="部屋が存在しません。")
        sender_slot = next((s for s, p in room["players"].items() if p["token"] == req.token), None)
        if sender_slot is None:
            raise HTTPException(status_code=403, detail="認証エラーです。")
        room["last_active"] = time.time()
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
        room["last_active"] = time.time()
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
                room["queues"][0].append({"from_slot": slot, "payload": {"type": "_disconnected", "slot": slot}})
        return {"ok": True}


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
