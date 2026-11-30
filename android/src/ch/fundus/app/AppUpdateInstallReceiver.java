package ch.fundus.app;

import android.app.NotificationManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInstaller;
import android.os.Build;
import android.util.Log;

/**
 * Empfängt das Ergebnis der PackageInstaller-Session (analog zu Pots AppUpdateInstallReceiver).
 */
public class AppUpdateInstallReceiver extends BroadcastReceiver {
    private static final String TAG = "FundusUpdateRx";
    public static final String ACTION_INSTALL_RESULT = "ch.fundus.app.ACTION_APP_UPDATE_INSTALL_RESULT";
    public static final String EXTRA_VERSION_NAME = "extra_version_name";
    public static final String EXTRA_SILENT_ATTEMPT = "extra_silent_attempt";

    @Override
    public void onReceive(Context context, Intent intent) {
        if (!ACTION_INSTALL_RESULT.equals(intent.getAction())) return;
        int status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE);
        String statusMsg = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE);
        String versionName = intent.getStringExtra(EXTRA_VERSION_NAME);
        if (versionName == null) versionName = "";
        boolean silentAttempt = intent.getBooleanExtra(EXTRA_SILENT_ATTEMPT, false);

        switch (status) {
            case PackageInstaller.STATUS_PENDING_USER_ACTION: {
                Intent confirmIntent;
                if (Build.VERSION.SDK_INT >= 33) {
                    confirmIntent = intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent.class);
                } else {
                    @SuppressWarnings("deprecation")
                    Intent legacy = intent.getParcelableExtra(Intent.EXTRA_INTENT);
                    confirmIntent = legacy;
                }
                if (confirmIntent != null) {
                    confirmIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    if (!silentAttempt) {
                        context.startActivity(confirmIntent);
                    } else {
                        AppUpdater.postUpdateReadyNotification(context, versionName, confirmIntent);
                    }
                }
                break;
            }
            case PackageInstaller.STATUS_SUCCESS: {
                Log.i(TAG, "fundus v" + versionName + " erfolgreich aktualisiert.");
                NotificationManager nm = (NotificationManager) context.getSystemService(Context.NOTIFICATION_SERVICE);
                if (nm != null) {
                    nm.cancel(AppUpdater.NOTIF_UPDATE_AVAILABLE);
                    nm.cancel(AppUpdater.NOTIF_UPDATE_READY);
                }
                break;
            }
            case PackageInstaller.STATUS_FAILURE_ABORTED: {
                Log.i(TAG, "fundus Update v" + versionName + " vom Nutzer abgebrochen.");
                break;
            }
            default: {
                Log.w(TAG, "fundus Update v" + versionName + " fehlgeschlagen (status=" + status + "): " + statusMsg);
                break;
            }
        }
    }
}
