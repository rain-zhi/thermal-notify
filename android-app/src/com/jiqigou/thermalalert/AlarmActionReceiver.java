package com.jiqigou.thermalalert;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.util.Log;

/** 处理通知上的“我知道了”动作。 */
public class AlarmActionReceiver extends BroadcastReceiver {
    private static final String TAG = "ThermalAlert";
    public static final String ACTION_STOP = "com.jiqigou.thermalalert.action.NOTIFICATION_STOP";

    @Override
    public void onReceive(Context context, Intent intent) {
        String action = intent != null ? intent.getAction() : null;
        Log.i(TAG, "AlarmActionReceiver action=" + action);
        if (ACTION_STOP.equals(action)) {
            AlarmEngine.acknowledge(context.getApplicationContext(), "notification_action");
        }
    }
}