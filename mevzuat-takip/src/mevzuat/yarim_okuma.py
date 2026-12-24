"""Günlük taramada OCR sınırı (icerik.OCR_SAYFA_SINIRI) yüzünden yarım okunan uzun belgelerin tamamını okur.

Tarama ilk sayfalarla yetinir ki rapor gecikmesin. Kalan sayfalar burada, taramadan ayrı arka plan sürecinde okunur
(arsiv-filtre komutu, zamanlayıcı başlatır). Metin tamamlanınca kayıt konulara göre yeniden değerlendirilir; ilgili
çıkan ve henüz rapora girmemiş kayıt sonraki rapora girer. Kaynaktan bağımsızdır.
"""

import logging
import time
from datetime import datetime
from pathlib import Path

import httpx
from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import Session

from mevzuat import arama, icerik, kayit_okuma, pipeline
from mevzuat.arsiv import Istemci
from mevzuat.db import Kayit, KayitOkumasi, Rapor

log = logging.getLogger(__name__)

# Sınırlı okumanın metinde ve kusur notlarında bıraktığı iz. Okunamayan belgede OLMADI ile değişir, sonsuza dek denenmez.
ISARET = "otomatik okuma ilk"
OLMADI = "belgenin tamamı okunamadı, ilk"
AG_DENEMESI, AG_BEKLEME = 3, 30  # anlık bağlantı hatası (sn)


def _yarim_olanlar():
    return (select(Kayit.id).outerjoin(KayitOkumasi, KayitOkumasi.kayit_id == Kayit.id)
            .where(or_(Kayit.icerik.contains(f"sayfa; {ISARET}"),
                       cast(KayitOkumasi.kusurlar, String).contains(ISARET)))
            .order_by(Kayit.ilgili.desc(), Kayit.id.desc()))


def gerekli_mi(session: Session) -> bool:
    return session.scalar(_yarim_olanlar().limit(1)) is not None


def _indir_oku(client: httpx.Client, kaynak, dis_id: str, url: str) -> icerik.Icerik:
    for deneme in range(1, AG_DENEMESI + 1):
        try:
            with icerik.sinirsiz_ocr():
                return kaynak.icerik(client, dis_id, url)
        except httpx.TransportError:
            if deneme == AG_DENEMESI:
                raise
            time.sleep(AG_BEKLEME)


def _tamamla(session: Session, client: httpx.Client, kayit_id: int, kaynaklar: dict, konular: list, kok: Path,
             simdi: datetime, agirlik: dict) -> str:
    kayit, ko = session.get(Kayit, kayit_id), session.get(KayitOkumasi, kayit_id)
    kaynak_adi, dis_id, url = kayit.kaynak, kayit.dis_id, kayit.url
    saklanan = kok / ko.pdf_yolu if ko and ko.pdf_yolu else None
    session.commit()  # OCR dakikalar sürebilir, veritabanı işlemi açık beklemesin
    # Okunan sayfalar OCR önbelleğinde: yarıda kesilirse kaldığı yerden sürer, aşağıdaki saklama da yeniden OCR yapmaz.
    if saklanan is not None and saklanan.exists():
        okunan = icerik.pdf_metni(saklanan.read_bytes(), None)
    else:
        okunan = _indir_oku(client, kaynaklar[kaynak_adi], dis_id, url)
    if not okunan.metin.strip():
        raise ValueError("belgeden metin çıkmadı")
    kayit = session.get(Kayit, kayit_id)
    kayit.icerik = okunan.metin
    if okunan.ocr_ile:
        kayit.icerik_durumu = "OCR_ILE_OKUNDU"
    rapor = session.get(Rapor, kayit.rapor_id) if kayit.rapor_id else None
    # Karara bağlanmış raporun konuları değişmez, sadece metni tamamlanır.
    if rapor is None or rapor.durum == "ONAY_BEKLIYOR":
        onceki = kayit.is_kollari or []
        pipeline.icerikle_puanla(kayit, konular, agirlik)
        kayit.is_kollari = sorted({*onceki, *kayit.is_kollari})  # kapatılmış konunun iş kolu kaybolmasın
    if kayit.ilgili and okunan.belge:
        kayit_okuma.oku_ve_sakla(session, Istemci(client), kayit, okunan.belge, okunan.belge_turu, kok, simdi,
                                 okunan.charset)
    return "ilgili" if kayit.ilgili else "ilgisiz"


def _olmadi(session: Session, kayit_id: int) -> None:
    kayit, ko = session.get(Kayit, kayit_id), session.get(KayitOkumasi, kayit_id)
    kayit.icerik = (kayit.icerik or "").replace(f"sayfa; {ISARET}", f"sayfa; {OLMADI}")
    if ko is not None:
        ko.kusurlar = [k.replace(ISARET, OLMADI) for k in ko.kusurlar]


def tamamla(session: Session, client: httpx.Client, kaynaklar: list, konular: list, kok: Path,
            simdi: datetime | None = None, ilerle=lambda i, t, sonuc: None) -> dict[str, int]:
    """Her belge ayrı kaydedilir. Sonuç sayaçları döner."""
    simdi = simdi or datetime.now()
    kaynak = {k.ad: k for k in kaynaklar}
    agirlik = arama.kelime_agirliklari(session)
    isler = list(session.scalars(_yarim_olanlar()))
    sayac: dict[str, int] = {}
    for n, kayit_id in enumerate(isler, start=1):
        try:
            sonuc = _tamamla(session, client, kayit_id, kaynak, konular, kok, simdi, agirlik)
            session.commit()
        except Exception:
            session.rollback()
            log.exception("Yarım okunan belge tamamlanamadı: kayıt %d", kayit_id)
            _olmadi(session, kayit_id)
            session.commit()
            sonuc = "olmadi"
        session.expunge_all()
        sayac[sonuc] = sayac.get(sonuc, 0) + 1
        ilerle(n, len(isler), sonuc)
    return sayac
