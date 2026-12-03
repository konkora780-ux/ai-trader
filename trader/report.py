"""スマホでも見やすい結果画面（docs/index.html）を作る。"""
import html

SIGNAL_LABEL = {1: ("買いサイン", "buy"), -1: ("売りサイン", "sell"), 0: ("サインなし", "none")}

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--text:#1d2330;--sub:#667085;--line:#e4e7ec;
--buy:#c0392b;--buybg:#fdecea;--sell:#1f6fb2;--sellbg:#e8f1fb;--spark:#475467}
@media (prefers-color-scheme:dark){:root{--bg:#14171c;--card:#1d2128;--text:#e8eaee;
--sub:#98a2b3;--line:#2e343e;--buy:#ff7a6b;--buybg:#3a1f1c;--sell:#6fb3ff;--sellbg:#1a2a3d;--spark:#aab3c2}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font-family:system-ui,-apple-system,"Hiragino Sans","Yu Gothic UI",sans-serif;line-height:1.6}
main{max-width:960px;margin:0 auto;padding:16px}h1{font-size:1.4rem;margin:.2em 0}
h2{font-size:1.1rem;margin:1.6em 0 .6em;border-left:4px solid var(--sub);padding-left:8px}
.meta{color:var(--sub);font-size:.85rem}.grid{display:grid;gap:12px;
grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px}
.top{display:flex;justify-content:space-between;align-items:center;gap:8px}
.name{font-weight:600}.code{color:var(--sub);font-size:.8rem}.price{font-size:1.2rem;font-weight:600}
.badge{font-size:.8rem;padding:2px 10px;border-radius:999px;white-space:nowrap}
.buy{background:var(--buybg);color:var(--buy)}.sell{background:var(--sellbg);color:var(--sell)}
.none{background:var(--line);color:var(--sub)}svg{width:100%;height:48px;display:block;margin:6px 0}
dl{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;margin:0;font-size:.85rem}
dt{color:var(--sub)}table{width:100%;border-collapse:collapse;margin-top:12px;font-size:.85rem}
th,td{text-align:left;padding:4px 6px;border-bottom:1px solid var(--line)}th{color:var(--sub);font-weight:500}dd{margin:0;text-align:right}.note{color:var(--sub);font-size:.8rem;margin-top:24px}
.scroll{overflow-x:auto}.scroll th,.scroll td{white-space:nowrap}.up{color:var(--buy)}.down{color:var(--sell)}
.card p{margin:.4em 0;font-size:.85rem}a{color:var(--sell)}
"""

ENTRY_ROWS = [  # 勝ち・負けの比較に使う「買ったときの様子」
    ("RSI", "rsi", ""), ("20日平均との差", "ma20", "%"),
    ("75日平均との差", "ma75", "%"), ("20日高値との差", "high20", "%"), ("出来高倍率", "vol", "倍"),
    ("ATR", "atr", "%"), ("TOPIX 75日平均との差", "tpx_ma75", "%"),
    ("日経 75日平均との差", "nk_ma75", "%"),
]


def _avg(vals):
    vals = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return sum(vals) / len(vals) if vals else None


def _num(v, unit="", sign=False):
    if v is None:
        return "—"
    d = 0 if unit in ("円", "日") else 1
    return (f"{v:+,.{d}f}" if sign else f"{v:,.{d}f}") + unit


def _cls(v):
    return "" if not v else ("up" if v > 0 else "down")


def _mood(e):
    """買ったときの様子を短い言葉にする。"""
    if not e:
        return "—"
    parts = []
    if e.get("rsi") is not None:
        parts.append(f"RSI{e['rsi']:.0f}")
    if e.get("vol") is not None:
        parts.append(f"出来高{e['vol']:.1f}倍")
    if e.get("tpx_ma75") is not None:
        parts.append("地合い良" if e["tpx_ma75"] > 0 else "地合い悪")
    return "・".join(parts) or "—"


def _journal(state):
    """取引の記録（振り返り）：損した・得したときの状況の一覧と、勝ち・負けの違い。"""
    if not state or not state.get("equity"):
        return ""
    from trader.journal import kind
    trades = state["trades"]
    out = ["<h2>取引の記録（損した・得したときの振り返り）</h2><div class='card'>"]
    if trades:
        win = [t for t in trades if t["pnl_pct"] > 0]
        lose = [t for t in trades if t["pnl_pct"] <= 0]
        total = sum(t.get("pnl_yen") or 0 for t in trades)
        days = lambda ts: _avg([(t.get("hold") or {}).get("days") for t in ts])
        kinds = {}
        for t in trades:
            k = kinds.setdefault(kind(t["reason"]), [0, 0])
            k[0] += 1
            k[1] += t.get("pnl_yen") or 0
        out.append(
            f"<dl><dt>売買の合計損益</dt><dd class='{_cls(total)}'>{total:+,.0f} 円</dd>"
            f"<dt>勝ち・負け</dt><dd>{len(win)}勝 {len(lose)}敗</dd>"
            f"<dt>勝ったときの平均</dt><dd>{_num(_avg([t.get('pnl_yen') for t in win]), '円', True)}"
            f"（{_num(_avg([t['pnl_pct'] for t in win]), '%', True)}）</dd>"
            f"<dt>負けたときの平均</dt><dd>{_num(_avg([t.get('pnl_yen') for t in lose]), '円', True)}"
            f"（{_num(_avg([t['pnl_pct'] for t in lose]), '%', True)}）</dd>"
            f"<dt>平均の保有日数（勝ち／負け）</dt><dd>{_num(days(win), '日')}／{_num(days(lose), '日')}</dd>"
            + "".join(f"<dt>{html.escape(k)}で売った</dt><dd>{n}回・{y:+,.0f}円</dd>" for k, (n, y) in kinds.items())
            + "</dl>")
        cmp_rows = "".join(
            f"<tr><td>{label}</td><td>{_num(_avg([(t.get('entry') or {}).get(k) for t in win]), u, u == '%')}</td>"
            f"<td>{_num(_avg([(t.get('entry') or {}).get(k) for t in lose]), u, u == '%')}</td></tr>"
            for label, k, u in ENTRY_ROWS)
        out.append(f"<p>買ったときの様子を、勝った取引と負けた取引で比べた平均です。回数が増えるほど、"
                   f"ルールの直しどころが見えてきます。（RSI：70超は買われすぎ・30未満は売られすぎ。"
                   f"出来高倍率：普段の何倍売買されたか。ATR：普段の1日の値動きの大きさ。"
                   f"TOPIX・日経：市場全体の調子＝地合い、プラスなら上向き）</p><div class='scroll'><table><tr><th>買ったときの様子</th>"
                   f"<th>勝ち（{len(win)}回）</th><th>負け（{len(lose)}回）</th></tr>{cmp_rows}</table></div>")
        rows = "".join(
            f"<tr><td>{t['sell_date'][5:]}</td><td>{html.escape(t['name'])}</td>"
            f"<td class='{_cls(t['pnl_pct'])}'>{_num(t.get('pnl_yen'), '円', True)}</td>"
            f"<td class='{_cls(t['pnl_pct'])}'>{t['pnl_pct']:+.1f}%</td>"
            f"<td>{_num((t.get('hold') or {}).get('days'), '日')}</td>"
            f"<td>{_num((t.get('hold') or {}).get('best'), '%', True)}／{_num((t.get('hold') or {}).get('worst'), '%', True)}</td>"
            f"<td>{html.escape(t['reason'])}</td><td>{_mood(t.get('entry'))}</td></tr>" for t in reversed(trades))
        out.append(f"<div class='scroll'><table><tr><th>売った日</th><th>銘柄</th><th>損益</th><th>%</th>"
                   f"<th>保有</th><th>最大含み益／損</th><th>売った理由</th><th>買ったときの様子</th></tr>{rows}</table></div>")
    else:
        out.append("<p>まだ売り終わった取引はありません。売るたびに、ここと表（CSV）に記録が1行ずつ増えていきます。</p>")
    if state["positions"]:
        rows = "".join(
            f"<tr><td>{html.escape(p['name'])}</td><td>{p['buy_date'][5:]}</td><td>{_mood(p.get('entry'))}</td>"
            f"<td>{_num((p.get('entry') or {}).get('ma20'), '%', True)}</td>"
            f"<td>{_num((p.get('entry') or {}).get('atr'), '%')}</td></tr>" for p in state["positions"].values())
        out.append(f"<p>今持っている銘柄を買ったときの様子（売ったら上の記録に移ります）</p><div class='scroll'><table>"
                   f"<tr><th>銘柄</th><th>買った日</th><th>様子</th><th>20日平均との差</th><th>ATR</th></tr>{rows}</table></div>")
    sig = state.get("signals", [])
    done = [x for x in sig if x.get("r20") is not None]
    hit = sum(1 for x in done if x["r20"] > 0)
    out.append(f"<p>買いサインは、上限で見送った分も含めて全部記録し、その後5・10・20営業日の値動きを追っています"
               f"（これまで{len(sig)}件、20日たった{len(done)}件のうち上がったのは"
               f"{f'{hit}件（{hit / len(done) * 100:.0f}%）' if done else '—'}）。</p>")
    out.append("<p>全部の項目（買い時・売り時のRSI、平均線との差、出来高、地合いなど約50項目）は "
               "<a href='trades.csv' download>取引の記録（CSV）</a>、買いサインの記録は "
               "<a href='signals.csv' download>買いサインの記録（CSV）</a> をダウンロードすると、Excelで見られます。</p></div>")
    return "".join(out)


def _spark(series):
    s = series.dropna().tail(120)
    lo, hi = s.min(), s.max()
    rng = (hi - lo) or 1
    pts = " ".join(f"{i * 300 / max(len(s) - 1, 1):.1f},{46 - (v - lo) / rng * 44:.1f}"
                   for i, v in enumerate(s))
    return (f'<svg viewBox="0 0 300 48" preserveAspectRatio="none" aria-label="直近の値動き">'
            f'<polyline fill="none" stroke="var(--spark)" stroke-width="1.5" points="{pts}"/></svg>')


def _pct(v):
    return "—" if v is None else f"{v:+.1f}%"


def _ai(state):
    log = state.get("ai_log", [])[-8:]
    if not log:
        return ""
    rows = "".join(f"<tr><td>{a['date'][5:]}</td><td>{html.escape(a['name'])}</td>"
                   f"<td>{'買う' if a.get('decision') == 'buy' else '見送り'}</td>"
                   f"<td>{html.escape(str(a.get('reason', '')))}</td></tr>" for a in reversed(log))
    return f"<table><tr><th>日付</th><th>AI判断</th><th>結論</th><th>理由</th></tr>{rows}</table>"


def _paper(state):
    if not state or not state.get("equity"):
        return ""
    last, cap = state["equity"][-1], state["capital"]
    ret, bench = (last["value"] / cap - 1) * 100, (last["bench"] / cap - 1) * 100
    hist = [e["value"] for e in state["equity"]]
    rows = "".join(
        f"<tr><td>{html.escape(p['name'])}</td><td>{p['shares']}株</td><td>{p['buy_price']:,.0f}円</td>"
        f"<td>{p['buy_date']}</td><td>{p.get('stop', 0):,.0f}円</td></tr>" for p in state["positions"].values()) or \
        "<tr><td colspan='5'>まだ持っている銘柄はありません</td></tr>"
    pend = "、".join(f"{o['code']}を{'買い' if o['side'] == 'buy' else '売り'}" for o in state["pending"]) or "なし"
    wins = sum(1 for t in state["trades"] if t["pnl_pct"] > 0)
    rate = f"{wins / len(state['trades']) * 100:.0f}%" if state["trades"] else "—"
    import pandas as pd
    spark = _spark(pd.Series(hist)) if len(hist) > 1 else ""
    return (f"<h2>仮想売買の成績（{state['start_date']}開始・本物のお金は使っていません）</h2>"
            f"<div class='card'><div class='top'><div><div class='code'>評価額</div>"
            f"<div class='price'>{last['value']:,} 円</div></div><span class='badge {'buy' if ret >= 0 else 'sell'}'>"
            f"{ret:+.1f}%</span></div>{spark}<dl><dt>市場全体（TOPIX）をずっと保有</dt><dd>{bench:+.1f}%</dd>"
            f"<dt>現金</dt><dd>{state['cash']:,.0f} 円</dd><dt>売買した回数・勝率</dt>"
            f"<dd>{len(state['trades'])}回・{rate}</dd><dt>次の営業日の注文予定</dt><dd>{pend}</dd></dl>"
            f"<table><tr><th>持っている銘柄</th><th>株数</th><th>買値</th><th>買った日</th><th>損切りライン</th></tr>{rows}</table>"
            + _ai(state) + "</div>")


def build(rows_by_strategy, updated, years, state=None):
    parts = [f"<!doctype html><html lang='ja'><head><meta charset='utf-8'>"
             f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
             f"<title>AIトレーダー</title><style>{CSS}</style></head><body><main>"
             f"<h1>AIトレーダー 今日のサイン</h1><div class='meta'>更新：{updated}"
             f"（直近の終値で判定）</div>", _paper(state), _journal(state)]
    for title, rows in rows_by_strategy:
        parts.append(f"<h2>{html.escape(title)}</h2><div class='grid'>")
        for r in rows:
            label, cls = SIGNAL_LABEL[r["signal"]]
            bt = r["bt"]
            parts.append(
                f"<div class='card'><div class='top'><div><div class='name'>{html.escape(r['name'])}</div>"
                f"<div class='code'>{r['code']}</div></div><span class='badge {cls}'>{label}</span></div>"
                f"<div class='price'>{r['price']:,.1f} 円</div>{_spark(r['close'])}"
                f"<dl><dt>過去{years}年の試運転</dt><dd>{_pct(bt['return_pct'])}</dd>"
                f"<dt>ずっと持っていたら</dt><dd>{_pct(bt['hold_pct'])}</dd>"
                f"<dt>売買回数・勝率</dt><dd>{bt['trades']}回・{_pct(bt['win_rate']).lstrip('+')}</dd></dl></div>")
        parts.append("</div>")
    parts.append("<p class='note'>これは投資判断の参考情報で、利益を保証するものではありません。"
                 "試運転の成績は手数料・税金を含みません。</p></main></body></html>")
    return "".join(parts)
