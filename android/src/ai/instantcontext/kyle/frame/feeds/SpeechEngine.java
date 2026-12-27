package ai.instantcontext.kyle.frame.feeds;

/**
 * Speech to text on the device (mic feed): Silero VAD cuts the audio into utterances and Moonshine tiny
 * (English, int8) writes each one, through sherpa-onnx, the same engine and models as the Pi 0.9.
 *
 * The engine isn't in the APK: its native libraries (about 20 MB) and models (about 120 MB) come down the first
 * time a screen with a mic listens (SpeechPack), so frames without a mic never carry them. Its Java half is
 * assets/kyle-speech.jar (built from android/speech), loaded with a class loader that finds those libraries.
 * This interface is the only thing the two halves share.
 */
public interface SpeechEngine {
    /** Unpacks the models' .tar.bz2 into dir (it has bzip2; Android doesn't). */
    void unpack(String tarBz2, String dir) throws Exception;

    /** Loads Silero (vad) and Moonshine (the model folder); returns the engine's name. */
    String open(String vad, String moonshineDir, int threads) throws Exception;

    /** 512 samples (32 ms at 16 kHz), float -1..1. */
    void accept(float[] window);

    /** The end of the audio: whatever's still being heard becomes a segment. */
    void flush();

    /** The next finished utterance's first sample (counted from the start), or -1 when there's none. */
    long nextStart();

    /** That utterance's samples; then it's taken off the queue. */
    float[] takeNext();

    /** The words in an utterance (16 kHz). */
    String decode(float[] samples);

    void close();
}
