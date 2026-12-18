"""Download HistData.com XAUUSD M1 for 2026 (EST without DST, BID) -> UTC-indexed parquet.
usage: python -I fetch_xau.py <out_dir>   (months that are not published yet are skipped)"""
import io, os, sys, time, zipfile
import pandas as pd
from histdata.api import download_hist_data, Platform, TimeFrame
OUT=sys.argv[1]; RAW=os.path.join(OUT,"raw"); os.makedirs(RAW,exist_ok=True)
parts=[]
for y,m in [(2026,k) for k in range(1,13)]:
    z=None
    for a in range(3):
        try:
            z=download_hist_data(year=str(y),month=m,pair="xauusd",platform=Platform.GENERIC_ASCII,time_frame=TimeFrame.ONE_MINUTE,output_directory=RAW,verbose=False); break
        except Exception as e:
            print(y,m,"fail",e,flush=True); time.sleep(4)
    if z is None: continue
    with zipfile.ZipFile(z) as zf: raw=zf.read([n for n in zf.namelist() if n.endswith(".csv")][0])
    df=pd.read_csv(io.BytesIO(raw),sep=";",header=None,names=["t","o","h","l","c","v"],dtype={"t":str})
    df.index=pd.to_datetime(df["t"],format="%Y%m%d %H%M%S")+pd.Timedelta(hours=5)
    parts.append(df[["o","h","l","c"]].astype("float64")); print(y,m,len(df),df.index[0],df.index[-1],flush=True); time.sleep(1.5)
m1=pd.concat(parts).sort_index(); m1=m1[~m1.index.duplicated(keep="last")]
m1.to_parquet(os.path.join(OUT,"XAUUSD_M1.parquet")); print("done",len(m1),m1.index[0],m1.index[-1])
