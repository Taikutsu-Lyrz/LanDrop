use std::{
    path::{Path, PathBuf},
    process::Stdio,
    sync::Arc,
    time::Duration,
};

use serde_json::{json, Value};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::{Child, ChildStdin, ChildStdout, Command},
    sync::Mutex,
    time::{timeout, Instant},
};

use crate::{app::AppState, types::PeerDevice};

const MAX_REPLY: u64 = 256 * 1024;
const CREATE_NO_WINDOW: u32 = 0x08000000;

pub type QuickShareState = Arc<Mutex<Option<QuickShare>>>;

pub struct QuickShare {
    python: PathBuf,
    folder: PathBuf,
    child: Option<Receiver>,
    retry_at: Instant,
    last_outcome: String,
    last_send_outcome: String,
    sender_names: Vec<(String, String)>,
}

impl QuickShare {
    pub fn configured(folder: PathBuf) -> Option<Self> {
        let python = std::env::var_os("LANDROP_QUICK_SHARE_PYTHON")
            .map(PathBuf::from)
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
            last_outcome: String::new(),
            last_send_outcome: String::new(),
            sender_names: Vec::new(),
        })
    }

    pub async fn snapshot(&mut self, visible: bool, state: &AppState) -> Value {
        if self.child.is_none() && !visible {
            return Value::Null;
        }
        if self.ensure_started().is_err() {
            return Value::Null;
        }

        let mut snapshot = match self
            .query(json!({
                "action": "snapshot", "visible": visible, "deviceName": state.device_name().await
            }))
            .await
        {
            Ok(snapshot) => snapshot,
            Err(error) => {
                self.retry_at = Instant::now() + Duration::from_secs(15);
                tracing::warn!("Quick Share snapshot: {error}");
                return Value::Null;
            }
        };
        if let Some(id) = snapshot["outcome"]["id"].as_str() {
            if id != self.last_outcome {
                self.last_outcome = id.to_owned();
                state.record_transfer_outcome(snapshot["outcome"]["completed"] == true);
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
                state.record_transfer_outcome(status == "completed");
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
        Ok(())
    }

    pub async fn devices(&mut self, state: &AppState) -> Result<Vec<Value>, String> {
        self.ensure_started()?;
        let mut result = self.query(json!({ "action": "devices" })).await?;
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
        self.query(json!({ "action": "forget", "transferId": transfer_id }))
            .await
    }

    pub async fn start_send(
        &mut self,
        device_id: &str,
        paths: Vec<PathBuf>,
    ) -> Result<Value, String> {
        self.query(json!({ "action": "send", "deviceId": device_id, "paths": paths }))
            .await
    }

    pub async fn send_status(&mut self, transfer_id: &str) -> Result<Value, String> {
        self.query(json!({ "action": "sendStatus", "transferId": transfer_id }))
            .await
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

    async fn query(&mut self, request: Value) -> Result<Value, String> {
        // If the caller disconnects mid-read, drop the process as well. Its next
        // response would otherwise be read by the next request.
        let mut child = self.child.take().ok_or("Quick Share is unavailable")?;
        let result = timeout(Duration::from_secs(4), child.exchange(request))
            .await
            .map_err(|_| "Quick Share did not respond")?
            .map_err(|error| error.to_string())?;
        self.child = Some(child);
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
}

impl Receiver {
    fn start(python: &Path, folder: &Path) -> std::io::Result<Self> {
        let mut child = Command::new(python)
            .args(["-I", "-u", "-c", include_str!("quick_share_receiver.py")])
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
            _process: child,
        })
    }

    async fn exchange(&mut self, request: Value) -> std::io::Result<Value> {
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
