#!/usr/bin/env bash
# 공개 저장소용: 노선 설정은 비공개 저장소(cfg/)에서 읽고, 기록과 자세한 로그는 비공개 저장소의
# gha-data 브랜치(store/)에만 남긴다. 이 스크립트의 화면 출력에는 노선·정류장 정보를 찍지 않는다.
set -u

case "$EVENT" in
  schedule)
    case "$SCHEDULE" in
      '37 20 * * 0-4') mode=morning ;;
      '37 6 * * 1-5') mode=evening ;;
      *) mode=incheon ;;
    esac ;;
  workflow_dispatch) mode=${MODE_INPUT:-check} ;;
  push) mode=${REF_NAME#run-} ;;
  *) mode=check ;;
esac
today=$(date +%F)
echo "mode=$mode date=$today"

if [ "$mode" != check ] && [ "$EVENT" = schedule ]; then   # 직접 실행은 기간과 상관없이 돈다
  from=$GBUS_FROM; [ "$mode" = incheon ] && from=$INCHEON_FROM
  if [[ "$today" < "$from" || "$today" > "$RUN_UNTIL" ]]; then echo "기간 밖이라 끝냄"; exit 0; fi
fi

cp cfg/config.json cfg/incheon.json cfg/calendar.json cfg/timetable.json . || { echo "설정 파일을 못 읽음"; exit 1; }
if [ "$mode" != check ] && python -c "import json,sys; sys.exit(0 if any(h['date']=='$today' for h in json.load(open('calendar.json',encoding='utf-8-sig'))['holidays']) else 1)"; then
  echo "공휴일이라 끝냄"; exit 0
fi
[ -n "${GBUS_API_KEY:-}" ] || { echo "Secret GBUS_API_KEY가 없음"; exit 1; }
printf 'GBUS_API_KEY=%s\n' "$GBUS_API_KEY" > .env

mkdir -p store/data/incheon
out="store/data/actions-$(date +%Y%m%d-%H%M)-$mode.log"   # 파이썬 출력은 여기에만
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

if [ "$mode" = check ]; then
  python -m gbus.collect --check --data-dir store/data >>"$out" 2>&1; a=$?
  python retry_incheon.py --check --data-dir store/data/incheon >>"$out" 2>&1; b=$?
  echo "경기: $([ $a = 0 ] && echo 정상 || echo 실패), 인천: $([ $b = 0 ] && echo 정상 || echo 실패)"
  save "연결 확인 $(date '+%F %T')"
  [ $a = 0 ] && [ $b = 0 ]; exit $?
fi

case "$mode" in
  morning|evening)
    start=$(python -c "import json; print(next(c['startTime'] for c in json.load(open('config.json',encoding='utf-8-sig'))['commutes'] if c['id']=='$mode'))")
    cmd=(python -m gbus.collect --commute "$mode" --data-dir store/data) ;;
  incheon)
    read -r rid start < <(python -c "import json; r=json.load(open('incheon.json',encoding='utf-8-sig'))['routes'][0]; print(r['id'], r['startTime'])")
    cmd=(python retry_incheon.py --route "$rid" --data-dir store/data/incheon) ;;
  *) echo "모르는 모드: $mode"; exit 1 ;;
esac

# 예약 실행은 늦을 수 있어 일찍 깨우고, 시작 1분 전까지 기다린다
wait_s=$(( $(date -d "today $start" +%s) - 60 - $(date +%s) ))
if [ "$wait_s" -gt 0 ]; then echo "${wait_s}초 기다림"; sleep "$wait_s"; fi

"${cmd[@]}" >>"$out" 2>&1 &
pid=$!
echo "수집 시작"
while kill -0 "$pid" 2>/dev/null; do
  for _ in $(seq 90); do kill -0 "$pid" 2>/dev/null || break; sleep 10; done
  save "$mode 중간 저장 $(date '+%F %T')"
done
wait "$pid"; rc=$?
echo "수집 끝 (rc=$rc)"
save "$mode 수집 끝 $(date '+%F %T')"
exit $rc
