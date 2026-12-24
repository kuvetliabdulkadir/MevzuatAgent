"""Tarayıcının vekili: iç ağa bağlantı kurmaz, doğrulanan adrese bağlanır."""

import socket
import threading

import pytest

from mevzuat import http
from mevzuat.sources import vekil
from mevzuat.sources.vekil import guvenli_vekil


def _iste(adres: str, istek: bytes) -> bytes:
    host, port = adres.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(istek)
        cevap = b""
        while parca := s.recv(4096):
            cevap += parca
        return cevap


@pytest.mark.parametrize("istek", [
    b"CONNECT ic.ornek.gov.tr:443 HTTP/1.1\r\n\r\n",
    b"GET http://ic.ornek.gov.tr/ HTTP/1.1\r\nHost: ic.ornek.gov.tr\r\n\r\n",
    b"CONNECT dis.ornek.gov.tr:5432 HTTP/1.1\r\n\r\n",
    b"GET file:///etc/passwd HTTP/1.1\r\n\r\n",
])
def test_ic_ag_ve_baska_port_reddedilir(monkeypatch, istek):
    monkeypatch.setattr(http, "dns_coz", lambda h: ["127.0.0.1"] if h.startswith("ic.") else ["93.184.216.34"])
    monkeypatch.setattr(vekil.socket, "create_connection", _baglanma_yasak(vekil.socket.create_connection))
    with guvenli_vekil() as adres:
        assert _iste(adres, istek).startswith(b"HTTP/1.1 403")


def _baglanma_yasak(asil):
    def baglan(hedef, *a, **k):
        assert hedef[1] not in (80, 443, 5432), "vekil dışarı bağlandı"
        return asil(hedef, *a, **k)
    return baglan


def test_dogrulanan_adrese_baglanir_ve_istegi_iletir(monkeypatch):
    sunucu = socket.create_server(("127.0.0.1", 0))
    gelen = []

    def cevapla():
        s, _ = sunucu.accept()
        gelen.append(s.recv(4096))
        s.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        s.close()
    threading.Thread(target=cevapla, daemon=True).start()
    asil, hedefler = socket.create_connection, []

    def baglan(hedef, *a, **k):
        if hedef[1] == 80:
            hedefler.append(hedef)
            hedef = sunucu.getsockname()
        return asil(hedef, *a, **k)
    monkeypatch.setattr(http, "dns_coz", lambda h: ["93.184.216.34"])
    monkeypatch.setattr(vekil.socket, "create_connection", baglan)
    with guvenli_vekil() as adres:
        cevap = _iste(adres, b"GET http://dis.ornek.gov.tr/a?b=1 HTTP/1.1\r\nHost: dis.ornek.gov.tr\r\nProxy-Connection: keep-alive\r\n\r\n")
    sunucu.close()
    assert cevap.endswith(b"ok") and hedefler == [("93.184.216.34", 80)]
    assert gelen[0].startswith(b"GET /a?b=1 HTTP/1.1") and b"Proxy-" not in gelen[0]
