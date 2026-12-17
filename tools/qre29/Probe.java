package devtool.qre29.fixture.test;

import android.app.Activity;
import android.app.Instrumentation;
import android.content.Context;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.os.Build;

public final class Probe extends Instrumentation {
    @Override public void onCreate(Bundle args) {
        super.onCreate(args);
        start();
    }
    @Override public void onStart() {
        Bundle status = new Bundle();
        status.putString("class", Probe.class.getName());
        status.putString("test", "testTarget");
        status.putInt("numtests", 1);
        status.putInt("current", 1);
        sendStatus(1, status);
        try {
            Context target = getTargetContext();
            if (!"devtool.qre29.fixture".equals(target.getPackageName()))
                throw new AssertionError("wrong target");
            if (target.getPackageManager().checkSignatures(target.getPackageName(),
                    getContext().getPackageName()) != PackageManager.SIGNATURE_MATCH)
                throw new AssertionError("signature mismatch");
            if (Build.VERSION.SDK_INT != 29 && Build.VERSION.SDK_INT != 36)
                throw new AssertionError("wrong guest API");
            if (target.getApplicationInfo().sourceDir == null)
                throw new AssertionError("missing installed target");
            sendStatus(0, status);
            finish(Activity.RESULT_OK, new Bundle());
        } catch (Throwable failure) {
            status.putString("stack", failure.toString());
            sendStatus(-2, status);
            finish(Activity.RESULT_CANCELED, status);
        }
    }
}
