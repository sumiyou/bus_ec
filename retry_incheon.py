"""인천 API는 해외(GitHub) 서버에서 가끔 응답 없이 연결을 끊는다. gbus는 그대로 두고 여기서 한 번 더 시도만 덧붙인다."""
import sys
import time

from gbus import incheon

_call = incheon.Api.call


def call(self, path, query):
    r = _call(self, path, query)
    for _ in range(2):
        if r.ok or "Remote end closed" not in r.message and "timed out" not in r.message and "reset" not in r.message:
            break
        time.sleep(2)
        r = _call(self, path, query)
    return r


incheon.Api.call = call

if __name__ == "__main__":
    sys.exit(incheon.main())
