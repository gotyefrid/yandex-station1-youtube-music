#!/system/bin/sh
# YouTube Music на Станции 1 — консоль (порт ytm.sh из YSE для Станции 2):
#   ytm.sh start | stopd                — запустить / остановить демон
#   ytm.sh play [auto|track|album|playlist] <запрос>
#   ytm.sh pause | resume | next | prev | stop | status | queue
#   ytm.sh update — свежий yt-dlp с GitHub (YouTube часто ломает старые версии)
Y=/data/opt/ytm
PY=/opt/bin/python3
BB=/sbin/busybox
PIDF=$Y/ytmd.pid
export PATH=/opt/bin:/opt/sbin:/system/bin:/sbin:/bin HOME=$Y

running() {
  pid=$(cat "$PIDF" 2>/dev/null)
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  [ -r "/proc/$pid/cmdline" ] || return 1
  "$BB" tr '\000' ' ' < "/proc/$pid/cmdline" | "$BB" grep -q "$Y/ytmd.py" || return 1
}

start() {
  running && { echo "ytmd уже запущен ($(cat "$PIDF"))"; return 0; }
  [ -d "$Y/lib/yt_dlp" ] || { echo "нет yt-dlp — выполните: $0 update" >&2; return 1; }
  "$BB" setsid "$PY" "$Y/ytmd.py" </dev/null >>"$Y/ytmd-err.log" 2>&1 &
  echo $! > "$PIDF"
  # Из автозапуска демон наследует -1000 («не убивать»): при нехватке памяти Android душил бы
  # Алису (0). 200 — убить нас раньше неё. ffmpeg и AudioSink наследуют от демона.
  echo 200 > "/proc/$!/oom_score_adj" 2>/dev/null
  i=0; while [ ! -S "$Y/ytm.sock" ] && [ "$i" -lt 30 ]; do sleep 1; i=$((i+1)); done
  [ -S "$Y/ytm.sock" ] && echo "ytmd запущен ($(cat "$PIDF"))" || { echo "ytmd не поднялся, см. $Y/ytmd-err.log" >&2; return 1; }
}

stopd() {
  if running; then
    "$PY" "$Y/ytmd.py" ctl stop >/dev/null 2>&1
    kill "$(cat "$PIDF")" 2>/dev/null
  fi
  rm -f "$PIDF" "$Y/ytm.sock"
  echo "ytmd остановлен"
}

update() {
  tmp=$Y/yt-dlp.zip
  /opt/bin/curl -fsSL -o "$tmp" https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp ||
    { rm -f "$tmp"; echo "yt-dlp не скачался" >&2; return 1; }
  # zip-приложение распаковываем и компилируем заранее: из архива импорт дольше
  rm -rf "$Y/lib.new"
  "$PY" -c "import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$tmp" "$Y/lib.new" &&
    "$PY" -m compileall -q "$Y/lib.new/yt_dlp" >/dev/null || { rm -rf "$tmp" "$Y/lib.new"; return 1; }
  rm -rf "$tmp" "$Y/lib.old"
  [ -d "$Y/lib" ] && mv "$Y/lib" "$Y/lib.old"
  mv "$Y/lib.new" "$Y/lib" && rm -rf "$Y/lib.old"
  echo "yt-dlp $("$PY" "$Y/lib" --version)"
  # демон держит yt-dlp в памяти — перезапуск подхватит новую версию
  if running; then stopd; start; fi
}

case "${1:-}" in
  start) start ;;
  stopd) stopd ;;
  update) update ;;
  play)
    shift
    case "${1:-}" in auto|track|album|playlist) mode=$1; shift ;; *) mode=auto ;; esac
    [ -n "$*" ] || { echo "usage: $0 play [auto|track|album|playlist] <запрос>" >&2; exit 1; }
    running || start || exit 1
    exec "$PY" "$Y/ytmd.py" ctl play "$mode" "$*" ;;
  pause|resume|next|prev|stop|status|queue) exec "$PY" "$Y/ytmd.py" ctl "$1" ;;
  seek) exec "$PY" "$Y/ytmd.py" ctl seek "$2" ;;
  *) echo "usage: $0 start | stopd | play [auto|track|album|playlist] <запрос> | pause | resume | next | prev | stop | status | queue | update" >&2
     exit 1 ;;
esac
