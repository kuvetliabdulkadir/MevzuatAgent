"""Tarayıcının internete çıktığı yerel vekil. Chromium'un her isteği (sayfanın betikleri, yönlendirmeler dahil) buradan
geçer; adres bir kez çözülür, iç ağdaysa reddedilir ve bağlantı tam o doğrulanmış IP'ye kurulur. http.SsrfKoruyanTransport
ile aynı koruma: ele geçirilmiş bir site tarayıcıyı şirket iç ağına ya da veritabanına yönlendiremez."""

import socket
import socketserver
import threading
from contextlib import contextmanager
from urllib.parse import urlsplit

import httpx

from mevzuat import http

BAGLANTI_ZAMAN_ASIMI = 15.0
BOS_ZAMAN_ASIMI = 60.0
BASLIK_EN_FAZLA = 64 * 1024


def _baglan(host: str, port: int) -> socket.socket:
    if port not in (80, 443):
        raise http.GuvensizAdres(f"port {port}")
    ipler = http.dns_coz(host)
    if not ipler or not all(http.ip_disa_acik_mi(ip) for ip in ipler):
        raise http.GuvensizAdres(host)
    hata: OSError | None = None
    for ip in ipler:
        try:
            return socket.create_connection((ip, port), timeout=BAGLANTI_ZAMAN_ASIMI)
        except OSError as e:
            hata = e
    raise hata


def _akit(kaynak: socket.socket, hedef: socket.socket) -> None:
    try:
        while veri := kaynak.recv(65536):
            hedef.sendall(veri)
    except OSError:
        pass
    finally:
        for s in (kaynak, hedef):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class _Istek(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(BOS_ZAMAN_ASIMI)
        veri = b""
        try:
            while b"\r\n\r\n" not in veri:
                parca = self.request.recv(8192)
                if not parca or len(veri) > BASLIK_EN_FAZLA:
                    return
                veri += parca
            bas, _, govde = veri.partition(b"\r\n\r\n")
            ilk, *basliklar = bas.split(b"\r\n")
            yontem, hedef, surum = ilk.decode("latin-1").split(" ", 2)
            if yontem == "CONNECT":
                host, _, port = hedef.rpartition(":")
                uzak = _baglan(host.strip("[]"), int(port))
                self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                if govde:
                    uzak.sendall(govde)
            else:
                adres = urlsplit(hedef)
                if adres.scheme != "http" or not adres.hostname:
                    raise ValueError(hedef)
                uzak = _baglan(adres.hostname, adres.port or 80)
                # Bağlantı bu isteğe özel: sonraki istek başka siteye gidebilir, o yeniden kontrol edilsin.
                kalan = [b for b in basliklar if not b.lower().startswith((b"connection:", b"proxy-"))]
                yol = (adres.path or "/") + (f"?{adres.query}" if adres.query else "")
                uzak.sendall(b"\r\n".join([f"{yontem} {yol} {surum}".encode("latin-1"), *kalan, b"Connection: close"])
                             + b"\r\n\r\n" + govde)
        except (OSError, ValueError, httpx.HTTPError):
            try:
                self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            return
        uzak.settimeout(BOS_ZAMAN_ASIMI)
        with uzak:
            karsi = threading.Thread(target=_akit, args=(self.request, uzak), daemon=True)
            karsi.start()
            _akit(uzak, self.request)
            karsi.join(timeout=5)


class _Sunucu(socketserver.ThreadingTCPServer):
    daemon_threads = True
    block_on_close = False


@contextmanager
def guvenli_vekil():
    """Vekili açar, adresini verir ("http://127.0.0.1:41234"), çıkınca kapatır."""
    with _Sunucu(("127.0.0.1", 0), _Istek) as sunucu:
        threading.Thread(target=sunucu.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{sunucu.server_address[1]}"
        finally:
            sunucu.shutdown()
