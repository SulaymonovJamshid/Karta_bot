"""
Durak - Telegram Mini App (aiohttp + aiogram 3)
  * Guruhda /durak -> «Qo'shilish» tugmasi -> Mini App ichida stol ochiladi
  * Real vaqt: WebSocket. Har kim faqat o'z kartalarini ko'radi.
  * Reyting: g'alaba +15, durak -25 (SQLite)

Muhit o'zgaruvchilari:
  BOT_TOKEN       - BotFather tokeni
  WEBAPP_URL      - ochiq HTTPS manzil (masalan https://xxx.trycloudflare.com)
  PORT            - (ixtiyoriy) default 8080
  APP_SHORT_NAME  - (ixtiyoriy) /newapp bilan yaratgan bo'lsangiz short name
  DEV=1           - (ixtiyoriy) brauzerda sinash: WEBAPP_URL/?dev=1  va ?dev=2
"""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import random
import psycopg2
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web, WSMsgType
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup,
                           MenuButtonWebApp, Message, WebAppInfo)

TOKEN = os.environ.get("BOT_TOKEN", "9029383643:AAHuOTxtWYYT3JTkxqS8y1fSokeVU86RPr4")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://karta-bot-suyn.onrender.com").rstrip("/")
PORT = int(os.environ.get("PORT", 8080))
APP_SHORT = os.environ.get("APP_SHORT_NAME", "durak")
DEV = os.environ.get("DEV") == "1"

START_RATING, WIN_POINTS, LOSE_POINTS = 1000, 15, 25
SUITS = ["♥", "♠", "♦", "♣"]          # tapon, qarg'a, kirpich, chilik
RANK_LABEL = {6: "6", 7: "7", 8: "8", 9: "9", 10: "10", 11: "V", 12: "D", 13: "K", 14: "T"}

logging.basicConfig(level=logging.INFO)
BOT: Bot = None
BOT_USERNAME = ""

# ------------------------------------------------------------------ BAZA
# ==================== BAZA ====================
DATABASE_URL = os.environ.get("DATABASE_URL")
_db = None

def get_db():
    global _db
    if _db is None or _db.closed != 0:
        _db = psycopg2.connect(DATABASE_URL)
        _db.autocommit = True
    return _db

with get_db().cursor() as cur:
    cur.execute("""CREATE TABLE IF NOT EXISTS users(
        id BIGINT PRIMARY KEY, name TEXT, rating INTEGER DEFAULT 1000,
        wins INTEGER DEFAULT 0, losses INTEGER DEFAULT 0)""")

def ensure_user(uid, name):
    with get_db().cursor() as cur:
        cur.execute("INSERT INTO users(id,name,rating) VALUES(%s,%s,%s) ON CONFLICT (id) DO NOTHING", (uid, name, START_RATING))
        cur.execute("UPDATE users SET name=%s WHERE id=%s", (name, uid))

def user_row(uid):
    with get_db().cursor() as cur:
        cur.execute("SELECT name,rating,wins,losses FROM users WHERE id=%s", (uid,))
        return cur.fetchone()

def rating(uid):
    r = user_row(uid)
    return r[1] if r else START_RATING

def change_rating(uid, delta, win):
    col = "wins" if win else "losses"
    with get_db().cursor() as cur:
        cur.execute(f"UPDATE users SET rating=GREATEST(0,rating+%s), {col}={col}+1 WHERE id=%s", (delta, uid))




# ------------------------------------------------------------------ KARTALAR
def rank(c): return 6 + c // 4
def suit(c): return c % 4
def label(c): return f"{RANK_LABEL[rank(c)]}{SUITS[suit(c)]}"


def beats(att, dfn, trump):
    if suit(att) == suit(dfn) and rank(dfn) > rank(att):
        return True
    return suit(dfn) == trump and suit(att) != trump


# ------------------------------------------------------------------ O'YIN
class Game:
    def __init__(self, gid, chat_id=None):
        self.id, self.chat_id, self.group_msg = gid, chat_id, None
        self.maxp = 4
        self.host = None
        self.created = time.time()
        self.players, self.names = [], {}
        self.started = self.finished = self.cancelled = False
        self.deck, self.trump, self.trump_card = [], 0, 0
        self.hands, self.table = {}, []
        self.attacker = self.defender = None
        self.passed, self.taking, self.max_cards = set(), False, 6
        self.out, self.sel, self.log, self.result = [], None, [], None

    # ---- yordamchilar
    def active(self): return [p for p in self.players if p not in self.out]

    def nxt(self, p):
        i = self.players.index(p)
        for k in range(1, len(self.players) + 1):
            q = self.players[(i + k) % len(self.players)]
            if q not in self.out:
                return q

    def attackers(self): return [p for p in self.active() if p != self.defender]
    def uncovered(self): return [i for i, pr in enumerate(self.table) if pr[1] is None]

    def target(self):
        unc = self.uncovered()
        if not unc:
            return None
        return self.sel if self.sel in unc else unc[0]

    def new_round(self):
        self.table, self.passed, self.taking, self.sel = [], set(), False, None
        self.defender = self.nxt(self.attacker)
        self.max_cards = min(6, len(self.hands[self.defender]))

    def start(self):
        deck = list(range(36))
        random.shuffle(deck)
        self.deck, self.trump_card = deck, deck[0]
        self.trump = suit(deck[0])
        for p in self.players:
            self.hands[p] = [deck.pop() for _ in range(6)]
        best = None
        for p in self.players:
            for c in self.hands[p]:
                if suit(c) == self.trump and (best is None or rank(c) < best[0]):
                    best = (rank(c), p)
        self.attacker = best[1] if best else random.choice(self.players)
        self.started = True
        self.new_round()
        self.log.append(f"O'yin boshlandi! {self.names[self.attacker]} birinchi yuradi")

    # ---- qoidalar
    def can_add(self, p):
        if p == self.defender or p in self.out or not self.hands.get(p):
            return False
        if len(self.table) >= self.max_cards:
            return False
        if not self.table:
            return p == self.attacker
        if not self.taking and len(self.uncovered()) + 1 > len(self.hands[self.defender]):
            return False
        ranks = {rank(c) for pr in self.table for c in pr if c is not None}
        return any(rank(c) in ranks for c in self.hands[p])

    def can_pass(self, u):
        return (self.started and not self.finished and u not in self.out
                and u != self.defender and bool(self.table) and u not in self.passed
                and (not self.uncovered() or self.taking))

    def playable(self, u):
        if not self.started or self.finished or u in self.out or u not in self.hands:
            return []
        h = self.hands[u]
        if u == self.defender:
            t = self.target()
            if self.taking or t is None:
                return []
            return [c for c in h if beats(self.table[t][0], c, self.trump)]
        if not self.can_add(u):
            return []
        if not self.table:
            return list(h)
        ranks = {rank(c) for pr in self.table for c in pr if c is not None}
        return [c for c in h if rank(c) in ranks]

    def progress(self):
        if not self.table or (self.uncovered() and not self.taking):
            return
        if not [p for p in self.attackers() if p not in self.passed and self.can_add(p)]:
            self.end_round()

    def end_round(self):
        d, a = self.defender, self.attacker
        if self.taking:
            for pr in self.table:
                self.hands[d] += [c for c in pr if c is not None]
            self.log.append(f"🤲 {self.names[d]} kartalarni oldi")
        else:
            self.log.append("✅ Bito")
        self.table = []
        i = self.players.index(a)
        rotated = self.players[i:] + self.players[:i]
        order = [p for p in rotated if p not in self.out and p != d]
        if d not in self.out:
            order.append(d)
        for p in order:
            while len(self.hands[p]) < 6 and self.deck:
                self.hands[p].append(self.deck.pop())
        for p in self.active():
            if not self.hands[p] and not self.deck:
                self.out.append(p)
                self.log.append(f"🏁 {self.names[p]} o'yindan chiqdi")
        act = self.active()
        if len(act) <= 1:
            self.finish(act)
            return
        self.attacker = self.nxt(d) if (self.taking or d in self.out) else d
        self.new_round()
        self.log.append(f"⚔️ {self.names[self.attacker]} hujum qiladi")

    def finish(self, act, forced=None):
        self.finished = True
        durak = forced if forced is not None else (act[0] if act else None)
        delta = {}
        if durak is not None:
            for p in self.players:
                if p == durak:
                    change_rating(p, -LOSE_POINTS, False); delta[p] = -LOSE_POINTS
                else:
                    change_rating(p, WIN_POINTS, True); delta[p] = WIN_POINTS
        self.result = {"durak": durak,
                       "delta": {str(p): delta.get(p, 0) for p in self.players},
                       "rating": {str(p): rating(p) for p in self.players}}

    # ---- harakatlar: c=karta, s=nishon tanlash, t=olaman, p=bito
    def act(self, u, kind, arg):
        if u in self.out:
            return "Siz o'yindan chiqib bo'lgansiz"
        if kind == "s":
            if u != self.defender or arg not in self.uncovered():
                return "Bu kartani tanlab bo'lmaydi"
            self.sel = arg
            return None
        if kind == "t":
            if u != self.defender or self.taking or not self.uncovered():
                return "Hozir olib bo'lmaydi"
            self.taking = True
            self.passed.clear()
            self.log.append(f"{self.names[u]}: «Olaman»")
            self.progress()
            return None
        if kind == "p":
            if not self.can_pass(u):
                return "Hozir «Bito» deb bo'lmaydi"
            self.passed.add(u)
            self.progress()
            return None
        c = arg
        if c not in self.hands[u]:
            return "Bu karta sizda yo'q"
        if u == self.defender:
            if self.taking:
                return "Siz kartalarni olishni tanladingiz"
            t = self.target()
            if t is None:
                return "Hozir yopadigan karta yo'q"
            if not beats(self.table[t][0], c, self.trump):
                return "Bu karta urmaydi!"
            self.hands[u].remove(c)
            self.table[t][1] = c
            self.sel = None
            self.log.append(f"🛡 {self.names[u]}: {label(self.table[t][0])} ← {label(c)}")
            self.progress()
            return None
        if not self.table and u != self.attacker:
            return "Birinchi bo'lib faqat asosiy hujumchi yuradi"
        if c not in self.playable(u):
            return "Bu kartani tashlab bo'lmaydi (stolda bunday martaba yo'q yoki limit)"
        self.hands[u].remove(c)
        self.table.append([c, None])
        self.passed.clear()
        self.log.append(f"⚔️ {self.names[u]}: {label(c)}")
        self.progress()
        return None

    def view(self, u):
        pl = [{"id": p, "name": self.names[p], "rating": rating(p),
               "n": len(self.hands.get(p, [])), "out": p in self.out} for p in self.players]
        hand = sorted(self.hands.get(u, []), key=lambda c: (suit(c) == self.trump, suit(c), rank(c)))
        return {"t": "state", "id": self.id, "max": self.maxp, "host": self.host, "me": u,
                "started": self.started, "finished": self.finished, "result": self.result,
                "players": pl, "trump": self.trump, "trumpCard": self.trump_card,
                "deck": len(self.deck), "table": self.table, "attacker": self.attacker,
                "defender": self.defender, "taking": self.taking, "target": self.target(),
                "unc": len(self.uncovered()), "hand": hand, "playable": self.playable(u),
                "passed": u in self.passed, "canPass": self.can_pass(u),
                "log": self.log[-4:], "link": table_link(self.id)}


games, user_game, conns, profiles = {}, {}, {}, {}
_ids = [0]


def new_id():
    _ids[0] += 1
    return _ids[0]


def table_link(gid):
    base = f"https://t.me/{BOT_USERNAME}" + (f"/{APP_SHORT}" if APP_SHORT else "")
    return f"{base}?startapp=t{gid}"


def cleanup(g):
    games.pop(g.id, None)
    for p in g.players:
        if user_game.get(p) == g.id:
            user_game.pop(p, None)


# ------------------------------------------------------------------ GURUHDAGI XABAR
def group_text(g):
    names = ", ".join(html.escape(g.names[p]) for p in g.players) or "hali hech kim yo'q"
    if g.cancelled:
        return f"🃏 Stol #{g.id} bekor qilindi."
    if g.finished and g.result:
        d = g.result["durak"]
        if d is None:
            return f"🃏 Stol #{g.id}: durrang 🤝"
        lines = [f"🃏 <b>Stol #{g.id} tugadi</b>", f"🤡 Durak: <b>{html.escape(g.names[d])}</b>", ""]
        for p in g.players:
            lines.append(f"{html.escape(g.names[p])}: {g.result['delta'][str(p)]:+d} → ⭐{g.result['rating'][str(p)]}")
        return "\n".join(lines)
    st = "O'yin ketmoqda" if g.started else "O'yinchilar kutilmoqda"
    return f"🃏 <b>Durak — stol #{g.id}</b>\n{st} ({len(g.players)}/{g.maxp})\n👥 {names}"


async def sync_group(g):
    if not g.chat_id or not g.group_msg:
        return
    kb = None
    if not (g.finished or g.cancelled):
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="▶️ Qo'shilish" if not g.started else "👀 Stolga kirish", url=table_link(g.id))]])
    try:
        await BOT.edit_message_text(group_text(g), chat_id=g.chat_id, message_id=g.group_msg, reply_markup=kb)
    except TelegramBadRequest:
        pass


# ------------------------------------------------------------------ WEBSOCKET
def check_init(init):
    data = dict(parse_qsl(init, keep_blank_values=True))
    h = data.pop("hash", None)
    s = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    ok = h and hmac.compare_digest(hmac.new(secret, s.encode(), hashlib.sha256).hexdigest(), h)
    if not ok or time.time() - int(data.get("auth_date", 0)) > 86400:
        return None
    return json.loads(data["user"])


async def send(uid, obj):
    for ws in list(conns.get(uid, ())):
        try:
            await ws.send_json(obj)
        except Exception:
            pass


async def push(g):
    for p in g.players:
        await send(p, g.view(p))


async def send_lobby(ws):
    tables = [{"id": g.id, "n": len(g.players), "max": g.maxp,
               "players": [g.names[p] for p in g.players]}
              for g in games.values() if not g.started and len(g.players) < g.maxp]
    await ws.send_json({"t": "lobby", "tables": tables})


async def err(ws, msg, fatal=False):
    await ws.send_json({"t": "err", "m": msg, "fatal": fatal})


async def join(uid, g, ws):
    if not g or g.started or g.finished or g.cancelled:
        await err(ws, "Stol topilmadi yoki o'yin allaqachon boshlangan")
        return await send_lobby(ws)
    if uid in g.players:
        return await ws.send_json(g.view(uid))
    if len(g.players) >= g.maxp:
        await err(ws, "Stol to'lgan")
        return await send_lobby(ws)
    g.players.append(uid)
    g.names[uid] = profiles[uid]
    user_game[uid] = g.id
    if g.host is None:
        g.host = uid
    await push(g)
    await sync_group(g)


async def cancel_table(g):
    g.cancelled = True
    players = list(g.players)
    cleanup(g)
    for p in players:
        await send(p, {"t": "gone", "w": "Stol bekor qilindi"})
        for ws in list(conns.get(p, ())):
            await send_lobby(ws)
    await sync_group(g)



async def on_auth(ws, d):
    user = None
    if d.get("initData"):
        user = check_init(d["initData"])
    elif DEV and d.get("dev"):
        user = {"id": int(d["dev"]), "first_name": f"Dev{d['dev']}"}
    if not user:
        await err(ws, "Avtorizatsiya xatosi. Ilovani Telegram ichida oching.", True)
        return None
    uid = user["id"]
    name = (f"{user.get('first_name', '')} {user.get('last_name', '')}").strip() or user.get("username") or str(uid)
    ensure_user(uid, name)
    profiles[uid] = name
    conns.setdefault(uid, set()).add(ws)
    n, r, w, l = user_row(uid)
    await ws.send_json({"t": "hello", "me": {"id": uid, "name": n, "rating": r, "wins": w, "losses": l}})
    g = games.get(user_game.get(uid))
    if g:
        await ws.send_json(g.view(uid))
    elif d.get("table"):
        await join(uid, games.get(int(d["table"])), ws)
    else:
        await send_lobby(ws)
    return uid


async def on_msg(uid, ws, d):
    t = d.get("t")
    g = games.get(user_game.get(uid))
    if t == "lobby":
        return await (ws.send_json(g.view(uid)) if g else send_lobby(ws))
    if t == "create":
        if g:
            return await ws.send_json(g.view(uid))
        ng = Game(new_id())
        games[ng.id] = ng
        return await join(uid, ng, ws)
    if t == "join":
        if g:
            return await ws.send_json(g.view(uid))
        return await join(uid, games.get(int(d.get("id", 0))), ws)
    if not g:
        return await send_lobby(ws)
    if t == "leave":
        if not g.started:
            g.players.remove(uid)
            user_game.pop(uid, None)
            if not g.players:
                await cancel_table(g)
            else:
                if g.host == uid:
                    g.host = g.players[0]
                await push(g)
                await sync_group(g)
            return await send_lobby(ws)
        if not g.finished:
            g.log.append(f"{g.names[uid]} o'yinni tark etdi")
            g.finish([], forced=uid)
            await push(g)
            await sync_group(g)
            cleanup(g)
        return
    if t == "start":
        if g.started or uid != g.host or len(g.players) < 2:
            return await err(ws, "Boshlash uchun kamida 2 o'yinchi kerak (faqat boshlovchi boshlaydi)")
        random.shuffle(g.players)
        g.start()
        await push(g)
        return await sync_group(g)
    kind = {"card": "c", "sel": "s", "take": "t", "pass": "p"}.get(t)
    if kind and g.started and not g.finished:
        e = g.act(uid, kind, int(d.get("v", 0)))
        if e:
            return await err(ws, e)
        await push(g)
        if g.finished:
            await sync_group(g)
            cleanup(g)


async def ws_handler(req):
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(req)
    uid = None
    async for msg in ws:
        if msg.type != WSMsgType.TEXT:
            continue
        try:
            d = json.loads(msg.data)
            if d.get("t") == "auth":
                uid = await on_auth(ws, d)
            elif uid is not None:
                await on_msg(uid, ws, d)
        except Exception:
            logging.exception("ws xatolik")
    if uid is not None:
        conns.get(uid, set()).discard(ws)
    return ws


async def index(req):
    return web.FileResponse(Path(__file__).with_name("index.html"), headers={"Cache-Control": "no-store"})


async def janitor():
    while True:
        await asyncio.sleep(60)
        for g in list(games.values()):
            if not g.started and time.time() - g.created > 900:
                await cancel_table(g)


# ------------------------------------------------------------------ BOT
dp = Dispatcher()


def open_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🃏 O'ynash", web_app=WebAppInfo(url=WEBAPP_URL))]])


@dp.message(CommandStart())
async def cmd_start(m: Message):
    ensure_user(m.from_user.id, m.from_user.full_name)
    if m.chat.type == ChatType.PRIVATE:
        await m.answer("🃏 <b>Durak</b>\n\nGuruhda /durak yozing — do'stlaringiz «Qo'shilish» tugmasini bosib "
                       "stolga kiradi (2–4 kishi). Yoki shu yerdan o'zingiz o'ynang 👇\n\n"
                       f"⭐ Reytingingiz: {rating(m.from_user.id)}", reply_markup=open_kb())


@dp.message(Command("durak", "newgame"))
async def cmd_durak(m: Message):
    if m.chat.type == ChatType.PRIVATE:
        return await m.answer("Guruhda /durak yozing yoki pastdagi tugmani bosing 👇", reply_markup=open_kb())
    g = Game(new_id(), chat_id=m.chat.id)
    games[g.id] = g
    msg = await m.answer(group_text(g), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="▶️ Qo'shilish", url=table_link(g.id))]]))
    g.group_msg = msg.message_id


@dp.message(Command("reyting"))
async def cmd_rating(m: Message):
    ensure_user(m.from_user.id, m.from_user.full_name)
    n, r, w, l = user_row(m.from_user.id)
    await m.answer(f"👤 {html.escape(n)}\n⭐ Reyting: <b>{r}</b>\n🏆 G'alaba: {w}\n💀 Mag'lubiyat: {l}")


@dp.message(Command("top"))
async def cmd_top(m: Message):
    with get_db().cursor() as cur:
        cur.execute("SELECT name,rating,wins,losses FROM users ORDER BY rating DESC LIMIT 10")
        rows = cur.fetchall()
    await m.answer("🏆 <b>TOP-10</b>\n\n" + "\n".join(
        f"{i}. {html.escape(n)} — ⭐ {r} ({w}W/{l}L)" for i, (n, r, w, l) in enumerate(rows, 1)))



async def main():
    global BOT, BOT_USERNAME
    if not TOKEN or not WEBAPP_URL.startswith("https://") and not DEV:
        raise SystemExit("BOT_TOKEN va WEBAPP_URL (https://...) ni o'rnating")
    BOT = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    BOT_USERNAME = (await BOT.me()).username
    try:
        await BOT.set_chat_menu_button(menu_button=MenuButtonWebApp(text="🃏 Durak", web_app=WebAppInfo(url=WEBAPP_URL)))
    except Exception:
        logging.warning("Menu tugmasini o'rnatib bo'lmadi")
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/ws", ws_handler)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    logging.info("Server: http://localhost:%s  |  bot: @%s", PORT, BOT_USERNAME)
    asyncio.create_task(janitor())
    await dp.start_polling(BOT)


if __name__ == "__main__":
    asyncio.run(main())
