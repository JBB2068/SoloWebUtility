package com.sololink.viewer;

import android.Manifest;
import android.app.Activity;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.hardware.usb.UsbManager;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkInfo;
import android.net.NetworkRequest;
import android.net.wifi.ScanResult;
import android.net.wifi.WifiConfiguration;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import android.net.wifi.WifiNetworkSpecifier;
import android.net.wifi.WifiNetworkSuggestion;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.PatternMatcher;
import android.os.SystemClock;
import android.provider.Settings;
import android.util.Base64;
import android.util.Log;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;

import org.json.JSONObject;

public class MainActivity extends Activity {

    private static final String TAG = "SoloLinkViewer";
    private static final String SSID_PREFIX = "sololink_";
    private static final String WIFI_PASSKEY = "sololink";
    private static final int PERMISSION_REQ_CODE = 101;
    private static final int GPS_PERMISSION_REQ_CODE = 102;
    // Phone GPS for the Cockpit's Follow: every fix is handed to the page, which posts it to the Solo
    private static final long PILOT_GPS_INTERVAL_MS = 200;

    // UI elements
    private WebView webView;
    private View statusOverlay;
    private View topBarControls;
    private ProgressBar loadProgressBar;
    private ProgressBar statusSpinner;
    private TextView txtStatus;
    private TextView txtDetails;
    private Button btnRetry;
    private Button btnWifiSettings;
    private Button btnQuickRefresh;
    private Button btnQuickReconnect;

    // Managers & state
    private WifiManager wifiManager;
    private ConnectivityManager connectivityManager;
    private ConnectivityManager.NetworkCallback networkCallback;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private boolean isRegisteredReceiver = false;
    private boolean isConnecting = false;
    private boolean isPageLoaded = false;
    private int loadCount = 0;                 // only the newest search for the website may load a page
    private long backPressedTime = 0;
    private String matchedSsid = null;
    private Runnable pageRetryRunnable;
    private LocationManager locationManager;
    private boolean isPilotGpsOn = false;
    private boolean hasPilotFix = false;
    // RTK base: a GNSS receiver on the phone's USB port; its RTCM goes to window.soloViewerRtcm(...)
    private volatile RtkBaseReader rtkBaseReader;
    private String rtkState = "none";
    private String rtkDevice = "";
    private String rtkMessage = "";
    private String rtkInfo = "{}";

    // The phone's GPS fixes -> window.soloViewerPilotFix(...) in the page (Cockpit Follow).
    // All four methods are implemented: before Android 11 they are abstract.
    private final LocationListener pilotGpsListener = new LocationListener() {
        @Override
        public void onLocationChanged(Location loc) {
            sendPilotFixToPage(loc);
        }

        @Override
        public void onStatusChanged(String provider, int status, Bundle extras) {}

        @Override
        public void onProviderEnabled(String provider) {
            sendPilotGpsStatusToPage();
        }

        @Override
        public void onProviderDisabled(String provider) {
            hasPilotFix = false;
            sendPilotGpsStatusToPage();
        }
    };

    private final BroadcastReceiver wifiScanReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            if (WifiManager.SCAN_RESULTS_AVAILABLE_ACTION.equals(intent.getAction())) {
                boolean success = intent.getBooleanExtra(WifiManager.EXTRA_RESULTS_UPDATED, false);
                handleScanResults(success);
            }
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        // Keep display awake while viewing Solo telemetry/controls
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);

        setContentView(R.layout.activity_main);

        applyImmersiveFullScreen();
        initViews();
        setupWebView();

        wifiManager = (WifiManager) getApplicationContext().getSystemService(Context.WIFI_SERVICE);
        connectivityManager = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
        locationManager = (LocationManager) getSystemService(Context.LOCATION_SERVICE);
        startRtkBase();

        // Check if device is already connected to SoloLink Wi-Fi
        if (checkIfAlreadyConnectedToSoloLink()) {
            updateStatus("Connected to SoloLink!", "Looking for the web console...", true);
            bindToCurrentWifiAndLoadPage();
            // No Wi-Fi scan needed, but Follow still needs the phone's precise location
            if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
                requestPermissions(new String[] { Manifest.permission.ACCESS_FINE_LOCATION,
                        Manifest.permission.ACCESS_COARSE_LOCATION }, GPS_PERMISSION_REQ_CODE);
            }
            return;
        }

        // Check permissions and start discovery
        if (checkPermissions()) {
            startSoloLinkDiscovery();
        } else {
            requestPermissions();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        startPilotGps();
    }

    @Override
    protected void onPause() {
        // Android stops background GPS anyway; the Solo ends Follow 2 s after the last fix
        stopPilotGps();
        super.onPause();
    }

    private void startPilotGps() {
        if (isPilotGpsOn || locationManager == null
                || checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            return;
        }
        try {
            // GPS only: network positions can jump tens of metres, and the Solo has no internet anyway
            locationManager.requestLocationUpdates(LocationManager.GPS_PROVIDER, PILOT_GPS_INTERVAL_MS, 0f,
                    pilotGpsListener, Looper.getMainLooper());
            isPilotGpsOn = true;
            hasPilotFix = false;
            Log.i(TAG, "Phone GPS on for Follow");
        } catch (SecurityException | IllegalArgumentException e) {
            Log.w(TAG, "Phone GPS not available: " + e.getMessage());
        }
        sendPilotGpsStatusToPage();
    }

    // Why the page gets no fixes, for the Cockpit's Follow message:
    // no_permission / approximate / off / unavailable / waiting / ok
    private String pilotGpsStatus() {
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            return checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED
                    ? "approximate" : "no_permission";
        }
        if (locationManager == null) return "unavailable";
        try {
            if (!locationManager.isProviderEnabled(LocationManager.GPS_PROVIDER)) return "off";
        } catch (Exception e) {
            return "unavailable";
        }
        if (!isPilotGpsOn) return "unavailable";
        return hasPilotFix ? "ok" : "waiting";
    }

    private void sendPilotGpsStatusToPage() {
        if (!isPageLoaded || webView == null) return;
        webView.evaluateJavascript("window.soloViewerGpsStatus&&window.soloViewerGpsStatus('"
                + pilotGpsStatus() + "')", null);
    }

    private void stopPilotGps() {
        if (!isPilotGpsOn || locationManager == null) return;
        try {
            locationManager.removeUpdates(pilotGpsListener);
        } catch (Exception ignored) {}
        isPilotGpsOn = false;
    }

    private void sendPilotFixToPage(Location loc) {
        if (!isPageLoaded || webView == null || loc == null || !loc.hasAccuracy()) return;
        if (!hasPilotFix) {
            hasPilotFix = true;
            sendPilotGpsStatusToPage();
        }
        long ageMs = (SystemClock.elapsedRealtimeNanos() - loc.getElapsedRealtimeNanos()) / 1000000L;
        String js = String.format(Locale.US,
                "window.soloViewerPilotFix&&window.soloViewerPilotFix({lat:%.8f,lon:%.8f,accuracy:%.1f,"
                        + "speed:%s,bearing:%s,age_ms:%d})",
                loc.getLatitude(), loc.getLongitude(), loc.getAccuracy(),
                loc.hasSpeed() ? String.format(Locale.US, "%.2f", loc.getSpeed()) : "null",
                loc.hasBearing() ? String.format(Locale.US, "%.1f", loc.getBearing()) : "null",
                Math.max(0L, ageMs));
        webView.evaluateJavascript(js, null);
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) {
            applyImmersiveFullScreen();
        }
    }

    private void applyImmersiveFullScreen() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            getWindow().setDecorFitsSystemWindows(false);
            WindowInsetsController controller = getWindow().getInsetsController();
            if (controller != null) {
                controller.hide(WindowInsets.Type.statusBars() | WindowInsets.Type.navigationBars());
                controller.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
            }
        } else {
            View decorView = getWindow().getDecorView();
            decorView.setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_FULLSCREEN
            );
        }
    }

    private void initViews() {
        webView = findViewById(R.id.webView);
        statusOverlay = findViewById(R.id.statusOverlay);
        topBarControls = findViewById(R.id.topBarControls);
        loadProgressBar = findViewById(R.id.loadProgressBar);
        statusSpinner = findViewById(R.id.statusSpinner);
        txtStatus = findViewById(R.id.txtStatus);
        txtDetails = findViewById(R.id.txtDetails);
        btnRetry = findViewById(R.id.btnRetry);
        btnWifiSettings = findViewById(R.id.btnWifiSettings);
        btnQuickRefresh = findViewById(R.id.btnQuickRefresh);
        btnQuickReconnect = findViewById(R.id.btnQuickReconnect);

        btnRetry.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                isConnecting = false;
                startSoloLinkDiscovery();
            }
        });

        btnWifiSettings.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                try {
                    startActivity(new Intent(Settings.ACTION_WIFI_SETTINGS));
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "Unable to open Wi-Fi settings", Toast.LENGTH_SHORT).show();
                }
            }
        });

        btnQuickRefresh.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                if (webView != null) {
                    webView.reload();
                }
            }
        });

        btnQuickReconnect.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                isConnecting = false;
                isPageLoaded = false;
                statusOverlay.setVisibility(View.VISIBLE);
                topBarControls.setVisibility(View.GONE);
                startSoloLinkDiscovery();
            }
        });
    }

    private void setupWebView() {
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setUseWideViewPort(true);
        settings.setLoadWithOverviewMode(true);
        settings.setAllowFileAccess(true);
        settings.setAllowContentAccess(true);
        settings.setSupportZoom(true);
        settings.setBuiltInZoomControls(true);
        settings.setDisplayZoomControls(false);
        settings.setMediaPlaybackRequiresUserGesture(false);

        // The Cockpit's "Set up base" button: window.SoloViewerRtk.setupBase(seconds, metres)
        webView.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public String setupBase(int minDurationS, double accuracyLimitM) {
                RtkBaseReader r = rtkBaseReader;
                if (r == null) return "The base reader is not running.";
                long dur = Math.max(10, Math.min(3600, minDurationS));
                double acc = Math.max(0.1, Math.min(50.0, accuracyLimitM));
                String err = r.setupBase(dur, acc);
                return err == null ? "ok" : err;
            }
        }, "SoloViewerRtk");

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            settings.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        }

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onProgressChanged(WebView view, int newProgress) {
                if (newProgress < 100) {
                    loadProgressBar.setVisibility(View.VISIBLE);
                    loadProgressBar.setProgress(newProgress);
                } else {
                    loadProgressBar.setVisibility(View.GONE);
                }
            }
        });

        webView.setWebViewClient(new WebViewClient() {
            // Keep all navigation within WebView, never load external browser!
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                return false;
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                return false;
            }

            @Override
            public void onPageStarted(WebView view, String url, Bitmap favicon) {
                Log.d(TAG, "onPageStarted: " + url);
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                Log.d(TAG, "onPageFinished: " + url);
                isPageLoaded = true;
                sendPilotGpsStatusToPage();
                sendRtkStatusToPage();
                // Once page has finished loading, reveal full screen WebView and discreet controls
                statusOverlay.setVisibility(View.GONE);
                webView.setVisibility(View.VISIBLE);
                topBarControls.setVisibility(View.VISIBLE);
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && request.isForMainFrame()) {
                    handlePageLoadError("Error loading " + request.getUrl() + ": " + error.getDescription());
                }
            }

            @Override
            public void onReceivedError(WebView view, int errorCode, String description, String failingUrl) {
                handlePageLoadError("Error loading " + failingUrl + ": " + description);
            }
        });
    }

    private void handlePageLoadError(String errMsg) {
        Log.w(TAG, "handlePageLoadError: " + errMsg);
        if (!isPageLoaded) {
            updateStatus("Waiting for Solo Web Server...",
                    "Connected to SoloLink, but the website is not responding yet.\nRetrying in 3 seconds...", true);
            statusOverlay.setVisibility(View.VISIBLE);

            if (pageRetryRunnable != null) {
                mainHandler.removeCallbacks(pageRetryRunnable);
            }
            pageRetryRunnable = new Runnable() {
                @Override
                public void run() {
                    loadSoloWeb();
                }
            };
            mainHandler.postDelayed(pageRetryRunnable, 3000);
        }
    }

    private void loadSoloWeb() {
        // the Controller's address first, the Solo's when the Controller has no website (WebAddress)
        final int mine = ++loadCount;
        updateStatus("Loading Solo Interface...", "Looking for the web console...", true);
        new Thread(new Runnable() {
            @Override
            public void run() {
                final String address = WebAddress.pick(WebAddress.TIMEOUT_MS, WebAddress.CONTROLLER, WebAddress.SOLO);
                mainHandler.post(new Runnable() {
                    @Override
                    public void run() {
                        if (mine != loadCount || isFinishing() || isDestroyed()) return;
                        if (address == null) {
                            handlePageLoadError("no website at the Controller or the Solo");
                            return;
                        }
                        Log.i(TAG, "Loading URL: " + address);
                        updateStatus("Loading Solo Interface...", address, true);
                        webView.loadUrl(address);
                    }
                });
            }
        }, "web-address").start();
    }

    private boolean checkPermissions() {
        List<String> needed = new ArrayList<String>();
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            needed.add(Manifest.permission.ACCESS_FINE_LOCATION);
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (checkSelfPermission(Manifest.permission.NEARBY_WIFI_DEVICES) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.NEARBY_WIFI_DEVICES);
            }
        }
        return needed.isEmpty();
    }

    private void requestPermissions() {
        List<String> list = new ArrayList<String>();
        list.add(Manifest.permission.ACCESS_FINE_LOCATION);
        list.add(Manifest.permission.ACCESS_COARSE_LOCATION);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            list.add(Manifest.permission.NEARBY_WIFI_DEVICES);
        }
        requestPermissions(list.toArray(new String[0]), PERMISSION_REQ_CODE);
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == GPS_PERMISSION_REQ_CODE) {
            startPilotGps();
            sendPilotGpsStatusToPage();
            return;
        }
        if (requestCode == PERMISSION_REQ_CODE) {
            boolean allGranted = true;
            for (int res : grantResults) {
                if (res != PackageManager.PERMISSION_GRANTED) {
                    allGranted = false;
                    break;
                }
            }
            if (allGranted || checkPermissions()) {
                startPilotGps();
                startSoloLinkDiscovery();
            } else {
                updateStatus("Permission Required",
                        "Location / Wi-Fi permissions are needed to scan and connect to SoloLink.", false);
            }
        }
    }

    private boolean checkIfAlreadyConnectedToSoloLink() {
        try {
            if (wifiManager != null) {
                WifiInfo info = wifiManager.getConnectionInfo();
                if (info != null && info.getSSID() != null) {
                    String ssid = cleanSsid(info.getSSID());
                    if (isSoloLinkSsid(ssid)) {
                        matchedSsid = ssid;
                        Log.i(TAG, "Already connected to SoloLink: " + ssid);
                        return true;
                    }
                }
            }
        } catch (Exception e) {
            Log.e(TAG, "Error checking current connection: " + e.getMessage());
        }
        return false;
    }

    private void bindToCurrentWifiAndLoadPage() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && connectivityManager != null) {
            for (Network net : connectivityManager.getAllNetworks()) {
                NetworkCapabilities caps = connectivityManager.getNetworkCapabilities(net);
                if (caps != null && caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)) {
                    connectivityManager.bindProcessToNetwork(net);
                    Log.i(TAG, "Bound process to active Wi-Fi network");
                    break;
                }
            }
        }
        loadSoloWeb();
    }

    private void startSoloLinkDiscovery() {
        if (checkIfAlreadyConnectedToSoloLink()) {
            bindToCurrentWifiAndLoadPage();
            return;
        }

        updateStatus("Scanning for SoloLink...", "Looking for network beginning with \"sololink_\"...", true);

        // Ensure Wi-Fi is enabled
        if (wifiManager != null && !wifiManager.isWifiEnabled()) {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
                wifiManager.setWifiEnabled(true);
            } else {
                Toast.makeText(this, "Please enable Wi-Fi", Toast.LENGTH_SHORT).show();
            }
        }

        // Register receiver for scan results
        if (!isRegisteredReceiver) {
            registerReceiver(wifiScanReceiver, new IntentFilter(WifiManager.SCAN_RESULTS_AVAILABLE_ACTION));
            isRegisteredReceiver = true;
        }

        // Trigger immediate scan and also inspect current cache
        if (wifiManager != null) {
            boolean scanStarted = wifiManager.startScan();
            Log.d(TAG, "startScan returned: " + scanStarted);
            handleScanResults(scanStarted);
        }
    }

    private void handleScanResults(boolean updated) {
        if (isConnecting || isPageLoaded) {
            return;
        }

        try {
            List<ScanResult> results = wifiManager != null ? wifiManager.getScanResults() : null;
            if (results != null && !results.isEmpty()) {
                ScanResult bestMatch = null;
                for (ScanResult r : results) {
                    if (r.SSID != null && isSoloLinkSsid(r.SSID)) {
                        if (bestMatch == null || r.level > bestMatch.level) {
                            bestMatch = r;
                        }
                    }
                }

                if (bestMatch != null) {
                    matchedSsid = cleanSsid(bestMatch.SSID);
                    Log.i(TAG, "Found SoloLink network: " + matchedSsid + " (RSSI: " + bestMatch.level + " dBm)");
                    connectToSoloLink(matchedSsid);
                    return;
                }
            }
        } catch (SecurityException se) {
            Log.e(TAG, "SecurityException on getScanResults: " + se.getMessage());
        }

        // If scan didn't find it yet on Android 10+, we can initiate pattern specifier request as well
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && !isConnecting) {
            connectUsingNetworkSpecifier(null);
        } else {
            updateStatus("Searching for SoloLink...",
                    "No \"sololink_*\" network seen yet. Ensure Solo is powered on.", true);
        }
    }

    private boolean isSoloLinkSsid(String rawSsid) {
        if (rawSsid == null) return false;
        String s = cleanSsid(rawSsid).toLowerCase();
        return s.startsWith(SSID_PREFIX.toLowerCase());
    }

    private String cleanSsid(String ssid) {
        if (ssid != null && ssid.startsWith("\"") && ssid.endsWith("\"") && ssid.length() >= 2) {
            return ssid.substring(1, ssid.length() - 1);
        }
        return ssid;
    }

    private synchronized void connectToSoloLink(final String targetSsid) {
        if (isConnecting) return;
        isConnecting = true;

        updateStatus("Connecting to SoloLink...",
                "SSID: " + (targetSsid != null ? targetSsid : "sololink_*") + "\nPasskey: " + WIFI_PASSKEY, true);

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            connectUsingNetworkSpecifier(targetSsid);
        } else {
            connectLegacyWifi(targetSsid);
        }
    }

    private void connectUsingNetworkSpecifier(final String targetSsid) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return;

        try {
            WifiNetworkSpecifier.Builder specBuilder = new WifiNetworkSpecifier.Builder();

            if (targetSsid != null && !targetSsid.isEmpty()) {
                specBuilder.setSsid(targetSsid);
            } else {
                specBuilder.setSsidPattern(new PatternMatcher(SSID_PREFIX, PatternMatcher.PATTERN_PREFIX));
            }
            specBuilder.setWpa2Passphrase(WIFI_PASSKEY);

            NetworkRequest request = new NetworkRequest.Builder()
                    .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
                    .removeCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) // Solo drone has no internet!
                    .setNetworkSpecifier(specBuilder.build())
                    .build();

            if (networkCallback != null && connectivityManager != null) {
                try {
                    connectivityManager.unregisterNetworkCallback(networkCallback);
                } catch (Exception ignored) {}
            }

            networkCallback = new ConnectivityManager.NetworkCallback() {
                @Override
                public void onAvailable(Network network) {
                    super.onAvailable(network);
                    Log.i(TAG, "NetworkCallback: onAvailable. Binding process to network.");
                    connectivityManager.bindProcessToNetwork(network);

                    mainHandler.post(new Runnable() {
                        @Override
                        public void run() {
                            updateStatus("Connected to SoloLink!",
                                    "Network bound. Looking for the web console...", true);
                            loadSoloWeb();
                        }
                    });
                }

                @Override
                public void onUnavailable() {
                    super.onUnavailable();
                    Log.w(TAG, "NetworkCallback: onUnavailable");
                    mainHandler.post(new Runnable() {
                        @Override
                        public void run() {
                            isConnecting = false;
                            updateStatus("Connection Unavailable",
                                    "Could not connect to SoloLink. Make sure Solo Wi-Fi is reachable.", false);
                        }
                    });
                }

                @Override
                public void onLost(Network network) {
                    super.onLost(network);
                    Log.w(TAG, "NetworkCallback: onLost");
                    mainHandler.post(new Runnable() {
                        @Override
                        public void run() {
                            if (isPageLoaded) {
                                Toast.makeText(MainActivity.this, "SoloLink Wi-Fi connection lost", Toast.LENGTH_LONG).show();
                            }
                        }
                    });
                }
            };

            connectivityManager.requestNetwork(request, networkCallback);

            // Also add WifiNetworkSuggestion as helper on Android 10+
            if (targetSsid != null && wifiManager != null) {
                WifiNetworkSuggestion suggestion = new WifiNetworkSuggestion.Builder()
                        .setSsid(targetSsid)
                        .setWpa2Passphrase(WIFI_PASSKEY)
                        .setIsAppInteractionRequired(false)
                        .build();
                wifiManager.addNetworkSuggestions(Collections.singletonList(suggestion));
            }

        } catch (Exception e) {
            Log.e(TAG, "Exception in connectUsingNetworkSpecifier: " + e.getMessage(), e);
            updateStatus("Connection Error", e.getMessage(), false);
            isConnecting = false;
        }
    }

    @SuppressWarnings("deprecation")
    private void connectLegacyWifi(final String targetSsid) {
        if (wifiManager == null || targetSsid == null) return;

        try {
            WifiConfiguration conf = new WifiConfiguration();
            conf.SSID = "\"" + targetSsid + "\"";
            conf.preSharedKey = "\"" + WIFI_PASSKEY + "\"";
            conf.status = WifiConfiguration.Status.ENABLED;
            conf.allowedKeyManagement.set(WifiConfiguration.KeyMgmt.WPA_PSK);
            conf.allowedProtocols.set(WifiConfiguration.Protocol.RSN);
            conf.allowedProtocols.set(WifiConfiguration.Protocol.WPA);

            int netId = wifiManager.addNetwork(conf);
            if (netId == -1) {
                List<WifiConfiguration> list = wifiManager.getConfiguredNetworks();
                if (list != null) {
                    for (WifiConfiguration i : list) {
                        if (i.SSID != null && i.SSID.equals("\"" + targetSsid + "\"")) {
                            netId = i.networkId;
                            break;
                        }
                    }
                }
            }

            if (netId != -1) {
                wifiManager.disconnect();
                wifiManager.enableNetwork(netId, true);
                wifiManager.reconnect();

                // Wait a few seconds for connection and bind process
                mainHandler.postDelayed(new Runnable() {
                    @Override
                    public void run() {
                        bindToCurrentWifiAndLoadPage();
                    }
                }, 4000);
            } else {
                updateStatus("Failed to configure Wi-Fi", "Could not add network configuration.", false);
                isConnecting = false;
            }
        } catch (Exception e) {
            Log.e(TAG, "Error in connectLegacyWifi: " + e.getMessage(), e);
            updateStatus("Connection Error", e.getMessage(), false);
            isConnecting = false;
        }
    }

    private void updateStatus(final String title, final String details, final boolean inProgress) {
        runOnUiThread(new Runnable() {
            @Override
            public void run() {
                if (txtStatus != null) txtStatus.setText(title);
                if (txtDetails != null) txtDetails.setText(details);
                if (statusSpinner != null) {
                    statusSpinner.setVisibility(inProgress ? View.VISIBLE : View.GONE);
                }
            }
        });
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
            return;
        }

        if (System.currentTimeMillis() - backPressedTime < 2000) {
            super.onBackPressed();
        } else {
            backPressedTime = System.currentTimeMillis();
            Toast.makeText(this, "Press Back again to exit", Toast.LENGTH_SHORT).show();
        }
    }

    // Plugging the base in while the app runs (the manifest's USB_DEVICE_ATTACHED filter, singleTop)
    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (intent != null && UsbManager.ACTION_USB_DEVICE_ATTACHED.equals(intent.getAction()) && rtkBaseReader != null) {
            rtkBaseReader.scan();
        }
    }

    private void startRtkBase() {
        rtkBaseReader = new RtkBaseReader(this, new RtkBaseReader.Listener() {
            @Override
            public void onRtcmFrames(final List<byte[]> frames) {
                mainHandler.post(new Runnable() {
                    @Override
                    public void run() {
                        sendRtcmToPage(frames);
                    }
                });
            }

            @Override
            public void onRtkInfo(final String json) {
                mainHandler.post(new Runnable() {
                    @Override
                    public void run() {
                        rtkInfo = json != null ? json : "{}";
                        sendRtkStatusToPage();
                    }
                });
            }

            @Override
            public void onRtkState(final String state, final String device, final String message) {
                mainHandler.post(new Runnable() {
                    @Override
                    public void run() {
                        rtkState = state;
                        rtkDevice = device != null ? device : "";
                        rtkMessage = message != null ? message : "";
                        if ("none".equals(state)) rtkInfo = "{}";
                        sendRtkStatusToPage();
                    }
                });
            }
        });
        rtkBaseReader.start();
    }

    // Whole RTCM frames, base64, about once a second. Without a loaded page they are dropped:
    // corrections are only useful while fresh.
    private void sendRtcmToPage(List<byte[]> frames) {
        if (!isPageLoaded || webView == null || frames == null || frames.isEmpty()) return;
        StringBuilder js = new StringBuilder("window.soloViewerRtcm&&window.soloViewerRtcm({frames:[");
        for (int i = 0; i < frames.size(); i++) {
            if (i > 0) js.append(',');
            js.append('\'').append(Base64.encodeToString(frames.get(i), Base64.NO_WRAP)).append('\'');
        }
        js.append("]})");
        webView.evaluateJavascript(js.toString(), null);
    }

    private void sendRtkStatusToPage() {
        if (!isPageLoaded || webView == null) return;
        webView.evaluateJavascript("window.soloViewerRtkStatus&&window.soloViewerRtkStatus({state:"
                + JSONObject.quote(rtkState) + ",device:" + JSONObject.quote(rtkDevice)
                + ",message:" + JSONObject.quote(rtkMessage) + ",info:" + rtkInfo + "})", null);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        stopPilotGps();
        if (rtkBaseReader != null) {
            rtkBaseReader.stop();
            rtkBaseReader = null;
        }
        if (isRegisteredReceiver) {
            try {
                unregisterReceiver(wifiScanReceiver);
            } catch (Exception ignored) {}
            isRegisteredReceiver = false;
        }
        if (networkCallback != null && connectivityManager != null) {
            try {
                connectivityManager.unregisterNetworkCallback(networkCallback);
            } catch (Exception ignored) {}
            networkCallback = null;
        }
        if (pageRetryRunnable != null) {
            mainHandler.removeCallbacks(pageRetryRunnable);
        }
        if (webView != null) {
            webView.destroy();
        }
    }
}
