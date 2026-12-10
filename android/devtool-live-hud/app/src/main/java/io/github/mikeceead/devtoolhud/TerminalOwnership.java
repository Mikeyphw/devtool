package io.github.mikeceead.devtoolhud;

import java.util.Locale;
import java.util.Map;
import java.util.regex.Pattern;

/** Fixed, exact event ownership decisions shared by old HUD input and new alerts. */
final class TerminalOwnership {
    private TerminalOwnership() {}

    static boolean applyTask(String title) {
        String task = title == null ? "" : title.trim().toLowerCase(Locale.ROOT);
        return task.equals("applying overlay") || task.equals("applying overlay bundle")
                || task.equals("applying snapshot") || task.equals("apply overlay")
                || task.equals("apply overlays") || task.equals("apply snapshot")
                || task.equals("apply-overlay") || task.equals("apply-overlays") || task.equals("apply-snapshot")
                || task.equals("ao") || task.equals("aos") || task.equals("as");
    }

    static boolean reservation(String value) {
        return value != null && value.matches("[0-9a-f]{32}");
    }

    static String nativeClaim(String reservation) { return "native:" + reservation; }

    static boolean nativeOwned(String prior) {
        return prior != null && prior.startsWith("native:") && reservation(prior.substring(7));
    }

    static boolean legacyToastClaim(Map<String, ?> legacy, String run) {
        // Old bridge_toasts was a pre-send Boolean marker keyed by sequence.
        // It proves a claim, not a display or successful submission. Never
        // match an adjacent run, arbitrary prefix, or non-terminal marker.
        Pattern key = Pattern.compile(Pattern.quote(run)
                + ":(?:ok|failed|blocked|cancelled|interrupted|skipped):[0-9]{1,19}");
        for (Map.Entry<String, ?> item : legacy.entrySet()) {
            if (Boolean.TRUE.equals(item.getValue()) && key.matcher(item.getKey()).matches()) return true;
        }
        return false;
    }

    static String observed(String prior) {
        if (prior.isEmpty()) return "";
        return "acknowledged".equals(prior) ? prior : "claimed-unknown";
    }
}
