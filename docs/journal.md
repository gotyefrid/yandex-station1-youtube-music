# Журнал разработки: порт YouTube Music на Станцию 1 (tulip, Android 6)

Цель: «Алиса, включи X» → музыка из YouTube Music на Станции 1, без Яндекс Музыки.
Основа: рецепт YSE для Станции 2 (`ref/station2-ytm`) + голосовой мост SoundCloud для Станции 1
(`ref/soundcloud-src`). Источник: Marker284/yandex-station-extended, коммит в `ref/SOURCE_COMMIT.txt`.

## Требования

- Обычная Алиса остаётся как есть: всё, что не про YouTube, обрабатывает она.
- Включение только явной командой с «ютуб», как в мосте SoundCloud:
  «Алиса, включи в ютубе Майкл Джексон Liberian Girl», «Алиса, поставь … в ютубе».
- Остановка песни, включённой через YouTube: «Алиса, стоп / пауза / хватит» (и продолжи/дальше).

## Что проверено (31.10.2026)

| Что | Результат |
|---|---|
| Локальный IPC Алисы `127.0.0.1:9875` | слушает на Станции 1 (как на Станции 2) |
| Протокол голоса | тот же: кадр = 4 байта длины LE + protobuf, поле 253=3 → статус/текст в 252 (`ytmd.py` Voice и `NativeVoice.java` разбирают одинаково) |
| Отмена ответа Алисы | у моста SoundCloud есть: тип 210, `AliceCapability`, метод 6 = CANCEL_DIALOG_AND_CLEAR_QUEUE (`NativeVoice.cancelNative`) — лучше, чем «перебивание» на Станции 2 |
| Entware | установлен; в репозитории есть `python3-light` 3.13, `ffmpeg` 6.1, `quickjs` |
| Звук | Android AudioFlinger; `aplay` нет, только `tinyplay`; прямой доступ к `/dev/snd` конфликтует с Android |
| Прямой ALSA-выход | работает: рецепт AirPlay для Станции 1 играет через Entware ALSA в `plughw:1,0` (карта `tas5751`, пересчёт 44,1→48 кГц). Минус: без смешивания, устройство может быть занято Алисой и наоборот |
| YouTube из сети станции | доступен (блокировки обходит роутер) |
| Сборка на ПК | JDK 21, Android SDK (build-tools, platforms) есть — можно собрать Java-кусок через d8 |

## Архитектура порта

```
голос (IPC 9875) ──> ytmd.py (Python, Entware) ──> ytmusic.py (InnerTube поиск/очередь)
                         │                         yt-dlp (ссылка на m4a, формат 140)
                         ├─ cancel Алисы (тип 210, метод 6)
                         └─> ffmpeg (AAC → PCM s16le 44.1k stereo) ──> AudioSink (app_process, Java AudioTrack)
```

Что меняем относительно Станции 2:
1. **Звук**: `ytm-dec` + `ytm-sink.sh`/`aplay` → `ffmpeg` из Entware + маленький Java-класс
   `AudioSink` (читает PCM из stdin, пишет в `AudioTrack` STREAM_MUSIC), запуск через
   `app_process` как `NativeVoice`. Звук идёт штатно через Android, громкость Алисы работает.
2. **Перебивание Алисы**: вместо `audio-owner.sh` — `cancelNative()` сразу после распознанной команды.
3. **Приглушение (duck)**: вместо `amixer 'AP2 Duck'` — уменьшать громкость AudioTrack
   (команда в sink через управляющий канал/сигнал) — позже, не в MVP.
4. **Запуск**: блок в `/data/dropbear/start.sh` (как делал установщик SoundCloud), `setsid`.
5. Пути: всё в `/data/opt/ytm` (Python-код, yt-dlp zipapp, AudioSink.jar), логи в `/data/opt/ytm/log`.

### Два варианта звука

- **A. ALSA напрямую** (`aplay -D plughw:1,0` из Entware `alsa-utils`) — почти код Станции 2 без
  изменений, быстрый MVP. Минус: нет смешивания с Android — пока играет YouTube, звуки/ответы
  Алисы могут не пройти (устройство занято), и наоборот.
- **B. Java `AudioTrack` через `app_process`** — звук идёт через AudioFlinger, смешивается с Алисой,
  работает её громкость. Нужна сборка маленького jar на ПК.

План: MVP на A, затем перейти на B, если A мешает Алисе.

## Журнал

- 31.10: установлены `alsa-utils` 1.2.11, `ffmpeg` 6.1.4 (~26 МБ). Тест `ffmpeg sine → aplay -D plughw:1,0`
  слышен (громкость 0.4; 0.15 — почти не слышно). Усилитель: card1 `snddaudio1`/tas5751, микшер
  `Subwoofer/Tweeters Master Playback Volume` 696/704 из 1023 (их держит Android). Шаг 1 пройден.
- 31.10: Python 3.13.9 (Entware, python3-light + модули как у Станции 2), Entware теперь 69 МБ.
  yt-dlp 2026.10.26 в `/data/opt/ytm/lib`. Порт `src/ytmd.py` (ffmpeg + aplay plughw:1,0),
  `src/ytm.sh` (start/stopd/play/stop/update). Поиск 2,8 с; `ytm.sh play track майкл джексон
  liberian girl` — играет (пользователь слышит), до звука ~9 с с холодного старта демона
  (3,4 с импорт yt-dlp). `ytm.sh stop` — остановилась, устройство `closed`. Шаг 2 пройден.
- 31.10: прямой ALSA блокирует звук Алисы (AudioFlinger `write blocked 23077 ms`, ответ звучит после
  остановки) → вывод переделан на `sink/AudioSink.java` (AudioTrack STREAM_MUSIC через app_process,
  фокус звука, приглушение по файлу-флагу `duck`). Алиса слышна поверх музыки.
- 31.10: состояния Алисы в IPC 9875 (поле 253=3, 252.1): 1 слушает, 3 распознала, 2 говорит, 0 свободна.
  Будильник в IPC не виден, но виден в `dumpsys media.audio_flinger` (активный трек Type 4) и
  сам глушит музыку. Голос (`voice=youtube`) проверен пользователем: включение «в ютубе»,
  приглушение, стоп, «продолжи в ютубе», дальше/назад, перемотка (кэш 5 треков в памяти,
  перемотка ~1 с), «что сейчас играет» (START_VOCALIZE 18, как в contrib/alice-say.py). Всё работает.

### Правила команд (итог)

| Фраза | Поведение |
|---|---|
| «включи/поставь … в ютубе» | YouTube, ответ Алисы отменяется |
| «стоп/пауза/хватит» | пауза YouTube, если он играет; иначе Алисе (будильник — всегда Алисе) |
| «продолжи в/на ютубе» | продолжить YouTube; просто «продолжи» — Алисе |
| «дальше/назад» | YouTube, если играет или сказано «в ютубе» (Алиса отменяется) |
| «перемотай …», «включи сначала» | YouTube, если играет; иначе Алисе |
| «что сейчас играет» и т.п. | если играет YouTube — Алиса произносит «Сейчас играет: исполнитель, «песня»» |
| «включи X» без ютуба | Алисе; играющий YouTube останавливается |

## Этапы

1. **Проба звука (MVP-1)**: собрать `AudioSink.jar`; на станции `ffmpeg -i test.m4a -f s16le - | app_process … AudioSink`.
   Изменения на станции: `opkg install ffmpeg`, файл jar в `/data/opt/ytm`.
2. **Проба YouTube (MVP-2)**: `opkg install python3-light`, yt-dlp zipapp; `ytm.sh play <запрос>` с консоли.
3. **Голос (MVP-3)**: Voice из `ytmd.py` + `cancelNative`; ручной запуск демона, тест фразой.
4. **Автозапуск и откат**: блок в `start.sh`, скрипт `install.sh`/`--remove`.

## Откат (общий)

`rm -rf /data/opt/ytm`, `opkg remove --autoremove ffmpeg python3-light`, удалить блок из `start.sh`.
