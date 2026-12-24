use std::{io, path::PathBuf, sync::Arc, time::Duration};

use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tauri::{AppHandle, Manager};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::windows::named_pipe::{ClientOptions, NamedPipeServer, ServerOptions},
    sync::{Mutex, RwLock, Semaphore},
    time::{sleep, timeout},
};

use crate::{
    app::AppState,
    discovery::service::DiscoveryCommand,
    events,
    quick_share::{QuickShare, QuickShareState},
    transfer,
    types::{Availability, TransferStatus},
};

const MAX_REQUEST: u64 = 2 * 1024 * 1024;

#[derive(Deserialize)]
#[serde(
    tag = "action",
    rename_all = "camelCase",
    rename_all_fields = "camelCase"
)]
enum Request {
    List {
        refresh: bool,
    },
    Send {
        device_id: String,
        paths: Vec<PathBuf>,
        pair_code: Option<String>,
    },
    Status {
        transfer_id: String,
    },
    CancelTransfer {
        transfer_id: String,
    },
    ReceiveState,
    ActiveTransfers,
    TransferHistory,
    RetryTransfer {
        transfer_id: String,
    },
    RespondToIncoming {
        transfer_id: String,
        accept: bool,
        save_path: Option<String>,
    },
    SetReceiving {
        enabled: bool,
        stop_background: bool,
    },
    Settings,
    UpdateSettings {
        device_name: Option<String>,
        /// An empty folder means LanDrop asks for a folder on every transfer.
        save_folder: Option<String>,
        require_pair_code: Option<bool>,
    },
    AllowFirewall,
    Show,
}

fn create_pipe(name: &str, first: bool) -> io::Result<NamedPipeServer> {
    ServerOptions::new()
        .first_pipe_instance(first)
        .reject_remote_clients(true)
        .create(name)
}

pub async fn start(background: bool) -> Result<Option<(String, NamedPipeServer)>, String> {
    let profile = std::env::var("LOCALAPPDATA").map_err(|error| error.to_string())?;
    let name = format!(
        r"\\.\pipe\WinLook-LanDrop-v1-{:x}",
        Sha256::digest(profile.as_bytes())
    );
    match create_pipe(&name, true) {
        Ok(pipe) => Ok(Some((name, pipe))),
        Err(error) if error.kind() == io::ErrorKind::PermissionDenied => {
            if background {
                return Ok(None);
            }
            let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
            while tokio::time::Instant::now() < deadline {
                if let Ok(mut client) = ClientOptions::new().open(&name) {
                    if client.write_all(b"{\"action\":\"show\"}\n").await.is_ok() {
                        let mut response = Vec::new();
                        if timeout(
                            Duration::from_secs(2),
                            BufReader::new(client)
                                .take(4096)
                                .read_until(b'\n', &mut response),
                        )
                        .await
                        .is_ok()
                            && serde_json::from_slice::<Value>(&response)
                                .ok()
                                .and_then(|value| value["shown"].as_bool())
                                == Some(true)
                        {
                            return Ok(None);
                        }
                    }
                }
                sleep(Duration::from_millis(150)).await;
            }
            Err("Could not open the running LanDrop window".to_string())
        }
        Err(error) => Err(error.to_string()),
    }
}

pub fn serve(
    (name, mut listener): (String, NamedPipeServer),
    state: AppState,
    app: AppHandle,
    background: bool,
    quick_share: QuickShareState,
) {
    tauri::async_runtime::spawn(async move {
        let slots = Arc::new(Semaphore::new(8));
        let operations = Arc::new(RwLock::new(()));
        loop {
            if let Err(error) = listener.connect().await {
                tracing::warn!("WinLook bridge connection: {error}");
                let _ = listener.disconnect();
                sleep(Duration::from_millis(150)).await;
                continue;
            }
            let Ok(permit) = slots.clone().try_acquire_owned() else {
                let _ = listener.disconnect();
                continue;
            };
            match create_pipe(&name, false) {
                Ok(next) => {
                    let client = std::mem::replace(&mut listener, next);
                    let (state, app) = (state.clone(), app.clone());
                    let operations = operations.clone();
                    let quick_share = quick_share.clone();
                    tauri::async_runtime::spawn(async move {
                        let _permit = permit;
                        reply(client, &state, &app, background, &operations, &quick_share).await;
                    });
                }
                Err(error) => {
                    tracing::warn!("WinLook bridge listener: {error}");
                    let _ = listener.disconnect();
                    sleep(Duration::from_millis(150)).await;
                }
            }
        }
    });
}

async fn reply(
    mut client: NamedPipeServer,
    state: &AppState,
    app: &AppHandle,
    background: bool,
    operations: &RwLock<()>,
    quick_share: &Mutex<Option<QuickShare>>,
) {
    let mut bytes = Vec::new();
    let mut reader = BufReader::new(&mut client).take(MAX_REQUEST + 1);
    let Ok(Ok(_)) = timeout(Duration::from_secs(3), reader.read_until(b'\n', &mut bytes)).await
    else {
        return;
    };
    if bytes.len() as u64 > MAX_REQUEST || bytes.last() != Some(&b'\n') {
        return;
    }
    drop(reader);
    let mut unexpected = [0];
    let mut stopping = None;
    let response = match serde_json::from_slice(&bytes) {
        Ok(Request::SetReceiving {
            enabled: false,
            stop_background: true,
        }) => match timeout(Duration::from_secs(5), operations.write()).await {
            Ok(guard) => {
                let result = stop_receiving(state, app, background, quick_share).await;
                if result.is_ok() {
                    stopping = Some(guard);
                }
                result
            }
            Err(_) => Err("LanDrop is busy. Try again after the current operation.".into()),
        },
        Ok(request) => tokio::select! {
            biased;
            _ = client.read(&mut unexpected) => return,
            result = async {
                let _operation = operations.read().await;
                process(request, state, app, quick_share).await
            } => result,
        },
        Err(_) => Err("Invalid LanDrop request".into()),
    };
    let result = response.unwrap_or_else(|error| json!({ "error": error }));
    if let Ok(mut data) = serde_json::to_vec(&result) {
        data.push(b'\n');
        let _ = timeout(Duration::from_secs(3), client.write_all(&data)).await;
    }
    if stopping.is_some() {
        app.exit(0);
    }
}

async fn stop_receiving(
    state: &AppState,
    app: &AppHandle,
    background: bool,
    quick_share: &Mutex<Option<QuickShare>>,
) -> Result<Value, String> {
    if !background || app.get_webview_window("main").is_some() {
        return Err(
            "LanDrop is open. Close its window before stopping the background helper.".into(),
        );
    }
    let current = state.bootstrap().await;
    if current.incoming_offer.is_some()
        || current.transfers.iter().any(|item| {
            matches!(
                item.status,
                TransferStatus::Scanning
                    | TransferStatus::AwaitingAccept
                    | TransferStatus::Accepted
                    | TransferStatus::Transferring
                    | TransferStatus::Paused
            )
        })
    {
        return Err("A LanDrop transfer is active. Try again when it finishes.".into());
    }
    if let Some(receiver) = quick_share.lock().await.as_mut() {
        let snapshot = receiver
            .snapshot(state.receive_enabled().await, state)
            .await;
        let sending = matches!(
            snapshot["outgoing"]["status"].as_str(),
            Some("scanning" | "awaiting_accept" | "transferring")
        );
        if sending || !snapshot["transfer"].is_null() || !snapshot["incomingOffer"].is_null() {
            return Err("A Quick Share transfer is active. Try again when it finishes.".into());
        }
        receiver.snapshot(false, state).await;
    }
    state.set_receive_enabled(false).await;
    state.persist_state_snapshot().await?;
    Ok(json!({ "receiving": false, "stopped": true }))
}

async fn process(
    request: Request,
    state: &AppState,
    app: &AppHandle,
    quick_share: &Mutex<Option<QuickShare>>,
) -> Result<Value, String> {
    match request {
        Request::ActiveTransfers => {
            let mut transfers = serde_json::to_value(state.active_transfers().await)
                .map_err(|error| error.to_string())?;
            let mut incoming_offer = serde_json::to_value(state.pending_incoming_offer().await)
                .map_err(|error| error.to_string())?;
            let mut receive_folder = Value::Null;
            let mut last_quick_share_send = Value::Null;
            let mut last_quick_share_receive = Value::Null;
            let mut quick_share_history = Value::Null;
            if !incoming_offer.is_null() {
                receive_folder = json!(state.receive_folder().await);
            }
            if let Some(receiver) = quick_share.lock().await.as_mut() {
                let mut snapshot = receiver
                    .snapshot(state.receive_enabled().await, state)
                    .await;
                if matches!(snapshot["lastIncoming"]["status"].as_str(), Some("completed" | "failed" | "canceled")) {
                    last_quick_share_receive = snapshot["lastIncoming"].take();
                }
                quick_share_history = snapshot["transfers"].take();
                if let Some(items) = transfers.as_array_mut() {
                    if snapshot["transfer"].is_object() {
                        items.push(snapshot["transfer"].take());
                    }
                    if matches!(
                        snapshot["outgoing"]["status"].as_str(),
                        Some("scanning" | "awaiting_accept" | "transferring")
                    ) {
                        items.push(snapshot["outgoing"].take());
                    } else {
                        last_quick_share_send = snapshot["outgoing"].take();
                    }
                }
                if !snapshot["incomingOffer"].is_null() {
                    incoming_offer = snapshot["incomingOffer"].take();
                    receive_folder = snapshot["receiveFolder"].take();
                }
            }
            let (instance, outcomes) = state.transfer_outcomes();
            Ok(json!({
                "transfers": transfers, "instanceId": instance, "outcomes": outcomes,
                "incomingOffer": incoming_offer, "receiveFolder": receive_folder,
                "lastQuickShareSend": last_quick_share_send,
                "lastQuickShareReceive": last_quick_share_receive,
                "quickShareHistory": quick_share_history,
            }))
        }
        Request::TransferHistory => {
            let mut history = Vec::new();
            for transfer in state.transfers().await.into_iter().filter(|transfer| {
                matches!(transfer.status, TransferStatus::Completed | TransferStatus::Failed |
                    TransferStatus::Rejected | TransferStatus::Canceled)
            }).take(60) {
                let mut item = serde_json::to_value(&transfer).map_err(|error| error.to_string())?;
                if matches!(transfer.direction, crate::types::TransferDirection::Incoming)
                    && matches!(transfer.status, TransferStatus::Completed)
                {
                    if let Some(folder) = transfer.current_file.as_deref()
                        .and_then(|detail| detail.strip_prefix("Transfer completed in "))
                        .filter(|folder| std::path::Path::new(folder).is_absolute())
                    {
                        item["receivedFolder"] = json!(folder);
                    }
                }
                if matches!(transfer.direction, crate::types::TransferDirection::Outgoing)
                    && matches!(transfer.status, TransferStatus::Failed | TransferStatus::Rejected | TransferStatus::Canceled)
                    && state.retry_context(&transfer.transfer_id).await.is_some()
                {
                    item["canRetry"] = json!(true);
                }
                history.push(item);
            }
            Ok(json!({ "history": history }))
        }
        Request::RetryTransfer { transfer_id } => {
            if !state.transfer_by_id(&transfer_id).await.is_some_and(|item| {
                matches!(item.direction, crate::types::TransferDirection::Outgoing)
                    && matches!(item.status, TransferStatus::Failed | TransferStatus::Rejected | TransferStatus::Canceled)
            }) {
                return Err("This transfer is no longer eligible to retry".into());
            }
            let transfer = transfer::control::retry_transfer(state.clone(), app.clone(), transfer_id).await?;
            Ok(json!({ "transferId": transfer.transfer_id }))
        }
        Request::RespondToIncoming {
            transfer_id,
            accept,
            save_path,
        } => {
            if transfer_id.starts_with("quick-share-") {
                let mut receiver = quick_share.lock().await;
                return receiver
                    .as_mut()
                    .ok_or("Quick Share is unavailable")?
                    .respond(&transfer_id, accept, state)
                    .await;
            }
            if accept {
                let folder = save_path
                    .as_deref()
                    .map(std::path::Path::new)
                    .filter(|folder| folder.is_absolute())
                    .ok_or("Choose a folder for the incoming files")?;
                if !tokio::fs::metadata(folder)
                    .await
                    .is_ok_and(|metadata| metadata.is_dir())
                {
                    return Err("The download folder is unavailable".into());
                }
            }
            transfer::control::respond_to_offer(
                state.clone(),
                app.clone(),
                transfer_id,
                accept,
                save_path,
            )
            .await?;
            Ok(json!({ "responded": true }))
        }
        Request::ReceiveState => Ok(json!({ "receiving": state.receive_enabled().await })),
        Request::SetReceiving { enabled, .. } => {
            let settings = state.set_receive_enabled(enabled).await;
            if let Some(receiver) = quick_share.lock().await.as_mut() {
                receiver.snapshot(state.receive_enabled().await, state).await;
            }
            events::emit_settings_updated(app, &settings)?;
            Ok(json!({ "receiving": enabled }))
        }
        Request::List { refresh } => {
            if refresh {
                state.send_discovery_command(DiscoveryCommand::ProbeNow);
            }
            let local_peers = state.peers().await;
            let mut peers = local_peers
                .iter()
                .filter(|peer| peer.availability == Availability::Available)
                .map(|peer| {
                    json!({
                        "id": peer.device_id,
                        "name": peer.name,
                        "kind": peer.device_kind,
                        "pairCode": peer.requires_pair_code
                    })
                })
                .collect::<Vec<_>>();
            let mut receiver = quick_share.lock().await;
            if let Some(quick_share) = receiver.as_mut() {
                // A single phone can advertise LanDrop, LocalSend and Quick Share on one IP.
                peers.extend(quick_share.devices(state, refresh).await.unwrap_or_default());
            }
            Ok(json!({ "devices": peers, "quickShare": receiver.is_some() }))
        }
        Request::Send {
            device_id,
            paths,
            pair_code,
        } => {
            if device_id.starts_with("quick-peer-") {
                return quick_share
                    .lock()
                    .await
                    .as_mut()
                    .ok_or("Quick Share is unavailable")?
                    .start_send(&device_id, paths)
                    .await;
            }
            let peer = state
                .peer_by_id(&device_id)
                .await
                .filter(|peer| peer.availability == Availability::Available)
                .ok_or("This device is no longer available")?;
            if peer.requires_pair_code
                && !pair_code.as_ref().is_some_and(|code| {
                    code.len() == 6 && code.bytes().all(|ch| ch.is_ascii_digit())
                })
            {
                return Err("Enter the receiving device’s six-digit pair code".into());
            }
            if paths.is_empty() || paths.iter().any(|path| !path.is_absolute()) {
                return Err("Select local files or folders to send".into());
            }
            let draft =
                tokio::task::spawn_blocking(move || transfer::scanner::build_send_draft(paths))
                    .await
                    .map_err(|error| error.to_string())??;
            let transfer = transfer::control::send_offer_with_draft(
                state.clone(),
                app.clone(),
                device_id,
                pair_code,
                draft,
            )
            .await?;
            Ok(json!({ "transferId": transfer.transfer_id }))
        }
        Request::CancelTransfer { transfer_id } => {
            if transfer_id.starts_with("quick-send-") || transfer_id.starts_with("quick-share-") {
                return quick_share
                    .lock()
                    .await
                    .as_mut()
                    .ok_or("Quick Share is unavailable")?
                    .cancel_transfer(&transfer_id)
                    .await;
            }
            if !state
                .transfer_by_id(&transfer_id)
                .await
                .is_some_and(|item| matches!(item.status, TransferStatus::Canceled))
            {
                transfer::control::cancel_transfer(state.clone(), app.clone(), transfer_id).await?;
            }
            Ok(json!({ "canceled": true }))
        }
        Request::Status { transfer_id } => {
            if transfer_id.starts_with("quick-send-") {
                return quick_share
                    .lock()
                    .await
                    .as_mut()
                    .ok_or("Quick Share is unavailable")?
                    .send_status(&transfer_id)
                    .await;
            }
            let transfer = state
                .transfer_by_id(&transfer_id)
                .await
                .ok_or("Transfer is no longer available")?;
            Ok(json!({ "status": transfer.status, "detail": transfer.current_file }))
        }
        Request::Settings => Ok(settings_reply(&state.bootstrap().await.settings)),
        Request::UpdateSettings {
            device_name,
            save_folder,
            require_pair_code,
        } => {
            if let Some(name) = device_name {
                state.set_device_name(name).await?;
            }
            if let Some(folder) = save_folder {
                let folder = folder.trim().to_string();
                if !folder.is_empty() && !std::path::Path::new(&folder).is_absolute() {
                    return Err("Choose a full folder path".into());
                }
                if !folder.is_empty() {
                    tokio::fs::create_dir_all(&folder)
                        .await
                        .map_err(|error| format!("Could not use that folder: {error}"))?;
                }
                state
                    .set_default_receive_folder((!folder.is_empty()).then_some(folder))
                    .await;
            }
            if let Some(enabled) = require_pair_code {
                state.set_require_pair_code(enabled).await;
            }
            let mut settings = state.bootstrap().await.settings;
            if !settings.onboarding_complete {
                settings = state.complete_onboarding().await?;
            }
            events::emit_settings_updated(app, &settings)?;
            Ok(settings_reply(&settings))
        }
        Request::AllowFirewall => {
            let settings = state.bootstrap().await.settings;
            let result = tokio::task::spawn_blocking(move || {
                crate::windows_integration::ensure_firewall_rules(&settings)
            })
            .await
            .map_err(|error| error.to_string())?;
            Ok(json!({ "allowed": result.success, "message": result.message }))
        }
        Request::Show => {
            crate::show_main_window(app).map_err(|error| error.to_string())?;
            Ok(json!({ "shown": true }))
        }
    }
}

fn settings_reply(settings: &crate::config::settings::AppSettings) -> Value {
    json!({
        "version": env!("CARGO_PKG_VERSION"),
        "deviceName": settings.device_name,
        "receiving": settings.receive_enabled,
        "saveFolder": settings.default_receive_folder,
        "requirePairCode": settings.require_pair_code,
        "pairCode": settings.pair_code,
    })
}
