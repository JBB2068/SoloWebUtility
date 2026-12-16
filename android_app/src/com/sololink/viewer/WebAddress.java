package com.sololink.viewer;

import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;

/**
 * Where the web utility is: at the Controller (10.1.1.1) when its package passes the website on, else at the
 * Solo (10.1.1.10). Asked again for every load. Plain Java, so it is tested without a phone.
 */
final class WebAddress {
    static final String CONTROLLER = "http://10.1.1.1";
    static final String SOLO = "http://10.1.1.10";
    static final int TIMEOUT_MS = 2500;

    private WebAddress() {}

    /** The first address where the utility answers, or null. Takes up to two timeouts each: not on the UI thread. */
    static String pick(int timeoutMs, String... addresses) {
        for (String a : addresses) {
            if (answers(a, timeoutMs)) return a;
        }
        return null;
    }

    /** The Controller passes this request on to the Solo, so a yes there means that both are ready. */
    static boolean answers(String address, int timeoutMs) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(address + "/api/version").openConnection();
            c.setConnectTimeout(timeoutMs);
            c.setReadTimeout(timeoutMs);
            c.setUseCaches(false);
            c.setInstanceFollowRedirects(false);
            if (c.getResponseCode() != 200) return false;
            byte[] buf = new byte[512];
            int n = 0;
            InputStream in = c.getInputStream();
            while (n < buf.length) {
                int r = in.read(buf, n, buf.length - n);
                if (r < 0) break;
                n += r;
            }
            // some other web server may be there: only the utility's answer counts
            String text = new String(buf, 0, n, "UTF-8").trim();
            return text.startsWith("{") && text.contains("\"version\"");
        } catch (Exception e) {
            return false;
        } finally {
            if (c != null) c.disconnect();
        }
    }
}