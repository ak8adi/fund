package ch.fundus.app;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ResolveInfo;
import android.content.res.Configuration;
import android.graphics.Color;
import android.graphics.drawable.ColorDrawable;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.webkit.DownloadListener;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.util.List;

/**
 * Hülle für Fund auf dem Mac, erreichbar nur über Tailscale (tailnet only, HTTPS).
 * Die ganze Oberfläche kommt vom Mac – Änderungen dort brauchen keine neue APK.
 * Die App macht nur, was eine Webseite nicht kann: Inserate in der passenden App öffnen (Ricardo, Kleinanzeigen …),
 * Fund-Links aus Benachrichtigungen übernehmen, Zurück-Taste, In-App-Updates via PackageInstaller, Offline-Hinweis.
 */
public class MainActivity extends Activity {
    private static final int LIGHT_BG = 0xFFF5F5F2;
    private static final int DARK_BG = 0xFF0B0B0C;
    private static final int LIGHT_SURFACE = 0xFFFFFFFF;
    private static final int DARK_SURFACE = 0xFF161618;

    private static volatile MainActivity activeInstance = null;

    private WebView web;
    private String adresse = "";
    private boolean fehlerSeite = false;
    private volatile AppUpdater.UpdateInfo lastUpdateInfo = null;

    @Override
    protected void onCreate(Bundle zustand) {
        super.onCreate(zustand);
        adresseLesen();
        boolean systemDark = (getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK)
                == Configuration.UI_MODE_NIGHT_YES;
        leistenFaerben(systemDark ? DARK_BG : LIGHT_BG, systemDark ? DARK_SURFACE : LIGHT_SURFACE);

        web = new WebView(this);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        s.setUserAgentString(s.getUserAgentString() + " FundusApp/" + AppUpdater.currentVersionCode(this));
        web.setBackgroundColor(systemDark ? DARK_BG : LIGHT_BG);
        web.addJavascriptInterface(new Bruecke(), "FundusAndroid");
        web.setWebViewClient(new Client());
        web.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(String url, String userAgent, String contentDisposition,
                                        String mimetype, long contentLength) {
                Uri uri = url != null ? Uri.parse(url) : null;
                if (istApkLink(uri) || "application/vnd.android.package-archive".equalsIgnoreCase(mimetype)) {
                    startUpdateInstall(true);
                    return;
                }
                if (uri != null) {
                    openExternally(uri);
                }
            }
        });
        setContentView(web);

        Uri daten = getIntent() != null ? getIntent().getData() : null;
        if (istApkLink(daten)) {
            laden(adresse + "/settings");
            startUpdateInstall(true);
        } else {
            laden(startAdresse(getIntent()));
        }

        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission("android.permission.POST_NOTIFICATIONS") != 0) {
            requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 1);
        }
        Melder.starten(this);
        AppUpdater.checkInBackground(this, false);
    }

    @Override
    protected void onResume() {
        super.onResume();
        activeInstance = this;
    }

    @Override
    protected void onPause() {
        if (activeInstance == this) activeInstance = null;
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        if (activeInstance == this) activeInstance = null;
        super.onDestroy();
    }

    static boolean tryStartActivityFromForeground(final Intent intent) {
        final MainActivity act = activeInstance;
        if (act == null || act.isFinishing() || act.isDestroyed()) return false;
        act.runOnUiThread(() -> {
            try {
                act.startActivity(intent);
            } catch (Throwable ignored) {}
        });
        return true;
    }

    private void openExternally(Uri ziel) {
        try {
            Intent viewIntent = new Intent(Intent.ACTION_VIEW, ziel).addCategory(Intent.CATEGORY_BROWSABLE);
            if (eigeneSeite(ziel)) {
                List<ResolveInfo> matches = getPackageManager().queryIntentActivities(viewIntent, 0);
                for (ResolveInfo ri : matches) {
                    if (ri.activityInfo != null && !getPackageName().equals(ri.activityInfo.packageName)) {
                        viewIntent.setPackage(ri.activityInfo.packageName);
                        break;
                    }
                }
            }
            startActivity(viewIntent);
        } catch (ActivityNotFoundException ignored) {}
    }

    /** Alles ausserhalb von Fund (Inserate, Shops) öffnet die passende App bzw. den Browser; /app.apk startet natives Update. */
    private class Client extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
            Uri ziel = r.getUrl();
            if (istApkLink(ziel)) {
                startUpdateInstall(true);
                return true;
            }
            if (eigeneSeite(ziel)) return false;
            openExternally(ziel);
            return true;
        }

        @Override
        public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
            if (r.isForMainFrame()) nichtErreichbar();
        }
    }

    private boolean eigeneSeite(Uri ziel) {
        return ziel != null && !adresse.isEmpty() && ziel.toString().startsWith(adresse);
    }

    private boolean istApkLink(Uri ziel) {
        return ziel != null && eigeneSeite(ziel) && "/app.apk".equals(ziel.getPath());
    }

    private String startAdresse(Intent intent) {
        Uri daten = intent != null ? intent.getData() : null;
        return daten != null && eigeneSeite(daten) ? daten.toString() : adresse + "/";
    }

    private void laden(String url) {
        fehlerSeite = false;
        web.setWebViewClient(new Client());
        web.loadUrl(url);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        Uri daten = intent != null ? intent.getData() : null;
        if (daten != null) {
            if (istApkLink(daten)) {
                laden(adresse + "/settings");
                startUpdateInstall(true);
            } else {
                laden(startAdresse(intent));
            }
        }
    }

    private void nichtErreichbar() {
        fehlerSeite = true;
        String html = "<!doctype html><meta name='viewport' content='width=device-width,initial-scale=1'>"
            + "<style>:root{--bg:#f5f5f2;--sf:#fff;--tx:#141413;--mt:#6e6e70;--ln:#eaeae6;--ac:#141413;--on:#fff}"
            + "@media(prefers-color-scheme:dark){:root{--bg:#0b0b0c;--sf:#161618;--tx:#f5f5f2;--mt:#8e8e93;--ln:#242427;--ac:#f5f5f2;--on:#0b0b0c}}"
            + "body{font:16px -apple-system,system-ui,sans-serif;text-align:center;padding:84px 20px;margin:0;background:var(--bg);color:var(--tx)}"
            + ".card{max-width:360px;margin:0 auto;background:var(--sf);border:1px solid var(--ln);border-radius:22px;padding:28px 22px}"
            + "h1{font-size:26px;font-weight:750;letter-spacing:-.03em;margin:0 0 8px}"
            + "p{color:var(--mt);margin:0 0 18px;line-height:1.45;font-size:14.5px}"
            + "a{display:inline-block;padding:12px 24px;border-radius:999px;background:var(--ac);color:var(--on);text-decoration:none;font-weight:600;font-size:14px}</style>"
            + "<body><div class='card'><h1>Fund</h1>"
            + "<p>Mac nicht erreichbar.<br>Ist Tailscale eingeschaltet und der Mac wach?</p>"
            + "<a href='fundus://neu'>Neu laden</a></div></body>";
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                if ("fundus".equals(r.getUrl().getScheme())) laden(adresse + "/");
                return true;
            }
        });
    }

    @Override
    public void onBackPressed() {
        if (web != null && !fehlerSeite && web.canGoBack()) web.goBack(); else super.onBackPressed();
    }

    private void adresseLesen() {
        adresse = adresse(this);
    }

    /** Adresse von Fund auf dem Mac (assets/adresse.txt), ohne Schrägstrich am Ende; "" wenn sie fehlt. */
    static String adresse(Context ctx) {
        try (BufferedReader r = new BufferedReader(new InputStreamReader(ctx.getAssets().open("adresse.txt"), "UTF-8"))) {
            return r.readLine().trim().replaceAll("/+$", "");
        } catch (Exception e) {
            return "";
        }
    }

    private void startUpdateInstall(final boolean force) {
        new Thread(() -> {
            try {
                emitUpdateState(false, true, lastUpdateInfo, null, false);
                AppUpdater.UpdateInfo info = AppUpdater.fetchVersionInfo(getApplicationContext());
                lastUpdateInfo = info;
                emitUpdateState(false, true, info, null, false);
                AppUpdater.Outcome res = AppUpdater.downloadAndInstallApk(
                        getApplicationContext(), info, false, force);
                String msg;
                switch (res) {
                    case NEEDS_INSTALL_PERMISSION:
                        msg = "Bitte Installation für Fund erlauben, danach erneut tippen";
                        break;
                    case UP_TO_DATE:
                        msg = "Fund ist bereits aktuell";
                        break;
                    case NO_APK:
                        msg = "Keine APK auf dem Mac verfügbar";
                        break;
                    case COMMITTED:
                        msg = "Update v" + info.versionName + " wird installiert…";
                        break;
                    default:
                        msg = "Update konnte nicht gestartet werden";
                }
                emitUpdateState(false, false, info, msg, true);
            } catch (Exception e) {
                emitUpdateState(false, false, lastUpdateInfo,
                        "Update fehlgeschlagen: " + e.getMessage(), true);
            }
        }).start();
    }

    private void emitUpdateState(boolean checking, boolean downloading, AppUpdater.UpdateInfo info,
                                 String message, boolean manual) {
        try {
            int installedCode = AppUpdater.currentVersionCode(this);
            JSONObject obj = new JSONObject();
            obj.put("checking", checking);
            obj.put("downloading", downloading);
            obj.put("installedCode", installedCode);
            obj.put("installedName", AppUpdater.currentVersionName(this));
            if (info != null) {
                obj.put("remoteCode", info.versionCode);
                obj.put("remoteName", info.versionName);
                obj.put("apkAvailable", info.apkAvailable);
                obj.put("updateAvailable", info.apkAvailable && info.versionCode > installedCode);
                obj.put("releaseNotes", info.releaseNotes);
            } else {
                obj.put("updateAvailable", false);
                obj.put("apkAvailable", false);
            }
            if (message != null) obj.put("message", message);
            obj.put("manual", manual);
            final String js = "window.dispatchEvent(new CustomEvent('fundus-update-state',{detail:" + obj.toString() + "}));";
            runOnUiThread(() -> {
                if (web != null && !fehlerSeite) {
                    web.evaluateJavascript(js, null);
                }
            });
        } catch (Exception ignored) {}
    }

    /** Brücke zwischen Webseite (WebView) und Android-Systemfunktionen. */
    private class Bruecke {
        @JavascriptInterface
        public void leisten(String cssFarbe) {
            int farbe = cssFarbeLesen(cssFarbe);
            runOnUiThread(() -> leistenFaerben(farbe, farbe));
        }

        @JavascriptInterface
        public void leisten(String statusCssFarbe, String navCssFarbe) {
            int statusFarbe = cssFarbeLesen(statusCssFarbe);
            int navFarbe = cssFarbeLesen(navCssFarbe);
            runOnUiThread(() -> leistenFaerben(statusFarbe, navFarbe));
        }

        /** Scan von Hand gestartet: in ein paar Minuten nachfragen, dann bis alles ausgewertet ist (Melder). */
        @JavascriptInterface
        public void nachScan() {
            Melder.wecken(getApplicationContext(), System.currentTimeMillis() + 4 * 60_000L);
        }

        @JavascriptInterface
        public boolean copyText(String text) {
            try {
                ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
                if (cm == null) return false;
                cm.setPrimaryClip(ClipData.newPlainText("Fund", text == null ? "" : text));
                return true;
            } catch (Exception e) {
                return false;
            }
        }

        @JavascriptInterface
        public int appVersionCode() {
            return AppUpdater.currentVersionCode(MainActivity.this);
        }

        @JavascriptInterface
        public String appVersionName() {
            return AppUpdater.currentVersionName(MainActivity.this);
        }

        @JavascriptInterface
        public boolean isAutoUpdateEnabled() {
            return AppUpdater.isAutoUpdateEnabled(MainActivity.this);
        }

        @JavascriptInterface
        public void setAutoUpdateEnabled(boolean enabled) {
            AppUpdater.setAutoUpdateEnabled(MainActivity.this, enabled);
        }

        @JavascriptInterface
        public void checkForUpdate(final boolean manual) {
            emitUpdateState(true, false, lastUpdateInfo, null, false);
            new Thread(() -> {
                try {
                    AppUpdater.UpdateInfo info = AppUpdater.fetchVersionInfo(getApplicationContext());
                    lastUpdateInfo = info;
                    int installed = AppUpdater.currentVersionCode(MainActivity.this);
                    String msg = null;
                    if (manual) {
                        if (!info.apkAvailable) msg = "Auf dem Mac ist noch keine APK gebaut";
                        else if (info.versionCode > installed) msg = "Neue Version v" + info.versionName + " verfügbar";
                        else msg = "Fund v" + AppUpdater.currentVersionName(MainActivity.this) + " ist aktuell";
                    }
                    emitUpdateState(false, false, info, msg, manual);
                } catch (Exception e) {
                    emitUpdateState(false, false, lastUpdateInfo,
                            manual ? "Update-Prüfung fehlgeschlagen: " + e.getMessage() : null, manual);
                }
            }).start();
        }

        @JavascriptInterface
        public void installUpdate() {
            startUpdateInstall(false);
        }

        @JavascriptInterface
        public void installApkNow() {
            startUpdateInstall(true);
        }
    }

    static int cssFarbeLesen(String css) {
        if (css != null && css.trim().startsWith("#")) {
            try { return Color.parseColor(css.trim()); } catch (Exception ignored) {}
        }
        java.util.regex.Matcher m = java.util.regex.Pattern.compile("(\\d+)\\D+(\\d+)\\D+(\\d+)").matcher(css == null ? "" : css);
        return m.find() ? Color.rgb(Integer.parseInt(m.group(1)), Integer.parseInt(m.group(2)), Integer.parseInt(m.group(3))) : LIGHT_BG;
    }

    private void leistenFaerben(int statusFarbe, int navFarbe) {
        boolean hellStatus = Color.luminance(statusFarbe) > 0.5f;
        boolean hellNav = Color.luminance(navFarbe) > 0.5f;
        getWindow().setBackgroundDrawable(new ColorDrawable(statusFarbe));
        getWindow().setStatusBarColor(statusFarbe);
        getWindow().setNavigationBarColor(navFarbe);
        if (Build.VERSION.SDK_INT >= 29) {
            getWindow().setStatusBarContrastEnforced(false);
            getWindow().setNavigationBarContrastEnforced(false);
        }
        if (Build.VERSION.SDK_INT >= 28) getWindow().setNavigationBarDividerColor(navFarbe);
        if (web != null) web.setBackgroundColor(statusFarbe);
        int flags = 0;
        if (hellStatus) flags |= View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR;
        if (hellNav && Build.VERSION.SDK_INT >= 26) flags |= View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        getWindow().getDecorView().setSystemUiVisibility(flags);
    }
}