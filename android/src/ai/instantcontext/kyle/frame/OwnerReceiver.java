package ai.instantcontext.kyle.frame;

import android.app.admin.DeviceAdminReceiver;

/**
 * Makes the app able to be a frame's device owner, set once over ADB (README.md), so
 * Updater installs updates without a tap. It asks for no admin policies. To undo it:
 * adb shell am start -n ai.instantcontext.kyle.frame/.HomeActivity --ez clear_device_owner true
 */
public class OwnerReceiver extends DeviceAdminReceiver {
}
