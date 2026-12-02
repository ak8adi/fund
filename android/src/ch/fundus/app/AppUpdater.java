package ch.fundus.app;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageInfo;
import android.content.pm.PackageInstaller;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;
import android.util.Log;

import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.security.MessageDigest;
import java.util.Locale;

/**
 * Automatisches App-Update direkt über den Mac-Server (analog zu Pot):
 * Prüft /api/app-version, lädt /app.apk mit SHA-256-Prüfung und übergibt an PackageInstaller.
 */
public final class AppUpdater {
    private static final String TAG = "FundusUpdater";
    private static final String PREFS = "updater";
    private static final String KEY_AUTO = "auto_update";
    private static final String KEY_LAST_CHECK = "last_auto_check_ms";
    private static final long AUTO_CHECK_INTERVAL_MS = 6 * 3600_000L;

    static final String KANAL_UPDATES = "updates";
    static final int NOTIF_UPDATE_AVAILABLE = 9003;
    static final int NOTIF_UPDATE_READY = 9004;

    private static final Object LOCK = new Object();
    private static volatile boolean busy = false;

    private AppUpdater() {}

    public enum Outcome {
        COMMITTED,
        NEEDS_INSTALL_PERMISSION,
        UP_TO_DATE,
        NO_APK,
        FAILED
    }

    public static final class UpdateInfo {
        public final int versionCode;
        public final String versionName;
        public final boolean apkAvailable;
        public final String apkUrl;
        public final long sizeBytes;
        public final String sha256;
        public final String releaseNotes;

        public UpdateInfo(int versionCode, String versionName, boolean apkAvailable,
                          String apkUrl, long sizeBytes, String sha256, String releaseNotes) {
            this.versionCode = versionCode;
            this.versionName = versionName;
            this.apkAvailable = apkAvailable;
            this.apkUrl = apkUrl;
            this.sizeBytes = sizeBytes;
            this.sha256 = sha256;
            this.releaseNotes = releaseNotes;
        }
    }

    public static int currentVersionCode(Context ctx) {
        try {
            PackageInfo pi = ctx.getPackageManager().getPackageInfo(ctx.getPackageName(), 0);
            if (Build.VERSION.SDK_INT >= 28) {
                return (int) pi.getLongVersionCode();
            }
            @SuppressWarnings("deprecation")
            int code = pi.versionCode;
            return code;
        } catch (Exception e) {
            return 0;
        }
    }

    public static String currentVersionName(Context ctx) {
        try {
            PackageInfo pi = ctx.getPackageManager().getPackageInfo(ctx.getPackageName(), 0);
            return pi.versionName != null ? pi.versionName : "1.0";
        } catch (Exception e) {
            return "1.0";
        }
    }

    public static boolean isAutoUpdateEnabled(Context ctx) {
        return ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getBoolean(KEY_AUTO, true);
    }

    public static void setAutoUpdateEnabled(Context ctx, boolean enabled) {
        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putBoolean(KEY_AUTO, enabled).apply();
    }

    public static UpdateInfo fetchVersionInfo(Context ctx) throws Exception {
        String base = MainActivity.adresse(ctx);
        if (base.isEmpty()) throw new IllegalStateException("Server-Adresse fehlt.");
        HttpURLConnection c = (HttpURLConnection) new URL(base + "/api/app-version").openConnection();
        c.setConnectTimeout(12000);
        c.setReadTimeout(15000);
        c.setRequestProperty("User-Agent", "FundusApp/" + currentVersionCode(ctx));
        try (BufferedReader r = new BufferedReader(new InputStreamReader(c.getInputStream(), "UTF-8"))) {
            StringBuilder sb = new StringBuilder();
            for (String z; (z = r.readLine()) != null; ) sb.append(z);
            JSONObject obj = new JSONObject(sb.toString());
            return new UpdateInfo(
                    obj.optInt("version_code", 0),
                    obj.optString("version_name", ""),
                    obj.optBoolean("apk_available", false),
                    obj.optString("apk_url", "/app.apk"),
                    obj.optLong("size_bytes", 0L),
                    obj.optString("sha256", ""),
                    obj.optString("release_notes", "")
            );
        } finally {
            c.disconnect();
        }
    }

    public static Outcome downloadAndInstallApk(Context ctx, UpdateInfo info, boolean silentAttempt) throws Exception {
        return downloadAndInstallApk(ctx, info, silentAttempt, false);
    }

    public static Outcome downloadAndInstallApk(Context ctx, UpdateInfo info, boolean silentAttempt, boolean force) throws Exception {
        if (!info.apkAvailable) return Outcome.NO_APK;
        if (!force && info.versionCode <= currentVersionCode(ctx)) return Outcome.UP_TO_DATE;

        if (Build.VERSION.SDK_INT >= 26 && !ctx.getPackageManager().canRequestPackageInstalls()) {
            if (!silentAttempt) {
                Intent permIntent = new Intent(
                        Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + ctx.getPackageName())
                ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                ctx.startActivity(permIntent);
            } else {
                postUpdateAvailableNotification(ctx, info.versionName, info.releaseNotes);
            }
            return Outcome.NEEDS_INSTALL_PERMISSION;
        }

        String base = MainActivity.adresse(ctx);
        if (base.isEmpty()) throw new IllegalStateException("Server-Adresse fehlt.");
        String url = info.apkUrl.startsWith("http") ? info.apkUrl : base + info.apkUrl;

        File updatesDir = new File(ctx.getCacheDir(), "updates");
        if (!updatesDir.exists()) updatesDir.mkdirs();
        File[] oldFiles = updatesDir.listFiles();
        if (oldFiles != null) {
            for (File old : oldFiles) {
                if (old.isFile()) old.delete();
            }
        }

        File tmpFile = new File(updatesDir, "Fundus-v" + info.versionName + ".apk.tmp");
        File targetFile = new File(updatesDir, "Fundus-v" + info.versionName + ".apk");

        downloadFile(ctx, url, tmpFile);
        if (!tmpFile.exists() || tmpFile.length() <= 0L) {
            tmpFile.delete();
            throw new IllegalStateException("Heruntergeladene APK ist leer.");
        }
        if (info.sha256 != null && !info.sha256.isEmpty()) {
            String actualHash = sha256Hex(tmpFile);
            if (!info.sha256.equalsIgnoreCase(actualHash)) {
                tmpFile.delete();
                throw new IllegalStateException("APK-Prüfsumme stimmt nicht überein.");
            }
        }
        if (targetFile.exists()) targetFile.delete();
        if (!tmpFile.renameTo(targetFile)) {
            copyFile(tmpFile, targetFile);
            tmpFile.delete();
        }

        long apkSize = targetFile.length();
        PackageInstaller installer = ctx.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams params = new PackageInstaller.SessionParams(
                PackageInstaller.SessionParams.MODE_FULL_INSTALL
        );
        params.setAppPackageName(ctx.getPackageName());
        params.setSize(apkSize);
        if (Build.VERSION.SDK_INT >= 31) {
            params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED);
        }
        if (Build.VERSION.SDK_INT >= 33) {
            params.setPackageSource(PackageInstaller.PACKAGE_SOURCE_OTHER);
        }
        if (Build.VERSION.SDK_INT >= 34) {
            params.setRequestUpdateOwnership(true);
        }

        int sessionId = installer.createSession(params);
        PackageInstaller.Session session = null;
        try {
            session = installer.openSession(sessionId);
            try (InputStream in = new FileInputStream(targetFile);
                 OutputStream out = session.openWrite("fundus_v" + info.versionName + ".apk", 0L, apkSize)) {
                byte[] buf = new byte[65536];
                int n;
                while ((n = in.read(buf)) >= 0) {
                    out.write(buf, 0, n);
                }
                session.fsync(out);
            }

            Intent callbackIntent = new Intent(ctx, AppUpdateInstallReceiver.class);
            callbackIntent.setAction(AppUpdateInstallReceiver.ACTION_INSTALL_RESULT);
            callbackIntent.putExtra(AppUpdateInstallReceiver.EXTRA_VERSION_NAME, info.versionName);
            callbackIntent.putExtra(AppUpdateInstallReceiver.EXTRA_SILENT_ATTEMPT, silentAttempt);

            int flags = PendingIntent.FLAG_UPDATE_CURRENT;
            if (Build.VERSION.SDK_INT >= 31) {
                flags |= PendingIntent.FLAG_MUTABLE;
            }
            PendingIntent pendingIntent = PendingIntent.getBroadcast(ctx, sessionId, callbackIntent, flags);
            session.commit(pendingIntent.getIntentSender());
            session.close();
            session = null;
            return Outcome.COMMITTED;
        } catch (Throwable t) {
            if (session != null) {
                try { session.close(); } catch (Throwable ignored) {}
            }
            try { installer.abandonSession(sessionId); } catch (Throwable ignored) {}
            throw t;
        }
    }

    /** Hintergrund-Prüfung (max. alle 6 Stunden, ausser force=true). */
    public static void checkInBackground(Context ctx, boolean force) {
        final Context app = ctx.getApplicationContext();
        SharedPreferences prefs = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        long now = System.currentTimeMillis();
        if (!force && now - prefs.getLong(KEY_LAST_CHECK, 0L) < AUTO_CHECK_INTERVAL_MS) {
            return;
        }
        synchronized (LOCK) {
            if (busy) return;
            busy = true;
        }
        new Thread(() -> {
            try {
                UpdateInfo info = fetchVersionInfo(app);
                prefs.edit().putLong(KEY_LAST_CHECK, System.currentTimeMillis()).apply();
                if (info.apkAvailable && info.versionCode > currentVersionCode(app)) {
                    if (isAutoUpdateEnabled(app)) {
                        downloadAndInstallApk(app, info, true);
                    } else {
                        postUpdateAvailableNotification(app, info.versionName, info.releaseNotes);
                    }
                }
            } catch (Throwable t) {
                Log.w(TAG, "Auto-Update-Prüfung übersprungen: " + t.getMessage());
            } finally {
                busy = false;
            }
        }).start();
    }

    static void ensureChannel(Context ctx) {
        NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null) {
            nm.createNotificationChannel(new NotificationChannel(
                    KANAL_UPDATES, "App-Updates", NotificationManager.IMPORTANCE_DEFAULT
            ));
        }
    }

    static void postUpdateAvailableNotification(Context ctx, String versionName, String releaseNotes) {
        if (Build.VERSION.SDK_INT >= 33 &&
                ctx.checkSelfPermission("android.permission.POST_NOTIFICATIONS") != 0) {
            return;
        }
        ensureChannel(ctx);
        String base = MainActivity.adresse(ctx);
        Intent openIntent = new Intent(Intent.ACTION_VIEW, Uri.parse(base + "/settings"), ctx, MainActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent pi = PendingIntent.getActivity(
                ctx, NOTIF_UPDATE_AVAILABLE, openIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
        );
        String body = (releaseNotes != null && !releaseNotes.trim().isEmpty())
                ? releaseNotes
                : "Im Setup mit 1 Tipp installierbar.";
        Notification n = new Notification.Builder(ctx, KANAL_UPDATES)
                .setSmallIcon(ctx.getResources().getIdentifier("ic_launcher_vordergrund", "mipmap", ctx.getPackageName()))
                .setColor(0xFF141413)
                .setContentTitle("Fund v" + versionName + " verfügbar")
                .setContentText("Im Setup mit 1 Tipp installierbar.")
                .setStyle(new Notification.BigTextStyle().bigText(body))
                .setContentIntent(pi)
                .setAutoCancel(true)
                .build();
        NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null) nm.notify(NOTIF_UPDATE_AVAILABLE, n);
    }

    static void postUpdateReadyNotification(Context ctx, String versionName, Intent confirmIntent) {
        if (Build.VERSION.SDK_INT >= 33 &&
                ctx.checkSelfPermission("android.permission.POST_NOTIFICATIONS") != 0) {
            return;
        }
        ensureChannel(ctx);
        PendingIntent confirmPending = PendingIntent.getActivity(
                ctx, NOTIF_UPDATE_READY, confirmIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
        );
        String title = (versionName != null && !versionName.trim().isEmpty())
                ? "Fund v" + versionName + " bereit"
                : "Fund Update bereit";
        Notification n = new Notification.Builder(ctx, KANAL_UPDATES)
                .setSmallIcon(ctx.getResources().getIdentifier("ic_launcher_vordergrund", "mipmap", ctx.getPackageName()))
                .setColor(0xFF141413)
                .setContentTitle(title)
                .setContentText("Heruntergeladen — tippen zum Installieren (1 Klick)")
                .setContentIntent(confirmPending)
                .setAutoCancel(true)
                .build();
        NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null) nm.notify(NOTIF_UPDATE_READY, n);
    }

    private static void downloadFile(Context ctx, String url, File dest) throws Exception {
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setConnectTimeout(15000);
        c.setReadTimeout(60000);
        c.setRequestProperty("User-Agent", "FundusApp/" + currentVersionCode(ctx));
        try {
            int code = c.getResponseCode();
            if (code != 200) {
                throw new IllegalStateException("APK-Download fehlgeschlagen (HTTP " + code + ")");
            }
            try (InputStream in = new BufferedInputStream(c.getInputStream());
                 OutputStream out = new FileOutputStream(dest)) {
                byte[] buf = new byte[65536];
                int n;
                while ((n = in.read(buf)) >= 0) {
                    out.write(buf, 0, n);
                }
            }
        } finally {
            c.disconnect();
        }
    }

    private static void copyFile(File src, File dst) throws Exception {
        try (InputStream in = new FileInputStream(src);
             OutputStream out = new FileOutputStream(dst)) {
            byte[] buf = new byte[65536];
            int n;
            while ((n = in.read(buf)) >= 0) {
                out.write(buf, 0, n);
            }
        }
    }

    private static String sha256Hex(File file) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        try (InputStream in = new FileInputStream(file)) {
            byte[] buf = new byte[65536];
            int n;
            while ((n = in.read(buf)) >= 0) {
                md.update(buf, 0, n);
            }
        }
        byte[] digest = md.digest();
        StringBuilder sb = new StringBuilder(digest.length * 2);
        for (byte b : digest) {
            sb.append(String.format(Locale.ROOT, "%02x", b & 0xff));
        }
        return sb.toString();
    }
}
