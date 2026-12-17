package devtool.qre29.fixture;

import android.app.Activity;
import android.os.Bundle;
import android.graphics.Color;
import android.view.Gravity;
import android.view.WindowManager;
import android.widget.FrameLayout;
import android.widget.TextView;

public final class VisualActivity extends Activity {
    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().setFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN,
                             WindowManager.LayoutParams.FLAG_FULLSCREEN);
        String scenario = getIntent().getStringExtra("scenario");
        boolean ready = "ready".equals(scenario);
        if (!ready && !"complete".equals(scenario)) {
            finish();
            return;
        }
        FrameLayout screen = new FrameLayout(this);
        screen.setBackgroundColor(ready ? Color.rgb(32, 96, 160) : Color.rgb(32, 128, 64));
        TextView marker = new TextView(this);
        marker.setText(ready ? "QRE30 READY" : "QRE30 COMPLETE");
        marker.setTextColor(Color.WHITE);
        marker.setTextSize(24);
        marker.setGravity(Gravity.CENTER);
        marker.setContentDescription(marker.getText());
        FrameLayout.LayoutParams layout = new FrameLayout.LayoutParams(
            FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.CENTER);
        screen.addView(marker, layout);
        setContentView(screen);
    }
}
