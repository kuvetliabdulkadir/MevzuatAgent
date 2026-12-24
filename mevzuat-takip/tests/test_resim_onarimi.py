"""Gövdesi ince resim şeridi olan PDF sayfası (RG 24.12.2026, karar 12145) ve yazının arasındaki resim."""

from datetime import date, datetime
from pathlib import Path

import pypdfium2
import pytest
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from test_arsiv import METINLI_PDF

from mevzuat import arsiv_cekim, ocr, pdf_okuma, resim_onarimi
from mevzuat.db import ArsivArama, ArsivMevzuat, ArsivSurumu, Calisma, Kayit, KayitOkumasi, init_db

SERIT_PDF = (Path(__file__).parent / "fixtures" / "rg_20261224-17_serit.pdf").read_bytes()
KARAR = ("CUMHURBAŞKANI KARARI\nKarar Sayısı: 12145\n5510 sayılı Sosyal Sigortalar ve Genel Sağlık Sigortası Kanununun geçici "
         "108 inci maddesinin uygulama süresinin 31/12/2027 tarihine kadar uzatılmasına karar verilmiştir.\n23 Aralık 2026")
SIMDI = datetime(2026, 12, 24, 9, 0)


@pytest.fixture
def sahte_ocr(monkeypatch):
    monkeypatch.setattr(ocr, "ocr_kullanilabilir", lambda: True)
    monkeypatch.setattr(ocr, "goruntu_oku", lambda *a, **k: KARAR)


def _oku(tmp_path, veri, **kw):
    yol = tmp_path / "b.pdf"
    yol.write_bytes(veri)
    return pdf_okuma.pdf_oku(yol, tmp_path, "g/b", **kw)


def _resimli_pdf(tmp_path, kutu) -> bytes:
    """Uzun yazılı sayfaya (METINLI_PDF) verilen yere (x, y, en, boy; alttan) resim ekler."""
    belge = pypdfium2.PdfDocument(METINLI_PDF)
    resim = pypdfium2.PdfImage.new(belge)
    resim.set_bitmap(pypdfium2.PdfBitmap.from_pil(Image.new("RGB", (300, 80), "red")))
    x, y, en, boy = kutu
    resim.set_matrix(pypdfium2.PdfMatrix().scale(en, boy).translate(x, y))
    sayfa = belge[0]
    sayfa.insert_obj(resim)
    sayfa.gen_content()
    belge.save(str(tmp_path / "r.pdf"))
    belge.close()
    return (tmp_path / "r.pdf").read_bytes()


def test_govdesi_resim_seridi_olan_karar_okunur(tmp_path, sahte_ocr):
    p = _oku(tmp_path, SERIT_PDF)
    assert "uzatılmasına karar verilmiştir" in p.metin and p.okuma == "ocr"
    assert "yazının bir kısmı resim" in p.sayfalar[0]["uyari"]


def test_serit_ocr_yoksa_sessizce_atlanmaz(tmp_path):
    p = _oku(tmp_path, SERIT_PDF, ocr_acik=False)
    assert p.okuma == "okunamadi" and p.kusurlar and "Karar Sayısı: 12145" in p.metin


def test_yazinin_arasindaki_resim_yerinde_gosterilir(tmp_path, sahte_ocr):
    # Yazı 780'den aşağı 14'er punto iner; resim 8. satırın hizasında, sağda.
    veri = _resimli_pdf(tmp_path, (380, 640, 200, 60))
    p = _oku(tmp_path, veri)
    s = p.sayfalar[0]
    assert s["yontem"] == "yazi" and s["sekil"] == 1 and (tmp_path / "g/b/s1-sekil1.png").exists()
    assert p.gorunum.index("Madde 1 -") < p.gorunum.index("<figure") < p.gorunum.index("Madde 20 -")
    # Resmin yanındaki satırlar ne kaybolur ne iki kez yazılır; resmin yazısı metne girer.
    assert all(p.metin.count(f"Madde {n} -") == 1 for n in range(1, 21))
    assert "uzatılmasına karar verilmiştir" in p.metin


def test_zemin_ve_kucuk_logo_gosterilmez(tmp_path, sahte_ocr):
    for kutu in ((0, 0, 612, 842), (10, 20, 60, 40)):
        p = _oku(tmp_path, _resimli_pdf(tmp_path, kutu))
        assert "<figure" not in p.gorunum and "sekil" not in p.sayfalar[0] and p.okuma == "pdf_metin"


def _eski_oku(monkeypatch, tmp_path):
    """Kural gelmeden önceki okuma: sadece başlık ve imza."""
    with monkeypatch.context() as m:
        m.setattr(pdf_okuma, "buyuk_resimler", lambda *a: [])
        return _oku(tmp_path, SERIT_PDF)


def test_saklanan_belgeler_onarilir(tmp_path, monkeypatch, sahte_ocr):
    kok = tmp_path / "arsiv"
    eski = _eski_oku(monkeypatch, tmp_path)
    assert "uzatılmasına" not in eski.metin and eski.okuma == "pdf_metin"
    e = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    init_db(e)
    ozet = arsiv_cekim.sha(SERIT_PDF)
    with Session(e, expire_on_commit=False) as s:
        c = Calisma(baslangic=SIMDI, durum="TAMAM")
        s.add(c)
        s.flush()
        ortak = dict(kaynak="resmi_gazete", yayin_tarihi=date(2026, 12, 24), baslik="Karar", tur="K", bolum="B", mukerrer=0,
                     kaynakca="RG", eslesmeler={}, is_kollari=[], icerik=eski.metin, icerik_durumu="TAMAM", ilk_gorulme=SIMDI,
                     calisma_id=c.id)
        raporda = Kayit(dis_id="1", url="https://x/1.pdf", ilgili=True, **ortak)
        gunluk = Kayit(dis_id="2", url="https://x/2.pdf", ilgili=False, **ortak)
        s.add_all([raporda, gunluk])
        s.flush()
        s.add(KayitOkumasi(kayit_id=raporda.id, okundu=SIMDI, okuyucu_surumu=2, okuma="pdf_metin", gorunum=eski.gorunum,
                           pdf_yolu=arsiv_cekim.dosya_yaz(kok, "pdf", "rapor.1", "belge.pdf", SERIT_PDF), ekler=[],
                           resimler=[], sayfalar=eski.sayfalar, kusurlar=[]))
        s.add(ArsivMevzuat(anahtar="20.5.12145", tur="CBK", ad="Karar", url="u", bicim="pdf", ilk_gorulme=SIMDI,
                           son_gorulme=SIMDI, durum="TAMAM", surum_sayisi=1))
        s.flush()
        s.add(ArsivSurumu(anahtar="20.5.12145", surum_no=1, cekildi=SIMDI, ozet="x", metin=eski.metin, okuma="pdf_metin",
                          pdf_yolu=arsiv_cekim.dosya_yaz(kok, "pdf", "20.5.12145", "metin.pdf", SERIT_PDF), ekler=[],
                          kaynak_ozeti=arsiv_cekim.sha(ozet.encode()), sayfalar=eski.sayfalar, gorunum=eski.gorunum,
                          site_pdf_yolu="p", site_pdf_turu="asil"))
        s.commit()
        rid, gid = raporda.id, gunluk.id

        assert resim_onarimi.onar(s, [], kok, SIMDI) == {"rapor_belgesi": 1, "okuma_duzeltmesi": 1}
        assert "uzatılmasına" in s.get(Kayit, rid).icerik and s.get(Kayit, rid).icerik_durumu == "OCR_ILE_OKUNDU"
        assert "uzatılmasına" in s.get(KayitOkumasi, rid).gorunum
        surumler = s.scalars(select(ArsivSurumu).order_by(ArsivSurumu.surum_no)).all()
        assert [v.surum_turu for v in surumler] == ["ilk", "okuma_duzeltmesi"]  # eskisi durur, "değişti" açılmaz
        assert "uzatılmasına" not in surumler[0].metin and "uzatılmasına" in surumler[1].metin
        assert surumler[1].pdf_yolu == surumler[0].pdf_yolu and surumler[1].site_pdf_turu == "asil"
        assert "uzatılmasına" in " ".join(s.scalars(select(ArsivArama.ozgun)))
        # İkinci çalıştırma bir şey yapmaz (düzelen arşiv sürümü artık "ocr", hiç bakılmaz).
        assert resim_onarimi.onar(s, [], kok, SIMDI) == {"gerek_yok": 1}
        assert resim_onarimi.gunlukleri_yeniden_oku(s) == 1 and s.get(Kayit, gid).icerik_durumu == "BEKLIYOR"
