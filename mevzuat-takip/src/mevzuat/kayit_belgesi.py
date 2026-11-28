"""Rapora giren (ilgili) kaydın belgesi: PDF kopyası ve tablo/görselleri (belge_gorselleri). Günlük içerik adımı
(pipeline.icerikleri_indir) ve sonradan doldurma (cli rapor-belgeleri-doldur) buradan yazar; rapor, mail, panel ve
arşivdeki "rapora giren belgeler" buradan okur."""

import hashlib
import logging
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from mevzuat import belge_gorselleri
from mevzuat.db import Kayit, KayitBelgesi, KayitGorseli

log = logging.getLogger(__name__)

BELGE_SINIRI = 25 * 1024 * 1024  # bundan büyük PDF'in kopyası tutulmaz (görselleri yine çıkarılır)


def sakla(session: Session, kayit: Kayit, belge: bytes, ocr_sayfalari: dict[int, str] | None = None,
          mime: str = "application/pdf") -> int:
    """Kaydın eski görsellerini silip yenilerini yazar, belgenin kopyasını saklar. Görsel sayısını döner."""
    gorseller = belge_gorselleri.cikar(belge, ocr_sayfalari)
    session.execute(delete(KayitGorseli).where(KayitGorseli.kayit_id == kayit.id))
    for sira, g in enumerate(gorseller, start=1):
        session.add(KayitGorseli(kayit_id=kayit.id, sira=sira, sayfa=g.sayfa, tur=g.tur, aciklama=g.aciklama[:200],
                                 tablo=g.tablo, png=g.png, genislik=g.genislik, yukseklik=g.yukseklik))
    if len(belge) <= BELGE_SINIRI:
        session.merge(KayitBelgesi(kayit_id=kayit.id, sha256=hashlib.sha256(belge).hexdigest(), mime=mime,
                                   boyut=len(belge), veri=belge, alindi=datetime.now()))
    return len(gorseller)


def gorseller(session: Session, kayit_id: int) -> list[KayitGorseli]:
    return list(session.scalars(select(KayitGorseli).where(KayitGorseli.kayit_id == kayit_id)
                                .order_by(KayitGorseli.sira)))


def belgesi_var_mi(session: Session, kayit_id: int) -> bool:
    return session.scalar(select(KayitBelgesi.kayit_id).where(KayitBelgesi.kayit_id == kayit_id)) is not None


def belge(session: Session, kayit_id: int) -> KayitBelgesi | None:
    return session.get(KayitBelgesi, kayit_id)


def gorsel_sozlugu(g: KayitGorseli, adres: str) -> dict:
    from mevzuat.rapor import tablo_hucreleri

    return {"id": g.id, "sayfa": g.sayfa, "tur": g.tur, "aciklama": g.aciklama,
            "satirlar": tablo_hucreleri(g.tablo)[0] if g.tablo else None,
            "url": f"{adres}/{g.id}" if g.png else None, "genislik": g.genislik, "yukseklik": g.yukseklik}
