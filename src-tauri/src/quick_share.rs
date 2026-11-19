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

use crate::app::AppState;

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
        })
    }

    pub async fn snapshot(&mut self, visible: bool, state: &AppState) -> Value {
        if self.child.is_none() && !visible {
            return Value::Null;
        }
        if self.ensure_started().is_err() {
            return Value::Null;
        }

        let snapshot = match self
            .query(json!({ "action": "snapshot", "visible": visible }))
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
            let mut matching = local_peers.iter().filter(|peer| {
                device["ip"].as_str() == Some(peer.ip.as_str())
                    && (device["kind"] == peer.device_kind.as_str()
                        || (device["kind"] == "phone" && peer.device_kind == "android"))
            });
            if let (Some(peer), None) = (matching.next(), matching.next()) {
                device["name"] = json!(peer.name);
            }
        }
        Ok(devices)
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
