#!/usr/bin/env bash
# 공개 저장소용: 노선 설정은 비공개 저장소(cfg/)에서 읽고, 기록과 자세한 로그는 비공개 저장소의
# gha-data 브랜치(store/)에만 남긴다. 이 스크립트의 화면 출력에는 노선·정류장 정보를 찍지 않는다.
set -u

case "$EVENT" in
  schedule) mode=auto ;;
  workflow_dispatch) mode=${MODE_INPUT:-auto} ;;
  push) mode=${REF_NAME#run-} ;;
  *) mode=check ;;
esac
echo "mode=$mode now=$(date '+%F %T')"

cp cfg/config.json cfg/incheon.json cfg/calendar.json cfg/timetable.json . || { echo "설정 파일을 못 읽음"; exit 1; }
[ -n "${GBUS_API_KEY:-}" ] || { echo "Secret GBUS_API_KEY가 없음"; exit 1; }
printf 'GBUS_API_KEY=%s\n' "$GBUS_API_KEY" > .env

mkdir -p store/data/incheon
git -C store config user.name 'gbus-collector'
git -C store config user.email 'gbus-collector@users.noreply.github.com'

save() {
  git -C store add -A
  git -C store commit -qm "$1" >/dev/null || return 0
  for i in 1 2 3; do
    git -C store pull -q --rebase >/dev/null 2>&1 && git -C store push -q >/dev/null 2>&1 && return 0
    sleep 5
  done
  echo "[주의] 기록 올리기 실패"
}

# 사슬의 다음 실행을 띄운다. 실패하면 몇 번 다시 시도한다(감시용 cron이 마지막 안전망).
chain() {
  for i in 1 2 3 4 5; do
    gh workflow run collect.yml --repo "$GITHUB_REPOSITORY" --ref main -f mode=auto >/dev/null 2>&1 && { echo "다음 실행 예약함"; return 0; }
    sleep 20
  done
  echo "[주의] 다음 실행 예약 실패"
}

if [ "$mode" = dispatchtest ]; then   # 다음 실행 띄우기가 되는지만 본다(연결 확인을 띄움)
  gh workflow run collect.yml --repo "$GITHUB_REPOSITORY" --ref main -f mode=check && echo "띄우기 성공"; exit $?
fi

if [ "$mode" = check ]; then
  out="store/data/actions-$(date +%Y%m%d-%H%M)-check.log"
  python -m gbus.collect --check --data-dir store/data >>"$out" 2>&1; a=$?
  python retry_incheon.py --check --data-dir store/data/incheon >>"$out" 2>&1; b=$?
  echo "경기: $([ $a = 0 ] && echo 정상 || echo 실패), 인천: $([ $b = 0 ] && echo 정상 || echo 실패)"
  save "연결 확인 $(date '+%F %T')"
  [ $a = 0 ] && [ $b = 0 ]; exit $?
fi

if [ "$mode" = auto ]; then
  read -r mode wait_s < <(python next_window.py)
  echo "다음 구간: $mode, ${wait_s}초 뒤"
  [ "$mode" = none ] && { echo "수집 기간이 끝나 사슬을 멈춤"; exit 0; }
  # 한 실행은 6시간을 넘길 수 없어, 2시간 넘게 남았으면 기다리다가 다음 실행에 넘긴다
  if [ "$wait_s" -gt 7200 ]; then
    hop=$(( wait_s - 1800 )); [ "$hop" -gt 18000 ] && hop=18000
    echo "${hop}초 기다린 뒤 다음 실행에 넘김"; sleep "$hop"; chain; exit 0
  fi
  [ "$wait_s" -gt 0 ] && { echo "${wait_s}초 기다림"; sleep "$wait_s"; }
  chained=1
fi

case "$mode" in
  morning|evening) cmd=(python -m gbus.collect --commute "$mode" --data-dir store/data) ;;
  incheon)
    rid=$(python -c "import json; print(json.load(open('incheon.json',encoding='utf-8-sig'))['routes'][0]['id'])")
    cmd=(python retry_incheon.py --route "$rid" --data-dir store/data/incheon) ;;
  *) echo "모르는 모드: $mode"; exit 1 ;;
esac

# 실행 서버에 따라 공공데이터포털이 아예 응답하지 않는 때가 있다(2026-12-21 낮에 한 번 봄).
# 사슬로 돈 실행이면, 막혔을 때 새 실행(새 서버)으로 넘긴다.
relaunch() { echo "[주의] $1, 새 실행으로 넘김"; save "$mode 서버 교체 $(date '+%F %T')"; chain; exit 0; }
if [ "${chained:-0}" = 1 ]; then
  ok=0
  for i in 1 2 3; do curl -s -m 10 -o /dev/null https://apis.data.go.kr/ && { ok=1; break; }; sleep 10; done
  [ "$ok" = 1 ] || relaunch "API 서버에 연결 안 됨"
fi

raw=store/data/raw; [ "$mode" = incheon ] && raw=store/data/incheon/raw
mkdir -p "$raw"
out="store/data/actions-$(date +%Y%m%d-%H%M)-$mode.log"   # 파이썬 출력은 여기에만
"${cmd[@]}" >>"$out" 2>&1 &
pid=$!
started=$(date +%s)
echo "수집 시작"
while kill -0 "$pid" 2>/dev/null; do
  for _ in $(seq 90); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 10
    # 시작 6분 뒤부터, 6분 넘게 저장이 없으면 막힌 것으로 본다
    if [ "${chained:-0}" = 1 ] && [ $(( $(date +%s) - started )) -gt 360 ]; then
      last=$(stat -c %Y "$raw"/*.jsonl 2>/dev/null | sort -n | tail -1)
      if [ $(( $(date +%s) - ${last:-0} )) -gt 360 ]; then kill "$pid"; wait "$pid"; relaunch "6분 넘게 저장 없음"; fi
    fi
  done
  save "$mode 중간 저장 $(date '+%F %T')"
done
wait "$pid"; rc=$?
echo "수집 끝 (rc=$rc)"
save "$mode 수집 끝 $(date '+%F %T')"
[ "${chained:-0}" = 1 ] && chain
exit $rc
