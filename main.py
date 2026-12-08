"""AIトレーダー 段階1：分析・LINE通知。

使い方:
  python main.py           # 本物の株価で実行
  python main.py --sample  # 架空の株価で動作確認（ネット不要）
  python main.py --always  # サインがなくてもLINEに送る（通知の試し用）
  ※仮想売買の記録は docs/paper.json（--sample のときは docs/paper_sample.json）
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from inspect import signature

import yaml

from trader import backtest, data, journal, judge, notify, paper, report
from trader.strategies import STRATEGIES, atr_values

ROOT = Path(__file__).parent
JST = timezone(timedelta(hours=9))


def main():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    stocks = cfg["watchlist"]
    auto = ROOT / "docs" / "watchlist.yaml"
    if cfg.get("watchlist_source") == "auto" and auto.exists():
        stocks = yaml.safe_load(auto.read_text(encoding="utf-8"))["watchlist"]
        print(f"自動で選んだ {len(stocks)} 銘柄を使います")
    years = cfg["backtest"]["years"]
    names = {str(s["code"]): s["name"] for s in stocks}
    docs = ROOT / "docs"
    docs.mkdir(exist_ok=True)
    sample = "--sample" in sys.argv
    paper_path = docs / ("paper_sample.json" if sample else "paper.json")
    held = paper.load(paper_path, 0, "", 1)["positions"] if paper_path.exists() else {}
    for c, p in held.items():
        names.setdefault(c, p["name"])
    pend = paper.load(paper_path, 0, "", 1)["pending"] if paper_path.exists() else []
    for o in pend:  # 週末に銘柄を選び直して一覧から外れた銘柄も、注文に残した名前で表示する
        if o.get("name"):
            names.setdefault(o["code"], o["name"])
    # 過去の買いサインで、その後の値動きをまだ記録できていない銘柄も取る
    waiting = journal.waiting_codes(paper.load(paper_path, 0, "", 1)) if paper_path.exists() else []
    codes = list(dict.fromkeys([str(s["code"]) for s in stocks] + list(held) + [o["code"] for o in pend] + waiting
                               + [paper.BENCH, journal.NIKKEI]))
    back = int(sys.argv[sys.argv.index("--days-back") + 1]) if "--days-back" in sys.argv else 0
    prices, opens, volumes, highs, lows = (data.sample_ohlc(codes, years, days_back=back, hl=True) if sample
                                           else data.fetch_prices(codes, years, hl=True))
    if not sample:
        # 取引時間中（15:40より前）の今日の値段は途中経過なので使わない
        now = datetime.now(JST)
        cutoff = now.date() if (now.hour, now.minute) >= (15, 40) else now.date() - timedelta(days=1)
        keep = [d.date() <= cutoff for d in prices.index]
        prices, opens, volumes, highs, lows = (x[keep] for x in (prices, opens, volumes, highs, lows))
        print(f"株価データの最新日: {prices.index[-1].date()}（実行時刻 {now:%Y-%m-%d %H:%M} 日本時間）")
    start = prices.index[-1] - timedelta(days=365 * years)

    # 新しい取引日の値段がまだ無い（休場日・すでに処理済み）なら何もしない。
    # 「今日の日付」で比べると、GitHubの実行が遅れて日付をまたいだときに平日まで休んでしまうため、
    # 仮想売買の記録（最後に処理した日）と比べる。古い日付に戻って処理し直すこともしない。
    latest = prices.index[-1].strftime("%Y-%m-%d")
    done = paper.load(paper_path, 0, "", 1).get("last_date") if paper_path.exists() else None
    if not sample and "--always" not in sys.argv and done and latest <= done:
        print(f"最新の取引日（{latest}）はすでに処理済み、または東証が休みのため、判定・仮想売買・通知を休みます。")
        return

    results, combined, sells, ai_log, sigs = [], {}, {}, [], {}
    # 持っている銘柄は「買ったときのルール」の売りサインで売る。切り替え前に買った銘柄・出した注文は押し目買いのルール
    used = [p.get("rule", "pullback") for p in held.values()] + \
        [o.get("rule", "pullback") for o in pend if o["side"] == "buy"]
    keys = list(dict.fromkeys(cfg["strategies"] + used))
    for key in keys:
        title, func = STRATEGIES[key]
        params = cfg.get("params", {}).get(key, {})
        rows = []
        sells[key] = set()
        for code in codes:
            if code in (paper.BENCH, journal.NIKKEI):
                continue
            if code not in prices or prices[code].dropna().empty:
                print(f"{code} の株価が取れませんでした。コードを確認してください。")
                continue
            close = prices[code].dropna()
            extra = {"volume": volumes[code].reindex(close.index)} if "volume" in signature(func).parameters else {}
            sig = func(close, **params, **extra)
            sigs.setdefault(key, {})[code] = sig  # 取りこぼした日をさかのぼって処理するときに使う
            today = int(sig.iloc[-1]) if sig.index[-1] == prices.index[-1] else 0
            if today == -1:
                sells[key].add(code)
            if key not in cfg["strategies"]:
                continue  # 切り替え前のルールは、持っている銘柄の売り判定だけに使う
            if today == 1:
                combined[code] = 1
            if code not in names or code in held and code not in [str(s["code"]) for s in stocks]:
                continue  # 監視対象外の保有銘柄は、仮想売買の判定だけに使う
            bt = backtest.run(close[close.index >= start], sig, cfg["backtest"]["budget"])
            rows.append({"code": code, "name": names[code], "price": close.iloc[-1],
                         "signal": today, "bt": bt, "close": close})
        if key in cfg["strategies"]:
            results.append((title, rows))

    # 今日の判断（買い・売り・保有継続・様子見）と、買うときの損切りの幅（ATR）
    atr, atr_all = {}, {}
    for code in codes:
        if code in prices and not prices[code].dropna().empty:
            atr_all[code] = atr_values(prices[code], highs[code], lows[code])
            atr[code] = float(atr_all[code].iloc[-1])

    # 仮想売買
    day = prices.index[-1].strftime("%Y-%m-%d")
    last_close = prices.iloc[-1].to_dict()
    last_open = opens.iloc[-1].to_dict()
    state = paper.load(paper_path, cfg["paper"]["capital"], day, last_close[paper.BENCH])
    # 取りこぼした取引日（深夜の実行でその日の株価がまだ取れず休んだ日など）を、古い順にさかのぼって処理する。
    # こうすると、実行が遅れても1日も飛ばさずに仮想売買と記録が続く（さかのぼるのは最大10日分）。
    events = []
    if done:
        missed = [d for d in prices.index[:-1] if d.strftime("%Y-%m-%d") > done][-10:]
        rule = cfg["strategies"][0]
        for d in missed:
            ds = d.strftime("%Y-%m-%d")
            buys_d = {c: 1 for c, sg in sigs.get(rule, {}).items() if d in sg.index and sg.loc[d] == 1}
            sells_d = {k: {c for c, sg in v.items() if d in sg.index and sg.loc[d] == -1} for k, v in sigs.items()}
            atr_d = {c: float(a.loc[d]) for c, a in atr_all.items() if d in a.index}
            ev = paper.step(state, ds, prices.loc[d].to_dict(), opens.loc[d].to_dict(), buys_d, names,
                            cfg["paper"], atr=atr_d, rule=rule, sells=sells_d)
            journal.log_signals(state, ds, buys_d, names, rule, prices, volumes, highs, lows, at=d)
            events += [f"（{ds[5:]}分）{e}" for e in ev if not e.startswith("📝")]
            print(f"取りこぼしていた {ds} を処理しました")
    events += paper.step(state, day, last_close, last_open, combined, names, cfg["paper"],
                        atr=atr, rule=cfg["strategies"][0], sells=sells)
    # 取引の記録：買った・売ったときの様子を書き足し、全取引を表（CSV）に書き出す
    journal.fill(state, prices, volumes, highs, lows)
    journal.write_csv(state["trades"], docs / ("trades_sample.csv" if sample else "trades.csv"))
    # 買いサインはすべて（見送った分も）記録し、その後の値動きを書き足す
    journal.log_signals(state, day, combined, names, cfg["strategies"][0], prices, volumes, highs, lows)
    journal.fill_signals(state, prices)
    journal.write_signals_csv(state["signals"], docs / ("signals_sample.csv" if sample else "signals.csv"))
    alerts = judge.lines(cfg, stocks, names, state, combined, prices, volumes, atr)
    state.setdefault("ai_log", []).extend(ai_log)
    state["ai_log"] = state["ai_log"][-30:]
    paper.save(paper_path, state)

    updated = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    out = docs / "index.html"
    out.write_text(report.build(results, updated, years, state), encoding="utf-8")
    print(f"結果画面を作りました: {out}")

    if alerts or events or not cfg["notify"]["only_when_signal"] or "--always" in sys.argv:
        body = "\n".join(alerts)
        extra = ("\n\n【仮想売買】\n" + "\n".join(events)) if events else "\n"
        notify.send_line(f"📈 AIトレーダー {updated}\n{body}{extra}\n{paper.summary(state)}")
    else:
        print("今日はサインも仮想売買もないため、LINEは送りません。")


if __name__ == "__main__":
    main()
