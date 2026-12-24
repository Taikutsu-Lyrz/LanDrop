use std::{
    path::{Path, PathBuf},
    process::Stdio,
    sync::Arc,
    time::Duration,
};

use base64::{engine::general_purpose::STANDARD, Engine};
use serde_json::{json, Value};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::{Child, ChildStdin, ChildStdout, Command},
    sync::{Mutex, Notify},
    time::{timeout, Instant},
};

use crate::{
    app::AppState,
    discovery::adapter::AdapterKind,
    types::{LocalAdapterStatus, PeerDevice},
};

const MAX_REPLY: u64 = 256 * 1024;
const PAUSED_GRACE: Duration = Duration::from_secs(30);
const CREATE_NO_WINDOW: u32 = 0x08000000;

pub type QuickShareState = Arc<Mutex<Option<QuickShare>>>;

pub struct QuickShare {
    python: PathBuf,
    folder: PathBuf,
    child: Option<Receiver>,
    retry_at: Instant,
    idle_deadline: Option<Instant>,
    idle_signal: Arc<Notify>,
    sleeping_snapshot: Value,
    last_outcome: String,
    last_send_outcome: String,
    sender_names: Vec<(String, String)>,
    interface_addresses: Vec<String>,
    refresh_interfaces_at: Instant,
}

impl QuickShare {
    pub fn configured(folder: PathBuf) -> Option<Self> {
        let python = std::env::var_os("LANDROP_QUICK_SHARE_PYTHON")
            .map(PathBuf::from)
            .or_else(|| {
                let executable = std::env::current_exe().ok()?;
                let bundled = executable.parent()?.join(r"quick-share\python.exe");
                bundled.is_file().then_some(bundled)
            })
            .or_else(|| {
                std::env::var_os("LOCALAPPDATA")
                    .map(|base| PathBuf::from(base).join(r"LanDrop\quick-share\Scripts\python.exe"))
            })
            .filter(|path| path.is_absolute() && path.is_file())?;
        Some(Self {
            python,
            folder: folder.join("LanDrop Quick Share"),
            child: None,
            retry_at: Instant::now(),
            idle_deadline: None,
            idle_signal: Arc::new(Notify::new()),
            sleeping_snapshot: Value::Null,
            last_outcome: String::new(),
            last_send_outcome: String::new(),
            sender_names: Vec::new(),
            interface_addresses: Vec::new(),
            refresh_interfaces_at: Instant::now(),
        })
    }

    pub fn managed(receiver: Option<Self>, state: AppState) -> QuickShareState {
        let signal = receiver.as_ref().map(|r| r.idle_signal.clone());
        let shared = Arc::new(Mutex::new(receiver));
        if let Some(signal) = signal {
            let worker = shared.clone();
            tauri::async_runtime::spawn(async move {
                loop {
                    signal.notified().await;
                    loop {
                        let deadline = worker.lock().await.as_ref().and_then(|r| r.idle_deadline);
                        let Some(deadline) = deadline else { break };
                        tokio::time::sleep_until(deadline).await;
                        let mut guard = worker.lock().await;
                        if let Some(receiver) = guard.as_mut() {
                            if receiver.idle_deadline == Some(deadline) {
                                receiver.idle_deadline = None;
                                if receiver.child.is_some() && !state.receive_enabled().await {
                                    receiver.sleep_if_idle().await;
                                }
                            }
                        }
                    }
                }
            });
        }
        shared
    }

    fn defer_sleep(&mut self) {
        if self.idle_deadline.is_none() {
            self.idle_signal.notify_one();
        }
        self.idle_deadline = Some(Instant::now() + PAUSED_GRACE);
    }

    async fn sleep_if_idle(&mut self) {
        // The Python event loop checks sessions and discovery tasks together before yielding.
        let result = self.query(json!({"action": "idleSnapshot"})).await;
        match result {
            Ok(snapshot) if snapshot["transfers"].is_array() => {
                self.sleeping_snapshot = snapshot;
                if let Some(mut child) = self.child.take() {
                    let _ = child.input.shutdown().await;
                    let _ = timeout(Duration::from_secs(2), child._process.wait()).await;
                }
            }
            Ok(_) => self.defer_sleep(),
            Err(error) => {
                tracing::warn!("Quick Share idle check: {error}");
            }
        }
    }

    pub async fn snapshot(&mut self, visible: bool, state: &AppState) -> Value {
        let mut snapshot = if self.child.is_none() && !visible {
            self.sleeping_snapshot.clone()
        } else {
            if self.ensure_started().is_err() {
                return Value::Null;
            }

            if visible {
                self.idle_deadline = None;
                self.refresh_interfaces(state).await;
            } else if self.idle_deadline.is_none() {
                self.defer_sleep();
            }
            match self
                .query(json!({
                    "action": "snapshot", "visible": visible, "deviceName": state.device_name().await,
                    "interfaceAddresses": self.interface_addresses
                }))
                .await
            {
                Ok(snapshot) => snapshot,
                Err(error) => {
                    self.retry_at = Instant::now() + Duration::from_secs(15);
                    tracing::warn!("Quick Share snapshot: {error}");
                    return Value::Null;
                }
            }
        };
        let outcome = &snapshot["outcome"];
        if let Some(id) = outcome["id"].as_str() {
            if id != self.last_outcome {
                self.last_outcome = id.to_owned();
                state.record_transfer_outcome(
                    outcome["completed"] == true,
                    outcome["receivedFolder"].as_str().map(str::to_owned),
                );
            }
        }
        self.name_anonymous_sender(&mut snapshot, state).await;
        let outgoing = &snapshot["outgoing"];
        if let (Some(id), Some(status)) =
            (outgoing["transferId"].as_str(), outgoing["status"].as_str())
        {
            if matches!(status, "completed" | "failed" | "rejected") && id != self.last_send_outcome
            {
                self.last_send_outcome = id.to_owned();
                state.record_transfer_outcome(status == "completed", None);
            }
        }
        snapshot
    }

    fn ensure_started(&mut self) -> Result<(), String> {
        if self.child.is_some() {
            return Ok(());
        }
        if Instant::now() < self.retry_at {
            return Err("Quick Share is restarting. Try again shortly.".into());
        }
        let child = Receiver::start(&self.python, &self.folder).map_err(|error| {
            self.retry_at = Instant::now() + Duration::from_secs(15);
            tracing::warn!("Quick Share startup: {error}");
            "Quick Share could not start".to_owned()
        })?;
        self.child = Some(child);
        self.defer_sleep();
        Ok(())
    }

    pub async fn devices(&mut self, state: &AppState, refresh: bool) -> Result<Vec<Value>, String> {
        self.ensure_started()?;
        self.defer_sleep();
        self.refresh_interfaces(state).await;
        let mut result = self
            .query(json!({
                "action": "devices", "interfaceAddresses": self.interface_addresses, "refresh": refresh
            }))
            .await?;
        let mut devices: Vec<Value> =
            serde_json::from_value(result["devices"].take()).map_err(|error| error.to_string())?;
        let local_peers = state.peers().await;
        for device in &mut devices {
            if device["anonymous"] != true {
                continue;
            }
            if let Some(name) = local_peer_name(&local_peers, &device["ip"], &device["kind"]) {
                device["name"] = json!(name);
            }
        }
        Ok(devices)
    }

    async fn refresh_interfaces(&mut self, state: &AppState) {
        if Instant::now() < self.refresh_interfaces_at {
            return;
        }
        self.interface_addresses = state
            .refresh_local_adapters()
            .await
            .into_iter()
            .filter(|adapter| {
                adapter.status == LocalAdapterStatus::Active
                    && matches!(
                        adapter.adapter_kind,
                        AdapterKind::Ethernet | AdapterKind::EthernetDirect |
                        AdapterKind::Wifi | AdapterKind::WifiDirect
                    )
            })
            .flat_map(|adapter| adapter.ipv4_addresses)
            .collect();
        self.refresh_interfaces_at = Instant::now() + Duration::from_secs(3);
    }

    /// Phones that hide their Quick Share name often run LanDrop too, under a real name.
    async fn name_anonymous_sender(&mut self, snapshot: &mut Value, state: &AppState) {
        if let Some(offer) = snapshot
            .get_mut("incomingOffer")
            .filter(|offer| offer["senderAnonymous"] == true)
        {
            let peers = state.peers().await;
            if let (Some(id), Some(name)) = (
                offer["transferId"].as_str().map(str::to_owned),
                local_peer_name(&peers, &offer["senderIp"], &offer["senderKind"]),
            ) {
                offer["senderName"] = json!(name);
                if !self.sender_names.iter().any(|(known, _)| *known == id) {
                    if self.sender_names.len() >= 12 {
                        self.sender_names.remove(0);
                    }
                    self.sender_names.push((id, name.to_owned()));
                }
            }
        }
        for transfer in snapshot["transfers"].as_array_mut().into_iter().flatten() {
            if let Some((_, name)) = self
                .sender_names
                .iter()
                .find(|(id, _)| transfer["transferId"] == id.as_str())
            {
                transfer["peerName"] = json!(name);
            }
        }
    }

    pub async fn forget(&mut self, transfer_id: Option<&str>) -> Result<Value, String> {
        if !self.sleeping_snapshot.is_null() {
            self.ensure_started()?;
        }
        self.query(json!({ "action": "forget", "transferId": transfer_id }))
            .await
    }

    pub async fn start_send(
        &mut self,
        device_id: &str,
        paths: Vec<PathBuf>,
    ) -> Result<Value, String> {
        self.ensure_started()?;
        self.defer_sleep();
        self.query(json!({ "action": "send", "deviceId": device_id, "paths": paths }))
            .await
    }

    pub async fn send_status(&mut self, transfer_id: &str) -> Result<Value, String> {
        if self.child.is_none() {
            if let Some(job) = self.sleeping_snapshot["transfers"].as_array()
                .and_then(|jobs| jobs.iter().find(|job| job["transferId"] == transfer_id)) {
                return Ok(job.clone());
            }
        }
        self.query(json!({ "action": "sendStatus", "transferId": transfer_id }))
            .await
    }

    pub async fn cancel_transfer(&mut self, transfer_id: &str) -> Result<Value, String> {
        if self.child.is_none() {
            return Ok(json!({ "canceled": false, "alreadyStopped": true }));
        }
        let result = self
            .query(json!({ "action": "cancelTransfer", "transferId": transfer_id }))
            .await;
        if result.is_err() && self.child.is_none() {
            // A failed stdio exchange drops the old child. Its transfer cannot
            // appear in a fresh receiver, and the peer may have missed the notice.
            return Ok(json!({ "canceled": false, "alreadyStopped": true }));
        }
        result
    }

    pub async fn respond(
        &mut self,
        transfer_id: &str,
        accept: bool,
        state: &AppState,
    ) -> Result<Value, String> {
        if accept && !state.receive_enabled().await {
            return Err("Receiving is paused".into());
        }
        self.query(json!({
            "action": "respond", "transferId": transfer_id, "accept": accept
        }))
        .await
    }

    async fn query(&mut self, mut request: Value) -> Result<Value, String> {
        // If the caller disconnects mid-read, drop the process as well. Its next
        // response would otherwise be read by the next request.
        let mut child = self.child.take().ok_or("Quick Share is unavailable")?;
        if !child.bootstrapped && !self.sleeping_snapshot.is_null() {
            request["resumeHistory"] = self.sleeping_snapshot.clone();
        }
        let result = timeout(Duration::from_secs(4), child.exchange(request))
            .await
            .map_err(|_| "Quick Share did not respond")?
            .map_err(|error| error.to_string())?;
        self.child = Some(child);
        self.sleeping_snapshot = Value::Null;
        if let Some(error) = result["error"].as_str() {
            return Err(error.to_owned());
        }
        Ok(result)
    }
}

fn local_peer_name<'a>(peers: &'a [PeerDevice], ip: &Value, kind: &Value) -> Option<&'a str> {
    let mut matching = peers.iter().filter(|peer| {
        ip.as_str() == Some(peer.ip.as_str())
            && (*kind == peer.device_kind.as_str()
                || (*kind == "phone" && peer.device_kind == "android"))
    });
    match (matching.next(), matching.next()) {
        (Some(peer), None) => Some(peer.name.as_str()),
        _ => None,
    }
}

struct Receiver {
    _process: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
    bootstrapped: bool,
}

impl Receiver {
    fn start(python: &Path, folder: &Path) -> std::io::Result<Self> {
        let mut child = Command::new(python)
            .args([
                "-I",
                "-u",
                "-c",
                "import base64, sys; exec(compile(base64.b64decode(sys.stdin.buffer.readline()), '<LanDrop Quick Share>', 'exec'))",
            ])
            .arg(folder)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .creation_flags(CREATE_NO_WINDOW)
            .kill_on_drop(true)
            .spawn()?;
        Ok(Self {
            input: child.stdin.take().expect("piped stdin"),
            output: BufReader::new(child.stdout.take().expect("piped stdout")),
            bootstrapped: false,
            _process: child,
        })
    }

    async fn exchange(&mut self, request: Value) -> std::io::Result<Value> {
        if !self.bootstrapped {
            let mut script = STANDARD.encode(include_bytes!("quick_share_receiver.py"));
            script.push('\n');
            self.input.write_all(script.as_bytes()).await?;
            self.bootstrapped = true;
        }
        let mut data = serde_json::to_vec(&request)?;
        data.push(b'\n');
        self.input.write_all(&data).await?;
        let mut reply = Vec::new();
        (&mut self.output)
            .take(MAX_REPLY)
            .read_until(b'\n', &mut reply)
            .await?;
        if reply.last() != Some(&b'\n') {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "Invalid Quick Share response",
            ));
        }
        Ok(serde_json::from_slice(&reply)?)
    }
}

#[cfg(test)]
mod idle_tests {
    use super::*;

    #[tokio::test]
    #[ignore = "requires the packaged Quick Share Python runtime"]
    async fn paused_worker_releases_memory_and_restores_history() {
        let folder = std::env::temp_dir().join(format!("winlook-idle-{}", uuid::Uuid::new_v4()));
        let mut receiver = QuickShare::configured(folder.clone()).expect("supply LANDROP_QUICK_SHARE_PYTHON");
        let state = AppState::new();
        state.set_receive_enabled(false).await;
        let job = json!({"transferId": "quick-send-fixture", "direction": "outgoing", "status": "completed"});
        receiver.sleeping_snapshot = json!({"transfers": [job]});
        receiver.ensure_started().unwrap();
        let first = receiver.child.as_ref().unwrap()._process.id().unwrap();
        let snapshot = receiver.snapshot(false, &state).await;
        assert_eq!(snapshot["outgoing"], job);
        let shared = QuickShare::managed(Some(receiver), state.clone());
        timeout(PAUSED_GRACE + Duration::from_secs(12), async {
            loop {
                if shared.lock().await.as_ref().unwrap().child.is_none() { break }
                tokio::time::sleep(Duration::from_millis(200)).await;
            }
        }).await.expect("paused worker should exit even without further requests");
        let mut guard = shared.lock().await;
        let receiver = guard.as_mut().unwrap();
        assert_eq!(receiver.snapshot(false, &state).await["outgoing"], job);
        assert_eq!(receiver.send_status("quick-send-fixture").await.unwrap(), job);
        assert!(receiver.child.is_none());
        receiver.ensure_started().unwrap();
        assert_ne!(receiver.child.as_ref().unwrap()._process.id().unwrap(), first);
        assert_eq!(receiver.send_status("quick-send-fixture").await.unwrap(), job);
        receiver.child.take();
        std::fs::remove_dir(folder.join("LanDrop Quick Share")).unwrap();
        std::fs::remove_dir(folder).unwrap();
    }
}
