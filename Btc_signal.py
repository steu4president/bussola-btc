#!/usr/bin/env python3
"""
Bussola BTC — segnale automatico di acquisto/vendita/attesa, con notifica push.

Scarica i prezzi BTC/USD da CoinGecko (API pubblica, nessuna chiave richiesta),
calcola SMA 20/50 e RSI 14, e — se richiesto — invia una notifica push al
telefono via ntfy.sh quando il segnale CAMBIA rispetto all'ultima esecuzione.

Uso base:
    python3 btc_signal.py                          # stampa il segnale attuale
    python3 btc_signal.py --log                     # + appende a signal_log.csv
    python3 btc_signal.py --notify --topic TUO-TOPIC  # + notifica il telefono se il segnale è cambiato
    python3 btc_signal.py --interval daily           # usa chiusure giornaliere invece che orarie

Per il "tempo reale" (notifiche sul telefono), vedi le istruzioni di
setup ntfy.sh e di scheduling in fondo a questo file.
"""

import argparse
import csv
import datetime
import json
import os
import urllib.request
import urllib.error
import urllib.parse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(SCRIPT_DIR, "signal_log.csv")
STATE_FILE = os.path.join(SCRIPT_DIR, "signal_state.json")

COINGECKO_URL = (
    "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart"
    "?vs_currency=usd&days={days}&interval={interval}"
)


def fetch_prices(interval="hourly", days=None):
    """Scarica i prezzi BTC/USD da CoinGecko.

    interval="hourly": dati orari (default per reattività quasi in tempo reale).
    interval="daily":  dati giornalieri (per un segnale più lento/stabile).
    """
    if days is None:
        days = 8 if interval == "hourly" else 120

    url = COINGECKO_URL.format(days=days, interval=interval)
    req = urllib.request.Request(url, headers={"User-Agent": "bussola-btc/1.1"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise SystemExit(f"Errore HTTP da CoinGecko ({e.code}): {e.reason}")
    except urllib.error.URLError as e:
        raise SystemExit(f"Impossibile contattare CoinGecko: {e.reason}")

    points = data.get("prices", [])
    if not points:
        raise SystemExit("Risposta di CoinGecko senza dati di prezzo.")

    timestamps = [datetime.datetime.utcfromtimestamp(p[0] / 1000) for p in points]
    prices = [p[1] for p in points]
    return timestamps, prices


def sma(values, period):
    out = [None] * len(values)
    running = 0.0
    for i, v in enumerate(values):
        running += v
        if i >= period:
            running -= values[i - period]
        if i >= period - 1:
            out[i] = running / period
    return out


def rsi(values, period=14):
    out = [None] * len(values)
    if len(values) <= period:
        return out
    gains = losses = 0.0
    for i in range(1, period + 1):
        delta = values[i] - values[i - 1]
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    avg_gain, avg_loss = gains / period, losses / period
    out[period] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    for i in range(period + 1, len(values)):
        delta = values[i] - values[i - 1]
        gain, loss = max(delta, 0), max(-delta, 0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        out[i] = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    return out


def compute_signal(timestamps, prices):
    if len(prices) < 51:
        raise SystemExit(
            f"Solo {len(prices)} prezzi disponibili: ne servono almeno 51. "
            "Prova con --days più alto."
        )

    sma20, sma50, rsi14 = sma(prices, 20), sma(prices, 50), rsi(prices, 14)
    n = len(prices)
    cur_sma20, prev_sma20 = sma20[n - 1], sma20[n - 2]
    cur_sma50, prev_sma50 = sma50[n - 1], sma50[n - 2]
    cur_rsi = rsi14[n - 1]

    trend_up = cur_sma20 > cur_sma50
    crossed_up = prev_sma20 <= prev_sma50 and cur_sma20 > cur_sma50
    crossed_down = prev_sma20 >= prev_sma50 and cur_sma20 < cur_sma50
    oversold, overbought = cur_rsi < 30, cur_rsi > 70

    if (crossed_up or trend_up) and oversold:
        signal, reason = "ACQUISTO", "SMA20 > SMA50 e RSI in ipervenduto: segnali coerenti al rialzo."
    elif (crossed_down or not trend_up) and overbought:
        signal, reason = "VENDITA", "SMA20 < SMA50 e RSI in ipercomprato: segnali coerenti al ribasso."
    elif crossed_up:
        signal, reason = "ACQUISTO", "Golden cross appena formato (SMA20 supera SMA50)."
    elif crossed_down:
        signal, reason = "VENDITA", "Death cross appena formato (SMA20 scende sotto SMA50)."
    elif overbought:
        signal, reason = "ATTESA", "RSI in ipercomprato ma le medie mobili non confermano ancora."
    elif oversold:
        signal, reason = "ATTESA", "RSI in ipervenduto ma le medie mobili non confermano ancora."
    else:
        trend_word = "rialzista" if trend_up else "ribassista"
        signal, reason = "ATTESA", f"Trend {trend_word} moderato, RSI neutro, nessun incrocio recente."

    return {
        "time": timestamps[-1].strftime("%Y-%m-%d %H:%M UTC"),
        "price": prices[-1],
        "sma20": cur_sma20,
        "sma50": cur_sma50,
        "rsi14": cur_rsi,
        "signal": signal,
        "reason": reason,
    }


def print_report(r):
    print(f"Bussola BTC — {r['time']}")
    print(f"Prezzo: ${r['price']:,.0f}")
    print(f"SMA 20: ${r['sma20']:,.0f}   SMA 50: ${r['sma50']:,.0f}   RSI 14: {r['rsi14']:.1f}")
    print(f"Segnale: {r['signal']}")
    print(f"Motivo:  {r['reason']}")


def append_log(r):
    is_new = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if is_new:
            w.writerow(["time", "price", "sma20", "sma50", "rsi14", "signal", "reason"])
        w.writerow([r["time"], f"{r['price']:.2f}", f"{r['sma20']:.2f}",
                    f"{r['sma50']:.2f}", f"{r['rsi14']:.2f}", r["signal"], r["reason"]])


def load_last_signal():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE) as f:
            return json.load(f).get("signal")
    except (json.JSONDecodeError, OSError):
        return None


def save_last_signal(signal):
    with open(STATE_FILE, "w") as f:
        json.dump({"signal": signal}, f)


def send_ntfy(topic, r):
    """Invia una notifica push al telefono via ntfy.sh (richiede l'app ntfy sul topic scelto)."""
    url = f"https://ntfy.sh/{urllib.parse.quote(topic)}"
    title = f"BTC: {r['signal']}"
    body = f"${r['price']:,.0f} · RSI {r['rsi14']:.1f} · {r['reason']}"
    priority = "5" if r["signal"] != "ATTESA" else "3"
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers={
            "Title": title.encode("utf-8"),
            "Priority": priority,
            "Tags": "moneybag" if r["signal"] == "ACQUISTO" else ("warning" if r["signal"] == "VENDITA" else "hourglass"),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        print(f"Notifica inviata a ntfy.sh/{topic}")
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        print(f"Notifica non inviata: {e}")


def main():
    parser = argparse.ArgumentParser(description="Segnale automatico di acquisto/vendita BTC, con notifica push opzionale.")
    parser.add_argument("--interval", choices=["hourly", "daily"], default="hourly",
                         help="Granularità dei dati: hourly (default, più reattivo) o daily.")
    parser.add_argument("--days", type=int, default=None, help="Giorni di storico da scaricare (default: 8 per hourly, 120 per daily).")
    parser.add_argument("--log", action="store_true", help="Appende il risultato a signal_log.csv.")
    parser.add_argument("--notify", action="store_true", help="Invia una notifica push via ntfy.sh se il segnale è cambiato.")
    parser.add_argument("--notify-always", action="store_true", help="Con --notify, notifica ad ogni esecuzione (non solo sui cambi).")
    parser.add_argument("--topic", type=str, default=None, help="Il tuo topic ntfy.sh privato (obbligatorio con --notify).")
    args = parser.parse_args()

    if args.notify and not args.topic:
        raise SystemExit("--notify richiede --topic TUO-TOPIC-SEGRETO (vedi istruzioni in fondo al file).")

    timestamps, prices = fetch_prices(interval=args.interval, days=args.days)
    report = compute_signal(timestamps, prices)
    print_report(report)

    if args.log:
        append_log(report)

    if args.notify:
        last_signal = load_last_signal()
        if args.notify_always or report["signal"] != last_signal:
            send_ntfy(args.topic, report)
        else:
            print("Segnale invariato: nessuna notifica inviata.")
        save_last_signal(report["signal"])


if __name__ == "__main__":
    main()

# ---------------------------------------------------------------------------
# SETUP NOTIFICHE SUL TELEFONO (ntfy.sh — gratuito, senza account)
# ---------------------------------------------------------------------------
#
# 1. Installa l'app "ntfy" da App Store / Google Play.
# 2. Nell'app, tocca "+" e sottoscrivi un topic a tua scelta: usalo come una
#    password (es. "btc-segnali-9f3k2"), perché chiunque conosca il nome del
#    topic può leggere le tue notifiche o mandartene di finte.
# 3. Usa quello stesso nome con --topic quando lanci lo script.
#
# ---------------------------------------------------------------------------
# SCHEDULING — farlo girare ogni 15 minuti da solo
# ---------------------------------------------------------------------------
#
# macOS / Linux (cron):
#   1. Terminale: crontab -e
#   2. Aggiungi:
#        */15 * * * * /usr/bin/python3 /percorso/completo/btc_signal.py --notify --topic btc-segnali-9f3k2 --log >> /percorso/completo/output.log 2>&1
#
# Windows (Utilità di pianificazione):
#   1. Nuova attività, trigger: ripeti ogni 15 minuti.
#   2. Azione: avvia programma
#      Programma:   python
#      Argomenti:   "C:\percorso\completo\btc_signal.py" --notify --topic btc-segnali-9f3k2 --log
#
# Nota: i dati orari di CoinGecko si aggiornano nell'ordine di alcuni minuti,
# non tick per tick — è "quasi in tempo reale" (ritardo tipico: qualche
# minuto), non uno stream di borsa istantaneo.
