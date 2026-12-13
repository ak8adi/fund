package ch.fundus.app;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ResolveInfo;
import android.content.res.Configuration;
import android.app.AlertDialog;
import android.graphics.Color;
import android.graphics.drawable.ColorDrawable;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.Gravity;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.widget.FrameLayout;
import android.webkit.JsResult;
import android.webkit.WebChromeClient;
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
    private FrameLayout inhalt;
    private View navLeiste;
    private String adresse = "";
    private Uri adresseUri = null;
    private boolean fehlerSeite = false;
    /** Adresse, die gerade geladen wird (bis onPageFinished) – verhindert doppeltes Laden derselben Seite. */
    private String ladeZiel = null;
    /** Seite, die wegen fehlender Verbindung nicht geladen werden konnte (für «Neu laden»). */
    private String fehlgeschlagen = null;
    private boolean verlaufLeeren = false;
    private AlertDialog jsDialog = null;
    private volatile AppUpdater.UpdateInfo lastUpdateInfo = null;

    @Override
    protected void onCreate(Bundle zustand) {
        super.onCreate(zustand);
        adresseLesen();
        boolean systemDark = (getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK)
                == Configuration.UI_MODE_NIGHT_YES;
        int bg = systemDark ? DARK_BG : LIGHT_BG;
        int sf = systemDark ? DARK_SURFACE : LIGHT_SURFACE;

        web = new WebView(this);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        s.setUserAgentString(s.getUserAgentString() + " FundusApp/" + AppUpdater.currentVersionCode(this));
        web.addJavascriptInterface(new Bruecke(), "FundusAndroid");
        web.setWebViewClient(new Client());
        web.setWebChromeClient(new Dialoge());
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

        // Erste Seite so früh wie möglich anfordern (vor Fenster-Aufbau, Berechtigungen, Melder, Update-Prüfung).
        boolean wiederhergestellt = zustand != null && web.restoreState(zustand) != null;
        Uri daten = getIntent() != null ? getIntent().getData() : null;
        if (!wiederhergestellt) {
            if (istApkLink(daten)) {
                laden(adresse + "/settings", true);
                startUpdateInstall(true);
            } else {
                laden(startAdresse(getIntent()), true);
            }
        }

        fensterAufbauen(bg);
        leistenFaerben(bg, sf);

        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission("android.permission.POST_NOTIFICATIONS") != 0) {
            web.post(() -> requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 1));
        }
        Melder.starten(this);
        AppUpdater.checkInBackground(this, false);
    }

    /**
     * Wurzel mit Rand für Status-/Gestenleiste, Ausschnitt (Notch) und Tastatur. Ab Android 11 zeichnet die App randlos
     * (ab Android 15 erzwingt das System es); die Farbe hinter den Leisten kommt dann aus dieser Wurzel.
     */
    private void fensterAufbauen(int bg) {
        FrameLayout wurzel = new FrameLayout(this);
        inhalt = new FrameLayout(this);
        inhalt.addView(web, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
        wurzel.addView(inhalt, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));
        navLeiste = new View(this);
        navLeiste.setBackgroundColor(bg);
        wurzel.addView(navLeiste, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, 0, Gravity.BOTTOM));
        wurzel.setBackgroundColor(bg);
        if (Build.VERSION.SDK_INT >= 30) {
            getWindow().setDecorFitsSystemWindows(false);
            wurzel.setOnApplyWindowInsetsListener((v, insets) -> {
                android.graphics.Insets bars = insets.getInsets(
                        WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                android.graphics.Insets ime = insets.getInsets(WindowInsets.Type.ime());
                inhalt.setPadding(Math.max(bars.left, ime.left), bars.top,
                        Math.max(bars.right, ime.right), Math.max(bars.bottom, ime.bottom));
                FrameLayout.LayoutParams lp = (FrameLayout.LayoutParams) navLeiste.getLayoutParams();
                if (lp.height != bars.bottom) {
                    lp.height = bars.bottom;
                    navLeiste.setLayoutParams(lp);
                }
                return WindowInsets.CONSUMED;
            });
        }
        setContentView(wurzel);
        wurzel.requestApplyInsets();
    }

    @Override
    protected void onSaveInstanceState(Bundle ausgang) {
        super.onSaveInstanceState(ausgang);
        if (web != null && !fehlerSeite) web.saveState(ausgang);
    }

    @Override
    public void onConfigurationChanged(Configuration neu) {
        super.onConfigurationChanged(neu);
        boolean dunkel = (neu.uiMode & Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES;
        leistenFaerben(dunkel ? DARK_BG : LIGHT_BG, dunkel ? DARK_SURFACE : LIGHT_SURFACE);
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
        if (jsDialog != null) jsDialog.dismiss();
        if (web != null) {
            web.stopLoading();
            web.setWebViewClient(new WebViewClient());
            web.setWebChromeClient(null);
            if (web.getParent() instanceof android.view.ViewGroup) ((android.view.ViewGroup) web.getParent()).removeView(web);
            web.destroy();
            web = null;
        }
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
            if (ziel == null) return true;
            if ("fundus".equals(ziel.getScheme())) {  // «Neu laden» der Fehlerseite
                neuLaden();
                return true;
            }
            if (istApkLink(ziel)) {
                startUpdateInstall(true);
                return true;
            }
            if (eigeneSeite(ziel)) return false;
            // Eigene Adresse, aber mit http (z.B. Weiterleitung hinter dem Tailscale-Proxy): auf https heben, in der App laden.
            Uri https = aufHttpsHeben(ziel);
            if (https != null) {
                if (r.isForMainFrame() && "GET".equalsIgnoreCase(r.getMethod())) {
                    v.loadUrl(https.toString());
                    return true;
                }
                return false;
            }
            if (!r.isForMainFrame() && !r.hasGesture()) return false;  // Rahmen/Werbung ohne Tipp: nicht nach aussen springen
            openExternally(ziel);
            return true;
        }

        @Override
        public void onPageFinished(WebView v, String url) {
            if (fehlerSeite) return;
            ladeZiel = null;
            if (verlaufLeeren) {
                verlaufLeeren = false;
                v.clearHistory();
            }
        }

        @Override
        public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
            if (!r.isForMainFrame()) return;
            if (e.getErrorCode() == ERROR_UNSUPPORTED_SCHEME) return;
            nichtErreichbar(r.getUrl() != null ? r.getUrl().toString() : null);
        }
    }

    /** JavaScript-Dialoge (alert/confirm) – ohne diese Klasse liefert die WebView still «Abbrechen» (Löschen ginge nie). */
    private class Dialoge extends WebChromeClient {
        @Override
        public boolean onJsAlert(WebView v, String url, String nachricht, final JsResult res) {
            return dialog(nachricht, res, false);
        }

        @Override
        public boolean onJsConfirm(WebView v, String url, String nachricht, final JsResult res) {
            return dialog(nachricht, res, true);
        }

        private boolean dialog(String nachricht, final JsResult res, boolean frage) {
            if (isFinishing() || isDestroyed()) {
                res.cancel();
                return true;
            }
            if (jsDialog != null) jsDialog.dismiss();
            AlertDialog.Builder b = new AlertDialog.Builder(MainActivity.this)
                    .setMessage(nachricht)
                    .setCancelable(true)
                    .setOnCancelListener(d -> res.cancel())
                    .setPositiveButton(android.R.string.ok, (d, w) -> res.confirm());
            if (frage) b.setNegativeButton(android.R.string.cancel, (d, w) -> res.cancel());
            jsDialog = b.create();
            jsDialog.show();
            return true;
        }
    }

    /** Eigene Seite = https, gleicher Host (Gross-/Kleinschreibung egal) und gleicher Port wie die Adresse der App. */
    private boolean eigeneSeite(Uri ziel) {
        if (ziel == null || adresseUri == null) return false;
        return "https".equalsIgnoreCase(ziel.getScheme()) && gleicherHostPort(ziel, 443);
    }

    private boolean gleicherHostPort(Uri ziel, int standardPort) {
        String host = ziel.getHost();
        String eigen = adresseUri.getHost();
        if (host == null || eigen == null || !host.equalsIgnoreCase(eigen)) return false;
        int port = ziel.getPort() >= 0 ? ziel.getPort() : standardPort;
        int eigenPort = adresseUri.getPort() >= 0 ? adresseUri.getPort() : 443;
        return port == eigenPort;
    }

    /** http-Variante der eigenen Adresse (gleicher Host und ausdrücklich gleicher Port) → https; sonst null. */
    private Uri aufHttpsHeben(Uri ziel) {
        if (ziel == null || adresseUri == null || !"http".equalsIgnoreCase(ziel.getScheme())) return null;
        if (ziel.getPort() < 0 || !gleicherHostPort(ziel, -1)) return null;
        return ziel.buildUpon().scheme("https").build();
    }

    private boolean istApkLink(Uri ziel) {
        return ziel != null && eigeneSeite(ziel) && "/app.apk".equals(ziel.getPath());
    }

    private String startAdresse(Intent intent) {
        Uri daten = intent != null ? intent.getData() : null;
        if (daten != null) {
            if (eigeneSeite(daten)) return daten.toString();
            Uri https = aufHttpsHeben(daten);
            if (https != null) return https.toString();
        }
        return adresse + "/";
    }

    private void laden(String url, boolean erzwingen) {
        if (web == null) return;
        if (!erzwingen && !fehlerSeite && (url.equals(ladeZiel) || url.equals(web.getUrl()))) return;
        boolean ausFehler = fehlerSeite;
        fehlerSeite = false;
        verlaufLeeren = ausFehler;
        ladeZiel = url;
        web.loadUrl(url);
    }

    private void neuLaden() {
        laden(fehlgeschlagen != null && !fehlgeschlagen.isEmpty() ? fehlgeschlagen : adresse + "/", true);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        Uri daten = intent != null ? intent.getData() : null;
        if (daten != null) {
            if (istApkLink(daten)) {
                laden(adresse + "/settings", false);
                startUpdateInstall(true);
            } else {
                laden(startAdresse(intent), false);
            }
        }
    }

    private void nichtErreichbar(String url) {
        if (web == null) return;
        fehlerSeite = true;
        ladeZiel = null;
        if (url != null && (eigeneSeite(Uri.parse(url)))) fehlgeschlagen = url;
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
    }

    @Override
    public void onBackPressed() {
        if (web != null && !fehlerSeite && web.canGoBack()) web.goBack(); else super.onBackPressed();
    }

    private void adresseLesen() {
        adresse = adresse(this);
        adresseUri = adresse.isEmpty() ? null : Uri.parse(adresse);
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

    @SuppressWarnings("deprecation")
    private void leistenFaerben(int statusFarbe, int navFarbe) {
        if (isDestroyed()) return;
        boolean hellStatus = Color.luminance(statusFarbe) > 0.5f;
        boolean hellNav = Color.luminance(navFarbe) > 0.5f;
        getWindow().setBackgroundDrawable(new ColorDrawable(statusFarbe));
        if (inhalt != null && inhalt.getParent() instanceof View) ((View) inhalt.getParent()).setBackgroundColor(statusFarbe);
        if (navLeiste != null) navLeiste.setBackgroundColor(navFarbe);
        if (web != null) web.setBackgroundColor(statusFarbe);
        if (Build.VERSION.SDK_INT >= 30) {
            // Randlos: Farben liefern die Flächen hinter den Leisten (Wurzel/navLeiste); das System zeichnet nur Symbole.
            getWindow().setStatusBarColor(Color.TRANSPARENT);
            getWindow().setNavigationBarColor(Color.TRANSPARENT);
            getWindow().setStatusBarContrastEnforced(false);
            getWindow().setNavigationBarContrastEnforced(false);
            WindowInsetsController c = getWindow().getInsetsController();
            if (c != null) {
                int mask = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                        | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS;
                int flags = (hellStatus ? WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS : 0)
                        | (hellNav ? WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS : 0);
                c.setSystemBarsAppearance(flags, mask);
            }
            return;
        }
        getWindow().setStatusBarColor(statusFarbe);
        getWindow().setNavigationBarColor(navFarbe);
        if (Build.VERSION.SDK_INT >= 29) {
            getWindow().setStatusBarContrastEnforced(false);
            getWindow().setNavigationBarContrastEnforced(false);
        }
        if (Build.VERSION.SDK_INT >= 28) getWindow().setNavigationBarDividerColor(navFarbe);
        int flags = 0;
        if (hellStatus) flags |= View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR;
        if (hellNav) flags |= View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
        getWindow().getDecorView().setSystemUiVisibility(flags);
    }
}
