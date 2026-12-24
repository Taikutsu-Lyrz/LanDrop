"""Headless Quick Share for Windows. JSON control stays on stdio."""

import asyncio
import base64
import binascii
import contextlib
import ctypes
import hashlib
import ipaddress
import json
import logging
import secrets
import shutil
import socket
import struct
import sys
import tempfile
import time
import uuid
from pathlib import Path
from xml.sax.saxutils import escape

from multidrop.backends.quickshare import connection, frames, inbound, outbound
from multidrop.backends.quickshare.mdns import MdnsPublisher, browse, default_address
from multidrop.backends.quickshare.pb import offline_wire_formats_pb2 as ow
from multidrop.core import TransferError
from zeroconf import NonUniqueNameException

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
log = logging.getLogger(__name__)
QUICK_SHARE_BLE_UUID = "0000fef3-0000-1000-8000-00805f9b34fb"
QUICK_SHARE_CLASSIC_UUID = uuid.UUID("a82efa21-ae5c-3dde-9bbc-f16da7b16c5a")
QUICK_SHARE_SERVICE_HASH = bytes.fromhex("fc9f5e")


def publish_service_data(service, payload):
    from winrt.windows.devices.bluetooth.advertisement import (
        BluetoothLEAdvertisementDataSection, BluetoothLEAdvertisementPublisher,
    )
    from winrt.windows.storage.streams import DataWriter

    writer = DataWriter()
    writer.write_bytes(service.to_bytes(2, "little") + payload)
    publisher = BluetoothLEAdvertisementPublisher()
    publisher.advertisement.data_sections.append(
        BluetoothLEAdvertisementDataSection(0x16, writer.detach_buffer())
    )
    publisher.start()
    return publisher


def start_bluetooth_wake(endpoint_id):
    # The Fast Initiation salt lets phones distinguish share sessions.
    payload = bytes.fromhex("fc128e0042000000000000000000")
    payload += secrets.token_bytes(1) + hashlib.sha256(endpoint_id.encode("ascii")).digest()[:8]
    return publish_service_data(0xFE2C, payload)


def bluetooth_endpoint(service_data):
    if not service_data or service_data[0] >> 5 != 2:
        return None
    fast = bool(service_data[0] & 2)
    if fast and len(service_data) >= 2:
        data = service_data[2:2 + service_data[1]]
        offset = 1
    elif not fast and len(service_data) >= 8 and service_data[1:4] == QUICK_SHARE_SERVICE_HASH:
        length = int.from_bytes(service_data[4:8], "big")
        data = service_data[8:8 + length]
        offset = 4
        if data[1:4] != QUICK_SHARE_SERVICE_HASH:
            return None
    else:
        return None
    if len(data) <= offset + 4 or data[0] != 0x23:
        return None
    endpoint = data[offset:offset + 4]
    if not endpoint.isalnum():
        return None
    size = data[offset + 4]
    endpoint_info = data[offset + 5:offset + 5 + size]
    if len(endpoint_info) != size:
        return None
    try:
        return endpoint.decode("ascii"), frames.EndpointInfo.parse(endpoint_info)
    except (ValueError, UnicodeError):
        return None


BT_FILE_LIMIT = 64 * 1024
INCOMING_BT_FALLBACK_LIMIT = 512 * 1024
PHONE_WIFI_OFFER_GRACE = 0.5
WIFI_DIRECT_PREFERENCE_TIMEOUT = 2.5
WIFI_UPGRADE_TIMEOUT = 30
ACTIVE_TRANSFER_STATES = ("scanning", "awaiting_accept", "transferring")
BLE_ADVERTISEMENT_SLOT = "00000000-0000-3000-8000-000000000000"
BLE_WRITE = "00000100-0004-1000-8000-001a11000101"
BLE_INDICATE = "00000100-0004-1000-8000-001a11000102"
BLE_CONTROL_PREFIX = b"\0\0\0"
BLE_SOCKET_INTRO = BLE_CONTROL_PREFIX + b"\x08\x01\x12\x07\x0a\x03" + QUICK_SHARE_SERVICE_HASH + b"\x10\x02"


def protobuf_varint(value):
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


class BluetoothStream:
    """Adapt the Nearby GATT socket to the shared Quick Share stream API."""

    def __init__(self, client, tx, rx):
        self.client = client
        self.tx = tx
        self.rx = rx
        self.reader = asyncio.StreamReader()
        self.packets = asyncio.Queue(maxsize=256)
        self.pending = bytearray()
        self.counter = 1
        self.packet_size = 20
        self.writes = asyncio.Lock()
        self.task = None

    def notify(self, _characteristic, packet):
        if self.packets.full():
            self.reader.set_exception(ConnectionError("Quick Share Bluetooth buffer is full"))
        else:
            self.packets.put_nowait(bytes(packet))

    async def open(self):
        await self.client.start_notify(self.rx, self.notify)
        # Let the stock receiver finish setting up indications before Weave begins.
        await asyncio.sleep(0.2)
        requested = max(20, min(244, self.client.mtu_size - 3))
        await self.client.write_gatt_char(self.tx, struct.pack(">BHHH", 0x80, 1, 1, requested), response=True)
        async with asyncio.timeout(7):
            while True:
                frame = await self.packets.get()
                if len(frame) >= 5 and frame[0] & 0x8F == 0x81:
                    negotiated = int.from_bytes(frame[3:5], "big")
                    if frame[1:3] != b"\0\x01" or not 20 <= negotiated <= requested:
                        raise ConnectionError("Unsupported Quick Share Bluetooth socket")
                    self.packet_size = negotiated
                    break
        await self.send_message(BLE_SOCKET_INTRO)
        self.task = asyncio.create_task(self.read_packets())

    async def send_message(self, message):
        payload_size = self.packet_size - 1
        async with self.writes:
            for offset in range(0, len(message), payload_size):
                end = offset + payload_size
                header = (self.counter << 4) | (8 if offset == 0 else 0) | (4 if end >= len(message) else 0)
                await self.send_packet(bytes([header]) + message[offset:end])
                self.counter = (self.counter + 1) % 8

    async def send_packet(self, packet):
        await self.client.write_gatt_char(self.tx, packet, response=True)

    async def read_packets(self):
        message = bytearray()
        try:
            while True:
                packet = await self.packets.get()
                if not packet:
                    continue
                if packet[0] & 0x80:
                    if packet[0] & 0x8F == 0x82:
                        break
                    continue
                if packet[0] & 8:
                    message.clear()
                message.extend(packet[1:])
                if len(message) > frames.MAX_FRAME + 7:
                    raise ConnectionError("Quick Share Bluetooth frame is too large")
                if not packet[0] & 4:
                    continue
                if message.startswith(QUICK_SHARE_SERVICE_HASH):
                    data = bytes(message[3:])
                    ack = b"\x0a\x03" + QUICK_SHARE_SERVICE_HASH + b"\x10" + protobuf_varint(len(data))
                    await self.send_message(BLE_CONTROL_PREFIX + b"\x08\x03\x22" + protobuf_varint(len(ack)) + ack)
                    self.reader.feed_data(data)
                elif message.startswith(BLE_CONTROL_PREFIX + b"\x08\x02"):
                    break
                message.clear()
        except Exception as error:
            self.reader.set_exception(error)
        finally:
            self.reader.feed_eof()

    def write(self, data):
        self.pending.extend(data)

    async def drain(self):
        if self.pending:
            message = QUICK_SHARE_SERVICE_HASH + self.pending
            self.pending.clear()
            await self.send_message(message)

    def get_extra_info(self, _name, default=None):
        return default

    def close(self):
        if self.task:
            self.task.cancel()

    async def wait_closed(self):
        if self.task:
            await asyncio.gather(self.task, return_exceptions=True)


def winrt_buffer(data):
    from winrt.windows.storage.streams import DataWriter

    writer = DataWriter()
    writer.write_bytes(data)
    return writer.detach_buffer()


def bluetooth_service_bits():
    # Nearby's Bloom filter uses the low 64 bits of MurmurHash3-128 for "NearbySharing".
    bits = 0
    for index in range(1, 6):
        combined = (0x52D5FE64 + index * 0x798579C2) & 0xFFFFFFFF
        position = (combined ^ 0xFFFFFFFF if combined & 0x80000000 else combined) % 80
        bits |= 1 << position
    return bits


BLUETOOTH_SERVICE_BITS = bluetooth_service_bits()


def bluetooth_advertisement_header(advert):
    bits = BLUETOOTH_SERVICE_BITS
    for _ in range(5):
        bits |= 1 << secrets.randbelow(80)
    return b"\x41" + bits.to_bytes(10, "little") + hashlib.sha256(advert).digest()[:4]


def bluetooth_header(data):
    # Legacy broadcasts can carry only a Bloom filter and a reference to the GATT slots.
    if not data:
        return None
    if len(data) in (20, 23, 24):
        try:
            # Nearby also puts a URL-safe Base64 header on the air, often without padding.
            data = base64.b64decode(data + b"=" * (-len(data) % 4), altchars=b"-_", validate=True)
        except binascii.Error:
            return None
    if len(data) not in (15, 17) or data[0] >> 5 != 2 or not data[0] & 0x0F:
        return None
    bloom = int.from_bytes(data[1:11], "little")
    if bloom & BLUETOOTH_SERVICE_BITS != BLUETOOTH_SERVICE_BITS:
        return None
    return bytes(data[11:15])


def classic_bluetooth_endpoint(name):
    # Nearby Classic advertises its endpoint ID and EndpointInfo in the radio name.
    if not name or not name.isascii() or not 22 <= len(name) <= 248:
        return None
    try:
        encoded = name.encode("ascii")
        data = base64.b64decode(encoded + b"=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        if (len(data) < 16 or data[0] != 0x23 or data[5:8] != QUICK_SHARE_SERVICE_HASH
                or not data[1:5].isalnum() or 16 + data[15] > len(data)):
            return None
        return data[1:5].decode("ascii"), frames.EndpointInfo.parse(data[16:16 + data[15]])
    except (binascii.Error, ValueError, UnicodeError):
        return None


async def resolve_bluetooth_header(device):
    from bleak import BleakClient

    # Some Galaxy phones expose the Classic Quick Share service while Windows
    # still cannot read their GATT slots. Verify the dedicated service before listing them.
    try:
        async with asyncio.timeout(3):
            from winrt.windows.devices.bluetooth import BluetoothDevice, BluetoothMajorClass

            classic = await BluetoothDevice.from_bluetooth_address_async(int(device.address.replace(":", ""), 16))
            if classic is not None:
                try:
                    if await classic_quick_share_service(classic) is not None:
                        endpoint = classic_bluetooth_endpoint(classic.name)
                        if endpoint:
                            return endpoint
                        major = classic.class_of_device.major_class
                        kind = (frames.DEVICE_PHONE if major == BluetoothMajorClass.PHONE else
                                frames.DEVICE_LAPTOP if major == BluetoothMajorClass.COMPUTER else frames.DEVICE_UNKNOWN)
                        alias = "bt-" + device.address.replace(":", "").lower()
                        return alias, frames.EndpointInfo(readable(classic.name), kind)
                finally:
                    classic.close()
    except (TimeoutError, ImportError, OSError, ValueError) as error:
        log.debug("Quick Share Bluetooth Classic discovery unavailable: %s", error)

    async with asyncio.timeout(5):
        async with BleakClient(device, services=[QUICK_SHARE_BLE_UUID], timeout=5,
                               winrt={"use_cached_services": False}) as client:
            for service in client.services:
                if service.uuid != QUICK_SHARE_BLE_UUID:
                    continue
                for slot in service.characteristics:
                    if not slot.uuid.endswith(BLE_ADVERTISEMENT_SLOT[8:]) or "read" not in slot.properties:
                        continue
                    try:
                        peer = bluetooth_endpoint(await client.read_gatt_char(slot))
                    except Exception as error:
                        log.debug("Quick Share BLE slot unavailable: %s", error)
                        continue
                    if peer:
                        return peer
    return None


class IncomingBluetoothStream(BluetoothStream):
    def __init__(self, characteristic, client, packet_size, endpoint):
        super().__init__(client, None, characteristic)
        self.packet_size = packet_size
        self.peer_id = client.session.device_id.id
        self.endpoint = endpoint

    async def open(self):
        await self.send_packet(struct.pack(">BHH", 0x81, 1, self.packet_size))
        await self.send_message(BLE_SOCKET_INTRO)
        self.task = asyncio.create_task(self.read_packets())

    async def send_packet(self, packet):
        result = await self.rx.notify_value_for_subscribed_client_async(winrt_buffer(packet), self.client)
        if result.status != 0:
            raise ConnectionError(f"The Quick Share Bluetooth receiver disconnected ({result.status})")

    def get_extra_info(self, name, default=None):
        return (self.peer_id,) if name == "peername" else default


class BluetoothReceiver:
    def __init__(self, receiver):
        self.receiver = receiver
        self.provider = None
        self.stream = None
        self.session = None
        self.advertisement_lost_at = None
        self.loop = asyncio.get_running_loop()

    async def start(self):
        from winrt.windows.devices.bluetooth import BluetoothAdapter
        from winrt.windows.devices.bluetooth.genericattributeprofile import (
            GattCharacteristicProperties as Properties, GattLocalCharacteristicParameters,
            GattServiceProvider, GattServiceProviderAdvertisingParameters,
            GattServiceProviderAdvertisementStatus as Status,
        )

        adapter = await BluetoothAdapter.get_default_async()
        if adapter is None or not adapter.is_peripheral_role_supported:
            raise OSError("Windows Bluetooth peripheral mode is unavailable")
        created = await GattServiceProvider.create_async(uuid.UUID(QUICK_SHARE_BLE_UUID))
        self.provider = created.service_provider
        if created.error or self.provider is None:
            raise OSError(f"Windows could not create the Quick Share Bluetooth service ({created.error})")

        async def characteristic(id, properties, value=None):
            parameters = GattLocalCharacteristicParameters()
            parameters.characteristic_properties = properties
            if value is not None:
                parameters.static_value = winrt_buffer(value)
            result = await self.provider.service.create_characteristic_async(uuid.UUID(id), parameters)
            if result.error:
                raise OSError(f"Windows could not create a Quick Share Bluetooth characteristic ({result.error})")
            return result.characteristic

        name = self.receiver.device_name.encode()[:100].decode(errors="ignore")
        info = frames.EndpointInfo(name, frames.DEVICE_LAPTOP).serialize()
        info = bytes([info[0] | 0x20]) + info[1:]
        data = b"\x23" + QUICK_SHARE_SERVICE_HASH + self.receiver.endpoint.encode() + bytes([len(info)]) + info + bytes(8)
        advert = b"\x48" + QUICK_SHARE_SERVICE_HASH + len(data).to_bytes(4, "big") + data + secrets.token_bytes(2) + b"\0"
        await characteristic(BLE_ADVERTISEMENT_SLOT, Properties.READ, advert)
        self.tx = await characteristic(BLE_WRITE, Properties.WRITE)
        self.rx = await characteristic(BLE_INDICATE, Properties.NOTIFY | Properties.INDICATE)
        self.write_token = self.tx.add_write_requested(self.on_write)
        self.client_token = self.rx.add_subscribed_clients_changed(self.on_clients_changed)

        params = GattServiceProviderAdvertisingParameters()
        params.is_connectable = True
        params.is_discoverable = True
        # Keep discovery and the socket on the same connectable GATT advertiser.
        # Windows' separate raw advertisement publisher can use another BLE address.
        params.service_data = winrt_buffer(bluetooth_advertisement_header(advert))
        self.provider.start_advertising(params)
        try:
            async with asyncio.timeout(4):
                # Some Windows adapters briefly report Aborted with no error
                # while scheduling the advertisement, then report Started.
                while not self.advertising():
                    await asyncio.sleep(.1)
        except TimeoutError as error:
            raise OSError(f"Windows could not publish the Quick Share Bluetooth advertisement ({self.provider.advertisement_status})") from error
        log.debug("Quick Share Bluetooth receive advertisement started")

    def advertising(self):
        from winrt.windows.devices.bluetooth.genericattributeprofile import (
            GattServiceProviderAdvertisementStatus as Status,
        )
        return self.provider is not None and self.provider.advertisement_status in (
            Status.STARTED, Status.STARTED_WITHOUT_ALL_ADVERTISEMENT_DATA,
        )

    def needs_advertisement_restart(self):
        if self.advertising() or self.session is not None:
            self.advertisement_lost_at = None
            return False
        now = time.monotonic()
        if self.advertisement_lost_at is None:
            self.advertisement_lost_at = now
        return now - self.advertisement_lost_at >= 4

    def on_write(self, _sender, args):
        deferral = args.get_deferral()
        self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self.handle_write(args, deferral)))

    def on_clients_changed(self, _sender, _args):
        self.loop.call_soon_threadsafe(self.check_client)

    def check_client(self):
        if self.stream and all(client.session.device_id.id != self.stream.peer_id for client in self.rx.subscribed_clients):
            self.stream.reader.feed_eof()

    async def handle_write(self, args, deferral):
        from winrt.windows.storage.streams import DataReader

        try:
            request = await args.get_request_async()
            if request is None:
                return
            buffer = DataReader.from_buffer(request.value)
            packet = bytes(buffer.read_byte() for _ in range(buffer.unconsumed_buffer_length))
            peer_id = args.session.device_id.id
            if self.stream and peer_id == self.stream.peer_id:
                self.stream.notify(None, packet)
            elif (self.receiver.bluetooth_receiver is self and not self.receiver.session and not self.session
                  and len(packet) >= 7 and packet[0] & 0x8F == 0x80):
                minimum, maximum, requested_size = struct.unpack(">HHH", packet[1:7])
                client = None
                for _ in range(6):
                    client = next((item for item in self.rx.subscribed_clients
                                   if item.session.device_id.id == peer_id), None)
                    if client is not None:
                        break
                    await asyncio.sleep(.04)
                if client and minimum <= 1 <= maximum and min(requested_size, client.max_notification_size) >= 20:
                    if self.session is None:
                        self.stream = IncomingBluetoothStream(
                            self.rx, client, min(requested_size, client.max_notification_size), self.receiver.endpoint,
                        )
                        self.session = asyncio.create_task(self.serve(self.stream))
            request.respond()
        except Exception as error:
            log.debug("Quick Share GATT write: %s", error)
        finally:
            deferral.complete()

    async def serve(self, stream):
        try:
            async with asyncio.timeout(8):
                await stream.open()
            log.debug("Quick Share Bluetooth receive connection opened")
            await self.receiver.receive(stream.reader, stream)
        except (TimeoutError, OSError) as error:
            log.debug("Quick Share Bluetooth receive connection: %s", error)
        finally:
            stream.close()
            await stream.wait_closed()
            self.stream = self.session = None
            if self.receiver.bluetooth_receiver is not self:
                self.stop()

    def stop(self):
        if self.provider is not None:
            self.provider.stop_advertising()
        if hasattr(self, "write_token"):
            self.tx.remove_write_requested(self.write_token)
            self.rx.remove_subscribed_clients_changed(self.client_token)
            del self.write_token


BWU = ow.BandwidthUpgradeNegotiationFrame
MEDIUM = BWU.UpgradePathInfo
DEFAULT_ACCEPT_RESPONSE = frames.connection_response()
WINDOWS_ACCEPT_RESPONSE = ow.OfflineFrame.FromString(DEFAULT_ACCEPT_RESPONSE)
WINDOWS_ACCEPT_RESPONSE.v1.connection_response.os_info.type = ow.OsInfo.WINDOWS
WINDOWS_ACCEPT_RESPONSE = WINDOWS_ACCEPT_RESPONSE.SerializeToString()


def upgrade_frame(event, **fields):
    return ow.OfflineFrame(version=ow.OfflineFrame.V1, v1=ow.V1Frame(
        type=ow.V1Frame.BANDWIDTH_UPGRADE_NEGOTIATION,
        bandwidth_upgrade_negotiation=BWU(event_type=event, **fields),
    )).SerializeToString()


async def read_upgrade_frame(reader):
    size = int.from_bytes(await reader.readexactly(4), "big")
    if not 0 < size <= 4096:
        raise ConnectionError("Invalid Quick Share Wi-Fi introduction")
    frame = ow.OfflineFrame.FromString(await reader.readexactly(size)).v1
    if frame.type != ow.V1Frame.BANDWIDTH_UPGRADE_NEGOTIATION:
        raise ConnectionError("Expected a Quick Share Wi-Fi introduction")
    return frame.bandwidth_upgrade_negotiation


async def write_upgrade_frame(writer, event, **fields):
    frame = upgrade_frame(event, **fields)
    writer.write(len(frame).to_bytes(4, "big") + frame)
    await writer.drain()


def on_link_address(peer_address):
    """Return the local IPv4 address for a peer on a directly attached subnet."""
    if len(peer_address) != 4:
        return None
    peer = ipaddress.IPv4Address(peer_address)
    if not peer.is_private or peer.is_loopback or peer.is_unspecified:
        return None
    try:
        route = (ctypes.c_uint32 * 14)()  # MIB_IPFORWARDROW
        get_best_route = ctypes.WinDLL("iphlpapi.dll").GetBestRoute
        get_best_route.argtypes = (ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(type(route)))
        get_best_route.restype = ctypes.c_uint32
        if get_best_route(int.from_bytes(peer_address, "little"), 0, ctypes.byref(route)) or route[5] != 3:
            return None  # MIB_IPROUTE_TYPE_DIRECT
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((str(peer), 9))  # Select the route without sending a packet.
            address = probe.getsockname()[0]
        return address if address != str(peer) else None
    except OSError:
        return None


class DirectGroup:
    async def start(self):
        from winrt.windows.devices.wifidirect import (
            WiFiDirectAdvertisementPublisher, WiFiDirectAdvertisementPublisherStatus as Status,
        )
        # Load the WinRT type used by the legacy passphrase property.
        import winrt.windows.security.credentials  # noqa: F401

        before = set(socket.gethostbyname_ex(socket.gethostname())[2])
        self.publisher = WiFiDirectAdvertisementPublisher()
        advertisement = self.publisher.advertisement
        advertisement.is_autonomous_group_owner_enabled = True
        self.settings = advertisement.legacy_settings
        self.settings.is_enabled = True
        try:
            self.publisher.start()
            async with asyncio.timeout(8):
                while True:
                    if self.publisher.status == Status.ABORTED:
                        raise ConnectionError("Windows could not start a Wi-Fi Direct group")
                    addresses = set(socket.gethostbyname_ex(socket.gethostname())[2]) - before
                    if self.publisher.status == Status.STARTED and len(addresses) == 1:
                        self.address = addresses.pop()
                        return
                    await asyncio.sleep(.2)
        except BaseException:
            self.stop()
            raise

    def stop(self):
        self.publisher.stop()


class WlanInterface(ctypes.Structure):
    _fields_ = [("guid", ctypes.c_byte * 16), ("description", ctypes.c_wchar * 256), ("state", ctypes.c_uint32)]


class WlanConnectParameters(ctypes.Structure):
    _fields_ = [("mode", ctypes.c_uint32), ("profile", ctypes.c_wchar_p), ("ssid", ctypes.c_void_p),
                ("bssids", ctypes.c_void_p), ("bss_type", ctypes.c_uint32), ("flags", ctypes.c_uint32)]


class WlanConnectionHeader(ctypes.Structure):
    _fields_ = [("state", ctypes.c_uint32), ("mode", ctypes.c_uint32), ("profile", ctypes.c_wchar * 256)]


class WlanNotification(ctypes.Structure):
    _fields_ = [("source", ctypes.c_uint32), ("code", ctypes.c_uint32), ("guid", ctypes.c_byte * 16),
                ("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


class WlanConnectionNotification(ctypes.Structure):
    _fields_ = [("mode", ctypes.c_uint32), ("profile", ctypes.c_wchar * 256),
                ("ssid_length", ctypes.c_uint32), ("ssid", ctypes.c_byte * 32),
                ("bss_type", ctypes.c_uint32), ("security_enabled", ctypes.c_int32), ("reason", ctypes.c_uint32)]


class TemporaryWifi:
    """Use a session-only WLAN profile. Restore the previous connection on exit."""

    CONNECTABLE_STATES = (1, 4)  # wlan_interface_state_connected, wlan_interface_state_disconnected
    AUTOCONFIG = 8  # WLAN_NOTIFICATION_SOURCE_ACM
    CONNECTION_COMPLETE = 10  # wlan_notification_acm_connection_complete

    def __init__(self, credentials):
        ssid, password = credentials.ssid.encode(), credentials.password
        if not (1 <= len(ssid) <= 32 and 8 <= len(password) <= 63 and password.isascii() and password.isprintable()):
            raise ValueError("Invalid Quick Share Wi-Fi credentials")
        self.name = "LanDrop-" + secrets.token_hex(6)
        self.xml = (
            '<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">'
            f'<name>{self.name}</name><SSIDConfig><SSID><hex>{ssid.hex()}</hex></SSID></SSIDConfig>'
            '<connectionType>ESS</connectionType><connectionMode>manual</connectionMode><MSM><security>'
            '<authEncryption><authentication>WPA2PSK</authentication><encryption>AES</encryption>'
            '<useOneX>false</useOneX></authEncryption><sharedKey><keyType>passPhrase</keyType>'
            f'<protected>false</protected><keyMaterial>{escape(password)}</keyMaterial></sharedKey>'
            '</security></MSM></WLANProfile>'
        )
        self.api = ctypes.WinDLL("wlanapi.dll")
        self.handle = ctypes.c_void_p()
        self.interface = None
        self.attempted = False
        self.notification_callback = None
        version = ctypes.c_uint32()
        self.check(self.api.WlanOpenHandle(2, None, ctypes.byref(version), ctypes.byref(self.handle)))

    @staticmethod
    def check(status):
        if status:
            raise ctypes.WinError(status)

    def interfaces(self):
        data = ctypes.c_void_p()
        self.check(self.api.WlanEnumInterfaces(self.handle, None, ctypes.byref(data)))
        try:
            count = ctypes.c_uint32.from_address(data.value).value
            array = (WlanInterface * count).from_address(data.value + 8)
            return [WlanInterface.from_buffer_copy(interface) for interface in array]
        finally:
            self.api.WlanFreeMemory(data)

    def current_profile(self):
        data, size = ctypes.c_void_p(), ctypes.c_uint32()
        result = self.api.WlanQueryInterface(self.handle, ctypes.byref(self.interface.guid), 7, None,
                                            ctypes.byref(size), ctypes.byref(data), None)
        if result == 5023:  # ERROR_INVALID_STATE: no network associated
            return None
        self.check(result)
        try:
            return WlanConnectionHeader.from_address(data.value).profile
        finally:
            self.api.WlanFreeMemory(data)

    def connect(self, profile, mode):
        # DOT11_BSS_TYPE infrastructure = 1. Mode 1 consumes profile XML.
        params = WlanConnectParameters(mode, profile, None, None, 1, 0)
        self.check(self.api.WlanConnect(self.handle, ctypes.byref(self.interface.guid), ctypes.byref(params), None))

    @contextlib.contextmanager
    def association_failures(self):
        loop = asyncio.get_running_loop()
        failure = asyncio.Event()
        adapter_id = bytes(self.interface.guid)
        profile = self.name

        @ctypes.WINFUNCTYPE(None, ctypes.POINTER(WlanNotification), ctypes.c_void_p)
        def notify(pointer, _context):
            notice = pointer.contents
            if (notice.source != self.AUTOCONFIG or notice.code != self.CONNECTION_COMPLETE
                    or bytes(notice.guid) != adapter_id or not notice.data
                    or notice.size < ctypes.sizeof(WlanConnectionNotification)):
                return
            details = WlanConnectionNotification.from_address(notice.data)
            if details.profile == profile and details.reason:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(failure.set)

        registered = self.api.WlanRegisterNotification(
            self.handle, self.AUTOCONFIG, False, notify, None, None, None,
        ) == 0
        if registered:
            self.notification_callback = notify
        try:
            yield failure
        finally:
            if registered and self.api.WlanRegisterNotification(self.handle, 0, False, None, None, None, None) == 0:
                self.notification_callback = None

    async def start(self):
        try:
            async with asyncio.timeout(3):
                while True:
                    interfaces = [interface for interface in self.interfaces()
                                  if interface.state in self.CONNECTABLE_STATES]
                    if interfaces:
                        break
                    await asyncio.sleep(.15)
        except TimeoutError as error:
            raise OSError("No Windows Wi-Fi adapter is available for the Quick Share link") from error
        self.interface = min(interfaces, key=lambda interface: interface.state != 4)
        self.previous = self.current_profile()
        started = time.monotonic()
        retried = False
        adapter_id = bytes(self.interface.guid)
        with self.association_failures() as failure:
            self.connect(self.xml, 1)
            self.attempted = True
            async with asyncio.timeout(20):
                while self.current_profile() != self.name:
                    failed = failure.is_set()
                    if failed and retried:
                        raise ConnectionError("Windows couldn’t join the phone’s temporary Wi-Fi network.")
                    idle = False
                    if not retried and not failed and time.monotonic() - started >= 5:
                        adapter = next((item for item in self.interfaces() if bytes(item.guid) == adapter_id), None)
                        idle = adapter is not None and adapter.state in self.CONNECTABLE_STATES
                    if not retried and (failed or idle):
                        # Probe the SSID explicitly on retry if the first attempt could not see it.
                        hidden_profile = self.xml.replace("</SSIDConfig>", "<nonBroadcast>true</nonBroadcast></SSIDConfig>")
                        failure.clear()
                        self.connect(hidden_profile, 1)
                        retried = True
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(failure.wait(), .15)

    async def open_connection(self, address, port):
        if self.current_profile() != self.name:
            raise ConnectionError("Windows left the temporary Quick Share Wi-Fi network")
        ip_helper = ctypes.WinDLL("iphlpapi.dll")
        luid, index = ctypes.c_uint64(), ctypes.c_uint32()
        self.check(ip_helper.ConvertInterfaceGuidToLuid(ctypes.byref(self.interface.guid), ctypes.byref(luid)))
        self.check(ip_helper.ConvertInterfaceLuidToIndex(ctypes.byref(luid), ctypes.byref(index)))
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # IP_UNICAST_IF selects the temporary WPA2 link explicitly.
            sock.setsockopt(socket.IPPROTO_IP, 31, struct.pack("!I", index.value))
            sock.setblocking(False)
            await asyncio.get_running_loop().sock_connect(sock, (address, port))
            return await asyncio.open_connection(sock=sock)
        except BaseException:
            sock.close()
            raise

    def stop(self):
        try:
            if self.attempted and self.current_profile() in (self.name, None):
                if self.previous:
                    self.connect(self.previous, 0)
                else:
                    self.api.WlanDisconnect(self.handle, ctypes.byref(self.interface.guid), None)
        finally:
            self.api.WlanCloseHandle(self.handle, None)


def peer_canceled(reason):
    return reason.rsplit(": ", 1)[-1] in (
        "cancelled by sender", "cancelled by receiver", "cancelled by the other device",
        "transfer cancelled by the other device",
    )


def mark_canceled(job, detail="Transfer canceled."):
    job.update(status="canceled", detail=detail, currentFile=None, verificationCode=None)


class TransferConnection(connection.QSConnection):
    def __init__(self, reader, writer):
        super().__init__(reader, writer)
        self.cancel_requested = False
        self.payload_offsets = {}

    async def _handle_payload(self, payload):
        if (payload.packet_type == ow.PayloadTransferFrame.DATA
                and payload.payload_header.type == ow.PayloadTransferFrame.PayloadHeader.FILE):
            self.track_payload(payload.payload_header.id, payload.payload_chunk.offset,
                               payload.payload_chunk.body, payload.payload_chunk.flags & 1)
        return await super()._handle_payload(payload)

    def track_payload(self, payload_id, offset, body, last):
        if last:
            self.payload_offsets.pop(payload_id, None)
        else:
            self.payload_offsets[payload_id] = offset + len(body)

    async def notify_canceled(self):
        # Send a sharing cancellation before stopping the underlying Nearby payload.
        with contextlib.suppress(Exception):
            async with asyncio.timeout(1.25):
                await self.send_sharing(frames.cancel())
                packet = ow.PayloadTransferFrame
                for payload_id, offset in list(self.payload_offsets.items()):
                    control = packet(
                        packet_type=packet.CONTROL,
                        payload_header=packet.PayloadHeader(id=payload_id),
                        control_message=packet.ControlMessage(event=packet.ControlMessage.PAYLOAD_CANCELED,
                                                              offset=offset),
                    )
                    frame = ow.OfflineFrame(version=ow.OfflineFrame.V1, v1=ow.V1Frame(
                        type=ow.V1Frame.PAYLOAD_TRANSFER, payload_transfer=control))
                    await self.write_raw(frame.SerializeToString())

    async def close(self, send_disconnect=True):
        try:
            if not self._closed and self.cancel_requested and self.channel is not None:
                await self.notify_canceled()
        finally:
            # A blocked transport has already had its chance to report cancellation.
            await super().close(send_disconnect and not self.cancel_requested)


class OutgoingConnection(TransferConnection):
    async def send(self, device_name, entries, event, target):
        try:
            await outbound._run(self, device_name, entries, None, event, target)
        except asyncio.CancelledError:
            self.cancel_requested = True
            raise
        finally:
            await self.close()

    def __init__(self, reader, writer, file_count):
        super().__init__(reader, writer)
        self.file_count = file_count
        self.sent_payloads = set()
        self.payload_receipts = set()
        self.receipt_deadline = None

    async def send_file_chunk(self, payload_id, total, offset, body, last):
        self.track_payload(payload_id, offset, body, last)
        if last:
            self.sent_payloads.add(payload_id)
        await super().send_file_chunk(payload_id, total, offset, body, last)
        if last and len(self.sent_payloads) == self.file_count:
            self.receipt_deadline = time.monotonic() + 5

    async def _handle_payload(self, payload):
        if (self.file_count and payload.packet_type == ow.PayloadTransferFrame.CONTROL
                and payload.control_message.event == ow.PayloadTransferFrame.ControlMessage.PAYLOAD_RECEIVED_ACK):
            payload_id = payload.payload_header.id
            if payload_id in self.sent_payloads and payload_id not in self.payload_receipts:
                self.payload_receipts.add(payload_id)
                if self.receipt_deadline is not None:
                    await self._put(connection.Event("receipt"))
            return True
        return await super()._handle_payload(payload)

    async def next_event(self, timeout=None):
        if self.receipt_deadline is not None:
            remaining = self.receipt_deadline - time.monotonic()
            event = self.pending_event()
            if event is not None and (remaining > 0 or event.kind in ("error", "closed")):
                return event
            if self.sent_payloads <= self.payload_receipts:
                return connection.Event("closed", reason="peer acknowledged every file")
            if remaining <= 0:
                # MultiDrop already treats silence after the last write as a
                # best-effort completion for receivers without a receipt.
                raise connection.ProtocolError("Quick Share receipt window closed")
            timeout = remaining if timeout is None else min(timeout, remaining)
        return await super().next_event(timeout)


async def send_over_lan(peer, device_name, entries, event):
    try:
        async with asyncio.timeout(outbound.CONNECT_TIMEOUT):
            reader, writer = await asyncio.open_connection(peer.address, peer.port)
    except OSError as error:
        raise TransferError(f"cannot connect to {peer.address}:{peer.port}: {error}") from error
    conn = OutgoingConnection(reader, writer, len(entries))
    await conn.send(device_name, entries, event, peer.address)


class BluetoothConnection(OutgoingConnection):
    def __init__(self, stream, total=None, file_count=0, on_event=None):
        super().__init__(stream.reader, stream, file_count)
        self.first_frame = total is not None
        self.endpoint = getattr(stream, "endpoint", None)
        self.total = total
        self.on_event = on_event
        self.bluetooth = stream
        self.group = None
        self.upgraded = False
        self.wifi_transport = None
        self.peer_lan_address = b""
        self.wifi_link_encryption_only = False
        self.upgrade_offers = asyncio.Queue(maxsize=8)
        self.last_prior_write = asyncio.Event()
        self.safe_to_close = asyncio.Event()
        self.resume_reader = asyncio.Event()
        self.switching = False
        self.incoming_total = 0
        self.incoming_upgrade = None
        self.incoming_wifi_ready = None
        self.incoming_upgrade_error = None

    async def read_offline_plain(self, expected_type):
        frame = await super().read_offline_plain(expected_type)
        if expected_type == ow.V1Frame.CONNECTION_REQUEST:
            self.remote_endpoint = frame.connection_request.endpoint_id
            self.remote_mediums = tuple(frame.connection_request.mediums)
            self.peer_lan_address = frame.connection_request.medium_metadata.ip_address
            log.debug("Quick Share peer supports media %s", self.remote_mediums)
        return frame

    async def write_raw(self, data):
        if self.first_frame:
            self.first_frame = False
            frame = ow.OfflineFrame.FromString(data)
            request = frame.v1.connection_request
            self.endpoint = request.endpoint_id
            request.mediums[:] = [getattr(self.bluetooth, "medium", MEDIUM.BLE)]
            if self.total > BT_FILE_LIMIT:
                request.mediums[:0] = [MEDIUM.WIFI_DIRECT, MEDIUM.WIFI_HOTSPOT, MEDIUM.WIFI_LAN]
                request.medium_metadata.medium_role.support_wifi_direct_group_owner = bool(self.remote_endpoint)
                request.medium_metadata.medium_role.support_wifi_hotspot_host = bool(self.remote_endpoint)
                request.medium_metadata.medium_role.support_wifi_direct_group_client = True
                request.medium_metadata.medium_role.support_wifi_hotspot_client = True
                request.medium_metadata.ap_frequency = -1
                # Field 13 in current Nearby MediumMetadata is packed Wi-Fi Direct auth modes.
                # The helper's pinned schema predates it. Advertise passphrase mode (value 1).
                request.medium_metadata.MergeFromString(b"\x6a\x01\x01")
                address = default_address()
                if address and address != "0.0.0.0":
                    request.medium_metadata.ip_address = socket.inet_aton(address)
            data = frame.SerializeToString()
        elif self.channel is None and data == DEFAULT_ACCEPT_RESPONSE:
            data = WINDOWS_ACCEPT_RESPONSE
        await super().write_raw(data)

    def _write_locked(self, data):
        if self.wifi_link_encryption_only:
            self.writer.write(len(data).to_bytes(4, "big") + data)
        else:
            super()._write_locked(data)

    async def _reader_loop(self):
        try:
            while True:
                raw = await self.read_raw(timeout=None)
                plain = raw if self.wifi_link_encryption_only else self.channel.decrypt(raw)
                frame = ow.OfflineFrame.FromString(plain).v1
                if frame.type == ow.V1Frame.BANDWIDTH_UPGRADE_NEGOTIATION:
                    upgrade = frame.bandwidth_upgrade_negotiation
                    log.debug("Quick Share Wi-Fi negotiation event=%s medium=%s", upgrade.event_type,
                              upgrade.upgrade_path_info.medium)
                    if upgrade.event_type == BWU.LAST_WRITE_TO_PRIOR_CHANNEL:
                        self.last_prior_write.set()
                    elif upgrade.event_type == BWU.SAFE_TO_CLOSE_PRIOR_CHANNEL and self.switching:
                        self.safe_to_close.set()
                        await self.resume_reader.wait()
                    elif not self.upgrade_offers.full():
                        self.upgrade_offers.put_nowait(upgrade)
                elif frame.type == ow.V1Frame.KEEP_ALIVE:
                    if not frame.keep_alive.ack and not self.switching:
                        await self.write_raw(frames.keep_alive(ack=True))
                elif frame.type == ow.V1Frame.DISCONNECTION:
                    await self._put(connection.Event("closed", reason="peer disconnected"))
                    return
                elif frame.type == ow.V1Frame.PAYLOAD_TRANSFER:
                    if not await self._handle_payload(frame.payload_transfer):
                        return
        except connection.ProtocolError as error:
            kind = "closed" if str(error) == "connection closed by peer" else "error"
            await self._put(connection.Event(kind, reason=str(error)))
        except Exception as error:
            await self._put(connection.Event("error", reason=str(error)))

    async def _keepalive_loop(self):
        with contextlib.suppress(ConnectionError, OSError):
            while True:
                await asyncio.sleep(connection.KEEPALIVE_INTERVAL)
                if not self.switching:
                    await self.write_raw(frames.keep_alive(ack=False))

    async def expect_sharing(self, frame_type, *args, **kwargs):
        answer = await super().expect_sharing(frame_type, *args, **kwargs)
        if (self.total is not None and self.total > BT_FILE_LIMIT and frame_type == outbound.wf.V1Frame.RESPONSE
                and answer.connection_response.status == outbound.RespStatus.ACCEPT):
            if self.on_event is not None:
                self.on_event("connecting_wifi", {})
            try:
                async with asyncio.timeout(WIFI_UPGRADE_TIMEOUT):
                    await self.upgrade()
            except (TimeoutError, OSError, ValueError, ImportError) as error:
                log.debug("Quick Share Wi-Fi upgrade unavailable: %s", error)
                if isinstance(error, ConnectionError) and str(error):
                    raise TransferError(str(error)) from error
            if not self.upgraded:
                raise TransferError("Couldn’t connect to the phone’s direct Wi-Fi network.")
            if self.on_event is not None:
                self.on_event("wifi_connected", {"transport": self.wifi_transport})
        return answer

    async def send_sharing(self, frame):
        await super().send_sharing(frame)
        if (self.incoming_total > BT_FILE_LIMIT and self.incoming_upgrade is None
                and frame == frames.response(outbound.RespStatus.ACCEPT)):
            # A phone may wait for consent before offering a direct network.
            self.incoming_upgrade = asyncio.create_task(self.prepare_receive())

    async def next_event(self, timeout=None):
        if self.incoming_upgrade_error is not None:
            raise TransferError(self.incoming_upgrade_error)
        # Android can start the file over Bluetooth while it negotiates Wi-Fi.
        # Keep draining those chunks so the reader can reach the handoff frames
        # on the same socket.
        event = await super().next_event(timeout)
        if self.incoming_upgrade_error is not None:
            raise TransferError(self.incoming_upgrade_error)
        return event

    async def prepare_receive(self):
        supported = [medium for medium in (MEDIUM.WIFI_DIRECT, MEDIUM.WIFI_HOTSPOT) if medium in self.remote_mediums]
        error_message = "Couldn’t establish direct Wi-Fi for this incoming Quick Share transfer."
        try:
            async with asyncio.timeout(WIFI_UPGRADE_TIMEOUT):
                await self.upgrade(tuple(supported), try_both_host_media=True)
        except (TimeoutError, OSError, ValueError, ImportError, TransferError) as error:
            log.debug("Quick Share receive Wi-Fi upgrade unavailable: %s", error)
            if isinstance(error, ConnectionError) and str(error):
                error_message = str(error)
        if self.upgraded:
            if self.incoming_wifi_ready is not None:
                self.incoming_wifi_ready(self.wifi_transport)
        elif self.switching or self.incoming_total > INCOMING_BT_FALLBACK_LIMIT:
            self.incoming_upgrade_error = error_message
            # A full queue already guarantees the receiver will wake to read
            # the error above. Waiting for queue space here can deadlock close().
            with contextlib.suppress(asyncio.QueueFull):
                self._events.put_nowait(connection.Event("error", reason=error_message))
        elif self.incoming_wifi_ready is not None:
            self.incoming_wifi_ready("bluetooth")

    async def request_phone_group(self, medium, timeout):
        role = ow.MediumRole(support_wifi_direct_group_client=medium == MEDIUM.WIFI_DIRECT,
                             support_wifi_hotspot_client=medium == MEDIUM.WIFI_HOTSPOT)
        metadata = ow.MediumMetadata(medium_role=role, supports_5_ghz=True)
        path = MEDIUM(medium=medium, upgrade_path_request=MEDIUM.UpgradePathRequest(
            mediums=[medium], medium_meta_data=metadata,
        ))
        log.debug("Quick Share asking the phone to host %s", MEDIUM.Medium.Name(medium))
        await self.write_raw(upgrade_frame(BWU.UPGRADE_PATH_REQUEST, upgrade_path_info=path))
        return await self.wait_for_upgrade_offer(timeout, preferred=medium, failure_medium=medium)

    async def wait_for_upgrade_offer(self, timeout, *, preferred=None, failure_medium=None):
        fallback = None
        try:
            async with asyncio.timeout(timeout):
                while True:
                    offer = await self.upgrade_offers.get()
                    medium = offer.upgrade_path_info.medium
                    if offer.event_type in (BWU.UPGRADE_PATH_AVAILABLE, BWU.UPGRADE_PATH_REQUEST):
                        if preferred is None or medium == preferred or (
                                offer.event_type == BWU.UPGRADE_PATH_REQUEST
                                and preferred in offer.upgrade_path_info.upgrade_path_request.mediums):
                            if fallback is not None:
                                self.upgrade_offers.put_nowait(fallback)
                            return offer
                        if fallback is None:
                            fallback = offer
                    if (offer.event_type == BWU.UPGRADE_FAILURE and failure_medium is not None
                            and medium in (0, failure_medium)):
                        break
        except TimeoutError:
            pass
        return fallback

    async def apply_upgrade_offer(self, offer, direct_media):
        if offer is None:
            return
        path = offer.upgrade_path_info
        if offer.event_type == BWU.UPGRADE_PATH_AVAILABLE:
            await self.connect_upgrade_path(path)
        elif self.remote_endpoint:
            for medium in direct_media:
                if medium not in path.upgrade_path_request.mediums:
                    continue
                try:
                    await self.host_upgrade(medium)
                except (TimeoutError, OSError, ValueError, ImportError):
                    if self.switching:
                        raise
                if self.upgraded:
                    return

    async def upgrade(self, direct_media=(MEDIUM.WIFI_DIRECT, MEDIUM.WIFI_HOTSPOT), *, try_both_host_media=False):
        preferred = MEDIUM.WIFI_DIRECT if MEDIUM.WIFI_DIRECT in direct_media else None
        offer = await self.wait_for_upgrade_offer(
            .15 if try_both_host_media else PHONE_WIFI_OFFER_GRACE, preferred=preferred,
        )
        first_error = None
        if offer is None and try_both_host_media and self.peer_lan_address and self.remote_endpoint:
            address = on_link_address(self.peer_lan_address)
            if address and MEDIUM.WIFI_LAN in self.remote_mediums:
                try:
                    await self.host_wifi_path(
                        address, MEDIUM.WIFI_LAN, 3, expected_peer=str(ipaddress.IPv4Address(self.peer_lan_address)),
                    )
                    return
                except (TimeoutError, OSError, ValueError) as error:
                    if self.switching:
                        raise
                    first_error = error
                    offer = await self.wait_for_upgrade_offer(.15, preferred=preferred)
        remaining = list(direct_media)
        for attempt in range(2):
            while offer is None and remaining:
                medium = remaining.pop(0)
                # Give Direct its own request. The peer can otherwise choose its own
                # medium order, regardless of the order in our request.
                timeout = (WIFI_DIRECT_PREFERENCE_TIMEOUT
                           if medium == MEDIUM.WIFI_DIRECT and MEDIUM.WIFI_HOTSPOT in remaining else 7)
                offer = await self.request_phone_group(medium, timeout)
            if offer is None:
                break
            try:
                await self.apply_upgrade_offer(offer, direct_media)
            except (TimeoutError, OSError, ValueError) as error:
                if self.switching:
                    raise
                first_error = first_error or error
                log.debug("Quick Share Wi-Fi offer failed: %s", error)
            if self.upgraded or self.switching:
                return
            if attempt == 0:
                failed_medium = offer.upgrade_path_info.medium
                remaining = [medium for medium in remaining if medium != failed_medium]
                # Some phones automatically propose their next path after a failure.
                offer = await self.wait_for_upgrade_offer(.55)
        if self.remote_endpoint:
            for medium in direct_media if try_both_host_media else direct_media[:1]:
                try:
                    await self.host_upgrade(medium, peer_timeout=12)
                except (TimeoutError, OSError, ValueError, ImportError) as error:
                    if self.switching:
                        raise
                    first_error = first_error or error
                if self.upgraded:
                    break
        if not self.upgraded and first_error is not None:
            raise first_error

    async def connect_upgrade_path(self, path):
        if path.medium == MEDIUM.WIFI_LAN:
            writer = None
            try:
                address = ipaddress.IPv4Address(path.wifi_lan_socket.ip_address)
                port = path.wifi_lan_socket.wifi_port
                if not address.is_private or address.is_loopback or not 0 < port < 65536:
                    raise ValueError("Invalid Quick Share LAN socket")
                async with asyncio.timeout(3):
                    reader, writer = await asyncio.open_connection(str(address), port)
                self.wifi_transport = "network"
                await self.join_upgrade(reader, writer, path.supports_client_introduction_ack)
            except (OSError, ValueError):
                if not self.switching:
                    await self.write_raw(upgrade_frame(BWU.UPGRADE_FAILURE, upgrade_path_info=MEDIUM(medium=path.medium)))
                raise
            finally:
                if writer is not None and not self.upgraded:
                    writer.close()
        elif path.medium in (MEDIUM.WIFI_DIRECT, MEDIUM.WIFI_HOTSPOT):
            credentials = (path.wifi_direct_credentials if path.medium == MEDIUM.WIFI_DIRECT
                           else path.wifi_hotspot_credentials)
            try:
                address = ipaddress.IPv4Address(credentials.gateway)
                if (not credentials.ssid or not credentials.password or not address.is_private
                        or address.is_loopback or not 0 < credentials.port < 65536):
                    raise ValueError("The phone did not offer compatible Quick Share Wi-Fi credentials")
                self.group = TemporaryWifi(credentials)
                await self.group.start()
                async with asyncio.timeout(10):
                    while True:
                        try:
                            reader, writer = await asyncio.wait_for(
                                    self.group.open_connection(str(address), credentials.port), 2)
                            break
                        except (OSError, TimeoutError):
                            await asyncio.sleep(.15)
                try:
                    # Stock Quick Share can move encryption to the isolated WPA2 link.
                    # Only agree after connecting through this session's temporary WLAN profile.
                    self.wifi_transport = "directWifi" if path.medium == MEDIUM.WIFI_DIRECT else "wifiHotspot"
                    await self.join_upgrade(reader, writer, path.supports_client_introduction_ack,
                                            path.supports_disabling_encryption)
                finally:
                    if not self.upgraded:
                        writer.close()
            except (OSError, ValueError):
                if self.group is not None and not self.upgraded:
                    with contextlib.suppress(OSError):
                        self.group.stop()
                    self.group = None
                if not self.switching:
                    await self.write_raw(upgrade_frame(BWU.UPGRADE_FAILURE, upgrade_path_info=MEDIUM(medium=path.medium)))
                raise
        else:
            await self.write_raw(upgrade_frame(BWU.UPGRADE_FAILURE, upgrade_path_info=MEDIUM(medium=path.medium)))

    async def host_upgrade(self, medium, *, peer_timeout=25):
        group = DirectGroup()
        await group.start()
        self.group = group
        try:
            await self.host_wifi_path(group.address, medium, peer_timeout, group=group)
        finally:
            if not self.upgraded:
                group.stop()
                self.group = None

    async def host_wifi_path(self, address, medium, peer_timeout, *, expected_peer=None, group=None):
        accepted = asyncio.get_running_loop().create_future()
        deferred_offers = []

        async def accept(reader, writer):
            try:
                if expected_peer is not None and writer.get_extra_info("peername", ("",))[0] != expected_peer:
                    return
                async with asyncio.timeout(4):
                    intro = await read_upgrade_frame(reader)
                    if (intro.event_type == BWU.CLIENT_INTRODUCTION
                            and intro.client_introduction.endpoint_id == self.remote_endpoint
                            and not accepted.done()):
                        accepted.set_result((reader, writer))
                        return
            except Exception:
                pass
            finally:
                if not accepted.done() or accepted.cancelled() or accepted.result()[1] is not writer:
                    writer.close()

        server = await asyncio.start_server(accept, address, 0)
        port = server.sockets[0].getsockname()[1]
        try:
            path = MEDIUM(medium=medium, supports_client_introduction_ack=True)
            if medium == MEDIUM.WIFI_LAN:
                path.wifi_lan_socket.CopyFrom(MEDIUM.WifiLanSocket(ip_address=socket.inet_aton(address), wifi_port=port))
            else:
                details = dict(ssid=group.settings.ssid, password=group.settings.passphrase.password,
                               gateway=address, port=port, frequency=-1)
                if medium == MEDIUM.WIFI_DIRECT:
                    path.wifi_direct_credentials.CopyFrom(MEDIUM.WifiDirectCredentials(**details))
                else:
                    path.wifi_hotspot_credentials.CopyFrom(MEDIUM.WifiHotspotCredentials(**details))

            async def wait_for_failure():
                while True:
                    reply = await self.upgrade_offers.get()
                    if reply.event_type == BWU.UPGRADE_FAILURE and reply.upgrade_path_info.medium in (0, medium):
                        return
                    if reply.event_type in (BWU.UPGRADE_PATH_AVAILABLE, BWU.UPGRADE_PATH_REQUEST):
                        deferred_offers.append(reply)
                        return

            failed = asyncio.create_task(wait_for_failure())
            try:
                async with asyncio.timeout(peer_timeout):
                    log.debug("Quick Share offering Wi-Fi path with medium %s", medium)
                    await self.write_raw(upgrade_frame(BWU.UPGRADE_PATH_AVAILABLE, upgrade_path_info=path))
                    await asyncio.wait((accepted, failed), return_when=asyncio.FIRST_COMPLETED)
                    if not accepted.done():
                        raise ConnectionError("The phone chose a different Quick Share Wi-Fi path")
                    reader, writer = accepted.result()
            except TimeoutError:
                await self.write_raw(upgrade_frame(BWU.UPGRADE_FAILURE, upgrade_path_info=MEDIUM(medium=medium)))
                raise
            finally:
                # Close the listening socket without waiting for its promoted
                # data connection; Server.wait_closed() waits for that too.
                server.close()
                if not accepted.done():
                    accepted.cancel()
                failed.cancel()
                await asyncio.gather(failed, return_exceptions=True)
                for reply in deferred_offers:
                    if not self.upgrade_offers.full():
                        self.upgrade_offers.put_nowait(reply)
            await write_upgrade_frame(writer, BWU.CLIENT_INTRODUCTION_ACK,
                                      client_introduction_ack=BWU.ClientIntroductionAck())
            self.wifi_transport = {
                MEDIUM.WIFI_LAN: "network", MEDIUM.WIFI_DIRECT: "directWifi", MEDIUM.WIFI_HOTSPOT: "wifiHotspot",
            }[medium]
            await self.switch_to_wifi(reader, writer)
        finally:
            server.close()
            if not accepted.done():
                accepted.cancel()
            elif not accepted.cancelled() and not self.upgraded:
                accepted.result()[1].close()

    async def join_upgrade(self, reader, writer, await_ack, wifi_link_encryption_only=False):
        async with asyncio.timeout(6):
            await write_upgrade_frame(writer, BWU.CLIENT_INTRODUCTION, client_introduction=BWU.ClientIntroduction(
                endpoint_id=self.endpoint, supports_disabling_encryption=wifi_link_encryption_only))
            if await_ack and (await read_upgrade_frame(reader)).event_type != BWU.CLIENT_INTRODUCTION_ACK:
                raise ConnectionError("The phone did not acknowledge the Wi-Fi upgrade")
        await self.switch_to_wifi(reader, writer, wifi_link_encryption_only)

    async def switch_to_wifi(self, reader, writer, wifi_link_encryption_only=False):
        handoff = asyncio.create_task(self.finish_wifi_handoff(reader, writer, wifi_link_encryption_only))
        try:
            await asyncio.shield(handoff)
        except asyncio.CancelledError:
            # Once the final control frames are on Bluetooth, the peer may have
            # stopped reading that link. Give an almost finished handoff a
            # short chance to move the cancellation to the replacement socket.
            try:
                if self.last_prior_write.is_set():
                    await asyncio.wait((handoff,), timeout=.65)
            finally:
                if not handoff.done():
                    handoff.cancel()
            await asyncio.gather(handoff, return_exceptions=True)
            raise

    async def finish_wifi_handoff(self, reader, writer, wifi_link_encryption_only):
        self.switching = True
        async with asyncio.timeout(10):
            await self.write_raw(upgrade_frame(BWU.LAST_WRITE_TO_PRIOR_CHANNEL))
            await self.last_prior_write.wait()
            await self.write_raw(upgrade_frame(BWU.SAFE_TO_CLOSE_PRIOR_CHANNEL))
            await self.safe_to_close.wait()
        # Nearby closes the old socket with a plaintext DISCONNECTION. It must
        # not consume an encrypted sequence number on the replacement socket.
        disconnect = frames.offline(ow.V1Frame(
            type=ow.V1Frame.DISCONNECTION,
            disconnection=ow.DisconnectionFrame(request_safe_to_disconnect=False, ack_safe_to_disconnect=False),
        )).SerializeToString()
        with contextlib.suppress(TimeoutError, OSError, connection.ProtocolError):
            async with asyncio.timeout(2):
                self.bluetooth.write(len(disconnect).to_bytes(4, "big") + disconnect)
                await self.bluetooth.drain()
                await self.read_raw(timeout=None)
        async with self._lock:
            self.reader, self.writer = reader, writer
            self.wifi_link_encryption_only = wifi_link_encryption_only
            self.upgraded = True
            self.switching = False
        self.resume_reader.set()
        self.bluetooth.close()
        await self.write_raw(frames.keep_alive(ack=False))
        log.debug("Quick Share migrated to Wi-Fi")

    async def close(self, send_disconnect=True):
        try:
            if self.incoming_upgrade is not None and not self.incoming_upgrade.done():
                self.incoming_upgrade.cancel()
                await asyncio.gather(self.incoming_upgrade, return_exceptions=True)
            await super().close(send_disconnect)
        finally:
            self.bluetooth.close()
            await self.bluetooth.wait_closed()
            if self.group is not None:
                with contextlib.suppress(OSError):
                    self.group.stop()


def inbound_connection(reader, writer):
    if isinstance(writer, IncomingBluetoothStream):
        writer.connection = BluetoothConnection(writer)
    else:
        writer.connection = TransferConnection(reader, writer)
    return writer.connection


inbound.QSConnection = inbound_connection


class ClassicBluetoothStream:
    medium = MEDIUM.BLUETOOTH

    def __init__(self, sock):
        from winrt.windows.storage.streams import DataReader, InputStreamOptions

        self.socket = sock
        self.reader = self
        self.input = DataReader(sock.input_stream)
        self.input.input_stream_options = InputStreamOptions.PARTIAL
        self.pending = bytearray()
        self.closed = False

    async def readexactly(self, length):
        data = bytearray()
        while len(data) < length:
            count = await self.input.load_async(min(16384, length - len(data)))
            if not count:
                raise asyncio.IncompleteReadError(bytes(data), length)
            data.extend(bytes(self.input.read_buffer(count)))
        return bytes(data)

    def write(self, data):
        self.pending.extend(data)

    async def drain(self):
        if self.pending:
            data = bytes(self.pending)
            self.pending.clear()
            if await self.socket.output_stream.write_async(winrt_buffer(data)) != len(data):
                raise ConnectionError("Quick Share Bluetooth write ended early")

    def get_extra_info(self, _name, default=None):
        return default

    def close(self):
        if not self.closed:
            self.closed = True
            self.socket.close()

    async def wait_closed(self):
        pass


async def classic_quick_share_service(device):
    from winrt.windows.devices.bluetooth import BluetoothCacheMode
    from winrt.windows.devices.bluetooth.rfcomm import RfcommServiceId

    service_id = RfcommServiceId.from_uuid(QUICK_SHARE_CLASSIC_UUID)
    result = await device.get_rfcomm_services_for_id_with_cache_mode_async(service_id, BluetoothCacheMode.UNCACHED)
    return result.services[0] if not result.error and result.services else None


@contextlib.asynccontextmanager
async def open_classic_bluetooth(address):
    from winrt.windows.devices.bluetooth import BluetoothDevice
    from winrt.windows.networking.sockets import StreamSocket
    import winrt.windows.networking  # Load the HostName projection used by the service.

    device = sock = None
    try:
        async with asyncio.timeout(8):
            device = await BluetoothDevice.from_bluetooth_address_async(int(address.replace(":", ""), 16))
            if device is None:
                raise ConnectionError("No Quick Share Bluetooth Classic device")
            service = await classic_quick_share_service(device)
            if service is None:
                raise ConnectionError("No Quick Share Bluetooth Classic service")
            sock = StreamSocket()
            await sock.connect_async(service.connection_host_name, service.connection_service_name)
        stream = ClassicBluetoothStream(sock)
        try:
            yield stream
        finally:
            stream.close()
            sock = None
    finally:
        if sock is not None:
            sock.close()
        if device is not None:
            device.close()


async def send_bluetooth(device, endpoint, device_name, entries, total, event):
    from bleak import BleakClient

    async def connect_stack(client):
        services = [service for service in client.services if service.uuid == QUICK_SHARE_BLE_UUID]
        for service in services:
            slot = service.get_characteristic(BLE_ADVERTISEMENT_SLOT)
            if slot is not None:
                with contextlib.suppress(OSError):
                    await client.read_gatt_char(slot)
        for service in services:
            tx, rx = service.get_characteristic(BLE_WRITE), service.get_characteristic(BLE_INDICATE)
            if tx is not None and rx is not None:
                stream = BluetoothStream(client, tx, rx)
                async with asyncio.timeout(8):
                    await stream.open()
                return stream
        raise ConnectionError("The phone did not open its Quick Share Bluetooth service")

    try:
        classic_connected = False
        try:
            async with open_classic_bluetooth(device.address) as stream:
                classic_connected = True
                conn = BluetoothConnection(stream, total, len(entries), event)
                conn.remote_endpoint = endpoint
                await conn.send(device_name, entries, event, "Nearby device")
                return
        except (OSError, ValueError, ImportError) as error:
            if classic_connected:
                raise
            log.debug("Quick Share Bluetooth Classic unavailable: %s", error)
        for attempt in range(2):
            connected = False
            try:
                async with BleakClient(device, timeout=10, winrt={"use_cached_services": False}) as client:
                    stream = await connect_stack(client)
                    connected = True
                    conn = BluetoothConnection(stream, total, len(entries), event)
                    conn.remote_endpoint = endpoint
                    await conn.send(device_name, entries, event, "Nearby device")
                    return
            except Exception as error:
                if connected or attempt:
                    raise
                log.debug("Retrying Quick Share Bluetooth before the sharing session: %s", error)
                await asyncio.sleep(.5)
    except TimeoutError as error:
        raise TransferError("The phone did not answer the Bluetooth connection. Open Quick Share Receive and try again.") from error
    except Exception as error:
        if isinstance(error, TransferError):
            raise
        raise TransferError(f"Quick Share Bluetooth connection failed: {error}") from error


def network_addresses(direct_addresses):
    candidates = dict.fromkeys([default_address(), *direct_addresses])
    addresses = []
    for address in candidates:
        ip = ipaddress.IPv4Address(address)
        if not ip.is_loopback and not ip.is_unspecified:
            addresses.append(address)
    return addresses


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
    # Keep the verification prompt off the DNS lookup path.
    host = host_names.get(address)
    return host or fallback_name(kind), kind, False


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
        self.listeners = {}
        self.visibility = None
        self.visibility_task = None
        self.visibility_retry_at = 0
        self.session = None
        self.incoming_writer = None
        self.offer = None
        self.decision = None
        self.active = None
        self.outcome = None
        self.scan = None
        self.scan_started = float("-inf")
        self.bluetooth_scan = None
        self.bluetooth_wake = asyncio.Event()
        self.bluetooth_peers = {}
        self.bluetooth_aliases = {}
        self.bluetooth_receiver = None
        self.bluetooth_receiver_retry = 0
        self.bluetooth_advertising = None
        self.last_device_query = float("-inf")
        self.peers = {}
        self.jobs = {}
        self.received = {}
        self.sender = None
        self.device_name = socket.gethostname()[:60]

    async def discover(self, addresses):
        if not addresses:
            self.peers = {}
            return
        lookups = [
            publisher.found(self.endpoint, max_age=20)
            for address, (_, publisher) in self.listeners.items()
            if address in addresses and hasattr(publisher, "found")
        ]
        lookups.append(browse(1.2, addresses=addresses, exclude_endpoint=self.endpoint))
        now = time.monotonic()
        results = await asyncio.gather(*lookups, return_exceptions=True)
        self.peers = {key: value for key, value in self.peers.items() if now - value[1] <= 8}
        for result in results:
            if isinstance(result, Exception):
                log.debug("Quick Share LAN discovery failed: %s", result)
                continue
            for peer in result:
                self.peers[f"quick-peer-{peer.endpoint_id}"] = peer, now
        await asyncio.gather(*(host_name(peer.address) for peer, _ in self.peers.values()
                               if not readable(peer.info.name)))

    @staticmethod
    def peer_name(peer):
        name = readable(peer.info.name)
        if name:
            return name, True
        return host_names.get(peer.address) or fallback_name(kind_name(peer.info.device_type)), False

    def devices(self, direct_addresses, refresh=False):
        now = time.monotonic()
        wall_time = time.time()
        self.last_device_query = now
        if self.bluetooth_scan is None and not (self.sender and not self.sender.done()):
            self.bluetooth_wake.clear()
            self.bluetooth_scan = asyncio.create_task(self.scan_bluetooth())
        elif refresh:
            self.bluetooth_wake.set()
        if (not self.scan or self.scan.done()) and (refresh or now - self.scan_started >= 1.8):
            self.scan_started = now
            self.scan = asyncio.create_task(self.refresh_devices(network_addresses(direct_addresses)))
        devices = []
        for key, (peer, found_at) in self.peers.items():
            if now - found_at > 10:
                continue
            name, real = self.peer_name(peer)
            if not real and peer.endpoint_id in self.bluetooth_peers:
                info, _, seen = self.bluetooth_peers[peer.endpoint_id]
                if now - seen <= 10 and (bluetooth_name := readable(info.name)):
                    name, real = bluetooth_name, True
            devices.append({
                "id": key, "name": name[:128], "kind": kind_name(peer.info.device_type),
                "source": "quickShare", "anonymous": not real,
                "ip": peer.address, "port": peer.port,
                "lastSeenMs": int((wall_time - (now - found_at)) * 1000),
            })
        for endpoint_id, (info, _device, seen) in self.bluetooth_peers.items():
            if endpoint_id == self.endpoint or now - seen > 10:
                continue
            key = f"quick-peer-{endpoint_id}"
            if any(device["id"] == key for device in devices):
                continue
            kind = kind_name(info.device_type)
            devices.append({
                "id": key, "name": readable(info.name) or fallback_name(kind),
                "kind": kind, "source": "quickShare", "anonymous": False,
                "ip": "", "port": 0, "bluetoothOnly": True,
                "lastSeenMs": int((wall_time - (now - seen)) * 1000),
            })
        return sorted(devices, key=lambda device: device["name"].casefold())

    async def scan_bluetooth(self):
        try:
            from bleak import BleakScanner
        except ImportError:
            self.bluetooth_scan = None
            return

        # Prefer a full broadcast. Resolve a legacy header only once for each
        # advertising address/hash and keep the resolved device fresh while it advertises.
        resolved = {}
        full_broadcasts = {}
        attempts = {}
        pending = {}
        resolver = None

        def publish(device, peer, seen):
            endpoint_id, info = peer
            if endpoint_id != self.endpoint:
                for key, (_, previous, _) in list(self.bluetooth_peers.items()):
                    if key != endpoint_id and previous.address == device.address:
                        if endpoint_id.startswith("bt-"):
                            return
                        if key.startswith("bt-"):
                            self.bluetooth_aliases[key] = (endpoint_id, seen)
                        self.bluetooth_peers.pop(key, None)
                self.bluetooth_peers[endpoint_id] = (info, device, seen)

        async def resolve_pending():
            while pending:
                address, (device, hint, seen) = pending.popitem()
                if time.monotonic() - seen > 5:
                    continue
                if address in resolved and resolved[address][0] == hint:
                    continue
                attempts[address] = time.monotonic() + 5
                try:
                    peer = await resolve_bluetooth_header(device)
                except Exception as error:
                    log.debug("Quick Share BLE header read failed: %s", error)
                    continue
                if peer:
                    resolved[address] = hint, peer
                    publish(device, peer, time.monotonic())

        def detected(device, advertisement):
            nonlocal resolver
            data = advertisement.service_data.get(QUICK_SHARE_BLE_UUID)
            address, now = device.address, time.monotonic()
            peer = bluetooth_endpoint(data)
            if peer:
                publish(device, peer, now)
                full_broadcasts[address] = peer, now
                if address in resolved and resolved[address][1][0] != peer[0]:
                    resolved.pop(address, None)
                attempts[address] = now + 5
                pending.pop(address, None)
                return
            hint = bluetooth_header(data)
            if hint is None:
                return
            cached = resolved.get(address)
            if cached and cached[0] == hint:
                publish(device, cached[1], now)
            elif not cached and (full := full_broadcasts.get(address)) and now - full[1] <= 2:
                resolved[address] = hint, full[0]
                publish(device, full[0], now)
            elif now >= attempts.get(address, 0) and (address in pending or len(pending) < 12):
                pending[address] = device, hint, now
                if resolver is None or resolver.done():
                    resolver = asyncio.create_task(resolve_pending())

        try:
            while time.monotonic() - self.last_device_query < 10:
                try:
                    # Listen before waking phones, then renew the wake beacon while the picker stays open.
                    async with BleakScanner(detected):
                        while time.monotonic() - self.last_device_query < 10:
                            publisher = None
                            try:
                                publisher = start_bluetooth_wake(self.endpoint)
                            except (ImportError, OSError, ValueError):
                                log.debug("Quick Share Bluetooth wake advertisement unavailable")
                            try:
                                with contextlib.suppress(TimeoutError):
                                    await asyncio.wait_for(self.bluetooth_wake.wait(), 6)
                                self.bluetooth_wake.clear()
                            finally:
                                if publisher is not None:
                                    publisher.stop()
                except Exception as error:
                    log.debug("Quick Share Bluetooth scanning unavailable: %s", error)
                    await asyncio.sleep(1.5)
        finally:
            if resolver is not None:
                resolver.cancel()
                await asyncio.gather(resolver, return_exceptions=True)
            self.bluetooth_scan = None

    def prune_bluetooth_peers(self):
        now = time.monotonic()
        self.bluetooth_peers = {
            key: value for key, value in self.bluetooth_peers.items() if now - value[2] <= 10
        }
        self.bluetooth_aliases = {
            key: value for key, value in self.bluetooth_aliases.items() if now - value[1] <= 10
        }

    async def refresh_devices(self, addresses):
        try:
            await self.discover(addresses)
        except (OSError, ValueError):
            return

    def start_send(self, request):
        if self.sender and not self.sender.done():
            return {"error": "A Quick Share send is already in progress"}
        device_id = request.get("deviceId", "")
        network = self.peers.get(device_id)
        peer = network[0] if network and time.monotonic() - network[1] <= 10 else None
        endpoint = device_id.removeprefix("quick-peer-")
        if alias := self.bluetooth_aliases.get(endpoint):
            if time.monotonic() - alias[1] <= 10:
                endpoint = alias[0]
        bluetooth = self.bluetooth_peers.get(endpoint)
        if bluetooth and time.monotonic() - bluetooth[2] > 10:
            bluetooth = None
        if peer is None and bluetooth is None:
            return {"error": "This Quick Share device left Receive mode. Refresh and try again."}
        paths = [Path(path) for path in request.get("paths", [])]
        if not paths or len(paths) > 128 or not all(path.is_absolute() for path in paths):
            return {"error": "Choose up to 128 local files for Quick Share"}
        transfer_id = "quick-send-" + uuid.uuid4().hex
        if peer is not None:
            name = self.peer_name(peer)[0]
        else:
            info = bluetooth[0]
            name = readable(info.name) or fallback_name(kind_name(info.device_type))
        job = transfer_summary(transfer_id, "outgoing", name, paths[0].name, len(paths))
        job["status"] = "scanning"
        if len(self.jobs) >= 12:
            del self.jobs[next(iter(self.jobs))]
        self.jobs[transfer_id] = job
        self.sender = asyncio.create_task(self.send(peer, bluetooth, None if endpoint.startswith("bt-") else endpoint,
                                                   paths, job))
        return {"transferId": transfer_id}

    async def send(self, peer, bluetooth, endpoint, paths, job):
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
            if job["status"] not in ACTIVE_TRANSFER_STATES:
                return
            if name == "pin":
                job["verificationCode"] = details["pin"]
            elif name == "waiting":
                job["status"] = "awaiting_accept"
            elif name == "connecting_wifi":
                job.update(status="transferring", detail="Connecting over direct Wi-Fi…")
            elif name == "wifi_connected":
                job.update(transport=details["transport"], detail=None)
            elif name in ("progress", "file_sent"):
                if name == "file_sent":
                    sent += size_by_name[details["file"]]
                job["status"] = "transferring"
                job["detail"] = None
                job["completedBytes"] = min(total, sent + details.get("done", 0))
                job["progressPct"] = min(99, 100 * job["completedBytes"] // max(1, total))
                job["currentFile"] = details.get("file")

        try:
            entries = await asyncio.to_thread(collect)
            total = sum(size_by_name.values())
            job["totalBytes"] = total
            if peer is not None:
                job["transport"] = "network"
                try:
                    await send_over_lan(peer, self.device_name, entries, event)
                except (TransferError, OSError, ValueError):
                    if bluetooth is None or job["verificationCode"]:
                        raise
                else:
                    bluetooth = None
            if bluetooth is not None:
                job["transport"] = "bluetooth"
                scan = self.bluetooth_scan
                if scan is not None:
                    scan.cancel()
                    await asyncio.gather(scan, return_exceptions=True)
                    self.bluetooth_scan = None
                await send_bluetooth(bluetooth[1], endpoint, self.device_name, entries, total, event)
        except asyncio.CancelledError:
            if job["status"] in ACTIVE_TRANSFER_STATES:
                mark_canceled(job)
            raise
        except Exception as error:
            if not isinstance(error, (TransferError, OSError, ValueError)):
                log.exception("Quick Share send stopped unexpectedly")
            reason = str(error) or "The Quick Share connection stopped."
            if job["status"] in ACTIVE_TRANSFER_STATES:
                if peer_canceled(reason):
                    mark_canceled(job, reason)
                else:
                    status = "rejected" if reason == "rejected by receiver" else "failed"
                    job.update(status=status, detail=reason, currentFile=None, verificationCode=None)
        else:
            if job["status"] in ACTIVE_TRANSFER_STATES:
                job.update(status="completed", progressPct=100, completedBytes=total, currentFile=None,
                           verificationCode=None, detail=None)

    def request_visibility(self, visible, device_name, addresses):
        request = (visible, device_name, tuple(addresses))
        due = request != self.visibility or (visible and time.monotonic() >= self.visibility_retry_at)
        self.visibility = request
        if not visible:
            if self.decision and not self.decision.done():
                self.decision.set_result(False)
            # Stop accepting sockets before acknowledging pause. Withdraw the
            # mDNS records in the background so pause stays responsive.
            for server, _ in self.listeners.values():
                server.close()
        if due and (self.visibility_task is None or self.visibility_task.done()):
            self.visibility_task = asyncio.create_task(self.update_visibility())

    async def update_visibility(self):
        while True:
            request = self.visibility
            await self.set_visible(*request)
            if request == self.visibility:
                self.visibility_retry_at = time.monotonic() + 2
                return

    async def set_visible(self, visible, device_name=None, direct_addresses=()):
        if not visible and self.decision and not self.decision.done():
            self.decision.set_result(False)
        name = (readable(device_name) or socket.gethostname())[:60]
        renamed = name != self.device_name
        self.device_name = name
        if (not visible or renamed) and self.bluetooth_advertising is not None:
            self.bluetooth_advertising.cancel()
            await asyncio.gather(self.bluetooth_advertising, return_exceptions=True)
            self.bluetooth_advertising = None
        if self.bluetooth_receiver is not None and (
            not visible or renamed or self.bluetooth_receiver.needs_advertisement_restart()
        ):
            previous, self.bluetooth_receiver = self.bluetooth_receiver, None
            if previous.session is None:
                previous.stop()
        if (visible and self.bluetooth_receiver is None and self.bluetooth_advertising is None
                and time.monotonic() >= self.bluetooth_receiver_retry):
            self.bluetooth_advertising = asyncio.create_task(self.start_bluetooth_receiver())
        addresses = network_addresses(direct_addresses) if visible else []
        for address in list(self.listeners):
            server, publisher = self.listeners[address]
            if renamed or address not in addresses or not server.is_serving():
                del self.listeners[address]
                server.close()
                with contextlib.suppress(OSError):
                    await publisher.stop()
        for address in addresses:
            if self.visibility is not None and not self.visibility[0]:
                break
            if address in self.listeners:
                continue
            publisher = MdnsPublisher([address])
            server = None
            try:
                server = await asyncio.start_server(self.receive, address, frames.DEFAULT_PORT)
                self.listeners[address] = (server, publisher)
                info = frames.EndpointInfo(self.device_name, frames.DEVICE_LAPTOP)
                await publisher.start(self.endpoint, server.sockets[0].getsockname()[1], info)
                if hasattr(publisher, "listen"):
                    publisher.listen()
            except (OSError, ValueError, NonUniqueNameException) as error:
                self.listeners.pop(address, None)
                if server is not None:
                    server.close()
                with contextlib.suppress(OSError):
                    await publisher.stop()
                log.debug("Quick Share could not open an interface: %s", error)

    async def start_bluetooth_receiver(self):
        candidate = BluetoothReceiver(self)
        try:
            async with asyncio.timeout(5):
                await candidate.start()
            self.bluetooth_receiver = candidate
        except (TimeoutError, OSError, ValueError, ImportError) as error:
            self.bluetooth_receiver_retry = time.monotonic() + 5
            log.debug("Quick Share Bluetooth advertising unavailable: %s", error)
        finally:
            if self.bluetooth_receiver is not candidate:
                candidate.stop()
            self.bluetooth_advertising = None

    async def receive(self, reader, writer):
        is_bluetooth = isinstance(writer, IncomingBluetoothStream)
        if is_bluetooth:
            def is_visible():
                return (self.visibility is None or self.visibility[0]) and (
                    self.bluetooth_receiver is not None and self.bluetooth_receiver.stream is writer)
        else:
            local_address = writer.get_extra_info("sockname")[0]

            def is_visible():
                return (self.visibility is None or self.visibility[0]) and local_address in self.listeners

        if self.session is not None or not is_visible():
            writer.close()
            await writer.wait_closed()
            return
        self.session = asyncio.current_task()
        self.incoming_writer = writer
        transfer_id = "quick-share-" + uuid.uuid4().hex
        pin = ""
        completed_bytes = 0
        completed = False
        accepted = False

        async def offer_files(offer):
            nonlocal accepted
            files = offer.files
            if (not is_visible() or not pin or len(files) > 128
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
                    if is_bluetooth and offer.total_size > BT_FILE_LIMIT:
                        writer.connection.incoming_total = offer.total_size

                        def wifi_ready(medium):
                            job = self.active
                            if job is not None and job["transferId"] == transfer_id and job["status"] in ACTIVE_TRANSFER_STATES:
                                job.update(detail=None, transport=medium)

                        writer.connection.incoming_wifi_ready = wifi_ready
                        self.active["detail"] = "Connecting over direct Wi-Fi…"
                    self.active["transport"] = "bluetooth" if is_bluetooth else "network"
                return {file.id for file in files} if accepted else set()
            except TimeoutError:
                return set()
            finally:
                self.offer = self.decision = None

        def event(name, details):
            nonlocal pin, completed_bytes, completed
            if name == "pin":
                pin = details["pin"]
            elif name == "failed":
                log.debug("Quick Share receive failed: %s", details.get("error"))
                if self.active is not None and self.active["status"] in ACTIVE_TRANSFER_STATES:
                    reason = details.get("error") or "Quick Share connection failed"
                    if peer_canceled(reason):
                        mark_canceled(self.active, reason)
                    else:
                        self.active.update(status="failed", detail=reason, currentFile=None)
            elif self.active is not None and self.active["status"] in ACTIVE_TRANSFER_STATES:
                if name in ("progress", "file_received"):
                    # The backend sends a size with progress and one final event per file.
                    # Recheck the actual file size for the small files sent as one payload.
                    if name == "file_received":
                        completed_bytes += Path(details["path"]).stat().st_size
                    if is_bluetooth and writer.connection.upgraded:
                        self.active.update(detail=None, transport=writer.connection.wifi_transport)
                    elif is_bluetooth and writer.connection.incoming_upgrade is not None:
                        self.active["detail"] = ("Receiving over Bluetooth…" if writer.connection.incoming_upgrade.done()
                                                 else "Receiving over Bluetooth · Connecting to Wi-Fi…")
                    else:
                        self.active["detail"] = None
                    done = min(self.active["totalBytes"], completed_bytes + details.get("done", 0))
                    self.active["completedBytes"] = done
                    self.active["progressPct"] = min(
                        100, 100 * done // max(1, self.active["totalBytes"])
                    )
                elif name == "session_done":
                    completed = True
                    self.active.update(status="completed", completedBytes=self.active["totalBytes"], progressPct=100,
                                       detail=None, receivedFolder=str(destination))

        destination = None
        try:
            destination = Path(tempfile.mkdtemp(prefix="Transfer-", dir=self.folder))
            await inbound.handle_inbound(
                reader, writer, download_dir=destination, on_offer=offer_files, on_event=event
            )
        finally:
            connection_requests.pop(writer.get_extra_info("peername", ("",))[0], None)
            if accepted and self.active is not None and self.active["status"] != "canceled":
                self.outcome = {"id": transfer_id, "completed": completed}
                if completed and destination is not None:
                    self.outcome["receivedFolder"] = str(destination)
                elif self.active["status"] in ACTIVE_TRANSFER_STATES:
                    self.active.update(status="failed", detail="The Quick Share connection stopped.", currentFile=None)
            self.offer = self.decision = self.active = self.session = None
            self.incoming_writer = None
            writer.close()
            if destination is not None:
                with contextlib.suppress(OSError):
                    destination.rmdir()

    def snapshot(self):
        return {
            "deviceName": self.device_name,
            "discoverable": bool(self.visibility and self.visibility[0]) and bool(self.listeners or self.bluetooth_receiver),
            "incomingOffer": self.offer,
            "receiveFolder": str(self.folder),
            "transfer": self.active if self.active and self.active["status"] in ACTIVE_TRANSFER_STATES else None,
            "outcome": self.outcome,
            "outgoing": next(reversed(self.jobs.values()), None),
            "lastIncoming": next(reversed(self.received.values()), None),
            "transfers": [*self.received.values(), *self.jobs.values()],
        }

    async def command(self, request):
        # The parent attaches the last paused snapshot only to a fresh worker's first request.
        if saved := request.get("resumeHistory"):
            for job in saved.get("transfers", ()):
                history = self.received if job["direction"] == "incoming" else self.jobs
                history[job["transferId"]] = job
            self.outcome = saved.get("outcome")
        action = request["action"]
        addresses = request.get("interfaceAddresses", request.get("directAddresses", ()))
        if action == "snapshot":
            self.request_visibility(request["visible"], request.get("deviceName"), addresses)
            return self.snapshot()
        if action == "idleSnapshot":
            tasks = (self.session, self.sender, self.scan, self.bluetooth_scan, self.visibility_task,
                     self.bluetooth_advertising)
            if ((self.visibility and self.visibility[0]) or self.offer or self.active or self.listeners
                    or self.bluetooth_receiver or any(task and not task.done() for task in tasks)):
                return {}
            return self.snapshot()
        if action == "devices":
            self.prune_bluetooth_peers()
            return {"devices": self.devices(addresses, request.get("refresh", False))}
        if action == "send":
            return self.start_send(request)
        if action == "cancelTransfer":
            transfer_id = request["transferId"]
            incoming = transfer_id.startswith("quick-share-")
            if incoming and self.offer and self.offer["transferId"] == transfer_id and not self.decision.done():
                self.decision.set_result(False)
                return {"canceled": True}
            job = (self.received if incoming else self.jobs).get(transfer_id)
            if job and job["status"] == "canceled":
                return {"canceled": True}
            task = self.session if incoming else self.sender
            if (job is None or job["status"] not in ACTIVE_TRANSFER_STATES
                    or task is None or task.done()
                    or (incoming and (job is not self.active or self.incoming_writer is None))):
                return {"canceled": False, "alreadyStopped": True}
            mark_canceled(job)
            if incoming:
                session_connection = getattr(self.incoming_writer, "connection", None)
                if session_connection is not None:
                    session_connection.cancel_requested = True
            task.cancel()
            return {"canceled": True}
        if action == "forget":
            target = request.get("transferId")
            for history in (self.received, self.jobs):
                for transfer_id in [
                    key for key, item in history.items()
                    if item["status"] in ("completed", "failed", "rejected", "canceled")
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
        if receiver.visibility_task is not None:
            receiver.visibility_task.cancel()
            await asyncio.gather(receiver.visibility_task, return_exceptions=True)
        await receiver.set_visible(False)
        tasks = [task for task in (receiver.session, receiver.sender, receiver.scan, receiver.bluetooth_scan) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
