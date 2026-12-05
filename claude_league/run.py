"""Claude独自ルールの仮想運用（4者比較用）。既存の仮想売買（main.py / docs/paper.json）とは完全に別物です。

ルールの説明は claude_league/RULES.md。ここに書いた数字は比較期間中に変えません。
実際の注文は一切しません（株価を読んで、記録ファイルを書くだけ）。

使い方:
  python claude_league/run.py            # 本番（Yahoo!ファイナンスの日足を使う）
  python claude_league/run.py --sample   # 通信なしの動作確認（架空の株価、出力は /tmp）
"""
import argparse
import csv
import json
import math
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ---- ルールの数字（比較期間中は変えない） ----
RULE = dict(
    start="2026-12-07",      # 比較期間の初日（この日の終値から判断を始める）
    end="2027-01-29",        # 最終日（注文を出さず、終値で評価）
    base_date="2026-12-04",  # 日経平均の基準日
    capital=1_000_000,       # 開始資金
    fee=0.001,               # 売買コスト 片道0.1%（1円未満切り上げ）
    max_pos=5,               # 同時に持つのは最大5銘柄
    slot=0.20,               # 1銘柄の買付は総資産の20%まで
    max_new=2,               # 1日に新しく買う注文は最大2銘柄
    limit=1.02,              # 買いは「シグナル日の終値×1.02」までの指値。始値がこれより高ければ未約定
    turnover=2e9,            # 20日平均の売買代金が20億円以上
    rs_top=0.10,             # 120営業日の値上がり率が、対象の中で上位10%
    rs_keep=0.30,            # 保有中に上位30%から外れたら売る
    rsi_buy=10,              # 2日RSIが10以下（短期の売られすぎ）
    stop=0.07,               # 終値が買値から7%以上下落 → 損切り
    max_hold=60,             # 保有60営業日で手じまい（比較期間より長いので、実際はほぼ使わない）
    exit="mom",              # 手じまい：勢いが落ちた（上位30%外）か、50日平均割れ
    dd_brake=0.10,           # 総資産が（ブレーキ用の）最高値から10%以上減ったら、新しい買いを10営業日止める
    brake_days=10,           # 止めた後は、その時点の総資産を新しい基準にして再開
)
DATA_START = os.environ.get("DATA_START", "2025-06-01")
SOURCE = "Yahoo!ファイナンス日足（yfinance）"
OUT = ROOT / "docs" / "claude_league"
JST = "Asia/Tokyo"


# ---------------- データ ----------------
def fetch(codes):
    """銘柄と日経平均の日足（終値・始値・出来高）。列は証券コード、日経平均は 'N225'。"""
    import yfinance as yf

    tickers = [f"{c}.T" for c in codes] + ["^N225"]
    end = (pd.Timestamp.now(tz=JST) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    raw = yf.download(tickers, start=DATA_START, end=end, auto_adjust=False,
                      progress=False, group_by="column", threads=True)
    frames = {k: raw[k].copy() for k in ("Close", "Open", "Volume")}
    missing = [t for t in tickers if t not in frames["Close"] or frames["Close"][t].dropna().empty]
    for t in missing:  # 取りこぼしは1つずつ取り直す
        try:
            again = yf.download(t, start=DATA_START, end=end, auto_adjust=False, progress=False)
            for k in frames:
                frames[k][t] = again[k].squeeze()
        except Exception as e:
            print("取得できませんでした:", t, e)
    for k, df in frames.items():
        df.columns = [str(c).replace(".T", "").replace("^", "") for c in df.columns]
        df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
    return frames["Close"], frames["Open"], frames["Volume"]


def sample(codes):
    """通信なしの動作確認用の架空データ（期間の最後まで）。"""
    days = pd.bdate_range(DATA_START, "2027-01-29")
    rng = np.random.default_rng(7)
    close = {}
    for i, c in enumerate(codes):
        drift = 0.0012 if i % 3 == 0 else 0.0
        close[c] = (300 + i * 37) * np.exp(np.cumsum(rng.normal(drift, 0.02, len(days))))
    close = pd.DataFrame(close, index=days).round(1)
    close["N225"] = (close.mean(axis=1) * 40).round(2)
    open_ = (close.shift(1) * (1 + rng.normal(0, 0.006, close.shape))).fillna(close).round(1)
    vol = pd.DataFrame(rng.integers(2e6, 2e7, close.shape), index=days, columns=close.columns)
    return close, open_, vol


def universe(state, sample_mode):
    """対象銘柄 {コード: 名前}。東証の TOPIX Core30・Large70・Mid400 を週に1回取り直す。"""
    from trader.screen import FALLBACK, universe as jpx_universe

    if sample_mode:
        return dict(FALLBACK)
    u = state.get("universe") or {}
    today = pd.Timestamp.now(tz=JST).strftime("%Y-%m-%d")
    if not u.get("codes") or (pd.Timestamp(today) - pd.Timestamp(u["date"])).days >= 7:
        codes = jpx_universe()
        if len(codes) > 100 or not u.get("codes"):
            u = {"date": today, "codes": codes}
            state["universe"] = u
    return u["codes"]


def rsi(c, n=2):
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def indicators(close, vol, codes):
    c = close[codes]
    ind = {
        "close": c,
        "sma5": c.rolling(5).mean(),
        "sma10": c.rolling(10).mean(),
        "sma50": c.rolling(50).mean(),
        "sma200": c.rolling(200).mean(),
        "ret120": c / c.shift(120) - 1,
        "rsi2": c.apply(rsi),
        "turnover": (c * vol[codes]).rolling(20).mean(),
    }
    ind["rs_rank"] = ind["ret120"].rank(axis=1, pct=True, ascending=False)  # 0に近いほど強い
    n = close["N225"]
    ind["n225"], ind["n225_sma200"] = n, n.rolling(200).mean()
    return ind


# ---------------- 売買 ----------------
def fee(amount):
    return math.ceil(amount * RULE["fee"])


def log(state, date, kind, code="", name="", shares="", price="", amount="", cost="", reason="", basis=""):
    state["journal"].append({
        "日付": pd.Timestamp(date).strftime("%Y-%m-%d"), "区分": kind, "コード": code, "銘柄名": name, "株数": shares, "価格": price,
        "金額": amount, "手数料": cost, "理由": reason, "出典・数値": basis,
    })


def fill_orders(state, d, open_, names):
    """前の営業日に記録した注文を、この日の始値で仮約定する（売りが先）。"""
    pend, state["pending"] = state.get("pending", []), []
    for o in sorted(pend, key=lambda o: o["side"] != "sell"):
        code, px = o["code"], open_.get(o["code"], np.nan)
        name = names.get(code, o.get("name", ""))
        if pd.isna(px):
            log(state, d, "未約定", code, name, o["shares"], reason="始値を確認できないため", basis=SOURCE)
            continue
        px = float(px)
        if o["side"] == "sell":
            p = state["positions"].pop(code)
            gross = px * p["shares"]
            f = fee(gross)
            state["cash"] += gross - f
            profit = gross - f - p["cost"]
            state["trades"].append({
                "銘柄": code, "銘柄名": name, "株数": p["shares"], "買った日": p["date"], "買値": p["price"],
                "売った日": d, "売値": px, "保有日数": p["days"], "損益(円・費用込)": round(profit),
                "損益率(%)": round(profit / p["cost"] * 100, 2), "売った理由": o["reason"],
            })
            log(state, d, "仮約定(売り)", code, name, p["shares"], px, round(gross), f,
                f"{o['reason']}／損益 {profit:+,.0f}円", f"{SOURCE}の始値")
        else:
            if px > o["limit"]:
                log(state, d, "未約定", code, name, o["shares"], px, reason=f"始値{px:,.1f}円が指値{o['limit']:,.1f}円より高い",
                    basis=f"{SOURCE}の始値")
                continue
            shares = o["shares"]
            while shares > 0 and px * shares + fee(px * shares) > state["cash"]:
                shares -= 100
            if shares <= 0:
                log(state, d, "未約定", code, name, o["shares"], px, reason="現金が足りない", basis=SOURCE)
                continue
            gross = px * shares
            f = fee(gross)
            state["cash"] -= gross + f
            state["positions"][code] = {"name": name, "shares": shares, "price": px, "cost": gross + f,
                                        "date": d, "days": 0}
            log(state, d, "仮約定(買い)", code, name, shares, px, round(gross), f, o["reason"], f"{SOURCE}の始値")


def exit_signal(p, c, s5, s10, r2, rs=np.nan, s50=np.nan):
    """手じまいの合図。本番は 'mom'（勢いが落ちた）。ほかは過去の試算で比べた案。"""
    p["high"] = max(p.get("high", p["price"]), c)
    mode = RULE["exit"]
    if mode == "sma5":
        return c > s5
    if mode == "sma10":
        return c > s10
    if mode == "rsi70":
        return r2 > 70
    if mode == "mom":
        return rs > RULE["rs_keep"] or c < s50
    if mode == "trail":
        return c <= p["high"] * 0.90
    return False


def decide(state, d, ind, names, last_day):
    """この日の終値で、保有の売り・新しい買い・見送りを判定し、注文を記録する。"""
    def v(key, code):
        x = ind[key].at[d, code] if code in ind[key].columns else np.nan
        return float(x) if pd.notna(x) else np.nan

    # 評価額
    value = 0
    for code, p in state["positions"].items():
        p["days"] += 1
        c = v("close", code)
        if pd.isna(c):
            c = p.get("last", p["price"])
        p["last"] = c
        value += c * p["shares"]
    equity = state["cash"] + value
    state["peak"] = max(state.get("peak", RULE["capital"]), equity)
    dd = equity / state["peak"] - 1
    # 損失ブレーキ（止めっぱなしにならないよう、10営業日後に基準を置き直して再開）
    state["brake_peak"] = max(state.get("brake_peak", RULE["capital"]), equity)
    brake = False
    if state.get("brake_left", 0) > 0:
        state["brake_left"] -= 1
        brake = True
        if state["brake_left"] == 0:
            state["brake_peak"] = equity
    elif equity <= state["brake_peak"] * (1 - RULE["dd_brake"]):
        state["brake_left"] = RULE["brake_days"]
        brake = True

    if last_day:
        for code, p in state["positions"].items():
            log(state, d, "最終評価", code, p["name"], p["shares"], p["last"], round(p["last"] * p["shares"]),
                reason="最終日のため注文を出さず、終値で評価", basis=f"{SOURCE}の終値")
        return equity, dd

    # 1) 売りの判定（損切り → 利益確定 → 時間切れ の順）
    selling = set()
    for code, p in state["positions"].items():
        c, s5 = v("close", code), v("sma5", code)
        basis = (f"終値{c:,.1f}・買値{p['price']:,.1f}・120日騰落の順位 上位{v('rs_rank', code) * 100:.0f}%・"
                 f"50日平均{v('sma50', code):,.1f}・保有{p['days']}日")
        reason = None
        if pd.isna(c):
            reason_keep = "終値を確認できないため判定を見送り"
            log(state, d, "保有継続", code, p["name"], p["shares"], reason=reason_keep, basis=SOURCE)
            continue
        if c <= p["price"] * (1 - RULE["stop"]):
            reason = f"損切り（終値が買値から{(c / p['price'] - 1) * 100:.1f}%）"
        elif exit_signal(p, c, s5, v("sma10", code), v("rsi2", code), v("rs_rank", code), v("sma50", code)):
            if RULE["exit"] != "mom":
                reason = "手じまいの合図"
            elif c < v("sma50", code):
                reason = "勢いが落ちたので手じまい（終値が50日平均を割った）"
            else:
                reason = f"勢いが落ちたので手じまい（120日騰落の順位が上位{v('rs_rank', code) * 100:.0f}%に下がった）"
        elif p["days"] >= RULE["max_hold"]:
            reason = f"時間切れ（保有{p['days']}営業日）"
        if reason:
            state["pending"].append({"side": "sell", "code": code, "name": p["name"], "shares": p["shares"],
                                     "reason": reason})
            selling.add(code)
            log(state, d, "売る(注文)", code, p["name"], p["shares"], c, reason=reason + "→翌営業日の始値で成行",
                basis=basis)
        else:
            log(state, d, "保有継続", code, p["name"], p["shares"], c, reason="売りの条件に当たらない", basis=basis)

    # 2) 買いの候補
    n, n200 = float(ind["n225"].get(d, np.nan)), float(ind["n225_sma200"].get(d, np.nan))
    cands = []
    for code in ind["close"].columns:
        c = v("close", code)
        if pd.isna(c) or code in state["positions"]:
            continue
        ok = (v("turnover", code) >= RULE["turnover"] and c > v("sma200", code)
              and v("sma50", code) > v("sma200", code) and v("rs_rank", code) <= RULE["rs_top"]
              and (v("rsi2", code) <= RULE["rsi_buy"] if RULE.get("entry", "rsi2") == "rsi2" else True))
        if ok:
            key = v("rsi2", code) if RULE.get("entry", "rsi2") == "rsi2" else 0
            cands.append((key, -v("ret120", code), code))
    cands.sort()

    def basis(code):
        return (f"終値{v('close', code):,.1f}・2日RSI{v('rsi2', code):.1f}・120日騰落{v('ret120', code) * 100:+.1f}%"
                f"（上位{v('rs_rank', code) * 100:.0f}%）・200日平均{v('sma200', code):,.1f}・"
                f"売買代金{v('turnover', code) / 1e8:,.0f}億円")

    market = f"日経平均{n:,.0f}・200日平均{n200:,.0f}"
    stop_reason = None
    if RULE.get("market_filter", True) and not (n > n200):
        stop_reason = f"地合いが弱い（日経平均が200日平均以下：{market}）"
    elif brake:
        stop_reason = f"損失ブレーキ中（総資産が基準から10%以上減ったため10営業日は新規買いを停止、あと{state['brake_left']}日）"
    if not cands:
        log(state, d, "見送る", reason="買いの条件をすべて満たす銘柄がない", basis=market)
        return equity, dd
    if stop_reason:
        for _, _, code in cands[:5]:
            log(state, d, "見送る", code, names.get(code, ""), reason=stop_reason, basis=basis(code))
        return equity, dd

    slots = RULE["max_pos"] - (len(state["positions"]) - len(selling))
    cash_left = state["cash"]
    bought = 0
    for _, _, code in cands:
        name = names.get(code, "")
        c = v("close", code)
        if bought >= RULE["max_new"] or slots <= 0:
            log(state, d, "見送る", code, name, reason="空き枠なし（最大5銘柄・1日に新しく買うのは2銘柄まで）", basis=basis(code))
            continue
        limit = round(c * RULE["limit"], 1)
        budget = min(equity * RULE["slot"], cash_left)
        shares = int(budget / (limit * (1 + RULE["fee"])) / 100) * 100
        if shares < 100:
            log(state, d, "見送る", code, name, reason="100株を買う資金が枠（総資産の20%）または現金に足りない",
                basis=basis(code))
            continue
        cash_left -= limit * shares * (1 + RULE["fee"])
        slots -= 1
        bought += 1
        state["pending"].append({"side": "buy", "code": code, "name": name, "shares": shares, "limit": limit,
                                 "reason": "勢い上位10%の銘柄の短期の押し目（2日RSI≦10）"})
        log(state, d, "買う(注文)", code, name, shares, limit, round(limit * shares),
            reason=f"押し目買い→翌営業日の始値、指値{limit:,.1f}円まで", basis=basis(code) + "・" + market)
    return equity, dd


# ---------------- 記録の書き出し ----------------
def write_csv(path, rows):
    if not rows:
        return
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def summary(state, out):
    daily = state["daily"]
    lines = ["# Claude独自ルールの仮想運用（4者比較）", "",
             "ルール：[RULES.md](../../claude_league/RULES.md)。実際の注文はしていません。", ""]
    if not daily:
        lines.append("まだ記録はありません（比較期間は2026年12月7日から）。")
    else:
        last = daily[-1]
        trades = state["trades"]
        wins = [t for t in trades if t["損益(円・費用込)"] > 0]
        done = last["日付"] >= RULE["end"]
        lines += [f"## {'最終結果' if done else '現在の状況'}（{last['日付']} 終値）", "",
                  "| 項目 | 値 |", "|---|---|",
                  f"| 総資産 | {last['総資産']:,}円 |",
                  f"| 費用控除後の損益 | {last['総資産'] - RULE['capital']:+,}円（{last['損益率(%)']:+.2f}%） |",
                  f"| 日経平均（12/4終値比） | {last['日経平均比(%)']:+.2f}% |",
                  f"| 日経平均との差 | {last['損益率(%)'] - last['日経平均比(%)']:+.2f}ポイント |",
                  f"| 最大下落幅（総資産の最高値から） | {min(r['下落率(%)'] for r in daily):.2f}% |",
                  f"| 確定した取引 | {len(trades)}件（勝ち{len(wins)}・負け{len(trades) - len(wins)}） |",
                  f"| 現金 | {last['現金']:,}円 |", ""]
        if state["positions"]:
            lines += ["## 保有中", "", "| コード | 銘柄 | 株数 | 買値 | 終値 | 含み損益 | 保有日数 |", "|---|---|---|---|---|---|---|"]
            for code, p in state["positions"].items():
                lines.append(f"| {code} | {p['name']} | {p['shares']} | {p['price']:,.1f} | {p['last']:,.1f} | "
                             f"{(p['last'] - p['price']) * p['shares']:+,.0f}円 | {p['days']} |")
            lines.append("")
        if state.get("pending"):
            lines += ["## 次の営業日の注文", ""] + [
                f"- {'買い' if o['side'] == 'buy' else '売り'} {o['code']} {o['name']} {o['shares']}株"
                + (f"（指値{o['limit']:,.1f}円）" if o['side'] == 'buy' else "（成行）") + f"：{o['reason']}"
                for o in state["pending"]] + [""]
        lines += ["## 直近の記録（新しい順）", "", "| 日付 | 区分 | コード | 銘柄 | 株数 | 価格 | 理由 |",
                  "|---|---|---|---|---|---|---|"]
        for r in state["journal"][-25:][::-1]:
            lines.append(f"| {r['日付']} | {r['区分']} | {r['コード']} | {r['銘柄名']} | {r['株数']} | {r['価格']} | {r['理由']} |")
        lines += ["", "全記録：[journal.csv](journal.csv)（毎日の判断）・[trades.csv](trades.csv)（確定した取引）・"
                  "[daily.csv](daily.csv)（毎日の資産）"]
    (out / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true")
    ap.add_argument("--today", help="動作確認用：この日を今日とみなす")
    ap.add_argument("--backtest", help="動作確認用：開始日,終了日 で過去を試算（記録しない）")
    ap.add_argument("--preview", action="store_true", help="動作確認用：最新の日に始めたら何を注文するかを表示（記録しない）")
    args = ap.parse_args()

    out = Path("/tmp/claude_league_sample") if args.sample else OUT
    out.mkdir(parents=True, exist_ok=True)
    path = out / "state.json"
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
        "last": None, "cash": RULE["capital"], "positions": {}, "pending": [], "trades": [],
        "journal": [], "daily": [], "peak": RULE["capital"], "rule": RULE}

    names = universe(state, args.sample)
    codes = sorted(names)
    close, open_, vol = sample(codes) if args.sample else fetch(codes)
    codes = [c for c in codes if c in close.columns]
    ind = indicators(close, vol, codes)
    base = close["N225"].get(pd.Timestamp(RULE["base_date"]), np.nan)
    if pd.isna(base):
        print("日経平均の基準日（12/4）の終値が取れません。中止します。")
        return

    if args.preview:
        d = close["N225"].dropna().index[-1]
        tmp = {"cash": RULE["capital"], "positions": {}, "pending": [], "trades": [], "journal": [],
               "peak": RULE["capital"]}
        decide(tmp, d, ind, names, False)
        print(f"対象{len(codes)}銘柄・{d:%Y-%m-%d} に始めた場合の判定:")
        for r in tmp["journal"]:
            print(r["区分"], r["コード"], r["銘柄名"], r["株数"], r["価格"], r["理由"], "|", r["出典・数値"])
        return
    if args.backtest:
        s0, e0 = args.backtest.split(",")
        base = dict(RULE)
        variants = json.loads(os.environ.get("VARIANTS", '[{"market_filter": true}, {"market_filter": false}]'))
        for var in variants:
            RULE.clear(); RULE.update(base); RULE.update(var)
            mf = var
            st = {"cash": RULE["capital"], "positions": {}, "pending": [], "trades": [], "journal": [],
                  "peak": RULE["capital"]}
            eq = []
            ds_list = [d for d in close["N225"].dropna().index if pd.Timestamp(s0) <= d <= pd.Timestamp(e0)]
            for d in ds_list:
                fill_orders(st, d.strftime("%Y-%m-%d"), open_.loc[d, codes], names)
                eq.append(decide(st, d, ind, names, d == ds_list[-1])[0])
            eq = pd.Series(eq, index=ds_list)
            n = close["N225"].loc[ds_list]
            yr = " ".join(f"{y}:{(g.iloc[-1] / g.iloc[0] - 1) * 100:+.0f}%/日経{(n[g.index].iloc[-1] / n[g.index].iloc[0] - 1) * 100:+.0f}%"
                          for y, g in eq.groupby(eq.index.year))
            w = [t for t in st["trades"] if t["損益(円・費用込)"] > 0]
            print(f"{json.dumps(mf, ensure_ascii=False)} {s0}〜{e0}: 損益{eq.iloc[-1] / RULE['capital'] * 100 - 100:+.1f}% "
                  f"最大下落{(eq / eq.cummax() - 1).min() * 100:.1f}% 取引{len(st['trades'])}件 勝ち{len(w)} "
                  f"平均{np.mean([t['損益率(%)'] for t in st['trades']] or [0]):+.2f}% 日経{n.iloc[-1] / n.iloc[0] * 100 - 100:+.1f}% | {yr}")
        RULE.clear(); RULE.update(base)
        return
    now = pd.Timestamp(args.today) if args.today else pd.Timestamp.now(tz=JST).tz_localize(None)
    days = [d for d in close["N225"].dropna().index
            if pd.Timestamp(RULE["start"]) <= d <= pd.Timestamp(RULE["end"])
            and (state["last"] is None or d > pd.Timestamp(state["last"]))
            and (d < now.normalize() or now.hour >= 16)]
    for d in days:
        ds = d.strftime("%Y-%m-%d")
        if close.loc[d, codes].notna().mean() < 0.8:  # データ提供が遅れている日は、次の実行で処理
            print(ds, "の株価がまだ揃っていないので、次の実行で処理します")
            break
        fill_orders(state, ds, open_.loc[d, codes], names)
        equity, dd = decide(state, d, ind, names, ds == RULE["end"])
        n = float(close.at[d, "N225"])
        state["daily"].append({
            "日付": ds, "現金": round(state["cash"]), "株の評価額": round(equity - state["cash"]),
            "総資産": round(equity), "損益率(%)": round((equity / RULE["capital"] - 1) * 100, 2),
            "日経平均": round(n, 2), "日経平均比(%)": round((n / base - 1) * 100, 2),
            "下落率(%)": round(dd * 100, 2), "保有銘柄数": len(state["positions"]),
        })
        state["last"] = ds
        print(ds, f"総資産 {equity:,.0f}円")
    path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    write_csv(out / "journal.csv", state["journal"])
    write_csv(out / "trades.csv", state["trades"])
    write_csv(out / "daily.csv", state["daily"])
    summary(state, out)
    print("記録を書き出しました:", out)


if __name__ == "__main__":
    main()
