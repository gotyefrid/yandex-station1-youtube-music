#!/system/bin/sh
# YouTube Music для Яндекс Станции 1 (tulip, Android 6) — установка и удаление.
# Запускать на станции от root (SSH или терминал AliceBridge). Нужен Entware (/opt/bin/opkg).
#
#   sh install.sh            установить или обновить (повторный запуск безопасен)
#   sh install.sh --remove   удалить плеер и автозапуск (пакеты Entware остаются)
#
# Одной строкой, без клонирования репозитория:
#   /system/bin/curl -fsSL --cacert /system/vendor/quasar/ca-certificates.crt https://raw.githubusercontent.com/gotyefrid/yandex-station1-youtube-music/main/install.sh -o /data/local/tmp/ytm-install.sh && sh /data/local/tmp/ytm-install.sh
set -e
REPO=${YTM_REPO:-gotyefrid/yandex-station1-youtube-music}
REF=${YTM_REF:-main}
RAW=https://raw.githubusercontent.com/$REPO/$REF
Y=/data/opt/ytm
START=/data/dropbear/start.sh
BB=/sbin/busybox
MARK_BEGIN='# station1-ytm begin'
MARK_END='# station1-ytm end'
FILES='src/ytmd.py src/ytmusic.py src/ytm.sh src/google-ca.pem sink/AudioSink.jar'
# Python и модули — как у рецепта для Станции 2 (зависимости yt-dlp); ffmpeg — декодер AAC
PKGS='python3-light python3-asyncio python3-codecs python3-ctypes python3-email python3-logging
  python3-openssl python3-sqlite3 python3-urllib python3-uuid python3-xml ca-certificates curl ffmpeg'
export ANDROID_DATA=/data ANDROID_ROOT=/system
# alicebridge-tools — там busybox wget, без него opkg не качает пакеты
export PATH=/opt/bin:/opt/sbin:/system/bin:/sbin:/bin:/data/local/tmp/alicebridge-tools

say() { echo "==> $*"; }
die() { echo "ОШИБКА: $*" >&2; exit 1; }

# ---------- проверки ----------
[ "$(id -u)" = 0 ] || die 'нужен root'
[ "$(getprop ro.board.platform)" = tulip ] && [ "$(getprop ro.build.version.sdk)" = 23 ] ||
  die 'поддерживается только Яндекс Станция 1 (tulip, Android 6)'
[ -x "$BB" ] || die "нет $BB (ставится вместе с AliceBridge)"

running_pid() {
  pid=$(cat "$Y/ytmd.pid" 2>/dev/null) || return 1
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  [ -r "/proc/$pid/cmdline" ] && "$BB" tr '\000' ' ' < "/proc/$pid/cmdline" | "$BB" grep -q "$Y/ytmd.py"
}

remove_autostart() {
  [ -f "$START" ] && "$BB" grep -qF "$MARK_BEGIN" "$START" || return 0
  "$BB" sed "/^$MARK_BEGIN\$/,/^$MARK_END\$/d" "$START" > "$START.ytm-tmp"
  cat "$START.ytm-tmp" > "$START"     # cat, а не mv: сохраняем права и владельца файла
  rm -f "$START.ytm-tmp"
}

# ---------- удаление ----------
if [ "${1:-}" = --remove ]; then
  say 'останавливаю плеер'
  [ -f "$Y/ytm.sh" ] && sh "$Y/ytm.sh" stopd >/dev/null 2>&1 || true
  running_pid && kill "$pid" 2>/dev/null || true
  say 'убираю автозапуск'
  remove_autostart
  rm -rf "$Y"
  echo
  echo 'Готово: YouTube Music удалён.'
  echo 'Пакеты Entware оставлены. Убрать, если больше не нужны:'
  echo '  opkg remove --autoremove ffmpeg python3-light'
  exit 0
fi
[ -z "${1:-}" ] || die "неизвестный параметр: $1 (есть только --remove)"
[ -x /opt/bin/opkg ] || die 'нет Entware (/opt/bin/opkg) — сначала установите Entware (YSE/AliceBridge)'

# ---------- DNS для программ Entware ----------
# Android резолвит имена сам, а Python/curl из Entware читают /etc/resolv.conf, которого на станции нет.
if ! [ -s /etc/resolv.conf ]; then
  say 'создаю /etc/resolv.conf (без него у Entware не работает DNS)'
  mount -o remount,rw /system
  printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' > /system/etc/resolv.conf
  chmod 644 /system/etc/resolv.conf
  mount -o remount,ro /system || true
fi

# ---------- пакеты ----------
say 'пакеты Entware (Python, ffmpeg) — может занять пару минут'
opkg update >/data/local/tmp/ytm-opkg.log 2>&1 || die 'opkg update не прошёл, см. /data/local/tmp/ytm-opkg.log'
# shellcheck disable=SC2086
opkg install $PKGS >>/data/local/tmp/ytm-opkg.log 2>&1 || die 'пакеты не поставились, см. /data/local/tmp/ytm-opkg.log'
/opt/bin/python3 -c 'import ssl, urllib.request, http.client, ctypes, sqlite3' ||
  die 'Python установлен не полностью, см. /data/local/tmp/ytm-opkg.log'
[ -x /opt/bin/ffmpeg ] || die 'нет /opt/bin/ffmpeg'

# ---------- файлы ----------
STAGE=/data/local/tmp/ytm-stage.$$
rm -rf "$STAGE"; mkdir -p "$STAGE/src" "$STAGE/sink"
trap 'rm -rf "$STAGE"' EXIT
HERE=$(cd "$(dirname "$0")" 2>/dev/null && pwd || echo /nonexistent)
if [ -f "$HERE/src/ytmd.py" ] && [ -f "$HERE/sink/AudioSink.jar" ]; then
  say "файлы из $HERE"
  for f in $FILES; do cp "$HERE/$f" "$STAGE/$f"; done
else
  say "файлы с GitHub ($REPO, $REF)"
  for f in $FILES; do
    /opt/bin/curl -fsSL --retry 2 --connect-timeout 15 -o "$STAGE/$f" "$RAW/$f" || die "не скачался $f"
  done
fi
for f in $FILES; do [ -s "$STAGE/$f" ] || die "пустой файл $f"; done

say "ставлю в $Y"
mkdir -p "$Y"
chmod 700 "$Y"
if running_pid; then sh "$Y/ytm.sh" stopd >/dev/null 2>&1 || true; fi
for f in $FILES; do
  n=$(basename "$f")
  [ -f "$Y/$n" ] && cp "$Y/$n" "$Y/$n.bak"
  cp "$STAGE/$f" "$Y/$n.new" && mv "$Y/$n.new" "$Y/$n"
done
chmod 755 "$Y/ytm.sh"
chmod 644 "$Y/AudioSink.jar"
[ -f "$Y/ytm.conf" ] || printf '# off — только консоль; youtube — команды «… в ютубе»; all — любое «поставь …»\nvoice=youtube\n' > "$Y/ytm.conf"

say 'yt-dlp (свежий, с GitHub)'
sh "$Y/ytm.sh" update || die 'yt-dlp не скачался (нужен доступ к github.com)'

# ---------- автозапуск ----------
if [ -f "$START" ]; then
  if "$BB" grep -qF "$MARK_BEGIN" "$START"; then
    say 'автозапуск уже есть'
  else
    say "автозапуск: блок в $START"
    cp "$START" "$START.bak-ytm"
    {
      echo "$MARK_BEGIN"
      echo "$BB setsid /system/bin/sh -c 'while [ \"\$(getprop sys.boot_completed)\" != 1 ]; do sleep 2; done; sleep 20; sh $Y/ytm.sh start' </dev/null >>$Y/boot.log 2>&1 &"
      echo "$MARK_END"
    } > "$STAGE/block"
    # сразу после первой строки (#!) — до любых exit в скрипте
    "$BB" sed "1r $STAGE/block" "$START" > "$STAGE/start.sh"
    cat "$STAGE/start.sh" > "$START"
  fi
else
  echo "ВНИМАНИЕ: нет $START — автозапуск не настроен. После перезагрузки запускайте: sh $Y/ytm.sh start"
fi

say 'запуск'
sh "$Y/ytm.sh" start

cat <<EOF

Готово. Скажите: «Алиса, включи в ютубе Майкл Джексон Liberian Girl».
Консоль:  sh $Y/ytm.sh status | play <запрос> | stop | stopd
Журнал:   tail $Y/ytm.log
Удаление: sh install.sh --remove
EOF
