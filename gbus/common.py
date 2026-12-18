"""공용 함수. 파일 형식은 PowerShell 버전(common.ps1)과 같다."""
import csv
import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def read_json(path):
    # PowerShell이 저장한 파일은 앞에 BOM이 있을 수 있다
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def as_list(value):
    """API는 항목이 하나면 목록 대신 그 항목만 보낸다."""
    if not value:
        return []
    return value if isinstance(value, list) else [value]


def deck_of(low_plate):
    """lowPlate: 2 = 2층, 5 = 전세, 0 = 1층. 실제 기록의 최대 좌석 수로 확인함."""
    return {"2": "2층", "5": "전세", "0": "1층", "1": "1층"}.get(str(low_plate), "")


def day_type(calendar, day):
    """날짜 종류와 학습 반영 비율. 공휴일은 배차가 달라 평일 학습에서 뺀다(0)."""
    for h in calendar["holidays"]:
        if h["date"] == day:
            return {"type": "holiday", "label": h["label"], "weight": 0}
    if date.fromisoformat(day).weekday() >= 5:
        return {"type": "weekend", "label": "주말", "weight": 0}
    for p in calendar["periods"]:
        if p["from"] <= day <= p["to"]:
            return {"type": p["type"], "label": p["label"], "weight": p["weight"]}
    return {"type": "normal", "label": "", "weight": 1}


def read_feedback(data_dir):
    """탑승 피드백. 같은 버스와 정류장은 마지막 것만, 취소한 것은 빼고 돌려준다."""
    last = {}
    file = Path(data_dir) / "feedback.jsonl"
    if not file.exists():
        return last
    for line in file.read_text(encoding="utf-8-sig").splitlines():
        if not line:
            continue
        f = json.loads(line)
        key = (f["date"], f["commute"], f["route"], int(f["stopSeq"]), f["plate"])
        if f["result"] == "cancel":
            last.pop(key, None)
        else:
            last[key] = f
    return last


def write_csv(path, rows):
    """PowerShell의 Export-Csv와 같은 형식: BOM, CRLF, 값은 따옴표로 감싸고 None은 빈칸."""
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), quoting=csv.QUOTE_NOTNULL, lineterminator="\r\n")
        w.writeheader()
        w.writerows(rows)
