package io.github.mikeceead.devtoolhud;

import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;

import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;

import org.junit.Test;
import org.junit.runner.RunWith;

import java.util.UUID;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

@RunWith(AndroidJUnit4.class)
public final class TerminalAlertProtocolTest {
    @Test
    public void statusDoesNotClaimAndUnknownClaimDoesNotReplay() {
        Context context = InstrumentationRegistry.getInstrumentation().getTargetContext();
        String run = UUID.randomUUID().toString().replace("-", "");
        String event = run + run;
        String key = event + ":toasts";
        SharedPreferences store = context.getSharedPreferences("terminal_alerts_v1", Context.MODE_PRIVATE);
        Intent intent = new Intent().putExtra("run_id", run).putExtra("event_id", event)
                .putExtra("channel", "toasts").putExtra("nonce", run);
        try {
            assertTrue(TerminalAlert.valid(run, event, "toasts", run));
            assertEquals("ready", TerminalAlert.handle(context, intent, false));
            assertFalse(store.contains(key));
            // No toast text: explicit rejection without claiming or posting.
            assertEquals("unavailable", TerminalAlert.handle(context, intent, true));
            assertFalse(store.contains(key));
            assertTrue(store.edit().putString(key, "unknown").commit());
            assertEquals("claimed-unknown", TerminalAlert.handle(context, intent, true));
            assertTrue(store.edit().putString(key, "acknowledged").commit());
            assertEquals("acknowledged", TerminalAlert.handle(context, intent, false));
            assertEquals("acknowledged", TerminalAlert.handle(context, intent, true));
            assertEquals("alert-v1:" + run + ":" + event + ":toasts:acknowledged",
                    TerminalAlert.reply(run, event, "toasts", "acknowledged"));
            assertFalse(TerminalAlert.valid(run, event, "foreign", run));
        } finally {
            store.edit().remove(key).commit();
        }
    }
}
