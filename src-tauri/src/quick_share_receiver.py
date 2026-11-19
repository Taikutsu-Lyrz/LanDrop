"""Headless, opt-in Quick Share receiver. JSON control stays on stdio."""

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

from multidrop.backends.quickshare import frames, inbound
from multidrop.backends.quickshare.mdns import MdnsPublisher, default_address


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
                name = socket.gethostname()[:40] + " (LanDrop)"
                info = frames.EndpointInfo(name, frames.DEVICE_LAPTOP)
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
        if request["action"] == "snapshot":
            await self.set_visible(request["visible"])
            return {
                "deviceName": socket.gethostname()[:40] + " (LanDrop)",
                "discoverable": self.publisher is not None,
                "incomingOffer": self.offer,
                "receiveFolder": str(self.folder),
                "transfer": self.active,
                "outcome": self.outcome,
            }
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
        if receiver.session:
            receiver.session.cancel()
            await asyncio.gather(receiver.session, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
