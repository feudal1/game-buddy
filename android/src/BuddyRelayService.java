package com.devin.gamebuddy;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Intent;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioManager;
import android.media.MediaPlayer;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.Locale;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

/** Background: SSE from chat-proxy, play TTS wav, broadcast UI updates. */
public class BuddyRelayService extends Service {
    public static final String ACTION_UI = "com.devin.gamebuddy.UI";
    public static final String EXTRA_KIND = "kind";
    public static final String EXTRA_JSON = "json";
    static final int NOTE_ID = 77;
    static volatile BuddyRelayService instance;

    final Handler ui = new Handler(Looper.getMainLooper());
    final ExecutorService ssePool = Executors.newSingleThreadExecutor();
    final ExecutorService workPool = Executors.newCachedThreadPool();
    final AtomicBoolean running = new AtomicBoolean(false);
    final AtomicInteger sinceSeq = new AtomicInteger(0);
    final ConcurrentLinkedQueue<String[]> audioQueue = new ConcurrentLinkedQueue<>();
    final AtomicBoolean audioPumpRunning = new AtomicBoolean(false);
    PowerManager.WakeLock wakeLock;
    AudioManager audioManager;
    volatile String baseUrl = "";
    volatile MediaPlayer player;

    public static boolean isRunning() {
        return instance != null && instance.running.get();
    }

    @Override
    public void onCreate() {
        super.onCreate();
        instance = this;
        audioManager = (AudioManager) getSystemService(AUDIO_SERVICE);
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        if (pm != null) {
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "gamebuddy:relay");
            wakeLock.setReferenceCounted(false);
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String url = intent != null ? intent.getStringExtra("baseUrl") : null;
        if (url != null && !url.trim().isEmpty()) {
            baseUrl = url.trim().replaceAll("/+$", "");
        }
        startForegroundNote();
        if (!running.getAndSet(true)) {
            acquireNetLock();
            ssePool.execute(this::sseLoop);
        }
        return START_STICKY;
    }

    void acquireNetLock() {
        try {
            if (wakeLock != null && !wakeLock.isHeld()) wakeLock.acquire(12 * 60 * 60 * 1000L);
        } catch (Exception e) {
            MainActivity.log("WakeLock: " + e);
        }
    }

    void startForegroundNote() {
        try {
            if (Build.VERSION.SDK_INT >= 26) {
                NotificationChannel ch = new NotificationChannel(
                        "gb", "陪玩转播", NotificationManager.IMPORTANCE_DEFAULT);
                ch.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
                ((NotificationManager) getSystemService(NOTIFICATION_SERVICE)).createNotificationChannel(ch);
            }
            Notification.Builder b = Build.VERSION.SDK_INT >= 26
                    ? new Notification.Builder(this, "gb")
                    : new Notification.Builder(this);
            b.setContentTitle("陪玩转播")
                    .setContentText("后台听语音 · 点应用看对话")
                    .setSmallIcon(android.R.drawable.ic_media_play)
                    .setOngoing(true);
            startForeground(NOTE_ID, b.build());
        } catch (Exception e) {
            MainActivity.log("前台服务: " + e);
        }
    }

    void sseLoop() {
        while (running.get()) {
            try {
                openSse();
            } catch (Exception e) {
                emit("status", errorJson("SSE: " + e.getMessage()));
                sleep(3000);
            }
        }
    }

    void openSse() throws Exception {
        String url = baseUrl + "/api/game-buddy/mobile/events?since=" + sinceSeq.get();
        emit("status", okJson("连接中…"));
        HttpURLConnection conn = (HttpURLConnection) new URL(url).openConnection();
        conn.setConnectTimeout(8000);
        conn.setReadTimeout(0);
        conn.setRequestProperty("Accept", "text/event-stream");
        int code = conn.getResponseCode();
        if (code != 200) {
            throw new RuntimeException("HTTP " + code);
        }
        emit("status", okJson("SSE 已连接"));
        InputStream in = conn.getInputStream();
        BufferedReader br = new BufferedReader(new InputStreamReader(in, "UTF-8"));
        String line;
        while (running.get() && (line = br.readLine()) != null) {
            if (!line.startsWith("data: ")) continue;
            String payload = line.substring(6).trim();
            if (payload.isEmpty()) continue;
            handleEvent(payload);
        }
        br.close();
        conn.disconnect();
    }

    void handleEvent(String payload) {
        try {
            JSONObject o = new JSONObject(payload);
            int seq = o.optInt("seq", 0);
            if (seq > sinceSeq.get()) sinceSeq.set(seq);
            String type = o.optString("type", "");
            emit("event", payload);
            if ("subtitle".equals(type)) {
                String zh = o.optString("zh", "");
                String ja = o.optString("ja", "");
                emit("subtitle", payload);
                String aid = o.optString("audio_id", "");
                if (!aid.isEmpty()) {
                    enqueueAudio(aid, zh);
                } else if (!ja.isEmpty()) {
                    workPool.execute(() -> synthAndPlay(ja, zh));
                } else {
                    MainActivity.log("字幕无语音: " + zh);
                }
            }
        } catch (Exception e) {
            MainActivity.log("事件解析: " + e);
        }
    }

    void enqueueAudio(String audioId, String label) {
        audioQueue.offer(new String[] { audioId, label });
        pumpAudioQueue();
    }

    void pumpAudioQueue() {
        if (!audioPumpRunning.compareAndSet(false, true)) return;
        workPool.execute(() -> {
            try {
                while (true) {
                    String[] job = audioQueue.poll();
                    if (job == null) break;
                    playAudioBlocking(job[0], job[1]);
                }
            } finally {
                audioPumpRunning.set(false);
                if (!audioQueue.isEmpty()) pumpAudioQueue();
            }
        });
    }

    void synthAndPlay(String ja, String label) {
        try {
            String url = baseUrl + "/api/game-buddy/mobile/tts";
            HttpURLConnection conn = (HttpURLConnection) new URL(url).openConnection();
            conn.setConnectTimeout(8000);
            conn.setReadTimeout(180000);
            conn.setRequestMethod("POST");
            conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
            conn.setDoOutput(true);
            byte[] body = ("{\"text\":" + JSONObject.quote(ja) + "}").getBytes("UTF-8");
            OutputStream os = conn.getOutputStream();
            os.write(body);
            os.close();
            int code = conn.getResponseCode();
            String resp = readStream(code >= 400 ? conn.getErrorStream() : conn.getInputStream());
            conn.disconnect();
            if (code != 200) throw new RuntimeException("tts HTTP " + code + " " + resp);
            JSONObject o = new JSONObject(resp);
            String aid = o.optString("audio_id", "");
            if (aid.isEmpty()) throw new RuntimeException("tts 无 audio_id");
            playAudioBlocking(aid, label);
        } catch (Exception e) {
            MainActivity.log("按需合成失败 " + label + ": " + e);
        }
    }

    void playAudioBlocking(String audioId, String label) {
        try {
            byte[] wav = null;
            for (int i = 0; i < 3; i++) {
                try {
                    wav = httpBytes(baseUrl + "/api/game-buddy/mobile/audio/" + audioId);
                    if (wav != null && wav.length > 44) break;
                } catch (Exception e) {
                    if (i == 2) throw e;
                    sleep(400);
                }
            }
            if (wav == null || wav.length < 44) {
                MainActivity.log("WAV 无效 " + audioId);
                return;
            }
            playWavBlocking(wav, label);
        } catch (Exception e) {
            MainActivity.log("播放失败 " + label + ": " + e);
        }
    }

    void requestFocus() {
        if (audioManager == null) return;
        try {
            if (Build.VERSION.SDK_INT >= 26) {
                AudioFocusRequest req = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
                        .setAudioAttributes(new AudioAttributes.Builder()
                                .setUsage(AudioAttributes.USAGE_MEDIA)
                                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                                .build())
                        .build();
                audioManager.requestAudioFocus(req);
            } else {
                audioManager.requestAudioFocus(null, AudioManager.STREAM_MUSIC,
                        AudioManager.AUDIOFOCUS_GAIN);
            }
        } catch (Exception ignored) {}
    }

    void playWavBlocking(final byte[] wav, final String label) throws Exception {
        final Exception[] err = new Exception[1];
        final Object done = new Object();
        final boolean[] finished = { false };
        ui.post(() -> {
            try {
                requestFocus();
                if (player != null) {
                    try {
                        player.stop();
                    } catch (Exception ignored) {}
                    player.release();
                    player = null;
                }
                java.io.File f = java.io.File.createTempFile("gb", ".wav", getCacheDir());
                java.io.FileOutputStream fos = new java.io.FileOutputStream(f);
                fos.write(wav);
                fos.close();
                player = new MediaPlayer();
                if (Build.VERSION.SDK_INT >= 21) {
                    player.setAudioAttributes(new AudioAttributes.Builder()
                            .setUsage(AudioAttributes.USAGE_MEDIA)
                            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                            .build());
                } else {
                    player.setAudioStreamType(AudioManager.STREAM_MUSIC);
                }
                player.setWakeMode(getApplicationContext(), PowerManager.PARTIAL_WAKE_LOCK);
                player.setVolume(1f, 1f);
                player.setDataSource(f.getAbsolutePath());
                player.setOnCompletionListener(mp -> {
                    f.delete();
                    synchronized (done) {
                        finished[0] = true;
                        done.notifyAll();
                    }
                });
                player.setOnErrorListener((mp, what, extra) -> {
                    f.delete();
                    err[0] = new RuntimeException("MediaPlayer err " + what + "/" + extra);
                    synchronized (done) {
                        finished[0] = true;
                        done.notifyAll();
                    }
                    return true;
                });
                player.prepare();
                player.start();
                MainActivity.log("播放 " + label + " (" + wav.length + "B)");
            } catch (Exception e) {
                err[0] = e;
                synchronized (done) {
                    finished[0] = true;
                    done.notifyAll();
                }
            }
        });
        synchronized (done) {
            long deadline = System.currentTimeMillis() + 120000;
            while (!finished[0] && System.currentTimeMillis() < deadline) {
                done.wait(500);
            }
        }
        if (err[0] != null) throw err[0];
    }

    byte[] httpBytes(String urlStr) throws Exception {
        HttpURLConnection conn = (HttpURLConnection) new URL(urlStr).openConnection();
        conn.setConnectTimeout(8000);
        conn.setReadTimeout(120000);
        int code = conn.getResponseCode();
        if (code != 200) throw new RuntimeException("HTTP " + code);
        return readStreamBytes(conn.getInputStream());
    }

    static String readStream(InputStream in) throws Exception {
        if (in == null) return "";
        BufferedReader br = new BufferedReader(new InputStreamReader(in, "UTF-8"));
        StringBuilder sb = new StringBuilder();
        String line;
        while ((line = br.readLine()) != null) sb.append(line);
        br.close();
        return sb.toString();
    }

    static byte[] readStreamBytes(InputStream in) throws Exception {
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        int n;
        while ((n = in.read(buf)) > 0) bos.write(buf, 0, n);
        in.close();
        return bos.toByteArray();
    }

    void emit(String kind, String json) {
        Intent i = new Intent(ACTION_UI);
        i.putExtra(EXTRA_KIND, kind);
        i.putExtra(EXTRA_JSON, json);
        sendBroadcast(i);
    }

    static String okJson(String msg) {
        return String.format(Locale.US, "{\"ok\":true,\"message\":%s}", JSONObject.quote(msg));
    }

    static String errorJson(String msg) {
        return String.format(Locale.US, "{\"ok\":false,\"message\":%s}", JSONObject.quote(msg));
    }

    static void sleep(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException ignored) {
            Thread.currentThread().interrupt();
        }
    }

    @Override
    public void onDestroy() {
        running.set(false);
        try {
            if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        } catch (Exception ignored) {}
        ssePool.shutdownNow();
        workPool.shutdownNow();
        if (player != null) {
            try {
                player.release();
            } catch (Exception ignored) {}
            player = null;
        }
        instance = null;
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}