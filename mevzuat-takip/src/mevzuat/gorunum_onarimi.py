"""Eski okumaların görünümünü yeni sayfa kurallarına getirir. Kaynaktan bağımsız; siteye istek ve OCR yok.

Arşiv (arsiv_surumleri) ve rapora giren belgeler (kayit_okumalari) okunduktan sonra pdf_okuma.ocr_sinifi'ne kural
eklenince eski okumalar eski görünümle kalır. Burada saklı görünümdeki düz OCR sayfaları yeni okumayla aynı düzene gelir:
düz yazı sayfasında OCR yazısı, sayfanın görüntüsü altında açılır bölümde; tablo/grafik sayfasında görüntü, OCR yazısı
altında açılır bölümde. Tablo/grafik sayfası (metin_duzen kuralları) hemen çizilir; düz yazı
sayfasınınki ilk açılışta saklı PDF'ten (arsiv.goruntu_bul_ya_da_ciz), disk önceden dolmaz.

Metin, sürüm ve arama dizini DEĞİŞMEZ: yeni sürüm ya da sahte "değişti" kaydı oluşmaz, sadece görünüm ve sayfa bilgisi.
İş bir kez yapılır (sistem_ayarlari'nda sürüm); zamanlayıcı kurulumdan sonra kendiliğinden başlatır (arsiv-filtre).
"""

import logging
import re
from pathlib import Path

import pypdfium2
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from sqlalchemy import select
from sqlalchemy.orm import Session

from mevzuat import metin_duzen as md, pdf_okuma
from mevzuat.arsiv_cekim import sha
from mevzuat.db import ArsivSurumu, KayitOkumasi

log = logging.getLogger(__name__)

AYAR_ANAHTARI = "gorunum_onarimi"
# Kural değişirse artırılır, onarım bir kez daha çalışır. 2: çizgisiz sayı tablosu, 3: tablo/grafik/şekil başlığı,
# 4: taranmış her sayfa görüntüyle (düz yazı sayfasınınki ilk açılışta çizilir; kullanıcı kararı 2026-11-30),
# 5: düz yazı sayfasında yazı önde, görüntü altında açılır bölümde (kullanıcı kararı 2026-11-30, "her yazı tablo gibi"),
# 6: sadece gürültü (damga, imza) yüzünden görüntüyle gösterilen düz yazı sayfası da yazıyla.
SURUM = 6

_BOLUM = re.compile(r'<section class="sayfa" data-sayfa="(\d+)">(.*?)</section>', re.DOTALL)
_SAYFA_NO = re.compile(r'^<p class="sayfa-no">[^<]*</p>')
# Sürüm 4 düzeni: görüntü önde, yazı altında açılır bölümde.
_ESKI_TARAMA = re.compile(rf'(<figure class="{pdf_okuma.TARAMA_SINIFI}"><img [^>]*></figure>)'
                          r'<details class="ocr-metni"><summary>OCR ile okunan yazı</summary>(.*?)</details>', re.DOTALL)


def yazi_one(gorunum: str) -> tuple[str, int]:
    """Taranmış düz yazı sayfası (sürüm 4 düzeni): yazı öne, sayfanın görüntüsü altında açılır bölüme."""
    return _ESKI_TARAMA.subn(lambda m: m.group(2) + pdf_okuma.SAYFA_ASLI + m.group(1) + "</details>", gorunum)


_GORUNTU_SAYFASI = re.compile(r'^(<p class="sayfa-no">[^<]*</p>)\s*<figure class="sayfa-goruntusu">(<img [^>]*>)</figure>\s*'
                              r'<details class="ocr-metni"><summary>OCR ile okunan yazı</summary>(.*)</details>\s*$',
                              re.DOTALL)


def gurultuluyu_yaziya(gorunum: str, sayfalar: list[dict]) -> tuple[str, list[dict], int]:
    """Sadece "OCR gürültülü" yüzünden görüntüyle gösterilen sayfa (sürüm 6 öncesi kural): yazısı başka bir görüntü
    kuralına (tablo, grafik, az yazı) takılmıyorsa yazı öne, görüntü altında açılır bölüme. Görüntü dosyası yerinde
    kalır (sayfa bilgisinde yolu durur), maile girmez (tarama sınıfı)."""
    bilgi = {int(s.get("no") or 0): s for s in sayfalar}
    yeni_sayfalar, degisen, parcalar, son = None, 0, [], 0
    for m in _BOLUM.finditer(gorunum):
        s = bilgi.get(int(m.group(1)))
        uyarilar = (s or {}).get("uyari") or []
        if s is None or s.get("yontem") != "ocr_goruntu" or not any(u.startswith("OCR gürültülü") for u in uyarilar):
            continue
        b = _GORUNTU_SAYFASI.match(m.group(2))
        if b is None or pdf_okuma.ocr_sinifi(_satirlar(b.group(3)))[0] != "ocr":
            continue
        img = b.group(2)
        yeni_ic = (b.group(1) + b.group(3) + pdf_okuma.SAYFA_ASLI
                   + f'<figure class="{pdf_okuma.TARAMA_SINIFI}">{img}</figure></details>')
        parcalar += [gorunum[son:m.start(2)], yeni_ic]
        son = m.end(2)
        if yeni_sayfalar is None:
            yeni_sayfalar = [dict(x) for x in sayfalar]
        for x in yeni_sayfalar:
            if int(x.get("no") or 0) == int(m.group(1)):
                x["yontem"] = "ocr"
        degisen += 1
    if not degisen:
        return gorunum, sayfalar, 0
    parcalar.append(gorunum[son:])
    return "".join(parcalar), yeni_sayfalar, degisen


def gerekli_mi(session: Session) -> bool:
    from mevzuat.db import SistemAyari

    ayar = session.get(SistemAyari, AYAR_ANAHTARI)
    return ayar is None or (ayar.deger or {}).get("surum") != SURUM


def _isaretle(session: Session, sayac: dict) -> None:
    from datetime import datetime

    from mevzuat.db import SistemAyari

    simdi = datetime.now()
    deger = {"surum": SURUM, "yapildi": simdi.isoformat(timespec="seconds"), **sayac}
    ayar = session.get(SistemAyari, AYAR_ANAHTARI)
    if ayar is None:
        session.add(SistemAyari(anahtar=AYAR_ANAHTARI, deger=deger, surum=1, guncelleme=simdi))
    else:
        ayar.deger, ayar.surum, ayar.guncelleme = deger, ayar.surum + 1, simdi


def _satirlar(ic_html: str) -> str:
    """Bölümdeki görünür yazı, satır satır (düz metin görünümünde her paragraf bir satır)."""
    agac = HTMLParser(f"<div>{ic_html}</div>")
    return "\n".join(d.text(separator=" ").strip() for d in agac.css("p, li, h1, h2, h3, h4, td")
                     if d.attributes.get("class") != "sayfa-no")


def _neden(yazi: str) -> str | None:
    """Sayfa görüntüyle gösterilmeli mi (pdf_okuma.ocr_sinifi'nin aynı iki kuralı); öyleyse uyarısı."""
    if md.anlamsiz_satir_sayisi(yazi) >= md.ANLAMSIZ_SATIR_ESIGI:
        return pdf_okuma.ANLAMSIZ_UYARISI
    if md.sayi_tablosu_var_mi(yazi):
        return pdf_okuma.TABLO_UYARISI
    if md.gorsel_basligi_var_mi(yazi):
        return pdf_okuma.BASLIK_UYARISI
    return None


def _klasor(pdf: Path) -> str:
    """Sayfa görüntülerinin klasörü: PDF'in özetinin ilk 16 hanesi (arsiv_cekim.dosya_yaz dosyayı böyle adlandırır)."""
    ad = pdf.name[:16]
    return f"goruntu/{ad}" if re.fullmatch(r"[0-9a-f]{16}", ad) else f"goruntu/{sha(pdf.read_bytes())[:16]}"


def gorunumu_onar(gorunum: str, sayfalar: list[dict], pdf: Path | None, kok: Path) -> tuple[str, list[dict], int]:
    """Düz OCR sayfaları sayfanın görüntüsüyle, OCR yazısı altında: tablo/grafik sayfasınınki hemen çizilir
    (ocr_goruntu, maile girer), düz yazı sayfasınınki ilk açılışta (pdf_okuma.tarama_gorunumu). (görünüm, sayfalar,
    değişen sayfa sayısı)."""
    gorunum, one_alinan = yazi_one(gorunum)
    gorunum, sayfalar, yaziya_donen = gurultuluyu_yaziya(gorunum, sayfalar)
    one_alinan += yaziya_donen
    bilgi = {int(s.get("no") or 0): s for s in sayfalar}
    adaylar = {}
    for m in _BOLUM.finditer(gorunum):
        no = int(m.group(1))
        s = bilgi.get(no)
        if (s is None or s.get("yontem") != "ocr" or s.get("goruntu") or s.get("bolge_goruntu")
                or f'<figure class="{pdf_okuma.TARAMA_SINIFI}"' in m.group(2)):
            continue
        adaylar[no] = (m, _neden(_satirlar(m.group(2))))
    if not adaylar or pdf is None or not pdf.exists():
        return gorunum, sayfalar, one_alinan
    klasor = _klasor(pdf)
    yeni_sayfalar = [dict(s) for s in sayfalar]
    yeni_bilgi = {int(s.get("no") or 0): s for s in yeni_sayfalar}
    parcalar, son, belge = [], 0, None
    try:
        for no, (m, uyari) in sorted(adaylar.items()):
            yol = f"{klasor}/s{no}.png"
            ic = m.group(2)
            bas = _SAYFA_NO.match(ic)
            sayfa_no = bas.group(0) if bas else f'<p class="sayfa-no">s. {no}</p>'
            yazi = ic[bas.end():] if bas else ic
            if uyari is None:
                yeni_ic = sayfa_no + "".join(pdf_okuma.tarama_gorunumu(yol, no, [yazi]))
            else:
                if not (kok / yol).exists():
                    belge = belge or pypdfium2.PdfDocument(str(pdf))
                    pdf_okuma._render(belge, no - 1, kok / yol, pdf_okuma.GORUNTU_DPI)
                yeni_ic = (sayfa_no + pdf_okuma._goruntu_html(yol, f"s. {no}")
                           + '<details class="ocr-metni"><summary>OCR ile okunan yazı</summary>' + yazi + "</details>")
                s = yeni_bilgi[no]
                s["yontem"], s["goruntu"] = "ocr_goruntu", yol
                s["uyari"] = list(s.get("uyari") or []) + [uyari]
            parcalar += [gorunum[son:m.start(2)], yeni_ic]
            son = m.end(2)
    finally:
        if belge is not None:
            belge.close()
    parcalar.append(gorunum[son:])
    return "".join(parcalar), yeni_sayfalar, len(adaylar) + one_alinan


def _ocr_sayfasi_var(sayfalar) -> bool:
    return any(s.get("yontem") in ("ocr", "ocr_goruntu") for s in (sayfalar or []))


def onar(session: Session, kok: Path, ilerle=lambda i, t: None) -> dict:
    """Arşiv sürümleri ve rapor okumaları. Her belge ayrı kaydedilir; yarıda kalırsa kalan sonraki sefere kalır."""
    sayac = {"belge": 0, "sayfa": 0, "pdf_yok": 0}
    for model, kimlik in ((ArsivSurumu, ArsivSurumu.id), (KayitOkumasi, KayitOkumasi.kayit_id)):
        satirlar = session.execute(select(kimlik, model.sayfalar).where(model.pdf_yolu.is_not(None))).all()
        hedef = [k for k, sayfalar in satirlar if _ocr_sayfasi_var(sayfalar)]
        for n, k in enumerate(hedef, start=1):
            kayit = session.get(model, k)
            try:
                gorunum, sayfalar, cevrilen = gorunumu_onar(kayit.gorunum or "", kayit.sayfalar or [],
                                                            kok / kayit.pdf_yolu, kok)
            except Exception:
                log.exception("Görünüm onarılamadı: %s %s", model.__tablename__, k)
                continue
            if cevrilen:
                kayit.gorunum, kayit.sayfalar = gorunum, sayfalar
                sayac["belge"] += 1
                sayac["sayfa"] += cevrilen
                session.commit()
            elif not (kok / kayit.pdf_yolu).exists():
                sayac["pdf_yok"] += 1
            session.expunge(kayit)
            ilerle(n, len(hedef))
    _isaretle(session, sayac)
    session.commit()
    return sayac
