package devtool.qre29.fixture.test;

import android.app.Activity;
import android.app.Instrumentation;
import android.content.Context;
import android.content.Intent;
import android.widget.TextView;
import android.widget.FrameLayout;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.os.Build;

public final class Probe extends Instrumentation {
    private String scenario;
    @Override public void onCreate(Bundle args) {
        scenario = args.getString("scenario");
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
            if (scenario != null) {
                if (!"ready".equals(scenario) && !"complete".equals(scenario))
                    throw new AssertionError("unknown scenario");
                Intent intent = new Intent();
                intent.setClassName(target.getPackageName(), target.getPackageName() + ".VisualActivity");
                intent.putExtra("scenario", scenario);
                intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                Activity activity = startActivitySync(intent);
                waitForIdleSync();
                final boolean[] passed = {false};
                runOnMainSync(new Runnable() {
                    @Override public void run() {
                    FrameLayout root = (FrameLayout) ((android.view.ViewGroup)
                        activity.findViewById(android.R.id.content)).getChildAt(0);
                    TextView marker = (TextView) root.getChildAt(0);
                    String expected = "ready".equals(scenario) ? "QRE30 READY" : "QRE30 COMPLETE";
                    passed[0] = expected.contentEquals(marker.getText()) &&
                        expected.contentEquals(marker.getContentDescription());
                    status.putString("scenario", scenario);
                    status.putString("semantic", expected);
                    activity.finish();
                    }
                });
                if (!passed[0]) throw new AssertionError("semantic fixture mismatch");
            }
            sendStatus(0, status);
            finish(Activity.RESULT_OK, new Bundle());
        } catch (Throwable failure) {
            status.putString("stack", failure.toString());
            sendStatus(-2, status);
            finish(Activity.RESULT_CANCELED, status);
        }
    }
}
