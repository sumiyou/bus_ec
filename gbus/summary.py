"""원본 기록을 "버스 한 대가 정류장을 지날 때의 좌석" 표로 바꾼다 -> data/passes.csv, data/slots.csv

실행: python -m gbus.summary [--data-dir 폴더] [--config 파일]
"""
import argparse
import json
import sys
from collections import namedtuple
from datetime import datetime, timedelta
from pathlib import Path

from .common import ROOT, as_list, day_type, deck_of, read_feedback, read_json, write_csv

# state(stateCd): 1 = 정류소 도착(탑승 전), 2 = 출발, 0 = 출발 후 이동 중. seats -1 = 정보 없음
Obs = namedtuple("Obs", "t route veh plate low seq state seats")


def minutes(later, earlier):
    return (later - earlier).total_seconds() / 60


def first(items, default=None):
    return next(iter(items), default)


def read_observations(file):
    """하루치 원본 기록에서 버스 위치만 꺼낸다. 수집 중 강제로 꺼져 깨진 줄은 건너뛰고 개수를 센다."""
    obs, broken = [], 0
    with open(file, encoding="utf-8-sig") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if rec["kind"] != "location":
                    continue
                body = json.loads(rec["body"])["response"].get("msgBody")
            except (ValueError, KeyError):
                broken += 1
                continue
            t = datetime.fromisoformat(rec["t"])
            for b in as_list(body and body.get("busLocationList")):
                obs.append(Obs(t, str(rec["id"]), str(b["vehId"]), b["plateNo"], str(b.get("lowPlate", "")),
                               int(b["stationSeq"]), int(b["stateCd"]), int(b.get("remainSeatCnt") or 0)))
    return obs, broken


def group_by_vehicle(obs):
    groups = {}
    for o in obs:
        groups.setdefault(o.veh, []).append(o)
    return groups.values()


def is_new_trip(prev, o):
    """순번이 뒤로 가거나 20분 넘게 끊기면 다음 운행으로 본다."""
    return prev is None or o.seq < prev.seq or minutes(o.t, prev.t) > 20


def split_trips(group):
    # 파일은 시간순으로 쌓이므로 정렬하지 않는다(같은 초의 순서가 뒤집힐 수 있음)
    trips, prev = [], None
    for o in group:
        if is_new_trip(prev, o):
            trips.append([])
        trips[-1].append(o)
        prev = o
    return trips


def full_point(known, ref, names):
    """만석이 된 정류장: 빈자리가 마지막으로 0이 된 지점. 1분 간격이라 건너뛴 구간은 범위로 적는다."""
    prev = start = last = None
    for o in known:
        if o.seats > 0:
            start = None
        elif start is None:
            start, prev = o, last
        last = o
        if o is ref:
            break
    if start is None or prev is None:
        return None  # 처음 볼 때부터 만석이면 어디서 찼는지 알 수 없다
    begin = prev.seq if prev.state == 1 else prev.seq + 1
    end = start.seq - 1 if start.state == 1 else start.seq
    if begin > end:
        begin = end = prev.seq

    def label(seq):
        return names.get(str(seq)) or f"{seq}번째 정류장"

    stop = label(end) if begin == end else f"{label(begin)}~{label(end)}"
    return {"seq": end, "stop": stop, "time": f"{start.t:%H:%M}"}


def find_slots(obs, route, table, day, kind):
    """순번별 배차: 기점(1~3번째 정류장)에 처음 나타난 시각을 시간표와 맞춘다.

    sub = 2층 예정에 1층, up = 1층 예정에 2층, ok = 예정대로,
    none = 지켜봤는데 해당 시각에 출발한 차가 안 보임(결행 또는 누락)
    """
    plan = [s for s in table["departures"] if s.get("deck") and not s.get("charter")]
    mine = [o for o in obs if o.route == route["routeId"]]
    if not plan or not mine or kind in ("weekend", "holiday"):
        return []
    starts = []
    for group in group_by_vehicle(mine):
        prev = None
        for o in group:
            if o.seq <= 3 and is_new_trip(prev, o):
                starts.append(o)
            prev = o
    slots, used = [], set()
    for s in plan:
        at = datetime.fromisoformat(f"{day} {s['time']}")
        until = at + timedelta(minutes=12)
        # 그 시각을 빠짐없이 지켜봤을 때만 센다
        if len({o.t for o in mine if at - timedelta(minutes=2) <= o.t <= until}) < 8:
            continue
        near = [o for o in starts if (o.veh, o.t) not in used and at - timedelta(minutes=3) <= o.t <= until]
        bus = min(near, key=lambda o: abs(minutes(o.t, at)), default=None)
        deck = ""
        if bus is None:
            status = "none"
        else:
            used.add((bus.veh, bus.t))
            deck = deck_of(bus.low)
            if s["deck"] == 2 and deck != "2층":
                status = "sub"
            elif s["deck"] == 1 and deck == "2층":
                status = "up"
            else:
                status = "ok"
        slots.append({
            "date": day, "route": route["name"], "no": str(s["no"]), "sched": s["time"],
            "plannedDeck": f"{s['deck']}층", "required2": bool(s.get("required2")),
            "plate": bus.plate if bus else None, "departTime": f"{bus.t:%H:%M}" if bus else "",
            "deck": deck, "status": status, "dayType": kind,
        })
    return slots


def summarize_pass(trip, commute, route, seq, next_stop, names):
    """한 번의 운행에서 정류장 하나를 지난 기록. 지나지 않았거나 처음부터 그 뒤였으면 None."""
    passed = first(o for o in trip if o.seq > seq or (o.seq == seq and o.state != 1))
    if passed is None or trip[0].seq >= seq:
        return None
    dest = first(o for o in trip if o.seq >= route["destSeq"])
    # 다른 정류장의 승하차가 섞이지 않은 값만 쓴다
    known = [o for o in trip if o.seats >= 0]
    before = first(o for o in reversed(known)
                   if (o.seq == seq and o.state == 1) or (o.seq == seq - 1 and o.state != 1))
    after = first(o for o in known
                  if (o.seq == seq and o.state != 1) or seq < o.seq < next_stop or (o.seq == next_stop and o.state == 1))
    # 떠난 뒤에도 자리가 남았으면 누구나 탈 수 있었고, 올 때 0이면 못 탄다.
    # 자리가 있었는데 떠날 때 0이면 줄 선 순서에 따라 갈린다.
    if after and after.seats > 0:
        result = "ok"
    elif before and before.seats == 0:
        result = "full"
    elif before and after:
        result = "queue"
    else:
        result = "unknown"
    ref = before if before and before.seats == 0 else after if after and after.seats == 0 else None
    full = (full_point(known, ref, names) if ref else None) or {}
    return {
        "date": f"{passed.t:%Y-%m-%d}", "commute": commute["id"], "route": route["name"], "stopSeq": seq,
        "plate": passed.plate, "passTime": f"{passed.t:%H:%M}",
        "seatsBefore": before.seats if before else None, "seatsAfter": after.seats if after else None, "result": result,
        "destTime": f"{dest.t:%H:%M}" if dest else "", "rideMin": round(minutes(dest.t, passed.t)) if dest else "",
        "weekday": passed.t.isoweekday() % 7,  # 0 = 일, 1 = 월 ... 6 = 토
        "deck": deck_of(passed.low), "capacity": None, "onboard": None, "feedback": "",
        "dayType": "", "dayLabel": "", "weight": 1,
        "fullSeq": full.get("seq"), "fullStop": full.get("stop"), "fullTime": full.get("time"),
        "slot": "", "slotStatus": "",
    }


def match_slot(row, slots):
    """이 버스가 90분 안에 기점을 떠난 순번."""
    at = datetime.fromisoformat(f"{row['date']} {row['passTime']}")
    found = None
    for s in slots:
        if (s["date"], s["route"], s["plate"]) != (row["date"], row["route"], row["plate"]):
            continue
        if 0 <= minutes(at, datetime.fromisoformat(f"{s['date']} {s['departTime']}")) <= 90:
            found = s
    return found


def build(data_dir, config_path=ROOT / "config.json"):
    """(통과 기록, 순번별 배차, 깨진 줄 수)를 돌려준다. 파일은 쓰지 않는다."""
    data_dir = Path(data_dir)
    config = read_json(config_path)
    calendar, timetable = read_json(ROOT / "calendar.json"), read_json(ROOT / "timetable.json")
    names_file = data_dir / "stops.json"  # 수집기가 저장한 노선별 정류장 이름
    stop_names = read_json(names_file) if names_file.exists() else {}
    rows, slots, broken, caps = [], [], 0, {}
    for file in sorted((data_dir / "raw").glob("*.jsonl")):
        day = file.stem
        obs, bad = read_observations(file)
        broken += bad
        for o in obs:  # 차량별로 지금까지 본 최대 빈자리
            caps[o.plate] = max(caps.get(o.plate, 0), o.seats)
        done = set()
        for commute in config["commutes"]:
            for route in commute["routes"]:
                if route["routeId"] not in done and route["name"] in timetable:
                    done.add(route["routeId"])
                    slots += find_slots(obs, route, timetable[route["name"]], day, day_type(calendar, day)["type"])
                for group in group_by_vehicle(o for o in obs if o.route == route["routeId"]):
                    for trip in split_trips(group):
                        for seq, next_stop in zip(route["boardSeqs"], route["nextStopSeqs"]):
                            row = summarize_pass(trip, commute, route, seq, next_stop, stop_names.get(route["routeId"], {}))
                            if row:
                                rows.append(row)
    rows.sort(key=lambda r: (r["date"], r["passTime"], r["route"], r["stopSeq"]))
    feedback = read_feedback(data_dir)
    for r in rows:
        f = feedback.get((r["date"], r["commute"], r["route"], r["stopSeq"], r["plate"]))
        r["feedback"] = f["result"] if f else ""
        d = day_type(calendar, r["date"])
        r["dayType"], r["dayLabel"], r["weight"] = d["type"], d["label"], d["weight"]
        # 2층은 69석(차에 따라 70~71석으로도 잡힘), 1층과 전세버스는 44석
        if r["deck"]:
            r["capacity"] = max(69, caps[r["plate"]]) if r["deck"] == "2층" else 44
            if r["seatsAfter"] is not None:
                r["onboard"] = r["capacity"] - r["seatsAfter"]
        s = match_slot(r, slots)
        if s:
            r["slot"], r["slotStatus"] = s["no"], s["status"]
    return rows, slots, broken


def write_tables(data_dir, config_path=ROOT / "config.json"):
    """표 두 개를 쓰고 결과를 한 줄로 돌려준다."""
    rows, slots, broken = build(data_dir, config_path)
    if slots:
        write_csv(Path(data_dir) / "slots.csv", slots)
    if rows:
        write_csv(Path(data_dir) / "passes.csv", rows)
        text = f"통과 기록 {len(rows)}건, 순번별 배차 {len(slots)}건"
    else:
        text = "아직 정류장을 지난 버스 기록이 없습니다."
    return text + (f" (주의: 깨진 줄 {broken}개를 건너뜀)" if broken else "")


def main(argv=None):
    p = argparse.ArgumentParser(description="원본 기록을 정류장 통과 표로 바꾼다")
    p.add_argument("--config", default=ROOT / "config.json")
    p.add_argument("--data-dir", default=ROOT / "data", type=Path)
    a = p.parse_args(argv)
    if sys.stdout and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    print(write_tables(a.data_dir, a.config))


if __name__ == "__main__":
    main()
