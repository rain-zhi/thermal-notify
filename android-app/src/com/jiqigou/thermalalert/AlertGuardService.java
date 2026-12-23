package com.jiqigou.thermalalert;

import android.app.Notification;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.util.Log;

/**
 * 常驻守护前台服务（foregroundServiceType=mediaPlayback）。
 *
 * 打开 App 时由 MainActivity 启动，保持进程存活并拥有后台播放音频的前台服务身份；
 * 收到升级通知时 AlertListenerService 也会尝试把触发意图交给它（失败则直接在
 * listener 进程内调用 AlarmEngine 播放，保证声音仍会响）。
 */
public class AlertGuardService extends Service {
    private static final String TAG = "ThermalAlert";
    public static final String ACTION_START = "com.jiqigou.thermalalert.action.START_GUARD";
    public static final String ACTION_TRIGGER = "com.jiqigou.thermalalert.action.TRIGGER_ALARM";
    public static final String ACTION_ACK = "com.jiqigou.thermalalert.action.ACK";
    public static final String ACTION_STOP_GUARD = "com.jiqigou.thermalalert.action.STOP_GUARD";
    public static final int GUARD_NOTIFICATION_ID = 2000;

    public static volatile boolean running = false;

    @Override
    public void onCreate() {
        super.onCreate();
        running = true;
        AlarmEngine.ensureChannels(this);
        Log.i(TAG, "guard service created");
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        Notification n = buildGuardNotification();
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(GUARD_NOTIFICATION_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK);
        } else {
            startForeground(GUARD_NOTIFICATION_ID, n);
        }
        String action = intent != null && intent.getAction() != null ? intent.getAction() : ACTION_START;
        Log.i(TAG, "guard onStartCommand action=" + action);
        if (ACTION_TRIGGER.equals(action) && intent != null) {
            String title = intent.getStringExtra("title");
            String text = intent.getStringExtra("text");
            String alertId = intent.getStringExtra("alert_id");
            String ackUrl = intent.getStringExtra("ack_url");
            AlarmEngine.trigger(this, title, text, alertId, ackUrl, false);
        } else if (ACTION_ACK.equals(action)) {
            AlarmEngine.acknowledge(this, "guard_service_ack");
        } else if (ACTION_STOP_GUARD.equals(action)) {
            Log.i(TAG, "stopping guard service by request");
            stopForeground(STOP_FOREGROUND_REMOVE);
            stopSelf();
            return START_NOT_STICKY;
        }
        return START_STICKY;
    }

    private Notification buildGuardNotification() {
        Intent main = new Intent(this, MainActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent pi = PendingIntent.getActivity(this, 2021, main,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder b = new Notification.Builder(this, AlarmEngine.GUARD_CHANNEL_ID)
                .setSmallIcon(android.R.drawable.stat_sys_warning)
                .setContentTitle("热源警报守护中")
                .setContentText("正在监听未确认的热源告警")
                .setContentIntent(pi)
                .setOngoing(true)
                .setAutoCancel(false)
                .setPriority(Notification.PRIORITY_MIN);
        return b.build();
    }

    @Override
    public void onDestroy() {
        running = false;
        Log.i(TAG, "guard service destroyed");
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}