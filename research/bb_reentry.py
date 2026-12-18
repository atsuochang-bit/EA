"""Variant of the X-post rule (XAUUSD): enter when price comes back INSIDE the 2-sigma band from outside,
instead of on the first touch.  Everything not stated below is identical to bb_flat.py
(BB(20,2) on server-time TF bars, levels of the last closed bar, TP = middle line of the last closed bar,
M1 path, SL before TP, fixed round-trip cost, one position at a time per TF).

Entry types (fixed before looking at results):
  A "close": bar r-1 closed outside (c > upper / c < lower) and bar r closed back inside
             -> market order at the open of the next bar (r+1).                       [main]
  B "cross": bar r closed outside -> during the next bar, stop order at the band level of bar r;
             filled when price trades back inside (gap fills at the M1 open).
Flat filter (post rule) evaluated on the last closed bar r; also reported without filter / inverse.
SL variants: none (50-bar time stop), entry +/-1 sigma, entry +/-2 sigma,
             "ext" = extreme of the excursion outside the band (highest high of the run of bars that closed
             above the band, incl. the re-entry bar / the trigger bar so far).
usage: python -I bb_reentry.py <m1.parquet> <start_utc> [end_utc]
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np, pandas as pd
from numba import njit
import bb_flat as F        # reads the same argv (m1 path, start, end)

M1s, M1 = F.M1s, F.M1


def signals(b):
    """per TF bar r: sigA (re-entry close at r), sigB (closed outside at r), ext high/low of the outside run."""
    c, h, l, up, lo = (b[k].to_numpy() for k in ("c", "h", "l", "up", "lo"))
    n = len(b); above = c > up; below = c < lo
    run_hi = np.full(n, np.nan); run_lo = np.full(n, np.nan)
    for r in range(n):          # highest high since the run of closes above the band started (incl. r)
        if above[r]:
            run_hi[r] = max(h[r], run_hi[r - 1]) if r > 0 and above[r - 1] else h[r]
        if below[r]:
            run_lo[r] = min(l[r], run_lo[r - 1]) if r > 0 and below[r - 1] else l[r]
    sigA = np.zeros(n); extA = np.full(n, np.nan)
    for r in range(1, n):
        if above[r - 1] and not above[r] and c[r] >= lo[r]:
            sigA[r] = -1; extA[r] = max(run_hi[r - 1], h[r])
        elif below[r - 1] and not below[r] and c[r] <= up[r]:
            sigA[r] = 1; extA[r] = min(run_lo[r - 1], l[r])
    sigB = np.where(above, -1.0, np.where(below, 1.0, 0.0))
    extB = np.where(above, run_hi, np.where(below, run_lo, np.nan))
    return sigA, extA, sigB, extB


@njit(cache=True)
def sim(o, h, l, tfi, up, lo, md, sd, ok, sig, ext, etype, i0, i1, slm, maxbars):
    out = np.empty((200000, 7)); n = 0
    pos = 0; ent = 0.0; sl = 0.0; jent = 0; kent = 0; sde = 0.0; lastk = -1
    runh = 0.0; runl = 0.0; curk = -1
    for j in range(i0, i1):
        k = tfi[j]; r = k - 1
        newbar = tfi[j - 1] != k
        if newbar:
            curk = k; runh = h[j]; runl = l[j]
        else:
            runh = max(runh, h[j]); runl = min(runl, l[j])
        if r < 25:
            continue
        if pos != 0:
            if j == jent:
                continue
            tp = md[r]; px = 0.0; why = 0
            if k - kent >= maxbars and newbar:
                px = o[j]; why = 3
            elif pos == -1:
                if slm != 0 and h[j] >= sl:
                    px = max(o[j], sl); why = 2
                elif l[j] <= tp:
                    px = min(o[j], tp); why = 1
            else:
                if slm != 0 and l[j] <= sl:
                    px = min(o[j], sl); why = 2
                elif h[j] >= tp:
                    px = max(o[j], tp); why = 1
            if why > 0:
                out[n, 0] = jent; out[n, 1] = j; out[n, 2] = pos; out[n, 3] = ent; out[n, 4] = px
                out[n, 5] = sde; out[n, 6] = why; n += 1
                pos = 0; lastk = k
            continue
        if k == lastk or not ok[r] or sig[r] == 0 or np.isnan(sd[r]):
            continue
        d = int(sig[r]); e = 0.0; xs = 0.0
        if etype == 0:                       # A: market at the open of the bar after the re-entry close
            if not newbar:
                continue
            e = o[j]; xs = ext[r]
        else:                                # B: stop order at the band level of the bar that closed outside
            if d == -1 and l[j] <= up[r]:
                e = min(o[j], up[r]); xs = max(ext[r], runh)
            elif d == 1 and h[j] >= lo[r]:
                e = max(o[j], lo[r]); xs = min(ext[r], runl)
            else:
                continue
        if slm > 0:
            s = e - d * slm * sd[r]
        elif slm < 0:                        # structure stop beyond the excursion extreme
            s = xs
            if (d == -1 and s <= e) or (d == 1 and s >= e):
                continue                     # price already beyond the extreme: no trade
        else:
            s = 0.0
        pos = d; ent = e; sl = s; jent = j; kent = k; sde = sd[r]; lastk = k
        if slm != 0 and ((pos == -1 and h[j] >= sl) or (pos == 1 and l[j] <= sl)):
            out[n, 0] = j; out[n, 1] = j; out[n, 2] = pos; out[n, 3] = ent; out[n, 4] = sl
            out[n, 5] = sde; out[n, 6] = 2; n += 1; pos = 0
    return out[:n]


def run(tf, b, sg, etype, slm, mode, slope_thr=0.2, exp_thr=1.05):
    tfi = b.index.searchsorted(M1s.index, side="right") - 1
    i0 = M1.index.searchsorted(F.START); i1 = M1.index.searchsorted(F.END)
    ok = F.filt(b, slope_thr, exp_thr, mode)
    sig, ext = (sg[0], sg[1]) if etype == 0 else (sg[2], sg[3])
    t = sim(M1s["o"].to_numpy(), M1s["h"].to_numpy(), M1s["l"].to_numpy(), tfi.astype(np.int64),
            b["up"].to_numpy(), b["lo"].to_numpy(), b["mid"].to_numpy(), b["sd"].to_numpy(), ok,
            sig, ext, etype, i0, i1, float(slm), F.MAXBARS)
    df = pd.DataFrame(t, columns=["j0", "j1", "dir", "px0", "px1", "sd", "why"])
    df["gross"] = df["dir"] * (df["px1"] - df["px0"])
    df["t0"] = M1.index[df["j0"].astype(int)]; df["t1"] = M1.index[df["j1"].astype(int)]
    return df


if __name__ == "__main__":
    SLS = {0: "none", 1: "1sd", 2: "2sd", -1: "ext"}
    print(f"period {F.START} .. {F.END}")
    rows, grid = [], []
    for tf in F.TFS:
        b = F.bands(tf); sg = signals(b)
        for et in (0, 1):
            for slm in SLS:
                for mode in ("flat", "all", "inverse"):
                    df = run(tf, b, sg, et, slm, mode)
                    for c in (0.0, 0.3, 0.5):
                        rows.append(dict(tf=tf, entry="A_close" if et == 0 else "B_cross", sl=SLS[slm], mode=mode,
                                         cost=c, **F.stats(df, c)))
                for st in (0.1, 0.2, 0.3, None):
                    for ex in (1.0, 1.05, 1.1, None):
                        s = F.stats(run(tf, b, sg, et, slm, "flat", st, ex), 0.3)
                        grid.append(dict(tf=tf, entry=et, sl=SLS[slm], slope=st, exp=ex, n=s.get("n", 0),
                                         avg=s.get("avg", np.nan), t=s.get("t", np.nan)))
    R = pd.DataFrame(rows); G = pd.DataFrame(grid)
    base = sys.argv[1].replace(".parquet", f"_reentry_{F.START.date()}")
    R.to_csv(base + ".csv", index=False); G.to_csv(base + "_grid.csv", index=False)
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 500)
    r = R[(R.cost == 0.3)].copy()
    r["tf"] = pd.Categorical(r.tf, list(F.TFS))
    print(r.pivot_table(index=["entry", "tf", "sl"], columns="mode", values=["n", "win", "avg", "t"],
                        observed=True).round(2).to_string())
    print("\nGRID (flat rule, cost 0.3): variants with avg>0")
    print(G.assign(pos=G.avg > 0).groupby(["entry", "tf", "sl"]).agg(variants=("pos", "size"), positive=("pos", "sum"),
          median_avg=("avg", "median"), min_n=("n", "min"), max_n=("n", "max")).round(2).to_string())
