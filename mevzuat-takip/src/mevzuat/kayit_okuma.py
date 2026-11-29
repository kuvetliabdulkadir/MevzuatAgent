"""Rapora giren belgenin arşivle aynı okunuşu ve saklanması. Kaynaktan bağımsız.

Okuma arşivle aynıdır (arsiv_cekim.belge_oku): HTML sayfanın kopyası, resimleri ve ekleri (PDF, Word, Excel ...) indirilir
ve okunur; PDF sayfa sayfa okunur (OCR, tablolar, taranmış tablo ve okunamayan bölgelerin görüntüsü). Dosyalar arşiv
klasöründe "rapor.<kayıt no>" klasörlerinde, okuma kayit_okumalari tablosunda durur. Kaynaktaki sayfa sonradan kalksa
da rapora giren belge elde kalır.

Rapor penceresi ve mail, belgedeki tabloları ve görüntüleri görünümden belgedeki sırasıyla alır (parcalar).
"""

import html as html_lib
import logging
from datetime import datetime
from pathlib import Path

from selectolax.lexbor import LexborHTMLParser as HTMLParser
from sqlalchemy.orm import Session

from mevzuat import arsiv_cekim
from mevzuat.db import Kayit, KayitOkumasi

log = logging.getLogger(__name__)


def anahtar(kayit_id: int) -> str:
    """Kaydın arşivdeki anahtarı ve dosya klasörü (rapor_arsivi aynı anahtarla gösterir)."""
    return f"rapor.{kayit_id}"


def oku_ve_sakla(session: Session, ist, kayit: Kayit, veri: bytes, belge_turu: str, kok: Path, simdi: datetime,
                 charset: str | None = None, en_fazla_ocr: int | None = None,
                 gunluk: arsiv_cekim.Gunluk | None = None) -> KayitOkumasi:
    """Belgeyi okur, dosyalarını kok altına yazar, okumayı kaydeder. Okunan metin (ekler ve resimlerin yazısı dahil)
    kaydın metni olur; konu eşleşmeleri değişmez."""
    o = arsiv_cekim.belge_oku(session, ist, veri, belge_turu, kayit.url, anahtar(kayit.id), kok, simdi, gunluk,
                              charset=charset, en_fazla_ocr=en_fazla_ocr)
    # Belgede hiçbir şey yoksa (metin, resim, PDF, ek) saklanacak bir şey de yok. Sessizce boş okuma kaydetmek yerine
    # hata: JavaScript'le oluşan sayfanın kabuğu böyle görünür; önceki (dolu) okuma varsa bozulmaz.
    if o.sitede_yok:
        raise ValueError(f"Belgede okunacak içerik yok ({o.sitede_yok}); sayfa JavaScript'le oluşuyor olabilir")
    ko = session.get(KayitOkumasi, kayit.id)
    if ko is None:
        ko = KayitOkumasi(kayit_id=kayit.id)
        session.add(ko)
    ko.okundu, ko.okuyucu_surumu, ko.okuma = simdi, arsiv_cekim.OKUYUCU_SURUMU, o.okuma
    ko.gorunum, ko.arama_metni = o.gorunum or None, o.arama_metni or None
    ko.sayfa_yolu, ko.pdf_yolu = o.sayfa_yolu, o.pdf_yolu
    ko.ekler, ko.resimler, ko.sayfalar, ko.kusurlar = o.ekler, o.resimler, o.sayfalar, list(dict.fromkeys(o.kusurlar))
    if o.metin.strip():
        kayit.icerik = o.metin
    session.flush()
    return ko


def getir(session: Session, kayit_id: int) -> KayitOkumasi | None:
    return session.get(KayitOkumasi, kayit_id)


# --- belgedeki tablolar ve görüntüler -------------------------------------------------------------------------

def _hucreler(tablo) -> list[list[tuple[str, int]]]:
    satirlar = []
    for tr in tablo.css("tr"):
        hucreler = []
        for h in tr.iter():
            if h.tag not in ("td", "th"):
                continue
            yayilma = h.attributes.get("colspan") or "1"
            hucreler.append((" ".join((h.text(separator=" ") or "").split()),
                             int(yayilma) if yayilma.isdigit() else 1))
        if hucreler:
            satirlar.append(hucreler)
    return satirlar


def parcalar(ko: KayitOkumasi | None) -> list[dict]:
    """Görünümdeki tablolar ve görüntüler, belgedeki sırasıyla:
    {tur: "tablo", satirlar: [[(metin, yayılma)]], sayfa, aciklama} ya da {tur: "goruntu", yol | sha, sayfa, aciklama}.
    Belgenin ilk paragrafından önceki tablo (sayfa başlığı: tarih, gazete adı, sayı) içerik sayılmaz."""
    if ko is None or not ko.gorunum:
        return []
    sonuc: list[dict] = []
    paragraf_goruldu = False
    sayac: dict[int, int] = {}
    for d in HTMLParser(f"<div>{ko.gorunum}</div>").css("p, div.tablo, figure"):
        if d.tag == "p":
            if d.attributes.get("class") != "sayfa-no" and (d.text() or "").strip():
                paragraf_goruldu = True
            continue
        bolum = d.parent
        while bolum is not None and bolum.tag != "section":
            bolum = bolum.parent
        sayfa = int(bolum.attributes.get("data-sayfa") or 0) if bolum is not None else 0
        if d.tag == "div":
            if not paragraf_goruldu or (tablo := d.css_first("table")) is None:
                continue
            sayac[sayfa] = sayac.get(sayfa, 0) + 1
            sonuc.append({"tur": "tablo", "satirlar": _hucreler(tablo), "sayfa": sayfa,
                          "aciklama": (f"s. {sayfa} " if sayfa else "") + f"tablo {sayac[sayfa]}"})
            continue
        img = d.css_first("img")
        if img is None or "tarama" in (d.attributes.get("class") or "").split():
            continue  # taranmış düz yazı sayfasının tam görüntüsü belgedeki tablo/görüntü değil, maile girmez
        a = img.attributes
        parca = {"tur": "goruntu", "sayfa": sayfa, "aciklama": html_lib.unescape(a.get("alt") or "görsel")}
        if a.get("data-yol"):
            parca["yol"] = html_lib.unescape(a["data-yol"])
        elif a.get("data-sha"):
            parca["sha"] = a["data-sha"]
        else:
            continue
        sonuc.append(parca)
    return sonuc


def goruntu_baytlari(session: Session, parca: dict, kok: Path) -> bytes | None:
    """Parçanın görüntü dosyası (mail için). Yol arşiv klasörünün dışına çıkamaz."""
    from mevzuat import arsiv
    from mevzuat.db import ArsivDosyasi

    if parca.get("yol"):
        yol = arsiv.goruntu_bul(parca["yol"], kok)
    elif parca.get("sha") and (d := session.get(ArsivDosyasi, parca["sha"])) is not None:
        yol = arsiv._guvenli_yol(kok, d.yol)
    else:
        yol = None
    try:
        return yol.read_bytes() if yol else None
    except OSError:
        return None


def parca_adresi(parca: dict, panel: str) -> str | None:
    """Parçanın paneldeki adresi (`panel` panel API'sinin ön eki, ör. /panel/api)."""
    from urllib.parse import quote
    if parca.get("yol"):
        return f"{panel}/arsiv/goruntu?yol={quote(parca['yol'])}"
    if parca.get("sha"):
        return f"{panel}/arsiv/dosya/{parca['sha']}"
    return None
