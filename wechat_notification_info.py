"""Display metadata and Beijing delivery deadlines for WeChat notifications."""

import hashlib
import re
from datetime import datetime, timedelta, timezone


BEIJING = timezone(timedelta(hours=8))
PREMARKET_TITLE = re.compile(r"盘前|开盘前|开盘提醒")
MORNING_TITLE = re.compile(r"早报|晨报|晨间包|(?:早间|晨间)(?:简报|快报|资讯|播报)")
PREMARKET_KEY = re.compile(r"(?:^|[-_])(?:pre[-_]?(?:market|open)|panqian)(?:[-_]|\d|$)", re.I)
MORNING_KEY = re.compile(r"(?:^|[-_])(?:morning|zaobao|chenbao)(?:[-_]|\d|$)", re.I)
KEY_DATE = re.compile(r"(?<!\d)(20\d{6})(?!\d)")
TITLE_RETENTION = 7 * 86400
SERIES_DATE = re.compile(r"\s*(?:20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}|20\d{6}|\d{1,2}月\d{1,2}日)")
DATED_NOTIFICATION_KEY = re.compile(
    r"^(?P<series>.+?)[_-](?:at[_-])?(?P<day>20\d{6}|20\d{2}-\d{2}-\d{2})(?:[_-](?P<time>\d{4}))?$",
    re.IGNORECASE,
)


def series_title(title):
    return SERIES_DATE.sub("", title).strip(" ｜|·－-（()）") or title


def notification_schedule(key):
    """Read the series and optional Beijing planned time from a dated idempotency key."""
    match = DATED_NOTIFICATION_KEY.fullmatch(key)
    if not match:
        return None, None
    day = match["day"].replace("-", "")
    planned = match["time"]
    try:
        at = datetime.strptime(day + (planned or "0000"), "%Y%m%d%H%M").replace(tzinfo=BEIJING)
    except ValueError:
        return None, None
    series = re.sub(r"[-_]+", "-", match["series"].lower())
    return hashlib.sha256(series.encode()).hexdigest(), at.timestamp() if planned else None
KNOWN_TITLE = re.compile(
    r"^(?:市场见闻|AI\s*日报|快讯精选|财报日历|新能源车日报|国内热点日报|科技产业周报|自选股周复盘|A股收盘复盘)"
    r"(?:\s|[｜|·：:（(]|$)"
)
REASONS = {
    "context": "截止前微信会话未恢复",
    "rate_limit": "微信限流，截止前未完成发送",
    "deadline": "到截止时间时仍未发出",
    "late_arrival": "提交时已过发送截止时间",
}


def notification_title(text, key="", *, image=False):
    line = next((x.strip() for x in text.splitlines() if x.strip()), "")
    heading = re.match(r"^(?:【([^】]{1,75})】|#{1,6}\s+(.{1,75})$)", line)
    if heading:
        line = heading[1] or heading[2]
    line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
    line = re.sub(r"https?://\S+", "", line)
    line = "".join(char for char in line if char.isprintable())
    line = " ".join(line.strip(" #*>`_-=\u200b").split())
    if line and (heading or (len(line) <= 65 and (
        KNOWN_TITLE.search(line) or PREMARKET_TITLE.search(line) or MORNING_TITLE.search(line)
    ))):
        return line if len(line) <= 48 else line[:47] + "…"
    if PREMARKET_KEY.search(key):
        return "盘前提醒"
    if MORNING_KEY.search(key):
        return "科技早报" if key.lower().startswith("tech_") else "早报"
    if key.lower().startswith("market_close_"):
        return "收盘复盘"
    if image and key.startswith("a-share-close-image-"):
        return "A股收盘深度复盘"
    if image and key.startswith("daily-warm-image-"):
        return "每日鸡汤图"
    return ""


def is_premarket(title, key=""):
    return bool(PREMARKET_TITLE.search(title) or PREMARKET_KEY.search(key))


def delivery_deadline(title, key, supplied):
    premarket = is_premarket(title, key)
    if not premarket and not (MORNING_TITLE.search(title) or MORNING_KEY.search(key)):
        return supplied, False
    day = datetime.fromtimestamp(supplied, BEIJING)
    keyed = KEY_DATE.search(key)
    if keyed:
        try:
            day = datetime.strptime(keyed[1], "%Y%m%d").replace(tzinfo=BEIJING)
        except ValueError:
            pass
    cutoff = day.replace(hour=9, minute=30 if premarket else 15, second=0, microsecond=0).timestamp()
    return (min(supplied, cutoff) if premarket else cutoff), True


def expiry_reason(row, rejection):
    if row["expiry_reason"] in REASONS:
        return REASONS[row["expiry_reason"]]
    if row["status"] in ("context_required", "context_required_image") or rejection.get("ret") == -2 or rejection.get("errcode") == -2:
        return REASONS["context"]
    if rejection.get("http_status") == 429:
        return REASONS["rate_limit"]
    return REASONS["deadline"]
