"""プロのスイングトレードの手法を、今の仮想売買と同じ条件で過去にさかのぼって比べる。

  python swing.py           # 本物のデータ（GitHub Actions で実行）
  python swing.py --sample  # 架空データで動作確認

compare.py と同じ条件（資金100万円・1銘柄20万円・最大5銘柄・翌日の始値で売買・片道0.1%・毎週20銘柄を選び直し）で、
「入り方（買い）」と「出方（売り・損切り・利確）」にプロの工夫を足したものを比べます。
判断は引け後に1日1回（終値を見て、翌朝の始値で注文）という前提です。
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

import compare
from trader import screen
from trader.paper import BENCH
from trader.strategies import rsi_values

ROOT = Path(__file__).parent
JST = timezone(timedelta(hours=9))
YEARS = compare.YEARS


# ---------- データ（ATRを計算するため高値・安値も取る） ----------
def fetch(codes, years):
    import yfinance as yf

    tickers = [f"{c}.T" for c in codes]
    keys = ("Close", "Open", "High", "Low", "Volume")
    raw = yf.download(tickers, period=f"{years}y", auto_adjust=True, progress=False,
                      group_by="column", threads=True)
    out = {k: raw[k].copy() for k in keys}
    missing = [t for t in tickers if t not in out["Close"] or out["Close"][t].dropna().empty]
    if missing:
        print(f"{len(missing)} 銘柄を取り直します")
        again = yf.download(missing, period=f"{years}y", auto_adjust=True, progress=False,
                            group_by="column", threads=False)
        for t in missing:
            for k in keys:
                col = again[k].squeeze() if len(missing) == 1 else again[k].get(t)
                if col is not None:
                    out[k][t] = col
    for df in out.values():
        df.columns = [str(c).replace(".T", "") for c in df.columns]
    close = out["Close"].dropna(how="all", axis=1)
    return {k.lower(): out[k].reindex(columns=close.columns) for k in keys}


def sample(codes, years):
    close, open_, volume = compare.sample(codes, years)
    rng = np.random.default_rng(3)
    spread = pd.DataFrame(rng.uniform(0.002, 0.02, close.shape), index=close.index, columns=close.columns)
    return {"close": close, "open": open_, "high": np.maximum(close, open_) * (1 + spread),
            "low": np.minimum(close, open_) * (1 - spread), "volume": volume}


# ---------- 指標 ----------
def indicators(px, code):
    c = px["close"][code]
    h = px["high"][code].fillna(c)
    lo = px["low"][code].fillna(c)
    v = px["volume"][code]
    tr = pd.concat([h - lo, (h - c.shift(1)).abs(), (lo - c.shift(1)).abs()], axis=1).max(axis=1)
    ma = {n: c.rolling(n).mean() for n in (5, 20, 25, 50, 75, 150, 200)}
    return {"c": c, "h": h, "lo": lo, "v": v, "ma": ma, "atr": tr.ewm(alpha=1 / 14, adjust=False).mean(),
            "rsi": rsi_values(c), "rsi2": rsi_values(c, 2), "vavg": v.rolling(20).mean(),
            "high20": c.shift(1).rolling(20).max(), "high250": c.rolling(250).max(),
            "low250": c.rolling(250).min()}


def cross_down(a, level):
    return (a < level) & (a.shift(1) >= level)


def cross_up(a, level):
    return (a > level) & (a.shift(1) <= level)


# ---------- 入り方（買いサイン） ----------
def pullback_in(x):
    """今のルール：75日平均より上で、RSIが50を下回ったら買い。"""
    return cross_down(x["rsi"], 50) & (x["c"] > x["ma"][75])


def pullback_out(x):
    return cross_up(x["rsi"], 75)


def trend_template(x):
    """ミネルヴィニの「トレンドテンプレート」（強い上昇局面＝ステージ2）の簡易版。"""
    m = x["ma"]
    return ((x["c"] > m[50]) & (m[50] > m[150]) & (m[150] > m[200]) & (m[200] > m[200].shift(20))
            & (x["c"] >= x["low250"] * 1.25) & (x["c"] >= x["high250"] * 0.75))


def breakout_in(x):
    """強い上昇局面で、20日間の高値を出来高の増加（普段の1.5倍）を伴って超えたら買い。"""
    return trend_template(x) & cross_up(x["c"], x["high20"]) & (x["v"] > x["vavg"] * 1.5)


def ma25_bounce_in(x):
    """上昇局面（25日平均＞75日平均、75日平均が上向き）で、25日平均まで下げてから反発した日に買い。"""
    m = x["ma"]
    up = (m[25] > m[75]) & (m[75] > m[75].shift(10))
    touched = (x["lo"] <= m[25] * 1.01) | (x["lo"].shift(1) <= m[25].shift(1) * 1.01)
    return up & touched & (x["c"] > m[25]) & (x["c"] > x["h"].shift(1))


def connors_in(x):
    """200日平均より上で、短期RSI（2日）が10未満まで急に売られたら買い。"""
    return (x["c"] > x["ma"][200]) & (x["rsi2"] < 10)


def connors_out(x):
    return x["c"] > x["ma"][5]


def never(x):
    return pd.Series(False, index=x["c"].index)


# ---------- 比べるルール ----------
#   stop   : ("pct", 0.10) = 買値から10%下で損切り / ("atr", 2, 0.10) = 買値からATR×2下（ただし最大10%）
#   trail  : ("atr", 3) = 買ってからの最高値（終値）からATR×3下がったら売り / ("ma", 20) = 20日平均を割ったら売り
#   partial: 2 = 利益が「損切り幅×2」に届いたら半分を売り、残りの損切りを買値に引き上げる
#   regime : True = 市場全体（TOPIX）が200日平均より下の間は新しく買わない
#   risk   : 0.01 = 損切りになったときの損失が資金の1%になるように買う量を決める（上限は1銘柄20万円）
BASE = {"entry": pullback_in, "exit": pullback_out, "stop": ("pct", 0.10)}
BREAKOUT = {"entry": breakout_in, "exit": never, "stop": ("atr", 2, 0.08), "partial": 2, "trail": ("ma", 20)}
PRO_EXIT = {"stop": ("atr", 2, 0.10), "partial": 2, "trail": ("atr", 3)}
RULES = [
    ("今のルール（押し目買い）", "75日平均より上でRSIが50を下回ったら買い、75を上回ったら売り、10%下がったら損切り", BASE),
    ("＋ATR損切り", "損切りを「買値−ATR×2（最大10%）」にする。ATR＝その銘柄の普段の1日の値動きの幅", {**BASE, "stop": ("atr", 2, 0.10)}),
    ("＋分割利確", "利益が損切り幅の2倍に届いたら半分を売り、残りは損切りを買値に引き上げる", {**BASE, "partial": 2, "stop": ("atr", 2, 0.10)}),
    ("＋トレーリング", "買ってからの最高値からATR×3下がったら売る（利益を伸ばしつつ守る）", {**BASE, "trail": ("atr", 3)}),
    ("＋地合いフィルター", "TOPIXが200日平均より下の間は新しく買わない", {**BASE, "regime": True}),
    ("＋プロの出口一式", "ATR損切り＋分割利確＋トレーリング（RSI75の売りも残す）", {**BASE, **PRO_EXIT}),
    ("＋プロの出口一式＋地合い", "上に地合いフィルターも足す", {**BASE, **PRO_EXIT, "regime": True}),
    ("＋プロの出口一式＋リスク1%", "1回の損切りで失うのが資金の1%になるよう買う量を調整", {**BASE, **PRO_EXIT, "risk": 0.01}),
    ("ブレイクアウト（ミネルヴィニ型）", "強い上昇局面で20日高値を出来高増で超えたら買い。損切りATR×2（最大8%）、損切り幅の2倍で半分利確、残りは20日平均割れで売り",
     BREAKOUT),
    ("ブレイクアウト・分割利確なし", "ブレイクアウトの半分利確をやめ、全部を20日平均割れまで持つ", {**BREAKOUT, "partial": None}),
    ("ブレイクアウト・出口を25日平均に", "残りを売る目安を25日平均割れにする（少し長く持つ）", {**BREAKOUT, "trail": ("ma", 25)}),
    ("ブレイクアウト・損切り10%まで", "損切りの上限を8%から10%に広げる", {**BREAKOUT, "stop": ("atr", 2, 0.10)}),
    ("ブレイクアウト・出来高確認なし", "出来高の増加を条件にしない", {**BREAKOUT, "entry": lambda x: trend_template(x) & cross_up(x["c"], x["high20"])}),
    ("押し目買い＋ブレイクアウト併用", "どちらかの買いサインで買い、売りは買った理由の手法に従う（押し目買いを優先）", {"mix": [BASE, BREAKOUT]}),
    ("25日平均で反発（グランビル型）", "上昇局面で25日平均まで下げて反発したら買い。損切りATR×2、分割利確、残りは最高値からATR×3で売り",
     {"entry": ma25_bounce_in, "exit": never, "stop": ("atr", 2, 0.10), "partial": 2, "trail": ("atr", 3)}),
    ("短期急落の買い（コナーズ型）", "200日平均より上で2日RSIが10未満なら買い、5日平均を上回ったら売り、10%で損切り",
     {"entry": connors_in, "exit": connors_out, "stop": ("pct", 0.10)}),
]


# ---------- 仮想売買の再現 ----------
def simulate(ind, px, picks, days, rule, regime_ok, capital, slots, cost=0.001):
    slot = capital / slots
    close, open_ = px["close"], px["open"]
    subs = rule.get("mix", [rule])  # 「併用」は、買った理由ごとにその手法の出口を使う
    entry = [{c: r["entry"](x).fillna(False) for c, x in ind.items()} for r in subs]
    exit_ = [{c: r["exit"](x).fillna(False) for c, x in ind.items()} for r in subs]
    cash, pos, pending, watch = float(capital), {}, [], []
    equity, trades = [], []
    for d in days:
        watch = picks.get(d, watch)
        value_prev = cash + sum(p["n"] * p["last"] for p in pos.values())
        # 1. 前日に決めた注文を、今日の始値で約定
        for side, code, frac, k in pending:
            p = open_.at[d, code]
            if not p == p:
                continue
            if side == "buy" and code not in pos:
                atr = ind[code]["atr"].iloc[ind[code]["atr"].index.get_indexer([d])[0] - 1]
                rule = subs[k]
                kind = rule["stop"]
                stop = p * (1 - kind[1]) if kind[0] == "pct" else max(p - kind[1] * atr, p * (1 - kind[2]))
                budget = min(slot, cash)
                if rule.get("risk"):
                    budget = min(budget, value_prev * rule["risk"] / max((p - stop) / p, 0.01))
                n = int(budget // (p * (1 + cost)))
                if n > 0:
                    cash -= n * p * (1 + cost)
                    pos[code] = {"n": n, "bp": p, "stop": stop, "risk": p - stop, "top": p,
                                 "half": False, "last": p, "k": k}
            elif side == "sell" and code in pos:
                q = pos[code]
                n = q["n"] if frac == 1 else q["n"] // 2
                if n <= 0:
                    continue
                cash += n * p * (1 - cost)
                trades.append((p * (1 - cost) / (q["bp"] * (1 + cost)) - 1, n * q["bp"]))
                q["n"] -= n
                if q["n"] == 0:
                    pos.pop(code)
                else:
                    q["half"], q["stop"] = True, max(q["stop"], q["bp"])
        pending = []
        # 2. 終値を見て、翌営業日の注文を決める
        for code, q in pos.items():
            c = close.at[d, code]
            if not c == c:
                continue
            x, rule = ind[code], subs[q["k"]]
            q["last"], q["top"] = c, max(q["top"], c)
            sell = c <= q["stop"] or exit_[q["k"]][code].get(d, False)
            tr = rule.get("trail")
            if tr and tr[0] == "atr":
                sell |= c <= q["top"] - tr[1] * x["atr"].get(d, np.nan)
            elif tr and tr[0] == "ma":
                sell |= c < x["ma"][tr[1]].get(d, np.nan)
            if sell:
                pending.append(("sell", code, 1, q["k"]))
            elif rule.get("partial") and not q["half"] and c >= q["bp"] + rule["partial"] * q["risk"]:
                pending.append(("sell", code, 0.5, q["k"]))
        holding = len(pos) - sum(1 for s in pending if s[2] == 1)
        for code in watch:
            if holding >= slots:
                break
            if code in pos or code not in entry[0] or not close.at[d, code] == close.at[d, code]:
                continue
            for k, r in enumerate(subs):
                if (not r.get("regime") or regime_ok.get(d, True)) and entry[k][code].get(d, False):
                    pending.append(("buy", code, 1, k))
                    holding += 1
                    break
        value = cash + sum(q["n"] * q["last"] for q in pos.values())
        equity.append((d, value, (value - cash) / value))
    eq = pd.DataFrame(equity, columns=["date", "value", "invested"]).set_index("date")
    return eq, trades


def stats(eq, trades, years):
    s = compare.stats(eq, [t for t, _ in trades], years)
    w = [a for a, _ in trades if a > 0]
    lo = [a for a, _ in trades if a <= 0]
    s["avg_win"] = np.mean(w) * 100 if w else np.nan
    s["avg_loss"] = np.mean(lo) * 100 if lo else np.nan
    return s


def main():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    pcfg, rules = cfg["paper"], cfg["research"]["screen"]
    names = screen.universe()
    is_sample = "--sample" in sys.argv
    px = (sample if is_sample else fetch)(list(names) + [BENCH], YEARS + 2)
    if BENCH not in px["close"]:
        raise SystemExit("市場全体の値段（1306）が取れませんでした")
    for k in ("close", "open", "high", "low"):
        px[k] = compare.clean(px[k])
    bench = px["close"][BENCH].ffill()
    med = bench.rolling(5, center=True, min_periods=1).median()
    bench = bench.mask((bench / med - 1).abs() > 0.3).ffill()
    px = {k: v.drop(columns=[BENCH], errors="ignore") for k, v in px.items()}
    close = px["close"]
    end = close.index[-1]
    days = close.index[close.index >= end - timedelta(days=365 * YEARS)]
    print(f"期間 {days[0]:%Y-%m-%d}〜{end:%Y-%m-%d}、対象 {close.shape[1]} 銘柄")
    picks = compare.weekly_picks(close, px["volume"], rules, days)
    ind = {c: indicators(px, c) for c in close.columns}
    regime_ok = (bench > bench.rolling(200).mean())

    cuts = [end - timedelta(days=365 * k) for k in range(YEARS, -1, -1)]
    rows, yearly = [], {}
    b = bench.reindex(days).ffill()
    for label, desc, rule in RULES + [("（参考）TOPIXをずっと保有", "市場全体に連動するETF（1306）を持ち続ける", None)]:
        if rule is None:
            eq, trades = pd.DataFrame({"value": b, "invested": 1.0}), []
        else:
            eq, trades = simulate(ind, px, picks, days, rule, regime_ok, pcfg["capital"], pcfg["max_positions"])
        s = stats(eq, trades, YEARS)
        s.update({"rule": label, "desc": desc})
        rows.append(s)
        yr = []
        for a, z in zip(cuts[:-1], cuts[1:]):
            part = eq["value"][(eq.index >= a) & (eq.index <= z)]
            yr.append((part.iloc[-1] / part.iloc[0] - 1) * 100 if len(part) > 1 else np.nan)
        yearly[label] = yr
        print(label, {k: round(v, 1) for k, v in s.items() if isinstance(v, float)})
    write(pd.DataFrame(rows), yearly, cuts, days, is_sample, pcfg)


def write(df, yearly, cuts, days, is_sample, pcfg):
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    bench = df.iloc[-1]
    out = [f"# プロのスイング手法の比較（{now}）", ""]
    if is_sample:
        out += ["**※架空データでの動作確認です。数字に意味はありません。**", ""]
    out += [f"期間：{days[0]:%Y年%m月%d日}〜{days[-1]:%Y年%m月%d日}（約{YEARS}年）。"
            f"今の仮想売買と同じ条件（資金{pcfg['capital'] // 10000}万円・最大{pcfg['max_positions']}銘柄・"
            "翌日の始値で売買・手数料など片道0.1%・毎週20銘柄を選び直し）で再現しました。判断は引け後に1日1回です。", "",
            "## 1. 4年間の成績", "",
            "| ルール | 1年あたり | 最大の落ち込み | TOPIXとの差 | 売買回数/年 | 勝率 | 勝ちの平均 | 負けの平均 | 株に入っていた割合 |",
            "|---|---|---|---|---|---|---|---|---|"]
    for r in df.itertuples():
        f = (lambda v, fmt="{:+.1f}%": "-" if v != v else fmt.format(v))
        out.append(f"| {r.rule} | **{r.annual:+.1f}%** | {r.dd:.1f}% | {r.annual - bench['annual']:+.1f} | "
                   f"{r.trades_y:.0f}回 | {f(r.win, '{:.0f}%')} | {f(r.avg_win)} | {f(r.avg_loss)} | {r.invested:.0f}% |")
    out += ["", "## 2. 1年ごとの損益", "",
            "| ルール | " + " | ".join(f"{a:%Y/%m}〜{z:%Y/%m}" for a, z in zip(cuts[:-1], cuts[1:])) + " | TOPIXに勝った年 |",
            "|---|" + "---|" * len(cuts)]
    by = yearly[bench["rule"]]
    for label, yr in yearly.items():
        wins = sum(1 for x, y in zip(yr, by) if x > y)
        out.append(f"| {label} | " + " | ".join(f"{x:+.1f}%" for x in yr) + f" | {wins}/{len(yr)} |")
    out += ["", "## ルールの中身", ""] + [f"- **{r.rule}**：{r.desc}" for r in df.itertuples()]
    out += ["", "## 注意",
            "- 損切り・利確・トレーリングはすべて「終値で判断→翌朝の始値で売る」で計算しています（日中は見られない前提）。",
            "- 「最大の落ち込み」は、資金が一番高かったときから一番下がったときまでの下落率です。",
            "- 銘柄の一覧は「今」の東証の区分を使っているため、成績はやや良く見えがちです。",
            "- たくさんの案を同じ期間で試すと、たまたま良く見える案が出やすくなります。1年ごとの安定性も合わせて見てください。",
            "- 過去の成績は将来の利益を保証しません。"]
    (ROOT / "docs" / "swing.md").write_text("\n".join(out), encoding="utf-8")
    print("\n".join(out))


if __name__ == "__main__":
    main()
