"""
Govee BLE protocol and connection handling.

Packets are 20 bytes: frame type, command, zero-padded data, then an XOR
checksum. Model behavior (segmented/percentage) is described in config.json;
see models.py.

Reference: https://github.com/egold555/Govee-Reverse-Engineering/blob/master/Products/H6127.md
"""

from collections import deque
from enum import IntEnum
import asyncio
import logging
import time

from weakref import WeakKeyDictionary

import bleak_retry_connector as brc
from bleak import BleakClient

_LOGGER = logging.getLogger(__name__)

# Per-client transport state: a write lock serializing every packet (whole
# frames go out under one hold, so nothing can interleave between their
# writes) and the last-write time the keepalive loop uses to skip busy links.
_client_transport: WeakKeyDictionary = WeakKeyDictionary()


class GoveeBLE:
    """
    Govee BLE protocol: connection management, keepalive, and packet
    construction/parsing. Stateless - all methods are static or take the
    client explicitly.
    """

    class LEDCommand(IntEnum):
        """Command byte values: power, brightness, color, segment."""

        POWER = 0x01
        BRIGHTNESS = 0x04
        COLOR = 0x05
        SEGMENT = 0xA5

    class LEDMode(IntEnum):
        """Color command modes (mode byte after the command)."""

        MANUAL = 0x02
        MICROPHONE = 0x06
        SCENES = 0x05
        SEGMENTS = 0x15

    class LEDFrameType(IntEnum):
        """First byte of a packet: REQUEST (device responds) or COMMAND."""

        REQUEST = 0xAA
        COMMAND = 0x33

    # UUIDs for Govee BLE characteristics
    # These are custom UUIDs used by Govee devices, not standard GATT
    BLE_UUID_STATUS_CHARACTERISTIC = "00010203-0405-0607-0809-0a0b0c0d2b10"
    BLE_UUID_CONTROL_CHARACTERISTIC = "00010203-0405-0607-0809-0a0b0c0d2b11"

    # BLE connection and packet timing parameters
    BLE_KEEPALIVE_INTERVAL = 1.0  # Seconds between keepalive packets
    BLE_HANDLE_RETRY = 3  # Number of connection retry attempts
    BLE_CONNECT_TIMEOUT = 10.0  # Cap on one connect(); a hung connect wedges the write lock
    # How many recent BLE events (tx/rx/reconnect) to retain for diagnostics.
    EVENT_LOG_SIZE = 128

    @staticmethod
    def _transport_for(client: BleakClient) -> dict:
        """Return the per-client lock, last-write-time and event log (created
        lazily)."""
        transport = _client_transport.get(client)

        if transport is None:
            transport = {
                "lock": asyncio.Lock(),
                "last_write": 0.0,
                "events": deque(maxlen=GoveeBLE.EVENT_LOG_SIZE),
            }
            _client_transport[client] = transport

        return transport

    @staticmethod
    def _record(client: BleakClient, event: str, **fields) -> None:
        """Append one entry to the client's bounded recent-event log."""
        if client is None:
            return
        try:
            events = GoveeBLE._transport_for(client)["events"]
        except TypeError:
            # Client is not weak-referenceable (e.g. a plain stub).
            return
        events.append({"t": round(time.time(), 3), "event": event, **fields})

    @staticmethod
    def recent_events(client: BleakClient) -> list[dict]:
        """Return the recent BLE event log (oldest first) for diagnostics."""
        if client is None:
            return []
        return list(GoveeBLE._transport_for(client)["events"])

    @staticmethod
    def record_rx(client: BleakClient, frame) -> None:
        """Log (debug) and record one received notification frame."""
        if client is None:
            return
        frame = bytes(frame)
        _LOGGER.debug("Received frame: %s", frame.hex())
        GoveeBLE._record(client, "rx", frame=frame.hex())

    @staticmethod
    def keepalive_due(client: BleakClient) -> bool:
        """True when nothing was written recently, so a ping is worthwhile.
        Skip pings during fades/animations - the link is obviously alive."""
        transport = GoveeBLE._transport_for(client)

        return (
            time.monotonic() - transport["last_write"]
            >= GoveeBLE.BLE_KEEPALIVE_INTERVAL
        )

    @staticmethod
    async def send_keepalive_packet(client: BleakClient):
        """Send the minimal keepalive frame (REQUEST + zero payload)."""
        await GoveeBLE.send_single_frame(
            client,
            GoveeBLE.build_packet(GoveeBLE.LEDFrameType.REQUEST, 0, []),
            False,
        )

    @staticmethod
    async def send_single_packet(
        client: BleakClient, cmd, payload, frame_type=LEDFrameType.COMMAND
    ):
        """
        Build and send a single command/request packet (1 frame, 20 bytes).

        Args:
            client: Connected BleakClient.
            cmd: Command byte (LEDCommand value).
            payload: Data bytes, up to 17 (empty for requests).
            frame_type: REQUEST for state queries, COMMAND otherwise.

        Raises:
            ValueError: If cmd or payload is invalid.
        """
        # Validate command is an integer
        if not isinstance(cmd, int):
            raise ValueError("Invalid command")

        await GoveeBLE.send_single_frame(
            client, GoveeBLE.build_packet(frame_type, cmd, payload)
        )

    @staticmethod
    def build_packet(frame_type, cmd, payload) -> bytes:
        """Build a signed 20-byte packet: frame_type, cmd, zero-padded
        payload, then the XOR checksum byte. Raises ValueError for oversized
        payloads.
        """
        if not isinstance(payload, bytes) and not (
            isinstance(payload, list) and all(isinstance(x, int) for x in payload)
        ):
            raise ValueError("Invalid payload")
        if len(payload) > 17:
            raise ValueError("Payload too long")

        frame = bytes([frame_type & 0xFF, cmd & 0xFF]) + bytes(payload)
        frame += bytes([0] * (19 - len(frame)))
        return frame + bytes([GoveeBLE.sign_payload(frame)])

    @staticmethod
    def build_segment_packet(
        color, mask_lo, mask_hi, segment_command: int | None = None
    ) -> bytes:
        """Build the packet painting the given segment mask with one color."""
        red, green, blue = color
        if segment_command is not None:
            return GoveeBLE.build_packet(
                GoveeBLE.LEDFrameType.COMMAND,
                GoveeBLE.LEDCommand.COLOR,
                [segment_command & 0xFF, red, green, blue, mask_lo, mask_hi],
            )
        return GoveeBLE.build_packet(
            GoveeBLE.LEDFrameType.COMMAND,
            GoveeBLE.LEDCommand.COLOR,
            [
                GoveeBLE.LEDMode.SEGMENTS,
                0x01,  # Segment color mode
                red,
                green,
                blue,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                mask_lo,
                mask_hi,
            ],
        )

    @staticmethod
    def build_color_packet(red, green, blue) -> bytes:
        """Build the packet setting a solid color on a non-segmented model."""
        return GoveeBLE.build_packet(
            GoveeBLE.LEDFrameType.COMMAND,
            GoveeBLE.LEDCommand.COLOR,
            [GoveeBLE.LEDMode.MANUAL, red, green, blue],
        )

    @staticmethod
    async def send_writes(client: BleakClient, frames: list, log_frame=True) -> None:
        """Send pre-built frames as one atomic visual update (single lock
        hold, so nothing can interleave between the packets)."""
        async with GoveeBLE._transport_for(client)["lock"]:
            for frame in frames:
                await GoveeBLE._write_frame(client, frame, log_frame)

    @staticmethod
    def verify_frame(frame):
        """Return True when the frame's XOR checksum byte is valid."""
        return GoveeBLE.sign_payload(frame[:-1]) == frame[-1]

    @staticmethod
    def parse_frame(frame):
        """
        Validate a frame and return (head, cmd, payload).

        Raises:
            ValueError: If the frame is too short or has a bad checksum.
        """
        # Validate frame length and checksum before parsing
        if len(frame) < 3 or not GoveeBLE.verify_frame(frame):
            raise ValueError("Invalid frame")

        # Extract components from the validated frame
        head = frame[0]  # Frame type
        cmd = frame[1]  # Command type
        payload = frame[2:-1]  # Data payload (excluding checksum)
        return head, cmd, payload

    @staticmethod
    async def send_single_frame(client: BleakClient, frame, log_frame=True) -> None:
        """
        Write one pre-built 20-byte frame to the control characteristic,
        serialized with all other writes on this connection.

        Args:
            client: Connected BleakClient.
            frame: Complete 20-byte frame including the checksum byte.
            log_frame: Log the frame; disable for keepalive to reduce spam.
        """
        async with GoveeBLE._transport_for(client)["lock"]:
            await GoveeBLE._write_frame(client, frame, log_frame)

    @staticmethod
    async def _write_frame(client: BleakClient, frame, log_frame: bool) -> None:
        """Write one frame (no lock; caller holds it), reconnecting first if
        needed, and record write latency/time for keepalive and diagnostics.
        """
        retry = 0
        reconnected = False

        while not client.is_connected:
            if retry >= GoveeBLE.BLE_HANDLE_RETRY:
                raise TimeoutError

            _LOGGER.debug(
                "Reconnecting %s before write (attempt %d)",
                getattr(client, "address", "device"),
                retry + 1,
            )
            await asyncio.wait_for(client.connect(), GoveeBLE.BLE_CONNECT_TIMEOUT)
            reconnected = True
            retry += 1

        if reconnected:
            # Reconnecting drops GATT subscriptions; the keepalive loop restores
            # them via its reconnect callback.
            GoveeBLE._transport_for(client)["resubscribe"] = True
            GoveeBLE._record(client, "reconnected")

        if log_frame:
            _LOGGER.debug("Writing frame: %s", bytes(frame).hex())

        write_begin = time.monotonic()
        try:
            # False = write-without-response (no GATT round trip to wait for)
            await client.write_gatt_char(
                GoveeBLE.BLE_UUID_CONTROL_CHARACTERISTIC, frame, False
            )
        except Exception as err:
            _LOGGER.debug("Write frame failed: %s", err)
            GoveeBLE._record(
                client, "tx_error", frame=bytes(frame).hex(), error=str(err)
            )
            raise

        duration_ms = (time.monotonic() - write_begin) * 1000
        transport = GoveeBLE._transport_for(client)
        transport["last_write"] = time.monotonic()
        transport["last_write_ms"] = duration_ms
        GoveeBLE._record(
            client, "tx", frame=bytes(frame).hex(), ms=round(duration_ms, 1)
        )

    @staticmethod
    def last_write_ms(client: BleakClient) -> float | None:
        """Milliseconds the most recent write took, or None before any write."""
        return GoveeBLE._transport_for(client).get("last_write_ms")

    @staticmethod
    async def create_connection(ble_device, identifier) -> BleakClient:
        """Establish a BLE connection via bleak_retry_connector (the caller
        keeps it alive with ``ensure_connection``)."""
        return await brc.establish_connection(
            BleakClient,
            ble_device,
            identifier,
            max_attempts=GoveeBLE.BLE_HANDLE_RETRY,
        )

    @staticmethod
    async def ensure_connection(client: BleakClient, reconnect_callback=None) -> None:
        """Background keepalive loop: every BLE_KEEPALIVE_INTERVAL, reconnect
        if needed (re-registering notifications) and ping when idle."""

        while True:
            await asyncio.sleep(GoveeBLE.BLE_KEEPALIVE_INTERVAL)

            try:
                if not client.is_connected:
                    _LOGGER.debug(
                        "Device %s disconnected; reconnecting",
                        getattr(client, "address", "device"),
                    )
                    await asyncio.wait_for(
                        client.connect(), GoveeBLE.BLE_CONNECT_TIMEOUT
                    )
                    _LOGGER.debug(
                        "Reconnected %s", getattr(client, "address", "device")
                    )
                    # GATT subscriptions are lost on disconnect; restore them
                    # when the link comes back.
                    GoveeBLE._transport_for(client)["resubscribe"] = True
                    GoveeBLE._record(client, "reconnected")

                # A write may have reconnected the link itself; re-subscribe
                # whenever it came back, whoever restored it.
                if (
                    reconnect_callback is not None
                    and GoveeBLE._transport_for(client).pop("resubscribe", False)
                ):
                    try:
                        await reconnect_callback()
                    except Exception as cb_err:
                        _LOGGER.debug("Reconnect callback failed: %s", cb_err)

                # Skip pings while writes are flowing; a ping could stall a
                # frame mid-send.
                if not GoveeBLE.keepalive_due(client):
                    continue

                await GoveeBLE.send_keepalive_packet(client)
            except Exception as err:
                # Transient failures must not kill the loop, but surface them so
                # unstable connections show up in debug logs.
                _LOGGER.debug("Keepalive loop error: %s", err)
                continue

    @staticmethod
    def sign_payload(data):
        """'Signs' a payload. Not sure what it does."""
        checksum = 0
        for b in data:
            checksum ^= b
        return checksum & 0xFF
