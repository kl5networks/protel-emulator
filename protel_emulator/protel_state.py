"""Private, atomic external-chip checkpoints; never serialize CPU or ROM state.

Each phone/ROM pair owns one fixed-size bundle. A truncated or changed bundle
must fail before replacing a working machine, rather than silently booting a
blank phone. EEPROM images contain only completed programming cycles.
"""

import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import RLock

from .protel_devices import X28C256, X28C256_SIZE
from .protel_nvram import HM628128, HM628128_SIZE


MAGIC = b'KL5-CHIPS-1\n'
PAYLOAD_SIZE = HM628128_SIZE + 2 * X28C256_SIZE
BUNDLE_SIZE = len(MAGIC) + 128 + PAYLOAD_SIZE


class BoardStateError(ValueError):
    pass


def chip_images(machine):
    devices = machine.memory.devices
    return (devices.sram.image(), *devices.eeprom_images())


def restore_chips(machine, images, retain_sram=True):
    """Restore chips into fresh peripherals without restoring electrical bindings."""
    sram, e0, e1 = images
    devices = machine.memory.devices
    if retain_sram:
        devices.sram = HM628128(data=sram, trace=machine.trace)
    devices.eeprom0 = X28C256(data=e0, trace=machine.trace)
    devices.eeprom1 = X28C256(data=e1, trace=machine.trace)


class BoardStateStore:
    def __init__(self, root):
        self.root = Path(root)
        self.lock = RLock()

    def path(self, phone_id, rom_sha256):
        if int(phone_id) < 1 or not re.fullmatch(r'[0-9a-f]{64}', rom_sha256):
            raise BoardStateError('invalid phone/ROM checkpoint identity')
        return self.root / str(int(phone_id)) / (rom_sha256 + '.bin')

    @staticmethod
    def bundle(rom_sha256, images):
        lengths = (HM628128_SIZE, X28C256_SIZE, X28C256_SIZE)
        if len(images) != 3 or any(len(x) != n for x, n in zip(images, lengths)):
            raise BoardStateError('invalid external chip image sizes')
        payload = b''.join(images)
        return MAGIC + rom_sha256.encode('ascii') + hashlib.sha256(payload).hexdigest().encode('ascii') + payload

    def load(self, phone_id, rom_sha256):
        path = self.path(phone_id, rom_sha256)
        try:
            with self.lock:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size != BUNDLE_SIZE:
                        raise BoardStateError('saved chip state has an invalid size')
                    raw = stream.read(BUNDLE_SIZE + 1)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise BoardStateError('cannot read private chip state') from exc
        start = len(MAGIC)
        payload = raw[start + 128:]
        if (len(raw) != BUNDLE_SIZE or raw[:start] != MAGIC
                or raw[start:start + 64] != rom_sha256.encode('ascii')
                or raw[start + 64:start + 128] != hashlib.sha256(payload).hexdigest().encode('ascii')):
            raise BoardStateError('saved chip state failed integrity validation')
        return (payload[:HM628128_SIZE],
                payload[HM628128_SIZE:HM628128_SIZE + X28C256_SIZE],
                payload[HM628128_SIZE + X28C256_SIZE:])

    def save(self, phone_id, rom_sha256, bundle):
        path = self.path(phone_id, rom_sha256)
        temporary = None
        try:
            with self.lock:
                self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(self.root, 0o700)
                path.parent.mkdir(exist_ok=True, mode=0o700)
                os.chmod(path.parent, 0o700)
                fd, temporary = tempfile.mkstemp(prefix='.chips-', dir=path.parent)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(bundle)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                temporary = None
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except OSError as exc:
            raise BoardStateError('cannot save private chip state') from exc
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
