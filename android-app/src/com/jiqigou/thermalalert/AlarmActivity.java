package com.jiqigou.thermalalert;

import android.app.Activity;
import android.app.KeyguardManager;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Typeface;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.util.Log;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.util.List;

/** 全屏未确认告警界面（锁屏可显示）；可同时显示多条告警，点一次“我知道了（全部确认）”全部回发 ack。 */
public class AlarmActivity extends Activity {
    private static final String TAG = "ThermalAlert";

    private TextView titleView;
    private TextView countView;
    private LinearLayout alertsContainer;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private long createdElapsed;
    private String lastSignature = "";
    private String fallbackTitle = "";
    private String fallbackText = "";
    private String fallbackId = "";
    private boolean fallbackTest = false;

    private final Runnable pollRunnable = new Runnable() {
        @Override
        public void run() {
            if (!AlarmEngine.get(AlarmActivity.this).isActive()
                    && SystemClock.elapsedRealtime() - createdElapsed > 1500L) {
                Log.i(TAG, "AlarmActivity finishing: engine no longer active");
                finish();
                return;
            }
            refreshAlerts();
            handler.postDelayed(this, 400L);
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        createdElapsed = SystemClock.elapsedRealtime();
        applyLockScreenFlags();
        setContentView(buildLayout());
        bindIntent(getIntent());
        refreshAlerts();
        Log.i(TAG, "AlarmActivity onCreate");
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        bindIntent(intent);
        lastSignature = "";
        refreshAlerts();
        Log.i(TAG, "AlarmActivity onNewIntent");
    }

    @SuppressWarnings("deprecation")
    private void applyLockScreenFlags() {
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED
                | WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON
                | WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON
                | WindowManager.LayoutParams.FLAG_DISMISS_KEYGUARD
                | WindowManager.LayoutParams.FLAG_FULLSCREEN);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
            setShowWhenLocked(true);
            setTurnScreenOn(true);
        }
        try {
            KeyguardManager km = getSystemService(KeyguardManager.class);
            if (km != null && km.isKeyguardLocked()) {
                km.requestDismissKeyguard(this, null);
            }
        } catch (Exception e) {
            Log.w(TAG, "requestDismissKeyguard failed: " + e);
        }
    }

    private View buildLayout() {
        int pad = dp(20);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.parseColor("#B71C1C"));
        root.setPadding(pad, dp(36), pad, dp(18));

        TextView tag = new TextView(this);
        tag.setText("热源警报");
        tag.setTextColor(Color.parseColor("#FFCDD2"));
        tag.setTextSize(TypedValue.COMPLEX_UNIT_SP, 17);
        tag.setGravity(Gravity.CENTER);
        root.addView(tag);

        titleView = new TextView(this);
        titleView.setText("热源告警·未确认");
        titleView.setTextColor(Color.WHITE);
        titleView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 28);
        titleView.setTypeface(Typeface.DEFAULT_BOLD);
        titleView.setGravity(Gravity.CENTER);
        titleView.setPadding(0, dp(6), 0, dp(4));
        root.addView(titleView);

        TextView hint = new TextView(this);
        hint.setText("30 秒内未点击收到，请立即查看");
        hint.setTextColor(Color.parseColor("#FFEBEE"));
        hint.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        hint.setGravity(Gravity.CENTER);
        hint.setPadding(0, 0, 0, dp(4));
        root.addView(hint);

        countView = new TextView(this);
        countView.setTextColor(Color.parseColor("#FFF8E1"));
        countView.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        countView.setGravity(Gravity.CENTER);
        countView.setPadding(0, 0, 0, dp(8));
        root.addView(countView);

        // 告警卡片区域可滚动；底部“全部确认”按钮固定可见，避免多条告警时按钮被挤出屏幕。
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(Color.parseColor("#B71C1C"));
        alertsContainer = new LinearLayout(this);
        alertsContainer.setOrientation(LinearLayout.VERTICAL);
        scroll.addView(alertsContainer, new ScrollView.LayoutParams(
                ScrollView.LayoutParams.MATCH_PARENT, ScrollView.LayoutParams.WRAP_CONTENT));
        root.addView(scroll, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f));

        Button ack = new Button(this);
        ack.setText("我知道了（全部确认）");
        ack.setTextSize(TypedValue.COMPLEX_UNIT_SP, 24);
        ack.setTypeface(Typeface.DEFAULT_BOLD);
        ack.setTextColor(Color.parseColor("#B71C1C"));
        ack.setBackgroundColor(Color.WHITE);
        ack.setAllCaps(false);
        LinearLayout.LayoutParams btnLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, dp(108));
        btnLp.topMargin = dp(8);
        root.addView(ack, btnLp);
        ack.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                Log.i(TAG, "user pressed 我知道了（全部确认）");
                AlarmEngine.acknowledge(AlarmActivity.this, "user_button");
                finish();
            }
        });

        TextView foot = new TextView(this);
        foot.setText("停止音频 / 震动 / 闪光 / 语音，并向当前全部告警回发确认");
        foot.setTextColor(Color.parseColor("#FFCDD2"));
        foot.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        foot.setGravity(Gravity.CENTER);
        foot.setPadding(0, dp(8), 0, 0);
        root.addView(foot);

        return root;
    }

    private void bindIntent(Intent intent) {
        if (intent == null) {
            return;
        }
        fallbackTitle = intent.getStringExtra("title");
        if (fallbackTitle == null) {
            fallbackTitle = "";
        }
        fallbackText = intent.getStringExtra("text");
        if (fallbackText == null) {
            fallbackText = "";
        }
        fallbackId = intent.getStringExtra("alert_id");
        if (fallbackId == null) {
            fallbackId = "";
        }
        fallbackTest = intent.getBooleanExtra("test", false);
    }

    private void refreshAlerts() {
        List<AlarmEngine.AlertEntry> items = AlarmEngine.getActiveAlerts(this);
        StringBuilder sig = new StringBuilder();
        sig.append(items.size());
        for (AlarmEngine.AlertEntry e : items) {
            sig.append('\u001f').append(e.alertId).append('\u001e').append(e.title)
                    .append('\u001e').append(e.text);
        }
        String signature = sig.toString();
        if (signature.equals(lastSignature)) {
            return;
        }
        lastSignature = signature;
        alertsContainer.removeAllViews();

        if (items.isEmpty()) {
            countView.setVisibility(View.GONE);
            titleView.setText(fallbackTest ? "测试警报" : "热源告警·未确认");
            addCard(fallbackTitle.isEmpty() ? "热源告警·未确认" : fallbackTitle,
                    fallbackText, fallbackId, fallbackTest);
            return;
        }

        if (items.size() > 1) {
            titleView.setText("热源告警·未确认（" + items.size() + "条）");
            countView.setVisibility(View.VISIBLE);
            countView.setText("当前有 " + items.size() + " 条未确认告警，查看后请点下方按钮一次全部确认");
        } else {
            titleView.setText(items.get(0).test ? "测试警报" : "热源告警·未确认");
            countView.setVisibility(View.GONE);
        }
        for (AlarmEngine.AlertEntry e : items) {
            addCard(e.title, e.text, e.alertId, e.test);
        }
    }

    private void addCard(String title, String text, String id, boolean test) {
        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setBackgroundColor(Color.parseColor("#7F0F0F"));
        card.setPadding(dp(14), dp(12), dp(14), dp(12));
        LinearLayout.LayoutParams cardLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        cardLp.bottomMargin = dp(12);

        TextView t = new TextView(this);
        t.setText(title == null || title.isEmpty()
                ? (test ? "测试警报" : "热源告警·未确认") : title);
        t.setTextColor(Color.WHITE);
        t.setTextSize(TypedValue.COMPLEX_UNIT_SP, 20);
        t.setTypeface(Typeface.DEFAULT_BOLD);
        card.addView(t);

        StringBuilder body = new StringBuilder();
        if (text != null && !text.trim().isEmpty()) {
            body.append(text);
        }
        if (id != null && !id.isEmpty() && body.indexOf(id) < 0) {
            if (body.length() > 0) {
                body.append('\n');
            }
            body.append("告警编号：").append(id);
        }
        if (test) {
            if (body.length() > 0) {
                body.append('\n');
            }
            body.append("测试警报（不发送确认）");
        }
        TextView b = new TextView(this);
        b.setText(body.toString());
        b.setTextColor(Color.WHITE);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        b.setLineSpacing(dp(3), 1.0f);
        b.setPadding(0, dp(8), 0, 0);
        card.addView(b);

        alertsContainer.addView(card, cardLp);
    }

    @Override
    protected void onResume() {
        super.onResume();
        handler.removeCallbacks(pollRunnable);
        handler.postDelayed(pollRunnable, 300L);
    }

    @Override
    protected void onPause() {
        handler.removeCallbacks(pollRunnable);
        super.onPause();
    }

    @Override
    public void onBackPressed() {
        // 防止误触返回键关闭警报，必须点“我知道了（全部确认）”
        Log.i(TAG, "back key ignored on AlarmActivity");
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }
}
