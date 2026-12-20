"""다음 수집 구간을 고른다. 출력: '모드 대기초' (구간 안이면 대기 0). 남은 구간이 없으면 'none 0'.
설정(config.json, incheon.json, calendar.json)은 실행 때 비공개 저장소에서 복사해 온 것을 읽는다."""
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))


def load(name):
    return json.load(open(name, encoding="utf-8-sig"))


def windows(day, gbus_from, incheon_from):
    cfg, ic = load("config.json"), load("incheon.json")
    out = []
    if day >= gbus_from:
        out += [(c["id"], c["startTime"], c["endTime"]) for c in cfg["commutes"]]
    if day >= incheon_from:
        out += [("incheon", r["startTime"], r["endTime"]) for r in ic["routes"][:1]]
    return out


def main(now=None):
    now = now or datetime.now(KST).replace(tzinfo=None)
    until = date.fromisoformat(os.environ["RUN_UNTIL"])
    gfrom, ifrom = date.fromisoformat(os.environ["GBUS_FROM"]), date.fromisoformat(os.environ["INCHEON_FROM"])
    holidays = {h["date"] for h in load("calendar.json")["holidays"]}
    day = now.date()
    while day <= until:
        if day.weekday() < 5 and day.isoformat() not in holidays:
            for mode, s, e in sorted(windows(day, gfrom, ifrom), key=lambda w: w[1]):
                start = datetime.combine(day, datetime.strptime(s, "%H:%M").time())
                end = datetime.combine(day, datetime.strptime(e, "%H:%M").time())
                if now < end - timedelta(minutes=2):
                    return f"{mode} {max(0, int((start - timedelta(minutes=1) - now).total_seconds()))}"
        day += timedelta(days=1)
    return "none 0"


if __name__ == "__main__":
    print(main(datetime.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else None))
