"""Gövdesinin bir kısmı resim olduğu halde sadece yazı katmanıyla okunmuş PDF'leri saklı kopyalarından yeniden okur.

Kısa Cumhurbaşkanı kararlarında başlık ve imza yazı, kararın kendisi ince bir resim şerididir. 2026-12-24'e kadar şerit
küçük olduğu için atlanıyordu, metinde sadece başlık ve imza kalıyordu. Arşivde yeni okuma "okuma_duzeltmesi" sürümü olur
(eski sürüm durur, "değişti" kaydı oluşmaz). Siteye istek yok. Tekrar çalıştırılabilir, düzelen belge atlanır.
"""

import logging
from datetime import datetime
from pathlib import Path

import pdfplumber
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from mevzuat import arama, arsiv, arsiv_cekim, kayit_okuma, pdf_okuma, pipeline
from mevzuat.db import ArsivMevzuat, ArsivSurumu, Kayit, KayitOkumasi

log = logging.getLogger(__name__)


def _onarilacak(pdf: Path, sayfalar: list[dict]) -> bool:
    """Yazı katmanıyla okunmuş ve resmi henüz alınmamış bir sayfası var mı."""
    yazili = [int(s["no"]) - 1 for s in sayfalar or [] if s.get("yontem") == "yazi" and not s.get("sekil")]
    if not yazili or not pdf.exists():
        return False
    with pdfplumber.open(str(pdf)) as belge:
        for i in yazili:
            if i < len(belge.pages):
                sayfa = belge.pages[i]
                if pdf_okuma.eksik_resim_var_mi(sayfa):
                    return True
                sayfa.close()
    return False


def _surumu_onar(session: Session, su: ArsivSurumu, konular: list, kok: Path, simdi: datetime) -> str:
    m = session.get(ArsivMevzuat, su.anahtar)
    pdf = kok / su.pdf_yolu
    veri = pdf.read_bytes()
    o, gunluk = arsiv_cekim.Okuma(), arsiv_cekim.Gunluk(None)
    # Dosya adı "<özet>_<ad>": aynı ad verilince aynı dosya kullanılır.
    arsiv_cekim._pdf_ile_oku(kok, su.anahtar, veri, pdf.name.split("_", 1)[-1], o, gunluk)
    if su.kaynak_ozeti != arsiv_cekim.sha("\n".join(o.kaynak_parcalari).encode("utf-8")):
        return "kaynak_farkli"  # başka parçalardan da okunmuş belge, sahte "değişti" sürümü açılmasın
    if any(s["yontem"] == "okunamadi" for s in o.sayfalar):
        return "okunamadi"
    o.site_pdf_yolu, o.site_pdf_turu = su.site_pdf_yolu, su.site_pdf_turu
    sonuc = arsiv_cekim.surum_kaydet(session, None, m, o, kok, simdi, gunluk)
    if sonuc == "ayni":  # yalnız görünüm değişti (yazısız şekil)
        su.gorunum, su.sayfalar, su.arama_metni = o.gorunum, o.sayfalar, o.arama_metni or None
    else:
        session.flush()
        arsiv.dizin_ve_filtre(session, su.anahtar, konular, simdi)
    return sonuc


def _kaydi_onar(session: Session, ko: KayitOkumasi, konular: list, kok: Path, simdi: datetime, agirlik: dict) -> str:
    kayit = session.get(Kayit, ko.kayit_id)
    kayit_okuma.oku_ve_sakla(session, None, kayit, (kok / ko.pdf_yolu).read_bytes(), "pdf", kok, simdi)
    if any(s["yontem"].startswith("ocr") for s in ko.sayfalar):
        kayit.icerik_durumu = "OCR_ILE_OKUNDU"
    pipeline.icerikle_puanla(kayit, konular, agirlik)
    return "rapor_belgesi"


def onar(session: Session, konular: list, kok: Path, simdi: datetime | None = None, en_fazla: int | None = None,
         ilerle=lambda i, t, sayac: None) -> dict:
    """Rapora giren belgeler, sonra arşivin son sürümleri. Her belge ayrı kaydedilir. Sonuç sayaçları döner."""
    simdi = simdi or datetime.now()
    agirlik = arama.kelime_agirliklari(session)
    isler = [(KayitOkumasi, k) for k in session.scalars(
        select(KayitOkumasi.kayit_id).where(KayitOkumasi.pdf_yolu.is_not(None)).order_by(KayitOkumasi.kayit_id.desc()))]
    isler += [(ArsivSurumu, k) for k in session.scalars(
        select(ArsivSurumu.id).join(ArsivMevzuat, and_(ArsivMevzuat.anahtar == ArsivSurumu.anahtar,
                                                       ArsivMevzuat.surum_sayisi == ArsivSurumu.surum_no))
        .where(ArsivSurumu.pdf_yolu.is_not(None), ArsivSurumu.okuma.in_(("pdf_metin", "karisik")))
        .order_by(ArsivSurumu.id.desc()))]
    sayac: dict[str, int] = {}
    onarilan = 0
    for n, (model, k) in enumerate(isler, start=1):
        if en_fazla is not None and onarilan >= en_fazla:
            break
        try:
            satir = session.get(model, k)
            if not _onarilacak(kok / satir.pdf_yolu, satir.sayfalar):
                sonuc = "gerek_yok"
            else:
                onarilan += 1
                sonuc = (_kaydi_onar(session, satir, konular, kok, simdi, agirlik) if model is KayitOkumasi
                         else _surumu_onar(session, satir, konular, kok, simdi))
            session.commit()
        except Exception:
            session.rollback()
            log.exception("Onarılamadı: %s %s", model.__tablename__, k)
            sonuc = "hata"
        session.expunge_all()
        sayac[sonuc] = sayac.get(sonuc, 0) + 1
        ilerle(n, len(isler), sayac)
    return sayac


def gunlukleri_yeniden_oku(session: Session) -> int:
    """Rapora girmemiş, sadece yazı katmanıyla çok kısa okunmuş PDF kayıtları sonraki taramada yeniden indirilip okunur
    ve konulara göre yeniden değerlendirilir (gövdesi okunmadığı için kaçmış olabilir)."""
    kayitlar = session.scalars(select(Kayit).where(
        Kayit.icerik_durumu == "TAMAM", Kayit.rapor_id.is_(None), Kayit.url.like("%.pdf"),
        func.length(Kayit.icerik) < pdf_okuma.SERIT_YAZI_ESIGI,
        Kayit.id.not_in(select(KayitOkumasi.kayit_id)))).all()
    for k in kayitlar:
        k.icerik_durumu = "BEKLIYOR"
    session.commit()
    return len(kayitlar)
