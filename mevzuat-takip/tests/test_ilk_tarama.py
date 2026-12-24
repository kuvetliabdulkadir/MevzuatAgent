"""Çalışan sisteme sonradan eklenen kaynağın ilk taraması, paneldeki "Dene" ile aynı günleri kapsar."""

from datetime import date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from mevzuat import kaynak_yonetimi, pipeline
from mevzuat.db import Calisma, Kayit, init_db
from mevzuat.sources import kaynak_olustur

BUGUN, SIMDI = date(2026, 12, 24), datetime(2026, 12, 24, 9)
AYAR = {"liste_url": "https://kurum.gov.tr/duyurular", "oge": "li", "baslik": "a", "tarih": "span", "icerik": "div"}


def _tara(session) -> set[int]:
    satirlar = "".join(f'<li><a href="/d/{n}">Duyuru başlığı {n}</a><span>{BUGUN - timedelta(days=n):%d.%m.%Y}</span></li>'
                       for n in (0, 3, 7, 12))

    def site(r):
        return httpx.Response(200, html=f"<ul>{satirlar}</ul>" if r.url.path == "/duyurular" else "<div>metin</div>")

    kaynak = kaynak_olustur("yeni", "html", AYAR, "Kurum", [])
    with httpx.Client(transport=httpx.MockTransport(site)) as client:
        c = pipeline.calistir(session, client, [kaynak], [], bugun=BUGUN, simdi=SIMDI)
    assert c.durum == "BASARILI", c.hata
    return {(BUGUN - t).days for t in session.scalars(select(Kayit.yayin_tarihi))}


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(pipeline, "ISTEK_ARASI_BEKLEME", 0)
    monkeypatch.setattr(kaynak_yonetimi, "_dns", lambda host: ["93.184.216.34"])
    e = create_engine("sqlite://")
    init_db(e)
    with Session(e) as s:
        yield s


def test_sonradan_eklenen_kaynak_yedi_gun_geriye_bakar(session):
    assert pipeline.ILK_TARAMA_GUN == kaynak_yonetimi.DENE_GUN
    session.add(Calisma(baslangic=SIMDI - timedelta(days=1), durum="BASARILI", ozet={}))
    session.commit()
    assert {0, 3, 7} <= _tara(session) and 12 not in _tara(session)


def test_ilk_kurulumda_gecmis_taranmaz(session):
    assert _tara(session) == {0}


def test_yanlis_tip_anlasilir_soylenir():
    form = kaynak_yonetimi.KaynakFormu("K", {"api_url": "https://kurum.gov.tr/duyurular"}, [])
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, html="<html></html>"))) as c, \
            pytest.raises(ValueError, match="Düz HTML sayfası"):
        kaynak_yonetimi.dene("wordpress", form, [], set(), client=c, cozumle=lambda h: ["93.184.216.34"])
