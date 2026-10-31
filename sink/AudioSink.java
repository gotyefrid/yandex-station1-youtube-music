import android.content.Context;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioTrack;
import android.os.Looper;
import java.io.InputStream;

/**
 * Станция 1: PCM S16LE стерео из stdin -> AudioTrack (STREAM_MUSIC), через микшер Android,
 * чтобы музыка смешивалась с Алисой. Запуск:
 *   CLASSPATH=/data/opt/ytm/AudioSink.jar app_process /system/bin AudioSink [rate]
 * Фокус звука, как у штатных плееров:
 *   LOSS_TRANSIENT_CAN_DUCK -> тише (Алиса слушает/говорит)
 *   LOSS_TRANSIENT          -> пауза (будильник, ответ без приглушения)
 *   LOSS                    -> выход с кодом 3 (кто-то включил свою музыку)
 *   GAIN                    -> обычная громкость, продолжить
 * Сообщения в stderr: "focus <код>" — для журнала плеера.
 */
public final class AudioSink {
    static final float DUCK = 0.2f;
    static volatile AudioTrack track;
    static volatile boolean paused;

    public static void main(String[] args) throws Exception {
        final int rate = args.length > 0 ? Integer.parseInt(args[0]) : 44100;
        int min = AudioTrack.getMinBufferSize(rate, AudioFormat.CHANNEL_OUT_STEREO, AudioFormat.ENCODING_PCM_16BIT);
        track = new AudioTrack(AudioManager.STREAM_MUSIC, rate, AudioFormat.CHANNEL_OUT_STEREO,
                AudioFormat.ENCODING_PCM_16BIT, Math.max(min * 4, rate), AudioTrack.MODE_STREAM);
        track.play();

        Looper.prepareMainLooper();
        boolean focus = requestFocus();
        System.err.println("sink start rate=" + rate + " focus=" + focus);

        // Приглушение по файлу-флагу от ytmd.py (Алиса слушает/говорит): есть файл — тише.
        final java.io.File duckFile = new java.io.File(args.length > 1 ? args[1] : "/data/opt/ytm/duck");
        Thread ducker = new Thread(new Runnable() {
            public void run() {
                boolean was = false;
                while (true) {
                    boolean now = duckFile.exists();
                    if (now != was) {
                        was = now;
                        float v = now ? DUCK : 1f;
                        track.setStereoVolume(v, v);
                    }
                    try { Thread.sleep(100); } catch (InterruptedException e) { return; }
                }
            }
        });
        ducker.setDaemon(true);
        ducker.start();

        Thread pump = new Thread(new Runnable() {
            public void run() {
                int code = 0;
                try {
                    InputStream in = System.in;
                    byte[] buf = new byte[16384];
                    int n;
                    while ((n = in.read(buf)) > 0) {
                        int off = 0;
                        while (off < n) {
                            int w = track.write(buf, off, n - off);
                            if (w < 0) throw new IllegalStateException("AudioTrack.write " + w);
                            if (w == 0) Thread.sleep(20);  // на паузе буфер полон — ждём
                            off += w;
                        }
                    }
                    // доиграть хвост буфера
                    track.stop();
                    Thread.sleep(300);
                } catch (Throwable t) {
                    System.err.println("sink error " + t);
                    code = 1;
                }
                System.exit(code);
            }
        });
        pump.start();
        Looper.loop();
    }

    static boolean requestFocus() {
        try {
            Object thread = Class.forName("android.app.ActivityThread").getMethod("systemMain").invoke(null);
            Context ctx = (Context) thread.getClass().getMethod("getSystemContext").invoke(thread);
            AudioManager am = (AudioManager) ctx.getSystemService(Context.AUDIO_SERVICE);
            int r = am.requestAudioFocus(new AudioManager.OnAudioFocusChangeListener() {
                public void onAudioFocusChange(int change) {
                    System.err.println("focus " + change);
                    AudioTrack t = track;
                    switch (change) {
                        case AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK:
                            t.setStereoVolume(DUCK, DUCK);
                            break;
                        case AudioManager.AUDIOFOCUS_LOSS_TRANSIENT:
                            paused = true;
                            t.pause();
                            break;
                        case AudioManager.AUDIOFOCUS_LOSS:
                            t.pause();
                            t.flush();
                            System.exit(3);
                            break;
                        case AudioManager.AUDIOFOCUS_GAIN:
                            t.setStereoVolume(1f, 1f);
                            if (paused) { paused = false; t.play(); }
                            break;
                        default:
                            break;
                    }
                }
            }, AudioManager.STREAM_MUSIC, AudioManager.AUDIOFOCUS_GAIN);
            return r == AudioManager.AUDIOFOCUS_REQUEST_GRANTED;
        } catch (Throwable t) {
            System.err.println("focus unavailable: " + t);
            return false;
        }
    }
}
