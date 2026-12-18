"""인천 버스 수집기. collect-incheon.ps1과 같은 기록을 data/incheon에 남긴다.

시간표가 없는 노선의 위치와 도착 예정을 쌓아 나중에 출발 간격과 회차 대기를 배운다.
실행: python -m gbus.incheon            지금 시간대 노선을 endTime까지 수집
      python -m gbus.incheon --check    정류장과 노선을 찾아보고 연결만 확인
"""
import argparse
import json
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote

from . import lock
from .api import read_api_key
from .collect import Collector, at, choose_commutes, now
from .common import ROOT, read_json

BASE_URL = "https://apis.data.go.kr/6280000"
STOP_NAMES = "busStationService/getBusStationNmList"
STOP_ROUTES = "busStationService/getBusStationViaRouteList"
ROUTE_INFO = "busRouteService/getBusRouteNo"
ROUTE_STOPS = "busRouteService/getBusRouteSectionList"
LOCATION = "busLocationService/getBusRouteLocation"
ARRIVAL = "busArrivalService/getBusArrivalList"


@dataclass
class Reply:
    ok: bool = False
    code: str | None = None
    message: str = ""
    body: str = ""  # 원문 XML
    items: list = field(default_factory=list)  # itemList를 이름=값으로


def parse(body):
    """저장한 원문을 다시 읽을 때도 쓴다."""
    r = Reply(body=body)
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        root = None
    head = root.find(".//msgHeader") if root is not None else None
    if head is None:
        # 키 오류, 한도 초과, 제공기관 오류는 공공데이터포털이 따로 감싼 XML로 온다
        gw = root.find(".//cmmMsgHeader") if root is not None else None
        if gw is not None:
            r.message = f"포털 오류 {gw.findtext('returnReasonCode', '')} {gw.findtext('errMsg', '')} {gw.findtext('returnAuthMsg', '')}".strip()
        else:
            r.message = "API가 예상과 다른 응답을 보냄: " + body[:300]
        return r
    r.code = (head.findtext("resultCode") or "").strip()
    r.message = (head.findtext("resultMsg") or "").strip()
    r.items = [{c.tag: (c.text or "").strip() for c in item} for item in root.iter("itemList")]
    # 0 = 정상, 4 = 결과 없음(운행 중인 버스 없음). 앞에 0을 붙이거나 정상을 1로 보낸다는 문서도 있어, 항목이 왔으면 정상으로 본다
    r.ok = bool(r.items) or r.code.lstrip("0") in ("", "4") or "정상" in r.message or r.message == "OK"
    return r


def seats(value):
    """빈자리. 255는 정보 없음(서울/경기 차량)."""
    return int(value) if str(value).isdigit() and int(value) != 255 else None


class Api:
    def __init__(self, key, base_url=BASE_URL, timeout=15):
        self._key, self.base_url, self.timeout = key, base_url, timeout

    def call(self, path, query):
        """실패해도 예외를 던지지 않는다. 오류 메시지에서 인증키는 가린다."""
        r = Reply()
        try:
            url = f"{self.base_url}/{path}?serviceKey={self._key}&pageNo=1&numOfRows=200&{query}"
            # Accept가 application/xml이 아니면 인천 서버가 오류를 내고 포털은 04 HTTP_ERROR로 돌려준다
            req = urllib.request.Request(url, headers={"Accept": "application/xml"})
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                r = parse(resp.read().decode("utf-8", "replace"))
        except Exception as e:  # 한 번의 실패로 수집이 멈추면 안 된다
            r.message = str(e) or type(e).__name__
        for secret in (self._key, unquote(self._key)):
            r.message = r.message.replace(secret, "***")
        return r


class IncheonCollector(Collector):
    pause = 0.3  # 경유 노선을 한꺼번에 부르면 429(요청 과다)가 난다

    def find_stop(self, route, stop):
        """정류장 이름으로 찾아 표지판 번호로 고르고, 그 정류장을 지나는 같은 번호 노선을 돌려준다."""
        a = self.api.call(STOP_NAMES, "bstopNm=" + quote(stop["name"], safe=""))
        if not a.ok:
            self.log(f"[주의] {stop['name']} 정류장 조회 실패: {a.message}")
            return None
        hits = [s for s in a.items if s.get("SHORT_BSTOPID") == str(stop["shortId"])]
        if not hits:
            seen = ", ".join(f"{s.get('BSTOPNM', '')}({s.get('SHORT_BSTOPID', '')})" for s in a.items[:8])
            self.log(f"[주의] '{stop['name']}'에 번호 {stop['shortId']}인 정류장이 없음. 찾은 것: {seen}")
            return None
        # 같은 표지판 번호를 쓰는 정류장 ID가 여럿이고 그중 하나에만 노선이 지나가기도 한다
        for h in hits:
            time.sleep(self.pause)
            v = self.api.call(STOP_ROUTES, f"bstopId={h['BSTOPID']}")
            if not v.ok:
                self.log(f"[주의] {stop['name']}({h['BSTOPID']}) 경유 노선 조회 실패: {v.message}")
                continue
            via = [x for x in v.items if x.get("ROUTENO") == str(route["routeNo"])]
            if via:
                return {"bstopId": h["BSTOPID"], "name": h.get("BSTOPNM", ""), "via": via}
        self.log(f"[주의] {stop['name']}(번호 {stop['shortId']})를 지나는 {route['routeNo']}번이 없음. "
                 f"정류장 ID: {', '.join(h['BSTOPID'] for h in hits)}")
        return None

    def resolve(self, route):
        """노선 ID와 두 정류장의 순번. 같은 노선이 정류장을 두 번 지나면 타는 곳이 앞이고 방향이 같은 쪽을 고른다."""
        b, d = self.find_stop(route, route["board"]), self.find_stop(route, route["dest"])
        if not b or not d:
            return None
        pairs = [(x, y) for x in b["via"] for y in d["via"] if x["ROUTEID"] == y["ROUTEID"] and int(x["BSTOPSEQ"]) < int(y["BSTOPSEQ"])]
        if not pairs:
            self.log(f"[주의] {route['routeNo']}번이 {b['name']} 다음에 {d['name']}에 서는 노선을 못 찾음 "
                     f"(타는 곳 {len(b['via'])}건, 내리는 곳 {len(d['via'])}건)")
            return None
        x, y = sorted(pairs, key=lambda p: p[0].get("DIRCD") != p[1].get("DIRCD"))[0]
        info = {"routeId": x["ROUTEID"], "routeNo": str(route["routeNo"]), "checked": f"{now():%Y-%m-%dT%H:%M:%S}",
                "board": {"bstopId": b["bstopId"], "name": b["name"], "seq": int(x["BSTOPSEQ"]), "dircd": x.get("DIRCD", "")},
                "dest": {"bstopId": d["bstopId"], "name": d["name"], "seq": int(y["BSTOPSEQ"]), "dircd": y.get("DIRCD", "")}}
        # 화면의 '앞으로 올 버스'는 이 정류장을 지난 차부터 보여준다. 방향마다 표지판 번호가 달라 번호로 고른다
        if route.get("upcomingFrom"):
            s = self.api.call(ROUTE_STOPS, f"routeId={info['routeId']}")
            hit = next((i for i in s.items if i.get("SHORT_BSTOPID") == str(route["upcomingFrom"]["shortId"])), None)
            if hit:
                info["upcomingFrom"] = {"name": hit.get("BSTOPNM", ""), "seq": int(hit["BSTOPSEQ"])}
            else:
                self.log(f"[주의] {route['upcomingFrom']['name']}(번호 {route['upcomingFrom']['shortId']})를 "
                         f"노선 정류장 목록에서 못 찾음: {s.message}")
        return info

    def prepare(self, routes, check):
        """노선을 찾아 routes.json에 남기고 한 번 돌 때 부를 조회를 돌려준다. 찾기가 실패하면 전에 찾은 값을 쓴다."""
        file = self.data_dir / "routes.json"
        cache = read_json(file) if file.exists() else {}
        targets, failed = {}, 0
        for r in routes:
            info, old = self.resolve(r), cache.get(r["id"])
            if info:
                if old and (old["routeId"], old["board"]["seq"], old["dest"]["seq"]) != (info["routeId"], info["board"]["seq"], info["dest"]["seq"]):
                    self.log(f"[주의] {r['name']} 노선이나 정류장 순번이 바뀜: {old['routeId']} {old['board']['seq']}->{old['dest']['seq']} "
                             f"=> {info['routeId']} {info['board']['seq']}->{info['dest']['seq']}")
                if "upcomingFrom" not in info and old and old.get("upcomingFrom"):
                    info["upcomingFrom"] = old["upcomingFrom"]
                cache[r["id"]] = info
            elif old:
                info = old
                self.log(f"{r['name']}: 전에 찾은 노선 정보로 계속함")
            else:
                failed += 1
                self.log(f"[오류] {r['name']}: 노선을 찾지 못해 수집할 수 없음")
                continue
            self.log(f"{r['name']} 노선 {info['routeId']}: {info['board']['name']} {info['board']['seq']}번째 -> "
                     f"{info['dest']['name']} {info['dest']['seq']}번째")
            if ("location", info["routeId"]) not in targets:
                targets["location", info["routeId"]] = (LOCATION, f"routeId={info['routeId']}")
                # 노선 정보(기점, 종점, 배차 간격)와 정류장 목록은 원문으로 남긴다. 해석은 나중에 한다
                if not check:
                    for kind, path, query in (("routeInfo", ROUTE_INFO, f"routeNo={info['routeNo']}"),
                                              ("routeStops", ROUTE_STOPS, f"routeId={info['routeId']}")):
                        a = self.api.call(path, query)
                        if a.ok:
                            self.append(kind, info["routeId"], a.body)
                        else:
                            self.log(f"[주의] {kind} 조회 실패: {a.message}")
            aid = f"{info['board']['bstopId']}:{info['routeId']}"
            targets.setdefault(("arrival", aid), (ARRIVAL, f"bstopId={info['board']['bstopId']}&routeId={info['routeId']}"))
        if cache:
            file.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
        return targets, failed

    def check(self, targets, failed=0):
        for (kind, id_), (path, query) in targets.items():
            a = self.api.call(path, query)
            if not a.ok:
                failed += 1
                self.log(f"[실패] {kind} {id_}: {a.message}")
                continue
            self.log(f"[정상] {kind} {id_} (code {a.code}, {len(a.items)}건)")
            for b in a.items:
                if kind == "location":
                    self.log(f"   {b.get('BUS_NUM_PLATE')}: {b.get('LATEST_STOPSEQ')}번째 {b.get('LATEST_STOP_NAME', '')}, "
                             f"방향 {b.get('DIRCD')}, 빈자리 {b.get('REMAIND_SEAT')}")
                else:
                    self.log(f"   {b.get('BUS_NUM_PLATE')}: {b.get('REST_STOP_COUNT')}정거장 전, "
                             f"{b.get('ARRIVALESTIMATETIME')}초, 빈자리 {b.get('REMAIND_SEAT')}")
        self.log(f"확인 끝: {failed} 개 실패" if failed else "확인 끝: 모두 정상")
        return failed == 0


def main(argv=None):
    p = argparse.ArgumentParser(description="인천 버스 위치와 도착 정보를 수집한다")
    p.add_argument("--check", action="store_true", help="노선을 찾아보고 연결만 확인한다")
    p.add_argument("--route", default="", help="incheon.json의 routes[].id. 비우면 시각으로 고른다")
    p.add_argument("--config", default=ROOT / "incheon.json", type=Path)
    p.add_argument("--env", default=ROOT / ".env", type=Path)
    p.add_argument("--data-dir", default=ROOT / "data" / "incheon", type=Path)
    p.add_argument("--base-url", default=BASE_URL)
    p.add_argument("--interval", default=0, type=float, help="수집 간격(초). 비우면 incheon.json 값")
    p.add_argument("--max-ticks", default=0, type=int, help="시험용: 이만큼만 돌고 끝낸다")
    a = p.parse_args(argv)
    if sys.stdout and not sys.stdout.isatty() and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    config = read_json(a.config)
    c = IncheonCollector(Api(read_api_key(a.env), a.base_url), a.data_dir)
    selected = choose_commutes(config["routes"], now(), a.route, a.check)
    if not selected:
        c.log("지금은 수집 시간이 아님")
        return 0
    # 노선 찾기와 노선 정보 저장보다 먼저 잡아, 이미 수집 중이면 API를 더 부르지 않고 물러난다
    held = None if a.check else lock.acquire(a.data_dir)
    if not a.check and held is None:
        c.log("이미 수집 중이라 끝냄")
        return 0
    targets, failed = c.prepare(selected, a.check)
    if not targets:
        return 1
    if a.check:
        return 0 if c.check(targets, failed) else 1
    end = max(x["endTime"] for x in selected)
    c.log(f"{'+'.join(x['name'] for x in selected)} 수집 시작 (종료 예정 {end}, 호출 {len(targets)}개/회)")
    saved = c.run(targets, at(now(), end), a.interval or config["intervalSeconds"], a.max_ticks)
    return 0 if saved else 1


if __name__ == "__main__":
    sys.exit(main())
