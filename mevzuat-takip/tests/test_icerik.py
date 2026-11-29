import pytest
from pathlib import Path

from mevzuat.icerik import belge_icerigi, html_coz

FIXTURES = Path(__file__).parent / "fixtures"


def test_cp1254_htm_dogru_cozulur():
    veri = (FIXTURES / "rg_20261001-1-1_cp1254.htm").read_bytes()
    # Header'da charset yok (RG'de olduğu gibi); <meta>'dan okunmalı.
    metin = html_coz(veri, header_charset=None)
    assert "Ticaret Bakanlığından" in metin
    assert "�" not in metin


def test_htm_metni_cikarilir():
    veri = (FIXTURES / "rg_20261001-1-1_cp1254.htm").read_bytes()
    icerik = belge_icerigi(veri, "text/html")
    assert "Taşınmaz Ticareti" in icerik.metin
    assert "MADDE 1" in icerik.metin
    assert not icerik.ocr_gerekli


def test_taranmis_pdf_ocr_gerekli_isaretlenir():
    veri = (FIXTURES / "rg_20261001-3-2_taranmis.pdf").read_bytes()
    icerik = belge_icerigi(veri, "application/pdf")
    assert icerik.ocr_gerekli
    assert "11821" in icerik.metin  # başlık kısmı metin olarak var


def test_govdesi_gorsel_pdf_ocr_gerekli_isaretlenir():
    # Her sayfada başlık metni var (sayfa eşiğini geçer) ama kararın gövdesi görüntü.
    veri = (FIXTURES / "rg_20261001-3-3_govde_gorsel.pdf").read_bytes()
    icerik = belge_icerigi(veri, "application/pdf")
    assert icerik.ocr_gerekli
    assert "MADDE" not in icerik.metin


KARISIK = FIXTURES / "rg_20260918-8_karisik.pdf"  # 6 sayfa: metin + 3. ve 4. sayfa görüntü


def test_karisik_pdf_ocr_yoksa_eksik_isaretlenir():
    icerik = belge_icerigi(KARISIK.read_bytes(), "application/pdf")
    assert icerik.ocr_gerekli and not icerik.ocr_ile
    # Bu PDF'in yazı katmanı "(cid:N)" çöpü (font haritası yok), çöp metin olarak saklanmaz.
    assert "(cid:" not in icerik.metin


def test_bozuk_font_yazisi_cop_sayilir():
    # Günlük tarama arşivin PDF okuyucusunu kullanır: (cid:N) yazı katmanı "bozuk font", sayfa OCR'a gider.
    from mevzuat.pdf_okuma import yazi_sorunu

    assert yazi_sorunu("(cid:5)(cid:7)(cid:25)(cid:10)(cid:21) MADDE 1 – Bu Karar yayımı tarihinde yürürlüğe girer.", 0) \
        == "bozuk font"
    assert yazi_sorunu("MADDE 1 – Bu Karar yayımı tarihinde yürürlüğe girer. Bu Kararı Cumhurbaşkanı yürütür.", 0) is None


@pytest.mark.ocr
def test_karisik_pdf_sadece_gorsel_sayfalar_ocrlanir(monkeypatch):
    from mevzuat import ocr

    from conftest import turkce_ocr_var

    if not turkce_ocr_var():
        pytest.skip("Tesseract + Türkçe dil dosyası yok (MEVZUAT_TESSDATA ayarlı mı?)")
    istenen = []
    gercek = ocr.goruntu_oku

    def kaydet(goruntu, *a, **kw):
        istenen.append(goruntu.name)
        return gercek(goruntu, *a, **kw)

    monkeypatch.setattr(ocr, "goruntu_oku", kaydet)
    oncesi = belge_icerigi(KARISIK.read_bytes(), "application/pdf")
    assert len(istenen) == 6  # yazı katmanı çöp olduğu için her sayfa okunur
    assert oncesi.ocr_ile and not oncesi.ocr_gerekli


def test_ocr_sayfa_siniri(monkeypatch):
    """Çok sayfalı taranmış belgede OCR ilk N sayfayla sınırlanır ve bu metinde açıkça yazar
    (02.10.2026: 219 sayfalık SGK tebliği tek başına raporu ~20 dk geciktiriyordu)."""
    from mevzuat import icerik as icerik_modulu
    from mevzuat import ocr

    istenen = []

    def sahte_ocr(goruntu, *a, **kw):
        no = int(goruntu.stem)
        istenen.append(no)
        return f"sayfa {no + 1} metni. Bu sayfada okunan karar metni yer almaktadır ve yürürlüğe girer."

    monkeypatch.setattr(ocr, "ocr_kullanilabilir", lambda: True)
    monkeypatch.setattr(ocr, "goruntu_oku", sahte_ocr)
    veri = (FIXTURES / "rg_20261001-3-2_taranmis.pdf").read_bytes()  # 2 sayfa, tamamı görüntü

    sonuc = icerik_modulu.pdf_metni(veri, en_fazla_ocr=1)
    assert istenen == [0]
    assert sonuc.ocr_ile and "sayfa 1 metni" in sonuc.metin and "sayfa 2" not in sonuc.metin
    assert "Belge 2 sayfa; otomatik okuma ilk 1 taranmış sayfayla sınırlandı" in sonuc.metin
