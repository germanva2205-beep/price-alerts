#!/usr/bin/env python3
"""
alerts.py - оповещение в Telegram, когда цена подходит к уровню (порог по умолчанию 2%).
Уровни: (1) где за год торговали больше всего (профиль объёма по дневным свечам),
        (2) три самые крупные лимитки покупателей и продавцов в стакане (+-8%).
Данные: публичные API OKX (запасной Bybit), ключи бирж не нужны.
Секреты: TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID (переменные окружения, в коде их нет).
Скрипт ничего не покупает и не продаёт. Справочная информация, не инвестсовет.
Состояние (когда по какому уровню уже писали) хранится в state.json.
"""
import os, sys, json, math, time
import requests

DEFAULT_COINS = "BTC,ETH,SOL,XRP,BNB,TRX,LINK,DOGE,ADA,AVAX,LTC,BCH,AAVE,SUI"
COINS = [c.strip().upper() for c in os.environ.get("COINS", DEFAULT_COINS).split(",") if c.strip()]
THRESH = float(os.environ.get("THRESH_PCT", "2")) / 100.0
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
COOLDOWN = 24 * 3600          # по одному уровню не чаще раза в сутки
TEST = os.environ.get("TEST", "").strip().lower() == "true"
DRY = os.environ.get("DRY_RUN", "") == "1"

BOOK_RANGE = 0.08             # стакан в пределах +-8% от цены
WALL_BIN = 0.005              # корзина стакана 0.5%
VP_BIN = 0.01                 # корзина профиля объёма 1%
VP_DAYS = 365
TOP_N = 3
MIN_SEP = 3
HEADERS = {"User-Agent": "alerts-bot/1.0"}


def get(url, params=None):
    for _ in range(3):
        try:
            r = requests.get(url, params=params, timeout=30, headers=HEADERS)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(2)
    return None


# ---------- данные ----------
def okx_candles(coin):
    rows = {}
    after = ""
    for _ in range(8):
        p = {"instId": f"{coin}-USDT", "bar": "1Dutc", "limit": "100"}
        if after:
            p["after"] = after
        j = get("https://www.okx.com/api/v5/market/history-candles", p)
        if not j or j.get("code") != "0" or not j.get("data"):
            break
        for x in j["data"]:
            if x[8] == "1":
                qv = float(x[7]) if len(x) > 7 and x[7] else float(x[6])
                rows[int(x[0])] = dict(t=int(x[0]), o=float(x[1]), h=float(x[2]), l=float(x[3]), c=float(x[4]), qv=qv)
        after = j["data"][-1][0]
        if len(rows) >= VP_DAYS + 5:
            break
        time.sleep(0.2)
    return [rows[k] for k in sorted(rows)]


def bybit_candles(coin):
    rows = {}
    end = ""
    for _ in range(3):
        p = {"category": "spot", "symbol": f"{coin}USDT", "interval": "D", "limit": "200"}
        if end:
            p["end"] = end
        j = get("https://api.bybit.com/v5/market/kline", p)
        if not j or j.get("retCode") != 0 or not j["result"]["list"]:
            break
        for x in j["result"]["list"]:
            rows[int(x[0])] = dict(t=int(x[0]), o=float(x[1]), h=float(x[2]), l=float(x[3]), c=float(x[4]), qv=float(x[6]))
        end = str(int(j["result"]["list"][-1][0]) - 1)
        time.sleep(0.2)
    out = [rows[k] for k in sorted(rows)]
    return out[:-1] if out else out   # последняя свеча (сегодняшняя) не закрыта


def okx_book(coin):
    j = get("https://www.okx.com/api/v5/market/books", {"instId": f"{coin}-USDT", "sz": "400"})
    if not j or j.get("code") != "0" or not j.get("data"):
        return None
    d = j["data"][0]
    return dict(bids=[(float(x[0]), float(x[1])) for x in d["bids"]],
                asks=[(float(x[0]), float(x[1])) for x in d["asks"]])


def bybit_book(coin):
    j = get("https://api.bybit.com/v5/market/orderbook", {"category": "spot", "symbol": f"{coin}USDT", "limit": "200"})
    if not j or j.get("retCode") != 0:
        return None
    d = j["result"]
    return dict(bids=[(float(x[0]), float(x[1])) for x in d["b"]],
                asks=[(float(x[0]), float(x[1])) for x in d["a"]])


def load(coin):
    candles = okx_candles(coin)
    if len(candles) < 100:
        candles = bybit_candles(coin)
    book = okx_book(coin) or bybit_book(coin)
    return candles, book


# ---------- расчёты ----------
def rsi14(closes):
    if len(closes) < 16:
        return None
    g = l = 0.0
    for i in range(1, 15):
        d = closes[i] - closes[i - 1]
        g += max(d, 0)
        l += max(-d, 0)
    g /= 14
    l /= 14
    for i in range(15, len(closes)):
        d = closes[i] - closes[i - 1]
        g = (g * 13 + max(d, 0)) / 14
        l = (l * 13 + max(-d, 0)) / 14
    return 100.0 if l == 0 else 100 - 100 / (1 + g / l)


def pick(bins, step, price, n, side):
    lb = math.log(1 + step)
    cand = []
    for k, v in bins.items():
        px = math.exp((k + 0.5) * lb)
        if (side == "below" and px < price) or (side == "above" and px > price):
            cand.append((v, k, px))
    cand.sort(reverse=True)
    out = []
    for v, k, px in cand:
        if all(abs(k - k2) >= MIN_SEP for _, k2, _ in out):
            out.append((v, k, px))
        if len(out) == n:
            break
    return [(px, v, k) for v, k, px in out]


def vp_levels(coin, candles, price):
    lb = math.log(1 + VP_BIN)
    bins = {}
    for c in candles[-VP_DAYS:]:
        k0 = int(math.floor(math.log(c["l"]) / lb))
        k1 = int(math.floor(math.log(c["h"]) / lb))
        n = k1 - k0 + 1
        for k in range(k0, k1 + 1):
            bins[k] = bins.get(k, 0.0) + c["qv"] / n
    total = sum(bins.values())
    out = []
    for side in ("below", "above"):
        for px, v, k in pick(bins, VP_BIN, price, TOP_N, side):
            out.append(dict(kind="vp", side=side, px=px, strength=v / total, key=f"{coin}|vp|{k}"))
    return out


def wall_levels(coin, book, price):
    lb = math.log(1 + WALL_BIN)
    bids, asks = {}, {}
    for px, sz in book["bids"]:
        if abs(px / price - 1) <= BOOK_RANGE:
            k = int(math.floor(math.log(px) / lb))
            bids[k] = bids.get(k, 0.0) + px * sz
    for px, sz in book["asks"]:
        if abs(px / price - 1) <= BOOK_RANGE:
            k = int(math.floor(math.log(px) / lb))
            asks[k] = asks.get(k, 0.0) + px * sz
    out = []
    for side, d in (("below", bids), ("above", asks)):
        chosen = []
        for k, v in sorted(d.items(), key=lambda kv: kv[1], reverse=True):
            if all(abs(k - k2) >= 2 for k2, _ in chosen):
                chosen.append((k, v))
            if len(chosen) == TOP_N:
                break
        for k, v in chosen:
            out.append(dict(kind="wall", side=side, px=math.exp((k + 0.5) * lb), strength=v,
                            key=f"{coin}|wall|{side}|{k}"))
    return out


def analyse(coin):
    candles, book = load(coin)
    if len(candles) < 60 or not book or not book["bids"] or not book["asks"]:
        return None
    price = (book["bids"][0][0] + book["asks"][0][0]) / 2
    closes = [c["c"] for c in candles]
    levels = vp_levels(coin, candles, price) + wall_levels(coin, book, price)
    for L in levels:
        L["dist"] = L["px"] / price - 1
    return dict(coin=coin, price=price, rsi=rsi14(closes),
                wk=(price / closes[-7] - 1) * 100 if len(closes) >= 7 else 0.0,
                dd90=(price / max(c["h"] for c in candles[-90:]) - 1) * 100,
                levels=levels)


# ---------- вывод ----------
def fp(x):
    if x >= 100:
        return f"{x:,.0f}".replace(",", " ")
    if x >= 1:
        return f"{x:,.2f}".replace(",", " ")
    return f"{x:.5f}"


def fm(x):
    return f"${x / 1e6:.1f} млн" if x >= 1e6 else f"${x / 1e3:.0f} тыс"


def describe(L):
    if L["kind"] == "vp":
        return f"зона, где за год торговали больше всего ({L['strength'] * 100:.1f}% объёма)"
    who = "покупателей" if L["side"] == "below" else "продавцов"
    return f"крупная лимитка {who} в стакане ({fm(L['strength'])})"


def level_line(L):
    where = "ниже цены" if L["side"] == "below" else "выше цены"
    arrow = "▼" if L["side"] == "below" else "▲"
    return f"{arrow} {where} на {abs(L['dist']) * 100:.1f}%: {fp(L['px'])} - {describe(L)}"


def ctx_line(r):
    s = f"RSI(1д): {r['rsi']:.0f}" if r["rsi"] is not None else "RSI: нет"
    if r["rsi"] is not None and r["rsi"] < 30:
        s += " (ниже 30)"
    return f"{s} | за 7 дн: {r['wk']:+.1f}% | от 90-дн. максимума: {r['dd90']:+.0f}%"


def send_telegram(text):
    if DRY:
        print("[DRY_RUN] сообщение не отправлено, но считается отправленным")
        return True
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("Telegram не настроен (нет TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
        return False
    ok = True
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        if len(cur) + len(block) + 2 > 3800:
            chunks.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + block
    if cur:
        chunks.append(cur)
    for ch in chunks:
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                              json={"chat_id": chat, "text": ch}, timeout=30)
            print("Telegram:", r.status_code)
            ok = ok and r.status_code == 200
        except Exception as e:
            print("Telegram ошибка:", e)
            ok = False
    return ok


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {}


def save_state(state):
    now = time.time()
    state = {k: v for k, v in state.items() if now - v < 3 * 86400}
    json.dump(state, open(STATE_FILE, "w"), indent=1, sort_keys=True)


def main():
    results = []
    for coin in COINS:
        try:
            r = analyse(coin)
        except Exception as e:
            print(f"{coin}: ошибка {e}")
            r = None
        if r is None:
            print(f"{coin}: нет данных")
        else:
            results.append(r)
            near = min(r["levels"], key=lambda L: abs(L["dist"])) if r["levels"] else None
            print(f"{coin} {fp(r['price'])}: ближайший уровень " + (level_line(near) if near else "нет"))
        time.sleep(0.2)
    if not results:
        print("Не удалось получить данные ни по одной монете")
        sys.exit(1)

    if TEST:
        blocks = ["Тест: бот работает. Для каждой монеты показан ближайший уровень (порог не учитывается)."]
        for r in results:
            near = min(r["levels"], key=lambda L: abs(L["dist"]))
            blocks.append(f"{r['coin']}  {fp(r['price'])}\n  {level_line(near)}\n  {ctx_line(r)}")
        send_telegram("\n\n".join(blocks))
        return

    state = load_state()
    now = time.time()
    alerts = []
    for r in results:
        near = sorted([L for L in r["levels"] if abs(L["dist"]) <= THRESH], key=lambda L: abs(L["dist"]))
        chosen = next((L for L in near if now - state.get(L["key"], 0) >= COOLDOWN), None)
        if chosen:
            alerts.append((r, chosen, [L for L in near if L is not chosen]))
    if not alerts:
        print("Оповещений нет")
        save_state(state)
        return
    blocks = []
    for r, L, others in alerts:
        lines = [f"🔔 {r['coin']}  {fp(r['price'])}", f"  {level_line(L)}"]
        for o in others[:2]:
            lines.append(f"  ещё рядом: {level_line(o)}")
        lines.append(f"  {ctx_line(r)}")
        blocks.append("\n".join(lines))
    blocks.append("Справочная информация, не рекомендация. Решение о покупке или продаже за вами.")
    if send_telegram("\n\n".join(blocks)):
        for r, L, others in alerts:
            for x in [L] + others:
                state[x["key"]] = now
    save_state(state)


if __name__ == "__main__":
    main()
