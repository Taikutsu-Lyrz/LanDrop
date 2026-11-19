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

from multidrop.backends.quickshare import frames, inbound, outbound
from multidrop.backends.quickshare.mdns import MdnsPublisher, browse, default_address
from multidrop.core import TransferError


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
        self.sender = None

    async def discover(self):
        address = default_address()
        peers = await browse(2, addresses=[address], exclude_endpoint=self.endpoint)
        now = time.monotonic()
        self.peers = {
            f"quick-peer-{peer.endpoint_id}": (peer, now)
            for peer in peers
        }

    def devices(self):
        now = time.monotonic()
        if (not self.scan or self.scan.done()) and now - self.scan_started >= 3:
            self.scan_started = now
            self.scan = asyncio.create_task(self.refresh_devices())
        devices = []
        for key, (peer, found_at) in self.peers.items():
            if now - found_at > 10:
                continue
            kind = frames.DEVICE_TYPE_NAMES.get(peer.info.device_type, "unknown")
            name = peer.info.name or f"Nearby {kind if kind != 'unknown' else 'device'}"
            devices.append({
                "id": key, "name": name[:128], "kind": kind, "source": "quickShare",
                "anonymous": not peer.info.name, "ip": peer.address, "port": peer.port,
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
        job = {
            "transferId": transfer_id,
            "direction": "outgoing",
            "peerName": peer.info.name or "Nearby device",
            "displayName": paths[0].name[:255],
            "status": "scanning",
            "progressPct": 0,
            "verificationCode": "",
            "detail": "",
        }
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
                job["progressPct"] = min(100, 100 * (sent + details.get("done", 0)) // max(1, total))

        try:
            entries = await asyncio.to_thread(collect)
            total = sum(size_by_name.values())
            await outbound.send(peer.address, peer.port, our_name=self.device_name,
                                entries=entries, on_event=event)
        except (TransferError, OSError, ValueError) as error:
            status = "rejected" if str(error) == "rejected by receiver" else "failed"
            job.update(status=status, detail=str(error))
        else:
            job.update(status="completed", progressPct=100)

    @property
    def device_name(self):
        return socket.gethostname()[:40] + " (LanDrop)"

    async def set_visible(self, visible):
        if not visible and self.decision and not self.decision.done():
            self.decision.set_result(False)
        address = default_address() if visible else None
        if address and address.startswith("127."):
            address = None
        if self.publisher and self.publisher.addresses == [address]:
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
            self.decision = asyncio.get_running_loop().create_future()
            self.offer = {
                "transferId": transfer_id,
                "source": "quickShare",
                "verificationCode": pin,
                "senderName": offer.sender_name[:160],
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
                    self.active = {
                        "transferId": transfer_id,
                        "displayName": files[0].name[:255],
                        "direction": "incoming",
                        "status": "transferring",
                        "progressPct": 0,
                        "totalBytes": offer.total_size,
                    }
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
                    done = completed_bytes + details.get("done", 0)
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
            if accepted:
                self.outcome = {"id": transfer_id, "completed": completed}
            self.offer = self.decision = self.active = self.session = None
            writer.close()
            if destination is not None:
                with contextlib.suppress(OSError):
                    destination.rmdir()

    async def command(self, request):
        action = request["action"]
        if action == "snapshot":
            await self.set_visible(request["visible"])
            return {
                "deviceName": self.device_name,
                "discoverable": self.publisher is not None,
                "incomingOffer": self.offer,
                "receiveFolder": str(self.folder),
                "transfer": self.active,
                "outcome": self.outcome,
                "outgoing": next(reversed(self.jobs.values()), None),
            }
        if action == "devices":
            return {"devices": self.devices()}
        if action == "send":
            return self.start_send(request)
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
