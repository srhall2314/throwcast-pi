package ai.instantcontext.kyle.speech;

import com.k2fsa.sherpa.onnx.FeatureConfig;
import com.k2fsa.sherpa.onnx.OfflineModelConfig;
import com.k2fsa.sherpa.onnx.OfflineMoonshineModelConfig;
import com.k2fsa.sherpa.onnx.OfflineRecognizer;
import com.k2fsa.sherpa.onnx.OfflineRecognizerConfig;
import com.k2fsa.sherpa.onnx.OfflineStream;
import com.k2fsa.sherpa.onnx.SileroVadModelConfig;
import com.k2fsa.sherpa.onnx.SpeechSegment;
import com.k2fsa.sherpa.onnx.Vad;
import com.k2fsa.sherpa.onnx.VadModelConfig;

import ai.instantcontext.kyle.frame.feeds.SpeechEngine;

/**
 * The speech engine's own half (assets/kyle-speech.jar), loaded by SpeechPack with a class loader whose library
 * path holds sherpa-onnx's .so files. The same setup as the Pi's kyle-pi-feeds: Silero VAD (threshold 0.5, 0.5 s
 * of silence ends a line, lines 0.25..20 s) and Moonshine tiny English int8.
 */
public final class SherpaEngine implements SpeechEngine {
    static final int RATE = 16000;
    private Vad vad;
    private OfflineRecognizer asr;
    private SpeechSegment next;

    @Override public void unpack(String tarBz2, String dir) throws Exception { Unpack.tarBz2(tarBz2, dir); }

    @Override public String open(String vadModel, String m, int threads) throws Exception {
        // onnxruntime first, by its full path: Android 6 doesn't look in a class loader's folder for a library's
        // dependencies, but it does find one already loaded by name.
        ClassLoader l = getClass().getClassLoader();
        String ort = l instanceof dalvik.system.BaseDexClassLoader ? ((dalvik.system.BaseDexClassLoader) l).findLibrary("onnxruntime") : null;
        if (ort != null) System.load(ort);

        SileroVadModelConfig silero = new SileroVadModelConfig();
        silero.setModel(vadModel);
        silero.setThreshold(0.5f);
        silero.setMinSilenceDuration(0.5f);
        silero.setMinSpeechDuration(0.25f);
        silero.setMaxSpeechDuration(20f);
        silero.setWindowSize(512);
        VadModelConfig vc = new VadModelConfig();
        vc.setSileroVadModelConfig(silero);
        vc.setSampleRate(RATE);
        vc.setNumThreads(1);
        vad = new Vad(null, vc);

        OfflineMoonshineModelConfig moon = new OfflineMoonshineModelConfig();
        moon.setPreprocessor(m + "/preprocess.onnx");
        moon.setEncoder(m + "/encode.int8.onnx");
        moon.setUncachedDecoder(m + "/uncached_decode.int8.onnx");
        moon.setCachedDecoder(m + "/cached_decode.int8.onnx");
        OfflineModelConfig model = new OfflineModelConfig();
        model.setMoonshine(moon);
        model.setTokens(m + "/tokens.txt");
        model.setNumThreads(threads);
        OfflineRecognizerConfig rc = new OfflineRecognizerConfig();
        rc.setFeatConfig(new FeatureConfig(RATE, 80, 0f));
        rc.setModelConfig(model);
        asr = new OfflineRecognizer(null, rc);
        return "Moonshine tiny (sherpa-onnx)";
    }

    @Override public void accept(float[] window) { vad.acceptWaveform(window); }

    @Override public void flush() { vad.flush(); }

    @Override public long nextStart() {
        if (next == null) {
            if (vad.empty()) return -1;
            next = vad.front();
            vad.pop();
        }
        return next.getStart();
    }

    @Override public float[] takeNext() {
        if (next == null && nextStart() < 0) return new float[0];
        float[] s = next.getSamples();
        next = null;
        return s;
    }

    @Override public String decode(float[] samples) {
        OfflineStream s = asr.createStream();
        try {
            s.acceptWaveform(samples, RATE);
            asr.decode(s);
            return asr.getResult(s).getText();
        } finally {
            s.release();
        }
    }

    @Override public void close() {
        if (vad != null) { vad.release(); vad = null; }
        if (asr != null) { asr.release(); asr = null; }
    }
}
