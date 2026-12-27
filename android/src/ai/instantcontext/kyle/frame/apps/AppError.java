package ai.instantcontext.kyle.frame.apps;

/** A screen-app error with its SPEC code (apps/SPEC.md §3): bad_args, not_declared, host_not_allowed, … */
public class AppError extends Exception {
    public final String code;

    public AppError(String code, String message) {
        super(message);
        this.code = code;
    }
}
