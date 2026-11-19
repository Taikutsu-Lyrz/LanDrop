"""Headless Quick Share for Windows. JSON control stays on stdio."""

import asyncio
import contextlib
import json
import shutil
import socket
import sys
import tempfile
import time
import uuid
from pathlib import Path

from multidrop.backends.quickshare import connection, frames, inbound, outbound
from multidrop.backends.quickshare.mdns import MdnsPublisher, browse, default_address
from multidrop.backends.quickshare.pb import offline_wire_formats_pb2 as ow
from multidrop.core import TransferError

# Phones that hide their name (Contacts / Your devices visibility) set bit 0x10 in
# endpoint info and Nearby Connections then copies the raw endpoint info bytes into
# endpoint_name, so the library's fallback shows binary salt as the sender name.
# Keep the request so the receiver can pick a readable name itself.
connection_requests = {}
_read_offline_plain = connection.QSConnection.read_offline_plain


async def _read_offline_plain_recording(self, expected_type):
    frame = await _read_offline_plain(self, expected_type)
    if expected_type == ow.V1Frame.CONNECTION_REQUEST:
        connection_requests[self.peer_address] = frame.connection_request
    return frame


connection.QSConnection.read_offline_plain = _read_offline_plain_recording

host_names = {}


def readable(name):
    name = (name or "").strip()
    if not name or len(name) > 128 or "\ufffd" in name or not name.isprintable():
        return None
    return name


def kind_name(device_type):
    return frames.DEVICE_TYPE_NAMES.get(device_type, "unknown")


def fallback_name(kind):
    if kind in ("phone", "tablet", "foldable"):
        return f"Android {kind}"
    return f"Nearby {kind if kind != 'unknown' else 'device'}"


async def host_name(ip):
    """The router's DHCP name for the phone, which usually is its device name."""
    if ip in host_names:
        return host_names[ip]
    name = None
    try:
        host = (await asyncio.wait_for(asyncio.to_thread(socket.gethostbyaddr, ip), 1.5))[0]
        label = host.split(".")[0]
        if label and label != ip and not label.replace("-", "").isdigit():
            name = readable(label)
    except (OSError, TimeoutError, UnicodeError):
        pass
    host_names[ip] = name
    return name


async def sender_identity(address):
    """(name, kind, real) for the phone that just connected."""
    request = connection_requests.pop(address, None)
    kind, name = "phone", None
    if request is not None:
        try:
            info = frames.EndpointInfo.parse(request.endpoint_info)
            kind = kind_name(info.device_type)
            name = readable(info.name)
        except ValueError:
            pass
        if not name and request.endpoint_name != request.endpoint_id:
            name = readable(request.endpoint_name)
    if name:
        return name, kind, True
    return await host_name(address) or fallback_name(kind), kind, False


def transfer_summary(transfer_id, direction, peer_name, display_name, file_count, total_bytes=0):
    """A LanDrop TransferSummary, plus the fields the Quick Share status line uses."""
    return {
        "transferId": transfer_id,
        "peerName": peer_name[:160],
        "direction": direction,
        "status": "transferring",
        "fileCount": file_count,
        "totalBytes": total_bytes,
        "completedBytes": 0,
        "progressPct": 0,
        "currentFile": None,
        "speedMbps": None,
        "etaSeconds": None,
        "displayName": display_name[:255],
        "verificationCode": "",
        "detail": "",
    }


class Receiver:
    def __init__(self, folder):
        self.folder = folder
        self.endpoint = frames.new_endpoint_id()
        self.server = None
        self.publisher = None
        self.session = None
        self.offer = None
        self.decision = None
        self.active = None
        self.outcome = None
        self.scan = None
        self.scan_started = float("-inf")
        self.peers = {}
        self.jobs = {}
        self.received = {}
        self.sender = None
        self.device_name = socket.gethostname()[:60]

    async def discover(self):
        address = default_address()
        peers = await browse(2, addresses=[address], exclude_endpoint=self.endpoint)
        now = time.monotonic()
        self.peers = {
            f"quick-peer-{peer.endpoint_id}": (peer, now)
            for peer in peers
        }
        await asyncio.gather(*(
            host_name(peer.address) for peer in peers if not readable(peer.info.name)
        ))

    @staticmethod
    def peer_name(peer):
        name = readable(peer.info.name)
        if name:
            return name, True
        return host_names.get(peer.address) or fallback_name(kind_name(peer.info.device_type)), False

    def devices(self):
        now = time.monotonic()
        if (not self.scan or self.scan.done()) and now - self.scan_started >= 3:
            self.scan_started = now
            self.scan = asyncio.create_task(self.refresh_devices())
        devices = []
        for key, (peer, found_at) in self.peers.items():
            if now - found_at > 10:
                continue
            name, real = self.peer_name(peer)
            devices.append({
                "id": key, "name": name[:128], "kind": kind_name(peer.info.device_type),
                "source": "quickShare", "anonymous": not real,
                "ip": peer.address, "port": peer.port,
            })
        return sorted(devices, key=lambda device: device["name"].casefold())

    async def refresh_devices(self):
        try:
            await self.discover()
        except (OSError, ValueError):
            return

    def start_send(self, request):
        if self.sender and not self.sender.done():
            return {"error": "A Quick Share send is already in progress"}
        entry = self.peers.get(request.get("deviceId"))
        if entry is None or time.monotonic() - entry[1] > 10:
            return {"error": "This Quick Share device left Receive mode. Refresh and try again."}
        paths = [Path(path) for path in request.get("paths", [])]
        if not paths or len(paths) > 128 or not all(path.is_absolute() for path in paths):
            return {"error": "Choose up to 128 local files for Quick Share"}
        transfer_id = "quick-send-" + uuid.uuid4().hex
        peer = entry[0]
        job = transfer_summary(transfer_id, "outgoing", self.peer_name(peer)[0], paths[0].name, len(paths))
        job["status"] = "scanning"
        if len(self.jobs) >= 12:
            del self.jobs[next(iter(self.jobs))]
        self.jobs[transfer_id] = job
        self.sender = asyncio.create_task(self.send(peer, paths, job))
        return {"transferId": transfer_id}

    async def send(self, peer, paths, job):
        sent = 0
        size_by_name = {}

        def collect():
            entries = []
            for index, path in enumerate(paths):
                if path.is_symlink() or not path.is_file():
                    raise TransferError("Quick Share sends individual files. Select files to continue.")
                # Distinct file names make progress unambiguous even when two
                # files were picked from different folders with the same name.
                name = path.name
                if name in size_by_name:
                    name = f"{path.stem} ({index + 1}){path.suffix}"
                    while name in size_by_name:
                        name = f"_{name}"
                size_by_name[name] = path.stat().st_size
                entries.append((path, name))
            return entries

        def event(name, details):
            nonlocal sent
            if name == "pin":
                job["verificationCode"] = details["pin"]
            elif name == "waiting":
                job["status"] = "awaiting_accept"
            elif name in ("progress", "file_sent"):
                if name == "file_sent":
                    sent += size_by_name[details["file"]]
                job["status"] = "transferring"
                job["completedBytes"] = min(total, sent + details.get("done", 0))
                job["progressPct"] = min(100, 100 * job["completedBytes"] // max(1, total))
                job["currentFile"] = details.get("file")

        try:
            entries = await asyncio.to_thread(collect)
            total = sum(size_by_name.values())
            job["totalBytes"] = total
            await outbound.send(peer.address, peer.port, our_name=self.device_name,
                                entries=entries, on_event=event)
        except (TransferError, OSError, ValueError) as error:
            status = "rejected" if str(error) == "rejected by receiver" else "failed"
            job.update(status=status, detail=str(error), currentFile=None)
        else:
            job.update(status="completed", progressPct=100, completedBytes=total, currentFile=None)

    async def set_visible(self, visible, device_name=None):
        if not visible and self.decision and not self.decision.done():
            self.decision.set_result(False)
        name = (readable(device_name) or socket.gethostname())[:60]
        renamed = name != self.device_name
        self.device_name = name
        address = default_address() if visible else None
        if address and address.startswith("127."):
            address = None
        if self.publisher and self.publisher.addresses == [address] and not renamed:
            return
        if self.server:
            self.server.close()
            self.server = None
        if self.publisher:
            publisher, self.publisher = self.publisher, None
            await publisher.stop()
        if address:
            publisher = MdnsPublisher([address])
            server = await asyncio.start_server(self.receive, address, frames.DEFAULT_PORT)
            try:
                info = frames.EndpointInfo(self.device_name, frames.DEVICE_LAPTOP)
                await publisher.start(self.endpoint, server.sockets[0].getsockname()[1], info)
            except Exception:
                server.close()
                await server.wait_closed()
                await publisher.stop()
                raise
            self.server, self.publisher = server, publisher

    async def receive(self, reader, writer):
        if self.session is not None or self.server is None:
            writer.close()
            await writer.wait_closed()
            return
        self.session = asyncio.current_task()
        transfer_id = "quick-share-" + uuid.uuid4().hex
        pin = ""
        completed_bytes = 0
        completed = False
        accepted = False

        async def offer_files(offer):
            nonlocal accepted
            files = offer.files
            if (self.server is None or not pin or len(files) > 128
                or len({file.id for file in files}) != len(files)
                or not all(file.text is None and 0 <= file.size <= 2**63 - 1 for file in files)
                or offer.total_size > 2**63 - 1):
                return set()
            sender_name, sender_kind, real_name = await sender_identity(offer.sender_address)
            self.decision = asyncio.get_running_loop().create_future()
            self.offer = {
                "transferId": transfer_id,
                "source": "quickShare",
                "verificationCode": pin,
                "senderName": sender_name[:160],
                "senderAnonymous": not real_name,
                "senderIp": offer.sender_address,
                "senderKind": sender_kind,
                "fileCount": len(files),
                "directoryCount": 0,
                "topLevelItems": [
                    {"name": file.name[:255], "kind": "file", "size": file.size}
                    for file in files
                ],
                "totalBytes": offer.total_size,
            }
            try:
                async with asyncio.timeout(90):
                    accepted = await self.decision
                if accepted:
                    self.active = transfer_summary(
                        transfer_id, "incoming", self.offer["senderName"], files[0].name,
                        len(files), offer.total_size,
                    )
                    if len(self.received) >= 12:
                        del self.received[next(iter(self.received))]
                    self.received[transfer_id] = self.active
                return {file.id for file in files} if accepted else set()
            except TimeoutError:
                return set()
            finally:
                self.offer = self.decision = None

        def event(name, details):
            nonlocal pin, completed_bytes, completed
            if name == "pin":
                pin = details["pin"]
            elif self.active is not None:
                if name in ("progress", "file_received"):
                    # The backend sends a size with progress and one final event per file.
                    # Recheck the actual file size for the small files sent as one payload.
                    if name == "file_received":
                        completed_bytes += Path(details["path"]).stat().st_size
                    done = min(self.active["totalBytes"], completed_bytes + details.get("done", 0))
                    self.active["completedBytes"] = done
                    self.active["progressPct"] = min(
                        100, 100 * done // max(1, self.active["totalBytes"])
                    )
                elif name == "session_done":
                    completed = True

        destination = None
        try:
            destination = Path(tempfile.mkdtemp(prefix="Transfer-", dir=self.folder))
            await inbound.handle_inbound(
                reader, writer, download_dir=destination, on_offer=offer_files, on_event=event
            )
        finally:
            connection_requests.pop(writer.get_extra_info("peername", ("",))[0], None)
            if accepted:
                self.outcome = {"id": transfer_id, "completed": completed}
                if self.active is not None:
                    self.active["status"] = "completed" if completed else "failed"
                    if completed:
                        self.active["completedBytes"] = self.active["totalBytes"]
                        self.active["progressPct"] = 100
            self.offer = self.decision = self.active = self.session = None
            writer.close()
            if destination is not None:
                with contextlib.suppress(OSError):
                    destination.rmdir()

    async def command(self, request):
        action = request["action"]
        if action == "snapshot":
            await self.set_visible(request["visible"], request.get("deviceName"))
            return {
                "deviceName": self.device_name,
                "discoverable": self.publisher is not None,
                "incomingOffer": self.offer,
                "receiveFolder": str(self.folder),
                "transfer": self.active,
                "outcome": self.outcome,
                "outgoing": next(reversed(self.jobs.values()), None),
                "transfers": [*self.received.values(), *self.jobs.values()],
            }
        if action == "devices":
            return {"devices": self.devices()}
        if action == "send":
            return self.start_send(request)
        if action == "forget":
            target = request.get("transferId")
            for history in (self.received, self.jobs):
                for transfer_id in [
                    key for key, item in history.items()
                    if item["status"] in ("completed", "failed", "rejected")
                    and target in (None, key)
                ]:
                    del history[transfer_id]
            return {"forgotten": True}
        if action == "sendStatus":
            return self.jobs.get(request["transferId"], {"error": "Transfer is no longer available"})
        if action != "respond":
            return {"error": "Unknown Quick Share request"}
        if (self.offer is None or self.decision.done()
            or self.offer["transferId"] != request.get("transferId")):
            return {"error": "This Quick Share request has expired"}
        if request["accept"] and shutil.disk_usage(self.folder).free < self.offer["totalBytes"]:
            return {"error": "There is not enough space for the incoming files"}
        self.decision.set_result(request["accept"])
        # Allow the waiting offer to consume the decision before replying.
        await asyncio.sleep(0)
        return {"responded": True}


async def main():
    folder = Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    receiver = Receiver(folder)
    try:
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            try:
                result = await receiver.command(json.loads(line))
            except (OSError, ValueError) as error:
                result = {"error": str(error)}
            print(json.dumps(result, ensure_ascii=True), flush=True)
    finally:
        await receiver.set_visible(False)
        tasks = [task for task in (receiver.session, receiver.sender, receiver.scan) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
