use tauri::Manager;
use tauri_plugin_notification::NotificationExt;

pub(crate) struct UseWinLookPill(pub bool);

pub fn notify_info(app: &tauri::AppHandle, title: &str, body: &str) -> Result<(), String> {
    if app
        .try_state::<UseWinLookPill>()
        .is_some_and(|presentation| presentation.0)
    {
        return Ok(());
    }
    app.notification()
        .builder()
        .title(title)
        .body(body)
        .show()
        .map_err(|error| error.to_string())
}

pub fn notify_transfer_issue(
    app: &tauri::AppHandle,
    title: &str,
    body: &str,
) -> Result<(), String> {
    notify_info(app, title, body)
}
