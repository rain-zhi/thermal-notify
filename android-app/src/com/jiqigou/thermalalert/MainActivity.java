package com.jiqigou.thermalalert;

import android.Manifest;
import android.app.Activity;
import android.app.NotificationManager;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.PowerManager;
import android.provider.Settings;
import android.text.InputType;
import android.util.Log;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.List;

/** 权限状态面板 + 测试警报按钮 + ack 地址配置。 */
public class MainActivity extends Activity {
    private static final String TAG = "ThermalAlert";
    private static final int REQ_POST_NOTIFICATIONS = 1001;
    private static final int REQ_CAMERA = 1002;

    private TextView stListener;
    private TextView stNotifPerm;
    private TextView stCamera;
    private TextView stFullScreen;
    private TextView stBattery;
    private TextView stDnd;
    private TextView stGuard;
    private TextView stAlarm;
    private EditText ackBaseEdit;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        AlarmEngine.ensureChannels(this);
        // 上次进程被系统杀掉时可能没来得及恢复闹钟音量，这里在空闲状态下补恢复。
        AlarmEngine.recoverStaleVolumeIfIdle(this);
        setContentView(buildLayout());
        List<String> needPermissions = new ArrayList<String>();
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU
                && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED) {
            needPermissions.add(Manifest.permission.POST_NOTIFICATIONS);
        }
        if (checkSelfPermission(Manifest.permission.CAMERA)
                != PackageManager.PERMISSION_GRANTED) {
            needPermissions.add(Manifest.permission.CAMERA);
        }
        if (!needPermissions.isEmpty()) {
            // 一次申请通知/相机权限，避免同一 Activity 并发多次 requestPermissions 导致后一次被忽略。
            requestPermissions(needPermissions.toArray(new String[needPermissions.size()]),
                    REQ_POST_NOTIFICATIONS);
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        startGuardService();
        refreshStatuses();
        // 前台服务异步启动，稍后再刷新一次守护服务状态。
        new android.os.Handler(android.os.Looper.getMainLooper()).postDelayed(new Runnable() {
            @Override
            public void run() {
                refreshStatuses();
            }
        }, 700L);
    }

    private void startGuardService() {
        try {
            Intent i = new Intent(this, AlertGuardService.class)
                    .setAction(AlertGuardService.ACTION_START);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                startForegroundService(i);
            } else {
                startService(i);
            }
            Log.i(TAG, "guard service start requested from MainActivity");
        } catch (Exception e) {
            Log.w(TAG, "start guard service failed: " + e);
        }
    }

    private LinearLayout section(String title) {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setBackgroundColor(0xFFF7F7F7);
        box.setPadding(dp(16), dp(12), dp(16), dp(12));
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.bottomMargin = dp(12);
        box.setLayoutParams(lp);

        TextView tv = new TextView(this);
        tv.setText(title);
        tv.setTextSize(16);
        tv.setTypeface(null, android.graphics.Typeface.BOLD);
        tv.setTextColor(0xFF333333);
        tv.setPadding(0, 0, 0, dp(6));
        box.addView(tv);
        return box;
    }

    private TextView addStatusRow(LinearLayout parent, String label) {
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setPadding(0, dp(4), 0, dp(4));

        TextView name = new TextView(this);
        name.setText(label);
        name.setTextSize(15);
        name.setTextColor(0xFF333333);
        LinearLayout.LayoutParams nameLp = new LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        row.addView(name, nameLp);

        TextView value = new TextView(this);
        value.setText("检查中…");
        value.setTextSize(15);
        value.setGravity(Gravity.END);
        row.addView(value, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT));
        parent.addView(row);
        return value;
    }

    private void setStatus(TextView tv, boolean ok, String okText, String badText) {
        tv.setText(ok ? okText : badText);
        tv.setTextColor(ok ? 0xFF2E7D32 : 0xFFC62828);
    }

    private Button addButton(LinearLayout parent, String text, View.OnClickListener l) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setTextSize(15);
        b.setOnClickListener(l);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.topMargin = dp(6);
        parent.addView(b, lp);
        return b;
    }

    private View buildLayout() {
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(0xFFFFFFFF);
        // targetSdk 35 在 Android 15+ 强制 edge-to-edge，避免顶栏被状态栏遮挡。
        scroll.setFitsSystemWindows(true);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(16), dp(20), dp(16), dp(28));

        TextView h1 = new TextView(this);
        h1.setText("热源警报");
        h1.setTextSize(26);
        h1.setTypeface(null, android.graphics.Typeface.BOLD);
        h1.setTextColor(0xFFB71C1C);
        root.addView(h1);

        TextView desc = new TextView(this);
        desc.setText("监听 ntfy 通知：仅在标题含“未确认”时触发全屏闹钟级警报（90 秒自动停止）。\n"
                + "普通“发现热源”首次通知不会触发本 App；最多同时显示多条（如两台电脑同时告警），"
                + "点一次“我知道了（全部确认）”会向每条告警各自的电脑回发确认。");
        desc.setTextSize(14);
        desc.setTextColor(0xFF555555);
        desc.setPadding(0, dp(4), 0, dp(14));
        root.addView(desc);

        // 权限状态
        LinearLayout perm = section("权限与运行状态");
        stListener = addStatusRow(perm, "通知使用权（监听 ntfy）");
        stNotifPerm = addStatusRow(perm, "通知权限");
        stCamera = addStatusRow(perm, "相机权限（闪光灯）");
        stFullScreen = addStatusRow(perm, "全屏通知（锁屏弹出）");
        stBattery = addStatusRow(perm, "电池优化白名单");
        stDnd = addStatusRow(perm, "勿扰访问（可选）");
        stGuard = addStatusRow(perm, "守护前台服务");
        stAlarm = addStatusRow(perm, "当前警报");
        addButton(perm, "刷新状态", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                refreshStatuses();
            }
        });
        addButton(perm, "申请相机权限（闪光灯）", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                requestPermissions(new String[]{Manifest.permission.CAMERA}, REQ_CAMERA);
            }
        });
        root.addView(perm);

        // 权限快捷入口
        LinearLayout settings = section("打开系统设置");
        addButton(settings, "打开「通知使用权」设置", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                openIntent(new Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS));
            }
        });
        addButton(settings, "打开本 App 通知设置", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                openAppNotificationSettings();
            }
        });
        addButton(settings, "打开「全屏通知」设置（Android 14+）", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                openFullScreenSettings();
            }
        });
        addButton(settings, "打开「电池优化」设置", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                openIntent(new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS));
            }
        });
        addButton(settings, "打开「勿扰使用权限」设置", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                openIntent(new Intent(Settings.ACTION_NOTIFICATION_POLICY_ACCESS_SETTINGS));
            }
        });
        addButton(settings, "打开本 App 详情（自启动/后台高耗电）", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                Intent i = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS)
                        .setData(Uri.parse("package:" + getPackageName()));
                openIntent(i);
            }
        });
        root.addView(settings);

        // 测试
        LinearLayout testBox = section("测试");
        final CheckBox cbSilent = new CheckBox(this);
        cbSilent.setText("静音测试模式：不响铃/不震动/不闪光/不改音量，仅全屏界面+通知+日志（生产默认关闭）");
        cbSilent.setTextSize(14);
        cbSilent.setChecked(getSharedPreferences(AlarmEngine.PREFS, MODE_PRIVATE)
                .getBoolean(AlarmEngine.KEY_SILENT_MODE, false));
        cbSilent.setOnCheckedChangeListener(new android.widget.CompoundButton.OnCheckedChangeListener() {
            @Override
            public void onCheckedChanged(android.widget.CompoundButton buttonView, boolean isChecked) {
                getSharedPreferences(AlarmEngine.PREFS, MODE_PRIVATE).edit()
                        .putBoolean(AlarmEngine.KEY_SILENT_MODE, isChecked).apply();
                Toast.makeText(MainActivity.this,
                        isChecked ? "静音测试模式：已开启（仅全屏+日志）" : "静音测试模式：已关闭（正常响铃/震动/闪光）",
                        Toast.LENGTH_SHORT).show();
            }
        });
        testBox.addView(cbSilent);
        addButton(testBox, "测试警报", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                startGuardService();
                String clock = new java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.CHINA)
                        .format(new java.util.Date());
                boolean silent = getSharedPreferences(AlarmEngine.PREFS, MODE_PRIVATE)
                        .getBoolean(AlarmEngine.KEY_SILENT_MODE, false);
                AlarmEngine.trigger(MainActivity.this,
                        "测试警报",
                        "这是来自「热源警报」App 的测试警报。\n"
                                + "用于验证全屏界面、闹钟音量、震动、闪光与语音播报。\n时间：" + clock,
                        "", "", true);
                Toast.makeText(MainActivity.this,
                        silent ? "测试警报已触发（静音测试模式：无声音/震动/闪光）"
                                : "测试警报已触发（点“我知道了”或 90 秒后自动停止）",
                        Toast.LENGTH_LONG).show();
            }
        });
        addButton(testBox, "停止警报", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                AlarmEngine.acknowledge(MainActivity.this, "main_stop");
                Toast.makeText(MainActivity.this, "已发送停止指令", Toast.LENGTH_SHORT).show();
            }
        });
        root.addView(testBox);

        // ack 地址
        LinearLayout ackBox = section("确认回发地址（兜底）");
        TextView ackTip = new TextView(this);
        ackTip.setText("优先使用每条升级通知正文里自带的“确认地址”（多台电脑各自不同，无需在这里填多个）；"
                + "只有正文缺少确认地址时才用下面的兜底地址。USB/adb reverse 测试时为 http://127.0.0.1:2587。");
        ackTip.setTextSize(13);
        ackTip.setTextColor(0xFF555555);
        ackTip.setPadding(0, 0, 0, dp(8));
        ackBox.addView(ackTip);

        ackBaseEdit = new EditText(this);
        ackBaseEdit.setSingleLine(true);
        ackBaseEdit.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        SharedPreferences sp = getSharedPreferences(AlarmEngine.PREFS, MODE_PRIVATE);
        ackBaseEdit.setText(sp.getString(AlarmEngine.KEY_ACK_BASE_URL, AlarmEngine.DEFAULT_ACK_BASE_URL));
        ackBox.addView(ackBaseEdit);
        addButton(ackBox, "保存地址", new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                String v2 = ackBaseEdit.getText().toString().trim();
                while (v2.endsWith("/")) {
                    v2 = v2.substring(0, v2.length() - 1);
                }
                if (!v2.startsWith("http://") && !v2.startsWith("https://")) {
                    Toast.makeText(MainActivity.this, "地址需以 http:// 或 https:// 开头",
                            Toast.LENGTH_SHORT).show();
                    return;
                }
                getSharedPreferences(AlarmEngine.PREFS, MODE_PRIVATE).edit()
                        .putString(AlarmEngine.KEY_ACK_BASE_URL, v2).apply();
                Toast.makeText(MainActivity.this, "已保存：" + v2, Toast.LENGTH_SHORT).show();
            }
        });
        root.addView(ackBox);

        scroll.addView(root, new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        return scroll;
    }

    private void refreshStatuses() {
        if (stListener == null) {
            return;
        }
        boolean listener = isListenerEnabled();
        setStatus(stListener, listener, "已授权", "未授权（需在通知使用权中开启）");

        boolean notifPerm = true;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            notifPerm = checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS)
                    == PackageManager.PERMISSION_GRANTED;
        }
        setStatus(stNotifPerm, notifPerm, "已授权", "未授权（通知/全屏可能无法显示）");

        boolean cameraPerm = checkSelfPermission(Manifest.permission.CAMERA)
                == PackageManager.PERMISSION_GRANTED;
        setStatus(stCamera, cameraPerm, "已授权", "未授权（闪光灯不会亮，其余警报正常）");

        boolean fullScreen = true;
        if (Build.VERSION.SDK_INT >= 34) {
            NotificationManager nm = getSystemService(NotificationManager.class);
            fullScreen = nm != null && nm.canUseFullScreenIntent();
        }
        setStatus(stFullScreen, fullScreen, "已允许", "未允许（Android 14+ 需手动允许）");

        PowerManager pm = getSystemService(PowerManager.class);
        boolean battery = pm != null && pm.isIgnoringBatteryOptimizations(getPackageName());
        setStatus(stBattery, battery, "已加入白名单", "未加入（建议允许后台运行）");

        NotificationManager nm2 = getSystemService(NotificationManager.class);
        boolean dnd = nm2 != null && nm2.isNotificationPolicyAccessGranted();
        setStatus(stDnd, dnd, "已授权", "未授权（闹钟通道通常可穿透勿扰）");

        setStatus(stGuard, AlertGuardService.running, "运行中", "未运行（打开 App 自动启动）");

        boolean alarm = AlarmEngine.get(this).isActive();
        setStatus(stAlarm, !alarm, "空闲", "警报响铃中");
    }

    private boolean isListenerEnabled() {
        try {
            String flat = Settings.Secure.getString(getContentResolver(),
                    "enabled_notification_listeners");
            if (flat == null || flat.isEmpty()) {
                return false;
            }
            ComponentName me = new ComponentName(this, AlertListenerService.class);
            String[] parts = flat.split(":");
            for (String p : parts) {
                ComponentName cn = ComponentName.unflattenFromString(p);
                if (cn != null && cn.getPackageName().equals(me.getPackageName())
                        && cn.getClassName().equals(me.getClassName())) {
                    return true;
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "isListenerEnabled failed: " + e);
        }
        return false;
    }

    private void openAppNotificationSettings() {
        Intent i = new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                .putExtra(Settings.EXTRA_APP_PACKAGE, getPackageName());
        openIntent(i);
    }

    private void openFullScreenSettings() {
        if (Build.VERSION.SDK_INT >= 34) {
            Intent i = new Intent("android.settings.MANAGE_APP_USE_FULL_SCREEN_INTENT")
                    .setData(Uri.parse("package:" + getPackageName()));
            if (!openIntent(i)) {
                openAppDetails();
            }
        } else {
            Toast.makeText(this, "当前 Android 版本无需单独开启全屏通知权限", Toast.LENGTH_SHORT).show();
        }
    }

    private void openAppDetails() {
        openIntent(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS)
                .setData(Uri.parse("package:" + getPackageName())));
    }

    private boolean openIntent(Intent intent) {
        try {
            startActivity(intent);
            return true;
        } catch (Exception e) {
            Log.w(TAG, "open settings failed: " + e);
            Toast.makeText(this, "无法打开该设置页：" + e.getMessage(), Toast.LENGTH_LONG).show();
            return false;
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        boolean cameraRequested = requestCode == REQ_CAMERA;
        boolean cameraDenied = requestCode == REQ_CAMERA;
        if (permissions != null && grantResults != null) {
            for (int i = 0; i < permissions.length && i < grantResults.length; i++) {
                if (Manifest.permission.CAMERA.equals(permissions[i])) {
                    cameraRequested = true;
                    cameraDenied = grantResults[i] != PackageManager.PERMISSION_GRANTED;
                }
            }
        }
        if (cameraRequested && cameraDenied) {
            Toast.makeText(this, "未授权相机权限：闪光灯不会亮（响铃/震动不受影响）",
                    Toast.LENGTH_LONG).show();
        }
        refreshStatuses();
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}