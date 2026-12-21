import asyncio
import logging
import os
import time
import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
FOREX_API_KEY = os.getenv("FOREX_API_KEY", "").strip()
INTERVAL = os.getenv("SCAN_INTERVAL", "1h").strip()
SCAN_SECONDS = int(os.getenv("SCAN_SECONDS", "300"))
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "3600"))

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN muhit o'zgaruvchisi ko'rsatilmagan!")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

PAIRS = ["XAU/USD", "EUR/USD", "GBP/USD", "USD/JPY"]
SUBSCRIBED_CHATS: set[int] = set()
LAST_SIGNAL_AT: dict[tuple[int, str], float] = {}
LAST_SIGNAL_SIDE: dict[str, str] = {}

menu = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🥇 XAU/USD"), KeyboardButton(text="💶 EUR/USD")],
        [KeyboardButton(text="💷 GBP/USD"), KeyboardButton(text="💴 USD/JPY")],
        [KeyboardButton(text="🔔 Avto-signal YOQISH"), KeyboardButton(text="🔕 Avto-signal O‘CHIRISH")],
        [KeyboardButton(text="ℹ️ Holat")],
    ],
    resize_keyboard=True,
)


async def fetch_candles(symbol: str, interval: str = INTERVAL, outputsize: int = 120) -> list[dict] | None:
    if not FOREX_API_KEY:
        return None
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": outputsize,
        "apikey": FOREX_API_KEY,
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(url, params=params) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
                values = data.get("values")
                if not isinstance(values, list) or len(values) < 60:
                    return None
                candles = []
                for row in reversed(values):
                    candles.append({
                        "datetime": row["datetime"],
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                    })
                return candles
    except Exception as exc:
        logging.warning("Candle fetch error (%s): %s", symbol, exc)
        return None


def ema(values: list[float], period: int) -> list[float]:
    k = 2 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(values: list[float], period: int = 14) -> float:
    gains, losses = [], []
    for i in range(1, len(values)):
        diff = values[i] - values[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    if len(gains) < period:
        return 50.0
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def atr(candles: list[dict], period: int = 14) -> float:
    trs = []
    for i in range(1, len(candles)):
        cur = candles[i]
        prev_close = candles[i - 1]["close"]
        tr = max(
            cur["high"] - cur["low"],
            abs(cur["high"] - prev_close),
            abs(cur["low"] - prev_close),
        )
        trs.append(tr)
    if not trs:
        return 0.0
    return sum(trs[-period:]) / min(len(trs), period)


def analyze_candles(symbol: str, candles: list[dict]) -> dict:
    closes = [c["close"] for c in candles]
    ema_fast = ema(closes, 20)
    ema_slow = ema(closes, 50)
    rsi_val = rsi(closes, 14)
    atr_val = atr(candles, 14)

    last_close = closes[-1]
    prev_fast, cur_fast = ema_fast[-2], ema_fast[-1]
    prev_slow, cur_slow = ema_slow[-2], ema_slow[-1]

    signal = "WAIT"
    reason = "Aniq kesishuv yoki momentum yo‘q"

    if cur_fast > cur_slow and (prev_fast <= prev_slow or last_close > cur_fast) and 45 <= rsi_val <= 72:
        signal = "BUY_SETUP"
        reason = f"EMA20 > EMA50, RSI={rsi_val:.1f}"
    elif cur_fast < cur_slow and (prev_fast >= prev_slow or last_close < cur_fast) and 28 <= rsi_val <= 55:
        signal = "SELL_SETUP"
        reason = f"EMA20 < EMA50, RSI={rsi_val:.1f}"

    sl_dist = atr_val * 1.5 if atr_val > 0 else last_close * 0.003
    tp_dist = sl_dist * 2.0

    if signal == "BUY_SETUP":
        sl = last_close - sl_dist
        tp = last_close + tp_dist
    elif signal == "SELL_SETUP":
        sl = last_close + sl_dist
        tp = last_close - tp_dist
    else:
        sl = tp = None

    decimals = 2 if "XAU" in symbol or "JPY" in symbol else 5
    return {
        "symbol": symbol,
        "time": candles[-1]["datetime"],
        "price": round(last_close, decimals),
        "signal": signal,
        "reason": reason,
        "rsi": round(rsi_val, 1),
        "sl": round(sl, decimals) if sl is not None else None,
        "tp": round(tp, decimals) if tp is not None else None,
    }


def format_signal_message(res: dict, auto: bool = False) -> str:
    prefix = "🚨 *AVTO-SIGNAL (SCANNER)*" if auto else "📊 *TEZKOR TAHLIL*"
    lines = [
        f"{prefix} — *{res['symbol']}* (`{INTERVAL}`)",
        f"• Narx: `{res['price']}` | Sham: `{res['time']}`",
        f"• Holat: *{res['signal']}* ({res['reason']})",
    ]
    if res["sl"] is not None and res["tp"] is not None:
        lines.append(f"• Taxminiy SL (1.5×ATR): `{res['sl']}` | TP (1:2): `{res['tp']}`")
    lines.append("⚠️ *Eslatma:* Bu avtomatik indikator signali; bozor yangiliklari va spreadni tekshiring.")
    return "\n".join(lines)


async def scanner_loop():
    await asyncio.sleep(5)
    while True:
        if SUBSCRIBED_CHATS and FOREX_API_KEY:
            for symbol in PAIRS:
                candles = await fetch_candles(symbol)
                if not candles:
                    continue
                res = analyze_candles(symbol, candles)
                sig = res["signal"]
                if sig == "WAIT":
                    continue

                prev_sig = LAST_SIGNAL_SIDE.get(symbol)
                now = time.time()
                LAST_SIGNAL_SIDE[symbol] = sig

                for chat_id in list(SUBSCRIBED_CHATS):
                    key = (chat_id, symbol)
                    last_at = LAST_SIGNAL_AT.get(key, 0.0)
                    if prev_sig != sig or (now - last_at) >= COOLDOWN_SECONDS:
                        try:
                            await bot.send_message(chat_id, format_signal_message(res, auto=True), parse_mode="Markdown")
                            LAST_SIGNAL_AT[key] = now
                        except Exception as exc:
                            logging.warning("Send error to %s: %s", chat_id, exc)
                await asyncio.sleep(2)
        await asyncio.sleep(SCAN_SECONDS)


@dp.message(Command("start"))
async def cmd_start(message: Message):
    SUBSCRIBED_CHATS.add(message.chat.id)
    await message.answer(
        "Forex avto-tahlil boti yoqildi. Real vaqtda signallar shu chatga keladi.",
        reply_markup=menu,
    )


@dp.message(F.text == "🔔 Avto-signal YOQISH")
async def enable_auto(message: Message):
    SUBSCRIBED_CHATS.add(message.chat.id)
    await message.answer("✅ Avtomatik signallar yoqildi.", reply_markup=menu)


@dp.message(F.text == "🔕 Avto-signal O‘CHIRISH")
async def disable_auto(message: Message):
    SUBSCRIBED_CHATS.discard(message.chat.id)
    await message.answer("🔕 Avtomatik signallar o‘chirildi.", reply_markup=menu)


@dp.message(F.text.in_(["🥇 XAU/USD", "💶 EUR/USD", "💷 GBP/USD", "💴 USD/JPY"]))
async def manual_pair(message: Message):
    symbol = message.text.split(" ", 1)[1]
    candles = await fetch_candles(symbol)
    if not candles:
        await message.answer(
            "⚠️ Candle ma’lumoti olinmadi. Render Environment’da `FOREX_API_KEY` (TwelveData) borligini va limit tugamaganini tekshiring."
        )
        return
    res = analyze_candles(symbol, candles)
    await message.answer(format_signal_message(res, auto=False), parse_mode="Markdown")


@dp.message(F.text == "ℹ️ Holat")
async def status_msg(message: Message):
    api_ok = "Ulangan" if FOREX_API_KEY else "Yo‘q"
    sub_ok = "Yoqilgan" if message.chat.id in SUBSCRIBED_CHATS else "O‘chirilgan"
    await message.answer(
        f"✅ Bot faol\n• API: *{api_ok}*\n• Timeframe: `{INTERVAL}`\n• Avto-signal: *{sub_ok}*",
        parse_mode="Markdown",
    )


async def main():
    asyncio.create_task(scanner_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
