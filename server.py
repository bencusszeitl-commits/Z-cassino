import base64
from collections import Counter
import hashlib
from itertools import combinations
import json
import mimetypes
import os
import random
import re
import secrets
import sqlite3
import struct
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
DATABASE = Path(os.environ.get("CASINO_DB_PATH", ROOT / "casino.sqlite3")).resolve()
INITIAL_CREDITS = 25_000
PASSWORD_ITERATIONS = 310_000
SESSION_SECONDS = 14 * 24 * 60 * 60
LOGIN_WINDOW_SECONDS = 15 * 60
MAX_LOGIN_ATTEMPTS = 5
MAX_BALANCE = 9_000_000_000_000
COOKIE_NAME = "casino_session"
RED_NUMBERS = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{3,24}$")
ADMIN_USERNAMES = frozenset({"sanyika", "habarcs", "habarcs02", "Buda"})


WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_CLIENTS = set()
WS_CLIENTS_LOCK = threading.Lock()
WS_BROADCASTER_STARTED = False

POKER_TABLES = {}
POKER_TABLES_LOCK = threading.Lock()
BLACKJACK_TABLES = {}
BLACKJACK_TABLES_LOCK = threading.Lock()
ACTIVE_CLIENTS = {}
ACTIVE_CLIENTS_LOCK = threading.Lock()


def ws_accept_key(key: str) -> str:
    return base64.b64encode(
        hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
    ).decode("ascii")


def ws_frame(opcode: int, data: bytes = b"") -> bytes:
    header = bytearray()
    header.append(0x80 | opcode)  # FIN + opcode
    length = len(data)
    if length < 126:
        header.append(length)
    elif length <= 65535:
        header.append(126)
        header.extend(struct.pack(">H", length))
    else:
        header.append(127)
        header.extend(struct.pack(">Q", length))
    header.extend(data)
    return bytes(header)


def ws_text_frame(text: str) -> bytes:
    return ws_frame(0x1, text.encode("utf-8"))


def ws_close_frame(code: int = 1000, reason: str = "") -> bytes:
    body = struct.pack(">H", code) + reason.encode("utf-8")
    return ws_frame(0x8, body)


def parse_ws_frame(data: bytes):
    if len(data) < 2:
        return None
    byte1 = data[0]
    byte2 = data[1]
    fin = bool(byte1 & 0x80)
    opcode = byte1 & 0x0F
    masked = bool(byte2 & 0x80)
    length = byte2 & 0x7F
    offset = 2
    if length == 126:
        if len(data) < offset + 2:
            return None
        length = struct.unpack(">H", data[offset : offset + 2])[0]
        offset += 2
    elif length == 127:
        if len(data) < offset + 8:
            return None
        length = struct.unpack(">Q", data[offset : offset + 8])[0]
        offset += 8
    if masked:
        if len(data) < offset + 4:
            return None
        mask = data[offset : offset + 4]
        offset += 4
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(data[offset : offset + length]))
    else:
        payload = data[offset : offset + length]
    return {"fin": fin, "opcode": opcode, "payload": payload}


def broadcast_ws(message: dict):
    payload = ws_text_frame(json.dumps(message, ensure_ascii=False))
    with WS_CLIENTS_LOCK:
        clients = [client for client in WS_CLIENTS if client.game == "roulette"]
    for client in clients:
        try:
            client.send(payload)
        except Exception:
            client.close()


class WSClient:
    def __init__(self, handler, user_id, username, game):
        self.handler = handler
        self.user_id = user_id
        self.username = username
        self.game = game
        self.closed = False
        self._send_lock = threading.Lock()

    def send(self, data: bytes):
        with self._send_lock:
            if self.closed:
                raise ConnectionError("WebSocket closed")
            self.handler.wfile.write(data)
            self.handler.wfile.flush()

    def send_text(self, text: str):
        self.send(ws_text_frame(text))

    def close(self):
        with self._send_lock:
            if not self.closed:
                self.closed = True
                try:
                    self.handler.wfile.write(ws_close_frame())
                    self.handler.wfile.flush()
                except Exception:
                    pass


def register_active_client(client):
    with ACTIVE_CLIENTS_LOCK:
        ACTIVE_CLIENTS[id(client)] = client


def unregister_active_client(client):
    with ACTIVE_CLIENTS_LOCK:
        ACTIVE_CLIENTS.pop(id(client), None)


def active_player_snapshot():
    with ACTIVE_CLIENTS_LOCK:
        clients = list(ACTIVE_CLIENTS.values())
    players = {}
    for client in clients:
        player = players.setdefault(
            client.user_id,
            {"id": client.user_id, "username": client.username, "games": set()},
        )
        player["games"].add(client.game)
    return {
        user_id: {
            "id": player["id"],
            "username": player["username"],
            "games": sorted(player["games"]),
        }
        for user_id, player in players.items()
    }


def configured_admin_usernames():
    return ADMIN_USERNAMES


def charge_credits(db, user_id, amount):
    """Debit a wager and its daily spending record inside the caller's transaction."""
    if db.execute("SELECT 1 FROM user_bans WHERE user_id = ?", (user_id,)).fetchone():
        return "Ezt a fiókot az admin kitiltotta."
    day = datetime.now(timezone.utc).date().isoformat()
    preference = db.execute(
        "SELECT daily_spend_limit FROM user_preferences WHERE user_id = ?", (user_id,)
    ).fetchone()
    limit = preference["daily_spend_limit"] if preference else None
    spent_row = db.execute(
        "SELECT spent FROM daily_spending WHERE user_id = ? AND spend_day = ?",
        (user_id, day),
    ).fetchone()
    spent = spent_row["spent"] if spent_row else 0
    account = db.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()
    if not account or account["credits"] < amount:
        return "Nincs elegendő zsetonod ehhez a téthez."
    if limit is not None and spent + amount > limit:
        return "Elérted a beállított napi költési keretedet."
    db.execute("UPDATE users SET credits = credits - ? WHERE id = ?", (amount, user_id))
    db.execute(
        "INSERT INTO daily_spending (user_id, spend_day, spent) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, spend_day) DO UPDATE SET spent = spent + excluded.spent",
        (user_id, day, amount),
    )
    return None


STATIC_FILES = {
    "/": ROOT / "index.html",
    "/index.html": ROOT / "index.html",
    "/app.js": ROOT / "app.js",
    "/style.css": ROOT / "style.css",
    "/admin": ROOT / "admin.html",
    "/admin.html": ROOT / "admin.html",
}
STATIC_JS = {"auth.js", "SFX.js", "VFX.js", "rulet.js", "balckJack.js", "poker.js"}


def connect_db():
    connection = sqlite3.connect(DATABASE, timeout=10, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 10000")
    return connection

def init_db():
    with connect_db() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL,
                username_key TEXT NOT NULL UNIQUE,
                password_salt BLOB NOT NULL,
                password_hash BLOB NOT NULL,
                credits INTEGER NOT NULL CHECK (credits >= 0),
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS login_attempts (
                username_key TEXT PRIMARY KEY,
                first_failed_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS daily_bonuses (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                claim_day TEXT NOT NULL,
                PRIMARY KEY (user_id, claim_day)
            );
            CREATE TABLE IF NOT EXISTS user_preferences (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                daily_spend_limit INTEGER CHECK (daily_spend_limit IS NULL OR daily_spend_limit >= 0)
            );
            CREATE TABLE IF NOT EXISTS daily_spending (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                spend_day TEXT NOT NULL,
                spent INTEGER NOT NULL DEFAULT 0 CHECK (spent >= 0),
                PRIMARY KEY (user_id, spend_day)
            );
            CREATE TABLE IF NOT EXISTS credit_requests (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                requested_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS password_reset_requests (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                requested_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_bans (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                banned_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS roulette_rounds (
                round_id INTEGER PRIMARY KEY,
                number INTEGER NOT NULL CHECK (number BETWEEN 0 AND 36),
                color TEXT NOT NULL,
                settled INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS roulette_bets (
                round_id INTEGER NOT NULL REFERENCES roulette_rounds(round_id),
                user_id INTEGER NOT NULL REFERENCES users(id),
                amount INTEGER NOT NULL CHECK (amount > 0),
                bet_type TEXT NOT NULL,
                bet_number INTEGER,
                payout INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (round_id, user_id)
            );
            """
        )
    db.close()


def roulette_color(number):
    if number == 0:
        return "zöld"
    return "piros" if number in RED_NUMBERS else "fekete"


def current_round_id():
    return int(time.time() // 60)


def settle_roulette_rounds(db, current_round_id):
    expired = db.execute(
        "SELECT round_id, number, color FROM roulette_rounds "
        "WHERE round_id < ? AND settled = 0 ORDER BY round_id",
        (current_round_id,),
    ).fetchall()
    for completed in expired:
        bets = db.execute(
            "SELECT user_id, amount, bet_type, bet_number FROM roulette_bets WHERE round_id = ?",
            (completed["round_id"],),
        ).fetchall()
        for bet in bets:
            if bet["bet_type"] == "number":
                won = completed["number"] == bet["bet_number"]
            elif bet["bet_type"] == "low":
                won = 1 <= completed["number"] <= 18
            elif bet["bet_type"] == "high":
                won = 19 <= completed["number"] <= 36
            elif bet["bet_type"] == "red":
                won = completed["color"] == "piros"
            elif bet["bet_type"] == "black":
                won = completed["color"] == "fekete"
            else:
                won = completed["color"] == bet["bet_type"]
            payout = bet["amount"] * (36 if bet["bet_type"] == "number" else 2) if won else 0
            if payout:
                db.execute("UPDATE users SET credits = credits + ? WHERE id = ?", (payout, bet["user_id"]))
            db.execute(
                "UPDATE roulette_bets SET payout = ? WHERE round_id = ? AND user_id = ?",
                (payout, completed["round_id"], bet["user_id"]),
            )
        db.execute(
            "UPDATE roulette_rounds SET settled = 1 WHERE round_id = ?", (completed["round_id"],)
        )


def roulette_active_bets(db, round_id):
    return [
        {
            "username": row["username"],
            "amount": row["amount"],
            "type": row["bet_type"],
            "number": row["bet_number"],
        }
        for row in db.execute(
            "SELECT users.username, roulette_bets.amount, roulette_bets.bet_type, "
            "roulette_bets.bet_number FROM roulette_bets "
            "JOIN users ON users.id = roulette_bets.user_id "
            "WHERE roulette_bets.round_id = ? ORDER BY users.username",
            (round_id,),
        ).fetchall()
    ]


def synchronize_roulette(db, user_id):
    now = time.time()
    round_id = int(now // 60)
    db.execute(
        "INSERT OR IGNORE INTO roulette_rounds (round_id, number, color) VALUES (?, ?, ?)",
        (round_id, secrets.randbelow(37), ""),
    )
    active = db.execute(
        "SELECT number FROM roulette_rounds WHERE round_id = ?", (round_id,)
    ).fetchone()
    db.execute(
        "UPDATE roulette_rounds SET color = ? WHERE round_id = ? AND color = ''",
        (roulette_color(active["number"]), round_id),
    )
    settle_roulette_rounds(db, round_id)

    latest = db.execute(
        "SELECT round_id, number, color FROM roulette_rounds "
        "WHERE settled = 1 ORDER BY round_id DESC LIMIT 1"
    ).fetchone()
    latest_bet = None
    if latest:
        latest_bet_row = db.execute(
            "SELECT amount, bet_type, bet_number, payout FROM roulette_bets "
            "WHERE round_id = ? AND user_id = ?",
            (latest["round_id"], user_id),
        ).fetchone()
        if latest_bet_row:
            latest_bet = dict(latest_bet_row)
    personal_bet = db.execute(
        "SELECT amount, bet_type, bet_number FROM roulette_bets "
        "WHERE round_id = ? AND user_id = ?",
        (round_id, user_id),
    ).fetchone()
    account = db.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()
    return {
        "roundId": round_id,
        "secondsRemaining": 60 - int(now % 60),
        "serverNowMs": int(now * 1000),
        "roundEndsAtMs": (round_id + 1) * 60_000,
        "credits": account["credits"],
        "bet": dict(personal_bet) if personal_bet else None,
        "lastResult": (
            {
                "roundId": latest["round_id"],
                "number": latest["number"],
                "color": latest["color"],
                "bet": latest_bet,
            }
            if latest
            else None
        ),
    }


def roulette_broadcaster():
    """Background thread that pushes real-time roulette state to all WebSocket clients."""
    last_round_id = None
    while True:
        try:
            time.sleep(1)
            now = time.time()
            round_id = int(now // 60)
            seconds_remaining = 60 - int(now % 60)

            spin_message = None
            with closing(connect_db()) as db:
                settle_roulette_rounds(db, round_id)

                # Detect round transition: previous round just ended
                if last_round_id is not None and round_id != last_round_id:
                    prev = db.execute(
                        "SELECT round_id, number, color FROM roulette_rounds "
                        "WHERE round_id = ? AND settled = 1 ORDER BY round_id DESC LIMIT 1",
                        (last_round_id,),
                    ).fetchone()
                    if prev:
                        spin_message = {
                            "type": "spin",
                            "roundId": prev["round_id"],
                            "number": prev["number"],
                            "color": prev["color"],
                            "startAt": int(now * 1000),
                            "serverNowMs": int(now * 1000),
                        }
                last_round_id = round_id

                # Ensure current round exists with a result
                db.execute(
                    "INSERT OR IGNORE INTO roulette_rounds (round_id, number, color) VALUES (?, ?, ?)",
                    (round_id, secrets.randbelow(37), ""),
                )
                active = db.execute(
                    "SELECT number, color FROM roulette_rounds WHERE round_id = ?",
                    (round_id,),
                ).fetchone()
                if active and not active["color"]:
                    db.execute(
                        "UPDATE roulette_rounds SET color = ? WHERE round_id = ? AND color = ''",
                        (roulette_color(active["number"]), round_id),
                    )

            if spin_message:
                broadcast_ws(spin_message)

            # Broadcast tick to all clients (they will filter by their own auth via bet messages)
            broadcast_ws({
                "type": "tick",
                "roundId": round_id,
                "secondsRemaining": max(0, seconds_remaining),
                "serverNowMs": int(now * 1000),
                "roundEndsAtMs": (round_id + 1) * 60_000,
            })
        except Exception:
            # Never let the broadcaster die
            pass


class PokerTable:
    SEATS = 6
    BLINDS = [10, 20]
    MIN_BUYIN = 100
    MAX_BUYIN = 10_000
    ACTION_SECONDS = 10
    NEXT_HAND_SECONDS = 5

    def __init__(self, table_id=None):
        self.table_id = table_id
        self.seats = [None] * self.SEATS
        self.clients = {}
        self.deck = []
        self.board = [None] * 5
        self.pot = 0
        self.stage = "waiting"
        self.hand_no = 0
        self.button = 0
        self.to_act = None
        self.current_bet = 0
        self.last_raise_size = self.BLINDS[1]
        self.min_raise_to = 0
        self.max_raise_to = 0
        self.acted = set()
        self.log = []
        self.result = None
        self.next_hand_in = 0
        self._next_hand_timer = None
        self.state_at = time.time()
        self.action_deadline = None
        self._action_timer = None
        self._bot_action_timer = None
        self._lock = threading.RLock()

    def join_player(self, user_id, username, buyin=0, preferred_seat=None):
        with self._lock:
            for idx, seat in enumerate(self.seats):
                if seat and seat["user_id"] == user_id:
                    return idx
            if (isinstance(preferred_seat, int) and not isinstance(preferred_seat, bool)
                    and 0 <= preferred_seat < self.SEATS and self.seats[preferred_seat] is None):
                seat_idx = preferred_seat
            else:
                seat_idx = next((i for i, s in enumerate(self.seats) if s is None), None)
            if seat_idx is None:
                return None
            stack = buyin if self.MIN_BUYIN <= buyin <= self.MAX_BUYIN else self.MIN_BUYIN
            self.seats[seat_idx] = {
                "user_id": user_id, "name": username, "stack": stack,
                "bet": 0, "total": 0, "folded": False, "all_in": False,
                "in_hand": False, "cards": [], "hand": None, "out": buyin == 0,
                "bot": False, "last": "",
            }
            self.log.append(f"{username} leült az asztalhoz ({stack} zseton).")
            self._sync_bot()
            return seat_idx

    def find_player(self, user_id):
        with self._lock:
            return next(
                (idx for idx, seat in enumerate(self.seats)
                 if seat and not seat.get("bot") and seat["user_id"] == user_id),
                None,
            )

    def has_open_seat(self):
        with self._lock:
            return any(seat is None for seat in self.seats)

    def human_player_count(self):
        with self._lock:
            return sum(
                1 for seat in self.seats
                if seat and not seat.get("bot")
            )

    def _active_humans(self):
        return [seat for seat in self.seats if seat and not seat.get("bot")]

    def _cancel_hand(self, reason):
        self._cancel_action_timer()
        if self.stage not in ("waiting", "showdown"):
            for seat in self.seats:
                if seat and seat["in_hand"]:
                    seat["stack"] += seat["total"]
                    seat["bet"] = 0
                    seat["total"] = 0
                    seat["folded"] = False
                    seat["all_in"] = False
                    seat["in_hand"] = False
                    seat["cards"] = []
                    seat["hand"] = None
            self.pot = 0
            self.board = [None] * 5
            self.current_bet = 0
            self.to_act = None
            self.result = None
            self.acted.clear()
            self.stage = "waiting"
            self.next_hand_in = 0
            self.log.append(reason)

    def _cancel_action_timer(self):
        if self._action_timer is not None:
            self._action_timer.cancel()
            self._action_timer = None
        self.action_deadline = None

    def _sync_bot(self):
        humans = self._active_humans()
        bot_indices = [i for i, seat in enumerate(self.seats) if seat and seat.get("bot")]
        if len(humans) != 1 and bot_indices:
            self._cancel_hand("A bot kilépett: több emberi játékos ül az asztalnál.")
            for idx in bot_indices:
                self.seats[idx] = None
            self.log.append("A bot elhagyta az asztalt.")
        elif len(humans) == 1 and not bot_indices:
            bot_idx = next((i for i, seat in enumerate(self.seats) if seat is None), None)
            if bot_idx is not None:
                self.seats[bot_idx] = {
                    "user_id": None, "name": "PokerBot", "stack": 1000,
                    "bet": 0, "total": 0, "folded": False, "all_in": False,
                    "in_hand": False, "cards": [], "hand": None, "out": False,
                    "bot": True, "last": "",
                }
                self.log.append("A PokerBot leült az asztalhoz.")

    def sit_in(self, seat_idx):
        with self._lock:
            seat = self.seats[seat_idx]
            if seat and seat["out"]:
                seat["out"] = False
                seat["folded"] = False
                seat["all_in"] = False
                seat["in_hand"] = False
                seat["bet"] = 0
                seat["total"] = 0
                seat["cards"] = []
                seat["hand"] = None
                self.log.append(f"{seat['name']} visszatért az asztalhoz.")

    def leave_player(self, seat_idx):
        with self._lock:
            if seat_idx is None or not 0 <= seat_idx < self.SEATS:
                return None
            seat = self.seats[seat_idx]
            if seat:
                self.log.append(f"{seat['name']} kilépett az asztalról.")
                self._cancel_hand("A leosztás megszakadt, mert egy játékos kilépett.")
                stack = seat["stack"]
                self.seats[seat_idx] = None
                self._sync_bot()
                return stack
            return None

    def register_client(self, client_id, seat_idx, send_func):
        with self._lock:
            self.clients[client_id] = (seat_idx, send_func)

    def update_client_seat(self, client_id, seat_idx):
        with self._lock:
            if client_id in self.clients:
                self.clients[client_id] = (seat_idx, self.clients[client_id][1])

    def unregister_client(self, client_id):
        with self._lock:
            self.clients.pop(client_id, None)

    def has_client_for_seat(self, seat_idx):
        with self._lock:
            return any(
                client_seat == seat_idx
                for client_seat, _send_func in self.clients.values()
            )

    def maybe_start_hand(self):
        with self._lock:
            active = [s for s in self.seats if s and not s["out"]]
            if len(active) >= 2 and self.stage in ("waiting", "showdown"):
                delay = self.next_hand_in - time.time()
                if delay > 0:
                    if self._next_hand_timer is None or not self._next_hand_timer.is_alive():
                        self._next_hand_timer = threading.Timer(delay, self.maybe_start_hand)
                        self._next_hand_timer.daemon = True
                        self._next_hand_timer.start()
                    return
                self._next_hand_timer = None
                self._start_hand()

    def _start_hand(self):
        self.hand_no += 1
        self.stage = "preflop"
        self.deck = self._create_deck()
        self.board = [None] * 5
        self.pot = 0
        self.current_bet = 0
        self.last_raise_size = self.BLINDS[1]
        self.min_raise_to = self.BLINDS[1]
        self.max_raise_to = self.MAX_BUYIN
        self.result = None
        self.to_act = None
        self.acted.clear()
        self.log = []
        self.state_at = time.time()

        playing = []
        for idx, seat in enumerate(self.seats):
            if seat and not seat["out"]:
                seat["folded"] = False
                seat["all_in"] = False
                seat["in_hand"] = True
                seat["bet"] = 0
                seat["total"] = 0
                seat["cards"] = []
                seat["hand"] = None
                seat["last"] = ""
                playing.append(seat)

        if len(playing) < 2:
            self.stage = "waiting"
            self.log.append("Nincs elég játékosa a leosztáshoz.")
            return

        active_indices = [i for i, seat in enumerate(self.seats) if seat and not seat["out"]]
        if self.hand_no == 1:
            self.button = active_indices[0]
        else:
            self.button = self._next_seat_from(self.button, active_indices)
        if len(active_indices) == 2:
            sb_idx = self.button
        else:
            sb_idx = self._next_seat_from(self.button, active_indices)
        bb_idx = self._next_seat_from(sb_idx, active_indices)
        sb_seat = self.seats[sb_idx]
        bb_seat = self.seats[bb_idx]

        sb_amt = min(self.BLINDS[0], sb_seat["stack"]) if sb_seat else 0
        bb_amt = min(self.BLINDS[1], bb_seat["stack"]) if bb_seat else 0
        if sb_seat:
            sb_seat["stack"] -= sb_amt
            sb_seat["bet"] = sb_amt
            sb_seat["total"] += sb_amt
            self.pot += sb_amt
            self.log.append(f"{sb_seat['name']} small blind: {sb_amt}")
        if bb_seat:
            bb_seat["stack"] -= bb_amt
            bb_seat["bet"] = bb_amt
            bb_seat["total"] += bb_amt
            self.pot += bb_amt
            self.log.append(f"{bb_seat['name']} big blind: {bb_amt}")
        self.current_bet = bb_amt
        self.min_raise_to = self.current_bet + self.last_raise_size

        for seat in playing:
            seat["cards"] = [self.deck.pop(), self.deck.pop()]

        self.to_act = self._next_active_player(bb_idx)
        self._advance_betting()

    def _advance_betting(self):
        with self._lock:
            self._cancel_action_timer()
            while True:
                live_players = [s for s in self.seats if s and s["in_hand"] and not s["folded"]]
                if len(live_players) <= 1:
                    self._showdown()
                    self.broadcast_state()
                    return

                actors = [
                    i for i, seat in enumerate(self.seats)
                    if seat and seat["in_hand"] and not seat["folded"] and not seat["all_in"]
                ]
                if not actors:
                    if not self._finish_betting_round():
                        self.broadcast_state()
                        return
                    continue

                pending = [
                    i for i in actors
                    if i not in self.acted or self.seats[i]["bet"] < self.current_bet
                ]
                if not pending:
                    if not self._finish_betting_round():
                        self.broadcast_state()
                        return
                    continue

                if self.to_act not in pending:
                    self.to_act = self._next_active_player(self.to_act, pending)
                self.state_at = time.time()
                if self.seats[self.to_act].get("bot"):
                    self._schedule_bot_action()
                else:
                    self.action_deadline = time.monotonic() + self.ACTION_SECONDS
                    self._action_timer = threading.Timer(
                        self.ACTION_SECONDS, self._expire_action_timer
                    )
                    self._action_timer.daemon = True
                    self._action_timer.start()
                self.broadcast_state()
                return

    def _expire_action_timer(self):
        with self._lock:
            if self.action_deadline is None:
                return
            remaining = self.action_deadline - time.monotonic()
            if remaining > 0:
                self._action_timer = threading.Timer(
                    remaining, self._expire_action_timer
                )
                self._action_timer.daemon = True
                self._action_timer.start()
                return
            seat_idx = self.to_act
            self._action_timer = None
            self.action_deadline = None
            if seat_idx is None or self.stage not in ("preflop", "flop", "turn", "river"):
                return
            seat = self.seats[seat_idx]
            if not seat or seat.get("bot") or not seat["in_hand"] or seat["folded"]:
                return
            action = "call" if seat["bet"] >= self.current_bet else "fold"
            self.log.append(f"{seat['name']} időkerete lejárt.")
            self.player_action(seat_idx, action)

    def _finish_betting_round(self):
        if self.stage == "river":
            self._showdown()
            return False
        if self.stage == "preflop":
            self.stage = "flop"
            self._deal_board(3)
        elif self.stage == "flop":
            self.stage = "turn"
            self._deal_board(1)
        elif self.stage == "turn":
            self.stage = "river"
            self._deal_board(1)
        else:
            self._showdown()
            return False

        self.current_bet = 0
        self.min_raise_to = self.last_raise_size
        for seat in self.seats:
            if seat and seat["in_hand"]:
                seat["bet"] = 0
        self.acted.clear()
        participants = [seat for seat in self.seats if seat and seat["in_hand"]]
        actionable = [
            i for i, seat in enumerate(self.seats)
            if seat and seat["in_hand"] and not seat["folded"] and not seat["all_in"]
        ]
        if len(participants) == 2 and self.button in actionable:
            self.to_act = self.button
        else:
            self.to_act = self._next_active_player(self.button, actionable)
        self.log.append(f"Kör következő fázisa: {self.stage}")
        return True

    def _next_seat_from(self, start_idx, eligible):
        eligible_set = set(eligible)
        for offset in range(1, self.SEATS + 1):
            idx = (start_idx + offset) % self.SEATS
            if idx in eligible_set:
                return idx
        return eligible[0] if eligible else None

    def _next_active_player(self, start_idx, eligible=None):
        if eligible is None:
            eligible = [
                i for i, seat in enumerate(self.seats)
                if seat and seat["in_hand"] and not seat["folded"] and not seat["all_in"]
            ]
        return self._next_seat_from(start_idx, eligible)

    def _deal_board(self, count):
        self.deck.pop()
        for _ in range(count):
            for i in range(5):
                if self.board[i] is None:
                    self.board[i] = self.deck.pop()
                    break
        self.log.append(f"Középpakli: {' '.join(str(c) for c in self.board if c)}")

    def _create_deck(self):
        import random as _random
        suits = ["s", "h", "d", "c"]
        ranks = ["2", "3", "4", "5", "6", "7", "8", "9", "T", "J", "Q", "K", "A"]
        deck = [r + s for s in suits for r in ranks]
        _random.shuffle(deck)
        return deck

    def _evaluate_hand(self, cards, board=None):
        rank_order = {"2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8, "9": 9,
                      "T": 10, "J": 11, "Q": 12, "K": 13, "A": 14}
        all_cards = cards + [c for c in (self.board if board is None else board) if c]
        best_score = None
        best_name = "Magas lap"
        hand_names = {
            0: "Magas lap", 1: "Egy pár", 2: "Két pár", 3: "Drill",
            4: "Sor", 5: "Flush", 6: "Full house", 7: "Póker", 8: "Színsor",
        }
        for five in combinations(all_cards, 5):
            values = [rank_order[card[0]] for card in five]
            counts = Counter(values)
            groups = sorted(counts.items(), key=lambda item: (item[1], item[0]), reverse=True)
            flush = len({card[1] for card in five}) == 1
            unique_values = sorted(set(values), reverse=True)
            straight_high = 0
            if len(unique_values) == 5:
                if unique_values[0] - unique_values[-1] == 4:
                    straight_high = unique_values[0]
                elif unique_values == [14, 5, 4, 3, 2]:
                    straight_high = 5

            if flush and straight_high:
                score = (8, straight_high)
            elif groups[0][1] == 4:
                score = (7, groups[0][0], groups[1][0])
            elif groups[0][1] == 3 and groups[1][1] == 2:
                score = (6, groups[0][0], groups[1][0])
            elif flush:
                score = (5, *sorted(values, reverse=True))
            elif straight_high:
                score = (4, straight_high)
            elif groups[0][1] == 3:
                score = (3, groups[0][0], *sorted((v for v in values if v != groups[0][0]), reverse=True))
            elif groups[0][1] == 2 and groups[1][1] == 2:
                pairs = sorted((groups[0][0], groups[1][0]), reverse=True)
                kicker = next(value for value in values if value not in pairs)
                score = (2, *pairs, kicker)
            elif groups[0][1] == 2:
                pair = groups[0][0]
                score = (1, pair, *sorted((v for v in values if v != pair), reverse=True))
            else:
                score = (0, *sorted(values, reverse=True))

            score = score + (0,) * (6 - len(score))
            if best_score is None or score > best_score:
                best_score = score
                best_name = hand_names[score[0]]
        return best_score or (0, 0, 0, 0, 0, 0), best_name

    def _showdown(self):
        self._cancel_action_timer()
        self.stage = "showdown"
        active = [s for s in self.seats if s and s["in_hand"] and not s["folded"]]
        if not active:
            return

        if len(active) == 1:
            best_score, hand_name = None, "Mindenki dobott"
            winners = [active[0]]
        else:
            evaluated = [(self._evaluate_hand(seat["cards"]), seat) for seat in active]
            best_score = max(result[0] for result, _ in evaluated)
            winners = [seat for result, seat in evaluated if result[0] == best_score]
            hand_name = next(result[1] for result, seat in evaluated if seat is winners[0])

        share, remainder = divmod(self.pot, len(winners))
        ordered_winners = sorted(winners, key=lambda seat: (self.seats.index(seat) - self.button - 1) % self.SEATS)
        payout_by_seat = {}
        for index, seat in enumerate(ordered_winners):
            payout = share + (1 if index < remainder else 0)
            seat["stack"] += payout
            seat["hand"] = hand_name if best_score is not None else "Mindenki dobott"
            payout_by_seat[self.seats.index(seat)] = payout
        self.result = {
            "winners": [
                {"seat": self.seats.index(seat), "name": seat["name"],
                 "amount": payout_by_seat[self.seats.index(seat)], "hand": seat["hand"]}
                for seat in ordered_winners
            ]
        }
        self.pot = 0
        self.to_act = None
        self.log.append(f"{', '.join(seat['name'] for seat in ordered_winners)} nyerte a potot.")
        self.acted.clear()
        self.next_hand_in = time.time() + self.NEXT_HAND_SECONDS
        if self._next_hand_timer is not None:
            self._next_hand_timer.cancel()
        self._next_hand_timer = threading.Timer(
            self.NEXT_HAND_SECONDS, self.maybe_start_hand
        )
        self._next_hand_timer.daemon = True
        self._next_hand_timer.start()

    def player_action(self, seat_idx, action, amount=None):
        with self._lock:
            if (
                self.action_deadline is not None
                and time.monotonic() >= self.action_deadline
            ):
                self._expire_action_timer()
                return False
            if seat_idx is None or not 0 <= seat_idx < self.SEATS:
                return False
            seat = self.seats[seat_idx]
            if not seat or not seat["in_hand"] or seat["folded"] or seat["all_in"]:
                return False
            if self.to_act != seat_idx:
                return False
            if action == "fold":
                seat["folded"] = True
                seat["last"] = "Fold"
                self.log.append(f"{seat['name']} fold.")
            elif action == "call":
                to_call = self.current_bet - seat["bet"]
                pay = min(to_call, seat["stack"])
                seat["stack"] -= pay
                seat["bet"] += pay
                seat["total"] += pay
                self.pot += pay
                if seat["stack"] == 0:
                    seat["all_in"] = True
                seat["last"] = "Check" if pay == 0 else "Call"
                self.log.append(f"{seat['name']} call: {pay}")
            elif action == "raise":
                if type(amount) is not int:
                    return False
                max_raise_to = seat["bet"] + seat["stack"]
                if amount <= self.current_bet or amount > max_raise_to:
                    return False
                if amount < self.min_raise_to and amount != max_raise_to:
                    return False
                previous_bet = self.current_bet
                total_needed = amount - seat["bet"]
                pay = min(total_needed, seat["stack"])
                seat["stack"] -= pay
                seat["bet"] += pay
                seat["total"] += pay
                self.pot += pay
                self.current_bet = seat["bet"]
                self.last_raise_size = max(self.BLINDS[1], self.current_bet - previous_bet)
                self.min_raise_to = self.current_bet + self.last_raise_size
                self.acted.clear()
                seat["last"] = "Emelés"
                if seat["stack"] == 0:
                    seat["all_in"] = True
                self.log.append(f"{seat['name']} emelés: {self.current_bet}")
            else:
                return False
            self.acted.add(seat_idx)
            self.to_act = seat_idx
            self._advance_betting()
            return True

    def _schedule_bot_action(self):
        if self._bot_action_timer is not None and self._bot_action_timer.is_alive():
            return
        delay = 0.45 + secrets.randbelow(100) / 100
        self._bot_action_timer = threading.Timer(delay, self._play_bot_turn)
        self._bot_action_timer.daemon = True
        self._bot_action_timer.start()

    def _play_bot_turn(self):
        with self._lock:
            self._bot_action_timer = None
            seat_idx = self.to_act
            if seat_idx is None or not 0 <= seat_idx < self.SEATS:
                return False
            seat = self.seats[seat_idx]
            if not seat or not seat.get("bot") or self.stage not in ("preflop", "flop", "turn", "river"):
                return False
            action, amount = self._bot_decision(seat)
            return self.player_action(seat_idx, action, amount)

    def _estimate_bot_equity(self, seat, samples=96):
        opponents = [
            other for other in self.seats
            if other and other is not seat and other["in_hand"] and not other["folded"]
        ]
        if not opponents:
            return 1.0

        known_cards = list(seat["cards"]) + [card for card in self.board if card]
        unseen = [
            rank + suit
            for suit in ("s", "h", "d", "c")
            for rank in ("2", "3", "4", "5", "6", "7", "8", "9", "T", "J", "Q", "K", "A")
            if rank + suit not in known_cards
        ]
        missing_board = 5 - sum(card is not None for card in self.board)
        cards_needed = len(opponents) * 2 + missing_board
        if len(unseen) < cards_needed:
            return 0.0

        equity = 0.0
        for _ in range(samples):
            draw = random.sample(unseen, cards_needed)
            opponent_cards = [
                draw[index * 2:index * 2 + 2]
                for index in range(len(opponents))
            ]
            final_board = [
                card for card in self.board if card
            ] + draw[len(opponents) * 2:]
            hero_score, _ = self._evaluate_hand(seat["cards"], final_board)
            opponent_scores = [
                self._evaluate_hand(cards, final_board)[0]
                for cards in opponent_cards
            ]
            best_opponent = max(opponent_scores)
            if hero_score > best_opponent:
                equity += 1
            elif hero_score == best_opponent:
                equity += 1 / (1 + sum(score == best_opponent for score in opponent_scores))
        return equity / samples

    def _bot_decision(self, seat):
        equity = self._estimate_bot_equity(seat)
        to_call = max(0, self.current_bet - seat["bet"])
        max_raise_to = seat["bet"] + seat["stack"]
        can_raise = max_raise_to > self.current_bet

        if to_call:
            pot_odds = to_call / max(1, self.pot + to_call)
            if equity < pot_odds + 0.035:
                return "fold", None
            raise_frequency = 28 if equity >= 0.82 else 0
        else:
            raise_frequency = (
                55 if equity >= 0.78 else
                28 if equity >= 0.62 else
                12 if equity >= 0.44 else
                0
            )

        seat_idx = self.seats.index(seat)
        active_indices = [
            i for i, other in enumerate(self.seats)
            if other and other["in_hand"] and not other["folded"]
        ]
        participants = [other for other in self.seats if other and other["in_hand"]]
        first_to_act = (
            self.button
            if len(participants) == 2 and self.button in active_indices
            else self._next_seat_from(self.button, active_indices)
        )
        action_order = []
        if first_to_act is not None:
            action_order.append(first_to_act)
            while len(action_order) < len(active_indices):
                action_order.append(self._next_seat_from(action_order[-1], active_indices))
        late_position = (
            self.stage != "preflop"
            and seat_idx in action_order
            and action_order.index(seat_idx) >= max(0, len(action_order) - 2)
        )
        board_cards = [card for card in self.board if card]
        board_ranks = [card[0] for card in board_cards]
        board_suits = Counter(card[1] for card in board_cards)
        scary_board = (
            any(rank in ("A", "K", "Q") for rank in board_ranks)
            or len(set(board_ranks)) < len(board_ranks)
            or any(count >= 2 for count in board_suits.values())
        )
        if equity < 0.44 and late_position and scary_board:
            raise_frequency = max(raise_frequency, 22 if to_call == 0 else 8)

        if can_raise and secrets.randbelow(100) < raise_frequency:
            raise_size = max(
                self.last_raise_size,
                round((self.pot + to_call) * 0.45),
            )
            raise_to = min(
                max_raise_to,
                max(self.min_raise_to, self.current_bet + raise_size),
            )
            if raise_to > self.current_bet:
                return "raise", raise_to

        return "call", None

    def broadcast_state(self):
        with self._lock:
            clients = list(self.clients.items())
        for _, (seat_idx, send_func) in clients:
            state = self._state_snapshot(you=seat_idx)
            message = {"type": "state", **state}
            try:
                send_func(message)
            except Exception:
                pass

    def _state_snapshot(self, you=None):
        with self._lock:
            seats_out = []
            for idx, seat in enumerate(self.seats):
                if seat is None:
                    seats_out.append(None)
                else:
                    can_see_cards = idx == you or self.result is not None
                    seats_out.append({
                        "name": seat["name"],
                        "stack": seat["stack"],
                        "bet": seat["bet"],
                        "total": seat["total"],
                        "folded": seat["folded"],
                        "allIn": seat["all_in"],
                        "inHand": seat["in_hand"],
                        "cards": seat["cards"] if seat["in_hand"] and can_see_cards else [],
                        "hand": seat["hand"],
                        "out": seat["out"],
                        "bot": seat.get("bot", False),
                        "last": seat.get("last", ""),
                    })
            you_seat = self.seats[you] if you is not None and 0 <= you < self.SEATS else None
            return {
                "tableId": self.table_id,
                "stage": self.stage,
                "handNo": self.hand_no,
                "pot": self.pot,
                "board": self.board,
                "seats": seats_out,
                "you": you,
                "toAct": self.to_act,
                "blinds": self.BLINDS,
                "minBuyin": self.MIN_BUYIN,
                "maxBuyin": self.MAX_BUYIN,
                "minRaiseTo": self.min_raise_to,
                "maxRaiseTo": you_seat["bet"] + you_seat["stack"] if you_seat else 0,
                "currentBet": self.current_bet,
                "toCall": max(0, self.current_bet - you_seat["bet"]) if you_seat else 0,
                "result": self.result,
                "log": self.log[-20:],
                "actionIn": (
                    max(0, self.action_deadline - time.monotonic())
                    if self.action_deadline is not None else None
                ),
                "actionTotal": self.ACTION_SECONDS,
                "nextHandIn": max(0, self.next_hand_in - time.time()) if self.next_hand_in else None,
                "nextHandTotal": self.NEXT_HAND_SECONDS,
            }


class BlackjackTable:
    SEATS = 6
    BETTING_WINDOW_SECONDS = 10
    TURN_SECONDS = 10
    NEXT_BETTING_DELAY_SECONDS = 3

    def __init__(self, table_id=None):
        self.table_id = table_id
        self.seats = [None] * self.SEATS
        self.clients = {}
        self.deck = []
        self.dealer = []
        self.stage = "waiting"
        self.hand_no = 0
        self.round_seats = []
        self.turn = 0
        self.log = []
        self.betting_deadline = None
        self._betting_timer = None
        self._next_betting_timer = None
        self.next_betting_deadline = None
        self.turn_deadline = None
        self._turn_timer = None
        self._payout_callback = None
        self._lock = threading.RLock()

    @staticmethod
    def _score(cards):
        score = sum(card["value"] for card in cards)
        aces = sum(card["label"] == "A" for card in cards)
        while score > 21 and aces:
            score -= 10
            aces -= 1
        return score

    @staticmethod
    def _create_deck():
        suits = (
            ("Pikk", "♠", "black"),
            ("Kőr", "♥", "red"),
            ("Káró", "♦", "red"),
            ("Treff", "♣", "black"),
        )
        ranks = (
            ("2", 2), ("3", 3), ("4", 4), ("5", 5), ("6", 6),
            ("7", 7), ("8", 8), ("9", 9), ("10", 10),
            ("J", 10), ("Q", 10), ("K", 10), ("A", 11),
        )
        deck = [
            {"name": name, "symbol": symbol, "color": color, "label": label, "value": value}
            for name, symbol, color in suits
            for label, value in ranks
        ]
        secrets.SystemRandom().shuffle(deck)
        return deck

    def join_player(self, user_id, username, client_id, send_func):
        with self._lock:
            seat_idx = next(
                (idx for idx, seat in enumerate(self.seats)
                 if seat and seat["user_id"] == user_id),
                None,
            )
            if seat_idx is None:
                seat_idx = next((idx for idx, seat in enumerate(self.seats) if seat is None), None)
                if seat_idx is None and self.stage != "playing":
                    seat_idx = next(
                        (
                            idx for idx, seat in enumerate(self.seats)
                            if seat and not seat["connected"]
                        ),
                        None,
                    )
                if seat_idx is None:
                    return None
                self.seats[seat_idx] = {
                    "user_id": user_id,
                    "name": username,
                    "bet": 0,
                    "cards": [],
                    "status": "waiting",
                    "connected": True,
                }
                self.log.append(f"{username} leült az asztalhoz.")
            else:
                self.seats[seat_idx]["connected"] = True
            self.clients[user_id] = (client_id, seat_idx, send_func)
            return seat_idx

    def find_player(self, user_id):
        with self._lock:
            return next(
                (
                    idx for idx, seat in enumerate(self.seats)
                    if seat and seat["user_id"] == user_id
                ),
                None,
            )

    def has_open_seat(self):
        with self._lock:
            return any(
                seat is None or (
                    self.stage != "playing" and not seat["connected"]
                )
                for seat in self.seats
            )

    def connected_player_count(self):
        with self._lock:
            return sum(
                1 for seat in self.seats
                if seat and seat["connected"]
            )

    def set_payout_callback(self, callback):
        with self._lock:
            self._payout_callback = callback

    def start_betting_window(self):
        with self._lock:
            return self._start_betting_window()

    def _start_betting_window(self):
        if self.stage == "playing" or self.connected_player_count() == 0:
            return False
        if self.stage == "betting" and self.betting_deadline is not None:
            return True
        self._cancel_next_betting_timer()
        self._cancel_betting_timer()
        self._cancel_turn_timer()
        self.stage = "betting"
        self.dealer = []
        self.round_seats = []
        self.turn = 0
        self.log = []
        for idx, seat in enumerate(self.seats):
            if seat and not seat["connected"]:
                self.seats[idx] = None
            elif seat:
                seat["bet"] = 0
                seat["cards"] = []
                seat["status"] = "várakozik"
        self.betting_deadline = time.monotonic() + self.BETTING_WINDOW_SECONDS
        self._betting_timer = threading.Timer(
            self.BETTING_WINDOW_SECONDS, self._auto_deal
        )
        self._betting_timer.daemon = True
        self._betting_timer.start()
        return True

    def _cancel_betting_timer(self):
        if self._betting_timer is not None:
            self._betting_timer.cancel()
            self._betting_timer = None
        self.betting_deadline = None

    def _cancel_next_betting_timer(self):
        if self._next_betting_timer is not None:
            self._next_betting_timer.cancel()
            self._next_betting_timer = None
        self.next_betting_deadline = None

    def _cancel_turn_timer(self):
        if self._turn_timer is not None:
            self._turn_timer.cancel()
            self._turn_timer = None
        self.turn_deadline = None

    def _schedule_turn_timer(self, seat_idx):
        self._cancel_turn_timer()
        self.turn_deadline = time.monotonic() + self.TURN_SECONDS
        self._turn_timer = threading.Timer(
            self.TURN_SECONDS,
            self._auto_stand,
            args=(seat_idx, self.turn_deadline),
        )
        self._turn_timer.daemon = True
        self._turn_timer.start()

    def _auto_stand(self, seat_idx, deadline):
        with self._lock:
            if self.turn_deadline != deadline:
                return
            remaining = self.turn_deadline - time.monotonic()
            if remaining > 0:
                self._turn_timer = threading.Timer(
                    remaining, self._auto_stand, args=(seat_idx, deadline)
                )
                self._turn_timer.daemon = True
                self._turn_timer.start()
                return
            self._turn_timer = None
            self.turn_deadline = None
            if not self._is_turn(seat_idx):
                return
            self.log.append(f"{self.seats[seat_idx]['name']} ideje lejárt; automatikusan megállt.")
            payouts = self.stand(seat_idx)
            callback = self._payout_callback
        try:
            if isinstance(payouts, dict) and payouts and callback:
                callback(payouts)
        finally:
            self.broadcast_state()

    def _auto_deal(self):
        with self._lock:
            if self.stage != "betting" or self.betting_deadline is None:
                return
            remaining = self.betting_deadline - time.monotonic()
            if remaining > 0:
                self._betting_timer = threading.Timer(remaining, self._auto_deal)
                self._betting_timer.daemon = True
                self._betting_timer.start()
                return

            self._betting_timer = None
            has_bets = any(
                seat and seat["connected"] and seat["bet"] > 0
                for seat in self.seats
            )
            if has_bets:
                payouts = self._deal_locked()
                callback = self._payout_callback
            else:
                payouts = None
                callback = None
                self.betting_deadline = None
                self._start_betting_window()

        try:
            if isinstance(payouts, dict) and payouts and callback:
                callback(payouts)
        finally:
            self.broadcast_state()

    def place_bet(self, seat_idx, amount):
        with self._lock:
            if not 0 <= seat_idx < self.SEATS:
                return False
            seat = self.seats[seat_idx]
            if not seat or not seat["connected"] or self.stage in ("playing",):
                return False
            if self.stage in ("waiting", "showdown"):
                self._start_betting_window()
            if self.stage != "betting" or seat["bet"] > 0:
                return False
            if (
                self.betting_deadline is None
                or time.monotonic() >= self.betting_deadline
            ):
                return False
            seat["bet"] = amount
            seat["status"] = "fogadott"
            self.log.append(f"{seat['name']} tétje: {amount} zseton.")
            return True

    def deal(self):
        with self._lock:
            if (
                self.stage != "betting"
                or self.betting_deadline is None
                or time.monotonic() < self.betting_deadline
            ):
                return False
            self._cancel_betting_timer()
            return self._deal_locked()

    def _deal_locked(self):
        self.betting_deadline = None
        self.round_seats = [
            idx for idx, seat in enumerate(self.seats)
            if seat and seat["connected"] and seat["bet"] > 0
        ]
        if not self.round_seats:
            self.stage = "waiting"
            return False
        self.hand_no += 1
        self.deck = self._create_deck()
        self.dealer = []
        for _ in range(2):
            for idx in self.round_seats:
                self.seats[idx]["cards"].append(self.deck.pop())
            self.dealer.append(self.deck.pop())
        self.stage = "playing"
        self.turn = 0
        for idx in self.round_seats:
            seat = self.seats[idx]
            seat["status"] = "blackjack" if self._score(seat["cards"]) == 21 else "játszik"
        if self._score(self.dealer) == 21:
            for idx in self.round_seats:
                self.seats[idx]["status"] = "blackjack" if self._score(self.seats[idx]["cards"]) == 21 else "áll"
            payouts = self._finish_round()
        else:
            payouts = self._advance()
        self.log.insert(0, f"{', '.join(self.seats[idx]['name'] for idx in self.round_seats)} leosztása.")
        return payouts

    def hit(self, seat_idx):
        with self._lock:
            if (
                self.turn_deadline is not None
                and time.monotonic() >= self.turn_deadline
            ):
                seat_idx = self.round_seats[self.turn]
                self._auto_stand(seat_idx, self.turn_deadline)
                return False
            if not self._is_turn(seat_idx):
                return False
            self._cancel_turn_timer()
            seat = self.seats[seat_idx]
            seat["cards"].append(self.deck.pop())
            score = self._score(seat["cards"])
            if score > 21:
                seat["status"] = "kiszállt"
                self.log.append(f"{seat['name']} besokallt ({score}).")
            elif score == 21:
                seat["status"] = "áll"
                self.log.append(f"{seat['name']} megállt 21 ponttal.")
            else:
                self.log.append(f"{seat['name']} lapot kért ({score}).")
                self._schedule_turn_timer(seat_idx)
                return None
            return self._advance()

    def stand(self, seat_idx):
        with self._lock:
            if (
                self.turn_deadline is not None
                and time.monotonic() >= self.turn_deadline
            ):
                seat_idx = self.round_seats[self.turn]
                self._auto_stand(seat_idx, self.turn_deadline)
                return False
            if not self._is_turn(seat_idx):
                return False
            self._cancel_turn_timer()
            seat = self.seats[seat_idx]
            seat["status"] = "áll"
            self.log.append(f"{seat['name']} megállt.")
            return self._advance()

    def _is_turn(self, seat_idx):
        return (
            self.stage == "playing"
            and self.turn < len(self.round_seats)
            and self.round_seats[self.turn] == seat_idx
            and self.seats[seat_idx] is not None
            and self.seats[seat_idx]["status"] == "játszik"
        )

    def _advance(self):
        self._cancel_turn_timer()
        while self.turn < len(self.round_seats):
            seat_idx = self.round_seats[self.turn]
            seat = self.seats[seat_idx]
            if seat and seat["status"] == "játszik" and seat["connected"]:
                self._schedule_turn_timer(seat_idx)
                return None
            if seat and seat["status"] == "játszik":
                seat["status"] = "áll"
                self.log.append(f"{seat['name']} kapcsolata megszakadt, megállt.")
            self.turn += 1
        return self._finish_round()

    def _finish_round(self):
        if self.stage == "showdown":
            return {}
        self._cancel_turn_timer()
        self.stage = "showdown"
        dealer_score = self._score(self.dealer)
        if any(self.seats[idx]["status"] == "áll" for idx in self.round_seats) and dealer_score < 17:
            while dealer_score < 17 and self.deck:
                self.dealer.append(self.deck.pop())
                dealer_score = self._score(self.dealer)

        payouts = {}
        for idx in self.round_seats:
            seat = self.seats[idx]
            player_score = self._score(seat["cards"])
            natural = len(seat["cards"]) == 2 and player_score == 21
            dealer_natural = len(self.dealer) == 2 and dealer_score == 21
            if seat["status"] == "kiszállt":
                seat["status"] = "vesztett"
                payout = 0
            elif natural and dealer_natural:
                seat["status"] = "döntetlen"
                payout = seat["bet"]
            elif natural:
                seat["status"] = "blackjack"
                payout = seat["bet"] + seat["bet"] * 3 // 2
            elif dealer_natural or player_score > 21:
                seat["status"] = "vesztett"
                payout = 0
            elif dealer_score > 21 or player_score > dealer_score:
                seat["status"] = "nyert"
                payout = seat["bet"] * 2
            elif player_score == dealer_score:
                seat["status"] = "döntetlen"
                payout = seat["bet"]
            else:
                seat["status"] = "vesztett"
                payout = 0
            if payout:
                payouts[seat["user_id"]] = payout
            if seat["status"] in ("blackjack", "nyert"):
                self.log.append(f"{seat['name']} nyert ({payout} zseton).")
            elif seat["status"] == "döntetlen":
                self.log.append(f"{seat['name']} döntetlent játszott, a tét visszajár.")
            else:
                self.log.append(f"{seat['name']} veszített.")
        self._cancel_next_betting_timer()
        self.next_betting_deadline = (
            time.monotonic() + self.NEXT_BETTING_DELAY_SECONDS
        )
        self._next_betting_timer = threading.Timer(
            self.NEXT_BETTING_DELAY_SECONDS,
            self._start_next_betting_window,
        )
        self._next_betting_timer.daemon = True
        self._next_betting_timer.start()
        return payouts

    def _start_next_betting_window(self):
        with self._lock:
            self._next_betting_timer = None
            started = self._start_betting_window()
        if started:
            self.broadcast_state()

    def disconnect(self, user_id, client_id):
        with self._lock:
            current = self.clients.get(user_id)
            if not current or current[0] != client_id:
                return {}, 0
            self.clients.pop(user_id, None)
            seat_idx = current[1]
            seat = self.seats[seat_idx]
            if not seat:
                return {}, 0
            seat["connected"] = False
            if self.stage == "playing" and seat_idx in self.round_seats:
                is_current = (
                    self.turn < len(self.round_seats)
                    and self.round_seats[self.turn] == seat_idx
                )
                payouts = self._advance() if is_current else {}
                return payouts or {}, 0
            refund = seat["bet"] if self.stage in ("waiting", "betting") else 0
            self.log.append(f"{seat['name']} kilépett az asztaltól.")
            self.seats[seat_idx] = None
            if self.connected_player_count() == 0:
                self._cancel_betting_timer()
                self._cancel_next_betting_timer()
                if self.stage != "playing":
                    self.stage = "waiting"
            return {}, refund

    def send_credits(self, user_id, credits):
        with self._lock:
            client = self.clients.get(user_id)
        if client:
            try:
                client[2]({"type": "credits", "credits": credits})
            except (ConnectionError, OSError):
                pass

    def broadcast_state(self):
        with self._lock:
            clients = list(self.clients.items())
        for user_id, (_, seat_idx, send_func) in clients:
            try:
                send_func({"type": "state", **self._state_snapshot(seat_idx)})
            except (ConnectionError, OSError):
                continue

    def _state_snapshot(self, you=None):
        with self._lock:
            seats_out = []
            for seat in self.seats:
                if seat is None:
                    seats_out.append(None)
                else:
                    seats_out.append({
                        "name": seat["name"],
                        "bet": seat["bet"],
                        "cards": seat["cards"],
                        "score": self._score(seat["cards"]),
                        "status": seat["status"],
                        "connected": seat["connected"],
                    })
            dealer_cards = list(self.dealer)
            if self.stage == "playing" and len(dealer_cards) > 1:
                dealer_cards[1] = None
            to_act = self.round_seats[self.turn] if self.stage == "playing" and self.turn < len(self.round_seats) else None
            return {
                "tableId": self.table_id,
                "stage": self.stage,
                "handNo": self.hand_no,
                "seats": seats_out,
                "you": you,
                "toAct": to_act,
                "dealerCards": dealer_cards,
                "dealerScore": self._score(self.dealer if self.stage != "playing" else self.dealer[:1]),
                "log": self.log[-24:],
                "playerCount": sum(1 for seat in self.seats if seat and seat["connected"]),
                "bettingIn": (
                    max(0, self.betting_deadline - time.monotonic())
                    if self.betting_deadline is not None else None
                ),
                "bettingTotal": self.BETTING_WINDOW_SECONDS,
                "nextHandIn": (
                    max(0, self.next_betting_deadline - time.monotonic())
                    if self.next_betting_deadline is not None else None
                ),
                "nextHandTotal": self.NEXT_BETTING_DELAY_SECONDS,
                "turnIn": (
                    max(0, self.turn_deadline - time.monotonic())
                    if self.turn_deadline is not None else None
                ),
                "turnTotal": self.TURN_SECONDS,
                "message": "Az első tét elindítja a fogadást; az osztás automatikus."
                if self.stage in ("waiting", "betting") else "",
            }


def _next_table_id(prefix, tables):
    index = 1
    while f"{prefix}-{index}" in tables:
        index += 1
    return f"{prefix}-{index}"


def _poker_table_with_space_locked(preferred_table_id=None):
    if preferred_table_id in POKER_TABLES:
        table = POKER_TABLES[preferred_table_id]
        if table.has_open_seat():
            return preferred_table_id, table

    for table_id, table in POKER_TABLES.items():
        if table.has_open_seat():
            return table_id, table

    table_id = _next_table_id("poker", POKER_TABLES)
    table = PokerTable(table_id)
    POKER_TABLES[table_id] = table
    return table_id, table


def get_poker_table(preferred_table_id=None):
    with POKER_TABLES_LOCK:
        return _poker_table_with_space_locked(preferred_table_id)


def join_blackjack_table(user_id, username, client_id, send_func):
    with BLACKJACK_TABLES_LOCK:
        for table_id, table in BLACKJACK_TABLES.items():
            if table.find_player(user_id) is not None:
                seat_idx = table.join_player(
                    user_id, username, client_id, send_func
                )
                return table_id, table, seat_idx

        for table_id, table in BLACKJACK_TABLES.items():
            if table.has_open_seat():
                seat_idx = table.join_player(
                    user_id, username, client_id, send_func
                )
                if seat_idx is not None:
                    return table_id, table, seat_idx

        table_id = _next_table_id("blackjack", BLACKJACK_TABLES)
        table = BlackjackTable(table_id)
        BLACKJACK_TABLES[table_id] = table
        seat_idx = table.join_player(
            user_id, username, client_id, send_func
        )
        return table_id, table, seat_idx


def active_game_table_counts():
    with POKER_TABLES_LOCK:
        poker_tables = list(POKER_TABLES.values())
    with BLACKJACK_TABLES_LOCK:
        blackjack_tables = list(BLACKJACK_TABLES.values())
    return [
        {
            "game": "Póker",
            "tablesOnline": sum(
                1 for table in poker_tables
                if table.human_player_count() > 0
            ),
        },
        {
            "game": "Blackjack",
            "tablesOnline": sum(
                1 for table in blackjack_tables
                if table.connected_player_count() > 0
            ),
        },
    ]


class CasinoHandler(BaseHTTPRequestHandler):
    server_version = "CasinoServer"

    def _security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self' ws: wss:; img-src 'self' data:; object-src 'none'; "
            "base-uri 'self'; frame-ancestors 'none'",
        )

    def _json(self, status, payload, cookie=None, clear_cookie=False):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "").casefold().split(":")[0]
        origin_host = urlsplit(origin).netloc.casefold().split(":")[0] if origin else ""
        ngrok_ok = bool(origin) and (
            origin_host in ("localhost", "127.0.0.1")
            or origin_host.endswith(".ngrok-free.dev")
            or "ngrok" in origin_host
            or origin_host == host
        )
        if ngrok_ok:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self._security_headers()
        if cookie:
            self.send_header("Set-Cookie", self._session_cookie(cookie))
        elif clear_cookie:
            self.send_header("Set-Cookie", self._session_cookie("", expired=True))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "").casefold().split(":")[0]
        origin_host = urlsplit(origin).netloc.casefold().split(":")[0] if origin else ""
        ngrok_ok = bool(origin) and (
            origin_host in ("localhost", "127.0.0.1")
            or origin_host.endswith(".ngrok-free.dev")
            or "ngrok" in origin_host
            or origin_host == host
        )
        if ngrok_ok:
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        else:
            self.send_response(204)
        self._security_headers()
        self.end_headers()

    def _session_cookie(self, token, expired=False):
        secure = (
            os.environ.get("CASINO_COOKIE_SECURE") == "1"
            or self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https"
            or self.headers.get("Host", "").endswith(".ngrok-free.dev")
        )
        attributes = [
            f"{COOKIE_NAME}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={0 if expired else SESSION_SECONDS}",
        ]
        if secure:
            attributes.append("Secure")
        return "; ".join(attributes)

    def _request_body(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("JSON-kérés szükséges.")
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > 8192:
            raise ValueError("Érvénytelen kérésméret.")
        try:
            payload = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise ValueError("Hibás JSON-kérés.") from error
        if not isinstance(payload, dict):
            raise ValueError("Hibás kérésadat.")
        return payload

    def _origin_is_valid(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        origin_host = urlsplit(origin).netloc.casefold()
        # Strip port from origin host for comparison
        origin_host = origin_host.split(":")[0]
        host = self.headers.get("Host", "").casefold().split(":")[0]
        # Allow localhost, any ngrok domain, or matching host
        if origin_host in ("localhost", "127.0.0.1") or origin_host.endswith(".ngrok-free.dev") or "ngrok" in origin_host:
            return True
        return origin_host == host

    def _session_token(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        morsel = cookie.get(COOKIE_NAME)
        return morsel.value if morsel else None

    def _authenticated_user(self, db):
        token = self._session_token()
        if not token:
            return None
        token_hash = hashlib.sha256(token.encode("ascii", "ignore")).hexdigest()
        row = db.execute(
            "SELECT users.id, users.username, users.credits, sessions.expires_at "
            "FROM sessions JOIN users ON users.id = sessions.user_id "
            "WHERE sessions.token_hash = ? "
            "AND NOT EXISTS (SELECT 1 FROM user_bans WHERE user_bans.user_id = users.id)",
            (token_hash,),
        ).fetchone()
        if row and row["expires_at"] > int(time.time()):
            return row
        if row:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        return None

    def _new_session(self, db, user_id):
        token = secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (hashlib.sha256(token.encode("ascii")).hexdigest(), user_id, int(time.time()) + SESSION_SECONDS),
        )
        return token

    def _profile(self, db, user):
        today = datetime.now(timezone.utc).date().isoformat()
        claimed = db.execute(
            "SELECT 1 FROM daily_bonuses WHERE user_id = ? AND claim_day = ?",
            (user["id"], today),
        ).fetchone()
        preferences = db.execute(
            "SELECT daily_spend_limit FROM user_preferences WHERE user_id = ?",
            (user["id"],),
        ).fetchone()
        spending = db.execute(
            "SELECT spent FROM daily_spending WHERE user_id = ? AND spend_day = ?",
            (user["id"], today),
        ).fetchone()
        return {
            "id": user["id"],
            "username": user["username"],
            "credits": user["credits"],
            "bonusClaimedToday": bool(claimed),
            "isAdmin": user["username"].casefold() in configured_admin_usernames(),
            "dailySpendLimit": preferences["daily_spend_limit"] if preferences else None,
            "spentToday": spending["spent"] if spending else 0,
            "creditRequestPending": bool(db.execute(
                "SELECT 1 FROM credit_requests WHERE user_id = ?", (user["id"],)
            ).fetchone()),
            "resetRequested": bool(db.execute(
                "SELECT 1 FROM password_reset_requests WHERE user_id = ?", (user["id"],)
            ).fetchone()),
            "isBanned": bool(db.execute(
                "SELECT 1 FROM user_bans WHERE user_id = ?", (user["id"],)
            ).fetchone()),
        }

    def _require_user(self, db):
        user = self._authenticated_user(db)
        if not user:
            self._json(401, {"error": "Jelentkezz be a folytatáshoz."})
        return user

    def _require_admin(self, db):
        user = self._authenticated_user(db)
        if not user:
            self._json(401, {"error": "Jelentkezz be az admin felülethez."})
            return None
        if user["username"].casefold() not in configured_admin_usernames():
            self._json(403, {"error": "Nincs jogosultságod az admin felülethez."})
            return None
        return user

    def _admin_players(self, db):
        active = active_player_snapshot()
        today = datetime.now(timezone.utc).date().isoformat()
        rows = db.execute(
            "SELECT users.id, users.username, users.credits, users.created_at, "
            "EXISTS(SELECT 1 FROM daily_bonuses "
            "WHERE daily_bonuses.user_id = users.id AND daily_bonuses.claim_day = ?) "
            "AS bonus_claimed, "
            "EXISTS(SELECT 1 FROM credit_requests WHERE credit_requests.user_id = users.id) "
            "AS credit_requested, "
            "EXISTS(SELECT 1 FROM password_reset_requests WHERE password_reset_requests.user_id = users.id) "
            "AS reset_requested, "
            "EXISTS(SELECT 1 FROM user_bans WHERE user_bans.user_id = users.id) "
            "AS is_banned FROM users ORDER BY users.username_key",
            (today,),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "username": row["username"],
                "credits": row["credits"],
                "createdAt": row["created_at"],
                "online": row["id"] in active,
                "games": active.get(row["id"], {}).get("games", []),
                "bonusClaimedToday": bool(row["bonus_claimed"]),
                "creditRequested": bool(row["credit_requested"]),
                "resetRequested": bool(row["reset_requested"]),
                "isBanned": bool(row["is_banned"]),
                "isAdmin": row["username"].casefold() in configured_admin_usernames(),
            }
            for row in rows
        ]

    def _handle_admin_api(self, path):
        with closing(connect_db()) as db:
            if not self._require_admin(db):
                return
            active = active_player_snapshot()
            if path == "/api/admin/players":
                self._json(200, {
                    "playerCount": len(active),
                    "players": self._admin_players(db),
                    "tableCounts": active_game_table_counts(),
                })
                return

            match = re.fullmatch(r"/api/admin/players/([0-9]+)", path)
            if not match:
                self._json(404, {"error": "Az admin végpont nem található."})
                return
            user_id = int(match.group(1))
            row = db.execute(
                "SELECT id, username, credits, created_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not row:
                self._json(404, {"error": "A játékos nem található."})
                return
            today = datetime.now(timezone.utc).date().isoformat()
            preferences = db.execute(
                "SELECT daily_spend_limit FROM user_preferences WHERE user_id = ?", (row["id"],)
            ).fetchone()
            spending = db.execute(
                "SELECT spent FROM daily_spending WHERE user_id = ? AND spend_day = ?",
                (row["id"], today),
            ).fetchone()
            self._json(200, {
                "player": {
                    "id": row["id"],
                    "username": row["username"],
                    "credits": row["credits"],
                    "createdAt": row["created_at"],
                    "online": row["id"] in active,
                    "games": active.get(row["id"], {}).get("games", []),
                    "bonusClaimedToday": bool(db.execute(
                        "SELECT 1 FROM daily_bonuses WHERE user_id = ? AND claim_day = ?",
                        (row["id"], datetime.now(timezone.utc).date().isoformat()),
                    ).fetchone()),
                    "creditRequested": bool(db.execute(
                        "SELECT 1 FROM credit_requests WHERE user_id = ?", (row["id"],)
                    ).fetchone()),
                    "resetRequested": bool(db.execute(
                        "SELECT 1 FROM password_reset_requests WHERE user_id = ?", (row["id"],)
                    ).fetchone()),
                    "isBanned": bool(db.execute(
                        "SELECT 1 FROM user_bans WHERE user_id = ?", (row["id"],)
                    ).fetchone()),
                    "isAdmin": row["username"].casefold() in configured_admin_usernames(),
                    "dailySpendLimit": preferences["daily_spend_limit"] if preferences else None,
                    "spentToday": spending["spent"] if spending else 0,
                },
            })

    def _handle_admin_action(self, path, payload):
        match = re.fullmatch(
            r"/api/admin/players/([0-9]+)/(credits|debit-credits|password|resolve-credit-request|ban|unban)",
            path,
        )
        if not match:
            self._json(404, {"error": "Az admin végpont nem található."})
            return
        user_id = int(match.group(1))
        action = match.group(2)
        with closing(connect_db()) as db:
            if not self._require_admin(db):
                return
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id, credits FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                db.rollback()
                self._json(404, {"error": "A játékos nem található."})
                return
            if action == "credits":
                amount = payload.get("amount")
                if type(amount) is not int or not 1 <= amount <= MAX_BALANCE:
                    db.rollback()
                    self._json(400, {"error": "Adj meg pozitív, egész zsetonmennyiséget."})
                    return
                if row["credits"] + amount > MAX_BALANCE:
                    db.rollback()
                    self._json(400, {"error": "A jóváírás túllépné a maximális egyenleget."})
                    return
                db.execute("UPDATE users SET credits = credits + ? WHERE id = ?", (amount, user_id))
                db.execute("DELETE FROM credit_requests WHERE user_id = ?", (user_id,))
                credits = db.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()["credits"]
                db.commit()
                self._json(200, {"credits": credits})
                return
            if action == "debit-credits":
                amount = payload.get("amount")
                if type(amount) is not int or amount < 1:
                    db.rollback()
                    self._json(400, {"error": "Adj meg pozitív, egész zsetonmennyiséget."})
                    return
                if amount > row["credits"]:
                    db.rollback()
                    self._json(400, {"error": "A levonás nem lehet nagyobb a játékos egyenlegénél."})
                    return
                db.execute("UPDATE users SET credits = credits - ? WHERE id = ?", (amount, user_id))
                credits = db.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()["credits"]
                db.commit()
                self._json(200, {"credits": credits})
                return
            if action in ("ban", "unban"):
                username = db.execute(
                    "SELECT username FROM users WHERE id = ?", (user_id,)
                ).fetchone()["username"]
                if action == "ban" and username.casefold() in configured_admin_usernames():
                    db.rollback()
                    self._json(400, {"error": "Adminfiókot nem lehet kitiltani."})
                    return
                if action == "ban":
                    db.execute(
                        "INSERT OR IGNORE INTO user_bans (user_id, banned_at) VALUES (?, ?)",
                        (user_id, int(time.time())),
                    )
                    db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                    db.commit()
                    with WS_CLIENTS_LOCK:
                        banned_clients = [client for client in WS_CLIENTS if client.user_id == user_id]
                    for client in banned_clients:
                        try:
                            client.send_text(json.dumps({
                                "type": "error",
                                "error": "Ezt a fiókot az admin kitiltotta.",
                            }, ensure_ascii=False))
                            client.close()
                        except (ConnectionError, OSError):
                            pass
                else:
                    db.execute("DELETE FROM user_bans WHERE user_id = ?", (user_id,))
                    db.commit()
                self._json(200, {"isBanned": action == "ban"})
                return
            if action == "password":
                password = payload.get("password")
                if not isinstance(password, str) or not 10 <= len(password) <= 128:
                    db.rollback()
                    self._json(400, {"error": "Az új jelszó 10–128 karakter legyen."})
                    return
                salt = secrets.token_bytes(16)
                password_hash = hashlib.pbkdf2_hmac(
                    "sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS
                )
                db.execute(
                    "UPDATE users SET password_salt = ?, password_hash = ? WHERE id = ?",
                    (salt, password_hash, user_id),
                )
                db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
                db.execute("DELETE FROM password_reset_requests WHERE user_id = ?", (user_id,))
                db.commit()
                self._json(200, {"success": True})
                return
            db.execute("DELETE FROM credit_requests WHERE user_id = ?", (user_id,))
            db.commit()
            self._json(200, {"success": True})

    def _handle_forgot_password(self, payload):
        username = payload.get("username")
        if not isinstance(username, str) or not USERNAME_PATTERN.fullmatch(username.strip()):
            self._json(400, {"error": "Add meg a felhasználóneved."})
            return
        with closing(connect_db()) as db:
            user = db.execute(
                "SELECT id FROM users WHERE username_key = ?", (username.strip().casefold(),)
            ).fetchone()
            if user:
                db.execute(
                    "INSERT INTO password_reset_requests (user_id, requested_at) VALUES (?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET requested_at = excluded.requested_at",
                    (user["id"], int(time.time())),
                )
        self._json(200, {"message": "Ha a fiók létezik, az admin látja a jelszó-visszaállítási kérést."})

    def _handle_credit_request(self):
        with closing(connect_db()) as db:
            user = self._require_user(db)
            if user is None:
                return
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT credits FROM users WHERE id = ?", (user["id"],)).fetchone()
            if current["credits"] > 0:
                db.rollback()
                self._json(409, {"error": "Segítséget csak nulla zsetonegyenlegnél kérhetsz."})
                return
            db.execute(
                "INSERT INTO credit_requests (user_id, requested_at) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET requested_at = excluded.requested_at",
                (user["id"], int(time.time())),
            )
            db.commit()
            self._json(200, {"requested": True})

    def _handle_profile_settings(self, payload):
        limit = payload.get("dailySpendLimit")
        if limit is not None and (type(limit) is not int or not 0 <= limit <= MAX_BALANCE):
            self._json(400, {"error": "A napi keret 0 és 9 000 000 000 000 közötti egész szám vagy üres legyen."})
            return
        with closing(connect_db()) as db:
            user = self._require_user(db)
            if user is None:
                return
            db.execute(
                "INSERT INTO user_preferences (user_id, daily_spend_limit) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET daily_spend_limit = excluded.daily_spend_limit",
                (user["id"], limit),
            )
            updated = db.execute(
                "SELECT * FROM users WHERE id = ?", (user["id"],)
            ).fetchone()
            self._json(200, {"user": self._profile(db, updated)})

    def _handle_profile_password(self, payload):
        current_password = payload.get("currentPassword")
        new_password = payload.get("newPassword")
        if (
            not isinstance(current_password, str)
            or len(current_password) > 128
            or not isinstance(new_password, str)
        ):
            self._json(400, {"error": "Add meg a jelenlegi és az új jelszót."})
            return
        if not 10 <= len(new_password) <= 128:
            self._json(400, {"error": "Az új jelszó 10–128 karakter legyen."})
            return
        with closing(connect_db()) as db:
            user = self._require_user(db)
            if user is None:
                return
            stored = db.execute(
                "SELECT password_salt, password_hash FROM users WHERE id = ?", (user["id"],)
            ).fetchone()
            supplied = hashlib.pbkdf2_hmac(
                "sha256", current_password.encode("utf-8"), stored["password_salt"], PASSWORD_ITERATIONS
            )
            if not secrets.compare_digest(supplied, stored["password_hash"]):
                self._json(400, {"error": "A jelenlegi jelszó nem megfelelő."})
                return
            salt = secrets.token_bytes(16)
            password_hash = hashlib.pbkdf2_hmac(
                "sha256", new_password.encode("utf-8"), salt, PASSWORD_ITERATIONS
            )
            db.execute("BEGIN IMMEDIATE")
            token = self._session_token()
            keep_hash = hashlib.sha256(token.encode("ascii", "ignore")).hexdigest() if token else ""
            db.execute(
                "UPDATE users SET password_salt = ?, password_hash = ? WHERE id = ?",
                (salt, password_hash, user["id"]),
            )
            db.execute(
                "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                (user["id"], keep_hash),
            )
            db.execute("DELETE FROM password_reset_requests WHERE user_id = ?", (user["id"],))
            db.commit()
            self._json(200, {"success": True})

    def _denied_admin_page(self):
        body = (
            '<!doctype html><html lang="hu"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Nincs belépés · Z Casino</title>'
            '<style>body{margin:0;min-height:100vh;display:grid;place-items:center;'
            'background:radial-gradient(ellipse at top,#353321,#10130f 65%);color:#f4f0e5;'
            'font:16px system-ui,sans-serif}.card{max-width:480px;margin:24px;padding:38px;'
            'border:1px solid #665b38;border-radius:20px;background:#1a1e18;text-align:center;'
            'box-shadow:0 24px 80px #0008}h1{color:#d7b76a}a{color:#d7b76a}</style>'
            '<main class="card"><p>♠ &nbsp; Z CASINO · PRIVÁT TERÜLET</p>'
            '<h1>Ez az asztal most zárva előtted.</h1>'
            '<p>Az admin szoba csak a kijelölt csapatnak nyílik meg. '
            'A játékosfiókod biztonságban van — itt most nincs további dolgod.</p>'
            '<a href="/">Vissza a kaszinóba</a></main></html>'
        ).encode("utf-8")
        self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _static_file(self, path):
        if path in ("/admin", "/admin.html"):
            with closing(connect_db()) as db:
                user = self._authenticated_user(db)
                if not user or user["username"].casefold() not in configured_admin_usernames():
                    self._denied_admin_page()
                    return
        elif path == "/admin.js":
            with closing(connect_db()) as db:
                if not self._require_admin(db):
                    return
        file_path = STATIC_FILES.get(path)
        if path == "/admin.js":
            file_path = ROOT / "admin.js"
        if file_path is None and path.startswith("/JS/"):
            name = path[4:]
            if "/" not in name and name in STATIC_JS:
                file_path = ROOT / "JS" / name
        if file_path is None or not file_path.is_file():
            self._json(404, {"error": "Az oldal nem található."})
            return
        body = file_path.read_bytes()
        content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript",):
            content_type += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/admin/players" or path.startswith("/api/admin/players/"):
            self._handle_admin_api(path)
            return
        if path == "/api/roulette/ws":
            self._handle_roulette_ws()
            return
        if path == "/api/poker/ws":
            self._handle_poker_ws()
            return
        if path == "/api/blackjack/ws":
            self._handle_blackjack_ws()
            return
        if path not in ("/api/auth/me", "/api/roulette"):
            self._static_file(path)
            return
        with closing(connect_db()) as db:
            if path == "/api/auth/me":
                user = self._authenticated_user(db)
                self._json(200, {"user": self._profile(db, user) if user else None})
                return
            user = self._require_user(db)
            if user is None:
                return
            db.execute("BEGIN IMMEDIATE")
            status = synchronize_roulette(db, user["id"])
            db.commit()
            self._json(200, status)

    def do_POST(self):
        if not self._origin_is_valid():
            self._json(403, {"error": "A kérés eredete nem engedélyezett."})
            return
        path = urlsplit(self.path).path
        if path == "/api/auth/logout":
            self._handle_logout()
            return
        try:
            payload = self._request_body()
        except (ValueError, OverflowError):
            self._json(400, {"error": "Hibás kérésadat."})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "A kérés törzsének JSON-objektumnak kell lennie."})
            return

        if path in ("/api/auth/register", "/api/auth/login"):
            self._handle_auth(path, payload)
            return
        if path == "/api/auth/forgot-password":
            self._handle_forgot_password(payload)
            return
        if path == "/api/admin/players" or path.startswith("/api/admin/players/"):
            self._handle_admin_action(path, payload)
            return
        if path == "/api/profile/settings":
            self._handle_profile_settings(payload)
            return
        if path == "/api/profile/password":
            self._handle_profile_password(payload)
            return
        if path == "/api/support/credits":
            self._handle_credit_request()
            return
        if path == "/api/bonus":
            self._handle_bonus()
            return
        if path == "/api/roulette/bet":
            self._handle_roulette_bet(payload)
            return
        self._json(404, {"error": "Az API-végpont nem található."})

    def _handle_auth(self, path, payload):
        username = payload.get("username")
        password = payload.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            self._json(400, {"error": "Add meg a felhasználónevet és a jelszót."})
            return
        username = username.strip()
        if path.endswith("register"):
            if not USERNAME_PATTERN.fullmatch(username):
                self._json(400, {"error": "A felhasználónév 3–24 betűből, számból vagy aláhúzásból állhat."})
                return
            if len(password) < 10 or len(password) > 128:
                self._json(400, {"error": "A jelszó legalább 10, legfeljebb 128 karakter legyen."})
                return
        elif len(username) > 24 or len(password) > 128:
            self._json(401, {"error": "Hibás felhasználónév vagy jelszó."})
            return

        with closing(connect_db()) as db:
            if path.endswith("register"):
                salt = secrets.token_bytes(16)
                password_hash = hashlib.pbkdf2_hmac(
                    "sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS
                )
                try:
                    db.execute(
                        "INSERT INTO users (username, username_key, password_salt, password_hash, credits, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (username, username.casefold(), salt, password_hash, INITIAL_CREDITS, int(time.time())),
                    )
                except sqlite3.IntegrityError:
                    self._json(409, {"error": "Ez a felhasználónév már foglalt."})
                    return
                user = db.execute("SELECT * FROM users WHERE username_key = ?", (username.casefold(),)).fetchone()
            else:
                username_key = username.casefold()
                now = int(time.time())
                attempts = db.execute(
                    "SELECT first_failed_at, attempts FROM login_attempts WHERE username_key = ?",
                    (username_key,),
                ).fetchone()
                if (
                    attempts
                    and now - attempts["first_failed_at"] < LOGIN_WINDOW_SECONDS
                    and attempts["attempts"] >= MAX_LOGIN_ATTEMPTS
                ):
                    self._json(429, {"error": "Túl sok sikertelen próbálkozás. Próbáld újra később."})
                    return
                user = db.execute(
                    "SELECT * FROM users WHERE username_key = ?", (username_key,)
                ).fetchone()
                salt = user["password_salt"] if user else b"casino-login-salt"
                saved_hash = user["password_hash"] if user else b"\0" * 32
                supplied_hash = hashlib.pbkdf2_hmac(
                    "sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS
                )
                if not user or not secrets.compare_digest(supplied_hash, saved_hash):
                    if attempts and now - attempts["first_failed_at"] < LOGIN_WINDOW_SECONDS:
                        db.execute(
                            "UPDATE login_attempts SET attempts = attempts + 1 WHERE username_key = ?",
                            (username_key,),
                        )
                    else:
                        db.execute(
                            "INSERT OR REPLACE INTO login_attempts (username_key, first_failed_at, attempts) "
                            "VALUES (?, ?, 1)",
                            (username_key, now),
                        )
                    self._json(401, {"error": "Hibás felhasználónév vagy jelszó."})
                    return
                db.execute("DELETE FROM login_attempts WHERE username_key = ?", (username_key,))

            token = self._new_session(db, user["id"])
            profile = self._profile(db, user)
            self._json(200, {"user": profile}, cookie=token)

    def _handle_logout(self):
        token = self._session_token()
        if token:
            token_hash = hashlib.sha256(token.encode("ascii", "ignore")).hexdigest()
            with connect_db() as db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        self._json(200, {"user": None}, clear_cookie=True)

    def _handle_bonus(self):
        today = datetime.now(timezone.utc).date().isoformat()
        with connect_db() as db:
            user = self._require_user(db)
            if user is None:
                return
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "INSERT INTO daily_bonuses (user_id, claim_day) VALUES (?, ?)",
                    (user["id"], today),
                )
            except sqlite3.IntegrityError:
                db.rollback()
                self._json(409, {"error": "A napi ajándékot már átvetted."})
                return
            db.execute("UPDATE users SET credits = credits + 500 WHERE id = ?", (user["id"],))
            db.commit()
            credits = db.execute("SELECT credits FROM users WHERE id = ?", (user["id"],)).fetchone()["credits"]
            self._json(200, {"credits": credits, "bonusClaimedToday": True})

    def _handle_roulette_bet(self, payload):
        round_id = payload.get("roundId")
        amount = payload.get("amount")
        bet_type = payload.get("betType")
        bet_number = payload.get("betNumber")
        if (
            type(round_id) is not int
            or type(amount) is not int
            or amount < 1
            or bet_type not in ("red", "black", "number", "low", "high")
            or (bet_type == "number" and (type(bet_number) is not int or not 0 <= bet_number <= 36))
        ):
            self._json(400, {"error": "Érvénytelen rulettfogadás."})
            return
        with closing(connect_db()) as db:
            user = self._require_user(db)
            if user is None:
                return
            db.execute("BEGIN IMMEDIATE")
            status = synchronize_roulette(db, user["id"])
            if round_id != status["roundId"]:
                db.rollback()
                self._json(409, {"error": "Ez a perc már lezárult. Fogadj a következő körre."})
                return
            if status["bet"]:
                db.rollback()
                self._json(409, {"error": "Erre a percre már van fogadásod."})
                return
            if amount > status["credits"]:
                db.rollback()
                self._json(400, {"error": "Nincs elegendő zsetonod ehhez a téthez."})
                return
            db.execute(
                "INSERT INTO roulette_bets (round_id, user_id, amount, bet_type, bet_number) "
                "VALUES (?, ?, ?, ?, ?)",
                (round_id, user["id"], amount, bet_type, bet_number if bet_type == "number" else None),
            )
            charge_error = charge_credits(db, user["id"], amount)
            if charge_error:
                db.rollback()
                self._json(400, {"error": charge_error})
                return
            db.commit()
            updated = db.execute("SELECT credits FROM users WHERE id = ?", (user["id"],)).fetchone()
            self._json(200, {"credits": updated["credits"], "roundId": round_id})

    # ---- WebSocket helpers ----

    def _read_exact(self, n: int) -> bytes:
        chunks = []
        remaining = n
        while remaining > 0:
            chunk = self.rfile.read(remaining)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_ws_rest(self, header: bytes) -> bytes:
        byte2 = header[1]
        length = byte2 & 0x7F
        rest = bytearray()
        if length == 126:
            extra = self._read_exact(2)
            if len(extra) < 2:
                return b""
            rest.extend(extra)
            length = struct.unpack(">H", extra)[0]
        elif length == 127:
            extra = self._read_exact(8)
            if len(extra) < 8:
                return b""
            rest.extend(extra)
            length = struct.unpack(">Q", extra)[0]
        masked = bool(byte2 & 0x80)
        if masked:
            mask = self._read_exact(4)
            if len(mask) < 4:
                return b""
            rest.extend(mask)
        payload = self._read_exact(length)
        if len(payload) != length:
            return b""
        rest.extend(payload)
        return bytes(rest)

    def _read_ws_frame(self):
        header = self._read_exact(2)
        if len(header) < 2:
            return None
        return parse_ws_frame(header + self._read_ws_rest(header))

    def _send_ws_frame(self, opcode: int, data: bytes = b""):
        self.wfile.write(ws_frame(opcode, data))
        self.wfile.flush()

    def _send_ws_text(self, text: str):
        self._send_ws_frame(0x1, text.encode("utf-8"))

    def _authenticate_ws_user(self):
        token = self._session_token()
        if not token:
            return None
        with closing(connect_db()) as db:
            token_hash = hashlib.sha256(token.encode("ascii", "ignore")).hexdigest()
            row = db.execute(
                "SELECT users.id, users.username, users.credits, sessions.expires_at "
                "FROM sessions JOIN users ON users.id = sessions.user_id "
                "WHERE sessions.token_hash = ? "
                "AND NOT EXISTS (SELECT 1 FROM user_bans WHERE user_bans.user_id = users.id)",
                (token_hash,),
            ).fetchone()
            if row and row["expires_at"] > int(time.time()):
                return row
            if row:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        return None

    def _is_user_banned(self, user_id):
        with closing(connect_db()) as db:
            return bool(db.execute(
                "SELECT 1 FROM user_bans WHERE user_id = ?", (user_id,)
            ).fetchone())

    def _handle_roulette_ws(self):
        user = self._authenticate_ws_user()
        if not user:
            self._json(401, {"error": "Jelentkezz be a folytatáshoz."})
            return

        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key:
            self._json(400, {"error": "WebSocket kulcs hiányzik."})
            return

        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", ws_accept_key(key))
        self.end_headers()

        client = WSClient(self, user["id"], user["username"], "roulette")
        register_active_client(client)
        with WS_CLIENTS_LOCK:
            WS_CLIENTS.add(client)

        try:
            while not client.closed:
                frame = self._read_ws_frame()
                if frame is None:
                    break
                opcode = frame["opcode"]
                if opcode == 0x8:
                    break
                elif opcode == 0x1:
                    try:
                        message = json.loads(frame["payload"].decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if not isinstance(message, dict):
                        client.send_text(json.dumps({"type": "error", "error": "Hibás rulettüzenet."}, ensure_ascii=False))
                        continue
                    self._handle_ws_message(client, user, message)
                elif opcode == 0x9:
                    self._send_ws_frame(0xA, frame["payload"])
        except (ConnectionError, OSError, BrokenPipeError):
            pass
        finally:
            unregister_active_client(client)
            with WS_CLIENTS_LOCK:
                WS_CLIENTS.discard(client)

    def _handle_ws_message(self, client, user, message: dict):
        if self._is_user_banned(user["id"]):
            client.send_text(json.dumps({
                "type": "error",
                "error": "Ezt a fiókot az admin kitiltotta.",
            }, ensure_ascii=False))
            client.close()
            return
        msg_type = message.get("type")

        if msg_type == "status":
            with closing(connect_db()) as db:
                db.execute("BEGIN IMMEDIATE")
                status = synchronize_roulette(db, user["id"])
                players = roulette_active_bets(db, status["roundId"])
                db.commit()
            client.send_text(json.dumps({
                "type": "status",
                "roundId": status["roundId"],
                "secondsRemaining": status["secondsRemaining"],
                "serverNowMs": status["serverNowMs"],
                "roundEndsAtMs": status["roundEndsAtMs"],
                "credits": status["credits"],
                "bet": status["bet"],
                "lastResult": status["lastResult"],
                "players": players,
                "betVersion": len(players),
            }, ensure_ascii=False))

        elif msg_type == "bet":
            round_id = message.get("roundId")
            amount = message.get("amount")
            bet_type = message.get("betType") or message.get("bet")
            bet_number = message.get("betNumber") if message.get("betNumber") is not None else message.get("number")
            if (
                type(round_id) is not int
                or type(amount) is not int
                or amount < 1
                or bet_type not in ("red", "black", "number", "low", "high")
                or (bet_type == "number" and (type(bet_number) is not int or not 0 <= bet_number <= 36))
            ):
                client.send_text(json.dumps({"type": "error", "error": "Érvénytelen rulettfogadás."}, ensure_ascii=False))
                return
            with closing(connect_db()) as db:
                db.execute("BEGIN IMMEDIATE")
                status = synchronize_roulette(db, user["id"])
                if round_id != status["roundId"]:
                    db.rollback()
                    client.send_text(json.dumps({"type": "error", "error": "Ez a perc már lezárult. Fogadj a következő körre."}, ensure_ascii=False))
                    return
                if status["bet"]:
                    db.rollback()
                    client.send_text(json.dumps({"type": "error", "error": "Erre a percre már van fogadásod."}, ensure_ascii=False))
                    return
                if amount > status["credits"]:
                    db.rollback()
                    client.send_text(json.dumps({"type": "error", "error": "Nincs elegendő zsetonod ehhez a téthez."}, ensure_ascii=False))
                    return
                db.execute(
                    "INSERT INTO roulette_bets (round_id, user_id, amount, bet_type, bet_number) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (round_id, user["id"], amount, bet_type, bet_number if bet_type == "number" else None),
                )
                charge_error = charge_credits(db, user["id"], amount)
                if charge_error:
                    db.rollback()
                    client.send_text(json.dumps({"type": "error", "error": charge_error}, ensure_ascii=False))
                    return
                players = roulette_active_bets(db, round_id)
                db.commit()
                updated = db.execute("SELECT credits FROM users WHERE id = ?", (user["id"],)).fetchone()
            client.send_text(json.dumps({
                "type": "bet_confirmed",
                "roundId": round_id,
                "credits": updated["credits"],
            }, ensure_ascii=False))
            broadcast_ws({
                "type": "bet_placed",
                "roundId": round_id,
                "serverNowMs": int(time.time() * 1000),
                "roundEndsAtMs": (round_id + 1) * 60_000,
                "players": players,
                "betVersion": len(players),
            })

    # ---- Poker WebSocket ----

    def _cashout_poker_stack(self, user_id, stack):
        if stack <= 0:
            return None
        with connect_db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE users SET credits = credits + ? "
                "WHERE id = ? AND credits + ? <= ?",
                (stack, user_id, stack, MAX_BALANCE),
            )
            if db.total_changes == 0:
                db.rollback()
                raise RuntimeError("A pókerasztal zsetonjait nem sikerült jóváírni.")
            credits = db.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()["credits"]
            db.commit()
        return credits

    def _handle_poker_ws(self):
        user = self._authenticate_ws_user()
        if not user:
            self._json(401, {"error": "Jelentkezz be a folytatáshoz."})
            return

        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key:
            self._json(400, {"error": "WebSocket kulcs hiányzik."})
            return

        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", ws_accept_key(key))
        self.end_headers()

        table_id, table = get_poker_table()
        table_ref = [table_id, table]

        client = WSClient(self, user["id"], user["username"], "poker")
        register_active_client(client)
        with WS_CLIENTS_LOCK:
            WS_CLIENTS.add(client)

        client_id = id(client)
        seat_idx = [None]

        def send_poker(message: dict):
            try:
                self._send_ws_frame(0x1, json.dumps(message, ensure_ascii=False).encode("utf-8"))
            except Exception:
                pass

        try:
            send_poker({"type": "credits", "credits": user["credits"]})
            table.register_client(client_id, None, send_poker)
            send_poker({"type": "state", **table._state_snapshot()})
            table.broadcast_state()

            while not client.closed:
                frame = self._read_ws_frame()
                if frame is None:
                    break
                opcode = frame["opcode"]
                if opcode == 0x8:
                    break
                elif opcode == 0x1:
                    try:
                        message = json.loads(frame["payload"].decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        continue
                    if not isinstance(message, dict):
                        send_poker({"type": "error", "error": "Hibás pókerüzenet."})
                        continue
                    self._handle_poker_message(
                        table_ref, seat_idx, user, message, send_poker, client_id
                    )
                elif opcode == 0x9:
                    self._send_ws_frame(0xA, frame["payload"])
        except (ConnectionError, OSError, BrokenPipeError):
            pass
        finally:
            unregister_active_client(client)
            table = table_ref[1]
            table.unregister_client(client_id)
            if (
                seat_idx[0] is not None and
                not table.has_client_for_seat(seat_idx[0])
            ):
                stack = table.leave_player(seat_idx[0])
                self._cashout_poker_stack(user["id"], stack)
                table.broadcast_state()
                table.maybe_start_hand()
            with WS_CLIENTS_LOCK:
                WS_CLIENTS.discard(client)

    def _handle_poker_message(self, table_ref, seat_idx, user, message: dict, send_poker, client_id):
        if self._is_user_banned(user["id"]):
            send_poker({"type": "error", "error": "Ezt a fiókot az admin kitiltotta."})
            return
        table = table_ref[1]
        msg_type = message.get("type")

        if msg_type == "join":
            buyin = message.get("buyin", 1000)
            preferred_seat = message.get("seat")
            if type(buyin) is not int or not PokerTable.MIN_BUYIN <= buyin <= PokerTable.MAX_BUYIN:
                send_poker({"type": "error", "error": "Érvénytelen belépő."})
                return
            selected_table = None
            selected_table_id = None
            new_seat = None
            is_existing_player = False
            credits_after_join = None

            with POKER_TABLES_LOCK:
                for candidate_id, candidate in POKER_TABLES.items():
                    existing_seat = candidate.find_player(user["id"])
                    if existing_seat is not None:
                        selected_table_id = candidate_id
                        selected_table = candidate
                        new_seat = existing_seat
                        is_existing_player = True
                        break

                if not is_existing_player:
                    with closing(connect_db()) as db:
                        db.execute("BEGIN IMMEDIATE")
                        account = db.execute(
                            "SELECT credits FROM users WHERE id = ?",
                            (user["id"],),
                        ).fetchone()
                        if not account or account["credits"] < buyin:
                            db.rollback()
                            send_poker({
                                "type": "error",
                                "error": "Nincs elegendő zsetonod a belépőhöz.",
                            })
                            return

                        charge_error = charge_credits(db, user["id"], buyin)
                        if charge_error:
                            db.rollback()
                            send_poker({"type": "error", "error": charge_error})
                            return
                        selected_table_id, selected_table = (
                            _poker_table_with_space_locked(table_ref[0])
                        )
                        new_seat = selected_table.join_player(
                            user["id"],
                            user["username"],
                            buyin,
                            preferred_seat,
                        )
                        if new_seat is None:
                            db.rollback()
                            send_poker({
                                "type": "error",
                                "error": "Az új asztalhoz nem sikerült csatlakozni.",
                            })
                            return

                        db.commit()
                        credits_after_join = account["credits"] - buyin

                if selected_table is not table_ref[1]:
                    table_ref[1].unregister_client(client_id)
                selected_table.register_client(client_id, new_seat, send_poker)
                table_ref[0] = selected_table_id
                table_ref[1] = selected_table
                seat_idx[0] = new_seat
                table = selected_table

            if credits_after_join is not None:
                send_poker({"type": "credits", "credits": credits_after_join})
            table.broadcast_state()
            table.maybe_start_hand()

        elif msg_type == "action":
            if seat_idx[0] is None:
                send_poker({"type": "error", "error": "Előbb ülj le az asztalhoz."})
                return
            action = message.get("action")
            amount = message.get("amount")
            if action not in ("fold", "call", "raise"):
                send_poker({"type": "error", "error": "Érvénytelen művelet."})
                return
            if not table.player_action(seat_idx[0], action, amount):
                send_poker({"type": "error", "error": "Ez a pókerlépés most nem érvényes."})
                return
            table.broadcast_state()

        elif msg_type == "sitin":
            if seat_idx[0] is None:
                return
            table.sit_in(seat_idx[0])
            table.broadcast_state()

        elif msg_type == "leave":
            if seat_idx[0] is not None:
                stack = table.leave_player(seat_idx[0])
                seat_idx[0] = None
                table.update_client_seat(client_id, None)
                credits = self._cashout_poker_stack(user["id"], stack)
                if credits is not None:
                    send_poker({"type": "credits", "credits": credits})
            table.broadcast_state()
            table.maybe_start_hand()
        else:
            send_poker({"type": "error", "error": "Ismeretlen pókerüzenet."})

    # ---- Blackjack WebSocket ----

    def _credit_blackjack_accounts(self, table, amounts):
        payouts = {user_id: amount for user_id, amount in amounts.items() if amount > 0}
        if not payouts:
            return
        balances = {}
        with connect_db() as db:
            db.execute("BEGIN IMMEDIATE")
            for user_id, amount in payouts.items():
                update = db.execute(
                    "UPDATE users SET credits = credits + ? "
                    "WHERE id = ? AND credits + ? <= ?",
                    (amount, user_id, amount, MAX_BALANCE),
                )
                if update.rowcount != 1:
                    db.rollback()
                    raise RuntimeError("A Blackjack-kifizetést nem sikerült jóváírni.")
                row = db.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()
                if not row:
                    db.rollback()
                    raise RuntimeError("A Blackjack-játékos fiókja nem található.")
                balances[user_id] = row["credits"]
            db.commit()
        for user_id, credits in balances.items():
            table.send_credits(user_id, credits)
        return balances

    def _finish_blackjack_payouts(self, table, payouts):
        if not payouts:
            return
        try:
            self._credit_blackjack_accounts(table, payouts)
        except (RuntimeError, sqlite3.Error) as error:
            print(f"Blackjack automatikus kifizetési hiba: {error}")

    def _handle_blackjack_ws(self):
        user = self._authenticate_ws_user()
        if not user:
            self._json(401, {"error": "Jelentkezz be a folytatáshoz."})
            return

        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key:
            self._json(400, {"error": "WebSocket kulcs hiányzik."})
            return

        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", ws_accept_key(key))
        self.end_headers()

        client = WSClient(self, user["id"], user["username"], "blackjack")
        register_active_client(client)
        client_id = id(client)
        with WS_CLIENTS_LOCK:
            WS_CLIENTS.add(client)

        def send_blackjack(message):
            self._send_ws_frame(0x1, json.dumps(message, ensure_ascii=False).encode("utf-8"))

        _, table, seat_idx = join_blackjack_table(
            user["id"], user["username"], client_id, send_blackjack
        )
        if seat_idx is None:
            send_blackjack({"type": "error", "error": "A Blackjack-asztal megtelt."})
            client.close()
            unregister_active_client(client)
            with WS_CLIENTS_LOCK:
                WS_CLIENTS.discard(client)
            return

        table.set_payout_callback(
            lambda payouts: self._finish_blackjack_payouts(table, payouts)
        )
        table.start_betting_window()
        with connect_db() as db:
            balance_row = db.execute("SELECT credits FROM users WHERE id = ?", (user["id"],)).fetchone()
        send_blackjack({"type": "credits", "credits": balance_row["credits"]})
        table.broadcast_state()

        try:
            while not client.closed:
                frame = self._read_ws_frame()
                if frame is None:
                    break
                opcode = frame["opcode"]
                if opcode == 0x8:
                    break
                if opcode == 0x1:
                    try:
                        message = json.loads(frame["payload"].decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        send_blackjack({"type": "error", "error": "Hibás Blackjack-üzenet."})
                        continue
                    if not isinstance(message, dict):
                        send_blackjack({"type": "error", "error": "Hibás Blackjack-üzenet."})
                        continue
                    if self._handle_blackjack_message(
                            table, seat_idx, user, message, send_blackjack, client_id):
                        break
                elif opcode == 0x9:
                    self._send_ws_frame(0xA, frame["payload"])
        except (ConnectionError, OSError, BrokenPipeError):
            pass
        finally:
            unregister_active_client(client)
            payouts, refund = table.disconnect(user["id"], client_id)
            try:
                self._credit_blackjack_accounts(
                    table,
                    {**payouts, **({user["id"]: refund} if refund else {})},
                )
            except (RuntimeError, sqlite3.Error) as error:
                print(f"Blackjack kifizetési hiba: {error}")
                send_blackjack({"type": "error", "error": "A Blackjack-kifizetés nem sikerült."})
            table.broadcast_state()
            with WS_CLIENTS_LOCK:
                WS_CLIENTS.discard(client)

    def _handle_blackjack_message(self, table, seat_idx, user, message, send_blackjack, client_id):
        if self._is_user_banned(user["id"]):
            send_blackjack({"type": "error", "error": "Ezt a fiókot az admin kitiltotta."})
            return True
        msg_type = message.get("type")
        if msg_type == "leave":
            payouts, refund = table.disconnect(user["id"], client_id)
            amounts = dict(payouts)
            if refund:
                amounts[user["id"]] = amounts.get(user["id"], 0) + refund
            try:
                balances = self._credit_blackjack_accounts(table, amounts)
            except (RuntimeError, sqlite3.Error) as error:
                print(f"Blackjack kifizetési hiba: {error}")
                send_blackjack({"type": "error", "error": "A Blackjack-kifizetés nem sikerült."})
                return False
            if user["id"] not in balances:
                with connect_db() as db:
                    row = db.execute("SELECT credits FROM users WHERE id = ?", (user["id"],)).fetchone()
                if row:
                    send_blackjack({"type": "credits", "credits": row["credits"]})
            else:
                send_blackjack({"type": "credits", "credits": balances[user["id"]]})
            table.broadcast_state()
            send_blackjack({"type": "left"})
            return True

        if msg_type == "bet":
            amount = message.get("amount")
            if type(amount) is not int or not 1 <= amount <= MAX_BALANCE:
                send_blackjack({"type": "error", "error": "Adj meg legalább 1 zsetonos, egész számú tétet."})
                return
            with connect_db() as db:
                db.execute("BEGIN IMMEDIATE")
                account = db.execute("SELECT credits FROM users WHERE id = ?", (user["id"],)).fetchone()
                if not account or account["credits"] < amount:
                    db.rollback()
                    send_blackjack({"type": "error", "error": "Nincs elegendő zsetonod ehhez a téthez."})
                    return
                charge_error = charge_credits(db, user["id"], amount)
                if charge_error:
                    db.rollback()
                    send_blackjack({"type": "error", "error": charge_error})
                    return
                if not table.place_bet(seat_idx, amount):
                    db.rollback()
                    send_blackjack({"type": "error", "error": "Most nem tudsz tétet tenni."})
                    return
                updated = db.execute("SELECT credits FROM users WHERE id = ?", (user["id"],)).fetchone()
                db.commit()
            send_blackjack({"type": "credits", "credits": updated["credits"]})
            table.broadcast_state()
            return False

        if msg_type == "deal":
            send_blackjack({"type": "error", "error": "Az osztás automatikus; várd meg a fogadási idő végét."})
            return False
        if msg_type == "hit":
            payouts = table.hit(seat_idx)
        elif msg_type == "stand":
            payouts = table.stand(seat_idx)
        else:
            send_blackjack({"type": "error", "error": "Ismeretlen Blackjack-művelet."})
            return False

        if payouts is False:
            send_blackjack({"type": "error", "error": "Ez a művelet most nem elérhető."})
            return False
        if isinstance(payouts, dict):
            try:
                self._credit_blackjack_accounts(table, payouts)
            except (RuntimeError, sqlite3.Error) as error:
                print(f"Blackjack kifizetési hiba: {error}")
                send_blackjack({"type": "error", "error": "A Blackjack-kifizetés nem sikerült."})
        table.broadcast_state()
        return False

    def log_message(self, format_string, *args):
        if self.path.startswith("/api/auth/"):
            return
        super().log_message(format_string, *args)


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Z Casino webserver")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    init_db()
    # Start real-time roulette broadcaster thread
    broadcaster = threading.Thread(target=roulette_broadcaster, daemon=True)
    broadcaster.start()
    server = ThreadingHTTPServer((args.host, args.port), CasinoHandler)
    print(f"Z Casino elérhető: http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nA kaszinószerver leáll.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
