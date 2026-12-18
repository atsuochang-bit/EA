"""Test of the X post rule (XAUUSD):
  "Only when the Bollinger band is flat: touch upper -> short, touch lower -> long.
   Do not trade while the band is expanding. Take profit at the middle line."
The post gives no stop-loss, band settings or definition of "flat"; those are fixed here BEFORE looking
at results (see MAIN) and a grid of alternatives is reported alongside, without picking the best.

Simulation is done on M1 bars so that the order of events inside a higher-TF bar is known.
- Bands: BB(20, 2 sigma, population std = MT4/MT5 default) on TF closes, server time = New York + 7h
  (the usual GMT+2/+3 broker day).
- During TF bar k the levels of the last CLOSED bar k-1 are used (no look-ahead): limit order at
  upper[k-1] (short) / lower[k-1] (long), only if the flat filter is true at bar k-1. Gap through the level
  fills at the M1 open.
- TP = middle line of the latest closed TF bar (moves with the band, as on a chart).
- SL variants: none (time stop), entry +/- 1 sigma (= the 3-sigma line), entry +/- 2 sigma (= 4-sigma line).
- Conservative: SL is checked before TP inside an M1 bar; TP is not allowed in the entry minute.
- One position at a time per TF; no second entry in the TF bar in which a trade was opened or closed.
- PnL in USD per 1 oz on BID data minus a fixed round-trip cost.
usage: python -I bb_flat.py <m1.parquet> <start_utc> [end_utc]
"""
import sys
import numpy as np, pandas as pd
from numba import njit

M1 = pd.read_parquet(sys.argv[1])[["o", "h", "l", "c"]]
START = pd.Timestamp(sys.argv[2])
END = pd.Timestamp(sys.argv[3]) if len(sys.argv) > 3 else M1.index[-1] + pd.Timedelta(minutes=1)
TFS = {"M1": "1min", "M5": "5min", "M15": "15min", "M30": "30min", "H1": "1h", "H4": "4h", "D1": "1D"}
N, K = 20, 2.0
MAXBARS = 50          # time stop for the no-SL variant (also applied to the others)

srv = M1.index.tz_localize("UTC").tz_convert("America/New_York").tz_localize(None) + pd.Timedelta(hours=7)
M1s = M1.copy(); M1s.index = srv


def bands(tf):
    b = M1s.resample(TFS[tf], label="left", closed="left").agg({"o": "first", "h": "max", "l": "min", "c": "last"}).dropna()
    c = b["c"]
    mid = c.rolling(N).mean(); sd = c.rolling(N).std(ddof=0)
    b["mid"], b["sd"], b["up"], b["lo"] = mid, sd, mid + K * sd, mid - K * sd
    b["w"] = b["up"] - b["lo"]
    return b


@njit(cache=True)
def sim(o, h, l, tfi, up, lo, md, sd, ok, i0, i1, slm, maxbars):
    # returns arrays of trades: entry minute, exit minute, dir, entry px, exit px, sd at entry, reason
    out = np.empty((200000, 7)); n = 0
    pos = 0; ent = 0.0; sl = 0.0; jent = 0; kent = 0; sde = 0.0; lastk = -1
    for j in range(i0, i1):
        k = tfi[j]; r = k - 1
        if r < 25:
            continue
        if pos != 0:
            if j == jent:
                continue
            tp = md[r]
            px = 0.0; why = 0
            if k - kent >= maxbars and tfi[j - 1] != k:      # time stop at the open of a new TF bar
                px = o[j]; why = 3
            elif pos == -1:
                if slm > 0 and h[j] >= sl:
                    px = max(o[j], sl); why = 2
                elif l[j] <= tp:
                    px = min(o[j], tp); why = 1
            else:
                if slm > 0 and l[j] <= sl:
                    px = min(o[j], sl); why = 2
                elif h[j] >= tp:
                    px = max(o[j], tp); why = 1
            if why > 0:
                out[n, 0] = jent; out[n, 1] = j; out[n, 2] = pos; out[n, 3] = ent; out[n, 4] = px
                out[n, 5] = sde; out[n, 6] = why; n += 1
                pos = 0; lastk = k
            continue
        if k == lastk or not ok[r] or np.isnan(up[r]):
            continue
        hs = h[j] >= up[r]; hl = l[j] <= lo[r]
        if hs and hl:
            continue
        if hs:
            pos = -1; ent = max(o[j], up[r]); sl = ent + slm * sd[r]
        elif hl:
            pos = 1; ent = min(o[j], lo[r]); sl = ent - slm * sd[r]
        else:
            continue
        jent = j; kent = k; sde = sd[r]; lastk = k
        if slm > 0 and ((pos == -1 and h[j] >= sl) or (pos == 1 and l[j] <= sl)):   # stopped in entry minute
            out[n, 0] = j; out[n, 1] = j; out[n, 2] = pos; out[n, 3] = ent; out[n, 4] = sl
            out[n, 5] = sde; out[n, 6] = 2; n += 1; pos = 0
    return out[:n]


def filt(b, slope_thr, exp_thr, mode="flat"):
    slope = (b["mid"] - b["mid"].shift(5)).abs() / (K * b["sd"])
    expn = b["w"] / b["w"].shift(5)
    ok = pd.Series(True, index=b.index)
    if slope_thr is not None:
        ok &= slope <= slope_thr
    if exp_thr is not None:
        ok &= expn <= exp_thr
    if mode == "all":
        ok[:] = True
    elif mode == "inverse":        # what the post says NOT to trade
        ok = ~ok
    return ok.fillna(False).to_numpy()


def run(tf, b, slope_thr, exp_thr, slm, mode="flat"):
    tfi = b.index.searchsorted(M1s.index, side="right") - 1
    i0 = M1.index.searchsorted(START); i1 = M1.index.searchsorted(END)
    ok = filt(b, slope_thr, exp_thr, mode)
    t = sim(M1s["o"].to_numpy(), M1s["h"].to_numpy(), M1s["l"].to_numpy(), tfi.astype(np.int64),
            b["up"].to_numpy(), b["lo"].to_numpy(), b["mid"].to_numpy(), b["sd"].to_numpy(), ok, i0, i1,
            float(slm), MAXBARS)
    df = pd.DataFrame(t, columns=["j0", "j1", "dir", "px0", "px1", "sd", "why"])
    df["gross"] = df["dir"] * (df["px1"] - df["px0"])
    df["t0"] = M1.index[df["j0"].astype(int)]; df["t1"] = M1.index[df["j1"].astype(int)]
    return df


def stats(df, cost):
    if len(df) == 0:
        return dict(n=0)
    p = df["gross"] - cost
    risk = df["sd"] * df.attrs.get("slm", 1.0)
    eq = p.cumsum(); dd = (eq.cummax().clip(lower=0) - eq).max()
    s = dict(n=len(df), win=(p > 0).mean(), tp=(df.why == 1).mean(), slh=(df.why == 2).mean(), to=(df.why == 3).mean(),
             avg=p.mean(), tot=p.sum(), pf=p[p > 0].sum() / max(-p[p < 0].sum(), 1e-9), maxdd=dd,
             avg_win=p[p > 0].mean(), avg_loss=p[p < 0].mean(),
             avg_sd=(p / df["sd"]).mean(),  # pnl in units of entry sigma
             t=p.mean() / (p.std(ddof=1) / np.sqrt(len(p))) if len(p) > 2 else np.nan,
             hold_min=(df["t1"] - df["t0"]).dt.total_seconds().mean() / 60)
    return s


if __name__ == "__main__":
    MAIN = dict(slope_thr=0.2, exp_thr=1.05)
    COSTS = [0.0, 0.3, 0.5]
    print(f"period {START} .. {END}  M1 rows in period: {((M1.index >= START) & (M1.index < END)).sum():,}")
    B = {tf: bands(tf) for tf in TFS}
    rows = []
    for tf, b in B.items():
        for slm in (0, 1, 2):
            for mode in ("flat", "all", "inverse"):
                df = run(tf, b, MAIN["slope_thr"], MAIN["exp_thr"], slm, mode)
                for c in COSTS:
                    rows.append(dict(tf=tf, sl={0: "none(50bar)", 1: "1sd(3σ)", 2: "2sd(4σ)"}[slm], mode=mode, cost=c, **stats(df, c)))
    R = pd.DataFrame(rows)
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 500)
    fmt = {"win": "{:.1%}", "tp": "{:.0%}", "slh": "{:.0%}", "to": "{:.0%}"}
    out = R.copy()
    for k, f in fmt.items():
        out[k] = out[k].map(lambda v: f.format(v) if pd.notna(v) else "")
    print(out.round(2).to_string(index=False))
    R.to_csv(sys.argv[1].replace(".parquet", f"_bbflat_{START.date()}.csv"), index=False)

    # sensitivity grid for the post's rule (flat mode), SL none / 1sd, cost 0.3
    g = []
    for tf, b in B.items():
        for st in (0.1, 0.2, 0.3, None):
            for et in (1.0, 1.05, 1.1, None):
                for slm in (0, 1, 2):
                    s = stats(run(tf, b, st, et, slm), 0.3)
                    g.append(dict(tf=tf, slope=st, exp=et, slm=slm, n=s.get("n", 0), avg=s.get("avg", np.nan),
                                  win=s.get("win", np.nan), tot=s.get("tot", np.nan)))
    G = pd.DataFrame(g)
    G.to_csv(sys.argv[1].replace(".parquet", f"_bbflat_grid_{START.date()}.csv"), index=False)
    print("\nGRID (cost 0.3): share of variants with avg>0, by TF and SL")
    print(G.assign(pos=G.avg > 0).groupby(["tf", "slm"]).agg(variants=("pos", "size"), positive=("pos", "sum"),
          median_avg=("avg", "median"), min_n=("n", "min"), max_n=("n", "max")).round(2).to_string())
