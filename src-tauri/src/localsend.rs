//! LocalSend v2 interop. LocalSend devices (for example an iPhone running the
//! LocalSend app) join the normal peer list, receive through the normal send
//! flow, and send through the normal incoming-offer dialog.

use std::collections::{HashMap, HashSet};
use std::convert::Infallible;
use std::env;
use std::fs as std_fs;
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, OnceLock};
use std::task::{Context, Poll};
use std::time::{Duration, Instant};

use bytes::Bytes;
use http_body_util::combinators::BoxBody;
use http_body_util::{BodyExt, Full, Limited};
use hyper::body::{Body, Frame, Incoming, SizeHint};
use hyper::header::{HeaderValue, CONTENT_TYPE, HOST};
use hyper::{Method, Request, Response, StatusCode};
use hyper_util::rt::{TokioIo, TokioTimer};
use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::crypto::{verify_tls12_signature, verify_tls13_signature, CryptoProvider};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer, ServerName, UnixTime};
use rustls::{ClientConfig, DigitallySignedStruct, ServerConfig, SignatureScheme};
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};
use socket2::{Domain, Protocol, Socket, Type};
use tokio::fs;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream, UdpSocket};
use tokio::sync::{mpsc, oneshot, Mutex};
use tokio::time::{sleep, timeout};
use tokio_rustls::{TlsAcceptor, TlsConnector};
use tracing::{debug, warn};
use uuid::Uuid;

use crate::app::AppState;
use crate::config::settings::QuickSaveMode;
use crate::discovery::adapter::{enumerate_discovery_endpoints, AdapterKind};
use crate::events;
use crate::notifications;
use crate::remote::{protect_for_current_user, unprotect_for_current_user};
use crate::transfer::stream;
use crate::types::{
    now_ms, Availability, IncomingTransferDecision, IncomingTransferOffer, PeerDevice, SendDraft,
    TransferDirection, TransferManifestEntryKind, TransferStatus, TransferSummary,
    TransferTopLevelItem,
};

const PORT: u16 = 53317;
const MULTICAST_GROUP: Ipv4Addr = Ipv4Addr::new(224, 0, 0, 167);
const PROTOCOL_VERSION: &str = "2.1";
const API: &str = "/api/localsend/v2";
const PEER_PREFIX: &str = "localsend-";
// LanDrop drops peers that have not been seen for 30 seconds. Every
// announcement makes LocalSend devices register again, which keeps them listed.
const ANNOUNCE_INTERVAL: Duration = Duration::from_secs(8);
const SCAN_INTERVAL: Duration = Duration::from_secs(30);
const PROBE_TIMEOUT: Duration = Duration::from_millis(1500);
const DECISION_TIMEOUT: Duration = Duration::from_secs(300);
const IDLE_SESSION: Duration = Duration::from_secs(60);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const PROGRESS_INTERVAL: Duration = Duration::from_millis(200);
const MAX_JSON: usize = 4 * 1024 * 1024;
const MAX_FILES: usize = 10_000;
const CHUNK: usize = 256 * 1024;
const CANCELED: &str = "Transfer canceled by user.";
const SENDER_CANCELED: &str = "The sender canceled the transfer.";

static SERVICE: OnceLock<Arc<LocalSend>> = OnceLock::new();

type ServerResponse = Response<Full<Bytes>>;
type RequestBody = BoxBody<Bytes, std::io::Error>;

pub(crate) fn start(state: AppState, app: tauri::AppHandle) {
    tauri::async_runtime::spawn(async move {
        let service = match LocalSend::new() {
            Ok(service) => Arc::new(service),
            Err(error) => {
                warn!("LocalSend is unavailable: {error}");
                return;
            }
        };
        let _ = SERVICE.set(service.clone());
        tokio::join!(
            service.clone().serve(state.clone(), app.clone()),
            service.discover(state, app)
        );
    });
}

pub(crate) fn is_peer(device_id: &str) -> bool {
    device_id.starts_with(PEER_PREFIX)
}

#[derive(Serialize, Deserialize)]
struct Identity {
    certificate_der: Vec<u8>,
    private_key_der: Vec<u8>,
}

impl Identity {
    fn private_key(&self) -> PrivateKeyDer<'static> {
        PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(self.private_key_der.clone()))
    }

    fn certificate(&self) -> CertificateDer<'static> {
        CertificateDer::from(self.certificate_der.clone())
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct DeviceInfo {
    alias: String,
    #[serde(default)]
    version: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    device_model: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    device_type: Option<String>,
    #[serde(default)]
    fingerprint: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    port: Option<u16>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    protocol: Option<String>,
    #[serde(default)]
    download: bool,
}

#[derive(Clone)]
struct Remote {
    ip: String,
    port: u16,
    https: bool,
    fingerprint: String,
}

#[derive(Deserialize)]
struct PrepareRequest {
    info: DeviceInfo,
    files: HashMap<String, FileDto>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct FileDto {
    file_name: String,
    size: u64,
    #[serde(default)]
    sha256: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct PrepareResponse {
    session_id: String,
    #[serde(default)]
    files: HashMap<String, String>,
}

enum Slot {
    Idle,
    Pending {
        ip: IpAddr,
        cancel: Option<oneshot::Sender<()>>,
    },
    Active(Session),
}

struct Session {
    id: String,
    transfer_id: String,
    ip: IpAddr,
    root: PathBuf,
    files: HashMap<String, SessionFile>,
    total_bytes: u64,
    received: Arc<AtomicU64>,
    started_ms: u64,
    last_activity: Instant,
    cancel: Arc<AtomicBool>,
    pause: Arc<AtomicBool>,
}

struct SessionFile {
    token: String,
    name: String,
    size: u64,
    sha256: Option<String>,
    done: bool,
    uploading: bool,
}

struct UploadJob {
    transfer_id: String,
    name: String,
    size: u64,
    sha256: Option<String>,
    path: PathBuf,
    received: Arc<AtomicU64>,
    total_bytes: u64,
    started_ms: u64,
    cancel: Arc<AtomicBool>,
    pause: Arc<AtomicBool>,
}

enum UploadError {
    Canceled,
    Checksum,
    Failed(String),
}

impl From<std::io::Error> for UploadError {
    fn from(error: std::io::Error) -> Self {
        UploadError::Failed(error.to_string())
    }
}

struct OutgoingFile {
    id: String,
    name: String,
    size: u64,
    path: PathBuf,
}

enum SendError {
    Rejected,
    Canceled,
    Failed(String),
}

impl From<String> for SendError {
    fn from(error: String) -> Self {
        SendError::Failed(error)
    }
}

pub(crate) struct LocalSend {
    identity: Identity,
    fingerprint: String,
    acceptor: TlsAcceptor,
    remotes: Mutex<HashMap<String, Remote>>,
    slot: Mutex<Slot>,
    registered: Mutex<HashMap<String, Instant>>,
}

impl LocalSend {
    fn new() -> Result<Self, String> {
        let identity = load_or_create_identity()?;
        let server = ServerConfig::builder()
            .with_no_client_auth()
            .with_single_cert(vec![identity.certificate()], identity.private_key())
            .map_err(|error| error.to_string())?;
        Ok(Self {
            fingerprint: fingerprint(&identity.certificate_der),
            acceptor: TlsAcceptor::from(Arc::new(server)),
            identity,
            remotes: Mutex::new(HashMap::new()),
            slot: Mutex::new(Slot::Idle),
            registered: Mutex::new(HashMap::new()),
        })
    }

    async fn info(&self, state: &AppState) -> DeviceInfo {
        let identity = state.discovery_identity().await;
        let mobile = matches!(identity.device_kind.as_str(), "phone" | "tablet" | "android");
        DeviceInfo {
            alias: identity.device_name,
            version: PROTOCOL_VERSION.to_string(),
            device_model: Some("Windows".to_string()),
            device_type: Some(if mobile { "mobile" } else { "desktop" }.to_string()),
            fingerprint: self.fingerprint.clone(),
            port: Some(PORT),
            protocol: Some("https".to_string()),
            download: false,
        }
    }

    async fn upsert(
        &self,
        state: &AppState,
        app: &tauri::AppHandle,
        info: &DeviceInfo,
        ip: Ipv4Addr,
        port: u16,
        https: bool,
    ) {
        if info.fingerprint.is_empty() || info.fingerprint == self.fingerprint {
            return;
        }
        let device_id = format!("{PEER_PREFIX}{}", info.fingerprint);
        self.remotes.lock().await.insert(
            device_id.clone(),
            Remote {
                ip: ip.to_string(),
                port,
                https,
                fingerprint: if https {
                    info.fingerprint.clone()
                } else {
                    String::new()
                },
            },
        );
        let model = info.device_model.as_deref().unwrap_or_default().to_ascii_lowercase();
        let kind = match info.device_type.as_deref() {
            Some("mobile") if model.contains("ipad") || model.contains("tablet") => "tablet",
            Some("mobile") => "phone",
            _ => "desktop",
        };
        let peer = PeerDevice {
            device_id,
            instance_id: info.fingerprint.clone(),
            name: info.alias.trim().chars().take(64).collect(),
            device_kind: kind.to_string(),
            ip: ip.to_string(),
            port,
            adapter_kind: adapter_kind(state, ip).await,
            availability: Availability::Available,
            requires_pair_code: false,
            last_seen_ms: now_ms(),
            priority: 10,
        };
        if state.upsert_peer(peer).await {
            let _ = events::emit_devices_updated(app, &state.peers().await);
        }
    }

    // -- discovery ---------------------------------------------------------

    async fn discover(self: Arc<Self>, state: AppState, app: tauri::AppHandle) {
        let socket = match multicast_socket() {
            Ok(socket) => socket,
            Err(error) => {
                warn!("LocalSend discovery is unavailable: {error}");
                return;
            }
        };
        let mut joined = HashSet::new();
        let mut ticker = tokio::time::interval(ANNOUNCE_INTERVAL);
        let mut last_scan: Option<Instant> = None;
        let mut buffer = vec![0u8; 8192];
        loop {
            tokio::select! {
                _ = ticker.tick() => {
                    // Multicast is often filtered by routers, so known devices are
                    // also checked directly, and the subnet is scanned while none are known.
                    let known = self.refresh_known(&state, &app).await;
                    if known == 0 && last_scan.is_none_or(|at| at.elapsed() >= SCAN_INTERVAL) {
                        last_scan = Some(Instant::now());
                        tauri::async_runtime::spawn(self.clone().scan(state.clone(), app.clone()));
                    }
                    let interfaces = interfaces();
                    for interface in &interfaces {
                        if !joined.contains(interface)
                            && socket.join_multicast_v4(MULTICAST_GROUP, *interface).is_ok()
                        {
                            joined.insert(*interface);
                        }
                    }
                    let mut announcement =
                        serde_json::to_value(self.info(&state).await).unwrap_or_default();
                    announcement["announce"] = json!(true);
                    let payload = announcement.to_string();
                    for interface in interfaces {
                        if let Err(error) = send_multicast(payload.as_bytes(), interface) {
                            debug!("LocalSend announcement on {interface} failed: {error}");
                        }
                    }
                }
                received = socket.recv_from(&mut buffer) => {
                    let Ok((length, SocketAddr::V4(from))) = received else { continue };
                    let Ok(info) = serde_json::from_slice::<DeviceInfo>(&buffer[..length]) else {
                        continue;
                    };
                    self.clone().answer_announcement(&state, &app, info, *from.ip()).await;
                }
            }
        }
    }

    async fn answer_announcement(
        self: Arc<Self>,
        state: &AppState,
        app: &tauri::AppHandle,
        info: DeviceInfo,
        ip: Ipv4Addr,
    ) {
        let (Some(port), Some(protocol)) = (info.port, info.protocol.as_deref()) else {
            return;
        };
        if info.fingerprint.is_empty() || info.fingerprint == self.fingerprint {
            return;
        }
        let https = protocol == "https";
        self.upsert(state, app, &info, ip, port, https).await;
        {
            let mut registered = self.registered.lock().await;
            let now = Instant::now();
            if registered
                .get(&info.fingerprint)
                .is_some_and(|at| now.duration_since(*at) < Duration::from_secs(5))
            {
                return;
            }
            registered.insert(info.fingerprint.clone(), now);
        }
        let remote = Remote {
            ip: ip.to_string(),
            port,
            https,
            fingerprint: if https { info.fingerprint } else { String::new() },
        };
        let state = state.clone();
        tauri::async_runtime::spawn(async move {
            if let Err(error) = self.register_with(&state, &remote).await {
                debug!("LocalSend register with {} failed: {error}", remote.ip);
            }
        });
    }

    async fn register_with(&self, state: &AppState, remote: &Remote) -> Result<DeviceInfo, String> {
        let mut client = self.connect(remote).await?;
        let (status, body) = client
            .post("/register", json_body(&self.info(state).await), true)
            .await?;
        if !status.is_success() {
            return Err(format!("status {status}"));
        }
        serde_json::from_slice(&body).map_err(|error| error.to_string())
    }

    /// Re-registers with every LocalSend device still listed, which keeps it listed while it answers.
    async fn refresh_known(self: &Arc<Self>, state: &AppState, app: &tauri::AppHandle) -> usize {
        let listed: HashSet<String> = state.peers().await.into_iter().map(|peer| peer.device_id).collect();
        let remotes: Vec<(String, Remote)> = {
            let mut remotes = self.remotes.lock().await;
            remotes.retain(|device_id, _| listed.contains(device_id));
            remotes.iter().map(|(id, remote)| (id.clone(), remote.clone())).collect()
        };
        for (device_id, remote) in &remotes {
            let (service, state, app) = (self.clone(), state.clone(), app.clone());
            let (device_id, remote) = (device_id.clone(), remote.clone());
            tauri::async_runtime::spawn(async move {
                let Ok(mut info) = service.register_with(&state, &remote).await else {
                    return;
                };
                let known = device_id.trim_start_matches(PEER_PREFIX);
                if info.fingerprint.is_empty() {
                    info.fingerprint = known.to_string();
                }
                if let (true, Ok(ip)) = (info.fingerprint == known, remote.ip.parse()) {
                    service.upsert(&state, &app, &info, ip, remote.port, remote.https).await;
                }
            });
        }
        remotes.len()
    }

    async fn scan(self: Arc<Self>, state: AppState, app: tauri::AppHandle) {
        let targets: Vec<Ipv4Addr> = interfaces()
            .into_iter()
            .filter(|ip| ip.is_private())
            .flat_map(|local| {
                let [a, b, c, _] = local.octets();
                (1..=254)
                    .map(move |host| Ipv4Addr::new(a, b, c, host))
                    .filter(move |target| *target != local)
            })
            .collect();
        let probes = Arc::new(tokio::sync::Semaphore::new(50));
        for target in targets {
            let Ok(permit) = probes.clone().acquire_owned().await else {
                return;
            };
            let (service, state, app) = (self.clone(), state.clone(), app.clone());
            tauri::async_runtime::spawn(async move {
                let _permit = permit;
                let remote = Remote {
                    ip: target.to_string(),
                    port: PORT,
                    https: true,
                    fingerprint: String::new(),
                };
                if let Ok(Ok(info)) = timeout(PROBE_TIMEOUT, service.register_with(&state, &remote)).await {
                    service.upsert(&state, &app, &info, target, PORT, true).await;
                }
            });
        }
    }

    // -- receiving ---------------------------------------------------------

    async fn serve(self: Arc<Self>, state: AppState, app: tauri::AppHandle) {
        let listener = match TcpListener::bind((Ipv4Addr::UNSPECIFIED, PORT)).await {
            Ok(listener) => listener,
            Err(error) => {
                warn!("LocalSend receiving is unavailable on port {PORT}: {error}");
                return;
            }
        };
        loop {
            let (tcp, from) = match listener.accept().await {
                Ok(connection) => connection,
                Err(error) => {
                    debug!("LocalSend accept failed: {error}");
                    sleep(Duration::from_millis(200)).await;
                    continue;
                }
            };
            let service = self.clone();
            let state = state.clone();
            let app = app.clone();
            tauri::async_runtime::spawn(async move {
                let _ = tcp.set_nodelay(true);
                let Ok(Ok(tls)) = timeout(Duration::from_secs(10), service.acceptor.accept(tcp)).await
                else {
                    return;
                };
                let ip = from.ip();
                let handler = hyper::service::service_fn(move |request| {
                    let service = service.clone();
                    let state = state.clone();
                    let app = app.clone();
                    async move { Ok::<_, Infallible>(service.route(request, ip, &state, &app).await) }
                });
                if let Err(error) = hyper::server::conn::http1::Builder::new()
                    .timer(TokioTimer::new())
                    .serve_connection(TokioIo::new(tls), handler)
                    .await
                {
                    debug!("LocalSend connection from {ip} ended: {error}");
                }
            });
        }
    }

    async fn route(
        self: &Arc<Self>,
        request: Request<Incoming>,
        ip: IpAddr,
        state: &AppState,
        app: &tauri::AppHandle,
    ) -> ServerResponse {
        let query = parse_query(request.uri().query());
        let method = request.method().clone();
        match (method, request.uri().path()) {
            (Method::GET, "/api/localsend/v2/info" | "/api/localsend/v1/info") => {
                json_response(StatusCode::OK, &self.info(state).await)
            }
            (Method::POST, "/api/localsend/v2/register") => {
                self.register(request, ip, state, app).await
            }
            (Method::POST, "/api/localsend/v2/prepare-upload") => {
                self.prepare_upload(request, ip, state, app).await
            }
            (Method::POST, "/api/localsend/v2/upload") => {
                self.upload(request, &query, ip, state, app).await
            }
            (Method::POST, "/api/localsend/v2/cancel") => self.cancel(&query, ip, state, app).await,
            _ => empty(StatusCode::NOT_FOUND),
        }
    }

    async fn register(
        &self,
        request: Request<Incoming>,
        ip: IpAddr,
        state: &AppState,
        app: &tauri::AppHandle,
    ) -> ServerResponse {
        let info: DeviceInfo = match read_json(request).await {
            Ok(info) => info,
            Err(response) => return response,
        };
        if let (IpAddr::V4(ip), Some(port)) = (ip, info.port) {
            let https = info.protocol.as_deref() != Some("http");
            self.upsert(state, app, &info, ip, port, https).await;
        }
        json_response(StatusCode::OK, &self.info(state).await)
    }

    async fn prepare_upload(
        self: &Arc<Self>,
        request: Request<Incoming>,
        ip: IpAddr,
        state: &AppState,
        app: &tauri::AppHandle,
    ) -> ServerResponse {
        let settings = state.bootstrap().await.settings;
        if !settings.receive_enabled {
            return message(StatusCode::FORBIDDEN, "Receiving is paused");
        }
        let prepare: PrepareRequest = match read_json(request).await {
            Ok(prepare) => prepare,
            Err(response) => return response,
        };
        if prepare.files.is_empty() {
            return message(StatusCode::BAD_REQUEST, "No files provided");
        }
        if prepare.files.len() > MAX_FILES
            || !prepare.files.values().all(|file| safe_relative_path(&file.file_name))
        {
            return message(StatusCode::BAD_REQUEST, "Invalid file list");
        }

        let (cancel_tx, cancel_rx) = oneshot::channel();
        let expired = {
            let mut slot = self.slot.lock().await;
            let expired = match &*slot {
                Slot::Active(session)
                    if session.last_activity.elapsed() > IDLE_SESSION
                        || session.cancel.load(Ordering::SeqCst) =>
                {
                    Some(session.transfer_id.clone())
                }
                _ => None,
            };
            if expired.is_some() {
                *slot = Slot::Idle;
            }
            if !matches!(*slot, Slot::Idle) {
                return message(StatusCode::CONFLICT, "Blocked by another session");
            }
            *slot = Slot::Pending {
                ip,
                cancel: Some(cancel_tx),
            };
            expired
        };
        if let Some(transfer_id) = expired {
            finish(state, app, &transfer_id, TransferStatus::Failed, "The sender stopped responding.").await;
        }

        let sender_device_id = format!("{PEER_PREFIX}{}", prepare.info.fingerprint);
        let sender_name: String = prepare.info.alias.trim().chars().take(64).collect();
        if let (IpAddr::V4(v4), Some(port)) = (ip, prepare.info.port) {
            let https = prepare.info.protocol.as_deref() != Some("http");
            self.upsert(state, app, &prepare.info, v4, port, https).await;
        }
        let transfer_id = format!("ls-{}", Uuid::new_v4());
        let total_bytes = prepare
            .files
            .values()
            .fold(0u64, |total, file| total.saturating_add(file.size));
        let (top_level_items, directory_count) = top_level_items(&prepare.files);
        let offer = IncomingTransferOffer {
            transfer_id: transfer_id.clone(),
            sender_device_id: sender_device_id.clone(),
            sender_name: sender_name.clone(),
            total_bytes,
            file_count: prepare.files.len() as u32,
            directory_count,
            requires_pair_code: false,
            top_level_items,
        };
        state
            .upsert_transfer(TransferSummary {
                transfer_id: transfer_id.clone(),
                peer_name: sender_name.clone(),
                display_name: offer.top_level_items.first().map(|item| item.name.clone()),
                direction: TransferDirection::Incoming,
                status: TransferStatus::AwaitingAccept,
                file_count: offer.file_count,
                total_bytes,
                completed_bytes: 0,
                progress_pct: 0.0,
                current_file: Some("Waiting for your response".to_string()),
                speed_mbps: None,
                eta_seconds: None,
            })
            .await;
        let mut guard = PendingGuard {
            service: self.clone(),
            state: state.clone(),
            app: app.clone(),
            transfer_id: transfer_id.clone(),
            armed: true,
        };

        let quick_save = match settings.quick_save_mode {
            QuickSaveMode::On => settings.default_receive_folder.clone(),
            QuickSaveMode::Favorites
                if settings
                    .trusted_device_ids
                    .iter()
                    .any(|device_id| device_id == &sender_device_id) =>
            {
                settings.default_receive_folder.clone()
            }
            QuickSaveMode::Off | QuickSaveMode::Favorites => None,
        };
        let save_path = match quick_save {
            Some(path) => Some(path),
            None => {
                let decision = state.register_pending_incoming(transfer_id.clone()).await;
                state.set_incoming_offer(Some(offer.clone())).await;
                let _ = events::emit_incoming_transfer(app, &Some(offer.clone()));
                emit_transfers(state, app).await;
                let _ = notifications::notify_info(
                    app,
                    "Incoming transfer",
                    &format!("{sender_name} wants to send files to this PC."),
                );
                let decision = tokio::select! {
                    decision = timeout(DECISION_TIMEOUT, decision) => decision.ok().and_then(Result::ok),
                    _ = cancel_rx => return message(StatusCode::FORBIDDEN, "Cancelled by sender"),
                };
                state.cancel_pending_incoming(&transfer_id).await;
                if state.clear_incoming_offer(&transfer_id).await {
                    let _ = events::emit_incoming_transfer(app, &None);
                }
                match decision {
                    Some(IncomingTransferDecision {
                        accept: true,
                        save_path: Some(path),
                    }) => Some(path),
                    _ => None,
                }
            }
        };
        guard.armed = false;

        let Some(save_path) = save_path else {
            *self.slot.lock().await = Slot::Idle;
            state
                .set_transfer_status(
                    &transfer_id,
                    TransferStatus::Rejected,
                    Some("Receiver rejected the transfer.".to_string()),
                )
                .await;
            emit_transfers(state, app).await;
            return message(StatusCode::FORBIDDEN, "Rejected");
        };

        if let IpAddr::V4(v4) = ip {
            state
                .trust_device(&sender_device_id, &sender_name, &v4.to_string())
                .await;
            let _ = events::emit_settings_updated(app, &state.bootstrap().await.settings);
        }
        let (cancel, pause) = state.register_incoming_transfer(transfer_id.clone()).await;
        state
            .set_transfer_status(
                &transfer_id,
                TransferStatus::Transferring,
                Some(format!("Saving into {save_path}")),
            )
            .await;
        emit_transfers(state, app).await;

        let session_id = Uuid::new_v4().to_string();
        let files: HashMap<String, SessionFile> = prepare
            .files
            .into_iter()
            .map(|(id, file)| {
                (
                    id,
                    SessionFile {
                        token: Uuid::new_v4().to_string(),
                        name: file.file_name,
                        size: file.size,
                        sha256: file.sha256.filter(|hash| !hash.is_empty()),
                        done: false,
                        uploading: false,
                    },
                )
            })
            .collect();
        let tokens: serde_json::Map<String, serde_json::Value> = files
            .iter()
            .map(|(id, file)| (id.clone(), json!(file.token)))
            .collect();
        *self.slot.lock().await = Slot::Active(Session {
            id: session_id.clone(),
            transfer_id: transfer_id.clone(),
            ip,
            root: stream::build_destination_root(Path::new(&save_path), &sender_name, &transfer_id),
            files,
            total_bytes,
            received: Arc::new(AtomicU64::new(0)),
            started_ms: now_ms(),
            last_activity: Instant::now(),
            cancel,
            pause,
        });
        json_response(
            StatusCode::OK,
            &json!({ "sessionId": session_id, "files": tokens }),
        )
    }

    async fn upload(
        self: &Arc<Self>,
        request: Request<Incoming>,
        query: &HashMap<String, String>,
        ip: IpAddr,
        state: &AppState,
        app: &tauri::AppHandle,
    ) -> ServerResponse {
        let (Some(session_id), Some(file_id), Some(token)) =
            (query.get("sessionId"), query.get("fileId"), query.get("token"))
        else {
            return message(StatusCode::BAD_REQUEST, "Missing parameters");
        };
        let job = {
            let mut slot = self.slot.lock().await;
            let Slot::Active(session) = &mut *slot else {
                return invalid_token();
            };
            if session.id != *session_id || session.ip != ip {
                return invalid_token();
            }
            if session.cancel.load(Ordering::SeqCst) {
                let transfer_id = session.transfer_id.clone();
                *slot = Slot::Idle;
                drop(slot);
                finish(state, app, &transfer_id, TransferStatus::Canceled, CANCELED).await;
                return invalid_token();
            }
            session.last_activity = Instant::now();
            let root = session.root.clone();
            let Some(file) = session.files.get_mut(file_id) else {
                return invalid_token();
            };
            if file.token != *token || file.done || file.uploading {
                return invalid_token();
            }
            let path = match stream::resolve_destination_path(&root, &file.name, true) {
                Ok(path) => path,
                Err(error) => return message(StatusCode::BAD_REQUEST, &error),
            };
            file.uploading = true;
            UploadJob {
                transfer_id: session.transfer_id.clone(),
                name: file.name.clone(),
                size: file.size,
                sha256: file.sha256.clone(),
                path,
                received: session.received.clone(),
                total_bytes: session.total_bytes,
                started_ms: session.started_ms,
                cancel: session.cancel.clone(),
                pause: session.pause.clone(),
            }
        };

        let result = receive_file(request.into_body(), &job, state, app).await;

        let mut slot = self.slot.lock().await;
        let Slot::Active(session) = &mut *slot else {
            return message(StatusCode::INTERNAL_SERVER_ERROR, "Transfer is no longer active");
        };
        if session.id != *session_id {
            return message(StatusCode::INTERNAL_SERVER_ERROR, "Transfer is no longer active");
        }
        session.last_activity = Instant::now();
        if let Some(file) = session.files.get_mut(file_id) {
            file.uploading = false;
            file.done = result.is_ok();
        }
        match result {
            Ok(()) => {
                if !session.files.values().all(|file| file.done) {
                    return empty(StatusCode::OK);
                }
                let saved_into = session.root.display().to_string();
                *slot = Slot::Idle;
                drop(slot);
                state
                    .update_transfer_progress(&job.transfer_id, job.total_bytes, None, None, None)
                    .await;
                finish(
                    state,
                    app,
                    &job.transfer_id,
                    TransferStatus::Completed,
                    &format!("Transfer completed in {saved_into}"),
                )
                .await;
                let _ = notifications::notify_info(
                    app,
                    "Files received",
                    &format!("Saved incoming files into {saved_into}"),
                );
                empty(StatusCode::OK)
            }
            Err(UploadError::Canceled) => {
                *slot = Slot::Idle;
                drop(slot);
                finish(state, app, &job.transfer_id, TransferStatus::Canceled, CANCELED).await;
                message(StatusCode::INTERNAL_SERVER_ERROR, CANCELED)
            }
            Err(UploadError::Checksum) => {
                message(StatusCode::UNPROCESSABLE_ENTITY, "Checksum mismatch")
            }
            Err(UploadError::Failed(error)) => {
                debug!("LocalSend upload of {} failed: {error}", job.name);
                message(StatusCode::INTERNAL_SERVER_ERROR, &error)
            }
        }
    }

    async fn cancel(
        &self,
        query: &HashMap<String, String>,
        ip: IpAddr,
        state: &AppState,
        app: &tauri::AppHandle,
    ) -> ServerResponse {
        let mut slot = self.slot.lock().await;
        let canceled = match &mut *slot {
            Slot::Pending { ip: sender, cancel } if *sender == ip => {
                if let Some(cancel) = cancel.take() {
                    let _ = cancel.send(());
                }
                None
            }
            Slot::Active(session)
                if session.ip == ip
                    && query.get("sessionId").is_none_or(|id| *id == session.id) =>
            {
                session.cancel.store(true, Ordering::SeqCst);
                Some(session.transfer_id.clone())
            }
            _ => None,
        };
        if let Some(transfer_id) = canceled {
            *slot = Slot::Idle;
            drop(slot);
            finish(state, app, &transfer_id, TransferStatus::Canceled, SENDER_CANCELED).await;
        }
        empty(StatusCode::OK)
    }

    // -- sending -----------------------------------------------------------

    fn connector(&self, pin: &str) -> Result<TlsConnector, String> {
        let verifier = AnyCertificate {
            pin: (!pin.is_empty()).then(|| pin.to_ascii_uppercase()),
            provider: Arc::new(rustls::crypto::ring::default_provider()),
        };
        let mut config = ClientConfig::builder()
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(verifier))
            .with_client_auth_cert(vec![self.identity.certificate()], self.identity.private_key())
            .map_err(|error| error.to_string())?;
        config.alpn_protocols = vec![b"http/1.1".to_vec()];
        Ok(TlsConnector::from(Arc::new(config)))
    }

    async fn connect(&self, remote: &Remote) -> Result<Client, String> {
        let authority = format!("{}:{}", remote.ip, remote.port);
        let tcp = timeout(CONNECT_TIMEOUT, TcpStream::connect(&authority))
            .await
            .map_err(|_| format!("Connection to {authority} timed out"))?
            .map_err(|error| error.to_string())?;
        let _ = tcp.set_nodelay(true);
        let io: Box<dyn Io> = if remote.https {
            let ip: IpAddr = remote
                .ip
                .parse()
                .map_err(|_| "Invalid LocalSend address".to_string())?;
            let tls = timeout(
                CONNECT_TIMEOUT,
                self.connector(&remote.fingerprint)?
                    .connect(ServerName::from(ip), tcp),
            )
            .await
            .map_err(|_| "The secure connection timed out".to_string())?
            .map_err(|error| error.to_string())?;
            Box::new(tls)
        } else {
            Box::new(tcp)
        };
        let (sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(io))
            .await
            .map_err(|error| error.to_string())?;
        tauri::async_runtime::spawn(async move {
            let _ = connection.await;
        });
        Ok(Client { sender, authority })
    }

    async fn run_send(
        &self,
        state: &AppState,
        app: &tauri::AppHandle,
        remote: &Remote,
        transfer_id: &str,
        files: &[OutgoingFile],
        total_bytes: u64,
        cancel: &Arc<AtomicBool>,
        pause: &Arc<AtomicBool>,
    ) -> Result<(), SendError> {
        let mut client = self.connect(remote).await?;
        let file_map: serde_json::Map<String, serde_json::Value> = files
            .iter()
            .map(|file| {
                (
                    file.id.clone(),
                    json!({
                        "id": file.id,
                        "fileName": file.name,
                        "size": file.size,
                        "fileType": mime_type(&file.name),
                    }),
                )
            })
            .collect();
        let request = json!({ "info": self.info(state).await, "files": file_map });
        let (status, body) = until_canceled(
            client.post("/prepare-upload", json_body(&request), true),
            cancel,
        )
        .await?;
        let accepted = match status.as_u16() {
            200 => serde_json::from_slice::<PrepareResponse>(&body)
                .map_err(|_| "The device sent an invalid response.".to_string())?,
            204 => return Ok(()),
            403 => return Err(SendError::Rejected),
            409 => return Err("The device is busy with another transfer.".to_string().into()),
            401 | 429 => {
                return Err("The device requires a PIN. Turn off the PIN in LocalSend to receive from LanDrop.".to_string().into())
            }
            code => return Err(format!("The device answered with status {code}.").into()),
        };

        state
            .set_transfer_status(transfer_id, TransferStatus::Transferring, Some("Sending".to_string()))
            .await;
        emit_transfers(state, app).await;
        let sent = Arc::new(AtomicU64::new(0));
        let started_ms = now_ms();
        for file in files {
            let Some(token) = accepted.files.get(&file.id) else {
                continue;
            };
            let path = format!(
                "/upload?sessionId={}&fileId={}&token={}",
                encode(&accepted.session_id),
                encode(&file.id),
                encode(token)
            );
            let body = file_body(file.path.clone(), file.size, sent.clone(), cancel.clone(), pause.clone());
            let upload = client.post(&path, body, false);
            tokio::pin!(upload);
            let mut ticker = tokio::time::interval(PROGRESS_INTERVAL);
            let result = loop {
                tokio::select! {
                    result = &mut upload => break result,
                    _ = ticker.tick() => {
                        if cancel.load(Ordering::SeqCst) {
                            self.cancel_remote(remote, &accepted.session_id).await;
                            return Err(SendError::Canceled);
                        }
                        let _ = stream::emit_progress(
                            state, app, transfer_id, total_bytes, sent.load(Ordering::SeqCst), &file.name, started_ms,
                        ).await;
                    }
                }
            };
            match result {
                Ok((status, _)) if status.is_success() => {}
                Ok((status, _)) => {
                    return Err(format!("The device stopped the transfer (status {status}).").into())
                }
                Err(_) if cancel.load(Ordering::SeqCst) => {
                    self.cancel_remote(remote, &accepted.session_id).await;
                    return Err(SendError::Canceled);
                }
                Err(error) => return Err(error.into()),
            }
        }
        state
            .update_transfer_progress(transfer_id, total_bytes, None, None, None)
            .await;
        Ok(())
    }

    async fn cancel_remote(&self, remote: &Remote, session_id: &str) {
        let request = async {
            let mut client = self.connect(remote).await?;
            client
                .post(&format!("/cancel?sessionId={}", encode(session_id)), empty_body(), false)
                .await
        };
        let _ = timeout(Duration::from_secs(3), request).await;
    }
}

pub(crate) async fn send(
    state: AppState,
    app: tauri::AppHandle,
    peer: PeerDevice,
    draft: SendDraft,
    transfer_id: String,
) -> Result<TransferSummary, String> {
    let service = SERVICE
        .get()
        .cloned()
        .ok_or_else(|| "LocalSend is unavailable".to_string())?;
    let remote = service
        .remotes
        .lock()
        .await
        .get(&peer.device_id)
        .cloned()
        .ok_or_else(|| "selected device is no longer available".to_string())?;
    let files: Vec<OutgoingFile> = draft
        .manifest_entries
        .iter()
        .filter(|entry| matches!(entry.kind, TransferManifestEntryKind::File))
        .filter_map(|entry| {
            Some(OutgoingFile {
                id: Uuid::new_v4().to_string(),
                name: entry.relative_path.replace('\\', "/"),
                size: entry.size.unwrap_or(0),
                path: PathBuf::from(entry.source_path.as_ref()?),
            })
        })
        .collect();
    if files.is_empty() {
        return Err("Choose files to send".to_string());
    }
    let total_bytes = files.iter().fold(0u64, |total, file| total.saturating_add(file.size));
    let summary = TransferSummary {
        transfer_id: transfer_id.clone(),
        peer_name: peer.name.clone(),
        display_name: draft.top_level_items.first().map(|item| item.name.clone()),
        direction: TransferDirection::Outgoing,
        status: TransferStatus::AwaitingAccept,
        file_count: files.len() as u32,
        total_bytes,
        completed_bytes: 0,
        progress_pct: 0.0,
        current_file: Some("Waiting for receiver approval".to_string()),
        speed_mbps: None,
        eta_seconds: None,
    };
    state.upsert_transfer(summary.clone()).await;
    emit_transfers(&state, &app).await;
    let (cancel, pause) = state
        .register_outgoing_transfer(transfer_id.clone(), peer.device_id.clone(), None, draft)
        .await;

    tauri::async_runtime::spawn(async move {
        let result = service
            .run_send(&state, &app, &remote, &transfer_id, &files, total_bytes, &cancel, &pause)
            .await;
        let (status, detail) = match result {
            Ok(()) => (TransferStatus::Completed, format!("Sent to {}", peer.name)),
            Err(SendError::Rejected) => (
                TransferStatus::Rejected,
                "Receiver rejected the transfer.".to_string(),
            ),
            Err(SendError::Canceled) => (TransferStatus::Canceled, CANCELED.to_string()),
            Err(SendError::Failed(error)) => {
                let _ = notifications::notify_transfer_issue(
                    &app,
                    "Transfer stopped",
                    &format!("{}: {}", peer.name, error),
                );
                (TransferStatus::Failed, error)
            }
        };
        finish(&state, &app, &transfer_id, status, &detail).await;
    });
    Ok(summary)
}

/// Cleans up an offer whose sender went away before the user answered.
struct PendingGuard {
    service: Arc<LocalSend>,
    state: AppState,
    app: tauri::AppHandle,
    transfer_id: String,
    armed: bool,
}

impl Drop for PendingGuard {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        let service = self.service.clone();
        let state = self.state.clone();
        let app = self.app.clone();
        let transfer_id = self.transfer_id.clone();
        tauri::async_runtime::spawn(async move {
            {
                let mut slot = service.slot.lock().await;
                if matches!(*slot, Slot::Pending { .. }) {
                    *slot = Slot::Idle;
                }
            }
            state.cancel_pending_incoming(&transfer_id).await;
            if state.clear_incoming_offer(&transfer_id).await {
                let _ = events::emit_incoming_transfer(&app, &None);
            }
            finish(&state, &app, &transfer_id, TransferStatus::Canceled, SENDER_CANCELED).await;
        });
    }
}

struct Client {
    sender: hyper::client::conn::http1::SendRequest<RequestBody>,
    authority: String,
}

impl Client {
    async fn post(
        &mut self,
        path: &str,
        body: RequestBody,
        json: bool,
    ) -> Result<(StatusCode, Bytes), String> {
        let mut request = Request::post(format!("{API}{path}")).header(HOST, &self.authority);
        if json {
            request = request.header(CONTENT_TYPE, "application/json");
        }
        let request = request.body(body).map_err(|error| error.to_string())?;
        self.sender.ready().await.map_err(|error| error.to_string())?;
        let response = self
            .sender
            .send_request(request)
            .await
            .map_err(|error| error.to_string())?;
        let status = response.status();
        let body = Limited::new(response.into_body(), MAX_JSON)
            .collect()
            .await
            .map_err(|error| error.to_string())?
            .to_bytes();
        Ok((status, body))
    }
}

trait Io: AsyncRead + AsyncWrite + Unpin + Send {}

impl<T: AsyncRead + AsyncWrite + Unpin + Send> Io for T {}

/// Streams a file into an upload request. Progress counts bytes handed to the connection.
struct ChannelBody {
    chunks: mpsc::Receiver<Result<Bytes, std::io::Error>>,
    size: u64,
}

impl Body for ChannelBody {
    type Data = Bytes;
    type Error = std::io::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, std::io::Error>>> {
        self.get_mut()
            .chunks
            .poll_recv(cx)
            .map(|chunk| chunk.map(|chunk| chunk.map(Frame::data)))
    }

    fn size_hint(&self) -> SizeHint {
        SizeHint::with_exact(self.size)
    }
}

fn file_body(
    path: PathBuf,
    size: u64,
    sent: Arc<AtomicU64>,
    cancel: Arc<AtomicBool>,
    pause: Arc<AtomicBool>,
) -> RequestBody {
    let (sender, chunks) = mpsc::channel(4);
    tauri::async_runtime::spawn(async move {
        let mut file = match fs::File::open(&path).await {
            Ok(file) => file,
            Err(error) => {
                let _ = sender.send(Err(error)).await;
                return;
            }
        };
        let mut remaining = size;
        while remaining > 0 {
            while pause.load(Ordering::SeqCst) && !cancel.load(Ordering::SeqCst) {
                sleep(Duration::from_millis(200)).await;
            }
            if cancel.load(Ordering::SeqCst) {
                let _ = sender.send(Err(std::io::Error::other(CANCELED))).await;
                return;
            }
            let mut buffer = vec![0u8; CHUNK.min(remaining as usize)];
            match file.read(&mut buffer).await {
                Ok(0) => {
                    let _ = sender
                        .send(Err(std::io::Error::other("The file changed while it was being sent.")))
                        .await;
                    return;
                }
                Ok(read) => {
                    buffer.truncate(read);
                    remaining -= read as u64;
                    sent.fetch_add(read as u64, Ordering::SeqCst);
                    if sender.send(Ok(Bytes::from(buffer))).await.is_err() {
                        return;
                    }
                }
                Err(error) => {
                    let _ = sender.send(Err(error)).await;
                    return;
                }
            }
        }
    });
    ChannelBody { chunks, size }.boxed()
}

async fn receive_file(
    body: Incoming,
    job: &UploadJob,
    state: &AppState,
    app: &tauri::AppHandle,
) -> Result<(), UploadError> {
    if let Some(parent) = job.path.parent() {
        fs::create_dir_all(parent).await?;
    }
    let temporary = stream::temporary_output_path(&job.path);
    let mut written = 0u64;
    let result = write_body(body, job, &temporary, &mut written, state, app).await;
    if result.is_err() {
        job.received.fetch_sub(written, Ordering::SeqCst);
        let _ = fs::remove_file(&temporary).await;
        return result;
    }
    if fs::metadata(&job.path).await.is_ok() {
        fs::remove_file(&job.path).await?;
    }
    fs::rename(&temporary, &job.path).await?;
    Ok(())
}

async fn write_body(
    mut body: Incoming,
    job: &UploadJob,
    temporary: &Path,
    written: &mut u64,
    state: &AppState,
    app: &tauri::AppHandle,
) -> Result<(), UploadError> {
    let mut file = fs::File::create(temporary).await?;
    let mut hasher = job.sha256.as_ref().map(|_| Sha256::new());
    let mut last_emit = Instant::now();
    while let Some(frame) = body.frame().await {
        let frame = frame.map_err(|error| UploadError::Failed(error.to_string()))?;
        let Ok(data) = frame.into_data() else {
            continue;
        };
        while job.pause.load(Ordering::SeqCst) && !job.cancel.load(Ordering::SeqCst) {
            sleep(Duration::from_millis(200)).await;
        }
        if job.cancel.load(Ordering::SeqCst) {
            return Err(UploadError::Canceled);
        }
        if *written + data.len() as u64 > job.size {
            return Err(UploadError::Failed("The sender sent more data than announced.".to_string()));
        }
        file.write_all(&data).await?;
        if let Some(hasher) = hasher.as_mut() {
            hasher.update(&data);
        }
        *written += data.len() as u64;
        let received = job.received.fetch_add(data.len() as u64, Ordering::SeqCst) + data.len() as u64;
        if last_emit.elapsed() >= PROGRESS_INTERVAL {
            last_emit = Instant::now();
            let _ = stream::emit_progress(
                state,
                app,
                &job.transfer_id,
                job.total_bytes,
                received,
                &job.name,
                job.started_ms,
            )
            .await;
        }
    }
    if *written != job.size {
        return Err(UploadError::Failed("The file was not received completely.".to_string()));
    }
    file.flush().await?;
    if let (Some(hasher), Some(expected)) = (hasher, job.sha256.as_ref()) {
        let actual: String = hasher.finalize().iter().map(|byte| format!("{byte:02x}")).collect();
        if !actual.eq_ignore_ascii_case(expected) {
            return Err(UploadError::Checksum);
        }
    }
    Ok(())
}

async fn until_canceled<T>(
    future: impl std::future::Future<Output = Result<T, String>>,
    cancel: &AtomicBool,
) -> Result<T, SendError> {
    tokio::pin!(future);
    loop {
        tokio::select! {
            result = &mut future => return result.map_err(SendError::Failed),
            _ = sleep(Duration::from_millis(250)) => {
                if cancel.load(Ordering::SeqCst) {
                    return Err(SendError::Canceled);
                }
            }
        }
    }
}

async fn finish(
    state: &AppState,
    app: &tauri::AppHandle,
    transfer_id: &str,
    status: TransferStatus,
    detail: &str,
) {
    state
        .set_transfer_status(transfer_id, status, Some(detail.to_string()))
        .await;
    state.finish_transfer(transfer_id).await;
    emit_transfers(state, app).await;
}

async fn emit_transfers(state: &AppState, app: &tauri::AppHandle) {
    let _ = events::emit_transfers_updated(app, &state.transfers().await);
}

async fn adapter_kind(state: &AppState, ip: Ipv4Addr) -> AdapterKind {
    state
        .bootstrap()
        .await
        .local_adapters
        .into_iter()
        .find(|adapter| {
            adapter
                .ipv4_addresses
                .iter()
                .filter_map(|address| address.split('/').next()?.parse::<Ipv4Addr>().ok())
                .any(|local| local.octets()[..3] == ip.octets()[..3])
        })
        .map(|adapter| adapter.adapter_kind)
        .unwrap_or(AdapterKind::Unknown)
}

#[derive(Debug)]
struct AnyCertificate {
    pin: Option<String>,
    provider: Arc<CryptoProvider>,
}

impl ServerCertVerifier for AnyCertificate {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        _intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        _now: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        match &self.pin {
            Some(pin) if fingerprint(end_entity) != *pin => Err(rustls::Error::General(
                "The LocalSend device presented a different certificate.".to_string(),
            )),
            _ => Ok(ServerCertVerified::assertion()),
        }
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls12_signature(message, cert, dss, &self.provider.signature_verification_algorithms)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls13_signature(message, cert, dss, &self.provider.signature_verification_algorithms)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.provider.signature_verification_algorithms.supported_schemes()
    }
}

fn load_or_create_identity() -> Result<Identity, String> {
    let path = env::var("APPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("."))
        .join("LanDrop")
        .join("localsend-identity.bin");
    if let Ok(protected) = std_fs::read(&path) {
        if let Some(identity) = unprotect_for_current_user(&protected)
            .ok()
            .and_then(|plain| serde_json::from_slice(&plain).ok())
        {
            return Ok(identity);
        }
    }
    let mut params = rcgen::CertificateParams::new(Vec::<String>::new())
        .map_err(|error| error.to_string())?;
    params
        .distinguished_name
        .push(rcgen::DnType::CommonName, "LocalSend User");
    let key_pair = rcgen::KeyPair::generate().map_err(|error| error.to_string())?;
    let certificate = params
        .self_signed(&key_pair)
        .map_err(|error| error.to_string())?;
    let identity = Identity {
        certificate_der: certificate.der().to_vec(),
        private_key_der: key_pair.serialize_der(),
    };
    let plain = serde_json::to_vec(&identity).map_err(|error| error.to_string())?;
    if let Some(parent) = path.parent() {
        std_fs::create_dir_all(parent).map_err(|error| error.to_string())?;
    }
    std_fs::write(&path, protect_for_current_user(&plain)?).map_err(|error| error.to_string())?;
    Ok(identity)
}

fn fingerprint(certificate_der: &[u8]) -> String {
    Sha256::digest(certificate_der)
        .iter()
        .map(|byte| format!("{byte:02X}"))
        .collect()
}

fn multicast_socket() -> std::io::Result<UdpSocket> {
    let socket = Socket::new(Domain::IPV4, Type::DGRAM, Some(Protocol::UDP))?;
    socket.set_reuse_address(true)?;
    socket.bind(&SocketAddr::from((Ipv4Addr::UNSPECIFIED, PORT)).into())?;
    socket.set_nonblocking(true)?;
    UdpSocket::from_std(socket.into())
}

fn send_multicast(payload: &[u8], interface: Ipv4Addr) -> std::io::Result<()> {
    let socket = Socket::new(Domain::IPV4, Type::DGRAM, Some(Protocol::UDP))?;
    socket.set_multicast_if_v4(&interface)?;
    socket.set_multicast_ttl_v4(1)?;
    socket.bind(&SocketAddr::from((interface, 0)).into())?;
    socket.send_to(payload, &SocketAddr::from((MULTICAST_GROUP, PORT)).into())?;
    Ok(())
}

fn interfaces() -> Vec<Ipv4Addr> {
    let mut interfaces: Vec<Ipv4Addr> = enumerate_discovery_endpoints()
        .into_iter()
        .map(|endpoint| endpoint.bind_ip)
        .filter(|ip| !ip.is_unspecified() && !ip.is_loopback())
        .collect();
    interfaces.sort();
    interfaces.dedup();
    interfaces
}

fn safe_relative_path(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 4096
        && !name.contains('\\')
        && name
            .split('/')
            .all(|segment| !segment.is_empty() && segment != "." && segment != ".." && !segment.contains(':'))
}

fn top_level_items(files: &HashMap<String, FileDto>) -> (Vec<TransferTopLevelItem>, u32) {
    let mut items: Vec<TransferTopLevelItem> = Vec::new();
    let mut directories = HashSet::new();
    for file in files.values() {
        let parts: Vec<&str> = file.file_name.split('/').collect();
        for depth in 1..parts.len() {
            directories.insert(parts[..depth].join("/"));
        }
        let kind = if parts.len() > 1 { "directory" } else { "file" };
        match items
            .iter_mut()
            .find(|item| item.name == parts[0] && item.kind == kind)
        {
            Some(item) => item.size = Some(item.size.unwrap_or(0).saturating_add(file.size)),
            None => items.push(TransferTopLevelItem {
                kind: kind.to_string(),
                name: parts[0].to_string(),
                size: Some(file.size),
            }),
        }
    }
    items.sort_by(|left, right| left.name.cmp(&right.name));
    (items, directories.len() as u32)
}

fn mime_type(name: &str) -> &'static str {
    let extension = Path::new(name)
        .extension()
        .and_then(|value| value.to_str())
        .unwrap_or_default()
        .to_ascii_lowercase();
    match extension.as_str() {
        "jpg" | "jpeg" => "image/jpeg",
        "png" => "image/png",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "heic" => "image/heic",
        "heif" => "image/heif",
        "bmp" => "image/bmp",
        "svg" => "image/svg+xml",
        "mp4" | "m4v" => "video/mp4",
        "mov" => "video/quicktime",
        "mkv" => "video/x-matroska",
        "webm" => "video/webm",
        "avi" => "video/x-msvideo",
        "mp3" => "audio/mpeg",
        "m4a" => "audio/mp4",
        "wav" => "audio/wav",
        "flac" => "audio/flac",
        "aac" => "audio/aac",
        "ogg" => "audio/ogg",
        "pdf" => "application/pdf",
        "txt" | "log" | "md" => "text/plain",
        "html" | "htm" => "text/html",
        "csv" => "text/csv",
        "json" => "application/json",
        "zip" => "application/zip",
        "7z" => "application/x-7z-compressed",
        "rar" => "application/vnd.rar",
        "apk" => "application/vnd.android.package-archive",
        "doc" => "application/msword",
        "docx" => "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xls" => "application/vnd.ms-excel",
        "xlsx" => "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "ppt" => "application/vnd.ms-powerpoint",
        "pptx" => "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        _ => "application/octet-stream",
    }
}

fn parse_query(query: Option<&str>) -> HashMap<String, String> {
    query
        .unwrap_or_default()
        .split('&')
        .filter(|pair| !pair.is_empty())
        .map(|pair| {
            let (key, value) = pair.split_once('=').unwrap_or((pair, ""));
            (decode(key), decode(value))
        })
        .collect()
}

fn decode(value: &str) -> String {
    let bytes = value.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        let escaped = (bytes[index] == b'%')
            .then(|| bytes.get(index + 1..index + 3))
            .flatten()
            .and_then(|hex| u8::from_str_radix(std::str::from_utf8(hex).ok()?, 16).ok());
        match (escaped, bytes[index]) {
            (Some(byte), _) => {
                decoded.push(byte);
                index += 3;
            }
            (None, b'+') => {
                decoded.push(b' ');
                index += 1;
            }
            (None, byte) => {
                decoded.push(byte);
                index += 1;
            }
        }
    }
    String::from_utf8_lossy(&decoded).into_owned()
}

fn encode(value: &str) -> String {
    value
        .bytes()
        .map(|byte| {
            if byte.is_ascii_alphanumeric() || b"-_.~".contains(&byte) {
                (byte as char).to_string()
            } else {
                format!("%{byte:02X}")
            }
        })
        .collect()
}

async fn read_json<T: DeserializeOwned>(request: Request<Incoming>) -> Result<T, ServerResponse> {
    let body = Limited::new(request.into_body(), MAX_JSON)
        .collect()
        .await
        .map_err(|_| message(StatusCode::BAD_REQUEST, "Request body is too large"))?
        .to_bytes();
    serde_json::from_slice(&body).map_err(|_| message(StatusCode::BAD_REQUEST, "Invalid JSON body"))
}

fn json_body(value: &impl Serialize) -> RequestBody {
    Full::new(Bytes::from(serde_json::to_vec(value).unwrap_or_default()))
        .map_err(|never| match never {})
        .boxed()
}

fn empty_body() -> RequestBody {
    Full::new(Bytes::new()).map_err(|never| match never {}).boxed()
}

fn respond(status: StatusCode, body: Bytes, json: bool) -> ServerResponse {
    let mut response = Response::new(Full::new(body));
    *response.status_mut() = status;
    if json {
        response
            .headers_mut()
            .insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
    }
    response
}

fn json_response(status: StatusCode, value: &impl Serialize) -> ServerResponse {
    respond(status, Bytes::from(serde_json::to_vec(value).unwrap_or_default()), true)
}

fn message(status: StatusCode, text: &str) -> ServerResponse {
    json_response(status, &json!({ "message": text }))
}

fn empty(status: StatusCode) -> ServerResponse {
    respond(status, Bytes::new(), false)
}

fn invalid_token() -> ServerResponse {
    message(StatusCode::FORBIDDEN, "Invalid token or IP address")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn query_values_are_percent_decoded() {
        let query = parse_query(Some("sessionId=a%2Bb&fileId=some%20file&token=x+y"));
        assert_eq!(query["sessionId"], "a+b");
        assert_eq!(query["fileId"], "some file");
        assert_eq!(query["token"], "x y");
        assert_eq!(decode(&encode("dir/ä b+c")), "dir/ä b+c");
    }

    #[test]
    fn unsafe_file_names_are_rejected() {
        assert!(safe_relative_path("Photos/Vacation/img.jpg"));
        assert!(!safe_relative_path("../secret"));
        assert!(!safe_relative_path("/etc/passwd"));
        assert!(!safe_relative_path("C:/Windows/file"));
        assert!(!safe_relative_path("dir//file"));
        assert!(!safe_relative_path("dir\\file"));
    }

    #[test]
    fn top_level_items_group_folders() {
        let files: HashMap<String, FileDto> = [
            ("1", "Photos/a.jpg", 10),
            ("2", "Photos/Sub/b.jpg", 5),
            ("3", "note.txt", 1),
        ]
        .into_iter()
        .map(|(id, name, size)| {
            (
                id.to_string(),
                FileDto { file_name: name.to_string(), size, sha256: None },
            )
        })
        .collect();
        let (items, directories) = top_level_items(&files);
        assert_eq!(directories, 2);
        assert_eq!(items.len(), 2);
        assert_eq!(items[0].name, "Photos");
        assert_eq!(items[0].size, Some(15));
        assert_eq!(items[1].kind, "file");
    }
}
