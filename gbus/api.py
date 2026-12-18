"""경기버스 API 호출과 인증키."""
import json
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

BASE_URL = "https://apis.data.go.kr/6410000"
LOCATION = "buslocationservice/v2/getBusLocationListv2"
ARRIVAL = "busarrivalservice/v2/getBusArrivalListv2"
STATIONS = "busrouteservice/v2/getBusRouteStationListv2"


def read_api_key(path):
    path = Path(path)
    if not path.exists():
        raise SystemExit(f".env 파일이 없습니다: {path}")
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        m = re.match(r"\s*GBUS_API_KEY\s*=\s*(.+?)\s*$", line)
        if m and (key := m[1].strip("\"'")):
            # Encoding 키는 그대로, Decoding 키는 URL 인코딩해서 사용
            return key if re.search(r"%[0-9A-Fa-f]{2}", key) else quote(key, safe="")
    raise SystemExit(".env의 GBUS_API_KEY가 비어 있습니다. 인증키를 넣어주세요.")


@dataclass
class Reply:
    ok: bool = False
    code: str | None = None
    message: str = ""
    body: str = ""  # 원문
    data: dict | None = None  # msgBody


class Api:
    def __init__(self, key, base_url=BASE_URL, timeout=15):
        self._key, self.base_url, self.timeout = key, base_url, timeout

    def call(self, path, query):
        """실패해도 예외를 던지지 않는다. 오류 메시지에서 인증키는 가린다."""
        r = Reply()
        try:
            url = f"{self.base_url}/{path}?{query}&format=json&serviceKey={self._key}"
            with urllib.request.urlopen(url, timeout=self.timeout) as resp:
                r.body = resp.read().decode("utf-8", "replace")
            try:
                response = json.loads(r.body)["response"]
                r.code = str(response["msgHeader"]["resultCode"])
            except (ValueError, KeyError, TypeError):
                # 키 오류나 한도 초과는 JSON을 요청해도 XML 등으로 올 수 있음
                r.message = "API가 예상과 다른 응답을 보냄: " + r.body[:300]
            else:
                r.message = str(response["msgHeader"].get("resultMessage", ""))
                r.ok = r.code in ("0", "4")  # 0 = 정상, 4 = 결과 없음(운행 중인 버스 없음)
                r.data = response.get("msgBody") or None
        except Exception as e:  # 한 번의 실패로 수집이 멈추면 안 된다
            r.message = str(e) or type(e).__name__
        for secret in (self._key, unquote(self._key)):
            r.message = r.message.replace(secret, "***")
        return r
