# YouTube Music на Яндекс Станции 1 (tulip, Android 6) — порт ytmd.py из YSE для Станции 2.
#   ytmd.py            — демон (запускает ytm.sh start)
#   ytmd.py ctl <cmd>  — команда демону: play <auto|track|album|playlist> <запрос>,
#                        pause, resume, next, prev, stop, seek <±сек|сек>, status, queue
# yt-dlp держим в памяти: импорт стоит ~3 с, ссылка на трек из живого процесса — 2–5 с.
# Звук: m4a по HTTP (кэш последних треков в памяти; длинные ffmpeg читает по ссылке сам) ->
# ffmpeg (AAC -> S16LE 44.1k) ->
# AudioSink (Java AudioTrack через app_process): звук идёт через микшер Android и
# смешивается с Алисой. Голос: локальный канал Алисы 127.0.0.1:9875 (класс Voice).
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import urllib.error
from collections import OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))   # /data/opt/ytm
SOCK = HERE + '/ytm.sock'
LOG = HERE + '/ytm.log'
CONF = HERE + '/ytm.conf'
# Станция 1: декодер — ffmpeg из Entware; вывод — AudioSink (AudioTrack через микшер Android,
# с фокусом звука: Алиса слышна поверх музыки, музыка тише/на паузе, пока Алиса говорит или
# звонит будильник). Прямой ALSA (aplay plughw:1,0) блокировал звук Алисы — см. PLAN.md.
DECODER = ['/opt/bin/ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', 'pipe:0',
           '-vn', '-f', 's16le', '-ac', '2', '-ar', '44100', 'pipe:1']
SINK = ['/system/bin/app_process', '/system/bin', 'AudioSink', '44100']
SINK_ENV = dict(os.environ, CLASSPATH=HERE + '/AudioSink.jar', ANDROID_DATA='/data', ANDROID_ROOT='/system')
SINK_LOST_FOCUS = 3   # код выхода AudioSink: фокус забрали насовсем (включили другую музыку)
BYTES_PER_SEC = 44100 * 4          # S16LE стерео
CHUNK = 2 << 20                    # кусок загрузки: без Range YouTube отдаёт медленно
CACHE_BYTES = 40 << 20             # последние треки в памяти (m4a песни ~4 МБ), всего не больше:
                                   # перемотка, «продолжи», «назад» — без повторной загрузки.
                                   # На станции ~1 ГБ на всё, без подкачки: лишнее душит Алису
STREAM_BYTES = 30 << 20            # трек больше (~30 мин, подборки на часы) в память не берём:
                                   # ffmpeg читает его по ссылке сам и перематывает через -ss
CA_FILE = HERE + '/google-ca.pem'  # корни Google для ffmpeg: его mbedtls не разбирает набор Entware
RECENT_SECONDS = 3600              # «пауза», «дальше» — нам, если играли в последний час
# Метка «очередь играет» (на Станции 2 её читал распорядитель звука; здесь — для диагностики).
MARK = HERE + '/playing'


def log(*a):
    with open(LOG, 'a') as f:
        f.write(time.strftime('%c') + ': ' + ' '.join(str(x) for x in a) + '\n')


def conf():
    c = {}
    try:
        with open(CONF) as f:
            for line in f:
                k, _, v = line.partition('=')
                if v and not k.strip().startswith('#'):
                    c[k.strip()] = v.strip()
    except OSError:
        pass
    return c


# ---------- ссылки на звук (yt-dlp) ----------

class Resolver:
    def __init__(self):
        sys.path.insert(0, os.path.join(HERE, 'lib'))
        import yt_dlp
        # visionos отдаёт m4a без JS-проверок: QuickJS на колонке решает их ~100 с на трек.
        # Переведённые субтитры, HLS и DASH не нужны, а их разбор стоит секунды.
        self.ydl = yt_dlp.YoutubeDL({
            'quiet': True, 'no_warnings': True, 'format': '140/bestaudio[ext=m4a]',
            'js_runtimes': {}, 'cachedir': os.path.join(HERE, 'cache'),
            'extractor_args': {'youtube': {'skip': ['translated_subs', 'hls', 'dash'],
                                           'player_skip': ['configs', 'js']}}})
        self.cache = {}
        self.lock = threading.Lock()

    def url(self, vid, fresh=False):
        with self.lock:
            hit = self.cache.get(vid)
            if hit and not fresh and hit[1] > time.time() + 600:
                return hit[0]
            info = self.ydl.extract_info('https://music.youtube.com/watch?v=' + vid, download=False)
            u = info['url']
            exp = urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get('expire', ['0'])[0]
            self.cache[vid] = (u, int(exp) or time.time() + 3600)
            return u


# ---------- кэш треков в памяти ----------

class Track:
    """m4a одного трека: качается кусками в фоне, читается сколько угодно раз."""
    def __init__(self, vid):
        self.vid = vid
        self.data = bytearray()
        self.done = False
        self.error = None
        self.stream = False    # длинный: в памяти не держим, ffmpeg читает по ссылке
        self.dropped = False   # вытеснен из кэша: загрузку бросаем
        self.cond = threading.Condition()


class AudioCache:
    def __init__(self, resolver):
        self.r = resolver
        self.items = OrderedDict()
        self.playing = None    # его не вытесняем: декодер читает из него
        self.lock = threading.Lock()

    def get(self, vid):
        with self.lock:
            t = self.items.get(vid)
            if t and t.error is None:
                self.items.move_to_end(vid)
                return t
            t = self.items[vid] = Track(vid)
            self.items.move_to_end(vid)
            self._trim()
        threading.Thread(target=self._download, args=(t,), daemon=True).start()
        return t

    def _trim(self):
        """Старые треки — вон, пока кэш больше CACHE_BYTES. Последний (новый или следующий)
        и играющий не трогаем."""
        total = sum(len(t.data) for t in self.items.values())
        for vid in list(self.items)[:-1]:
            if total <= CACHE_BYTES:
                break
            if vid != self.playing:
                t = self.items.pop(vid)
                t.dropped = True
                total -= len(t.data)

    def _download(self, t):
        try:
            url = self.r.url(t.vid)
        except Exception as e:  # noqa: BLE001
            return self._finish(t, 'нет ссылки: %s' % e)
        pos, refreshed = 0, False
        while True:
            req = urllib.request.Request(url, headers={'Range': 'bytes=%d-%d' % (pos, pos + CHUNK - 1),
                                                       'User-Agent': 'Mozilla/5.0'})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = r.read()
                    total = int((r.headers.get('Content-Range') or '/0').rsplit('/', 1)[1] or 0)
            except urllib.error.HTTPError as e:
                if e.code == 416:
                    break
                if e.code == 403 and not refreshed:  # ссылка протухла — берём новую
                    refreshed = True
                    try:
                        url = self.r.url(t.vid, fresh=True)
                        continue
                    except Exception:  # noqa: BLE001
                        pass
                return self._finish(t, 'загрузка оборвалась: %s' % e)
            except OSError as e:
                return self._finish(t, 'загрузка оборвалась: %s' % e)
            if not pos and total > STREAM_BYTES:
                t.stream = True
                break
            if t.dropped:
                return self._finish(t, 'вытеснен из кэша')
            with t.cond:
                t.data += data
                t.cond.notify_all()
            pos += len(data)
            with self.lock:
                self._trim()
            if not data or (total and pos >= total):
                break
        self._finish(t, None)

    @staticmethod
    def _finish(t, error):
        with t.cond:
            t.error = error
            t.done = True
            t.cond.notify_all()


# ---------- плеер ----------

class Player:
    def __init__(self, resolver):
        self.r = resolver
        self.cache = AudioCache(resolver)
        self.lock = threading.RLock()
        self.queue = []          # [(videoId, название)]
        self.pos = 0
        self.state = 'stop'      # stop | play | pause
        self.offset = 0          # сыграно байт PCM в текущем треке
        self.gen = 0             # номер запуска: старые потоки видят, что их сменили
        self.procs = []
        self.last_active = 0
        self.fails = 0

    # --- управление ---

    def set_queue(self, items):
        with self.lock:
            self.queue = list(items)
            self._start(0, 0)

    def pause(self):
        with self.lock:
            if self.state == 'play':
                self._halt('pause')

    def resume(self):
        with self.lock:
            if self.state == 'pause' and self.queue:
                self._start(self.pos, self.offset)

    def next(self):
        with self.lock:
            if self.queue:
                self._advance()

    def prev(self):
        with self.lock:
            if not self.queue:
                return
            # как у плееров: дальше 5 с — сначала трек, иначе предыдущий
            back = 0 if self.offset > 5 * BYTES_PER_SEC else 1
            self._start(max(0, self.pos - back), 0)

    def stop(self):
        with self.lock:
            self._halt('stop')

    def seek(self, seconds, absolute=False):
        """Перемотка текущего трека: на seconds вперёд/назад или (absolute) на позицию."""
        with self.lock:
            if self.state != 'play' or not self.queue:
                return False
            off = seconds * BYTES_PER_SEC if absolute else self.offset + seconds * BYTES_PER_SEC
            off = max(0, int(off)) // 4 * 4
            log('перемотка на %d:%02d' % divmod(off // BYTES_PER_SEC, 60))
            self._start(self.pos, off)
            return True

    def status(self):
        with self.lock:
            if not self.queue:
                return self.state
            return '%s %d/%d %s %d:%02d' % (self.state, self.pos + 1, len(self.queue),
                                           self.queue[self.pos][1], *divmod(self.offset // BYTES_PER_SEC, 60))

    def recent(self):
        return self.state != 'stop' and time.time() - self.last_active < RECENT_SECONDS

    # --- внутреннее ---

    def _halt(self, state):
        self._kill()
        self.state = state
        try:
            os.unlink(MARK)
        except OSError:
            pass

    def _kill(self):
        self.gen += 1
        for p in self.procs:
            try:
                p.kill()
            except OSError:
                pass
        self.procs = []

    def _start(self, pos, offset):
        self._kill()
        self.pos, self.offset, self.state = pos, offset, 'play'
        self.last_active = time.time()
        threading.Thread(target=self._play, args=(self.gen, self.queue[pos][0], offset), daemon=True).start()

    def _advance(self):
        if self.pos + 1 >= len(self.queue):
            self._extend()
        if self.pos + 1 < len(self.queue):
            self._start(self.pos + 1, 0)
        else:
            self._halt('stop')

    def _extend(self):
        """Очередь кончилась — дописываем радио от последнего трека."""
        try:
            seen = {v for v, _ in self.queue}
            more = [x for x in __import__('ytmusic').radio(self.queue[-1][0]) if x[0] not in seen]
            self.queue += more
            log('очередь +%d (радио)' % len(more))
        except Exception as e:  # noqa: BLE001 — сеть, формат ответа: просто стоп
            log('радио не продлилось:', e)

    def _done(self, gen, ok):
        with self.lock:
            if gen != self.gen:
                return
            self.fails = 0 if ok else self.fails + 1
            if self.fails >= 3:
                log('три трека подряд не сыгрались — стоп')
                self._halt('stop')
                return
            self._advance()

    def _prefetch(self, gen, current):
        """Когда текущий трек докачан — заранее качаем следующий («дальше» без ожидания)."""
        with current.cond:
            while not current.done and gen == self.gen:
                current.cond.wait(2)
        with self.lock:
            if gen != self.gen or self.pos + 1 >= len(self.queue):
                return
            vid = self.queue[self.pos + 1][0]
        self.cache.get(vid)

    def _play(self, gen, vid, offset):
        title = dict(self.queue).get(vid, vid)
        if gen != self.gen:  # пока ждали очереди к yt-dlp, включили другое
            return
        track = self.cache.get(vid)
        self.cache.playing = vid
        with track.cond:   # ждём первые данные (или ошибку)
            while not track.data and not track.done and gen == self.gen:
                track.cond.wait(1)
        if gen != self.gen:
            return
        url = None
        if track.stream:
            # shortcut: ссылка живёт ~6 ч — подборка дольше оборвётся и пойдёт следующий трек;
            # если мешает — перезапускать ffmpeg со свежей ссылкой с места обрыва
            try:
                url = self.r.url(vid)
            except Exception as e:  # noqa: BLE001
                track.error = 'нет ссылки: %s' % e
        if not track.data and not url:
            log(title, '-', track.error)
            return self._done(gen, False)
        with self.lock:
            if gen != self.gen:
                return
            if url:
                dec = subprocess.Popen(DECODER[:4] + ['-nostdin', '-ca_file', CA_FILE,
                                                      '-ss', '%.2f' % (offset / BYTES_PER_SEC), '-i', url]
                                       + DECODER[6:], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
            else:
                dec = subprocess.Popen(DECODER, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            sink = subprocess.Popen(SINK, stdin=subprocess.PIPE, env=SINK_ENV)
            self.procs = [dec, sink]
        log('играет:', title, '(с %d с)' % (offset // BYTES_PER_SEC) if offset else '', '(поток)' if url else '')
        if not url:
            threading.Thread(target=self._feed, args=(gen, track, dec), daemon=True).start()
        threading.Thread(target=self._prefetch, args=(gen, track), daemon=True).start()
        # поток начинается сразу с места (-ss), из кэша — с начала, лишнее отбрасываем
        played, skip, marked = (offset, 0, 0) if url else (0, offset, 0)
        try:
            while True:
                buf = dec.stdout.read(16384)
                if not buf:
                    break
                if skip:
                    cut = min(skip, len(buf))
                    skip -= cut
                    played += cut
                    buf = buf[cut:]
                    if not buf:
                        continue
                sink.stdin.write(buf)
                played += len(buf)
                if gen == self.gen:
                    self.offset = played
                    if time.time() - marked > 3:
                        marked = time.time()
                        with open(MARK, 'w') as f:
                            f.write('%d\n' % marked)
        except (BrokenPipeError, ValueError, OSError):
            pass
        for p in (dec, sink):
            try:
                if p.stdin:
                    p.stdin.close()
            except OSError:
                pass
        sink.wait()
        dec.wait()
        if sink.returncode == SINK_LOST_FOCUS:
            with self.lock:
                if gen == self.gen:
                    log('фокус звука забрали (включили другую музыку) — стоп')
                    self._halt('stop')
            return
        self._done(gen, played > offset)

    def _feed(self, gen, track, dec):
        """Кормим декодер из кэша трека с начала; если трек ещё качается — ждём новые куски."""
        i = 0
        while gen == self.gen:
            with track.cond:
                while len(track.data) <= i and not track.done and gen == self.gen:
                    track.cond.wait(1)
                piece = bytes(track.data[i:i + (256 << 10)])
                finished = track.done and i + len(piece) >= len(track.data)
            if piece:
                try:
                    dec.stdin.write(piece)
                except (BrokenPipeError, ValueError, OSError):
                    break
                i += len(piece)
            if finished:
                if track.error:
                    log(track.error)
                break
        try:
            dec.stdin.close()
        except OSError:
            pass


# ---------- голос ----------

def not_music(q):
    """Умный дом, таймеры, громкость и прочее — не музыка, оставляем Алисе."""
    return re.search(r'свет|ламп|люстр|телевизор|кондиционер|обогрев|увлажн|розетк|пылесос|чайник|'
                     r'будильник|таймер|напомин|блютуз|bluetooth|радио|сказк|новост|погод|звук|'
                     r'громче|тише|громкост', q) is not None


_NUMS = ['ноль', 'один', 'два', 'три', 'четыре', 'пять', 'шесть', 'семь', 'восемь', 'девять', 'десять',
         'одиннадцать', 'двенадцать', 'тринадцать', 'четырнадцать', 'пятнадцать', 'шестнадцать',
         'семнадцать', 'восемнадцать', 'девятнадцать', 'двадцать', 'тридцать', 'сорок', 'пятьдесят',
         'шестьдесят', 'семьдесят', 'восемьдесят', 'девяносто', 'сто']


def _number(s):
    """«30», «двадцать пять», «две», «полторы»; пусто — 1 («на минуту»)."""
    s = s.strip()
    if not s:
        return 1
    if s.isdigit():
        return int(s)
    if s in ('пол', 'половину'):
        return 0.5
    if s in ('полторы', 'полтора'):
        return 1.5
    s = s.replace('одну', 'один').replace('одна', 'один').replace('две', 'два')
    total = 0
    for w in s.split():
        if w not in _NUMS:
            return None
        i = _NUMS.index(w)
        total += i if i < 20 else (i - 18) * 10 if i < 28 else 100
    return total


def parse_seek(t):
    """Перемотка (по мотивам CommandParser моста SoundCloud):
    ('pos', 0) — «включи сначала»; ('seek', ±секунд) — «перемотай [вперёд|назад] на N секунд|минут»."""
    t = re.sub(r'[.,!?]', '', t).strip()
    if re.fullmatch(r'(?:включи |поставь |давай )?(?:сначала|с начала|в начало)|перемотай (?:в|на) начало', t):
        return ('pos', 0)
    m = re.fullmatch(r'(?:перемотай|перемотка|промотай|отмотай|мотни)(?: (вперед|назад))?(?: (?:на|к))?'
                     r'( [а-я0-9 ]+?)? ?(секунд\w*|минут\w*)(?: (вперед|назад))?', t)
    if not m:
        return None
    n = _number(m.group(2) or '')
    if n is None or n > 3600:
        return None
    sec = n * 60 if m.group(3).startswith('мин') else n
    if t.startswith('отмотай') or 'назад' in (m.group(1), m.group(4)):
        sec = -sec
    return ('seek', sec)


YT = r'(ютуб\w*|youtube|you tube)( музык\w*| music)?'
GENERIC = {'музыку', 'музыка', 'что-нибудь', 'мою музыку', 'любимое', 'любимую музыку', 'любимые песни'}


DUCK = HERE + '/duck'   # пока файл есть, AudioSink играет тише (Алиса слушает/говорит)


def alarm_active():
    """Звонит ли будильник: у AudioFlinger есть активный трек типа 4 (STREAM_ALARM).
    Тогда «стоп/хватит» — для будильника, музыку не трогаем (Android сам её глушит)."""
    try:
        out = subprocess.run(['/system/bin/dumpsys', 'media.audio_flinger'], capture_output=True,
                             timeout=3, env=dict(os.environ, ANDROID_DATA='/data', ANDROID_ROOT='/system')).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    for line in out.decode('utf-8', 'replace').splitlines():
        p = line.split()
        # «Name Active Client Type ...»: строка трека — число, yes/no, pid, тип потока
        if len(p) > 4 and p[1] == 'yes' and p[0].isdigit() and p[3] == '4':
            return True
    return False


class Voice:
    """Текст фраз из локального канала Алисы (127.0.0.1:9875) — то же, что alice-text.c:
    кадр = 4 байта длины (LE) + protobuf; поле 253 = 3 — состояние, в поле 252 статус (1)
    и текст (2). Станция 1 (снято 31.10): 1 — слушает, 3 — фраза распознана/думает,
    2 — говорит ответ, 0 — свободна."""

    def __init__(self, player, mode):
        self.p = player
        self.mode = mode           # all — все «поставь …», youtube — только «… в ютубе»
        self.status = -1
        self.last = ('', 0)
        self.duck_mark = 0
        self.sock = None
        self.send_lock = threading.Lock()

    def cancel_alice(self):
        """Отменить ответ Алисы и её очередь (она бы включила свою версию песни) — как
        NativeVoice.cancelNative в мосте SoundCloud: тип 210, AliceCapability, метод 6 =
        CANCEL_DIALOG_AND_CLEAR_QUEUE."""
        def ld(field, data):
            return self._key(field, 2) + self._enc(len(data)) + data

        def num(field, value):
            return self._key(field, 0) + self._enc(value)
        method = ld(7, b'AliceCapability') + ld(8, num(1, 6))
        env = ld(1, str(uuid.uuid4()).encode()) + ld(252, method) + num(253, 210)
        try:
            with self.send_lock:
                if self.sock:
                    self.sock.sendall(struct.pack('<I', len(env)) + env)
                    log('голос: ответ Алисы отменён')
        except OSError as e:
            log('голос: отмена не ушла:', e)

    def say(self, text):
        """Произнести текст голосом Алисы: AliceCapability START_VOCALIZE (18), Append —
        формат из contrib/alice-say.py (YSE). Синтез облачный, как у обычных ответов."""
        def ld(field, data):
            return self._key(field, 2) + self._enc(len(data)) + data

        def num(field, value):
            return self._key(field, 0) + self._enc(value)
        directive = ld(1, text.encode('utf-8')) + num(2, 1)
        method = ld(7, b'AliceCapability') + ld(8, num(1, 18) + num(3, 1) + ld(13, directive))
        env = ld(1, str(uuid.uuid4()).encode()) + ld(252, method) + num(253, 210)
        try:
            with self.send_lock:
                if self.sock:
                    self.sock.sendall(struct.pack('<I', len(env)) + env)
                    log('голос: говорю:', text)
        except OSError as e:
            log('голос: озвучка не ушла:', e)

    def now_playing(self):
        with self.p.lock:
            if not self.p.queue:
                return None
            title = self.p.queue[self.p.pos][1]
        song, _, artist = title.partition(' — ')
        song = re.sub(r'\s*[(\[][^)\]]*(?:remaster|version|edit|mix|remix|live|mono|stereo|feat)[^)\]]*[)\]]',
                      '', song, flags=re.I).strip()
        return 'Сейчас играет: %s, «%s»' % (artist, song) if artist else 'Сейчас играет: «%s»' % song

    @staticmethod
    def _enc(v):
        out = bytearray()
        while v & ~0x7f:
            out.append(v & 0x7f | 0x80)
            v >>= 7
        out.append(v)
        return bytes(out)

    @classmethod
    def _key(cls, field, wire):
        return cls._enc(field << 3 | wire)

    @staticmethod
    def _varint(b, i):
        x = s = 0
        while True:
            c = b[i]
            i += 1
            x |= (c & 0x7f) << s
            if not c & 0x80:
                return x, i
            s += 7

    def _fields(self, b):
        i, out = 0, {}
        while i < len(b):
            tag, i = self._varint(b, i)
            f, t = tag >> 3, tag & 7
            if t == 0:
                v, i = self._varint(b, i)
            elif t == 1:
                v, i = None, i + 8
            elif t == 5:
                v, i = None, i + 4
            elif t == 2:
                n, i = self._varint(b, i)
                v, i = b[i:i + n], i + n
            else:
                raise ValueError('wire type %d' % t)
            out.setdefault(f, v)
        return out

    def run(self):
        while True:
            try:
                s = socket.create_connection(('127.0.0.1', 9875), timeout=None)
                self.sock = s
                f = s.makefile('rb')
                while True:
                    hdr = f.read(4)
                    if len(hdr) < 4:
                        break
                    n = struct.unpack('<I', hdr)[0]
                    if not 0 < n <= 600000:
                        break
                    frame = f.read(n)
                    if len(frame) < n:
                        break
                    try:
                        self._frame(frame)
                    except (ValueError, IndexError):
                        pass
                s.close()
            except OSError:
                pass
            self.sock = None
            self._duck(False)
            time.sleep(2)

    def _frame(self, b):
        top = self._fields(b)
        if top.get(253) != 3 or not isinstance(top.get(252), bytes):
            return
        st = self._fields(top[252])
        status = st.get(1) or 0   # нулевое значение protobuf не передаёт
        if status != self.status:
            self.status = status
            self._duck(status in (1, 2, 3))
        text = st.get(2)
        if status != 3 or not isinstance(text, bytes) or not text:
            return
        t = text.decode('utf-8', 'replace').replace('\n', ' ').strip()
        if self.last[0] == t and time.time() - self.last[1] < 3:
            return
        self.last = (t, time.time())
        self.handle(t)

    def _duck(self, on):
        """Пока Алиса слушает/думает/говорит — музыка тише: AudioSink следит за файлом DUCK."""
        if on:
            if self.p.state != 'play':
                return
            mark = self.duck_mark = time.time()
            open(DUCK, 'w').close()
            # страховка, если «свободна» не придёт
            threading.Timer(20, lambda: self.duck_mark == mark and self._duck(False)).start()
        else:
            self.duck_mark = 0
            try:
                os.unlink(DUCK)
            except OSError:
                pass

    def handle(self, text):
        t = text.lower().replace('ё', 'е')
        explicit = re.search(YT, t) is not None
        if not_music(t):
            return
        # «Что сейчас играет?» — если играет YouTube, отвечаем сами голосом Алисы.
        if re.search(r'что (?:сейчас |это |у тебя )?(?:за (?:песн|трек|музык)\w*|играет|звучит)|'
                     r'как(?:ая|ой) (?:это |сейчас )?(?:песн|трек|композици|музык)\w* (?:сейчас )?(?:играет|звучит)|'
                     r'как называется (?:эта |этот )?(?:песн|трек|композици)\w*', t):
            if self.p.state == 'play' or (explicit and self.p.queue):
                text = self.now_playing()
                if text:
                    self.cancel_alice()
                    # отмена и озвучка — разные запросы; дадим отмене пройти первой
                    threading.Timer(0.7, self.say, args=(text,)).start()
            return
        # Перемотка — раньше остального: «включи сначала» иначе ушло бы в «включи X»,
        # а «перемотай назад» — в «назад». Только если наш плеер играет, иначе — Алисе.
        sk = parse_seek(t)
        if sk:
            if self.p.state == 'play':
                self.cancel_alice()
                log('голос: перемотка', sk)
                self.p.seek(sk[1], absolute=sk[0] == 'pos')
            return
        # \b: иначе «выключи музыку» нашлось бы как «включи музыку»
        m = re.search(r'\b(?:поставь|включи|играй|сыграй)\s+(.+)$', t)
        if m and not re.match(r'(дальше|следующ|предыдущ|на пауз|паузу)', m.group(1)):
            if self.mode != 'all' and not explicit:
                # «Алиса, включи X» без ютуба — это Алисе; наша музыка ей не мешает
                if self.p.state == 'play':
                    log('голос: музыку включает Алиса — стоп')
                    self.p.stop()
                return
            q = re.sub(r'\s+пожалуйста$', '', m.group(1))
            q = re.sub(r'\s+(в|на|из|с|по)\s+' + YT + r'$', '', q)
            q = re.sub(r'^(?:(?:в|на|из|с|по)\s+)?' + YT + r'\s+', '', q).strip()   # «включи в ютубе X»
            mode = 'auto'
            for words, md in (('песню|трек|композицию', 'track'), ('альбом', 'album'),
                              ('плейлист|подборку', 'playlist')):
                mm = re.match(r'(?:%s)\s+(.+)$' % words, q)
                if mm:
                    mode, q = md, mm.group(1)
            if not q or q in GENERIC:
                return  # без входа в Google своей музыки нет — пусть играет Алиса
            log('голос: play', mode, q)
            self.cancel_alice()
            threading.Thread(target=play_query, args=(self.p, mode, q), daemon=True).start()
            return
        if not (self.p.recent() or explicit):
            return
        if alarm_active():
            log('голос: звонит будильник — команду оставляем Алисе')
            return
        playing = self.p.state == 'play'
        # «Стоп/пауза» — только если играет YouTube; ответ Алисы не трогаем (проверено: так удобно).
        if re.search(r'\b(пауз|стоп|хватит|выключи)', t):
            if playing:
                log('голос: pause')
                self.p.pause()
            return
        # «Продолжи» — только «продолжи в/на ютубе»: просто «продолжи» — Алисе (иначе у неё
        # тоже продолжится своя музыка, и заиграют два трека).
        if re.search(r'\bпродолж', t):
            if explicit and self.p.state == 'pause':
                self.cancel_alice()
                log('голос: resume')
                self.p.resume()
            return
        # «Дальше/назад» — нам, если играет YouTube (или сказано «в ютубе»); Алису отменяем,
        # чтобы она не переключила свою очередь.
        for pat, act in ((r'\b(следующ|дальше)', self.p.next), (r'\b(предыдущ|назад)', self.p.prev)):
            if re.search(pat, t):
                if playing or explicit:
                    self.cancel_alice()
                    log('голос:', act.__name__)
                    act()
                return


# ---------- команды ----------

def play_query(player, mode, q):
    import ytmusic
    try:
        items = ytmusic.MODES[mode](q)
    except Exception as e:  # noqa: BLE001
        log('поиск не удался:', q, '-', e)
        return 'ошибка поиска: %s' % e
    if not items:
        log('не нашлось:', q)
        return 'не нашлось «%s»' % q
    player.set_queue(items)
    return 'очередь %d, первый: %s' % (len(items), items[0][1])


def serve(player):
    try:
        os.unlink(SOCK)
    except OSError:
        pass
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(SOCK)
    srv.listen(4)
    while True:
        c, _ = srv.accept()
        try:
            args = c.makefile('r').readline().split(None, 2)
            cmd = args[0] if args else ''
            if cmd == 'play' and len(args) == 3 and args[1] in ('auto', 'track', 'album', 'playlist'):
                out = play_query(player, args[1], args[2].strip())
            elif cmd in ('pause', 'resume', 'next', 'prev', 'stop'):
                getattr(player, cmd)()
                out = 'ok'
            elif cmd == 'seek' and len(args) >= 2 and re.fullmatch(r'[+-]?\d+', args[1]):
                # seek +30 / seek -20 — относительно; seek 90 — на позицию
                rel = args[1][0] in '+-'
                out = 'ok' if player.seek(int(args[1]), absolute=not rel) else 'не играет'
            elif cmd == 'status':
                out = player.status()
            elif cmd == 'queue':
                with player.lock:
                    out = '\n'.join(('> ' if i == player.pos else '  ') + t
                                    for i, (_, t) in enumerate(player.queue)) or 'пусто'
            else:
                out = 'команды: play <auto|track|album|playlist> <запрос> | pause | resume | next | prev | stop | status | queue'
            c.sendall((out + '\n').encode())
        except OSError:
            pass
        finally:
            c.close()


def ctl(argv):
    s = socket.socket(socket.AF_UNIX)
    try:
        s.connect(SOCK)
    except OSError:
        print('ytmd не запущен', file=sys.stderr)
        return 1
    s.sendall((' '.join(argv) + '\n').encode())
    s.settimeout(30)
    sys.stdout.write(s.makefile('r').read())
    return 0


def main():
    try:
        if os.path.getsize(LOG) > 1 << 20:  # /data маленький
            open(LOG, 'w').close()
    except OSError:
        pass
    os.environ.setdefault('XDG_CACHE_HOME', os.path.join(HERE, 'cache'))
    sys.path.insert(0, HERE)
    t = time.time()
    player = Player(Resolver())
    log('ytmd запущен, yt-dlp загружен за %.1f с' % (time.time() - t))
    c = conf()
    # voice=off — только консоль; voice=youtube — только «… в ютубе»; voice=all — все «поставь …».
    voice = c.get('voice', 'off')
    if voice != 'off':
        log('голос:', voice)
        threading.Thread(target=Voice(player, voice).run, daemon=True).start()
    serve(player)


if __name__ == '__main__':
    if sys.argv[1:2] == ['ctl']:
        sys.exit(ctl(sys.argv[2:]))
    main()
