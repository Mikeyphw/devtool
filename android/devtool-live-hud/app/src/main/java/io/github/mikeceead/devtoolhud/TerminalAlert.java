package io.github.mikeceead.devtoolhud;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.service.notification.StatusBarNotification;
import android.widget.Toast;

/** Token-checked, event-bound terminal alerts. Acknowledgement means submitted, not displayed. */
final class TerminalAlert {
    private static final String PREFS = "terminal_alerts_v1";
    private static final String CHANNEL = "devtool_terminal_alerts_v1";
    private static final int ID = 1;

    private TerminalAlert() {}

    static boolean valid(String run, String event, String channel, String nonce) {
        return run != null && run.matches("[0-9a-f]{32}|[0-9a-f]{64}")
                && event != null && event.matches("[0-9a-f]{64}")
                && nonce != null && nonce.matches("[0-9a-f]{32}")
                && ("notifications".equals(channel) || "toasts".equals(channel));
    }

    static String reply(String nonce, String event, String channel, String state) {
        return "alert-v1:" + nonce + ":" + event + ":" + channel + ":" + state;
    }

    private static String key(String event, String channel) { return event + ":" + channel; }
    private static String runToast(String run) { return "run-toast:" + run; }
    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }
    private static boolean ready(NotificationManager manager, String name) {
        if (manager == null || !manager.areNotificationsEnabled()) return false;
        NotificationChannel channel = manager.getNotificationChannel(name);
        return channel == null || channel.getImportance() != NotificationManager.IMPORTANCE_NONE;
    }
    private static boolean liveTerminalNotification(Context context, NotificationManager manager, String run) {
        if (manager == null) return false;
        RunRecord record = RunStore.find(context, run);
        if (record == null || !record.terminal()) return false;
        for (StatusBarNotification active : manager.getActiveNotifications()) {
            Notification note = active.getNotification();
            if (run.equals(note.extras.getString("devtool.run_id"))
                    && NotificationController.CHANNEL_ID.equals(note.getChannelId())
                    && (note.extras.getBoolean("devtool.terminal", false)
                    || (active.getTag() == null && active.getId() == NotificationController.notificationId(run)
                    && (note.flags & Notification.FLAG_ONGOING_EVENT) == 0))) return true;
        }
        return false;
    }

    private static String prior(Context context, SharedPreferences store, NotificationManager manager,
                                String run, String event, String channel, boolean apply) {
        String previous = store.getString(key(event, channel), "");
        if (!previous.isEmpty() || !apply) return previous;
        if ("toasts".equals(channel)) {
            previous = store.getString(runToast(run), "");
            if (!previous.isEmpty()) return previous;
            if (TerminalOwnership.legacyToastClaim(context.getSharedPreferences("bridge_toasts", Context.MODE_PRIVATE)
                    .getAll(), run)) return "unknown";
        } else if (liveTerminalNotification(context, manager, run)) {
            return "acknowledged";
        }
        return "";
    }

    private static boolean save(SharedPreferences store, String claim, String run, boolean applyToast, String value) {
        SharedPreferences.Editor edit = store.edit();
        if (value.isEmpty()) {
            edit.remove(claim);
            if (applyToast) edit.remove(runToast(run));
        } else {
            edit.putString(claim, value);
            if (applyToast) edit.putString(runToast(run), value);
        }
        return edit.commit();
    }

    // Compatibility with v1 callers of the original status/submit interface.
    static String handle(Context context, Intent intent, boolean submit) {
        return handle(context, intent, submit ? "SUBMIT" : "STATUS");
    }

    // All producers run in the application's single process, under the same
    // monitor, including old UPDATE/COMPLETE/FAIL inputs and direct alerts.
    static synchronized String handle(Context context, Intent intent, String action) {
        String run = intent.getStringExtra("run_id");
        String event = intent.getStringExtra("event_id");
        String channel = intent.getStringExtra("channel");
        String nonce = intent.getStringExtra("nonce");
        if (!valid(run, event, channel, nonce)) return "unavailable";
        boolean reserve = "RESERVE".equals(action);
        boolean transfer = "RETURN".equals(action);
        boolean status = "STATUS".equals(action);
        boolean apply = BridgeProtocol.isApplyCompletion(run, event);
        String reservation = intent.getStringExtra("reservation_id");
        if ((reserve || transfer) && (!apply || !TerminalOwnership.reservation(reservation))) return "unavailable";
        if (!reserve && !transfer && !status && !"SUBMIT".equals(action)) return "unavailable";
        try {
            SharedPreferences store = prefs(context);
            String claim = key(event, channel);
            NotificationManager manager = context.getSystemService(NotificationManager.class);
            boolean toast = "toasts".equals(channel);
            boolean applyToast = toast && apply;
            String previous = prior(context, store, manager, run, event, channel, apply);
            if (reserve && TerminalOwnership.nativeClaim(reservation).equals(previous)) return "native-owned";
            if (transfer) {
                // Only the exact definitely-unavailable native claimant can return ownership.
                if (!TerminalOwnership.nativeClaim(reservation).equals(previous)) return "claimed-unknown";
            } else if (!previous.isEmpty()) {
                return TerminalOwnership.observed(previous);
            }
            if (reserve) {
                return save(store, claim, run, applyToast, TerminalOwnership.nativeClaim(reservation))
                        ? "native-owned" : "claimed-unknown";
            }
            if (status) return toast || ready(manager, CHANNEL) ? "ready" : "unavailable";
            String text = bounded(intent.getStringExtra("toast"), 260);
            String title = bounded(intent.getStringExtra("title"), 160);
            String body = bounded(intent.getStringExtra("body"), 450);
            if (toast ? text.isEmpty() : title.isEmpty() || !ready(manager, CHANNEL)) {
                // No native submission occurred. Release only this exact claim,
                // so a later HUD update can still deliver when it becomes ready.
                if (transfer && !save(store, claim, run, applyToast, "")) return "claimed-unknown";
                return "unavailable";
            }
            if (!save(store, claim, run, applyToast, "unknown")) return "claimed-unknown";
            if (toast) {
                Toast.makeText(context.getApplicationContext(), text, Toast.LENGTH_SHORT).show();
            } else {
                manager.createNotificationChannel(new NotificationChannel(CHANNEL,
                        context.getString(R.string.channel_terminal_alerts_name), NotificationManager.IMPORTANCE_DEFAULT));
                if (!ready(manager, CHANNEL)) return "claimed-unknown";
                Notification.Builder builder = new Notification.Builder(context, CHANNEL)
                        .setSmallIcon(R.drawable.ic_devtool_notification).setContentTitle(title)
                        .setContentText(body).setAutoCancel(true).setOnlyAlertOnce(true)
                        .setVisibility(Notification.VISIBILITY_PRIVATE);
                if (apply) {
                    builder.getExtras().putString("devtool.run_id", run);
                    builder.getExtras().putBoolean("devtool.terminal", true);
                }
                manager.notify(apply ? RunIdentity.notificationTag(run) : "devtool-" + event,
                        apply ? NotificationController.notificationId(run) : ID, builder.build());
            }
            return save(store, claim, run, applyToast, "acknowledged") ? "acknowledged" : "claimed-unknown";
        } catch (RuntimeException failure) {
            // A failed status is unproven; any mutation attempt may have claimed.
            return status ? "unavailable" : "claimed-unknown";
        }
    }

    static synchronized void hudToast(Context context, String run, String text) {
        try {
            String clean = bounded(text, 260);
            if (clean.isEmpty()) return;
            SharedPreferences store = prefs(context);
            String event = BridgeProtocol.applyCompletion(run);
            String claim = key(event, "toasts");
            if (!prior(context, store, null, run, event, "toasts", true).isEmpty()) return;
            if (!save(store, claim, run, true, "unknown")) return;
            Toast.makeText(context.getApplicationContext(), clean, Toast.LENGTH_SHORT).show();
            save(store, claim, run, true, "acknowledged");
        } catch (RuntimeException ignored) {
            // A partial submission is deliberately not replayed.
        }
    }

    static synchronized void hudNotification(Context context, String run, Runnable post, Runnable retireProgress) {
        try {
            SharedPreferences store = prefs(context);
            String event = BridgeProtocol.applyCompletion(run);
            String claim = key(event, "notifications");
            NotificationManager manager = context.getSystemService(NotificationManager.class);
            String previous = prior(context, store, manager, run, event, "notifications", true);
            if (TerminalOwnership.nativeOwned(previous)) {
                // Only this exact run's progress notification is retired. RunStore,
                // overlay and explicit independent notifications are untouched.
                retireProgress.run();
                return;
            }
            if (!previous.isEmpty()) {
                // Persist actual legacy active evidence so a dismissed terminal
                // notification cannot be resurrected by a delayed HUD update.
                if ("acknowledged".equals(previous) && !store.contains(claim))
                    save(store, claim, run, false, previous);
                return;
            }
            if (!ready(manager, NotificationController.CHANNEL_ID)) return;
            if (!save(store, claim, run, false, "unknown")) return;
            post.run();
            save(store, claim, run, false, "acknowledged");
        } catch (RuntimeException ignored) {
            // Preserve the claim if submission is uncertain; do not replay.
        }
    }

    private static String bounded(String value, int length) {
        String clean = value == null ? "" : value.trim();
        return clean.substring(0, Math.min(clean.length(), length));
    }
}
