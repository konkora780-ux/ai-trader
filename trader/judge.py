"""今日の判断を「買い・売り・保有継続・様子見」の4つに分けて、LINE用の文にする。

  🔴買い　　：今日買いサインが出た（明日の朝に買う）
  🔵売り　　：持っている銘柄に売りサイン、または損切りラインを割った（明日の朝に売る）
  🟢保有継続：持っている銘柄で、売る理由がまだない
  ⚪様子見　：持っていない銘柄で、買う条件がそろっていない（何が足りないかも書く）
"""
from trader.paper import stop_price
from trader.strategies import breakout_parts

SELL_WHY = {"breakout": "終値が20日平均を割った", "pullback": "RSIが75を超えた"}


def lines(cfg, stocks, names, state, buys, prices, volumes, atr):
    params = cfg.get("params", {}).get("breakout", {})
    vol_mult = params.get("vol_mult", 1.5)
    pos, pend = state["positions"], {o["code"]: o for o in state["pending"]}
    buy, sell, hold, wait, other = [], [], [], [], 0
    for code in dict.fromkeys(list(pos) + [str(s["code"]) for s in stocks]):
        if code not in prices or prices[code].dropna().empty:
            continue
        close = prices[code].dropna()
        price = close.iloc[-1]
        name = f"{names.get(code, pos.get(code, {}).get('name', code))}（{code}）"
        if code in pos:
            p = pos[code]
            chg = (price / p["buy_price"] - 1) * 100
            o = pend.get(code)
            if o and o["side"] == "sell":
                why = o["reason"] if "損切り" in o["reason"] else SELL_WHY.get(p.get("rule"), "売りサイン")
                sell.append(f"🔵売り {name} {price:,.0f}円（買値から{chg:+.1f}%・{why}）")
            else:
                hold.append(f"🟢保有継続 {name} {price:,.0f}円（買値から{chg:+.1f}%・損切りライン {p['stop']:,.0f}円）")
            continue
        if buys.get(code) == 1:
            vr = (volumes[code] / volumes[code].rolling(20).mean()).iloc[-1]
            line = f"🔴買い {name} {price:,.0f}円（20日高値を出来高{vr:.1f}倍で更新・損切りライン目安 {stop_price(price, atr.get(code), cfg['paper']):,.0f}円）"
            if not (code in pend and pend[code]["side"] == "buy"):
                line += "※持てる上限のため見送り"
            buy.append(line)
            continue
        part = breakout_parts(close, volumes[code].reindex(close.index), **params).iloc[-1]
        if not part["trend"]:
            other += 1
            continue
        gap = (part["high"] / price - 1) * 100
        if gap > 0:
            wait.append((gap, f"・{name}：20日高値まであと{gap:.1f}%"))
        else:
            wait.append((0, f"・{name}：高値は超えたが出来高が足りない（{part['vol_ratio']:.1f}倍／{vol_mult}倍以上が必要）"))
    out = ["【今日の判断】"] + buy + sell + hold
    if not buy and not sell:
        out.append("今日は買い・売りのサインはありません。")
    out.append(f"⚪様子見 {len(wait) + other}銘柄（強い上昇局面 {len(wait)}・それ以外 {other}）")
    out += [t for _, t in sorted(wait)[:5]]
    return out
