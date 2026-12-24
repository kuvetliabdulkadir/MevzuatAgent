"""Günlük taramada OCR sınırıyla yarım okunan uzun belgenin arka planda tamamlanması."""

from datetime import date, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from mevzuat import icerik, kayit_okuma, ocr, yarim_okuma
from mevzuat.db import Calisma, Kayit, KayitOkumasi, Rapor, init_db
from mevzuat.filtre import Konu

IKI_SAYFA = (Path(__file__).parent / "fixtures" / "rg_20261001-3-2_taranmis.pdf").read_bytes()  # tamamı görüntü
SIMDI = datetime(2026, 12, 24, 13, 0)
ALTIN = "MADDE 2 – Kuyumcular altın ve kıymetli maden alım satımını bu Tebliğe göre yapar. "
KONULAR = [Konu("Kuyum", ("kuyumcu", "kıymetli maden", "altın"))]


@pytest.fixture
def session(monkeypatch, tmp_path):
    # Konu kelimeleri sadece ikinci sayfada.
    monkeypatch.setattr(ocr, "ocr_kullanilabilir", lambda: True)
    monkeypatch.setattr(ocr, "goruntu_oku", lambda g, *a, **k: ALTIN * 8 if int(g.stem) == 1 else
                        "MADDE 1 – Bu sayfada okunan karar metni yer almaktadır ve yürürlüğe girer.")
    monkeypatch.setattr("mevzuat.arsiv.arsiv_klasoru", lambda: tmp_path)
    monkeypatch.setattr(yarim_okuma, "AG_BEKLEME", 0)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    init_db(engine)
    with Session(engine) as s:
        yield s


class Kaynak:
    ad = "kurum"

    def __init__(self, hata=0):
        self.hata = hata

    def icerik(self, client, dis_id, url):
        if self.hata:
            self.hata -= 1
            raise httpx.ConnectError("anlık")
        return icerik.belge_icerigi(IKI_SAYFA, "application/pdf")


def _kayit(s, **alan) -> Kayit:
    c = Calisma(baslangic=SIMDI, durum="BASARILI", ozet={})
    s.add(c)
    s.flush()
    k = Kayit(**{**dict(kaynak="kurum", dis_id="1", yayin_tarihi=date(2026, 12, 24), baslik="Uzun belge", tur="Tebliğ",
                        bolum="", url="https://kurum.gov.tr/1.pdf", kaynakca="Kurum", ilgili=False, eslesmeler={},
                        is_kollari=[], ilk_gorulme=SIMDI, calisma_id=c.id, icerik_durumu="OCR_ILE_OKUNDU",
                        icerik=icerik.pdf_metni(IKI_SAYFA, 1).metin), **alan})
    s.add(k)
    s.commit()
    return k


def _tamamla(s, tmp_path, kaynak):
    return yarim_okuma.tamamla(s, None, [kaynak], KONULAR, tmp_path, SIMDI)


def test_okunmayan_sayfadaki_konu_bulunur_ve_kayit_ilgili_olur(session, tmp_path):
    kid = _kayit(session).id
    assert yarim_okuma.gerekli_mi(session)
    assert _tamamla(session, tmp_path, Kaynak(hata=1)) == {"ilgili": 1}  # anlık ağ hatası yeniden denenir
    k = session.get(Kayit, kid)
    assert k.ilgili and "Kuyum" in k.eslesmeler and k.rapor_id is None and "Kuyumcular" in k.icerik
    assert len(session.get(KayitOkumasi, kid).sayfalar) == 2
    assert not yarim_okuma.gerekli_mi(session)


@pytest.mark.parametrize("durum, konu_eklenir", [("ONAY_BEKLIYOR", True), ("GONDERILDI", False)])
def test_rapordaki_belge_sakli_pdften_tamamlanir(session, tmp_path, durum, konu_eklenir):
    r = Rapor(durum=durum, konu="x", alicilar=[],
              kayit_sayisi=1, olusturuldu=SIMDI)
    session.add(r)
    session.flush()
    k = _kayit(session, ilgili=True, eslesmeler={"Vergi": ["vergi"]}, rapor_id=r.id)
    kayit_okuma.oku_ve_sakla(session, None, k, IKI_SAYFA, "pdf", tmp_path, SIMDI, None, 1)
    session.commit()
    assert "sayfa; otomatik" not in k.icerik and yarim_okuma.gerekli_mi(session)  # iz sadece kusur notunda
    kid = k.id
    assert yarim_okuma.tamamla(session, None, [], KONULAR, tmp_path, SIMDI) == {"ilgili": 1}  # siteye gidilmez
    k = session.get(Kayit, kid)
    assert "Kuyumcular" in k.icerik and ("Kuyum" in k.eslesmeler) is konu_eklenir
    assert not session.get(KayitOkumasi, kid).kusurlar and not yarim_okuma.gerekli_mi(session)


def test_okunamayan_belge_sonsuza_dek_denenmez(session, tmp_path):
    kid = _kayit(session).id
    assert _tamamla(session, tmp_path, Kaynak(hata=99)) == {"olmadi": 1}
    assert "belgenin tamamı okunamadı, ilk 1" in session.get(Kayit, kid).icerik
    assert not yarim_okuma.gerekli_mi(session)
    assert icerik._ocr_siniri.get() == icerik.OCR_SAYFA_SINIRI
