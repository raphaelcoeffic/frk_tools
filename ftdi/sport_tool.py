#!/usr/bin/env python3
"""S.Port bootloader host tool (STM32F1 receivers, used on X8R and R168).

Speaks the 8-byte S.Port frame protocol over a serial port (use an FT232R
with TXD+RXD inversion enabled in its EEPROM and the single-wire diode
mod), uploads .frk images word by word as the bootloader requests them, and
captures FDMP flash-dump rounds.

Commands:
  probe               spam REQ_POWERUP until the bootloader answers
                      (power-cycle the receiver while it runs)
  flash <file.frk>    upload a .frk/.frsk image (dumper or original firmware);
                      power-cycle the receiver when told
  capture <out.bin>   capture FDMP dump rounds, verify CRC-32; two agreeing
                      rounds required

Only the Python standard library is used (termios/select for the port).
"""

import argparse
import os
import select
import struct
import sys
import termios
import time
import zlib

FRAME_START = 0x7E
ID_HOST = 0xFF        # frames we send
ID_DEVICE = 0x5E       # frames the bootloader sends
FRAME_TYPE = 0x50

# host -> device
REQ_POWERUP = 0x00
REQ_VERSION = 0x01
CMD_DOWNLOAD = 0x03
DATA_WORD = 0x04
DATA_EOF = 0x05
# device -> host
ACK_POWERUP = 0x80
ACK_VERSION = 0x81
REQ_DATA_ADDR = 0x82
END_DOWNLOAD = 0x83

POWERUP_INTERVAL = 0.05   # seconds between REQ_POWERUP frames
REQUEST_TIMEOUT = 0.50    # bootloader pauses ~51 ms at each 2048-byte
                          # boundary while it erases + programs; be generous
RESEND_AFTER = 0.08       # re-send our last DATA_WORD if no request shows up
HANDSHAKE_TIMEOUT = 120.0 # total time to wait for a power-cycle
CAPTURE_TIMEOUT = 6.0     # max silence while capturing


def crc16_xmodem(data):
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def stuff(payload):
    out = bytearray()
    for b in payload:
        if b in (0x7E, 0x7D):
            out.append(0x7D)
            out.append(b ^ 0x20)
        else:
            out.append(b)
    return bytes(out)


def build_frame(cmd, arg=0, seq=0):
    """Host -> device frame; checksum carries the LOW byte of the CRC."""
    payload = (bytes([FRAME_TYPE, cmd]) + struct.pack('<I', arg) +
               bytes([seq, 0]))
    crc = crc16_xmodem(payload[:7])
    return bytes([FRAME_START, ID_HOST]) + stuff(payload[:7] + bytes([crc & 0xFF]))


class FrameParser:
    """Incremental parser for device frames; echoed host frames are skipped."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf += data
        frames = []
        while True:
            f = self._next_frame()
            if f is None:
                break
            frames.append(f)
        return frames

    def _next_frame(self):
        while True:
            start = self.buf.find(bytes([FRAME_START, ID_DEVICE]))
            if start < 0:
                del self.buf[:-1]      # keep a possible start byte
                return None

            payload = bytearray()
            i = start + 2
            aborted = -1
            while len(payload) < 8:
                if i >= len(self.buf):
                    del self.buf[:start]   # incomplete; wait for more
                    return None
                b = self.buf[i]
                if b == FRAME_START:
                    aborted = i            # 0x7E aborts; may start next frame
                    break
                i += 1
                if b == 0x7D:
                    if i >= len(self.buf):
                        del self.buf[:start]
                        return None
                    b = self.buf[i] ^ 0x20
                    i += 1
                payload.append(b)

            if aborted >= 0:
                del self.buf[:aborted]     # keep the 0x7E, rescan from it
                continue
            del self.buf[:i]                # frame fully consumed

            crc = crc16_xmodem(payload[:7])
            if (crc >> 8) != payload[7] or payload[0] != FRAME_TYPE:
                continue                   # bad frame; resync after it
            return payload


class PortLost(Exception):
    """The USB adapter disappeared (cable pulled)."""


def open_port(dev, baud, wait=90.0):
    """Open the serial port, waiting for the device node to (re)appear.
    Falls back to any other ttyUSB/ttyACM node if the requested one is gone
    (the FTDI re-enumerates on a different number after being replugged)."""
    import glob
    deadline = time.monotonic() + wait
    while True:
        node = dev if os.path.exists(dev) else None
        if node is None:
            nodes = sorted(glob.glob('/dev/ttyUSB*') + glob.glob('/dev/ttyACM*'))
            node = nodes[0] if nodes else None
        if node is not None:
            try:
                return Port(node, baud)
            except OSError:
                pass
        if time.monotonic() > deadline:
            raise SystemExit("no serial adapter found (looked for %s)" % dev)
        time.sleep(0.5)


class Port:
    def __init__(self, dev, baud=57600):
        self.fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        attrs = termios.tcgetattr(self.fd)
        speed = getattr(termios, 'B%d' % baud)
        attrs[0] &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK |
                      termios.ISTRIP | termios.INLCR | termios.IGNCR |
                      termios.ICRNL | termios.IXON)
        attrs[1] &= ~termios.OPOST
        attrs[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON |
                      termios.ISIG | termios.IEXTEN)
        attrs[2] &= ~(termios.CSIZE | termios.PARENB | termios.CSTOPB)
        attrs[2] |= termios.CS8 | termios.CLOCAL | termios.CREAD
        attrs[4] = speed
        attrs[5] = speed
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)

    def write(self, data):
        try:
            os.write(self.fd, data)
        except OSError:
            raise PortLost()

    def read(self, timeout):
        """Blocking read with timeout; returns whatever arrived (b'' if none)."""
        end = time.monotonic() + timeout
        acc = bytearray()
        while True:
            remain = end - time.monotonic()
            if remain <= 0:
                return bytes(acc)
            try:
                r, _, _ = select.select([self.fd], [], [], remain)
                if r:
                    acc += os.read(self.fd, 4096)
            except OSError:
                raise PortLost()
            if len(acc) >= 4096:
                return bytes(acc)

    def close(self):
        try:
            termios.tcflush(self.fd, termios.TCIOFLUSH)
            os.close(self.fd)
        except (OSError, termios.error):
            pass


def drain_frames(port, parser, duration):
    """Collect device frames for `duration` seconds."""
    out = []
    end = time.monotonic() + duration
    while time.monotonic() < end:
        out += parser.feed(port.read(end - time.monotonic()))
    return out


def handshake(port, parser):
    """REQ_POWERUP spam -> ACK_POWERUP -> REQ_VERSION -> ACK_VERSION.

    The bootloader answers each ACK exactly once, so opportunistically
    advance on whichever ACK we see (in case we miss one). The receiver
    must be power-cycled while this runs.
    """
    print("Power-cycle the receiver NOW (or plug it in)...", end='', flush=True)
    stage = 0                     # 0: want ACK_POWERUP, 1: want ACK_VERSION
    deadline = time.monotonic() + HANDSHAKE_TIMEOUT
    next_send = 0.0
    stage1_since = None
    while stage < 2:
        if time.monotonic() > deadline:
            raise SystemExit("\nno bootloader answered - check wiring, "
                              "inversion and power")
        # if the receiver reboots while we wait for ACK_VERSION, our
        # REQ_VERSION spam makes its bootloader jump to the app; fall back
        # to REQ_POWERUP so the next boot window is caught again
        if stage == 1 and time.monotonic() - stage1_since > 5.0:
            print("[retry]", end='', flush=True)
            stage = 0
            stage1_since = None
            next_send = 0.0
        if time.monotonic() >= next_send:
            port.write(build_frame(REQ_POWERUP if stage == 0 else REQ_VERSION))
            next_send = time.monotonic() + POWERUP_INTERVAL
        for f in drain_frames(port, parser, POWERUP_INTERVAL):
            if f[1] == ACK_POWERUP and stage == 0:
                stage = 1
                stage1_since = time.monotonic()
                print(" ACK_POWERUP", end='', flush=True)
                next_send = 0.0
            elif f[1] == ACK_VERSION and stage <= 1:
                stage = 2
                print(" ACK_VERSION (%s)" % f[2:6].hex())
    return


def wait_request(port, parser, resend_frame):
    """Wait for the next REQ_DATA_ADDR; re-send our last word while waiting
    (a sequence mismatch makes the bootloader repeat its current request)."""
    deadline = time.monotonic() + REQUEST_TIMEOUT
    next_resend = time.monotonic() + RESEND_AFTER
    while True:
        remain = deadline - time.monotonic()
        if remain <= 0:
            return None
        for f in drain_frames(port, parser, min(remain, 0.02)):
            if f[1] == REQ_DATA_ADDR:
                return f
        if resend_frame and time.monotonic() >= next_resend:
            port.write(resend_frame)
            next_resend = time.monotonic() + RESEND_AFTER


def upload(port, parser, image):
    port.write(build_frame(CMD_DOWNLOAD))
    f = wait_request(port, parser, None)
    if f is None:
        raise SystemExit("no REQ_DATA_ADDR after CMD_DOWNLOAD")

    offset = 0
    resend = None
    while True:
        req_off = struct.unpack('<I', f[2:6])[0]
        if req_off == len(image):
            port.write(build_frame(DATA_EOF))
            print("\nDATA_EOF sent")
            break
        if req_off > offset:
            raise SystemExit("bootloader requested offset %d, we are at %d"
                             % (req_off, offset))
        offset = req_off        # rewind if it repeated a request
        word = image[offset:offset + 4]
        if len(word) < 4:
            raise SystemExit("image not a multiple of 4 bytes at offset %d"
                             % offset)
        resend = build_frame(DATA_WORD, struct.unpack('<I', word)[0],
                             offset & 0xFF)
        port.write(resend)
        offset += 4
        print("\ruploading: %d/%d" % (offset, len(image)), end='', flush=True)
        f = wait_request(port, parser, resend)
        if f is None:
            raise SystemExit("bootloader stopped requesting (aborted); "
                             "power-cycle and re-run")

    end = time.monotonic() + 3.0
    while time.monotonic() < end:
        for g in drain_frames(port, parser, 0.1):
            if g[1] == END_DOWNLOAD:
                print("END_DOWNLOAD - upload complete")
                return
    raise SystemExit("no END_DOWNLOAD after DATA_EOF")


def cmd_flash(port, parser, path):
    with open(path, 'rb') as fh:
        image = fh.read()
    if image[:4] == b'FRSK':       # 16-byte .frsk header, not sent
        image = image[16:]
    if len(image) % 2048:
        print("WARNING: image is not a multiple of 2048 bytes; the trailing "
              "bytes are transferred but discarded by the bootloader",
              file=sys.stderr)
    handshake(port, parser)
    upload(port, parser, image)
    print("Power-cycle the receiver now to start what was flashed.")


def cmd_probe(port, parser):
    handshake(port, parser)
    print("Bootloader answered - wiring, diode and inversion all work.")


def cmd_capture(port, parser, path):
    print("Capturing FDMP rounds (the dumper must already be running)...")
    rounds = {}        # (start, length) -> payload
    confirmations = {}
    buf = bytearray()
    idle_deadline = time.monotonic() + CAPTURE_TIMEOUT
    while True:
        data = port.read(0.1)
        if data:
            idle_deadline = time.monotonic() + CAPTURE_TIMEOUT
        buf += data
        while True:
            i = buf.find(b'FDMP')
            if i < 0:
                del buf[:-4]                  # keep a split-magic tail
                break
            if len(buf) < i + 12:
                break                         # partial header: wait
            start, length = struct.unpack_from('<II', buf, i + 4)
            if length > 0x20000:
                del buf[:i + 4]               # nonsense length: rescan
                continue
            if len(buf) < i + 12 + length + 4:
                break                         # partial round: wait for more
            payload = bytes(buf[i + 12:i + 12 + length])
            crc, = struct.unpack_from('<I', buf, i + 12 + length)
            del buf[:i + 12 + length + 4]
            if zlib.crc32(payload) & 0xFFFFFFFF != crc:
                print("round with bad CRC, skipped", flush=True)
                continue
            key = (start, length)
            if key not in rounds:
                rounds[key] = payload
                confirmations[key] = 1
                print("round 1 received (0x%08X + 0x%X)" % (start, length),
                      flush=True)
            elif rounds[key] == payload:
                confirmations[key] += 1
                print("round %d agrees (0x%08X + 0x%X)" %
                      (confirmations[key], start, length), flush=True)
            else:
                raise SystemExit("two rounds of the same range DISAGREE")
        if any(c >= 2 for c in confirmations.values()):
            break
        if time.monotonic() > idle_deadline:
            raise SystemExit("no valid FDMP round captured - is the dumper "
                             "running? (power-cycle the receiver)")
    (start, length), payload = next(
        (k, v) for k, v in rounds.items() if confirmations[k] >= 2)
    with open(path, 'wb') as fh:
        fh.write(payload)
    print("Wrote %d bytes (flash 0x%08X..0x%08X) to %s" %
          (length, start, start + length - 1, path))


def main():
    ap = argparse.ArgumentParser(
        description='S.Port bootloader host tool')
    ap.add_argument('--port', default='/dev/ttyUSB0')
    ap.add_argument('--baud', type=int, default=57600)
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('probe')
    p = sub.add_parser('flash')
    p.add_argument('file')
    p = sub.add_parser('capture')
    p.add_argument('file')
    args = ap.parse_args()

    port = open_port(args.port, args.baud)
    try:
        for attempt in range(10):
            parser = FrameParser()
            try:
                if args.cmd == 'probe':
                    cmd_probe(port, parser)
                elif args.cmd == 'flash':
                    cmd_flash(port, parser, args.file)
                else:
                    cmd_capture(port, parser, args.file)
                break
            except PortLost:
                print("\nUSB adapter vanished (cable pulled?) - waiting for "
                      "it to come back...")
                port = open_port(args.port, args.baud)
                print("adapter is back; if this was your power-cycle: the "
                      "receiver came up with it and its boot window is "
                      "already closed - power-cycle the RECEIVER on its "
                      "own now")
    except KeyboardInterrupt:
        print("\naborted")
    finally:
        port.close()


if __name__ == '__main__':
    main()
