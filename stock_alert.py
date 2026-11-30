import time
import smtplib
from email.mime.text import MIMEText
from datetime import datetime
import csv
import random
from zoneinfo import ZoneInfo
import os
import requests
import re

import pandas as pd
import akshare as ak

# ========= 配置区 =========
STOCK_NAME = "八一钢铁"
SECID = "1.600581"  # 仍沿用你 CSV 的 SECID（1.600xxx / 0.000xxx）
TARGET_PRICE = 2.98

SMTP_SERVER = "smtp.qq.com"
SMTP_PORT = 465
SENDER_EMAIL = "2297065720@qq.com"
SENDER_PASS = "tkcsrudvtyvmdhgi"  # 建议改成环境变量
RECEIVER_EMAIL = "2297065720@qq.com"

WATCHLIST_CSV = "/home/leichen/stock/stock/baostock_ygq_close_ma120.csv"  # 给定股票列表：SECID,NAME
SOURCE_LIST_CSV = "/home/leichen/stock/stock/gzw_converted.csv"  # 你原始央国企名单（SECID,NAME）
ALERT_RATIO = 0.85  # 实时价 < ALERT_RATIO * MA120 才提醒
MIN_MARKET_CAP_YI = 100  # 总市值低于该值（亿）则不加入邮件提醒
# ==========================

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

_SESSION = requests.Session()

# 更像浏览器一点，减少被直接断连的概率
_SESSION.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "keep-alive",
    }
)

_retry = Retry(
    total=5,
    connect=5,
    read=5,
    backoff_factor=0.6,  # 0.6, 1.2, 2.4...
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset(["GET"]),
    raise_on_status=False,
)

_adapter = HTTPAdapter(max_retries=_retry, pool_connections=50, pool_maxsize=50)
_SESSION.mount("http://", _adapter)
_SESSION.mount("https://", _adapter)

# 让 akshare 内部的 requests.get 也带重试（在本脚本进程内生效）
requests.get = _SESSION.get  # type: ignore[assignment]


def secid_to_symbol(secid: str) -> str:
    """
    1.600581 -> 600581
    0.000001 -> 000001
    """
    if not secid or "." not in secid:
        raise ValueError(f"SECID 格式不正确: {secid!r}, 期望 '1.600xxx' 或 '0.000xxx'")
    return secid.split(".", 1)[1]


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise RuntimeError(msg)


def is_trading_time() -> bool:
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    if now.weekday() >= 5:
        return False

    current_time = now.time()
    print(now.strftime("%Y-%m-%d %H:%M:%S %Z"))

    morning_start = datetime.strptime("09:30", "%H:%M").time()
    morning_end = datetime.strptime("11:30", "%H:%M").time()
    afternoon_start = datetime.strptime("13:00", "%H:%M").time()
    afternoon_end = datetime.strptime("15:00", "%H:%M").time()

    return (morning_start <= current_time <= morning_end) or (
        afternoon_start <= current_time <= afternoon_end
    )


def _pick_first_col(df: pd.DataFrame, candidates: list[str]) -> str | None:
    for c in candidates:
        if c in df.columns:
            return c
    return None


def get_price_realtime_em(secid: str) -> float:
    """
    东方财富单股最新价：
    https://push2.eastmoney.com/api/qt/stock/get?secid=1.600581&fields=f43
    可能 302 到 push2delay；requests 默认 allow_redirects=True 可跟随。
    返回 price (元)
    """
    url = "https://push2.eastmoney.com/api/qt/stock/get"
    params = {"secid": secid, "fields": "f43"}

    r = _SESSION.get(url, params=params, timeout=(3, 10), allow_redirects=True)
    r.raise_for_status()
    payload = r.json()
    data = payload.get("data") or {}
    if "f43" not in data or data["f43"] is None:
        raise RuntimeError(f"东财实时价缺失 f43: {str(payload)[:200]}")

    # 常见：f43 为价格*100 的整数
    return float(data["f43"]) / 100.0


def get_market_cap_em(secid: str) -> float:
    """
    东方财富单股总市值（元）：
    https://push2.eastmoney.com/api/qt/stock/get?secid=1.600581&fields=f116
    返回 total_market_cap (元)
    """
    url = "https://push2.eastmoney.com/api/qt/stock/get"
    params = {"secid": secid, "fields": "f116"}

    r = _SESSION.get(url, params=params, timeout=(3, 10), allow_redirects=True)
    r.raise_for_status()
    payload = r.json()
    data = payload.get("data") or {}
    if "f116" not in data or data["f116"] is None:
        raise RuntimeError(f"东财总市值缺失 f116: {str(payload)[:200]}")

    cap = float(data["f116"])
    if cap <= 0:
        raise RuntimeError(f"东财总市值无效: f116={cap}, payload={str(payload)[:200]}")
    return cap


def get_price_realtime_sina(secid: str) -> float:
    """
    新浪财经 A 股实时：使用 hq.sinajs.cn
    - 上交所: sh600000
    - 深交所: sz000001 / sz300290
    返回 price (元)
    """
    symbol = secid_to_symbol(secid)
    mkt = secid.split(".", 1)[0]
    if mkt == "1":
        code = f"sh{symbol}"
    elif mkt == "0":
        code = f"sz{symbol}"
    else:
        raise ValueError(f"未知市场标识: {secid!r}")

    url = f"https://hq.sinajs.cn/list={code}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        "Referer": "https://finance.sina.com.cn/",
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "keep-alive",
    }

    r = _SESSION.get(url, headers=headers, timeout=(3, 10))
    if r.status_code == 403:
        raise RuntimeError(f"新浪返回403 Forbidden: {r.text[:120]!r}")
    r.raise_for_status()

    text = r.text.strip()

    m = re.search(r'="([^"]*)"', text)
    if not m:
        raise RuntimeError(f"新浪返回格式异常: {text[:200]}")

    parts = m.group(1).split(",")
    if len(parts) < 4:
        raise RuntimeError(f"新浪返回字段不足: {m.group(1)[:200]}")

    price = float(parts[3])
    if price <= 0:
        raise RuntimeError(f"新浪实时价无效: price={price}, raw={m.group(1)[:200]}")
    return price


def get_price() -> float:
    """
    获取最新价：
    1) 优先：新浪单股实时（你环境验证可用）
    2) 兜底：东方财富单股实时
    3) 再兜底：日线最新收盘价
    """
    try:
        return get_price_realtime_sina(SECID)
    except Exception as e:
        print(f"[实时价降级-新浪->东财] {STOCK_NAME}({SECID})：{e}")

    try:
        return get_price_realtime_em(SECID)
    except Exception as e:
        print(f"[实时价降级-东财->日线] {STOCK_NAME}({SECID})：{e}")

    symbol = secid_to_symbol(SECID)
    df = ak.stock_zh_a_hist(symbol=symbol, period="daily", adjust="qfq")
    _require(isinstance(df, pd.DataFrame) and not df.empty, f"无法获取历史行情: {symbol}")
    close_col = _pick_first_col(df, ["收盘", "close", "Close"])
    _require(close_col is not None, f"历史行情缺少收盘列: cols={list(df.columns)}")
    return float(df.iloc[-1][close_col])


def get_ma120_daily() -> float | None:
    """
    用同花顺/通用日线计算 MA120。
    K 线不足 120 根返回 None
    """
    symbol = secid_to_symbol(SECID)

    df = ak.stock_zh_a_hist(symbol=symbol, period="daily", adjust="qfq")
    if df is None or df.empty:
        raise RuntimeError(f"无法获取日线数据: {symbol}")

    close_col = _pick_first_col(df, ["收盘", "close", "Close"])
    if close_col is None:
        raise RuntimeError(f"日线数据缺少收盘列: cols={list(df.columns)}")

    closes = pd.to_numeric(df[close_col], errors="coerce").dropna()
    if len(closes) < 120:
        print(f"[调试] K线不足120根，跳过：secid={SECID}, len={len(closes)}")
        return None

    return float(closes.iloc[-120:].mean())


def filtrate_stock():
    monitored_stock: list[list[str]] = []
    global STOCK_NAME
    global SECID

    with open("/workspaces/stock/gzw_converted.csv", "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 2:
                continue

            STOCK_NAME = row[1]
            SECID = row[0]

            try:
                price = get_price()
                ma_price = get_ma120_daily()
                if ma_price is None:
                    continue

                if price < 0.9 * ma_price:
                    monitored_stock.append([SECID, STOCK_NAME])

            except Exception as e:
                print(f"[筛选跳过] {STOCK_NAME}({SECID})：{e}")

            # akshare 取数也建议限速，避免被源站限制
            time.sleep(2 + random.random() * 2)

    with open("/workspaces/stock/monitored_stock.csv", "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerows(monitored_stock)


def iter_watchlist(path: str) -> list[tuple[str, str, float]]:
    """
    读取股票列表：每行 SECID, NAME, MA120
    兼容无表头；空行/格式不对跳过
    """
    out: list[tuple[str, str, float]] = []
    if not os.path.exists(path):
        return out

    with open(path, "r", encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 3:
                continue
            secid = row[0].strip()
            name = row[1].strip()
            ma120_s = row[2].strip()
            if not secid or not name or not ma120_s:
                continue
            try:
                ma120 = float(ma120_s)
            except ValueError:
                continue
            if ma120 <= 0:
                continue
            out.append((secid, name, ma120))
    return out


def check_and_collect_alerts(list_csv: str) -> list[str]:
    """
    扫描给定 CSV 列表（SECID,NAME,MA120），生成触发提醒的文案行
    """
    global SECID, STOCK_NAME

    alerts: list[str] = []
    items = iter_watchlist(list_csv)
    if not items:
        print(f"[提示] 列表为空或不存在：{list_csv}")
        return alerts

    for secid, name, ma120 in items:
        SECID = secid
        STOCK_NAME = name

        try:
            price = get_price()
            threshold = ALERT_RATIO * ma120
            if price < threshold:
                market_cap_yuan = get_market_cap_em(SECID)
                market_cap_yi = market_cap_yuan / 1e8
                if market_cap_yi < MIN_MARKET_CAP_YI:
                    print(
                        f"[监控过滤] {STOCK_NAME}({SECID}) 总市值 {market_cap_yi:.2f} 亿，低于 {MIN_MARKET_CAP_YI} 亿，跳过邮件"
                    )
                    continue
                alerts.append(
                    f"{STOCK_NAME}({SECID}) 实时价 {price:.4f} 元，CSV-MA120 {ma120:.4f}，低于 {ALERT_RATIO:.0%}*MA120={threshold:.4f}，总市值 {market_cap_yi:.2f} 亿"
                )
        except Exception as e:
            print(f"[监控跳过] {STOCK_NAME}({SECID})：{e}")

        time.sleep(1.5 + random.random() * 1.5)

    return alerts


def send_email(lines):
    content = "\n".join(lines)
    msg = MIMEText(content, "plain", "utf-8")
    msg["Subject"] = f"股价提醒 - 共 {len(lines)} 条触发"
    msg["From"] = SENDER_EMAIL
    msg["To"] = RECEIVER_EMAIL

    with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT) as server:
        server.login(SENDER_EMAIL, SENDER_PASS)
        server.send_message(msg)

    print("邮件提醒已发送")


print("开始监控股价...")

while True:
    try:
        # 不区分交易/非交易时间：直接检测
        lines = check_and_collect_alerts(WATCHLIST_CSV)

        if lines:
            send_email(lines)
            print("已发送提醒，继续监控...")
        else:
            print("本轮无触发")

        time.sleep(600)

    except Exception as e:
        print("发生错误:", e)
        time.sleep(600)

