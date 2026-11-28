import io
import socket
import struct
import threading

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from PIL import Image

from .receipts import process_receipt


def photo(fmt="JPEG", size=(3000, 2000), exif=None, color=(200, 30, 30)):
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    kwargs = {"exif": exif} if exif is not None else {}
    img.save(buf, fmt, **kwargs)
    return buf.getvalue()


def gps_exif(orientation=None):
    exif = Image.Exif()
    exif[0x8825] = {1: "S", 2: (6.0, 12.0, 30.0), 3: "E", 4: (106.0, 49.0, 10.0)}  # GPS: Jakarta
    exif[0x010F] = "PhoneMaker"
    if orientation:
        exif[0x0112] = orientation
    return exif


class ReceiptProcessingTests(SimpleTestCase):
    def process(self, data, name):
        return process_receipt(SimpleUploadedFile(name, data))

    def open(self, content_file):
        return Image.open(io.BytesIO(content_file.read()))

    def test_pdf_kept_as_is(self):
        out = self.process(b"%PDF-1.7\n...", "Hotel Invoice.pdf")
        self.assertEqual((out.name, out.read()), ("Hotel Invoice.pdf", b"%PDF-1.7\n..."))

    def test_large_photo_resized_and_gps_removed(self):
        out = self.process(photo(exif=gps_exif()), "IMG_0042.jpg")
        img = self.open(out)
        self.assertEqual(out.name, "IMG_0042.jpg")
        self.assertEqual(max(img.size), 2000)
        self.assertEqual(len(img.getexif()), 0)             # no GPS, no camera data

    def test_orientation_applied_before_metadata_removed(self):
        out = self.process(photo(size=(400, 200), exif=gps_exif(orientation=6)), "rotated.jpg")
        self.assertEqual(self.open(out).size, (200, 400))  # upright

    def test_heic_converted_to_jpeg(self):
        import pillow_heif  # noqa: F401  (registers the HEIF plugin)
        out = self.process(photo("HEIF", size=(1200, 900)), "IMG_1234.HEIC")
        img = self.open(out)
        self.assertEqual((out.name, img.format, img.size), ("IMG_1234.jpg", "JPEG", (1200, 900)))

    def test_webp_converted_png_kept(self):
        self.assertTrue(self.process(photo("WEBP", size=(300, 300)), "shot.webp").name.endswith(".jpg"))
        out = self.process(photo("PNG", size=(300, 300)), "screenshot.png")
        self.assertEqual((out.name, self.open(out).format), ("screenshot.png", "PNG"))

    def test_rejects_fake_and_unsupported_files(self):
        with self.assertRaisesMessage(ValidationError, "not a valid PDF or image"):
            self.process(b"MZ\x90\x00 this is an exe", "receipt.jpg")
        with self.assertRaisesMessage(ValidationError, "Unsupported file type"):
            self.process(b"%PDF-1.4", "receipt.exe")
        with override_settings(MAX_RECEIPT_SIZE_MB=0):
            with self.assertRaisesMessage(ValidationError, "smaller than 0 MB"):
                self.process(b"%PDF-1.4", "big.pdf")

    def test_rejects_decompression_bomb(self):
        bomb = photo("PNG", size=(10000, 10000), color=(0, 0, 0))   # 100 MP, tiny file
        with self.assertRaisesMessage(ValidationError, "too large"):
            self.process(bomb, "bomb.png")

    def test_unsafe_file_names_are_cleaned(self):
        out = self.process(b"%PDF-1.4", "../../etc/pass wd<script>.pdf")
        self.assertEqual(out.name, "pass wd_script_.pdf")


class FakeClamd(threading.Thread):
    """Minimal clamd INSTREAM server: says FOUND when the data contains EICAR-TEST."""

    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                buf = b""
                while b"\0" not in buf:
                    buf += conn.recv(1)
                data = b""
                while True:
                    (n,) = struct.unpack("!L", self._read(conn, 4))
                    if n == 0:
                        break
                    data += self._read(conn, n)
                verdict = b"stream: Eicar-Test-Signature FOUND\0" if b"EICAR-TEST" in data else b"stream: OK\0"
                conn.sendall(verdict)

    @staticmethod
    def _read(conn, n):
        out = b""
        while len(out) < n:
            out += conn.recv(n - len(out))
        return out


class MalwareScanTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.clamd = FakeClamd()
        cls.clamd.start()

    @classmethod
    def tearDownClass(cls):
        cls.clamd.sock.close()
        super().tearDownClass()

    def test_clean_and_infected(self):
        with override_settings(CLAMAV_HOST="127.0.0.1", CLAMAV_PORT=self.clamd.port):
            process_receipt(SimpleUploadedFile("ok.pdf", b"%PDF-1.4 fine"))
            with self.assertRaisesMessage(ValidationError, "rejected by the virus scanner"):
                process_receipt(SimpleUploadedFile("bad.pdf", b"%PDF-1.4 EICAR-TEST"))

    def test_scanner_down(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            dead_port = s.getsockname()[1]
        with override_settings(CLAMAV_HOST="127.0.0.1", CLAMAV_PORT=dead_port, CLAMAV_FAIL_CLOSED=True):
            with self.assertRaisesMessage(ValidationError, "could not be checked for viruses"):
                process_receipt(SimpleUploadedFile("ok.pdf", b"%PDF-1.4"))
        with override_settings(CLAMAV_HOST="127.0.0.1", CLAMAV_PORT=dead_port, CLAMAV_FAIL_CLOSED=False):
            process_receipt(SimpleUploadedFile("ok.pdf", b"%PDF-1.4"))   # fail open when configured so
