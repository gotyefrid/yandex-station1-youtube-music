# Разработка

## Структура репозитория

```
install.sh          установка, обновление, --remove (запускается на станции)
src/ytmd.py         демон: Resolver (yt-dlp), Track/AudioCache, Player, Voice, serve/ctl
src/ytmusic.py      InnerTube: auto / song / album / playlist / radio
src/ytm.sh          консоль: start | stopd | update | play | pause | resume | next | prev | stop | seek | status | queue
sink/AudioSink.java вывод PCM в Android AudioTrack
sink/build.sh       сборка AudioSink.jar
sink/AudioSink.jar  готовая сборка (dex), чтобы ставить без Android SDK
tools/ipcdump.py    пассивный дамп голосового канала Алисы (для исследования протокола)
docs/               документация и журнал разработки
```

## Сборка AudioSink.jar

Нужны JDK (проверено с 21) и Android SDK (`platforms/android-*/android.jar`, `build-tools/*/d8`).
```sh
ANDROID_SDK_ROOT=/path/to/Sdk sh sink/build.sh
```
Скрипт выполняет `javac --release 8` с `android.jar`, потом `d8 --min-api 23` и упаковывает
`classes.dex` в `AudioSink.jar`. Скрытые API (`ActivityThread`) вызываются через рефлексию,
поэтому для сборки хватает обычного `android.jar`.

## Быстрая правка на живой станции

Залейте файл и перезапустите демон (с ПК, `IP` — адрес станции):
```sh
ssh root@$IP 'cat > /data/opt/ytm/ytmd.py.new' < src/ytmd.py
ssh root@$IP 'cd /data/opt/ytm && [ -s ytmd.py.new ] && cp ytmd.py ytmd.py.bak && mv ytmd.py.new ytmd.py && sh ytm.sh stopd && sh ytm.sh start'
```
- Проверка `[ -s … ]` нужна: при перенаправлении stdin (`</dev/null`) файл на станции может
  оказаться пустым.
- Процессы, которые должны жить после выхода из SSH, запускайте через `/sbin/busybox setsid …`.
  Фоновые `&&`-цепочки погибают вместе с сессией.

Можно залить весь репозиторий и выполнить `sh install.sh`: установщик возьмёт файлы из папки.

## Отладка

```sh
tail -f /data/opt/ytm/ytm.log                       # голос: …, играет: …, перемотка …
/opt/bin/python3 /data/opt/ytm/ytmd.py ctl status   # то же, что ytm.sh status
/opt/bin/python3 tools/ipcdump.py 60 > ipc.log      # дамп канала Алисы за 60 с (только чтение)
dumpsys media.audio_flinger | grep -A20 'Tracks'    # активные звуковые потоки (будильник = тип 4)
```

На консоли Android `dumpsys` и `app_process` требуют `ANDROID_DATA=/data ANDROID_ROOT=/system`.
Предупреждения `__bionic_open_tzdata_path: ANDROID_DATA not set!` в выводе SSH безвредны.

## Добавить команду

Голосовые правила живут в `Voice.handle()` (`src/ytmd.py`), порядок проверок описан в
[how-it-works.md](how-it-works.md#какие-команды-наши). Главное правило: если фраза не явно
наша, её не трогаем, и Алиса отвечает как обычно. Отменять ответ Алисы (`cancel_alice`) нужно
только тогда, когда команду выполняем мы.
