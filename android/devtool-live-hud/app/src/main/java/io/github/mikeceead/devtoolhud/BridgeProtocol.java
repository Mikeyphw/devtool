package io.github.mikeceead.devtoolhud;

import java.util.Locale;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;

/** Shared terminal-to-app bridge protocol constants and action validation. */
final class BridgeProtocol {
    static final int VERSION = 1;

    static final int RESULT_ACCEPTED = 100;
    static final int RESULT_IGNORED_STALE = 110;
    static final int RESULT_TOKEN_REJECTED = 201;
    static final int RESULT_ACTION_REJECTED = 202;
    static final int RESULT_RUN_ID_MISSING = 203;
    static final int RESULT_PROTOCOL_REJECTED = 204;
    static final int RESULT_ALERT_UNAVAILABLE = 205;
    static final int RESULT_ALERT_CLAIMED_UNKNOWN = 206;
    static final int RESULT_ALERT_READY = 207;
    static final int RESULT_ALERT_NATIVE_OWNED = 208;

    private static final String[] ACTIONS = new String[]{
            "UPDATE", "COMPLETE", "FAIL", "CANCEL", "TOAST", "ALERT_STATUS", "ALERT_SUBMIT", "ALERT_RESERVE", "ALERT_RETURN"
    };

    private BridgeProtocol() {}

    static String action(String packageName, String actionName) {
        String cleanPackage = packageName == null ? "" : packageName.trim();
        String cleanAction = actionName == null ? "" : actionName.trim().toUpperCase(Locale.ROOT);
        return cleanPackage + "." + cleanAction;
    }

    static boolean isApplyCompletion(String run, String event) {
        return run != null && event != null && event.equals(applyCompletion(run));
    }

    static String applyCompletion(String run) {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(
                    ("devtool.notification-event.v1:" + run + ":apply-completion").getBytes(StandardCharsets.UTF_8));
            StringBuilder hex = new StringBuilder(64);
            for (byte value : digest) hex.append(String.format(Locale.ROOT, "%02x", value & 0xff));
            return hex.toString();
        } catch (NoSuchAlgorithmException impossible) {
            throw new IllegalStateException("SHA-256 unavailable", impossible);
        }
    }

    static boolean isExpectedAction(String packageName, String action) {
        if (action == null || action.isEmpty()) return false;
        for (String candidate : ACTIONS) {
            if (action(packageName, candidate).equals(action)) return true;
        }
        return false;
    }
}
