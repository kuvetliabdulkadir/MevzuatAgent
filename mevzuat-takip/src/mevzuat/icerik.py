"""Günlük taramada belgelerden metin çıkarma (HTML ve PDF). Kaynaktan bağımsız.

Okuyucu arşivle aynıdır: HTML html_okuma ile (paragraf, tablo, resim yerleri), PDF pdf_okuma ile (sayfa sayfa yazı
katmanı, OCR, tablolar) okunur. Burada sadece filtre ve rapor için metin çıkar; rapora giren belgenin kopyası, resimleri,
ekleri ve görüntüleri pipeline'da arsiv_cekim.belge_oku ile saklanır. OCR sonucu arşivin OCR önbelleğine yazılır, belge
saklanırken aynı sayfalar yeniden OCR'lanmaz.
"""

import re
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from selectolax.lexbor import LexborHTMLParser as HTMLParser

from mevzuat import html_okuma

# Günlük taramada OCR en fazla bu kadar taranmış sayfa okur (sayfa başına ~5 sn). İşlemin asıl hükmü (Madde 1, yürürlük)
# baştadır; 200+ sayfalık eklerin (SGK Sağlık Uygulama Tebliği, 02.10.2026, 219 taranmış sayfa) tamamını okumak sabah
# raporunu dakikalarca geciktirir ve filtre/özet için gerekmez. Arşivde sınır yoktur.
OCR_SAYFA_SINIRI = 30
# sinirsiz_ocr() bloğunda sınır kalkar (yarim_okuma.py, tarama dışındaki arka plan işi).
_ocr_siniri: ContextVar[int | None] = ContextVar("ocr_siniri", default=OCR_SAYFA_SINIRI)


@contextmanager
def sinirsiz_ocr():
    """Bu blokta kaynakların okuduğu PDF'lerin bütün taranmış sayfaları okunur."""
    onceki = _ocr_siniri.set(None)
    try:
        yield
    finally:
        _ocr_siniri.reset(onceki)


# HTML'in başındaki <meta charset="windows-1254"> gibi satırdan harf kodlamasını yakalayan kalıp.
META_CHARSET = re.compile(rb"""charset\s*=\s*["']?([\w-]+)""", re.IGNORECASE)


# Okunan bir belgenin sonucu.
@dataclass(frozen=True)
class Icerik:
    # Belgenin düz metni.
    metin: str
    ocr_gerekli: bool = False  # metin eksik ve OCR yapılamadı
    ocr_ile: bool = False  # metin OCR ile okundu, taslaktır, rakam/isim hatası olabilir
    # Belgenin kendisi (HTML ya da PDF baytları), türü ve harf kodlaması: rapora giren belge saklanırken arşivle aynı
    # okunur (arsiv_cekim.belge_oku). JSON'dan gelen gövde (GİB, WordPress) ve RSS sayfası için yok.
    belge: bytes | None = field(default=None, repr=False, compare=False)
    belge_turu: str = field(default="", repr=False, compare=False)
    charset: str | None = field(default=None, repr=False, compare=False)


# Ham baytları doğru harf kodlamasıyla yazıya çevirir.
def html_coz(veri: bytes, header_charset: str | None = None) -> str:
    # RG .htm dosyaları HTTP header'ında charset göndermiyor, sadece <meta>'da Windows-1254 yazıyor.
    # httpx bu durumda UTF-8 varsayıyor ve Türkçe karakterler bozuluyor, o yüzden kendimiz çözüyoruz.
    charset = header_charset
    # Sunucu kodlamayı söylemediyse sayfanın ilk 4 KB'ındaki <meta> satırına bak, orada da yoksa utf-8 say.
    if not charset:
        eslesme = META_CHARSET.search(veri[:4096])
        charset = eslesme.group(1).decode("ascii") if eslesme else "utf-8"
    # Çözülemeyen karakter olursa çökme, yerine bir yer tutucu işaret koy.
    return veri.decode(charset, errors="replace")


# HTML'i düz metne çevirir (arşivle aynı okuyucu: paragraflar, tablo satırları "hücre | hücre").
def html_metni(html: str) -> str:
    return html_okuma.html_oku(html).metin


# Ana metni taşıyan bloklar, kutunun doğrudan altındaki bu etiketlerin metni sayılır (menü/yan sütun linkleri değil).
_BLOKLAR = {"p", "ul", "ol", "table", "blockquote", "h1", "h2", "h3", "h4", "pre", "dl", "font", "span", "strong", "b"}
_ANA_METIN_EN_AZ = 100  # karakter


# Seçici verilmemiş bir sayfada "asıl yazının olduğu kutuyu" tahmin eder, en çok düz yazı içeren kutu kazanır.
def ana_icerik_dugumu(agac: HTMLParser, en_az: int = _ANA_METIN_EN_AZ):
    """Sayfanın ana metninin bulunduğu kutu, seçici verilmemiş duyuru sayfaları için. Kendi doğrudan metni ve doğrudan
    altındaki paragraf, liste ve tablo metni en uzun olan kutu seçilir. Menü ve yan sütunlar link listesi olduğu için düşük puan
    alır. Yeterince metin yoksa None döner."""
    # Şimdiye kadarki en iyi kutu ve puanı. En az 100 karakter şartı için başlangıç puanı 99.
    en_iyi, en_iyi_puan = None, en_az - 1
    # Aday kutular, article, main, section, div, tablo hücresi.
    for dugum in agac.css("article, main, section, div, td"):
        # Kutunun doğrudan kendi yazısı.
        puan = len(dugum.text(deep=False, strip=True))
        # İçindeki paragraf/liste/tablo gibi blokların yazısını ekle, ama link yazılarını düş (menüler link doludur).
        for cocuk in dugum.iter():
            if cocuk.tag in _BLOKLAR:
                linkler = sum(len(a.text(strip=True)) for a in cocuk.css("a"))
                puan += max(0, len(cocuk.text(strip=True)) - linkler)
        # Daha yüksek puanlıysa yeni en iyi bu.
        if puan > en_iyi_puan:
            en_iyi, en_iyi_puan = dugum, puan
    return en_iyi


# Gizli öğeleri tanımak için, stilde "display:none" / "visibility:hidden" ve bilinen gizli sınıf adları.
_GIZLI_STIL = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden")
_GIZLI_SINIF = {"modal", "hidden", "d-none", "sr-only", "visually-hidden"}


# Ekranda görünmeyen öğeleri sayfadan siler (uzun KVKK metni gibi şeyler "asıl yazı" sanılmasın).
def gizlileri_at(agac: HTMLParser) -> None:
    """Ekranda görünmeyen öğeleri (açılır pencere, gizli KVKK metni gibi) ağaçtan çıkarır, uzun oldukları için
    ana metin sanılmasınlar."""
    # Gizli olabilecek öğeleri tara.
    for d in agac.css("[hidden], [aria-hidden], [style], [class]"):
        stil = (d.attributes.get("style") or "").lower()
        siniflar = set((d.attributes.get("class") or "").split())
        # hidden özelliği, aria-hidden="true", gizleyen stil ya da gizli sınıf varsa sil.
        if ("hidden" in d.attributes or d.attributes.get("aria-hidden") == "true" or _GIZLI_STIL.search(stil)
                or siniflar & _GIZLI_SINIF):
            d.decompose()


# Seçicisiz sayfalarda asıl metni çıkarır (RSS kaynakları kullanıyor).
def ana_metin(html: str) -> str:
    """Seçicisi olmayan sayfanın içeriği (metin)."""
    return html_metni(ana_metin_html(html))


def ana_metin_html(html: str) -> str:
    """Seçicisi olmayan sayfanın içerik HTML'i. Ana metin kutusu bulunursa o, bulunamazsa menüler dahil bütün sayfa.
    nav, header ve footer atılmaz, çünkü bazı kurum sitelerinde asıl metin bozuk HTML yüzünden <header> içinde kalıyor."""
    agac = HTMLParser(html)
    # Kod bloklarını sil.
    for dugum in agac.css("script, style, noscript"):
        dugum.decompose()
    # Gizli öğeleri sil.
    gizlileri_at(agac)
    # Asıl metin kutusunu bul, bulunamazsa bütün sayfayı kullan.
    dugum = ana_icerik_dugumu(agac)
    return dugum.html if dugum is not None else agac.html


def govde_icerigi(govde_html: str) -> Icerik:
    """Sayfanın asıl metin alanının ya da bir servisin (GİB, WordPress) verdiği gövdenin HTML'i. Metin filtre için;
    belge, gövdeden kurulan tek başına bir sayfa: rapora giren belge saklanırken arşivle aynı okunur (tablolar, resimler,
    ekler). Sitenin kendi sayfası değil, çünkü sayfa JavaScript'le oluşuyorsa indirilen kopya boş bir kabuktur."""
    sayfa = f'<!DOCTYPE html><html><head><meta charset="utf-8"></head><body>{govde_html}</body></html>'
    return Icerik(html_metni(govde_html), belge=sayfa.encode("utf-8"), belge_turu="html", charset="utf-8")


# PDF'in metni, arşivin PDF okuyucusuyla (OCR önbelleği arşivle ortak, görüntüler geçici klasörde kalır).
def pdf_metni(veri: bytes, en_fazla_ocr: int | None = OCR_SAYFA_SINIRI) -> Icerik:
    from mevzuat import pdf_okuma
    from mevzuat.arsiv import arsiv_klasoru
    from mevzuat.arsiv_cekim import sha

    onbellek = pdf_okuma.ocr_onbellek_yolu(arsiv_klasoru(), sha(veri))
    with tempfile.TemporaryDirectory() as klasor:
        yol = Path(klasor) / "belge.pdf"
        yol.write_bytes(veri)
        p = pdf_okuma.pdf_oku(yol, Path(klasor), "goruntu", onbellek, en_fazla_ocr=en_fazla_ocr)
    ocr_ile = p.okuma in ("ocr", "karisik")
    ocr_gerekli = p.okuma == "okunamadi" or any(
        s["yontem"] == "okunamadi" and "sınırlı" not in " ".join(s["uyari"]) for s in p.sayfalar)
    metin = p.metin
    if any("sınırlı" in " ".join(s["uyari"]) for s in p.sayfalar):
        metin += (f"\n\n[Belge {p.sayfa_sayisi} sayfa; otomatik okuma ilk {en_fazla_ocr} taranmış sayfayla "
                  "sınırlandı. Tamamı için orijinal belgeye bakın.]")
    return Icerik(metin, ocr_gerekli=ocr_gerekli and not ocr_ile, ocr_ile=ocr_ile, belge=veri, belge_turu="pdf")


# İndirilen bir belge PDF mi HTML mi, karar verip okur.
def belge_icerigi(veri: bytes, content_type: str, header_charset: str | None = None) -> Icerik:
    # Sunucu "pdf" dediyse ya da dosya "%PDF-" ile başlıyorsa PDF'tir.
    if "pdf" in content_type.lower() or veri[:5] == b"%PDF-":
        return pdf_metni(veri, _ocr_siniri.get())
    return Icerik(html_metni(html_coz(veri, header_charset)), belge=veri, belge_turu="html", charset=header_charset)
