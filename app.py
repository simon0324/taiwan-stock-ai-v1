from __future__ import annotations

import datetime as dt
import gzip
import html
import json
import math
import re
import statistics
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

import forward_validation


ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
TWSE = "https://www.twse.com.tw/rwd/zh"
OPEN = "https://openapi.twse.com.tw/v1"
HEADERS = {"User-Agent": "Mozilla/5.0 Taiwan-stock-v1/1.0"}
DATA_WARNINGS = []


def get_json(url: str):
    last_error = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=45) as response:
                body = response.read()
                if not body.strip():
                    raise RuntimeError(f"資料來源回傳空白內容：{url}")
                return json.loads(body)
        except Exception as error:
            last_error = error
            if attempt < 2:
                time.sleep(2 ** attempt)
    raise last_error


def number(value, default=0.0):
    text = str(value or "").replace(",", "").replace("--", "").strip()
    try:
        return float(text)
    except ValueError:
        return default


def roc_date(text: str) -> dt.date:
    digits = re.sub(r"\D", "", text)
    if len(digits) != 7:
        raise ValueError(text)
    return dt.date(int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:]))


def fetch_market_day(day: dt.date):
    params = urllib.parse.urlencode({"date": day.strftime("%Y%m%d"), "type": "ALL", "response": "json"})
    payload = get_json(f"{TWSE}/afterTrading/MI_INDEX?{params}")
    if payload.get("stat") != "OK":
        return []
    tables = payload.get("tables", [])
    table = next((t for t in tables if "證券代號" in t.get("fields", []) and len(t.get("fields", [])) >= 9), None)
    if not table:
        return []
    fields = table["fields"]
    rows = []
    for values in table.get("data", []):
        row = dict(zip(fields, values))
        code = str(row.get("證券代號", "")).strip()
        if not re.fullmatch(r"\d{4}", code):
            continue
        close = number(row.get("收盤價"))
        opened = number(row.get("開盤價"), close)
        high = number(row.get("最高價"), close)
        low = number(row.get("最低價"), close)
        value = number(row.get("成交金額"))
        volume = number(row.get("成交股數"))
        if close > 0:
            rows.append({"code": code, "name": row.get("證券名稱", ""), "date": day.isoformat(), "open": opened or close, "close": close,
                         "high": high or close, "low": low or close, "value": value, "volume": volume})
    return rows


def trading_history(days=32, retention=800, backfill_per_run=10):
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()
    cache_path = DOCS / "market_history.json.gz"
    legacy_path = DOCS / "market_history.json"
    try:
        with gzip.open(cache_path, "rt", encoding="utf-8") as f:
            cached = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        try:
            cached = json.loads(legacy_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            cached = []
    by_date = {daily[0]["date"]: daily for daily in cached if daily}
    found = []
    cursor = today
    attempts = 0
    while len(found) < days and attempts < 70:
        if cursor.weekday() < 5:
            key = cursor.isoformat()
            rows = by_date.get(key)
            if rows is None:
                rows = fetch_market_day(cursor)
            if rows:
                by_date[key] = rows
                found.append(rows)
        cursor -= dt.timedelta(days=1)
        attempts += 1
    if len(found) < 20:
        raise RuntimeError(f"歷史行情不足：只取得 {len(found)} 個交易日")
    # 每次額外回補較舊的交易日，並保留已取得的歷史；避免每日覆寫後永遠只有 32 天。
    if by_date and backfill_per_run > 0:
        cursor = dt.date.fromisoformat(min(by_date)) - dt.timedelta(days=1)
        added = 0
        attempts = 0
        while added < backfill_per_run and attempts < backfill_per_run * 3:
            if cursor.weekday() < 5:
                rows = fetch_market_day(cursor)
                if rows:
                    by_date[cursor.isoformat()] = rows
                    added += 1
            cursor -= dt.timedelta(days=1)
            attempts += 1
    result = [by_date[key] for key in sorted(by_date)][-retention:]
    DOCS.mkdir(exist_ok=True)
    with gzip.open(cache_path, "wt", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    legacy_path.unlink(missing_ok=True)
    return result


def previous_metric(metric):
    path = DOCS / "results.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}, None
    values = {
        str(row.get("code", "")).strip(): number(row.get(metric))
        for row in payload.get("stocks", [])
        if str(row.get("code", "")).strip() and row.get(metric) is not None
    }
    return values, payload.get("market_date")


def fetch_revenue():
    url = f"{OPEN}/opendata/t187ap05_L"
    try:
        data = get_json(url)
        if not isinstance(data, list) or not data:
            raise RuntimeError("營收資料不是有效的非空清單")
        result = {str(r.get("公司代號", "")).strip(): number(r.get("營業收入-去年同月增減(%)")) for r in data}
        result = {code: value for code, value in result.items() if re.fullmatch(r"\d{4}", code)}
        if not result:
            raise RuntimeError("營收資料沒有有效股票代碼")
        return result
    except Exception as error:
        previous, market_date = previous_metric("revenue")
        if not previous:
            raise RuntimeError(f"營收資料取得失敗，且沒有上次資料可備援：{error}") from error
        DATA_WARNINGS.append(f"營收即時資料取得失敗；暫用上次選股資料（行情日 {market_date or '未知'}）。")
        return previous


def fetch_revenue_detail():
    """回傳 {code: {yoy, month_revenue, period}}；失敗時退回 fetch_revenue 的備援值。"""
    url = f"{OPEN}/opendata/t187ap05_L"
    try:
        data = get_json(url)
        if not isinstance(data, list) or not data:
            raise RuntimeError("營收資料不是有效的非空清單")
        result = {}
        for r in data:
            code = str(r.get("公司代號", "")).strip()
            if not re.fullmatch(r"\d{4}", code):
                continue
            result[code] = {
                "yoy": number(r.get("營業收入-去年同月增減(%)")),
                "month_revenue": number(r.get("營業收入-當月營收")),
                "period": str(r.get("資料年月", "")).strip(),
            }
        if not result:
            raise RuntimeError("營收資料沒有有效股票代碼")
        return result
    except Exception:
        return {code: {"yoy": value, "month_revenue": 0.0, "period": ""}
                for code, value in fetch_revenue().items()}


def update_revenue_history(detail):
    """保存近 13 個月營收，計算連續正成長月數與是否創近 10 個月新高。"""
    path = DOCS / "revenue_history.json.gz"
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            history = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        history = {}
    for code, item in detail.items():
        period = item.get("period") or ""
        if not period:
            continue
        months = history.setdefault(code, {})
        months[period] = {"yoy": item["yoy"], "month_revenue": item["month_revenue"]}
        for old in sorted(months)[:-13]:
            del months[old]
    DOCS.mkdir(exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, separators=(",", ":"))
    stats = {}
    for code, months in history.items():
        periods = sorted(months)
        streak = 0
        for period in reversed(periods):
            if months[period]["yoy"] > 0:
                streak += 1
            else:
                break
        recent = [months[p]["month_revenue"] for p in periods[-10:] if months[p]["month_revenue"] > 0]
        stats[code] = {
            "revenue_streak": streak,
            "revenue_10m_high": bool(recent and recent[-1] >= max(recent) and len(recent) >= 6),
            "revenue_months": len(periods),
        }
    return stats


def clip_revenue(yoy):
    return max(-50.0, min(100.0, yoy))


def revenue_score(yoy, percentile_value, stats):
    score = percentile_value
    if stats.get("revenue_streak", 0) >= 3:
        score += 5
    if stats.get("revenue_10m_high"):
        score += 5
    if yoy > 100 and stats.get("revenue_streak", 0) < 2:
        score -= 10
    return max(0.0, min(100.0, score))


def fetch_eps():
    result = {}
    for suffix in ("ci", "basi", "fh", "ins", "bd", "mim"):
        try:
            data = get_json(f"{OPEN}/opendata/t187ap06_L_{suffix}")
        except Exception:
            continue
        for row in data:
            code = str(row.get("公司代號", "")).strip()
            eps = number(row.get("基本每股盈餘（元）"))
            if code and (code not in result or eps > result[code]):
                result[code] = eps
    return result


def fetch_institutional(days):
    """三大法人買賣超（T86）：回傳每檔 1 日／5 日合計與投信連買天數。"""
    totals = {}
    errors = []
    for day in days[-5:]:
        params = urllib.parse.urlencode({"date": day.strftime("%Y%m%d"), "response": "json", "selectType": "ALLBUT0999"})
        try:
            payload = get_json(f"{TWSE}/fund/T86?{params}")
            if payload.get("stat") != "OK":
                raise RuntimeError(str(payload.get("stat")))
            if "證券代號" in payload.get("fields", []):
                fields, data_rows = payload["fields"], payload.get("data", [])
            else:
                table = next((t for t in payload.get("tables", []) if "證券代號" in t.get("fields", [])), None)
                if not table:
                    raise RuntimeError("T86 無個股資料表")
                fields, data_rows = table["fields"], table.get("data", [])
            for values in data_rows:
                row = dict(zip(fields, values))
                code = str(row.get("證券代號", "")).strip()
                if not re.fullmatch(r"\d{4}", code):
                    continue
                item = totals.setdefault(code, {"foreign_1d": 0.0, "trust_1d": 0.0, "dealer_1d": 0.0,
                                                "foreign_5d": 0.0, "trust_5d": 0.0, "dealer_5d": 0.0,
                                                "trust_daily": []})
                foreign = number(row.get("外陸資買賣超股數(不含外資自營商)"))
                trust = number(row.get("投信買賣超股數"))
                dealer = number(row.get("自營商買賣超股數"))
                item["foreign_5d"] += foreign
                item["trust_5d"] += trust
                item["dealer_5d"] += dealer
                item["foreign_1d"], item["trust_1d"], item["dealer_1d"] = foreign, trust, dealer
                item["trust_daily"].append(trust)
        except Exception as error:
            errors.append(f"{day.isoformat()}: {type(error).__name__}")
    if errors:
        DATA_WARNINGS.append(f"三大法人資料取得不完整（{'; '.join(errors)}）；籌碼分數僅供參考。")
    for item in totals.values():
        streak = 0
        for trust in reversed(item.pop("trust_daily")):
            if trust > 0:
                streak += 1
            else:
                break
        item["trust_streak"] = streak
    return totals


def adjust_splits(rows):
    """台股漲跌幅限制 10%，單日價格跳變超過 35% 視為分割／還原事件，調整先前價格。"""
    adjusted = [dict(r) for r in rows]
    split = False
    for i in range(1, len(adjusted)):
        prev, cur = adjusted[i - 1]["close"], adjusted[i]["close"]
        if prev > 0 and cur > 0 and not (0.65 <= cur / prev <= 1.55):
            factor = cur / prev
            for j in range(i):
                for key in ("open", "close", "high", "low"):
                    adjusted[j][key] = adjusted[j].get(key, adjusted[j]["close"]) * factor
            split = True
    return adjusted, split


def fetch_exclusions():
    excluded = set()
    for endpoint in ("/announcement/punish", "/exchangeReport/TWT85U"):
        try:
            for row in get_json(OPEN + endpoint):
                code = str(row.get("Code", "")).strip()
                if re.fullmatch(r"\d{4}", code):
                    excluded.add(code)
        except Exception:
            pass
    return excluded


def fetch_news():
    result = defaultdict(int)
    try:
        for row in get_json(f"{OPEN}/opendata/t187ap04_L"):
            code = str(row.get("公司代號", "")).strip()
            if code:
                result[code] += 1
    except Exception:
        pass
    return result


def percentile(values, value):
    if not values:
        return 50.0
    return 100.0 * sum(v <= value for v in values) / len(values)


def position_score(dist_ma20, dist_ma60, momentum5, volume_ratio, daily_change):
    """進場位置分數（實驗）：貼近月線高分，追高低分，下跌中不給滿分。"""
    if dist_ma20 < -5:
        score, label = 35.0, "回檔觀察"
    elif dist_ma20 <= 8:
        score, label = 90.0, "位置適中"
    elif dist_ma20 <= 15:
        score, label = 60.0, "位置偏高"
    else:
        score, label = 25.0, "位置過高"
    if momentum5 >= 15:
        score -= 20
    if volume_ratio >= 3 and daily_change > 3:
        score -= 15
    if daily_change <= -5 or dist_ma60 <= -8:
        score = min(score, 45.0)
        label = "待止穩"
    return max(0.0, min(100.0, score)), label


INDUSTRY_NAMES = {"01": "水泥", "02": "食品", "03": "塑膠", "04": "紡織纖維", "05": "電機機械",
                  "06": "電器電纜", "08": "玻璃陶瓷", "09": "造紙", "10": "鋼鐵", "11": "橡膠",
                  "12": "汽車", "14": "建材營造", "15": "航運", "16": "觀光餐旅", "17": "金融保險",
                  "18": "貿易百貨", "20": "其他", "21": "化學", "22": "生技醫療", "23": "油電燃氣",
                  "24": "半導體", "25": "電腦及週邊設備", "26": "光電", "27": "通信網路",
                  "28": "電子零組件", "29": "電子通路", "30": "資訊服務", "31": "其他電子",
                  "32": "文化創意", "33": "農業科技", "34": "電子商務", "35": "綠能環保",
                  "36": "數位雲端", "37": "運動休閒", "38": "居家生活"}


def fetch_industries():
    try:
        return {str(r.get("公司代號", "")).strip():
                INDUSTRY_NAMES.get(str(r.get("產業別", "")).strip(), str(r.get("產業別", "")).strip())
                for r in get_json(f"{OPEN}/opendata/t187ap03_L")}
    except Exception:
        DATA_WARNINGS.append("產業別資料取得失敗；族群分數以中性 50 分計算。")
        return {}


def build_scores(history):
    series = defaultdict(list)
    names = {}
    for daily in history:
        for row in daily:
            series[row["code"]].append(row)
            names[row["code"]] = row["name"]
    latest_day = dt.date.fromisoformat(history[-1][0]["date"])
    revenue_detail = fetch_revenue_detail()
    revenue = {code: item["yoy"] for code, item in revenue_detail.items()}
    revenue_stats = update_revenue_history(revenue_detail)
    eps = fetch_eps()
    trading_days = sorted({row["date"] for daily in history for row in daily})
    institutional = fetch_institutional([dt.date.fromisoformat(d) for d in trading_days[-5:]])
    exclusions = fetch_exclusions()
    news = fetch_news()
    industries = fetch_industries()
    raw = []
    for code, rows in series.items():
        if len(rows) < 20 or code in exclusions or code.startswith("00"):
            continue
        rows, split_adjusted = adjust_splits(rows)
        recent = rows[-20:]
        avg_value = statistics.mean(r["value"] for r in recent)
        if avg_value < 50_000_000:
            continue
        closes = [r["close"] for r in rows]
        values = [r["value"] for r in rows]
        ma5 = statistics.mean(closes[-5:])
        ma10 = statistics.mean(closes[-10:])
        ma20 = statistics.mean(closes[-20:])
        ma60 = statistics.mean(closes[-60:]) if len(closes) >= 60 else ma20
        daily_change = (closes[-1] / closes[-2] - 1) * 100 if len(closes) >= 2 else 0
        momentum5 = (closes[-1] / closes[-6] - 1) * 100 if len(closes) >= 6 else 0
        volume_ratio = values[-1] / statistics.mean(values[-20:]) if statistics.mean(values[-20:]) else 0
        trend = (int(closes[-1] > ma5) + int(ma5 > ma10) + int(ma10 > ma20)) / 3 * 100
        true_ranges = []
        for i in range(max(1, len(rows) - 14), len(rows)):
            true_ranges.append(max(rows[i]["high"] - rows[i]["low"], abs(rows[i]["high"] - rows[i-1]["close"]), abs(rows[i]["low"] - rows[i-1]["close"])))
        atr = statistics.mean(true_ranges) if true_ranges else closes[-1] * .025
        atr_pct = atr / closes[-1] * 100 if closes[-1] else 0
        raw.append({"code": code, "name": names[code], "price": closes[-1], "avg_value": avg_value,
                    "revenue": revenue.get(code, 0), "eps": eps.get(code, 0),
                    "foreign": institutional.get(code, {}).get("foreign_1d", 0),
                    "trust": institutional.get(code, {}).get("trust_1d", 0),
                    "foreign_5d": institutional.get(code, {}).get("foreign_5d", 0),
                    "trust_5d": institutional.get(code, {}).get("trust_5d", 0),
                    "dealer_5d": institutional.get(code, {}).get("dealer_5d", 0),
                    "trust_streak": institutional.get(code, {}).get("trust_streak", 0),
                    "revenue_streak": revenue_stats.get(code, {}).get("revenue_streak", 0),
                    "revenue_10m_high": revenue_stats.get(code, {}).get("revenue_10m_high", False),
                    "split_adjusted": split_adjusted,
                    "momentum": momentum5, "volume_ratio": volume_ratio, "trend": trend, "atr": atr,
                    "industry": industries.get(code, ""), "ma20": ma20, "ma60": ma60,
                    "dist_ma20": (closes[-1] / ma20 - 1) * 100 if ma20 else 0,
                    "dist_ma60": (closes[-1] / ma60 - 1) * 100 if ma60 else 0,
                    "daily_change": daily_change,
                    "atr_pct": atr_pct, "news": news.get(code, 0)})
    for row in raw:
        avg_volume = statistics.mean(r.get("volume", 0) for r in series[row["code"]][-20:]) or 0
        row["institutional_intensity"] = ((row["foreign_5d"] + 1.5 * row["trust_5d"] + 0.5 * row["dealer_5d"])
                                          / (avg_volume * 5)) if avg_volume else 0.0
        row["trust_volume_ratio"] = (row["trust_5d"] / (avg_volume * 5)) if avg_volume else 0.0
        row["revenue_clipped"] = clip_revenue(row["revenue"])
    keys = ("revenue_clipped", "eps", "institutional_intensity", "momentum", "volume_ratio")
    distributions = {k: [r[k] for r in raw] for k in keys}
    for row in raw:
        p = {k: percentile(distributions[k], row[k]) for k in keys}
        news_score = min(row["news"] * 20, 100)
        rev = revenue_score(row["revenue"], p["revenue_clipped"],
                            {"revenue_streak": row["revenue_streak"], "revenue_10m_high": row["revenue_10m_high"]})
        inst = p["institutional_intensity"]
        row["revenue_score"] = rev
        row["institutional_score"] = inst
        row["stable"] = .25*rev + .25*p["eps"] + .15*inst + .20*row["trend"] + .10*p["volume_ratio"] + .05*news_score
        row["growth"] = .30*rev + .25*p["eps"] + .15*inst + .15*row["trend"] + .10*p["momentum"] + .05*news_score
        row["strong"] = .15*rev + .10*p["eps"] + .20*inst + .20*p["volume_ratio"] + .20*p["momentum"] + .10*row["trend"] + .05*news_score
        row["overall"] = (row["stable"] + row["growth"] + row["strong"]) / 3
        price = row["price"]
        row["entry_low"] = price * .995
        row["entry_high"] = price * 1.005
        row["fixed_stop"] = price * .95
        row["fixed_target"] = price * 1.08
        row["dynamic_stop"] = max(price - 1.5 * row["atr"], price * .90)
        risk = price - row["dynamic_stop"]
        row["dynamic_target"] = price + 2 * risk
        flags = []
        if row["atr_pct"] >= 4.5:
            flags.append("波動偏高")
        if row["momentum"] >= 15:
            flags.append("短線漲幅偏大")
        if row["volume_ratio"] >= 3:
            flags.append("爆量")
        if row["foreign"] < 0 and row["trust"] < 0:
            flags.append("法人賣超")
        if row["revenue"] > 100:
            flags.append("營收基期異常留意")
        row["risk_flags"] = flags or ["一般"]
    # 族群強弱（實驗）：族群 5 日平均動能與上漲家數比
    sectors = defaultdict(list)
    for row in raw:
        if row["industry"]:
            sectors[row["industry"]].append(row)
    sector_stats = {}
    for industry, members in sectors.items():
        sector_stats[industry] = {
            "industry": industry, "members": len(members),
            "avg_momentum5": statistics.mean(m["momentum"] for m in members),
            "up_ratio": sum(m["momentum"] > 0 for m in members) / len(members) * 100,
        }
    momentum_dist = [v["avg_momentum5"] for v in sector_stats.values()]
    for stats in sector_stats.values():
        stats["sector_score"] = .6 * percentile(momentum_dist, stats["avg_momentum5"]) + .4 * stats["up_ratio"]
    for row in raw:
        pos, label = position_score(row["dist_ma20"], row["dist_ma60"], row["momentum"],
                                    row["volume_ratio"], row["daily_change"])
        row["position_score"], row["position_label"] = pos, label
        row["sector_score"] = sector_stats.get(row["industry"], {}).get("sector_score", 50.0)
        row["experimental_score"] = .85 * row["overall"] + .10 * pos + .05 * row["sector_score"]
        if label in ("位置過高", "待止穩") and label not in row["risk_flags"]:
            row["risk_flags"] = [f for f in row["risk_flags"] if f != "一般"] + [label]
    return raw, latest_day


def card(row, index, score_key):
    reasons = [f"營收年增 {row['revenue']:.1f}%", f"EPS {row['eps']:.2f}", f"5日動能 {row['momentum']:.1f}%",
               f"量能 {row['volume_ratio']:.2f}倍", f"投信連買 {row.get('trust_streak', 0)} 天",
               f"法人籌碼 {row.get('institutional_score', 0):.0f} 分",
               f"位置 {row.get('position_label', '')}（距月線 {row.get('dist_ma20', 0):+.1f}%）",
               f"族群 {row.get('industry', '')} {row.get('sector_score', 0):.0f} 分"]
    risks = "、".join(row["risk_flags"])
    return f'''<article class="stock"><div class="rank">{index}</div><div class="stock-main"><h3>{html.escape(row['name'])} <small>{row['code']}</small></h3><p>{' · '.join(reasons)}</p><div class="levels"><span>參考區間 <b>{row['entry_low']:.2f}～{row['entry_high']:.2f}</b></span><span>固定停損 <b class="down">{row['fixed_stop']:.2f}</b></span><span>固定目標 <b class="up">{row['fixed_target']:.2f}</b></span><span>波動停損 <b class="down">{row['dynamic_stop']:.2f}</b></span><span>波動目標 <b class="up">{row['dynamic_target']:.2f}</b></span></div><p class="risk">風險：{risks}</p></div><div class="score">{row[score_key]:.1f}<small>分</small></div></article>'''


def update_tracking(rows, latest_day, limit):
    path = DOCS / "history.json"
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        records = []
    prices = {r["code"]: r["price"] for r in rows}
    for record in records:
        if record.get("last_update") != latest_day.isoformat() and record.get("status") == "追蹤中":
            record["age"] = record.get("age", 0) + 1
        if record["code"] in prices:
            record["latest_price"] = prices[record["code"]]
            record["return_pct"] = (record["latest_price"] / record["entry_price"] - 1) * 100
        if record.get("age", 0) >= 5:
            record["status"] = "已完成"
        record["last_update"] = latest_day.isoformat()
    if not any(r.get("date") == latest_day.isoformat() for r in records):
        top = sorted(rows, key=lambda r: r["overall"], reverse=True)[:limit]
        for row in top:
            records.append({"date": latest_day.isoformat(), "code": row["code"], "name": row["name"],
                            "entry_price": row["price"], "latest_price": row["price"], "return_pct": 0,
                            "age": 0, "status": "追蹤中", "last_update": latest_day.isoformat()})
    records = records[-200:]
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    completed = [r for r in records if r.get("status") == "已完成"]
    if not completed:
        return "累積資料中；滿 5 個交易日後顯示績效。"
    wins = sum(r.get("return_pct", 0) > 0 for r in completed)
    average = statistics.mean(r.get("return_pct", 0) for r in completed)
    return f"已完成 {len(completed)} 筆追蹤，勝率 {wins / len(completed) * 100:.1f}%，平均報酬 {average:.2f}% 。"


def update_factor_validation(rows, latest_day):
    """實驗版 vs 正式版 Top 10 向前驗證（5 個交易日）。"""
    path = DOCS / "factor_validation.json"
    try:
        records = json.loads(path.read_text(encoding="utf-8")).get("records", [])
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        records = []
    prices = {r["code"]: r["price"] for r in rows}
    for record in records:
        if record.get("last_update") != latest_day.isoformat() and record.get("status") == "追蹤中":
            record["age"] = record.get("age", 0) + 1
        if record["code"] in prices:
            record["latest_price"] = prices[record["code"]]
            record["return_pct"] = (record["latest_price"] / record["entry_price"] - 1) * 100
        if record.get("age", 0) >= 5:
            record["status"] = "已完成"
        record["last_update"] = latest_day.isoformat()
    if not any(r.get("date") == latest_day.isoformat() for r in records):
        for version, key in (("official", "overall"), ("experimental", "experimental_score")):
            for row in sorted(rows, key=lambda r: r[key], reverse=True)[:10]:
                records.append({"date": latest_day.isoformat(), "version": version, "code": row["code"],
                                "name": row["name"], "entry_price": row["price"], "latest_price": row["price"],
                                "return_pct": 0, "age": 0, "status": "追蹤中",
                                "position_score": row.get("position_score"), "sector_score": row.get("sector_score"),
                                "last_update": latest_day.isoformat()})
    records = records[-1000:]
    summary = {}
    for version in ("official", "experimental"):
        done = [r for r in records if r["version"] == version and r.get("status") == "已完成"]
        summary[version] = {"completed": len(done),
                            "win_rate": (sum(r["return_pct"] > 0 for r in done) / len(done) * 100) if done else None,
                            "average_return": statistics.mean(r["return_pct"] for r in done) if done else None}
    DOCS.mkdir(exist_ok=True)
    path.write_text(json.dumps({"market_date": latest_day.isoformat(), "summary": summary, "records": records},
                               ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def render(rows, latest_day, market_rows):
    labels = [("stable", "穩健 Top 5"), ("growth", "成長 Top 5"), ("strong", "強勢 Top 5"), ("overall", "綜合 Top 5")]
    breadth = sum(r["trend"] >= 66 for r in rows) / len(rows) * 100 if rows else 0
    market_weak = breadth < 45
    limit = 3 if market_weak else 5
    tracking_summary = update_tracking(rows, latest_day, limit)
    forward = forward_validation.update(rows, latest_day.isoformat(), market_rows, DOCS)
    forward_done = forward["summary"]["revenue_only"]["completed"]
    market_label = f"大盤偏弱：每組降為 Top 3（多頭排列比率 {breadth:.1f}%）" if market_weak else f"大盤正常（多頭排列比率 {breadth:.1f}%）"
    sections = []
    if DATA_WARNINGS:
        warnings = "".join(f"<li>{html.escape(message)}</li>" for message in DATA_WARNINGS)
        sections.append(f'<section class="data-warning"><strong>資料品質提醒</strong><ul>{warnings}</ul></section>')
    sections.append('<section><a href="enhanced_rank.html">強化選股 Top 5（實驗）</a>：相對強弱、法人、價量突破、財務品質及籌碼風險。</section>')
    sections.append('<section><a href="beneficiary_rank.html">台積電／聯發科供應鏈受惠 Top 5（觀察版）</a>：關聯證據、財務品質、回檔位置與止跌訊號；尚未併入正式排名。</section>')
    sections.append('<section><a href="kline_forecast.html">K線機率預測 Top 5（觀察版）</a>：未來3日／5日方向機率、統計價格區間與向前驗證。</section>')
    sections.append('<section><a href="unified_rank.html">整合總分 Top 5（實驗）</a>：基本技術、國內消息、國際事件及美股隔夜合成單一分數。</section>')
    sections.append('<section><a href="us_market.html">美股隔夜加權 Top 5（實驗）</a>：每天早上更新昨夜美股收盤訊號。</section>')
    sections.append('<section><a href="international_rank.html">國際事件加權 Top 5（實驗）</a>：公司證據、事件加減分及向前比較。</section>')
    sections.append('<section><a href="global_events.html">國際重大事件雷達（免費規則版，不加分）</a></section>')
    sections.append('<section><a href="eps_observer.html">公告原文＋單月 EPS 觀察表（不加分）</a></section>')
    sections.append('<section><a href="news.html">消息加分版 Top 5（實驗）</a>：訂單、話題、龍頭與專利技術，附來源與評分原因。</section>')
    for key, label in labels:
        top = sorted(rows, key=lambda r: r[key], reverse=True)[:limit]
        shown_label = label.replace("Top 5", f"Top {limit}")
        sections.append(f'<section id="{key}"><h2>{shown_label}</h2>{"".join(card(r, i + 1, key) for i, r in enumerate(top))}</section>')
    exp_top = sorted(rows, key=lambda r: r["experimental_score"], reverse=True)[:10]
    sections.append(f'<section id="experimental"><h2>實驗版 Top 10（位置＋族群，未併入正式排名）</h2>{"".join(card(r, i + 1, "experimental_score") for i, r in enumerate(exp_top))}</section>')
    sector_members = defaultdict(list)
    for r in rows:
        if r.get("industry"):
            sector_members[r["industry"]].append(r)
    sector_rows = sorted(
        ({"industry": k, "members": len(v), "score": v[0]["sector_score"],
          "avg_momentum5": statistics.mean(m["momentum"] for m in v),
          "leader": max(v, key=lambda m: m["experimental_score"])} for k, v in sector_members.items()),
        key=lambda x: x["score"], reverse=True)[:5]
    sector_html = "".join(
        f'<p>{html.escape(x["industry"])}：族群分 {x["score"]:.0f}，5日平均動能 {x["avg_momentum5"]:+.1f}%，'
        f'代表股 {html.escape(x["leader"]["name"])} {x["leader"]["code"]}</p>' for x in sector_rows)
    sections.append(f'<section id="sectors"><h2>族群熱度 Top 5（實驗）</h2>{sector_html}</section>')
    factor_summary = update_factor_validation(rows, latest_day)
    sections.append(f'<section><h2>因子向前驗證</h2><p>正式版完成 {factor_summary["official"]["completed"]} 筆，'
                    f'實驗版完成 {factor_summary["experimental"]["completed"]} 筆；滿 5 個交易日後比較勝率與平均報酬，'
                    f'累積 60 個交易日且實驗版勝出才考慮升正式版。</p></section>')
    (DOCS / "experimental_rank.json").write_text(json.dumps(
        {"market_date": latest_day.isoformat(),
         "ranking": [{k: r.get(k) for k in ("code", "name", "industry", "overall", "experimental_score",
                                            "position_score", "position_label", "dist_ma20", "dist_ma60",
                                            "sector_score", "risk_flags")} for r in
                     sorted(rows, key=lambda r: r["experimental_score"], reverse=True)[:50]],
         "sectors": [{k: x[k] for k in ("industry", "members", "score", "avg_momentum5")} for x in sector_rows]},
        ensure_ascii=False, indent=2), encoding="utf-8")
    stamp = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    page = f'''<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>台股 AI 選股 V2</title><style>
:root{{--bg:#f4f6f9;--card:#fff;--ink:#172033;--muted:#667085;--brand:#1d4ed8;--up:#dc2626;--down:#15803d}}*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font-family:system-ui,"Noto Sans TC",sans-serif}}main{{max-width:920px;margin:auto;padding:24px 16px 60px}}header{{background:linear-gradient(135deg,#172554,#2563eb);color:white;border-radius:22px;padding:28px;margin-bottom:18px}}h1{{margin:0 0 8px;font-size:clamp(26px,6vw,40px)}}header p{{margin:5px 0;opacity:.9}}.market{{background:#fff7ed;color:#9a3412;padding:13px 15px;border-radius:14px;margin:14px 0;font-weight:700}}.history{{background:#eef2ff;color:#3730a3;padding:13px 15px;border-radius:14px;margin:10px 0}}nav{{display:flex;gap:8px;overflow:auto;margin:16px 0}}nav a{{white-space:nowrap;background:white;color:var(--brand);padding:10px 14px;border-radius:999px;text-decoration:none;font-weight:700}}section{{margin-top:28px}}h2{{font-size:21px}}.stock{{display:grid;grid-template-columns:34px 1fr auto;align-items:start;gap:12px;background:var(--card);padding:16px;margin:10px 0;border-radius:16px;box-shadow:0 3px 16px #1720330d}}.rank{{display:grid;place-items:center;width:30px;height:30px;border-radius:50%;background:#dbeafe;color:#1d4ed8;font-weight:800}}h3{{margin:0 0 5px}}h3 small{{color:var(--muted);font-weight:500}}.stock p{{margin:0;color:var(--muted);font-size:13px;line-height:1.5}}.levels{{display:flex;flex-wrap:wrap;gap:7px;margin:10px 0}}.levels span{{background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:6px 8px;font-size:12px}}.up{{color:var(--up)}}.down{{color:var(--down)}}.risk{{color:#9a3412!important}}.score{{font-size:24px;font-weight:800;color:var(--brand)}}.score small{{font-size:12px;margin-left:2px}}footer{{color:var(--muted);font-size:12px;margin-top:30px;line-height:1.6}}@media(max-width:600px){{.stock{{grid-template-columns:30px 1fr}}.score{{grid-column:2;font-size:18px}}}}
</style></head><body><main><header><h1>台股 AI 選股 V2</h1><p>3～5 個交易日決策輔助 · 僅台灣上市股票</p><p>行情日：{latest_day.isoformat()}　更新：{stamp}</p></header><div class="market">{market_label}</div><div class="history">績效追蹤：{tracking_summary}</div><div class="history"><a href="forward_validation.html">每日向前驗證</a>：目前完成 {forward_done} 筆，資料持續累積。</div><nav>{''.join(f'<a href="#{k}">{v.replace(" Top 5", "")}</a>' for k,v in labels)}</nav>{''.join(sections)}<footer>參考區間以收盤價 ±0.5% 計算；固定停損 -5%、固定目標 +8%；波動價格採 14 日真實波幅估算。大盤濾網使用合格股票的均線廣度。所有價格僅供研究，不構成投資建議或獲利保證。資料來源：臺灣證券交易所 OpenAPI／公開資訊觀測站。</footer></main></body></html>'''
    DOCS.mkdir(exist_ok=True)
    (DOCS / "index.html").write_text(page, encoding="utf-8")
    (DOCS / "results.json").write_text(json.dumps({"market_date": latest_day.isoformat(), "data_warnings": DATA_WARNINGS, "stocks": rows}, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    DATA_WARNINGS.clear()
    history = trading_history()
    rows, latest_day = build_scores(history)
    if len(rows) < 20:
        raise RuntimeError(f"通過篩選的股票過少：{len(rows)}")
    render(rows, latest_day, history[-1])
    print(f"完成：{latest_day}，候選 {len(rows)} 檔，頁面位於 docs/index.html")


if __name__ == "__main__":
    main()
