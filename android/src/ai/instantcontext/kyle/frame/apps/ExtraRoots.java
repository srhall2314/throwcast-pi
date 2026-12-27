package ai.instantcontext.kyle.frame.apps;

import java.io.InputStream;
import java.security.KeyStore;
import java.security.cert.CertificateException;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.ArrayList;
import java.util.List;

import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManager;
import javax.net.ssl.TrustManagerFactory;
import javax.net.ssl.X509TrustManager;

/**
 * Trust the system's CAs plus a few bundled roots. Android 6 (the frame) has no
 * ISRG Root X1, so Let's Encrypt sites (ESPN's API among them) fail the handshake,
 * and API 23 has no network_security_config. Only the source proxy uses this;
 * hostname verification is unchanged (HttpsURLConnection's default verifier).
 */
public final class ExtraRoots {
    private ExtraRoots() {}

    /** An SSLSocketFactory that trusts the system CAs, then the PEM roots given. */
    public static SSLSocketFactory factory(List<InputStream> pems) throws Exception {
        SSLContext ctx = SSLContext.getInstance("TLS");
        ctx.init(null, new TrustManager[] { trust(pems) }, null);
        return ctx.getSocketFactory();
    }

    /** The trust manager behind factory: the system's CAs first, then the PEM roots. */
    public static X509TrustManager trust(List<InputStream> pems) throws Exception {
        final X509TrustManager system = trustManager(null);
        KeyStore extra = KeyStore.getInstance(KeyStore.getDefaultType());
        extra.load(null, null);
        CertificateFactory cf = CertificateFactory.getInstance("X.509");
        int i = 0;
        for (InputStream in : pems) {
            try { extra.setCertificateEntry("extra-" + (i++), cf.generateCertificate(in)); }
            finally { in.close(); }
        }
        final X509TrustManager bundled = trustManager(extra);
        return new X509TrustManager() {
            @Override public void checkClientTrusted(X509Certificate[] chain, String auth) throws CertificateException {
                system.checkClientTrusted(chain, auth);
            }
            @Override public void checkServerTrusted(X509Certificate[] chain, String auth) throws CertificateException {
                try { system.checkServerTrusted(chain, auth); }
                catch (CertificateException e) { bundled.checkServerTrusted(chain, auth); }
            }
            @Override public X509Certificate[] getAcceptedIssuers() {
                List<X509Certificate> all = new ArrayList<X509Certificate>();
                for (X509Certificate c : system.getAcceptedIssuers()) all.add(c);
                for (X509Certificate c : bundled.getAcceptedIssuers()) all.add(c);
                return all.toArray(new X509Certificate[0]);
            }
        };
    }

    private static X509TrustManager trustManager(KeyStore ks) throws Exception {
        TrustManagerFactory tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        tmf.init(ks);
        for (TrustManager t : tmf.getTrustManagers()) if (t instanceof X509TrustManager) return (X509TrustManager) t;
        throw new IllegalStateException("No X509TrustManager.");
    }
}
