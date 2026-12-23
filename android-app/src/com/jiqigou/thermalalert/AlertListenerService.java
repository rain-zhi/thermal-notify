package com.jiqigou.thermalalert;

import android.app.Notification;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Build;
import android.os.Bundle;
import android.service.notification.NotificationListenerService;
import android.service.notification.StatusBarNotification;
import android.util.Log;

import java.util.HashSet;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * 监听 ntfy (io.heckel.ntfy) 通知；只有标题含固定升级标记“未确认”时才触发闹钟级警报。
 * 普通第一次热源告警标题为“发现热源 · ...”，不会触发。
 */
public class AlertListenerService extends NotificationListenerService {
    private static final String TAG = "ThermalAlert";
    private static final String NTFY_PACKAGE = "io.heckel.ntfy";
    private static final String TRIGGER_KEYWORD = "未确认";
    private static final Pattern ID_PATTERN = Pattern.compile("告警编号[：:]\\s*([0-9a-fA-F]{8})");
    private static final Pattern ACK_URL_PATTERN = Pattern.compile("确认地址[：:]\\s*(https?://\\S+)");
    private static final long DEDUP_WINDOW_MS = 10 * 60 * 1000L;
    /** 无 alertId 的通知只能按 title+text 去重，使用短时间窗口避免长时间误抑制重复告警。 */
    private static final long DEDUP_WINDOW_NO_ID_MS = 30 * 1000L;
    private static final String KEY_RECENT_TRIGGERS = "recent_trigger_records";

    @Override
    public void onCreate() {
        super.onCreate();
        // 监听服务常由系统在开机/重连时拉起：若上次进程异常退出留下音量标记，空闲时补恢复。
        AlarmEngine.recoverStaleVolumeIfIdle(this);
    }

    @Override
    public void onListenerConnected() {
        super.onListenerConnected();
        Log.i(TAG, "NotificationListener connected package=" + NTFY_PACKAGE
                + " triggerKeyword=" + TRIGGER_KEYWORD);
    }

    @Override
    public void onNotificationPosted(StatusBarNotification sbn) {
        try {
            handleNotification(sbn);
        } catch (Exception e) {
            Log.e(TAG, "handleNotification failed", e);
        }
    }

    @Override
    public void onNotificationRemoved(StatusBarNotification sbn) {
        // no-op
    }

    private void handleNotification(StatusBarNotification sbn) {
        if (sbn == null) {
            return;
        }
        String pkg = sbn.getPackageName();
        if (!NTFY_PACKAGE.equals(pkg)) {
            return;
        }
        Notification n = sbn.getNotification();
        if (n == null) {
            return;
        }
        Bundle extras = n.extras;
        if (extras == null) {
            return;
        }
        String title = charSequenceToString(extras.getCharSequence(Notification.EXTRA_TITLE));
        String titleBig = charSequenceToString(extras.getCharSequence(Notification.EXTRA_TITLE_BIG));
        String text = charSequenceToString(extras.getCharSequence(Notification.EXTRA_TEXT));
        String bigText = charSequenceToString(extras.getCharSequence(Notification.EXTRA_BIG_TEXT));
        String subText = charSequenceToString(extras.getCharSequence(Notification.EXTRA_SUB_TEXT));
        CharSequence tickerCs = n.tickerText;
        String ticker = charSequenceToString(tickerCs);

        boolean triggerTitle = title.contains(TRIGGER_KEYWORD) || titleBig.contains(TRIGGER_KEYWORD);
        if (!triggerTitle) {
            Log.i(TAG, "ntfy notification ignored (no '" + TRIGGER_KEYWORD + "' in title): " + title);
            return;
        }

        StringBuilder body = new StringBuilder();
        appendUnique(body, text);
        appendUnique(body, bigText);
        appendUnique(body, subText);
        appendUnique(body, ticker);
        String fullText = body.toString();

        String alertId = matchGroup(ID_PATTERN, fullText);
        String ackUrl = matchGroup(ACK_URL_PATTERN, fullText);
        if (ackUrl != null) {
            ackUrl = trimTrailingPunctuation(ackUrl);
        }

        String key;
        long windowMs;
        String displayTitle = !title.isEmpty() ? title : titleBig;
        if (alertId != null && !alertId.isEmpty()) {
            key = alertId;
            windowMs = DEDUP_WINDOW_MS;
        } else {
            key = displayTitle + "|" + fullText;
            windowMs = DEDUP_WINDOW_NO_ID_MS;
        }
        long now = System.currentTimeMillis();
        SharedPreferences sp = getSharedPreferences(AlarmEngine.PREFS, MODE_PRIVATE);
        if (isDuplicateTrigger(sp, key, now, windowMs)) {
            Log.i(TAG, "duplicate escalation ignored key=" + key);
            return;
        }
        sp.edit().putString("last_trigger_key", key).putLong("last_trigger_time", now).apply();

        Log.i(TAG, "=== ESCALATION DETECTED === title=" + displayTitle
                + " alert_id=" + alertId + " ackUrl=" + ackUrl);
        Log.i(TAG, "escalation body=" + fullText.replace('\n', '|'));

        // 唯一触发路径：在监听服务进程内直接触发警报（即使前台服务启动受限，声音/震动/通知仍会执行）。
        AlarmEngine.trigger(getApplicationContext(), displayTitle, fullText, alertId, ackUrl, false);

        // 仅尽力确保守护前台服务处于运行状态（保活）；不再通过 ACTION_TRIGGER 二次触发警报。
        try {
            Intent i = new Intent(this, AlertGuardService.class)
                    .setAction(AlertGuardService.ACTION_START);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                startForegroundService(i);
            } else {
                startService(i);
            }
            Log.i(TAG, "guard service keepalive start requested");
        } catch (Exception e) {
            Log.w(TAG, "guard service start failed (direct engine trigger already done): " + e);
        }
    }

    /** 记录最近已触发的告警 key（支持两条告警交错到达，不会互相顶掉去重）。 */
    private boolean isDuplicateTrigger(SharedPreferences sp, String key, long now, long windowMs) {
        Set<String> old = sp.getStringSet(KEY_RECENT_TRIGGERS, new HashSet<String>());
        Set<String> kept = new HashSet<String>();
        String safeKey = key == null ? "" : key.replace("\u001f", " ");
        boolean duplicate = false;
        for (String item : old) {
            if (item == null) {
                continue;
            }
            int sep = item.indexOf('\u001f');
            if (sep <= 0) {
                continue;
            }
            long t;
            try {
                t = Long.parseLong(item.substring(0, sep));
            } catch (NumberFormatException e) {
                continue;
            }
            if (now - t >= windowMs) {
                continue;
            }
            String k = item.substring(sep + 1);
            if (safeKey.equals(k)) {
                duplicate = true;
            }
            kept.add(item);
        }
        if (!duplicate) {
            kept.add(now + "\u001f" + safeKey);
        }
        sp.edit().putStringSet(KEY_RECENT_TRIGGERS, kept).apply();
        return duplicate;
    }

    private static void appendUnique(StringBuilder sb, String part) {
        if (part == null) {
            return;
        }
        String p = part.trim();
        if (p.isEmpty() || sb.indexOf(p) >= 0) {
            return;
        }
        if (sb.length() > 0) {
            sb.append('\n');
        }
        sb.append(p);
    }

    private static String charSequenceToString(CharSequence cs) {
        return cs == null ? "" : cs.toString();
    }

    private static String matchGroup(Pattern p, String input) {
        if (input == null) {
            return null;
        }
        Matcher m = p.matcher(input);
        return m.find() ? m.group(1) : null;
    }

    private static String trimTrailingPunctuation(String s) {
        int end = s.length();
        while (end > 0) {
            char c = s.charAt(end - 1);
            if (c == '.' || c == ',' || c == ';' || c == '。' || c == '，' || c == '；'
                    || c == ')' || c == '）' || c == ']' || c == '】') {
                end--;
            } else {
                break;
            }
        }
        return s.substring(0, end);
    }
}