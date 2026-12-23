package com.jiqigou.thermalalert;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraManager;
import android.media.AudioAttributes;
import android.media.AudioManager;
import android.media.MediaPlayer;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.os.VibratorManager;
import android.speech.tts.TextToSpeech;
import android.util.Log;

import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URL;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.regex.Pattern;

/**
 * 闹钟级警报引擎（进程内单例，主线程调度）。
 *
 * 触发后立即：
 *  - 将 STREAM_ALARM 调到最大（记录并恢复原音量）；
 *  - MediaPlayer 以 USAGE_ALARM 循环播放 res/raw/alarm_sound.wav；
 *  - 循环震动；
 *  - 发送高优先级 + fullScreenIntent 通知拉起 AlarmActivity；
 *  - 可选：闪光灯闪烁、中文 TTS 播报（失败优雅降级）。
 * 用户点“我知道了”或 90 秒自动停止。
 */
public final class AlarmEngine {
    private static final String TAG = "ThermalAlert";
    public static final String PREFS = "thermal_alert";
    public static final String KEY_ACK_BASE_URL = "ack_base_url";
    public static final String DEFAULT_ACK_BASE_URL = "http://127.0.0.1:2587";
    /** 静音测试模式：默认 false；开启后只拉起全屏界面+通知+日志，不播放警报音/震动/闪光/TTS/改音量。 */
    public static final String KEY_SILENT_MODE = "silent_mode";

    public static final String ALARM_CHANNEL_ID = "alarm_alert";
    public static final String GUARD_CHANNEL_ID = "guard";
    public static final int ALARM_NOTIFICATION_ID = 2001;
    public static final long AUTO_STOP_MS = 90_000L;

    private static final String KEY_ORIG_VOLUME = "orig_alarm_volume";
    private static final String KEY_VOLUME_CHANGED = "volume_changed";
    /** 最近已确认的 alertId（带时间戳），防止延迟通知/intent 在用户确认后重新触发警报。 */
    private static final String KEY_RECENT_ACKED = "recent_acked_alerts";
    private static final long RECENT_ACKED_TTL_MS = 10 * 60 * 1000L;
    private static final Pattern ACK_ID_PATTERN = Pattern.compile("^[0-9a-fA-F]{8}$");

    private static AlarmEngine sInstance;

    /** 当前未确认的一条告警；同一时间可并列多条（例如多台热成像电脑同时告警）。 */
    public static final class AlertEntry {
        public final String title;
        public final String text;
        public final String alertId;
        public final String ackUrl;
        public final boolean test;

        AlertEntry(String title, String text, String alertId, String ackUrl, boolean test) {
            this.title = title == null ? "" : title;
            this.text = text == null ? "" : text;
            this.alertId = alertId == null ? "" : alertId;
            this.ackUrl = ackUrl == null ? "" : ackUrl;
            this.test = test;
        }
    }

    private final Context app;
    private final Handler main;
    private final List<AlertEntry> alerts = new ArrayList<AlertEntry>();
    private volatile boolean active = false;

    private String alertTitle = "";
    private String alertText = "";
    private String alertId = "";
    private String ackUrl = "";
    private boolean testAlarm = false;
    private boolean silentMode = false;
    private long startedElapsed = 0L;

    private MediaPlayer player;
    private Vibrator vibrator;
    private CameraManager cameraManager;
    private String torchCameraId;
    private boolean torchOn = false;
    private boolean torchRunning = false;
    private TextToSpeech tts;
    private PowerManager.WakeLock wakeLock;

    private final Runnable autoStopRunnable = new Runnable() {
        @Override
        public void run() {
            Log.i(TAG, "alarm auto stop after 90s");
            stopInternal("auto_90s", false, false);
        }
    };

    private final Runnable torchRunnable = new Runnable() {
        @Override
        public void run() {
            if (!active || !torchRunning) {
                return;
            }
            toggleTorch();
            main.postDelayed(this, 450L);
        }
    };

    private AlarmEngine(Context context) {
        this.app = context.getApplicationContext();
        this.main = new Handler(Looper.getMainLooper());
    }

    public static AlarmEngine get(Context context) {
        synchronized (AlarmEngine.class) {
            if (sInstance == null) {
                sInstance = new AlarmEngine(context);
            }
            return sInstance;
        }
    }

    public static void ensureChannels(Context context) {
        NotificationManager nm = context.getSystemService(NotificationManager.class);
        if (nm == null) {
            return;
        }
        NotificationChannel alarm = new NotificationChannel(
                ALARM_CHANNEL_ID, "热源未确认警报", NotificationManager.IMPORTANCE_HIGH);
        alarm.setDescription("未确认热源告警的全屏 / 闹钟级提醒");
        alarm.setSound(null, null);
        alarm.enableVibration(false);
        alarm.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
        try {
            alarm.setBypassDnd(true);
        } catch (Exception e) {
            Log.w(TAG, "setBypassDnd not allowed: " + e);
        }
        nm.createNotificationChannel(alarm);

        NotificationChannel guard = new NotificationChannel(
                GUARD_CHANNEL_ID, "热源警报守护服务", NotificationManager.IMPORTANCE_LOW);
        guard.setDescription("常驻守护前台服务通知（静默）");
        guard.setSound(null, null);
        guard.enableVibration(false);
        guard.setShowBadge(false);
        nm.createNotificationChannel(guard);
    }

    public boolean isActive() {
        return active;
    }

    /** 当前警报是否处于静音测试模式（仅用于界面/通知提示，不改变静音行为）。 */
    public boolean isSilentMode() {
        return silentMode;
    }

    /** 上次警报进程异常退出时恢复原闹钟音量；当前有活动警报时不处理。 */
    public void recoverStaleAlarmVolumeIfIdle() {
        try {
            if (active) {
                return;
            }
            SharedPreferences sp = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            if (!sp.getBoolean(KEY_VOLUME_CHANGED, false)) {
                return;
            }
            Log.w(TAG, "detected stale volume_changed flag with no active alarm; restoring original alarm volume");
            restoreAlarmVolume();
        } catch (Exception e) {
            Log.w(TAG, "recoverStaleAlarmVolumeIfIdle failed: " + e);
        }
    }

    public static void recoverStaleVolumeIfIdle(Context context) {
        get(context).recoverStaleAlarmVolumeIfIdle();
    }

    public int getAlertCount() {
        return alerts.size();
    }

    /** 主线程/Activity 取当前未确认告警快照。 */
    public List<AlertEntry> snapshotAlerts() {
        return new ArrayList<AlertEntry>(alerts);
    }

    public static List<AlertEntry> getActiveAlerts(Context context) {
        return get(context).snapshotAlerts();
    }

    public String getAlertText() {
        if (alerts.isEmpty()) {
            return alertText;
        }
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < alerts.size(); i++) {
            AlertEntry e = alerts.get(i);
            if (i > 0) {
                sb.append("\n\n");
            }
            if (!e.title.isEmpty()) {
                sb.append(e.title).append('\n');
            }
            sb.append(e.text);
        }
        return sb.toString();
    }

    public String getAlertId() {
        if (!alerts.isEmpty()) {
            return alerts.get(alerts.size() - 1).alertId;
        }
        return alertId;
    }

    /** 任意线程调用：触发一次闹钟级警报。 */
    public static void trigger(final Context context, final String title, final String text,
                               final String alertId, final String ackUrl, final boolean test) {
        final AlarmEngine engine = get(context);
        engine.main.post(new Runnable() {
            @Override
            public void run() {
                engine.startAlarm(title, text, alertId, ackUrl, test);
            }
        });
    }

    /** 用户确认（“我知道了（全部确认）” / 通知动作 / 停止按钮）：停止并向当前全部告警回发 ack。 */
    public static void acknowledge(final Context context, final String reason) {
        final AlarmEngine engine = get(context);
        engine.main.post(new Runnable() {
            @Override
            public void run() {
                List<AlertEntry> items = new ArrayList<AlertEntry>(engine.alerts);
                boolean wasActive = engine.active;
                engine.stopInternal(reason, true, false);
                if (wasActive) {
                    for (AlertEntry e : items) {
                        if (!e.test && !e.alertId.isEmpty()) {
                            engine.recordAcknowledged(e.alertId);
                            engine.postAck(e.alertId, e.ackUrl);
                        }
                    }
                }
            }
        });
    }

    /**
     * fallback 模式（引擎已停止，但残留通知/界面仍可打开）下回发单条确认。
     * 返回是否已接受并开始发送；alertId 非法或确认地址不在白名单内时返回 false。
     */
    public static boolean postFallbackAck(Context context, String alertId, String ackUrl) {
        String id = alertId == null ? "" : alertId.trim();
        if (!ACK_ID_PATTERN.matcher(id).matches()) {
            Log.w(TAG, "fallback ack skipped: invalid alert_id=" + id);
            return false;
        }
        AlarmEngine engine = get(context);
        boolean started = engine.postAck(id, ackUrl);
        if (started) {
            engine.recordAcknowledged(id);
        }
        return started;
    }

    /** 不发送 ack 的静默停止（例如 90 秒自动停止）。 */
    public static void stopSilently(final Context context, final String reason) {
        final AlarmEngine engine = get(context);
        engine.main.post(new Runnable() {
            @Override
            public void run() {
                engine.stopInternal(reason, false, false);
            }
        });
    }

    private static final String ACKED_SEP = "\u001f";

    private void recordAcknowledged(String alertId) {
        String id = alertId == null ? "" : alertId.trim();
        if (id.isEmpty()) {
            return;
        }
        try {
            SharedPreferences sp = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            long now = System.currentTimeMillis();
            Set<String> kept = new HashSet<String>();
            Set<String> old = sp.getStringSet(KEY_RECENT_ACKED, new HashSet<String>());
            for (String item : old) {
                if (item == null) {
                    continue;
                }
                int sep = item.indexOf(ACKED_SEP);
                if (sep <= 0) {
                    continue;
                }
                long t;
                try {
                    t = Long.parseLong(item.substring(0, sep));
                } catch (NumberFormatException e) {
                    continue;
                }
                if (now - t < RECENT_ACKED_TTL_MS) {
                    kept.add(item);
                }
            }
            kept.add(now + ACKED_SEP + id.toLowerCase(Locale.US));
            sp.edit().putStringSet(KEY_RECENT_ACKED, kept).apply();
        } catch (Exception e) {
            Log.w(TAG, "recordAcknowledged failed: " + e);
        }
    }

    private boolean isRecentlyAcked(String alertId) {
        String id = alertId == null ? "" : alertId.trim().toLowerCase(Locale.US);
        if (id.isEmpty()) {
            return false;
        }
        try {
            SharedPreferences sp = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            long now = System.currentTimeMillis();
            boolean hit = false;
            Set<String> kept = new HashSet<String>();
            Set<String> old = sp.getStringSet(KEY_RECENT_ACKED, new HashSet<String>());
            for (String item : old) {
                if (item == null) {
                    continue;
                }
                int sep = item.indexOf(ACKED_SEP);
                if (sep <= 0) {
                    continue;
                }
                long t;
                try {
                    t = Long.parseLong(item.substring(0, sep));
                } catch (NumberFormatException e) {
                    continue;
                }
                if (now - t >= RECENT_ACKED_TTL_MS) {
                    continue;
                }
                kept.add(item);
                if (id.equals(item.substring(sep + 1))) {
                    hit = true;
                }
            }
            if (kept.size() != old.size()) {
                sp.edit().putStringSet(KEY_RECENT_ACKED, kept).apply();
            }
            return hit;
        } catch (Exception e) {
            Log.w(TAG, "isRecentlyAcked failed: " + e);
            return false;
        }
    }

    private void startAlarm(String title, String text, String id, String url, boolean test) {
        String cleanTitle = title == null ? "" : title;
        String cleanText = text == null ? "" : text;
        String cleanId = id == null ? "" : id.trim();
        String cleanUrl = url == null ? "" : url.trim();

        if (!cleanId.isEmpty()) {
            for (AlertEntry e : alerts) {
                if (!e.test && cleanId.equals(e.alertId)) {
                    Log.i(TAG, "duplicate trigger ignored for active alert_id=" + cleanId);
                    return;
                }
            }
            if (!test && isRecentlyAcked(cleanId)) {
                Log.i(TAG, "delayed trigger ignored: alert_id recently acknowledged=" + cleanId);
                return;
            }
        }
        if (test) {
            if (active) {
                Log.i(TAG, "test trigger ignored while alarm active");
                return;
            }
        } else if (active && alerts.size() == 1 && alerts.get(0).test) {
            stopInternal("replace_test", false, false);
        }

        boolean first = !active;
        alerts.add(new AlertEntry(cleanTitle, cleanText, cleanId, cleanUrl, test));
        alertTitle = cleanTitle;
        alertText = cleanText;
        alertId = cleanId;
        ackUrl = cleanUrl;
        testAlarm = test;

        if (first) {
            silentMode = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                    .getBoolean(KEY_SILENT_MODE, false);
            startedElapsed = SystemClock.elapsedRealtime();
            active = true;
            Log.i(TAG, "=== ALARM START === test=" + test + " silent=" + silentMode
                    + " alert_id=" + cleanId + " ackUrl=" + cleanUrl
                    + " title=" + cleanTitle + " count=" + alerts.size());
            Log.i(TAG, "alarm text=" + cleanText.replace('\n', '|'));

            acquireWakeLock();
            if (silentMode) {
                // 静音测试模式：不改系统音量、不播放音频/震动/闪光/语音，仅全屏界面+通知+日志。
                Log.i(TAG, "SILENT TEST MODE: skip volume/audio/vibration/torch/tts");
            } else {
                raiseAlarmVolume();
                startAudio();
                startVibration();
                startTorch();
                startTts();
            }
        } else {
            Log.i(TAG, "=== ALARM ADD === test=" + test + " silent=" + silentMode
                    + " alert_id=" + cleanId + " ackUrl=" + cleanUrl
                    + " title=" + cleanTitle + " count=" + alerts.size());
            Log.i(TAG, "alarm text=" + cleanText.replace('\n', '|'));
            acquireWakeLock();
        }
        postAlarmNotification();
        // 第二条加入时，从最新一条重新计算 90 秒自动停止。
        main.removeCallbacks(autoStopRunnable);
        main.postDelayed(autoStopRunnable, AUTO_STOP_MS);
    }

    private void stopInternal(String reason, boolean userAck, boolean fromRestart) {
        if (!active && alerts.isEmpty()) {
            return;
        }
        active = false;
        long duration = SystemClock.elapsedRealtime() - startedElapsed;
        StringBuilder ids = new StringBuilder();
        for (AlertEntry e : alerts) {
            if (ids.length() > 0) {
                ids.append(',');
            }
            ids.append(e.alertId);
        }
        Log.i(TAG, "=== ALARM STOP === reason=" + reason + " userAck=" + userAck
                + " silent=" + silentMode + " durationMs=" + duration
                + " count=" + alerts.size() + " alert_ids=" + ids);
        main.removeCallbacks(autoStopRunnable);
        main.removeCallbacks(torchRunnable);
        stopTorch();
        stopVibration();
        stopAudio();
        stopTts();
        restoreAlarmVolume();
        cancelAlarmNotification();
        releaseWakeLock();
        alerts.clear();
        alertTitle = "";
        alertText = "";
        alertId = "";
        ackUrl = "";
        testAlarm = false;
        silentMode = false;
    }

    // ---------------- audio / volume ----------------

    private void raiseAlarmVolume() {
        try {
            AudioManager am = app.getSystemService(AudioManager.class);
            if (am == null) {
                return;
            }
            SharedPreferences sp = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            if (!sp.getBoolean(KEY_VOLUME_CHANGED, false)) {
                int current = am.getStreamVolume(AudioManager.STREAM_ALARM);
                sp.edit().putInt(KEY_ORIG_VOLUME, current).putBoolean(KEY_VOLUME_CHANGED, true).apply();
                Log.i(TAG, "saved original alarm volume=" + current);
            }
            int max = am.getStreamMaxVolume(AudioManager.STREAM_ALARM);
            try {
                am.setStreamVolume(AudioManager.STREAM_ALARM, max, 0);
            } catch (SecurityException se) {
                Log.w(TAG, "setStreamVolume STREAM_ALARM denied: " + se);
            }
            Log.i(TAG, "alarm stream volume now=" + am.getStreamVolume(AudioManager.STREAM_ALARM) + "/" + max);
        } catch (Exception e) {
            Log.w(TAG, "raiseAlarmVolume failed: " + e);
        }
    }

    private void restoreAlarmVolume() {
        try {
            SharedPreferences sp = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            if (sp.getBoolean(KEY_VOLUME_CHANGED, false)) {
                int orig = sp.getInt(KEY_ORIG_VOLUME, -1);
                AudioManager am = app.getSystemService(AudioManager.class);
                if (am != null && orig >= 0 && orig <= am.getStreamMaxVolume(AudioManager.STREAM_ALARM)) {
                    try {
                        am.setStreamVolume(AudioManager.STREAM_ALARM, orig, 0);
                        Log.i(TAG, "restored alarm volume=" + orig);
                    } catch (SecurityException se) {
                        Log.w(TAG, "restore stream volume denied: " + se);
                    }
                }
                sp.edit().remove(KEY_ORIG_VOLUME).remove(KEY_VOLUME_CHANGED).apply();
            }
        } catch (Exception e) {
            Log.w(TAG, "restoreAlarmVolume failed: " + e);
        }
    }

    private void startAudio() {
        try {
            releasePlayer();
            player = new MediaPlayer();
            player.setAudioAttributes(new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_ALARM)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                    .build());
            player.setDataSource(app, Uri.parse("android.resource://" + app.getPackageName() + "/" + R.raw.alarm_sound));
            player.setLooping(true);
            player.setVolume(1.0f, 1.0f);
            player.prepare();
            player.start();
            Log.i(TAG, "alarm audio started (USAGE_ALARM loop)");
        } catch (Exception e) {
            Log.e(TAG, "alarm audio start failed: " + e);
            releasePlayer();
        }
    }

    private void stopAudio() {
        try {
            if (player != null) {
                if (player.isPlaying()) {
                    player.stop();
                }
                player.release();
                Log.i(TAG, "alarm audio stopped");
            }
        } catch (Exception e) {
            Log.w(TAG, "stop audio: " + e);
        }
        player = null;
    }

    private void releasePlayer() {
        try {
            if (player != null) {
                player.release();
            }
        } catch (Exception ignored) {
        }
        player = null;
    }

    // ---------------- vibration ----------------

    private void startVibration() {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                VibratorManager vm = (VibratorManager) app.getSystemService(Context.VIBRATOR_MANAGER_SERVICE);
                vibrator = vm != null ? vm.getDefaultVibrator() : null;
            } else {
                vibrator = (Vibrator) app.getSystemService(Context.VIBRATOR_SERVICE);
            }
            if (vibrator == null || !vibrator.hasVibrator()) {
                Log.i(TAG, "no vibrator available");
                return;
            }
            long[] pattern = {0L, 800L, 400L};
            vibrator.vibrate(VibrationEffect.createWaveform(pattern, 0));
            Log.i(TAG, "vibration waveform started");
        } catch (Exception e) {
            Log.w(TAG, "vibration failed: " + e);
        }
    }

    private void stopVibration() {
        try {
            if (vibrator != null) {
                vibrator.cancel();
            }
        } catch (Exception ignored) {
        }
        vibrator = null;
    }

    // ---------------- torch ----------------

    private void startTorch() {
        try {
            if (app.checkSelfPermission(Manifest.permission.CAMERA)
                    != PackageManager.PERMISSION_GRANTED) {
                Log.w(TAG, "torch skipped: CAMERA permission not granted (请到 App 主界面授予相机权限)");
                return;
            }
            cameraManager = (CameraManager) app.getSystemService(Context.CAMERA_SERVICE);
            if (cameraManager == null) {
                return;
            }
            for (String id : cameraManager.getCameraIdList()) {
                Boolean hasFlash = cameraManager.getCameraCharacteristics(id)
                        .get(CameraCharacteristics.FLASH_INFO_AVAILABLE);
                if (Boolean.TRUE.equals(hasFlash)) {
                    torchCameraId = id;
                    break;
                }
            }
            if (torchCameraId == null) {
                Log.i(TAG, "no flashlight camera available");
                return;
            }
            torchRunning = true;
            torchOn = false;
            main.post(torchRunnable);
            Log.i(TAG, "torch blink started camera=" + torchCameraId);
        } catch (Exception e) {
            torchRunning = false;
            Log.w(TAG, "torch start failed (graceful skip): " + e);
        }
    }

    private void toggleTorch() {
        if (torchCameraId == null || cameraManager == null) {
            return;
        }
        boolean next = !torchOn;
        try {
            cameraManager.setTorchMode(torchCameraId, next);
            torchOn = next;
        } catch (Exception e) {
            torchRunning = false;
            torchOn = false;
            Log.w(TAG, "torch toggle failed (graceful skip): " + e);
        }
    }

    private void stopTorch() {
        torchRunning = false;
        if (torchCameraId != null && cameraManager != null) {
            try {
                cameraManager.setTorchMode(torchCameraId, false);
            } catch (Exception ignored) {
            }
        }
        torchCameraId = null;
        torchOn = false;
    }

    // ---------------- TTS ----------------

    private void startTts() {
        try {
            tts = new TextToSpeech(app, new TextToSpeech.OnInitListener() {
                @Override
                public void onInit(int status) {
                    if (status != TextToSpeech.SUCCESS || tts == null) {
                        Log.w(TAG, "TTS init failed status=" + status);
                        return;
                    }
                    int r = tts.setLanguage(Locale.SIMPLIFIED_CHINESE);
                    if (r == TextToSpeech.LANG_MISSING_DATA || r == TextToSpeech.LANG_NOT_SUPPORTED) {
                        Log.w(TAG, "TTS Chinese voice not supported result=" + r + " (skip)");
                        return;
                    }
                    try {
                        tts.setAudioAttributes(new AudioAttributes.Builder()
                                .setUsage(AudioAttributes.USAGE_ALARM)
                                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                                .build());
                    } catch (Exception e) {
                        Log.w(TAG, "TTS setAudioAttributes: " + e);
                    }
                    if (!active) {
                        return;
                    }
                    int res = tts.speak("热成像发现热源，请立即查看", TextToSpeech.QUEUE_FLUSH, null, "thermal_alert_tts");
                    Log.i(TAG, "TTS speak queued result=" + res);
                }
            });
        } catch (Exception e) {
            Log.w(TAG, "TTS unavailable (graceful skip): " + e);
        }
    }

    private void stopTts() {
        try {
            if (tts != null) {
                tts.stop();
                tts.shutdown();
            }
        } catch (Exception ignored) {
        }
        tts = null;
    }

    // ---------------- wakelock ----------------

    private void acquireWakeLock() {
        try {
            if (wakeLock != null && wakeLock.isHeld()) {
                wakeLock.acquire(AUTO_STOP_MS + 10_000L);
                return;
            }
            PowerManager pm = app.getSystemService(PowerManager.class);
            if (pm != null) {
                wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "ThermalAlert:alarm");
                wakeLock.setReferenceCounted(false);
                wakeLock.acquire(AUTO_STOP_MS + 10_000L);
                Log.i(TAG, "wake lock acquired");
            }
        } catch (Exception e) {
            Log.w(TAG, "wake lock failed: " + e);
        }
    }

    private void releaseWakeLock() {
        try {
            if (wakeLock != null && wakeLock.isHeld()) {
                wakeLock.release();
            }
        } catch (Exception ignored) {
        }
        wakeLock = null;
    }

    // ---------------- notification ----------------

    private void postAlarmNotification() {
        try {
            ensureChannels(app);
            List<AlertEntry> items = new ArrayList<AlertEntry>(alerts);
            AlertEntry latest = items.isEmpty() ? null : items.get(items.size() - 1);
            Intent fullIntent = new Intent(app, AlarmActivity.class)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK
                            | Intent.FLAG_ACTIVITY_CLEAR_TOP
                            | Intent.FLAG_ACTIVITY_SINGLE_TOP)
                    .putExtra("title", latest == null ? alertTitle : latest.title)
                    .putExtra("text", latest == null ? alertText : latest.text)
                    .putExtra("alert_id", latest == null ? alertId : latest.alertId)
                    .putExtra("ack_url", latest == null ? ackUrl : latest.ackUrl)
                    .putExtra("test", latest != null && latest.test);
            int piFlags = PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE;
            PendingIntent fullPi = PendingIntent.getActivity(app, 2011, fullIntent, piFlags);

            Intent stopIntent = new Intent(app, AlarmActionReceiver.class)
                    .setAction(AlarmActionReceiver.ACTION_STOP);
            PendingIntent stopPi = PendingIntent.getBroadcast(app, 2012, stopIntent, piFlags);

            StringBuilder big = new StringBuilder();
            for (int i = 0; i < items.size(); i++) {
                AlertEntry e = items.get(i);
                if (i > 0) {
                    big.append("\n\n");
                }
                if (!e.title.isEmpty()) {
                    big.append(e.title).append('\n');
                }
                big.append(e.text);
            }
            if (big.length() == 0) {
                big.append("热成像发现热源，请立即查看");
            }
            String summary = big.toString();
            if (silentMode) {
                summary = "静音测试模式已开启（不响铃/不震动/不闪光）\n" + summary;
            }
            String ntitle;
            if (items.size() > 1) {
                ntitle = "热源告警·未确认（" + items.size() + "条）";
            } else if (items.size() == 1 && items.get(0).test) {
                ntitle = "测试警报";
            } else {
                ntitle = "热源告警·未确认";
            }
            if (silentMode) {
                ntitle = ntitle + "（静音测试）";
            }
            Notification.Builder b = new Notification.Builder(app, ALARM_CHANNEL_ID)
                    .setSmallIcon(android.R.drawable.stat_sys_warning)
                    .setContentTitle(ntitle)
                    .setContentText(summary)
                    .setStyle(new Notification.BigTextStyle().bigText(summary))
                    .setPriority(Notification.PRIORITY_MAX)
                    .setCategory(Notification.CATEGORY_ALARM)
                    .setVisibility(Notification.VISIBILITY_PUBLIC)
                    .setOngoing(true)
                    .setAutoCancel(false)
                    .setShowWhen(true)
                    .setWhen(System.currentTimeMillis())
                    .setFullScreenIntent(fullPi, true)
                    .setContentIntent(fullPi)
                    .addAction(0, "我知道了（全部确认）", stopPi);

            NotificationManager nm = app.getSystemService(NotificationManager.class);
            if (nm != null) {
                try {
                    nm.notify(ALARM_NOTIFICATION_ID, b.build());
                    Log.i(TAG, "alarm notification posted (fullScreenIntent) count=" + items.size());
                } catch (SecurityException se) {
                    Log.w(TAG, "notify denied (POST_NOTIFICATIONS?): " + se);
                }
            }
            // 部分场景 fullScreenIntent 只显示 heads-up；再尝试直接拉起 AlarmActivity（失败不影响音频）。
            try {
                app.startActivity(fullIntent);
                Log.i(TAG, "direct AlarmActivity start attempted");
            } catch (Exception e) {
                Log.w(TAG, "direct AlarmActivity start failed: " + e);
            }
        } catch (Exception e) {
            Log.e(TAG, "postAlarmNotification failed: " + e);
        }
    }

    private void cancelAlarmNotification() {
        try {
            NotificationManager nm = app.getSystemService(NotificationManager.class);
            if (nm != null) {
                nm.cancel(ALARM_NOTIFICATION_ID);
            }
        } catch (Exception ignored) {
        }
    }

    // ---------------- ack post ----------------

    private String fallbackAckBase() {
        String base = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
                .getString(KEY_ACK_BASE_URL, DEFAULT_ACK_BASE_URL);
        if (base == null) {
            base = DEFAULT_ACK_BASE_URL;
        }
        base = base.trim();
        while (base.endsWith("/")) {
            base = base.substring(0, base.length() - 1);
        }
        return base;
    }

    private static String hostOfUrl(String url) {
        if (url == null || url.trim().isEmpty()) {
            return "";
        }
        try {
            return normalizeHost(new URL(url.trim()).getHost());
        } catch (Exception e) {
            return "";
        }
    }

    private static String normalizeHost(String host) {
        if (host == null) {
            return "";
        }
        String h = host.trim();
        if (h.startsWith("[") && h.endsWith("]") && h.length() > 2) {
            h = h.substring(1, h.length() - 1);
        }
        int zone = h.indexOf('%');
        if (zone >= 0) {
            h = h.substring(0, zone);
        }
        return h.toLowerCase(Locale.US);
    }

    private boolean isAllowedAckTargetForPost(String candidate) {
        try {
            URL u = new URL(candidate);
            String scheme = u.getProtocol();
            if (!"http".equalsIgnoreCase(scheme) && !"https".equalsIgnoreCase(scheme)) {
                return false;
            }
            String host = normalizeHost(u.getHost());
            if (host.isEmpty()) {
                return false;
            }
            if (isLoopbackOrPrivateHost(host)) {
                return true;
            }
            String fallbackHost = hostOfUrl(fallbackAckBase());
            return !fallbackHost.isEmpty() && fallbackHost.equals(host);
        } catch (Exception e) {
            return false;
        }
    }

    private static boolean isLoopbackOrPrivateHost(String host) {
        if ("localhost".equals(host)) {
            return true;
        }
        if (host.indexOf(':') >= 0) {
            return isPrivateOrLocalIpv6(host);
        }
        return isPrivateOrLocalIpv4(host);
    }

    private static boolean isPrivateOrLocalIpv4(int a, int b, int c, int d) {
        // 127.0.0.0/8 loopback
        if (a == 127) {
            return true;
        }
        // 10.0.0.0/8
        if (a == 10) {
            return true;
        }
        // 172.16.0.0/12
        if (a == 172 && b >= 16 && b <= 31) {
            return true;
        }
        // 192.168.0.0/16
        if (a == 192 && b == 168) {
            return true;
        }
        // 169.254.0.0/16 link-local
        if (a == 169 && b == 254) {
            return true;
        }
        return false;
    }

    private static boolean isPrivateOrLocalIpv4(String host) {
        String[] parts = host.split("\\.", -1);
        if (parts.length != 4) {
            return false;
        }
        int[] b = new int[4];
        for (int i = 0; i < 4; i++) {
            String p = parts[i];
            if (p.isEmpty() || p.length() > 3) {
                return false;
            }
            int v = 0;
            for (int j = 0; j < p.length(); j++) {
                char ch = p.charAt(j);
                if (ch < '0' || ch > '9') {
                    return false;
                }
                v = v * 10 + (ch - '0');
            }
            if (v > 255) {
                return false;
            }
            b[i] = v;
        }
        return isPrivateOrLocalIpv4(b[0], b[1], b[2], b[3]);
    }

    private static boolean isPrivateOrLocalIpv6(String host) {
        for (int i = 0; i < host.length(); i++) {
            char ch = host.charAt(i);
            boolean ok = (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f')
                    || ch == ':' || ch == '.';
            if (!ok) {
                return false;
            }
        }
        try {
            byte[] addr = InetAddress.getByName(host).getAddress();
            if (addr == null) {
                return false;
            }
            if (addr.length == 4) {
                return isPrivateOrLocalIpv4(addr[0] & 0xff, addr[1] & 0xff,
                        addr[2] & 0xff, addr[3] & 0xff);
            }
            if (addr.length != 16) {
                return false;
            }
            int b0 = addr[0] & 0xff;
            int b1 = addr[1] & 0xff;
            // ::1 loopback
            boolean zeroPrefix = true;
            for (int i = 0; i < 15; i++) {
                if (addr[i] != 0) {
                    zeroPrefix = false;
                    break;
                }
            }
            if (zeroPrefix && (addr[15] & 0xff) == 1) {
                return true;
            }
            // fc00::/7 unique local（IPv6 私有地址）
            if ((b0 & 0xfe) == 0xfc) {
                return true;
            }
            // fe80::/10 link-local
            if (b0 == 0xfe && (b1 & 0xc0) == 0x80) {
                return true;
            }
            // ::ffff:a.b.c.d IPv4-mapped
            boolean mapped = true;
            for (int i = 0; i < 10; i++) {
                if (addr[i] != 0) {
                    mapped = false;
                    break;
                }
            }
            if (mapped && (addr[10] & 0xff) == 0xff && (addr[11] & 0xff) == 0xff) {
                return isPrivateOrLocalIpv4(addr[12] & 0xff, addr[13] & 0xff,
                        addr[14] & 0xff, addr[15] & 0xff);
            }
            return false;
        } catch (Exception e) {
            return false;
        }
    }

    /**
     * POST /ack/<id> 到升级通知里的确认地址或兜底地址。
     * 后台线程最多尝试 3 次（短间隔），不阻塞主线程；返回 false 表示目标地址被拒绝。
     */
    private boolean postAck(final String id, String url) {
        final String target;
        if (url != null && !url.trim().isEmpty()) {
            target = url.trim();
        } else {
            target = fallbackAckBase() + "/ack/" + id;
        }
        if (!target.startsWith("http://") && !target.startsWith("https://")) {
            Log.w(TAG, "ack url invalid, skip: " + target);
            return false;
        }
        if (!isAllowedAckTargetForPost(target)) {
            Log.w(TAG, "ack url rejected by policy (allow loopback/RFC1918/link-local/fallback host only): " + target);
            return false;
        }
        Log.i(TAG, "posting ack id=" + id + " url=" + target);
        Thread t = new Thread(new Runnable() {
            @Override
            public void run() {
                final int maxAttempts = 3;
                for (int attempt = 1; attempt <= maxAttempts; attempt++) {
                    HttpURLConnection conn = null;
                    boolean retry;
                    try {
                        URL u = new URL(target);
                        conn = (HttpURLConnection) u.openConnection();
                        conn.setConnectTimeout(3000);
                        conn.setReadTimeout(3000);
                        conn.setRequestMethod("POST");
                        conn.setDoOutput(true);
                        conn.setFixedLengthStreamingMode(0);
                        conn.setInstanceFollowRedirects(false);
                        OutputStream os = conn.getOutputStream();
                        os.close();
                        int code = conn.getResponseCode();
                        if (code >= 200 && code < 300) {
                            Log.i(TAG, "ack POST " + target + " -> HTTP " + code
                                    + " (attempt " + attempt + "/" + maxAttempts + ")");
                            return;
                        }
                        Log.w(TAG, "ack POST " + target + " -> HTTP " + code
                                + " (attempt " + attempt + "/" + maxAttempts + ")");
                        retry = attempt < maxAttempts;
                    } catch (Exception e) {
                        Log.w(TAG, "ack POST failed url=" + target + " attempt=" + attempt
                                + "/" + maxAttempts + " err=" + e);
                        retry = attempt < maxAttempts;
                    } finally {
                        if (conn != null) {
                            conn.disconnect();
                        }
                    }
                    if (retry) {
                        try {
                            Thread.sleep(700L);
                        } catch (InterruptedException ie) {
                            Thread.currentThread().interrupt();
                            Log.w(TAG, "ack retry interrupted url=" + target);
                            return;
                        }
                    }
                }
                Log.e(TAG, "ack POST giving up after " + maxAttempts + " attempts: " + target);
            }
        }, "thermal-ack");
        // 非守护线程：进程若即将退出也尽量把确认发完；仍在后台线程执行，不阻塞主线程。
        t.setDaemon(false);
        t.start();
        return true;
    }
}
