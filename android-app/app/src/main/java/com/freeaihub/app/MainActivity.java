package com.freeaihub.app;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.ClipData;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Bundle;
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.webkit.CookieManager;
import android.webkit.DownloadListener;
import android.webkit.PermissionRequest;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

import java.util.ArrayList;
import java.util.List;

public class MainActivity extends Activity {

    private static final String PREFS_NAME = "freeai_hub_prefs";
    private static final String KEY_SERVER_URL = "server_url";
    private static final String DEFAULT_CLOUD_URL = "https://free-ai-hub-m2b3.onrender.com/";

    private static final int REQ_RECORD_AUDIO = 1001;
    private static final int REQ_FILE_CHOOSER = 1002;

    private WebView webView;
    private LinearLayout splashOverlay;
    private ProgressBar loadingSpinner;
    private TextView statusTitle;
    private TextView statusSubtitle;
    private LinearLayout actionButtonsRow;

    private PermissionRequest pendingWebPermission;
    private ValueCallback<Uri[]> filePathCallback;
    private boolean hasPageError = false;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        Window window = getWindow();
        if (window != null) {
            window.setStatusBarColor(Color.parseColor("#0E0F12"));
            window.setNavigationBarColor(Color.parseColor("#0E0F12"));
        }

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#0E0F12"));

        webView = new WebView(this);
        webView.setBackgroundColor(Color.parseColor("#0E0F12"));
        webView.setKeepScreenOn(true);
        root.addView(
                webView,
                new FrameLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.MATCH_PARENT));

        splashOverlay = buildSplashOverlay();
        root.addView(
                splashOverlay,
                new FrameLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.MATCH_PARENT));

        setContentView(root);

        configureWebView();
        ensureAudioPermissionProactively();
        loadHubUrl(getSavedServerUrl());
    }

    private LinearLayout buildSplashOverlay() {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setGravity(Gravity.CENTER);
        box.setBackgroundColor(Color.parseColor("#0E0F12"));
        int pad = dp(28);
        box.setPadding(pad, pad, pad, pad);

        TextView badge = new TextView(this);
        badge.setText("✦ FreeAI Hub");
        badge.setTextColor(Color.parseColor("#8AB4F8"));
        badge.setTextSize(TypedValue.COMPLEX_UNIT_SP, 24);
        badge.setTypeface(Typeface.DEFAULT_BOLD);
        badge.setGravity(Gravity.CENTER);
        box.addView(badge);

        loadingSpinner = new ProgressBar(this);
        LinearLayout.LayoutParams spinLp = new LinearLayout.LayoutParams(dp(42), dp(42));
        spinLp.topMargin = dp(22);
        spinLp.bottomMargin = dp(18);
        box.addView(loadingSpinner, spinLp);

        statusTitle = new TextView(this);
        statusTitle.setText("FreeAI Hub কানেক্ট হচ্ছে...");
        statusTitle.setTextColor(Color.parseColor("#EEF0F6"));
        statusTitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 17);
        statusTitle.setTypeface(Typeface.DEFAULT_BOLD);
        statusTitle.setGravity(Gravity.CENTER);
        box.addView(statusTitle);

        statusSubtitle = new TextView(this);
        statusSubtitle.setText("ফ্রি ক্লাউড সার্ভার স্লিপ মোডে থাকলে চালু হতে ২০-৩০ সেকেন্ড সময় লাগতে পারে।");
        statusSubtitle.setTextColor(Color.parseColor("#98A0B0"));
        statusSubtitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f);
        statusSubtitle.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams subLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        subLp.topMargin = dp(8);
        box.addView(statusSubtitle, subLp);

        actionButtonsRow = new LinearLayout(this);
        actionButtonsRow.setOrientation(LinearLayout.HORIZONTAL);
        actionButtonsRow.setGravity(Gravity.CENTER);
        actionButtonsRow.setVisibility(View.GONE);
        LinearLayout.LayoutParams rowLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        rowLp.topMargin = dp(22);

        Button retryBtn = makePillButton("আবার চেষ্টা করুন", "#173A63", "#D2E7FF");
        retryBtn.setOnClickListener(v -> loadHubUrl(getSavedServerUrl()));
        actionButtonsRow.addView(retryBtn);

        Button urlBtn = makePillButton("সার্ভার URL", "#1F2229", "#EEF0F6");
        LinearLayout.LayoutParams urlLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT);
        urlLp.leftMargin = dp(10);
        urlBtn.setOnClickListener(v -> showServerUrlDialog());
        actionButtonsRow.addView(urlBtn, urlLp);

        box.addView(actionButtonsRow, rowLp);
        return box;
    }

    private Button makePillButton(String label, String bgHex, String textHex) {
        Button btn = new Button(this);
        btn.setAllCaps(false);
        btn.setText(label);
        btn.setTextColor(Color.parseColor(textHex));
        btn.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13.5f);
        GradientDrawable bg = new GradientDrawable();
        bg.setColor(Color.parseColor(bgHex));
        bg.setCornerRadius(dp(999));
        bg.setStroke(dp(1), Color.parseColor("#2E3440"));
        btn.setBackground(bg);
        btn.setPadding(dp(18), dp(10), dp(18), dp(10));
        return btn;
    }

    @SuppressLint("SetJavaScriptEnabled")
    private void configureWebView() {
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setAllowFileAccess(true);
        settings.setAllowContentAccess(true);
        settings.setLoadWithOverviewMode(true);
        settings.setUseWideViewPort(true);
        settings.setCacheMode(WebSettings.LOAD_DEFAULT);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE);
        String defaultUa = settings.getUserAgentString();
        settings.setUserAgentString(defaultUa + " FreeAIHubAndroid/1.0");

        CookieManager cookieManager = CookieManager.getInstance();
        cookieManager.setAcceptCookie(true);
        cookieManager.setAcceptThirdPartyCookies(webView, true);

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (uri == null) return false;
                String scheme = uri.getScheme() != null ? uri.getScheme().toLowerCase() : "";
                if (!scheme.equals("http") && !scheme.equals("https")) {
                    try {
                        startActivity(new Intent(Intent.ACTION_VIEW, uri));
                    } catch (Exception ignored) {
                    }
                    return true;
                }
                Uri hubUri = Uri.parse(getSavedServerUrl());
                String hubHost = hubUri.getHost() != null ? hubUri.getHost().toLowerCase() : "";
                String targetHost = uri.getHost() != null ? uri.getHost().toLowerCase() : "";
                if (!hubHost.isEmpty() && !targetHost.equals(hubHost)) {
                    try {
                        startActivity(new Intent(Intent.ACTION_VIEW, uri));
                        return true;
                    } catch (Exception ignored) {
                    }
                }
                return false;
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                if (!hasPageError) {
                    splashOverlay.animate()
                            .alpha(0f)
                            .setDuration(220)
                            .withEndAction(() -> splashOverlay.setVisibility(View.GONE))
                            .start();
                }
            }

            @Override
            public void onReceivedError(
                    WebView view,
                    WebResourceRequest request,
                    WebResourceError error) {
                super.onReceivedError(view, request, error);
                if (request != null && request.isForMainFrame()) {
                    hasPageError = true;
                    splashOverlay.setAlpha(1f);
                    splashOverlay.setVisibility(View.VISIBLE);
                    loadingSpinner.setVisibility(View.GONE);
                    statusTitle.setText("সার্ভারের সাথে সংযোগ করা যায়নি");
                    statusSubtitle.setText("ইন্টারনেট কানেকশন চেক করুন অথবা কয়েক সেকেন্ড পর আবার চেষ্টা করুন।");
                    actionButtonsRow.setVisibility(View.VISIBLE);
                }
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                runOnUiThread(() -> handleWebPermissionRequest(request));
            }

            @Override
            public boolean onShowFileChooser(
                    WebView webView,
                    ValueCallback<Uri[]> filePathCallback,
                    FileChooserParams fileChooserParams) {
                if (MainActivity.this.filePathCallback != null) {
                    MainActivity.this.filePathCallback.onReceiveValue(null);
                }
                MainActivity.this.filePathCallback = filePathCallback;

                Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
                intent.addCategory(Intent.CATEGORY_OPENABLE);
                intent.setType("*/*");
                intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                try {
                    startActivityForResult(Intent.createChooser(intent, "ফাইল বা ছবি বেছে নিন"), REQ_FILE_CHOOSER);
                    return true;
                } catch (Exception e) {
                    MainActivity.this.filePathCallback = null;
                    return false;
                }
            }
        });

        webView.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(
                    String url,
                    String userAgent,
                    String contentDisposition,
                    String mimetype,
                    long contentLength) {
                try {
                    Intent intent = new Intent(Intent.ACTION_VIEW, Uri.parse(url));
                    startActivity(intent);
                } catch (Exception ignored) {
                }
            }
        });
    }

    private void handleWebPermissionRequest(PermissionRequest request) {
        boolean needsMic = false;
        for (String res : request.getResources()) {
            if (PermissionRequest.RESOURCE_AUDIO_CAPTURE.equals(res)) {
                needsMic = true;
                break;
            }
        }
        if (!needsMic) {
            request.grant(request.getResources());
            return;
        }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
            request.grant(request.getResources());
        } else {
            pendingWebPermission = request;
            requestPermissions(
                    new String[]{
                            Manifest.permission.RECORD_AUDIO,
                            Manifest.permission.MODIFY_AUDIO_SETTINGS
                    },
                    REQ_RECORD_AUDIO);
        }
    }

    private void ensureAudioPermissionProactively() {
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(
                    new String[]{
                            Manifest.permission.RECORD_AUDIO,
                            Manifest.permission.MODIFY_AUDIO_SETTINGS
                    },
                    REQ_RECORD_AUDIO);
        }
    }

    @Override
    public void onRequestPermissionsResult(
            int requestCode,
            String[] permissions,
            int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQ_RECORD_AUDIO && pendingWebPermission != null) {
            boolean granted = false;
            if (grantResults != null) {
                for (int i = 0; i < permissions.length && i < grantResults.length; i++) {
                    if (Manifest.permission.RECORD_AUDIO.equals(permissions[i])
                            && grantResults[i] == PackageManager.PERMISSION_GRANTED) {
                        granted = true;
                        break;
                    }
                }
            }
            if (granted) {
                pendingWebPermission.grant(pendingWebPermission.getResources());
            } else {
                pendingWebPermission.deny();
            }
            pendingWebPermission = null;
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_FILE_CHOOSER) {
            if (filePathCallback == null) return;
            Uri[] results = null;
            if (resultCode == Activity.RESULT_OK && data != null) {
                if (data.getClipData() != null) {
                    ClipData clip = data.getClipData();
                    List<Uri> uris = new ArrayList<>();
                    for (int i = 0; i < clip.getItemCount(); i++) {
                        Uri u = clip.getItemAt(i).getUri();
                        if (u != null) uris.add(u);
                    }
                    results = uris.toArray(new Uri[0]);
                } else if (data.getData() != null) {
                    results = new Uri[]{data.getData()};
                }
            }
            filePathCallback.onReceiveValue(results);
            filePathCallback = null;
        }
    }

    private void loadHubUrl(String url) {
        hasPageError = false;
        splashOverlay.setAlpha(1f);
        splashOverlay.setVisibility(View.VISIBLE);
        loadingSpinner.setVisibility(View.VISIBLE);
        statusTitle.setText("FreeAI Hub কানেক্ট হচ্ছে...");
        statusSubtitle.setText("ফ্রি ক্লাউড সার্ভার স্লিপ মোডে থাকলে চালু হতে ২০-৩০ সেকেন্ড সময় লাগতে পারে।");
        actionButtonsRow.setVisibility(View.GONE);
        webView.loadUrl(url);
    }

    private String getSavedServerUrl() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String saved = prefs.getString(KEY_SERVER_URL, DEFAULT_CLOUD_URL);
        if (saved == null || saved.trim().isEmpty()) {
            return DEFAULT_CLOUD_URL;
        }
        return saved.trim();
    }

    private void showServerUrlDialog() {
        EditText input = new EditText(this);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setText(getSavedServerUrl());
        input.setSelection(input.getText().length());

        new AlertDialog.Builder(this)
                .setTitle("FreeAI Hub সার্ভার URL")
                .setMessage("ক্লাউড লিংক বা লোকাল সার্ভার ঠিকানা দিন:")
                .setView(input)
                .setPositiveButton("সেভ ও কানেক্ট", (d, w) -> {
                    String next = input.getText().toString().trim();
                    if (!next.isEmpty()) {
                        if (!next.startsWith("http://") && !next.startsWith("https://")) {
                            next = "https://" + next;
                        }
                        getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                                .edit()
                                .putString(KEY_SERVER_URL, next)
                                .apply();
                        loadHubUrl(next);
                    }
                })
                .setNeutralButton("ডিফল্ট ক্লাউড", (d, w) -> {
                    getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                            .edit()
                            .putString(KEY_SERVER_URL, DEFAULT_CLOUD_URL)
                            .apply();
                    loadHubUrl(DEFAULT_CLOUD_URL);
                })
                .setNegativeButton("বাতিল", null)
                .show();
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onDestroy() {
        if (webView != null) {
            webView.destroy();
        }
        super.onDestroy();
    }

    private int dp(float value) {
        return Math.round(
                TypedValue.applyDimension(
                        TypedValue.COMPLEX_UNIT_DIP,
                        value,
                        getResources().getDisplayMetrics()));
    }
}
