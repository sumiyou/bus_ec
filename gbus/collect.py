"""좌석 수집기. 종료 시각까지 API 응답 원문을 data/raw/날짜.jsonl에 쌓고, 끝나면 표를 만든다.

실행: python -m gbus.collect            지금 시각에 맞는 경로를 종료 시각까지 수집
      python -m gbus.collect --check    연결만 확인하고 끝냄
"""
import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import lock, summary
from .api import ARRIVAL, BASE_URL, LOCATION, STATIONS, Api, read_api_key
from .common import ROOT, as_list, read_json

KST = timezone(timedelta(hours=9))


def now():
    """서버 시계가 UTC여도 한국 시각으로 기록한다."""
    return datetime.now(KST).replace(tzinfo=None)


def at(day, hhmm):
    h, m = map(int, hhmm.split(":"))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def choose_commutes(commutes, t, commute_id="", check=False):
    """지금이 수집 시간 안이거나 10분 안에 시작하는 경로. 확인(--check)은 전부."""
    if commute_id:
        return [c for c in commutes if c["id"] == commute_id]
    if check:
        return list(commutes)
    return [c for c in commutes if t + timedelta(minutes=10) >= at(t, c["startTime"]) and t < at(t, c["endTime"])]


def list_targets(commutes):
    """한 번 돌 때 부를 조회. 경로끼리 겹치는 노선과 정류장은 한 번만 부른다."""
    targets = {}
    for c in commutes:
        for r in c["routes"]:
            targets["location", str(r["routeId"])] = (LOCATION, f"routeId={r['routeId']}")
        for s in c["stops"]:
            targets["arrival", str(s["stationId"])] = (ARRIVAL, f"stationId={s['stationId']}")
    return targets


class Collector:
    def __init__(self, api, data_dir):
        self.api, self.data_dir = api, Path(data_dir)
        (self.data_dir / "raw").mkdir(parents=True, exist_ok=True)

    def log(self, text):
        line = f"{now():%Y-%m-%d %H:%M:%S} {text}"
        print(line, flush=True)
        with open(self.data_dir / "collect.log", "a", encoding="utf-8", newline="\n") as f:
            f.write(line + "\n")

    def check_stops(self, commutes):
        """config의 순번이 아직 맞는지 확인하고, 노선별 정류장 이름을 돌려준다."""
        names, lists = {}, {}
        for c in commutes:
            stop_ids = {str(s["stationId"]) for s in c["stops"]}
            for route in c["routes"]:
                rid = str(route["routeId"])
                if rid not in lists:
                    r = self.api.call(STATIONS, f"routeId={rid}")
                    if not r.ok:
                        self.log(f"[주의] {route['name']} 정류장 목록 조회 실패: {r.message}")
                        continue
                    lists[rid] = {int(s["stationSeq"]): s for s in as_list(r.data and r.data.get("busRouteStationList"))}
                    names[rid] = {str(seq): str(s["stationName"]) for seq, s in lists[rid].items()}
                for seq in [*route["boardSeqs"], route["destSeq"]]:
                    s = lists[rid].get(seq)
                    if not s:
                        self.log(f"[주의] {route['name']} {seq}번째 정류장이 목록에 없음")
                        continue
                    self.log(f"{c['name']} {route['name']} {seq}번째: {s['stationName']}")
                    if seq in route["boardSeqs"] and str(s["stationId"]) not in stop_ids:
                        self.log(f"[주의] config의 정류장과 다름. 노선이 바뀌었을 수 있음: {s['stationId']}")
        return names

    def save_stop_names(self, names):
        """만석이 된 정류장을 이름으로 적기 위해 남긴다. 조회에 실패한 노선은 전에 저장한 것을 유지한다."""
        file = self.data_dir / "stops.json"
        merged = (read_json(file) if file.exists() else {}) | names
        if merged:
            file.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")

    def check(self, targets):
        failed = 0
        for (kind, id_), (path, query) in targets.items():
            r = self.api.call(path, query)
            if not r.ok:
                failed += 1
                self.log(f"[실패] {kind} {id_}: {r.message}")
                continue
            self.log(f"[정상] {kind} {id_} (code {r.code})")
            for b in as_list(kind == "location" and r.data and r.data.get("busLocationList")):
                self.log(f"   {b['plateNo']}: {b['stationSeq']}번째 정류장, 빈자리 {b['remainSeatCnt']}")
        self.log(f"확인 끝: {failed}개 실패" if failed else "확인 끝: 모두 정상")
        return failed == 0

    def append(self, kind, id_, body):
        t = now()
        rec = {"t": f"{t:%Y-%m-%dT%H:%M:%S}", "kind": kind, "id": id_, "body": body}
        with open(self.data_dir / "raw" / f"{t:%Y-%m-%d}.jsonl", "ab+") as f:
            # 전에 쓰다가 꺼져 줄이 덜 끝났으면 줄을 바꿔, 이번 기록까지 깨지지 않게 한다
            if f.tell():
                f.seek(-1, 2)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            # 화면 서버가 "kind":"...","id":"..." 모양으로 찾으므로 빈칸 없이 쓴다
            f.write((json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode())

    def run(self, targets, end, interval, max_ticks=0):
        saved = errors = ticks = 0
        while ticks < max_ticks if max_ticks else now() < end:
            following = now() + timedelta(seconds=interval)
            for (kind, id_), (path, query) in targets.items():
                r = self.api.call(path, query)
                if r.ok:
                    self.append(kind, id_, r.body)
                    saved += 1
                else:
                    errors += 1
                    self.log(f"[오류] {kind} {id_}: {r.message}")
            ticks += 1
            wait = (following - now()).total_seconds()
            if wait > 0:
                time.sleep(wait)
        self.log(f"수집 끝: 저장 {saved} 건, 오류 {errors} 건")
        return saved


def main(argv=None):
    p = argparse.ArgumentParser(description="버스 위치와 도착 정보를 수집한다")
    p.add_argument("--check", action="store_true", help="연결만 확인하고 끝낸다")
    p.add_argument("--commute", default="", help="config의 경로 id. 비우면 시각으로 고른다")
    p.add_argument("--config", default=ROOT / "config.json", type=Path)
    p.add_argument("--env", default=ROOT / ".env", type=Path)
    p.add_argument("--data-dir", default=ROOT / "data", type=Path)
    p.add_argument("--base-url", default=BASE_URL)
    p.add_argument("--interval", default=0, type=float, help="수집 간격(초). 비우면 config 값")
    p.add_argument("--max-ticks", default=0, type=int, help="시험용: 이만큼만 돌고 끝낸다")
    a = p.parse_args(argv)
    if sys.stdout and not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    config = read_json(a.config)
    c = Collector(Api(read_api_key(a.env), a.base_url), a.data_dir)
    selected = choose_commutes(config["commutes"], now(), a.commute, a.check)
    if not selected:
        c.log("지금은 수집 시간이 아님")
        return 0
    targets = list_targets(selected)
    if a.check:
        c.save_stop_names(c.check_stops(selected))
        return 0 if c.check(targets) else 1

    held = lock.acquire(a.data_dir)
    if held is None:
        c.log("이미 수집 중이라 끝냄")
        return 0
    c.save_stop_names(c.check_stops(selected))
    end = max(x["endTime"] for x in selected)
    c.log(f"{'+'.join(x['name'] for x in selected)} 수집 시작 (종료 예정 {end}, 호출 {len(targets)}개/회)")
    saved = c.run(targets, at(now(), end), a.interval or config["intervalSeconds"], a.max_ticks)
    if not saved:
        return 1
    try:
        c.log(summary.write_tables(a.data_dir, a.config))
    except Exception as e:  # 표는 나중에 다시 만들 수 있으니 수집은 성공으로 둔다
        c.log(f"[오류] 표 만들기 실패: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
