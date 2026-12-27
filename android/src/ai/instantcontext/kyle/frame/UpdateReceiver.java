package ai.instantcontext.kyle.frame;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInstaller;
import android.util.Log;

/**
 * PackageInstaller's answer for Updater. Without device owner Android needs a person to
 * confirm: this opens its Install screen. A successful install ends our process first, so
 * success is only logged by the new version starting (BootReceiver, MY_PACKAGE_REPLACED).
 */
public class UpdateReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        int status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, -999);
        if (status == PackageInstaller.STATUS_PENDING_USER_ACTION) {
            Intent confirm = intent.getParcelableExtra(Intent.EXTRA_INTENT);
            if (confirm != null) {
                confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                context.startActivity(confirm);
                Log.i(Updater.TAG, "asking on screen to install");
            }
            return;
        }
        Log.i(Updater.TAG, "install status " + status + ": " + intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE));
    }
}
