"""取引の記録（トレード日誌）。損した・得したときの状況を、あとで振り返れるように残す。

1回の売買（買って売るまで）ごとに、次のことを記録します。
  ・いつ・いくらで・何株・損益（円と%）・何日持ったか・売った理由・買ったときのルール
  ・買うと決めた日／売ると決めた日の「その銘柄の様子」（RSI、平均線との差、出来高、値動きの大きさなど）
  ・そのときの「地合い」（市場全体の調子：TOPIXと日経平均）
  ・持っている間に一番うまくいったとき／一番悪かったとき（最大含み益・最大含み損）
記録は docs/paper.json の trades に入り、全部を docs/trades.csv（Excelで開ける表）にも書き出します。
値段の履歴から計算するので、記録の仕組みができる前に買った銘柄もさかのぼって埋められます。
"""
import csv

import pandas as pd

from trader.strategies import atr_values, rsi_values, trend_template

TOPIX, NIKKEI = "1306", "1321"  # TOPIX連動ETF・日経225連動ETF（市場全体の目安）
RULES = {"breakout": "ブレイクアウト", "pullback": "押し目買い"}

# CSVの列：（見出し, 取り出し方）
COLUMNS = [
    ("売った日", lambda t: t.get("sell_date")),
    ("銘柄コード", lambda t: t.get("code")),
    ("銘柄名", lambda t: t.get("name")),
    ("結果", lambda t: "勝ち" if t.get("pnl_pct", 0) > 0 else "負け"),
    ("損益(円)", lambda t: t.get("pnl_yen")),
    ("損益(%)", lambda t: t.get("pnl_pct")),
    ("売った理由", lambda t: t.get("reason")),
    ("売り方の種類", lambda t: kind(t.get("reason", ""))),
    ("買ったルール", lambda t: RULES.get(t.get("rule"), t.get("rule"))),
    ("買った日", lambda t: t.get("buy_date")),
    ("買値", lambda t: t.get("buy_price")),
    ("売値", lambda t: t.get("sell_price")),
    ("株数", lambda t: t.get("shares")),
    ("損切りライン", lambda t: t.get("stop")),
    ("保有営業日数", lambda t: _g(t, "hold", "days")),
    ("最大含み益(%)", lambda t: _g(t, "hold", "best")),
    ("最大含み損(%)", lambda t: _g(t, "hold", "worst")),
    ("保有中のTOPIX(%)", lambda t: _g(t, "hold", "topix")),
]
SNAP = [  # 買うと決めた日・売ると決めた日、それぞれについて書き出す項目
    ("決めた日", "date"), ("終値", "close"), ("RSI", "rsi"), ("20日平均との差(%)", "ma20"),
    ("75日平均との差(%)", "ma75"), ("200日平均との差(%)", "ma200"), ("20日高値との差(%)", "high20"),
    ("出来高倍率", "vol"), ("ATR(%)", "atr"), ("5日騰落(%)", "ret5"), ("20日騰落(%)", "ret20"),
    ("強い上昇局面", "trend"), ("TOPIX 75日平均との差(%)", "tpx_ma75"), ("TOPIX 5日騰落(%)", "tpx_ret5"),
    ("TOPIX 200日平均より上", "tpx_up"), ("日経 75日平均との差(%)", "nk_ma75"), ("日経 5日騰落(%)", "nk_ret5"),
]
for _side, _label in (("entry", "買い時"), ("exit", "売り時")):
    for _h, _k in SNAP:
        COLUMNS.append((f"{_label}_{_h}", lambda t, s=_side, k=_k: _yn(_g(t, s, k))))


def _g(t, part, key):
    return (t.get(part) or {}).get(key)


def _yn(v):
    return {True: "はい", False: "いいえ"}.get(v, v) if isinstance(v, bool) else v


def kind(reason):
    for k in ("損切り", "利益確定", "売りサイン"):
        if k in reason:
            return k
    return "その他"


def _r(v, n=1):
    return None if v is None or v != v else round(float(v), n)


def _gap(a, b):
    return _r((a / b - 1) * 100) if b and b == b else None


def snapshot(code, day, prices, volumes, highs, lows):
    """day（その日の引け）時点の、その銘柄と地合いの様子。"""
    out = {"date": day.strftime("%Y-%m-%d")}
    if code in prices:
        c = prices[code].loc[:day].dropna()
        if len(c) > 1:
            p = c.iloc[-1]
            v = volumes[code].reindex(c.index) if code in volumes else None
            out.update(close=_r(p), rsi=_r(rsi_values(c).iloc[-1]),
                       ma20=_gap(p, c.tail(20).mean()), ma75=_gap(p, c.tail(75).mean()),
                       ma200=_gap(p, c.tail(200).mean()) if len(c) >= 200 else None,
                       high20=_gap(p, c.iloc[-21:-1].max()),
                       ret5=_gap(p, c.iloc[-6]) if len(c) > 5 else None,
                       ret20=_gap(p, c.iloc[-21]) if len(c) > 20 else None,
                       trend=bool(trend_template(c).iloc[-1]) if len(c) >= 250 else None)
            if v is not None:
                out["vol"] = _r(v.iloc[-1] / v.tail(20).mean(), 2)
            if code in highs:
                a = atr_values(c, highs[code].reindex(c.index), lows[code].reindex(c.index)).iloc[-1]
                out["atr"] = _r(a / p * 100, 2)
    for m, pre in ((TOPIX, "tpx"), (NIKKEI, "nk")):
        if m in prices:
            c = prices[m].loc[:day].dropna()
            if len(c) > 5:
                out[f"{pre}_ma75"] = _gap(c.iloc[-1], c.tail(75).mean())
                out[f"{pre}_ret5"] = _gap(c.iloc[-1], c.iloc[-6])
                if pre == "tpx" and len(c) >= 200:
                    out["tpx_up"] = bool(c.iloc[-1] > c.tail(200).mean())
    return out


def _decided(prices, date):
    """約定した日（date）の前の取引日＝サインが出て、売買を決めた日。"""
    idx = prices.index[prices.index < pd.Timestamp(date)]
    return idx[-1] if len(idx) else None


def fill(state, prices, volumes, highs, lows):
    """記録が欠けている取引・保有銘柄に、値段の履歴から状況を書き足す。"""
    for p in list(state["positions"].items()):
        code, pos = p
        if "entry" not in pos and (d := _decided(prices, pos["buy_date"])) is not None:
            pos["entry"] = snapshot(code, d, prices, volumes, highs, lows)
    for t in state["trades"]:
        code = t["code"]
        if code not in prices:
            continue
        if "entry" not in t and (d := _decided(prices, t["buy_date"])) is not None:
            t["entry"] = snapshot(code, d, prices, volumes, highs, lows)
        if "exit" not in t and (d := _decided(prices, t["sell_date"])) is not None:
            t["exit"] = snapshot(code, d, prices, volumes, highs, lows)
        if "hold" not in t:
            c = prices[code].dropna()
            span = c[(c.index >= pd.Timestamp(t["buy_date"])) & (c.index < pd.Timestamp(t["sell_date"]))]
            tp = prices[TOPIX].dropna() if TOPIX in prices else None
            topix = None
            if tp is not None:
                a, b = tp.loc[:t["buy_date"]], tp.loc[:t["sell_date"]]
                topix = _gap(b.iloc[-1], a.iloc[-2]) if len(a) > 1 and len(b) else None
            t["hold"] = {"days": len(span),
                         "best": _gap(max(span.max(), t["sell_price"]), t["buy_price"]) if len(span) else None,
                         "worst": _gap(min(span.min(), t["sell_price"]), t["buy_price"]) if len(span) else None,
                         "topix": topix}


def write_csv(trades, path):
    """全部の取引を、Excelでそのまま開けるCSVに書き出す（新しい取引が下に増えていく）。"""
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([h for h, _ in COLUMNS])
        for t in trades:
            w.writerow(["" if (v := get(t)) is None else v for _, get in COLUMNS])


# ---------------------------------------------------------------------------
# 買いサインの記録：実際に買った分だけでは件数が少なく、ルールの良し悪しを決めにくい。
# そこで、買いサインが出た銘柄はすべて（上限で見送った分も）記録し、その後5・10・20営業日で
# 値段がどう動いたかを書き足す。「どんな様子のときのサインが当たりやすいか」を調べる材料にする。
SIGNAL_COLUMNS = [("サインの日", "date"), ("銘柄コード", "code"), ("銘柄名", "name"), ("ルール", "rule"),
                  ("どうしたか", "action"), ("5日後(%)", "r5"), ("10日後(%)", "r10"), ("20日後(%)", "r20"),
                  ("20日間の最高(%)", "best20"), ("20日間の最低(%)", "worst20")]


def log_signals(state, day, buys, names, rule, prices, volumes, highs, lows, at=None):
    """その日の買いサインを全部記録する（同じ日・同じ銘柄は1回だけ）。at：さかのぼって処理する日。"""
    log = state.setdefault("signals", [])
    seen = {(s["date"], s["code"]) for s in log}
    pend = {o["code"] for o in state["pending"] if o["side"] == "buy"}
    d = prices.index[-1] if at is None else at
    for code, sig in buys.items():
        if sig != 1 or (day, code) in seen:
            continue
        action = ("買う（翌朝）" if code in pend else
                  "すでに保有" if code in state["positions"] else "上限で見送り")
        log.append({"date": day, "code": code, "name": names.get(code, code), "rule": RULES.get(rule, rule),
                    "action": action, "snap": snapshot(code, d, prices, volumes, highs, lows)})


def waiting_codes(state):
    """その後の値動きをまだ書き足せていないサインの銘柄（値段を取りに行く必要がある）。"""
    return [s["code"] for s in state.get("signals", []) if s.get("r20") is None][-60:]


def fill_signals(state, prices):
    """サインの日の終値から、5・10・20営業日後の終値がどれだけ動いたかを書き足す。"""
    for s in state.get("signals", []):
        if s.get("r20") is not None or s["code"] not in prices:
            continue
        c = prices[s["code"]].dropna()
        after = c[c.index >= pd.Timestamp(s["date"])]
        if after.empty or after.index[0] != pd.Timestamp(s["date"]):
            continue
        base = after.iloc[0]
        for n in (5, 10, 20):
            if len(after) > n:
                s[f"r{n}"] = _gap(after.iloc[n], base)
        win = after.iloc[1:21]
        if len(win):
            s["best20"], s["worst20"] = _gap(win.max(), base), _gap(win.min(), base)


def write_signals_csv(signals, path):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([h for h, _ in SIGNAL_COLUMNS] + [h for h, _ in SNAP[1:]])
        for s in signals:
            w.writerow(["" if s.get(k) is None else s.get(k) for _, k in SIGNAL_COLUMNS]
                       + ["" if (v := _yn((s.get("snap") or {}).get(k))) is None else v for _, k in SNAP[1:]])
