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
}

impl QuickShare {
    pub fn configured(folder: PathBuf) -> Option<Self> {
        let python = std::env::var_os("LANDROP_QUICK_SHARE_PYTHON")
            .map(PathBuf::from)
            .filter(|path| path.is_absolute())?;
        Some(Self {
            python,
            folder: folder.join("LanDrop Quick Share"),
            child: None,
            retry_at: Instant::now(),
            last_outcome: String::new(),
        })
    }

    pub async fn snapshot(&mut self, visible: bool, state: &AppState) -> Value {
        if self.child.is_none() && (!visible || Instant::now() < self.retry_at) {
            return Value::Null;
        }
        if self.child.is_none() {
            match Receiver::start(&self.python, &self.folder) {
                Ok(child) => self.child = Some(child),
                Err(error) => {
                    self.retry_at = Instant::now() + Duration::from_secs(15);
                    tracing::warn!("Quick Share startup: {error}");
                    return Value::Null;
                }
            }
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
        snapshot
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
