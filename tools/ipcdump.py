# Пассивный дамп локального канала Алисы (127.0.0.1:9875) на Станции 1 — только чтение.
# Пишет структуру сообщений (номера полей, числа, короткие строки), чтобы найти состояния
# «слушает / говорит / будильник». Текст длиннее 40 символов обрезается.
#   python3 ipcdump.py <секунд> > ipc.log
import socket, struct, sys, time

def varint(b, i):
    x = s = 0
    while True:
        c = b[i]; i += 1
        x |= (c & 0x7f) << s
        if not c & 0x80:
            return x, i
        s += 7

def fields(b):
    i, out = 0, []
    while i < len(b):
        tag, i = varint(b, i)
        f, t = tag >> 3, tag & 7
        if t == 0:
            v, i = varint(b, i)
        elif t == 1:
            v, i = b[i:i + 8], i + 8
        elif t == 5:
            v, i = b[i:i + 4], i + 4
        elif t == 2:
            n, i = varint(b, i)
            v, i = b[i:i + n], i + n
        else:
            raise ValueError(t)
        out.append((f, t, v))
    return out

def show(b, depth=0):
    if depth > 4:
        return '…'
    try:
        fl = fields(b)
    except Exception:
        fl = None
    if not fl:
        try:
            s = b.decode('utf-8')
            if s.isprintable():
                return repr(s[:40])
        except UnicodeDecodeError:
            pass
        return '<%d bytes>' % len(b)
    parts = []
    for f, t, v in fl:
        if t == 0:
            parts.append('%d=%d' % (f, v))
        elif t == 2:
            try:
                s = v.decode('utf-8')
                if s.isprintable() and len(v) < 200 and not any(c < 32 for c in v):
                    parts.append('%d=%r' % (f, s[:40]))
                    continue
            except UnicodeDecodeError:
                pass
            parts.append('%d{%s}' % (f, show(v, depth + 1)))
        else:
            parts.append('%d:%s' % (f, 'f64' if t == 1 else 'f32'))
    return ' '.join(parts)

def main():
    import os, threading
    threading.Timer(int(sys.argv[1] if len(sys.argv) > 1 else 180), lambda: os._exit(0)).start()
    s = socket.create_connection(('127.0.0.1', 9875))
    f = s.makefile('rb')
    while True:
        hdr = f.read(4)
        if len(hdr) < 4:
            break
        n = struct.unpack('<I', hdr)[0]
        b = f.read(n)
        top = dict((k, v) for k, _, v in fields(b))
        typ = top.get(253)
        body = top.get(252, b'')
        print('%s type=%s %s' % (time.strftime('%H:%M:%S'), typ, show(body)), flush=True)

main()
