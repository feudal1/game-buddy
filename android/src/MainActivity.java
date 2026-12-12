package com.devin.gamebuddy;

import android.app.Activity;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.widget.Toast;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Phone companion: LAN chat-proxy 8787, background voice + history.
 */
public class MainActivity extends Activity {
    static final String PREFS = "gamebuddy";
    static final String KEY_SERVER = "server";
    static final String DEFAULT_PORT = "8787";
    static final StringBuilder LOG = new StringBuilder();

    SharedPreferences prefs;
    Handler ui = new Handler(Looper.getMainLooper());
    ExecutorService pool = Executors.newCachedThreadPool();

    EditText serverEdit;
    TextView statusView;
    TextView liveSub;
    TextView historyView;
    ScrollView historyScroll;
    Button btnRelay;
    StringBuilder historyBuf = new StringBuilder();
    BroadcastReceiver relayUi;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        prefs = getSharedPreferences(PREFS, 0);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(24, 24, 24, 24);
        root.setBackgroundColor(Color.parseColor("#0d1117"));

        TextView title = new TextView(this);
        title.setText("陪玩转播");
        title.setTextColor(Color.parseColor("#e6edf3"));
        title.setTextSize(22f);
        root.addView(title);

        statusView = new TextView(this);
        statusView.setTextColor(Color.parseColor("#8b949e"));
        statusView.setTextSize(13f);
        root.addView(statusView);

        serverEdit = new EditText(this);
        serverEdit.setHint("http://192.168.1.230:8787");
        serverEdit.setTextColor(Color.WHITE);
        serverEdit.setHintTextColor(Color.GRAY);
        serverEdit.setSingleLine(true);
        serverEdit.setText(loadServer());
        root.addView(serverEdit, lpM());

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);

        Button save = new Button(this);
        save.setText("保存");
        save.setOnClickListener(v -> saveServer());
        row.addView(save, lp1());

        Button refresh = new Button(this);
        refresh.setText("拉历史");
        refresh.setOnClickListener(v -> fetchHistory(false));
        row.addView(refresh, lp1());

        Button copyLog = new Button(this);
        copyLog.setText("复制日志");
        copyLog.setOnClickListener(v -> copyDiagLog());
        row.addView(copyLog, lp1());

        btnRelay = new Button(this);
        btnRelay.setText(BuddyRelayService.isRunning() ? "停止后台" : "开始后台");
        btnRelay.setOnClickListener(v -> toggleRelay());
        row.addView(btnRelay, lp1());
        root.addView(row, lpM());

        TextView liveLabel = new TextView(this);
        liveLabel.setText("当前字幕");
        liveLabel.setTextColor(Color.parseColor("#79c0ff"));
        root.addView(liveLabel);

        liveSub = new TextView(this);
        liveSub.setTextColor(Color.WHITE);
        liveSub.setTextSize(18f);
        liveSub.setMinHeight(120);
        liveSub.setGravity(Gravity.TOP);
        liveSub.setText("（后台开始后，陪玩说话会在这里显示并播日语）");
        root.addView(liveSub, lpM());

        TextView histLabel = new TextView(this);
        histLabel.setText("对话历史");
        histLabel.setTextColor(Color.parseColor("#79c0ff"));
        root.addView(histLabel);

        historyScroll = new ScrollView(this);
        historyView = new TextView(this);
        historyView.setTextColor(Color.parseColor("#c9d1d9"));
        historyView.setTextSize(14f);
        historyScroll.addView(historyView);
        root.addView(historyScroll, lpExpand());

        setContentView(root);
        updateRelayButton();
        fetchHistory(true);
    }

    LinearLayout.LayoutParams lpM() {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        p.bottomMargin = 12;
        return p;
    }

    LinearLayout.LayoutParams lp1() {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        p.rightMargin = 8;
        return p;
    }

    LinearLayout.LayoutParams lpExpand() {
        return new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f);
    }

    String loadServer() {
        String s = prefs.getString(KEY_SERVER, "");
        if (!s.isEmpty()) return s;
        return "http://192.168.1.230:" + DEFAULT_PORT;
    }

    void saveServer() {
        String s = serverEdit.getText().toString().trim().replaceAll("/+$", "");
        if (s.isEmpty()) return;
        prefs.edit().putString(KEY_SERVER, s).apply();
        setStatus("已保存 " + s);
    }

    String baseUrl() {
        String s = serverEdit.getText().toString().trim().replaceAll("/+$", "");
        return s.isEmpty() ? loadServer() : s;
    }

    void toggleRelay() {
        saveServer();
        if (BuddyRelayService.isRunning()) {
            stopService(new Intent(this, BuddyRelayService.class));
            setStatus("后台已停止");
            updateRelayButton();
            return;
        }
        Intent i = new Intent(this, BuddyRelayService.class);
        i.putExtra("baseUrl", baseUrl());
        if (Build.VERSION.SDK_INT >= 26) {
            startForegroundService(i);
        } else {
            startService(i);
        }
        setStatus("后台转播启动中…");
        updateRelayButton();
    }

    void updateRelayButton() {
        btnRelay.setText(BuddyRelayService.isRunning() ? "停止后台" : "开始后台");
    }

    void fetchHistory(boolean quiet) {
        pool.execute(() -> {
            try {
                String url = baseUrl() + "/api/game-buddy/chat-history?limit=400";
                String body = httpText(url);
                JSONObject wrap = new JSONObject(body);
                JSONArray entries;
                if (wrap.has("entries")) {
                    entries = wrap.getJSONArray("entries");
                } else {
                    entries = new JSONArray(body);
                }
                StringBuilder sb = new StringBuilder();
                for (int i = 0; i < entries.length(); i++) {
                    JSONObject row = entries.getJSONObject(i);
                    sb.append(row.optString("time", "")).append("  ")
                            .append(row.optString("role", "")).append("\n")
                            .append(row.optString("text", "")).append("\n\n");
                }
                ui.post(() -> {
                    historyBuf.setLength(0);
                    historyBuf.append(sb);
                    historyView.setText(historyBuf.toString());
                    historyScroll.post(() -> historyScroll.fullScroll(View.FOCUS_DOWN));
                    if (!quiet) setStatus("历史已刷新（" + entries.length() + " 行）");
                });
            } catch (Exception e) {
                ui.post(() -> {
                    if (!quiet) setStatus("拉历史失败: " + e.getMessage());
                });
            }
        });
    }

    void appendHistoryLine(String stamp, String role, String text) {
        historyBuf.append(stamp).append("  ").append(role).append("\n")
                .append(text).append("\n\n");
        historyView.setText(historyBuf.toString());
        historyScroll.post(() -> historyScroll.fullScroll(View.FOCUS_DOWN));
    }

    void onRelayJson(String kind, String json) {
        try {
            if ("status".equals(kind)) {
                JSONObject o = new JSONObject(json);
                setStatus(o.optString("message", json));
                return;
            }
            if ("subtitle".equals(kind)) {
                JSONObject o = new JSONObject(json);
                String zh = o.optString("zh", "");
                if (!zh.isEmpty()) {
                    liveSub.setText(zh);
                }
                return;
            }
            if ("event".equals(kind)) {
                JSONObject o = new JSONObject(json);
                if ("history".equals(o.optString("type"))) {
                    appendHistoryLine(
                            o.optString("ts", ""),
                            o.optString("role", ""),
                            o.optString("text", ""));
                }
            }
        } catch (Exception e) {
            log("UI: " + e);
        }
    }

    void copyDiagLog() {
        String txt;
        synchronized (LOG) {
            txt = LOG.toString();
        }
        if (txt.isEmpty()) txt = "(无日志)";
        ClipboardManager cm = (ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
        if (cm != null) {
            cm.setPrimaryClip(ClipData.newPlainText("gb", txt));
            Toast.makeText(this, "已复制陪玩日志", Toast.LENGTH_SHORT).show();
        }
    }

    void setStatus(String s) {
        String t = new SimpleDateFormat("HH:mm:ss", Locale.US).format(new Date()) + " " + s;
        statusView.setText(t);
    }

    static void log(String s) {
        android.util.Log.i("gamebuddy", s);
        synchronized (LOG) {
            if (LOG.length() > 12000) LOG.delete(0, 6000);
            LOG.append(s).append("\n");
        }
    }

    String httpText(String urlStr) throws Exception {
        HttpURLConnection conn = (HttpURLConnection) new URL(urlStr).openConnection();
        conn.setConnectTimeout(8000);
        conn.setReadTimeout(20000);
        int code = conn.getResponseCode();
        InputStream in = code >= 400 ? conn.getErrorStream() : conn.getInputStream();
        BufferedReader br = new BufferedReader(new InputStreamReader(in, "UTF-8"));
        StringBuilder sb = new StringBuilder();
        String line;
        while ((line = br.readLine()) != null) sb.append(line);
        br.close();
        conn.disconnect();
        if (code != 200) throw new RuntimeException("HTTP " + code + " " + sb);
        return sb.toString();
    }

    @Override
    protected void onStart() {
        super.onStart();
        if (relayUi == null) {
            relayUi = new BroadcastReceiver() {
                @Override
                public void onReceive(Context context, Intent intent) {
                    if (intent == null) return;
                    onRelayJson(intent.getStringExtra(BuddyRelayService.EXTRA_KIND),
                            intent.getStringExtra(BuddyRelayService.EXTRA_JSON));
                }
            };
        }
        registerReceiver(relayUi, new IntentFilter(BuddyRelayService.ACTION_UI));
        updateRelayButton();
    }

    @Override
    protected void onStop() {
        if (relayUi != null) {
            try {
                unregisterReceiver(relayUi);
            } catch (Exception ignored) {}
        }
        super.onStop();
    }
}