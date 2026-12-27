package ai.instantcontext.kyle.frame;

/**
 * The screen server this app talks to: the screen page, its updates
 * (/screen/clients) and everything the page and apps reach on it. This is the
 * one place its address is written down; a move to another server (Throwcast)
 * is this line and a release. The pairing secret is kept on its own and set
 * again as the new origin's cookie, so a frame moves as the same screen when
 * the new server has the same devices.
 */
final class Server {
    static final String ORIGIN = "https://artifact.instantcontext.ai";

    private Server() {}
}
