package ai.instantcontext.kyle.frame;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/**
 * Opens the screen at boot where we can't be Home (a TV stick), and after a
 * self-update (MY_PACKAGE_REPLACED, Updater). On a frame where we are Home
 * it's already open, and this only brings it forward.
 * Android 10+ blocks this unless "display over other apps" is granted:
 * adb shell appops set ai.instantcontext.kyle.frame SYSTEM_ALERT_WINDOW allow
 */
public class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        Intent open = new Intent(context, HomeActivity.class);
        open.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_REORDER_TO_FRONT);
        context.startActivity(open);
    }
}
