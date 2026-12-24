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


def test_tarihsiz_listede_yalniz_sonradan_eklenen_rapora_girer(session):
    """Listede tarih yoksa ilk taramada duranlar eski sayılır, sonra çıkan duyuru o günün tarihiyle gelir."""
    session.add(Calisma(baslangic=SIMDI - timedelta(days=1), durum="BASARILI", ozet={}))
    session.commit()
    basliklar = ["Eski duyuru bir", "Eski duyuru iki"]

    def site(r):
        liste = "".join(f'<li><a href="/d/{b.replace(" ", "-")}">{b}</a></li>' for b in basliklar)
        return httpx.Response(200, html=f"<ul>{liste}</ul>" if r.url.path == "/duyurular" else f"<div>{'metin ' * 20}</div>")

    kaynak = kaynak_olustur("yeni", "html", {k: AYAR[k] for k in ("liste_url", "oge", "baslik")}, "Kurum", [])
    for gun in (0, 1):
        with httpx.Client(transport=httpx.MockTransport(site)) as client:
            c = pipeline.calistir(session, client, [kaynak], [], bugun=BUGUN + timedelta(days=gun), simdi=SIMDI + timedelta(days=gun))
        assert c.durum == "BASARILI", c.hata
        basliklar.insert(0, "Yeni duyuru")
    kayitlar = {k.baslik: k for k in session.scalars(select(Kayit))}
    assert len(kayitlar) == 3
    assert kayitlar["Eski duyuru bir"].icerik_durumu == "GEREKSIZ"
    assert kayitlar["Yeni duyuru"].icerik_durumu == "TAMAM" and kayitlar["Yeni duyuru"].yayin_tarihi == BUGUN + timedelta(days=1)


def test_guvenlik_uyarisi_duyuru_metni_sanilmaz(monkeypatch):
    monkeypatch.setattr(kaynak_yonetimi, "_dns", lambda host: ["93.184.216.34"])
    kaynak = kaynak_olustur("yeni", "html", AYAR, "Kurum", [])
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, html="<div>Access Denied. Attack ID: 7</div>"))) as c, \
            pytest.raises(ValueError, match="engelledi"):
        kaynak.icerik(c, "x", "https://kurum.gov.tr/d/1")
