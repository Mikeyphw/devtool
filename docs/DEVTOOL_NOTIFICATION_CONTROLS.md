# Devtool native notification and toast controls

Defaults: **auto** — on Android, a paired companion must acknowledge the exact event and channel or report readiness through the token-protected, nonce-bound ordered-broadcast protocol. If it owns an exact submitted apply alert, the native broker does not repeat it; if ready, it can submit the terminal alert itself. Mere installation, an ambient RUN ID or a legacy success code is not evidence. When the probe is unavailable, native Termux output remains enabled. On desktop, notification output stays enabled by default. The alert protocol never invokes `su`.

Global configuration at `~/.config/devtool/config.toml` (also respects `XDG_CONFIG_HOME` / `DEVTOOL_GLOBAL_CONFIG`):

```toml
[cli.notifications]
native_notifications = "off" # auto | on | off
native_toasts = "off"        # auto | on | off
```

Per-command or shell-wide environment (takes precedence):

```sh
export DEVTOOL_NOTIFICATIONS=off
export DEVTOOL_TOASTS=off
# or =on to force native output even with app installed; =auto restores default
```

These settings control **Devtool-produced OS notifications and toasts**, not its event journal or the Android Live HUD app's separately managed ongoing run notifications. Existing `DEVTOOL_APPLY_NOTIFICATION=0` and `--no-apply-notification` continue to disable all apply-completion output.

### Terminal alert identity and fallback

Termux:API `--id` is a string notification tag (upstream `NotificationAPI` calls `manager.notify(notificationId, 0, ...)`). Devtool uses a namespaced full SHA-256 event tag rather than a shared integer or truncated hash. Companion live notifications use a full run tag as well as their existing integer ID. Existing legacy notifications are only retired when an exact run identity is observed.

In auto mode the paired companion receives a read-only `ALERT_STATUS`; `ALERT_SUBMIT` follows only if ready, or when the native helper is definitely absent. A definite companion rejection permits native fallback once. No fallback or automatic replay follows an uncertain send or nonzero helper exit. The explicit `on` mode prefers the native helper; `off` prevents broker dispatch or probing for that channel. An acknowledged submission is not evidence of physical display. Standalone and Launcher alerts are distinguished from apply-run completion.

The companion's independently managed HUD remains independent of the CLI controls. An older/unreachable companion cannot establish exact ownership, and legacy or asynchronous unbound HUD alerts may coexist with a native fallback. The parent chroot and Launcher correlation IDs are not assumed to be companion RUN IDs. Actual Android notification permissions, visibility, concurrent detached runs and cross-layer carrier admission require device/hosted verification.
