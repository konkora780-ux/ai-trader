"""売買ルール。どれも「1=買い / -1=売り / 0=何もしない」を日ごとに返す。

新しいルールを足すときは、関数を1つ書いて STRATEGIES に名前を登録するだけです。
"""
import pandas as pd


def _cross_up(a, b):
    return (a > b) & (a.shift(1) <= b.shift(1))


def _cross_down(a, b):
    return (a < b) & (a.shift(1) >= b.shift(1))


def _signal(buy, sell):
    s = pd.Series(0, index=buy.index)
    s[buy.fillna(False)] = 1
    s[sell.fillna(False)] = -1
    return s


def golden_cross(close, short=5, long=25):
    s, l = close.rolling(short).mean(), close.rolling(long).mean()
    return _signal(_cross_up(s, l), _cross_down(s, l))


def rsi_values(close, period=14):
    diff = close.diff()
    gain = diff.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-diff.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    return 100 - 100 / (1 + gain / loss)


def rsi(close, period=14, buy_below=30, sell_above=70):
    r = rsi_values(close, period)
    low, high = pd.Series(buy_below, index=r.index), pd.Series(sell_above, index=r.index)
    return _signal(_cross_down(r, low), _cross_up(r, high))


def bollinger(close, period=20, width=2.0):
    mid = close.rolling(period).mean()
    lower = mid - width * close.rolling(period).std()
    return _signal(_cross_down(close, lower), _cross_up(close, mid))


def pullback(close, trend=75, period=14, buy_below=50, sell_above=75):
    """押し目買い：上昇トレンド（trend日平均より上）の銘柄が一時的に下がり、RSIが buy_below を下回ったら買い。
    RSIが sell_above を上回ったら売り。"""
    up = close > close.rolling(trend).mean()
    r = rsi_values(close, period)
    low, high = pd.Series(buy_below, index=r.index), pd.Series(sell_above, index=r.index)
    return _signal(_cross_down(r, low) & up, _cross_up(r, high))


def trend_template(close):
    """強い上昇局面か（プロのミネルヴィニが使う「トレンドテンプレート」の簡易版）。
    株価＞50日平均＞150日平均＞200日平均、200日平均が上向き、1年の安値より25%以上高く、1年の高値から25%以内。"""
    m50, m150, m200 = (close.rolling(n).mean() for n in (50, 150, 200))
    return ((close > m50) & (m50 > m150) & (m150 > m200) & (m200 > m200.shift(20))
            & (close >= close.rolling(250).min() * 1.25) & (close >= close.rolling(250).max() * 0.75))


def breakout_parts(close, volume=None, days=20, vol_mult=1.5, exit_ma=20):
    """ブレイクアウトの判定材料を表で返す（LINEの「様子見」の理由にも使う）。"""
    high = close.shift(1).rolling(days).max()
    df = pd.DataFrame({"trend": trend_template(close), "high": high,
                       "exit_ma": close.rolling(exit_ma).mean()})
    df["vol_ratio"] = (volume / volume.rolling(20).mean()) if volume is not None else float("nan")
    return df


def breakout(close, volume=None, days=20, vol_mult=1.5, exit_ma=20):
    """ブレイクアウト：強い上昇局面で、過去 days 日の高値（終値）を出来高の増加（普段の vol_mult 倍）を伴って
    上に抜けたら買い。終値が exit_ma 日平均を割ったら売り。損切り（ATR×2）は仮想売買の側で行う。"""
    p = breakout_parts(close, volume, days, vol_mult, exit_ma)
    buy = p["trend"] & _cross_up(close, p["high"])
    if volume is not None:
        buy &= p["vol_ratio"] > vol_mult
    return _signal(buy, close < p["exit_ma"])


def atr_values(close, high, low, period=14):
    """ATR：その銘柄が普段1日にどれくらい動くか（円）。損切りの幅に使う。"""
    high, low = high.fillna(close), low.fillna(close)
    prev = close.shift(1)
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False).mean()


STRATEGIES = {
    "golden_cross": ("ゴールデンクロス", golden_cross),
    "rsi": ("RSI（売られすぎ・買われすぎ）", rsi),
    "bollinger": ("ボリンジャーバンド", bollinger),
    "pullback": ("押し目買い（上昇中の一時的な下げで買う）", pullback),
    "breakout": ("ブレイクアウト（強い上昇局面で高値を出来高増で更新したら買う）", breakout),
}
