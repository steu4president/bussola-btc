#!/usr/bin/env python3
"""
Bussola BTC v3 — segnali di ACQUISTO / VENDITA / ATTESA con indicatori tecnici, EV e posizione simulata.

Scarica i prezzi BTC/USD da CoinGecko (API pubblica, nessuna chiave) e calcola:
  - SMA 20 / SMA 50 (medie mobili) e RSI 14
  - EV = p*b - (1-p)  (valore atteso di un trade long, in multipli del rischio R)

ACQUISTO
  - segnale tecnico di acquisto (golden cross o trend rialzista con RSI in ipervenduto), confermato da EV >= 0
  - oppure trend rialzista, RSI sotto la soglia di ipercomprato ed EV netto >= --ev-min
  Quando scatta un ACQUISTO la bussola apre una POSIZIONE SIMULATA (prezzo d'ingresso, obiettivo, stop).

VENDITA
  - death cross (SMA20 incrocia al ribasso SMA50)
  - RSI in ipercomprato (>= --rsi-sell): DISATTIVATO di default (100). Nei backtest la vendita su RSI>=70
    usciva troppo presto dai rialzi; per riattivarla usa --rsi-sell 70.
  - se hai una posizione simulata aperta: obiettivo raggiunto, stop raggiunto, orizzonte scaduto
    o segnale tecnico di vendita. La vendita chiude la posizione.

ATTESA: tutti gli altri casi (se c'è una posizione aperta, il motivo ne mostra l'andamento).

Valori predefiniti per intervallo (obiettivo / stop / orizzonte):
  daily : +8% / -4% / 15 giorni       hourly: +2% / -1% / 24 ore
Dopo ogni uscita la bussola aspetta alcune candele (--cooldown: 3 giorni, 6 ore) prima di un nuovo acquisto.

Uso:
    python3 btc_signal.py --interval daily                  # stampa il segnale attuale
    python3 btc_signal.py --interval daily --log            # + appende a signal_log.csv
    python3 btc_signal.py --interval daily --notify --topic TOPIC
    python3 btc_signal.py --interval daily --tp 10 --sl 5 --horizon 20
    python3 btc_signal.py --no-ev                           # solo indicatori tecnici

Setup notifiche e scheduling: istruzioni in fondo al file.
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

DEFAULTS = {
    "hourly": {"tp": 2.0, "sl": 1.0, "horizon": 24, "days": 90, "cooldown": 6},
    "daily": {"tp": 8.0, "sl": 4.0, "horizon": 15, "days": 365, "cooldown": 3},
}
CANDLE_SECONDS = {"hourly": 3600, "daily": 86400}

LOG_HEADER = ["time", "price", "sma20", "sma50", "rsi14", "signal", "reason",
              "ev_net", "p", "b", "samples", "event", "pnl_pct"]


# ---------------------------------------------------------------------------
# Dati
# ---------------------------------------------------------------------------

def fetch_prices(interval="hourly", days=None):
    """Scarica i prezzi BTC/USD da CoinGecko (hourly: max 90 giorni, daily: max 365)."""
    if days is None:
        days = DEFAULTS[interval]["days"]

    url = COINGECKO_URL.format(days=days, interval=interval)
    req = urllib.request.Request(url, headers={"User-Agent": "bussola-btc/3.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise SystemExit(f"Errore HTTP da CoinGecko ({e.code}): {e.reason}")
    except urllib.error.URLError as e:
        raise SystemExit(f"Impossibile contattare CoinGecko: {e.reason}")

    points = data.get("prices", [])
    if not points:
        raise SystemExit("Risposta di CoinGecko senza dati di prezzo.")

    utc = datetime.timezone.utc
    timestamps = [datetime.datetime.fromtimestamp(p[0] / 1000, utc) for p in points]
    prices = [p[1] for p in points]
    return timestamps, prices


# ---------------------------------------------------------------------------
# Indicatori
# ---------------------------------------------------------------------------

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


def rsi_bucket(value):
    if value < 40:
        return "basso"
    if value <= 60:
        return "neutro"
    return "alto"


def estimate_ev(prices, sma20, sma50, rsi14, tp, sl, horizon, fee, min_samples=100):
    """Stima p dallo storico e calcola EV = p*b - (1-p), meno le commissioni.

    tp, sl, fee sono frazioni (0.02 = 2%). horizon è in numero di candele.
    Ritorna None se non ci sono abbastanza dati.
    """
    n = len(prices)
    b = tp / sl
    outcomes = []  # (setup, risultato): 1 = obiettivo, 0 = stop, None = nessuno dei due

    for t in range(n - 1):
        if sma50[t] is None or rsi14[t] is None:
            continue
        setup = (sma20[t] > sma50[t], rsi_bucket(rsi14[t]))
        up, dn = prices[t] * (1 + tp), prices[t] * (1 - sl)
        end = min(t + horizon, n - 1)
        result = None
        for k in range(t + 1, end + 1):
            if prices[k] >= up:
                result = 1
                break
            if prices[k] <= dn:
                result = 0
                break
        # Se non è successo nulla e l'orizzonte non è ancora finito, l'esito è ignoto: si salta.
        if result is not None or t + horizon <= n - 1:
            outcomes.append((setup, result))

    current = (sma20[n - 1] > sma50[n - 1], rsi_bucket(rsi14[n - 1]))
    similar = [r for s, r in outcomes if s == current]
    similar_resolved = [r for r in similar if r is not None]

    if len(similar_resolved) >= min_samples:
        scope, pool, pool_all = "situazioni simili", similar_resolved, similar
    else:
        pool_all = [r for _, r in outcomes]
        pool = [r for r in pool_all if r is not None]
        scope = "tutto lo storico"

    if len(pool) < min_samples:
        return None

    p = sum(pool) / len(pool)
    ev = p * b - (1 - p)
    ev_net = ev - fee / sl
    timeout_share = 1 - len(pool) / len(pool_all) if pool_all else 0.0
    return {"p": p, "b": b, "ev": ev, "ev_net": ev_net, "samples": len(pool),
            "scope": scope, "timeout_share": timeout_share}


# ---------------------------------------------------------------------------
# Segnale
# ---------------------------------------------------------------------------

def compute_signal(timestamps, prices, args):
    """Segnale di mercato (senza posizione): indicatori tecnici + filtro EV."""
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
    oversold, overbought = cur_rsi < 30, cur_rsi >= args.rsi_sell

    if (crossed_up or trend_up) and oversold:
        signal, reason = "ACQUISTO", "SMA20 > SMA50 e RSI in ipervenduto: segnali coerenti al rialzo."
    elif (crossed_down or not trend_up) and overbought:
        signal, reason = "VENDITA", "SMA20 < SMA50 e RSI in ipercomprato: segnali coerenti al ribasso."
    elif overbought and crossed_up:
        signal, reason = "ATTESA", "Golden cross con RSI già in ipercomprato: si attende."
    elif overbought:
        signal, reason = "VENDITA", f"RSI in ipercomprato ({cur_rsi:.0f}): possibile presa di profitto."
    elif crossed_up:
        signal, reason = "ACQUISTO", "Golden cross appena formato (SMA20 supera SMA50)."
    elif crossed_down:
        signal, reason = "VENDITA", "Death cross appena formato (SMA20 scende sotto SMA50)."
    elif oversold:
        signal, reason = "ATTESA", "RSI in ipervenduto ma le medie mobili non confermano ancora."
    else:
        trend_word = "rialzista" if trend_up else "ribassista"
        signal, reason = "ATTESA", f"Trend {trend_word} moderato, RSI neutro, nessun incrocio recente."

    ev = None
    if not args.no_ev:
        ev = estimate_ev(prices, sma20, sma50, rsi14,
                         tp=args.tp / 100, sl=args.sl / 100,
                         horizon=args.horizon, fee=args.fee / 100)
        if ev is None:
            reason += " (EV non calcolabile: pochi dati storici.)"
        elif signal == "ACQUISTO" and ev["ev_net"] < 0:
            signal = "ATTESA"
            reason = f"Segnale tecnico di acquisto, ma EV netto negativo ({ev['ev_net']:+.2f}R): si attende."
        elif signal == "ATTESA" and trend_up and not overbought and ev["ev_net"] >= args.ev_min:
            signal = "ACQUISTO"
            reason = (f"Trend rialzista, RSI non in ipercomprato ed EV netto positivo "
                      f"({ev['ev_net']:+.2f}R, soglia {args.ev_min:+.2f}R).")

    sma200 = sma(prices, 200)[-1] if len(prices) >= 200 else None
    if getattr(args, "sma200_filter", False) and signal == "ACQUISTO" and sma200 is not None \
            and prices[-1] < sma200:
        signal = "ATTESA"
        reason = f"Segnale di acquisto, ma il prezzo è sotto la media a 200 candele (${sma200:,.0f}): si attende."

    return {
        "sma200": sma200,
        "time": timestamps[-1].strftime("%Y-%m-%d %H:%M UTC"),
        "price": prices[-1],
        "sma20": cur_sma20,
        "sma50": cur_sma50,
        "rsi14": cur_rsi,
        "signal": signal,
        "reason": reason,
        "ev": ev,
        "event": None,
        "position": None,
        "pnl": None,
    }


def _in_cooldown(state, now, args):
    last_exit = state.get("last_exit")
    if not last_exit or args.cooldown <= 0:
        return False
    elapsed = (now - datetime.datetime.fromisoformat(last_exit)).total_seconds() / CANDLE_SECONDS[args.interval]
    return elapsed < args.cooldown


def evaluate(timestamps, prices, args, state):
    """Combina il segnale di mercato con la posizione simulata. Ritorna (report, nuovo_stato)."""
    report = compute_signal(timestamps, prices, args)
    price, now = report["price"], timestamps[-1]
    position = state.get("position")

    if position:
        entry = position["entry_price"]
        pnl = price / entry - 1
        held = (now - datetime.datetime.fromisoformat(position["entry_time"])).total_seconds() \
            / CANDLE_SECONDS[args.interval]

        peak = max(position.get("peak", entry), price)
        position["peak"] = peak
        trail = getattr(args, "trail", 0.0) or 0.0
        exit_reason = None
        if price <= position["sl"]:
            exit_reason = f"stop raggiunto ({pnl * 100:+.1f}%)"
        elif trail > 0 and price <= peak * (1 - trail / 100):
            exit_reason = f"stop mobile {trail:g}% sotto il massimo di ${peak:,.0f} ({pnl * 100:+.1f}%)"
        elif trail <= 0 and price >= position["tp"]:
            exit_reason = f"obiettivo raggiunto ({pnl * 100:+.1f}%)"
        elif getattr(args, "exit_sma20", False) and price < report["sma20"]:
            exit_reason = f"prezzo sotto la media a 20 candele ({pnl * 100:+.1f}%)"
        elif report["signal"] == "VENDITA":
            exit_reason = f"segnale tecnico di vendita ({pnl * 100:+.1f}%): {report['reason']}"
        elif held >= position["horizon"]:
            exit_reason = f"orizzonte di {position['horizon']} candele scaduto ({pnl * 100:+.1f}%)"

        if exit_reason:
            report["signal"] = "VENDITA"
            report["reason"] = f"Uscita dalla posizione simulata: {exit_reason}."
            report["event"] = "uscita"
            report["pnl"] = pnl
            position = None
        else:
            if report["signal"] == "ACQUISTO":
                report["signal"] = "ATTESA"
            if trail > 0:
                stop_now = max(position["sl"], peak * (1 - trail / 100))
                goal = f"stop mobile ${stop_now:,.0f}"
            else:
                goal = f"obiettivo ${position['tp']:,.0f}, stop ${position['sl']:,.0f}"
            report["reason"] = (f"In posizione da ${entry:,.0f} ({pnl * 100:+.1f}%), "
                                f"{goal}, candele trascorse {held:.0f}/{position['horizon']}.")
            report["pnl"] = pnl
    elif report["signal"] == "ACQUISTO" and _in_cooldown(state, now, args):
        report["signal"] = "ATTESA"
        report["reason"] = (f"Segnale di acquisto, ma si attende {args.cooldown} candele dopo l'ultima uscita "
                            f"per evitare rientri troppo ravvicinati.")
    elif report["signal"] == "ACQUISTO":
        position = {
            "entry_price": price,
            "entry_time": now.isoformat(),
            "tp": price * (1 + args.tp / 100),
            "sl": price * (1 - args.sl / 100),
            "horizon": getattr(args, "max_hold", None) or args.horizon,
            "peak": price,
        }
        trail = getattr(args, "trail", 0.0) or 0.0
        goal = (f"stop mobile {trail:g}%, stop iniziale ${position['sl']:,.0f}" if trail > 0
                else f"obiettivo ${position['tp']:,.0f}, stop ${position['sl']:,.0f}")
        report["event"] = "ingresso"
        report["reason"] += (f" Posizione simulata aperta a ${price:,.0f}: {goal}, "
                             f"durata massima {position['horizon']} candele.")

    report["position"] = position
    last_exit = now.isoformat() if report["event"] == "uscita" else state.get("last_exit")
    return report, {"signal": report["signal"], "position": position, "last_exit": last_exit}


# ---------------------------------------------------------------------------
# Output, log, stato, notifiche
# ---------------------------------------------------------------------------

def print_report(r, args):
    print(f"Bussola BTC — {r['time']}  (candele {args.interval})")
    print(f"Prezzo: ${r['price']:,.0f}")
    print(f"SMA 20: ${r['sma20']:,.0f}   SMA 50: ${r['sma50']:,.0f}   RSI 14: {r['rsi14']:.1f}")
    ev = r["ev"]
    if ev:
        print(f"EV: {ev['ev_net']:+.2f}R netto (lordo {ev['ev']:+.2f}R)  "
              f"con p={ev['p'] * 100:.0f}%, b={ev['b']:.1f}")
        print(f"    obiettivo +{args.tp:g}% / stop -{args.sl:g}% / orizzonte {args.horizon} candele, "
              f"{ev['samples']} casi ({ev['scope']}), {ev['timeout_share'] * 100:.0f}% senza esito")
    print(f"Segnale: {r['signal']}")
    print(f"Motivo:  {r['reason']}")


def append_log(r):
    ev = r["ev"]
    row = [r["time"], f"{r['price']:.2f}", f"{r['sma20']:.2f}", f"{r['sma50']:.2f}",
           f"{r['rsi14']:.2f}", r["signal"], r["reason"],
           f"{ev['ev_net']:.3f}" if ev else "", f"{ev['p']:.3f}" if ev else "",
           f"{ev['b']:.2f}" if ev else "", ev["samples"] if ev else "",
           r["event"] or "", f"{r['pnl'] * 100:.2f}" if r["pnl"] is not None else ""]

    # Se esiste già un log con l'intestazione di una versione precedente, lo aggiorna.
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, newline="") as f:
            old_rows = list(csv.reader(f))
        if old_rows and old_rows[0] != LOG_HEADER:
            width = len(LOG_HEADER)
            fixed = [LOG_HEADER] + [r_ + [""] * (width - len(r_)) for r_ in old_rows[1:]]
            with open(LOG_FILE, "w", newline="") as f:
                csv.writer(f).writerows(fixed)

    is_new = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.writer(f)
        if is_new:
            w.writerow(LOG_HEADER)
        w.writerow(row)


def write_dashboard(r, args, timestamps, prices, path):
    """Scrive una pagina HTML con un semaforo: verde = compra, arancio = mantieni/attendi, rosso = vendi."""
    import html as _html
    pos = r["position"]
    if r["signal"] == "ACQUISTO":
        color, word, sub = "#16a34a", "COMPRA", "Segnale di acquisto"
    elif r["signal"] == "VENDITA":
        color, word, sub = "#dc2626", "VENDI", "Segnale di vendita"
    elif pos:
        color, word, sub = "#f59e0b", "MANTIENI", "Hai una posizione aperta: tienila"
    else:
        color, word, sub = "#f59e0b", "ATTENDI", "Nessuna azione: non comprare, non vendere"

    n = min(90, len(prices))
    series = prices[-n:]
    s20 = sma(prices, 20)[-n:]
    s50 = sma(prices, 50)[-n:]
    vals = [v for v in series + [x for x in s20 + s50 if x is not None]]
    lo, hi = min(vals), max(vals)
    W, H = 640, 220

    def pts(seq):
        out = []
        for i, v in enumerate(seq):
            if v is None:
                continue
            x = i * W / max(n - 1, 1)
            y = H - (v - lo) / ((hi - lo) or 1) * (H - 10) - 5
            out.append(f"{x:.1f},{y:.1f}")
        return " ".join(out)

    ev = r["ev"]
    ev_txt = (f"{ev['ev_net']:+.2f}R (p={ev['p'] * 100:.0f}%, b={ev['b']:.1f})" if ev else "n/d")
    rows = [("Prezzo", f"${r['price']:,.0f}"),
            ("Media 20 giorni", f"${r['sma20']:,.0f}"),
            ("Media 50 giorni", f"${r['sma50']:,.0f}"),
            ("RSI 14", f"{r['rsi14']:.0f}"),
            ("EV netto", ev_txt)]
    if pos:
        rows.append(("Ingresso", f"${pos['entry_price']:,.0f} ({(r['pnl'] or 0) * 100:+.1f}%)"))
        if getattr(args, "trail", 0.0) and args.trail > 0:
            stop_now = max(pos["sl"], pos.get("peak", pos["entry_price"]) * (1 - args.trail / 100))
            rows.append(("Stop mobile", f"${stop_now:,.0f}"))
        else:
            rows.append(("Obiettivo / stop", f"${pos['tp']:,.0f} / ${pos['sl']:,.0f}"))
    table = "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in rows)

    page = f"""<!DOCTYPE html>
<html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bussola BTC</title>
<style>
body{{margin:0;font-family:-apple-system,system-ui,sans-serif;background:#0f172a;color:#e2e8f0}}
main{{max-width:680px;margin:0 auto;padding:20px}}
.light{{background:{color};border-radius:20px;padding:36px 20px;text-align:center;color:#fff}}
.light h1{{margin:0;font-size:56px;letter-spacing:2px}}
.light p{{margin:8px 0 0;font-size:18px;opacity:.95}}
.reason{{margin:16px 0;color:#cbd5e1;line-height:1.5}}
table{{width:100%;border-collapse:collapse;margin:8px 0 20px}}
td{{padding:8px 0;border-bottom:1px solid #1e293b}} td:last-child{{text-align:right;font-weight:600}}
svg{{width:100%;height:auto;background:#111c33;border-radius:12px}}
.small{{font-size:13px;color:#94a3b8;margin-top:10px}}
</style></head><body><main>
<div class="light"><h1>{word}</h1><p>{sub}</p></div>
<p class="reason">{_html.escape(r['reason'])}</p>
<table>{table}</table>
<svg viewBox="0 0 {W} {H}" role="img" aria-label="Prezzo BTC ultimi {n} giorni">
<polyline points="{pts(series)}" fill="none" stroke="#e2e8f0" stroke-width="2"/>
<polyline points="{pts(s20)}" fill="none" stroke="#38bdf8" stroke-width="1.5"/>
<polyline points="{pts(s50)}" fill="none" stroke="#f472b6" stroke-width="1.5"/>
</svg>
<p class="small">Bianco: prezzo · azzurro: media 20 · rosa: media 50 (ultimi {n} giorni).<br>
Aggiornato: {r['time']} (candele {args.interval}). Non è una consulenza finanziaria.</p>
</main></body></html>"""
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)


def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def send_ntfy(topic, r):
    """Notifica push al telefono via ntfy.sh (serve l'app ntfy sul topic scelto)."""
    url = f"https://ntfy.sh/{urllib.parse.quote(topic)}"
    title = f"BTC: {r['signal']}"
    ev_txt = f" · EV {r['ev']['ev_net']:+.2f}R" if r["ev"] else ""
    body = f"${r['price']:,.0f} · RSI {r['rsi14']:.0f}{ev_txt} · {r['reason']}"
    priority = "5" if r["signal"] != "ATTESA" else "3"
    tags = "moneybag" if r["signal"] == "ACQUISTO" else ("warning" if r["signal"] == "VENDITA" else "hourglass")
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers={"Title": title.encode("utf-8"), "Priority": priority, "Tags": tags},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        print(f"Notifica inviata a ntfy.sh/{topic}")
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        print(f"Notifica non inviata: {e}")


def build_parser():
    parser = argparse.ArgumentParser(
        description="Segnali BTC di acquisto/vendita con indicatori tecnici, EV e posizione simulata.")
    parser.add_argument("--interval", choices=["hourly", "daily"], default="hourly",
                        help="Granularità dei dati: hourly (default) o daily.")
    parser.add_argument("--days", type=int, default=None,
                        help="Giorni di storico (default: 90 per hourly, 365 per daily).")
    parser.add_argument("--tp", type=float, default=None,
                        help="Obiettivo di guadagno in %% (default: 8 daily, 2 hourly).")
    parser.add_argument("--sl", type=float, default=None,
                        help="Stop di perdita in %% (default: 4 daily, 1 hourly).")
    parser.add_argument("--horizon", type=int, default=None,
                        help="Orizzonte del trade in candele (default: 15 daily, 24 hourly).")
    parser.add_argument("--fee", type=float, default=0.2,
                        help="Commissioni totali andata+ritorno in %% (default 0.2).")
    parser.add_argument("--ev-min", type=float, default=0.2,
                        help="EV netto minimo, in R, per un acquisto basato sull'EV (default 0.2).")
    parser.add_argument("--rsi-sell", type=float, default=100.0,
                        help="Soglia RSI di ipercomprato per il segnale di vendita (default 100 = disattivato; 70 per riattivarlo).")
    parser.add_argument("--cooldown", type=int, default=None,
                        help="Candele di pausa dopo un'uscita prima di un nuovo acquisto (default: 3 daily, 6 hourly).")
    parser.add_argument("--sma200-filter", action="store_true",
                        help="Compra solo se il prezzo è sopra la media a 200 candele (filtro di regime).")
    parser.add_argument("--exit-sma20", action="store_true",
                        help="In posizione, esce se il prezzo chiude sotto la media a 20 candele.")
    parser.add_argument("--trail", type=float, default=0.0, metavar="PCT",
                        help="Stop mobile in %% sotto il massimo dall'ingresso. Se > 0 sostituisce l'obiettivo fisso.")
    parser.add_argument("--max-hold", type=int, default=None,
                        help="Durata massima della posizione in candele (default: come --horizon).")
    parser.add_argument("--no-ev", action="store_true", help="Disattiva il calcolo dell'EV.")
    parser.add_argument("--log", action="store_true", help="Appende il risultato a signal_log.csv.")
    parser.add_argument("--html", type=str, default=None, metavar="FILE",
                        help="Scrive una dashboard a semaforo (verde/arancio/rosso) in FILE, ad es. docs/index.html.")
    parser.add_argument("--notify", action="store_true",
                        help="Notifica via ntfy.sh quando scatta un ACQUISTO o una VENDITA (anche di uscita dalla posizione).")
    parser.add_argument("--notify-always", action="store_true",
                        help="Con --notify, notifica ad ogni esecuzione.")
    parser.add_argument("--topic", type=str, default=None,
                        help="Il tuo topic ntfy.sh privato (obbligatorio con --notify).")
    return parser


def apply_defaults(args):
    d = DEFAULTS[args.interval]
    if args.tp is None:
        args.tp = d["tp"]
    if args.sl is None:
        args.sl = d["sl"]
    if args.horizon is None:
        args.horizon = d["horizon"]
    if args.cooldown is None:
        args.cooldown = d["cooldown"]
    return args


def main():
    args = apply_defaults(build_parser().parse_args())

    if args.notify and not args.topic:
        raise SystemExit("--notify richiede --topic TUO-TOPIC-SEGRETO (vedi istruzioni in fondo al file).")
    if args.sl <= 0 or args.tp <= 0:
        raise SystemExit("--tp e --sl devono essere maggiori di zero.")

    timestamps, prices = fetch_prices(interval=args.interval, days=args.days)
    state = load_state()
    report, new_state = evaluate(timestamps, prices, args, state)
    print_report(report, args)

    if args.log:
        append_log(report)
    if args.html:
        write_dashboard(report, args, timestamps, prices, args.html)

    # Notifica solo quando c'è un'azione da valutare: nuovo ACQUISTO, nuova VENDITA,
    # apertura o chiusura della posizione simulata. Il passaggio ad ATTESA non notifica.
    prev_key = state.get("key") or state.get("signal")
    key = "IN POSIZIONE" if new_state["position"] else report["signal"]
    new_state["key"] = key

    if args.notify:
        actionable = report["event"] is not None or (key in ("ACQUISTO", "VENDITA") and key != prev_key)
        if args.notify_always or actionable:
            send_ntfy(args.topic, report)
        else:
            print("Nessuna novità da segnalare: nessuna notifica inviata.")

    save_state(new_state)


if __name__ == "__main__":
    main()

# ---------------------------------------------------------------------------
# SETUP NOTIFICHE SUL TELEFONO (ntfy.sh — gratuito, senza account)
# ---------------------------------------------------------------------------
#
# 1. Installa l'app "ntfy" da App Store / Google Play.
# 2. Nell'app, tocca "+" e sottoscrivi un topic a tua scelta: usalo come una
#    password, perché chiunque conosca il nome può leggere le notifiche.
# 3. Usa quello stesso nome con --topic quando lanci lo script.
#
# Su GitHub Actions il workflow esegue lo script con il topic salvato nel
# secret NTFY_TOPIC. Per i segnali giornalieri il workflow deve usare
# --interval daily ed essere pianificato una volta al giorno, poco dopo
# la mezzanotte UTC (vedi il file .github/workflows/btc-signal.yml).
