"""Taranmış (OCR'lı) sayfada okunamayan bölgeleri bulur: çizgili tablolar ve OCR'ın harf yığınına çevirdiği satırlar.
Sadece pdf_okuma kullanır (sayfa düz OCR metniyken bu bölgeler sayfadan kesilip görüntü olarak gösterilir).

Örnek: EPDK kurul kararı (RG 28.11.2026) işaret kutulu petrol türleri tablosu OCR'da "Biodizel Türleri ,*|*|*<(«(«c«c"
olur; sayfanın geri kalanı düzgün metindir. Bütün sayfayı görüntü yapmak yerine sadece o bölge kesilir.
  1. Çizgili tablo: uzun yatay çizgiler (en az 3, aralarında en fazla 0,6 inç) ve en az 2 dikey çizgi (altı çizili
     paragraf tablo sayılmaz).
  2. Bozuk satırlar: metin_duzen.bozuk_satir_mi'ye takılan satırların konumu (Tesseract TSV, ocr.satir_konumlari);
     art arda olanlar ve aradaki kısa gürültü satırları tek bölge, üstte/altta en fazla iki tablo kenarı satırı dahil.
Üst üste binen ya da arası 0,2 inçten az bölgeler (aynı tablonun parçaları) tek görüntü olur.
"""

import io
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from mevzuat import metin_duzen as md, ocr

PAY = 6  # kesilen bölgenin kenar payı (300 DPI piksel)
BIRLESME_PAYI = 60  # bu kadar yakın iki bölge birleşir (300 DPI piksel, 0,2 inç)
GORUNTU_GENISLIGI = 1000  # piksel, mailde okunur kalsın, şişmesin


@dataclass
class _Satir:
    metin: str
    sol: int
    ust: int
    sag: int
    alt: int


def _kisa_gurultu(metin: str) -> bool:
    s = metin.strip()
    return len(s) <= 3 and not any(c.isdigit() for c in s)


# Bölgeye komşu, cümle olmayan kısa satır (tablonun başlık satırı ya da son satırı): "HAMPETROr..,....,.. | |".
def _tablo_kenari(metin: str) -> bool:
    s = metin.strip()
    return len(s) < 45 and not s.endswith((".", ":", ";"))


def bozuk_satir_var_mi(metin: str) -> bool:
    return any(md.bozuk_satir_mi(md.noktalama_yiginsiz(s)) for s in metin.splitlines())


def bozuk_bolgeler(satirlar: list[_Satir]) -> list[tuple[int, int]]:
    """Bozuk satırların [ilk, son] dizinleri; aradaki kısa gürültü satırları bölgeye dahil, üst ve altta en fazla iki
    tablo kenarı satırı eklenir. Bozuk satırı olmayan bölge yoktur."""
    bozuk = [md.bozuk_satir_mi(md.noktalama_yiginsiz(s.metin)) for s in satirlar]
    bolgeler: list[list[int]] = []
    for i, b in enumerate(bozuk):
        if not b:
            continue
        if bolgeler and all(_kisa_gurultu(satirlar[j].metin) for j in range(bolgeler[-1][1] + 1, i)):
            bolgeler[-1][1] = i
        else:
            bolgeler.append([i, i])
    for bolge in bolgeler:
        for _ in range(2):
            j = bolge[0] - 1
            if j >= 0 and not bozuk[j] and _tablo_kenari(satirlar[j].metin):
                bolge[0] = j
        for _ in range(2):
            j = bolge[1] + 1
            if j < len(satirlar) and not bozuk[j] and _tablo_kenari(satirlar[j].metin):
                bolge[1] = j
    birlesik: list[list[int]] = []
    for b in bolgeler:
        if birlesik and b[0] <= birlesik[-1][1] + 1:
            birlesik[-1][1] = max(birlesik[-1][1], b[1])
        else:
            birlesik.append(b)
    return [(a, b) for a, b in birlesik]


# Çizgili tablo: görüntü yatayda 1/16'ya küçültülür (kutu ortalaması), çizgi üstündeki hücreler koyu kalır, yazı
# açılır. Satırın en uzun koyu dizisi metin genişliğinin %30'unu geçiyorsa çizgidir.
CIZGI_ADIMI = 16
CIZGI_ORANI = 0.30
CIZGI_ARALIGI = int(ocr.DPI * 0.6)
EN_AZ_CIZGI = 3
EN_AZ_DIKEY = 2
DIKEY_ORANI = 0.5
DIKEY_GRUP = 8
DIKEY_KESINTI = 4


def cizgili_tablolar(resim: Image.Image) -> list[tuple[int, int, int, int]]:
    """(sol, üst, sağ, alt) piksel kutuları. Sayfa çerçevesi gibi sayfanın %75'inden yüksek bölge tablo sayılmaz."""
    gri = resim.convert("L").point(lambda p: 255 if p < 128 else 0)
    kucuk = gri.resize((max(1, gri.width // CIZGI_ADIMI), gri.height), Image.BOX)
    gen = kucuk.width
    veri = kucuk.tobytes()
    cizgiler: list[tuple[int, int, int]] = []
    for y in range(kucuk.height):
        satir = veri[y * gen:(y + 1) * gen]
        en_uzun, bas, sayac, en_bas = 0, 0, 0, 0
        for x, p in enumerate(satir):
            if p >= 200:
                if sayac == 0:
                    bas = x
                sayac += 1
                if sayac > en_uzun:
                    en_uzun, en_bas = sayac, bas
            else:
                sayac = 0
        if en_uzun >= gen * CIZGI_ORANI:
            cizgiler.append((y, en_bas, en_bas + en_uzun))
    tekil: list[tuple[int, int, int]] = []
    for c in cizgiler:
        if tekil and c[0] - tekil[-1][0] <= 6:
            tekil[-1] = (c[0], min(tekil[-1][1], c[1]), max(tekil[-1][2], c[2]))
        else:
            tekil.append(c)
    gruplar: list[list[tuple[int, int, int]]] = []
    for c in tekil:
        if gruplar and c[0] - gruplar[-1][-1][0] <= CIZGI_ARALIGI:
            gruplar[-1].append(c)
        else:
            gruplar.append([c])
    kutular = []
    for g in gruplar:
        if len(g) < EN_AZ_CIZGI:
            continue
        ust, alt = g[0][0], g[-1][0]
        if alt - ust > resim.height * 0.75:
            continue
        sol, sag = min(c[1] for c in g) * CIZGI_ADIMI, max(c[2] for c in g) * CIZGI_ADIMI
        kutu = (sol, ust, min(resim.width, sag + CIZGI_ADIMI), alt)
        if _dikey_cizgi_sayisi(gri, kutu) >= EN_AZ_DIKEY:
            kutular.append(kutu)
    return kutular


# Altı çizili satırlar da art arda yatay çizgi verir (AYM kararı, RG 28.11.2026); tablo ayrıca dikey çizgi ister:
# kutunun yüksekliğinin en az yarısı boyunca kesintisiz koyu giden sütun (taramadaki eğiklik için 8 piksellik sütun
# grupları ve 4 satırlık kesinti hoş görülür).
def _dikey_cizgi_sayisi(gri: Image.Image, kutu: tuple[int, int, int, int]) -> int:
    sol, ust, sag, alt = kutu
    parca = gri.crop((max(0, sol - DIKEY_GRUP), ust, min(gri.width, sag + DIKEY_GRUP), alt + 1))
    if parca.height < 2:
        return 0
    gen = max(1, parca.width // DIKEY_GRUP)
    veri = parca.resize((gen, parca.height), Image.BOX).tobytes()
    gereken = parca.height * DIKEY_ORANI
    sayi, onceki = 0, False
    for x in range(gen):
        en_uzun = sayac = bosluk = 0
        for y in range(parca.height):
            if veri[y * gen + x] >= 255 // DIKEY_GRUP:
                sayac += bosluk + 1 if sayac else 1
                bosluk = 0
                en_uzun = max(en_uzun, sayac)
            elif sayac:
                bosluk += 1
                if bosluk > DIKEY_KESINTI:
                    sayac = bosluk = 0
        cizgi = en_uzun >= gereken
        if cizgi and not onceki:
            sayi += 1
        onceki = cizgi
    return sayi


def _ust_uste(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def bolgeler(resim: Image.Image, resim_yolu: Path | None) -> list[tuple[tuple[int, int, int, int], bool]]:
    """Sayfa görüntüsündeki (ocr.DPI) okunamayan bölgeler: [((sol, üst, sağ, alt), çizgili tablo mu)].
    `resim_yolu` aynı görüntünün diskteki hali; verilirse bozuk satırlar da aranır (Tesseract satır konumları)."""
    adaylar = [(u, a, s, g, True) for s, u, g, a in cizgili_tablolar(resim)]
    if (resim_yolu is not None and ocr.ocr_kullanilabilir()
            and (satirlar := [_Satir(*s) for s in ocr.satir_konumlari(resim_yolu)])):
        sol, sag = min(s.sol for s in satirlar), max(s.sag for s in satirlar)
        for a, b in bozuk_bolgeler(satirlar):
            adaylar.append((min(s.ust for s in satirlar[a:b + 1]), max(s.alt for s in satirlar[a:b + 1]), sol, sag, False))
    birlesik: list[list] = []
    for b in sorted(adaylar):
        if birlesik and _ust_uste((b[0] - BIRLESME_PAYI, b[1]), (birlesik[-1][0], birlesik[-1][1])):
            o = birlesik[-1]
            birlesik[-1] = [o[0], max(o[1], b[1]), min(o[2], b[2]), max(o[3], b[3]), o[4] or b[4]]
        else:
            birlesik.append(list(b))
    return [((max(0, s - PAY), max(0, u - PAY), min(resim.width, g + PAY), min(resim.height, a + PAY)), t)
            for u, a, s, g, t in birlesik]


def png(resim: Image.Image) -> bytes:
    """Kesilen bölgenin PNG'si: gri, 16 renk, en fazla GORUNTU_GENISLIGI piksel (kesilmiş tablo 20-80 KB)."""
    g = resim.convert("L")
    if g.width > GORUNTU_GENISLIGI:
        g = g.resize((GORUNTU_GENISLIGI, round(g.height * GORUNTU_GENISLIGI / g.width)), Image.LANCZOS)
    tampon = io.BytesIO()
    g.quantize(colors=16).save(tampon, format="PNG", optimize=True)
    return tampon.getvalue()
