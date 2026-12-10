package io.github.mikeceead.devtoolhud;

import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;

import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;

import org.junit.Test;
import org.junit.runner.RunWith;

import java.util.UUID;
import java.util.concurrent.atomic.AtomicInteger;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

@RunWith(AndroidJUnit4.class)
public final class TerminalOwnershipProtocolTest {
    private static String identity() { return UUID.randomUUID().toString().replace("-", ""); }

    @Test
    public void reservationBlocksDelayedLegacyHudAndWrongClaimCannotReturn() {
        Context context = InstrumentationRegistry.getInstrumentation().getTargetContext();
        String run = identity(), reservation = identity();
        String event = BridgeProtocol.applyCompletion(run);
        String key = event + ":notifications";
        SharedPreferences store = context.getSharedPreferences("terminal_alerts_v1", Context.MODE_PRIVATE);
        Intent intent = new Intent().putExtra("run_id", run).putExtra("event_id", event)
                .putExtra("channel", "notifications").putExtra("nonce", identity())
                .putExtra("reservation_id", reservation);
        try {
            assertEquals("native-owned", TerminalAlert.handle(context, intent, "RESERVE"));
            assertTrue(store.contains(key));
            AtomicInteger posts = new AtomicInteger(), retired = new AtomicInteger();
            TerminalAlert.hudNotification(context, run, posts::incrementAndGet, retired::incrementAndGet);
            assertEquals(0, posts.get());
            assertEquals(1, retired.get());
            intent.putExtra("reservation_id", identity());
            assertEquals("claimed-unknown", TerminalAlert.handle(context, intent, "RETURN"));
            assertEquals("native:" + reservation, store.getString(key, ""));
            intent.putExtra("reservation_id", reservation);
            // No title: definitely unavailable submission, release the exact claim.
            assertEquals("unavailable", TerminalAlert.handle(context, intent, "RETURN"));
            assertFalse(store.contains(key));
        } finally {
            store.edit().remove(key).commit();
        }
    }

    @Test
    public void retainedLegacyToastMarkerIsUncertainAcrossSequencesAndIsolatedByRun() {
        Context context = InstrumentationRegistry.getInstrumentation().getTargetContext();
        String run = identity(), other = identity();
        String event = BridgeProtocol.applyCompletion(run);
        String oldKey = run + ":failed:8";
        SharedPreferences legacy = context.getSharedPreferences("bridge_toasts", Context.MODE_PRIVATE);
        SharedPreferences store = context.getSharedPreferences("terminal_alerts_v1", Context.MODE_PRIVATE);
        Intent intent = new Intent().putExtra("run_id", run).putExtra("event_id", event)
                .putExtra("channel", "toasts").putExtra("nonce", identity());
        try {
            assertTrue(legacy.edit().putBoolean(oldKey, true).commit());
            assertEquals("claimed-unknown", TerminalAlert.handle(context, intent, "STATUS"));
            TerminalAlert.hudToast(context, run, "No duplicate from a later sequence");
            assertFalse(store.contains(event + ":toasts"));
            intent.putExtra("run_id", other).putExtra("event_id", BridgeProtocol.applyCompletion(other));
            assertEquals("ready", TerminalAlert.handle(context, intent, "STATUS"));
        } finally {
            legacy.edit().remove(oldKey).commit();
        }
    }
}
