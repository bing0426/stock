import csv
import time
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import baostock as bs

INPUT_CSV = "/home/leichen/stock/stock/gzw_converted.csv"   # 你的名单：secid,name（无表头）
OUT_CSV = "/home/leichen/stock/stock/baostock_ygq_close_ma120.csv"

# 为了算MA120，至少需要 120 根日K；多拉一点避免停牌/缺失
LOOKBACK_DAYS = 260  # 拉近约一年交易日的数据（含缺口缓冲）
MA_WINDOW = 120

SLEEP_MIN = 0.2
SLEEP_MAX = 0.6

# 若你只想处理前 N 支（比如 300）
LIMIT = None


def _sleep_jitter():
    time.sleep(SLEEP_MIN + random.random() * (SLEEP_MAX - SLEEP_MIN))


def secid_to_symbol(secid: str) -> str:
    """
    1.600581 -> 600581
    0.000553 -> 000553
    """
    secid = str(secid).strip()
    if "." in secid:
        secid = secid.split(".", 1)[1]
    return secid.zfill(6)


def secid_to_bs_code(secid: str) -> str:
    """
    1.600581 -> sh.600581
    0.000553 -> sz.000553
    """
    secid = str(secid).strip()
    if "." not in secid:
        raise ValueError(f"SECID 格式不正确: {secid!r}, 期望 '1.XXXXXX' 或 '0.XXXXXX'")
    market, code = secid.split(".", 1)
    code = code.zfill(6)
    if market == "1":
        return f"sh.{code}"
    if market == "0":
        return f"sz.{code}"
    raise ValueError(f"未知市场标识: {market!r} (secid={secid!r})")


def last_trading_day_cn() -> str:
    """
    返回一个用于查询的 'YYYY-MM-DD'，取上海时区“今天”。
    注意：BaoStock 若当日未落库，拿到的仍可能是最近交易日数据。
    """
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    return now.strftime("%Y-%m-%d")


def calc_ma120_and_last_close(bs_code: str, end_date: str) -> tuple[float | None, float | None, str | None]:
    """
    返回: (last_close, ma120, last_date)
    - last_close: 最近一根K线收盘价
    - ma120: 最近120根有效收盘均值（不足则None）
    - last_date: 最近一根K线日期
    """
    end = datetime.strptime(end_date, "%Y-%m-%d").date()
    start = end - timedelta(days=LOOKBACK_DAYS)
    start_date = start.strftime("%Y-%m-%d")

    # BaoStock: fields 用逗号分隔
    # adjustflag:
    #   "1" 后复权, "2" 前复权, "3" 不复权
    # MA 一般用不复权也可，这里用不复权 "3"
    rs = bs.query_history_k_data_plus(
        bs_code,
        fields="date,close",
        start_date=start_date,
        end_date=end_date,
        frequency="d",
        adjustflag="3",
    )
    if rs.error_code != "0":
        raise RuntimeError(f"BaoStock query fail: {rs.error_code} {rs.error_msg}")

    rows = []
    while rs.next():
        rows.append(rs.get_row_data())

    if not rows:
        return None, None, None

    df = pd.DataFrame(rows, columns=["date", "close"])
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df = df.dropna(subset=["close"]).sort_values("date")

    if df.empty:
        return None, None, None

    last_close = float(df.iloc[-1]["close"])
    last_date = str(df.iloc[-1]["date"])

    if len(df) < MA_WINDOW:
        return last_close, None, last_date

    ma120 = float(df["close"].tail(MA_WINDOW).mean())
    return last_close, ma120, last_date


def load_list(input_csv: str, limit: int | None = None) -> list[tuple[str, str]]:
    """
    返回 [(secid, name), ...]
    """
    out: list[tuple[str, str]] = []
    with open(input_csv, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 2:
                continue
            secid, name = row[0].strip(), row[1].strip()
            if secid and name:
                out.append((secid, name))
            if limit and len(out) >= limit:
                break
    return out


def main():
    end_date = last_trading_day_cn()
    items = load_list(INPUT_CSV, limit=LIMIT)
    print(f"loaded: {len(items)} stocks, end_date={end_date}")

    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"BaoStock login fail: {lg.error_code} {lg.error_msg}")

    try:
        # 输出：无表头，仅 secid,name
        out_rows: list[list[str]] = []

        for i, (secid, name) in enumerate(items, start=1):
            bs_code = secid_to_bs_code(secid)

            try:
                close, ma120, _last_date = calc_ma120_and_last_close(bs_code, end_date=end_date)

                # 只有 ma120 有值时才判断；否则直接跳过不写入
                if close is None or ma120 is None:
                    continue

                if close < 0.9 * ma120:
                    # 输出：secid,name,ma120（无表头）
                    out_rows.append([secid, name, f"{ma120:.4f}"])

                if i % 20 == 0:
                    print(f"[progress] {i}/{len(items)} last={bs_code} close={close} ma120={ma120}")
            except Exception as e:
                print(f"[skip] {name}({secid}) {bs_code}: {type(e).__name__}: {e}")
            finally:
                _sleep_jitter()

        # 直接写CSV：不写表头
        with open(OUT_CSV, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerows(out_rows)

        print("wrote:", OUT_CSV)
        print(f"matched rows: {len(out_rows)}")
    finally:
        bs.logout()


if __name__ == "__main__":
    main()