"""PDF'i sayfa sayfa okur: yazı katmanı, OCR, görsel/harita sayfası ve tablolar. Kaynaktan bağımsız.

Eski arşiv okuyucusu belgenin toplam yazısı 500 karakteri geçince sayfalara hiç bakmıyordu, resim olan sayfalar
okunmadan kalıyordu (25 belgede 599 sayfa). OCR da 30 sayfada kesiliyordu (66 belge). Burada her sayfa ayrı karar verir:

  1. Yazı katmanı iyi mi? Boş (30 karakterden az), (cid:N) ya da yedek karakter (U+FFFD) içeriyor, harfleri dağılmış
     (sözlük oranı düşük, sayı tablosu değil) ya da sayfanın çoğu resim ve yazısı kısaysa iyi değildir.
  2. İyi değilse sayfa OCR'dan geçer. Sayfa sınırı yoktur. Sonuç sayfa sayfa önbelleğe yazılır, iş yarıda kalırsa
     kaldığı sayfadan devam eder. Birden çok sayfa paralel okunur (MEVZUAT_OCR_PARALEL).
  3. OCR çıktısı anlamsızsa (harita, fotoğraf) sayfa "görsel" olur: metne "[s. N: görsel ...]" yazılır, sayfa görüntü
     olarak saklanır ve panelde yerinde gösterilir, OCR yazısı sadece aramaya girer. Sayfanın bir kısmı anlamsızsa
     o bloklar metinden çıkar, sayfa görüntüsü de saklanır.
  4. Yazı katmanlı sayfadaki tablolar pdfplumber ile bulunur. Güvenilir olanlar (sütun sayısı tutarlı, boş hücre az)
     HTML tabloya çevrilir, güvenilmez olanlar sayfadan kesilip görüntü olarak gösterilir. Metinde iki durumda da
     satır satır ("hücre | hücre") yer alır, arama ve fark için.
  5. Bir sayfa okunamazsa (OCR zaman aşımı, Tesseract yok) sadece o sayfa "okunamadı" olur, belge kesilmez ve
     kalite "kusurlu" işaretlenir.
  6. Taranmış düz yazı sayfası panelde OCR yazısıyla gösterilir; satırlar sayfadaki yerinde durur (ortalanmış, sağa
     yaslı, aynı satırda solda ve sağda duran yazılar; Tesseract tsv, duzenli_gorunum). Sayfanın görüntüsü altında
     açılır bölümdedir, ilk açılışta saklı PDF'ten çizilir (tarama_gorunumu, arsiv.goruntu_bul_ya_da_ciz). Tablo,
     grafik ve kroki sayfası görüntüyle gösterilir, OCR yazısı altında açılır (ocr_goruntu, maile de girer).
     Gürültülü (damga, imza) ama düz yazı sayfası yazıyla gösterilir.
     Kullanıcı kararları 2026-11-30. Metin değişmez.
Arşiv, günlük tarama ve rapora giren belgeler aynı okuyucuyu kullanır (arsiv_cekim.belge_oku).
"""

import html as html_lib
import json
import logging
import re
import tempfile
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber
import pypdfium2
from PIL import Image

from mevzuat import html_okuma, metin_duzen as md, ocr

log = logging.getLogger(__name__)

OKUYUCU = 2
YAZI_ESIGI = 30  # sayfada bundan az yazı varsa boş sayılır
# Yazısı bundan kısa ve resmi olan sayfa OCR'a gider. RG'deki taranmış CB kararlarında başlık yazı (~140 karakter),
# gövde resimdir (resim sayfanın %19'u, fixtures/rg_20261001-3-2_taranmis.pdf).
KARISIK_YAZI_ESIGI = 200
KARISIK_RESIM_ORANI = 0.05
# Gövdesi ince bir resim şeridi olan sayfa (kısa CB kararı: başlık ve imza yazı, 3 satırlık karar resim, sayfanın %3'ü).
# Ölçüm 2026-12-24: arşivde 1.000 karakterden az yazılı ve geniş resimli 1.850 sayfanın hepsinde resim belgenin gövdesiydi.
SERIT_EN, SERIT_BOY = 0.45, 0.012  # sayfanın enine ve boyuna oranla en az
SERIT_YAZI_ESIGI = 1000
# Uzun yazılı sayfanın arasındaki resim (şekil, formül, taranmış parça). Bayrak ve logo (%18 en) bundan küçüktür.
SEKIL_EN, SEKIL_BOY = 0.2, 0.02
ZEMIN_YAZISI = 30  # üstünde bu kadar harf olan resim zemindir (filigran, yazı katmanlı tarama), ayrıca gösterilmez
GORUNTU_DPI = 150  # panelde gösterilen sayfa/tablo görüntüsü
TABLO_BOS_ORANI = 0.5
TABLO_ARAMA_EN_FAZLA_CIZGI = 3000
# OCR sayfası sınıfları (metin_duzen.cop_orani; 2026-11-22 ölçümü: temiz OCR < 0,10, taranmış tablo/harita 0,15-0,35).
GURULTULU_COP = 0.15  # bundan fazlası: sayfa bilgisine "OCR gürültülü" uyarısı (yazı yine önde gösterilir)
GORSEL_COP = 0.35  # bundan fazlası: görsel/harita, OCR yazısı sadece aramada
AZ_YAZI = 40  # bundan az parçalı OCR sayfası (kroki, şekil) görüntüyle gösterilir
ANLAMSIZ_UYARISI = "okunamayan grafik ya da tablo"
TABLO_UYARISI = "taranmış tablo"
BASLIK_UYARISI = "sayfada tablo ya da grafik"


@dataclass
class PdfOkuma:
    metin: str
    gorunum: str
    okuma: str  # pdf_metin / ocr / karisik / okunamadi
    sayfa_sayisi: int
    sayfalar: list[dict] = field(default_factory=list)  # {no, yontem, karakter, uyari, goruntu, tablo_yapi, tablo_goruntu}
    arama_metni: str = ""  # görsel sayfaların OCR yazısı (metne girmez, sadece arama)
    kusurlar: list[str] = field(default_factory=list)


def _resim_orani(sayfa) -> float:
    alan = (sayfa.width * sayfa.height) or 1
    return min(1.0, sum(max(0, (r["x1"] - r["x0"]) * (r["bottom"] - r["top"])) for r in sayfa.images) / alan)


def buyuk_resimler(sayfa, en: float, boy: float) -> list[tuple[float, float, float, float]]:
    """Sayfadaki en az bu oranda (en, boy) yer kaplayan resimlerin kutuları, sayfa sınırına kırpılmış, yukarıdan aşağı."""
    sx0, stop, sx1, sbottom = sayfa.bbox
    kutular = set()
    for r in sayfa.images:
        x0, top, x1, bottom = max(sx0, r["x0"]), max(stop, r["top"]), min(sx1, r["x1"]), min(sbottom, r["bottom"])
        if x1 - x0 >= en * sayfa.width and bottom - top >= boy * sayfa.height:
            kutular.add((x0, top, x1, bottom))
    return sorted(kutular, key=lambda k: (k[1], k[0]))


def _sekiller(sayfa) -> list[tuple[float, float, float, float]]:
    """Yazılı sayfada ayrıca gösterilecek resimler. Üstünde yazı olan resim zemindir, alınmaz."""
    def zemin(k) -> bool:
        return sum(1 for c in sayfa.chars if k[0] <= (c["x0"] + c["x1"]) / 2 <= k[2]
                   and k[1] <= (c["top"] + c["bottom"]) / 2 <= k[3]) >= ZEMIN_YAZISI
    return [k for k in buyuk_resimler(sayfa, SEKIL_EN, SEKIL_BOY) if not zemin(k)]


def eksik_resim_var_mi(sayfa) -> bool:
    """Yazı katmanıyla okunan sayfada gövdenin bir parçası resim mi (eski okumaların onarımı, resim_onarimi)."""
    return bool(_sekiller(sayfa)) or (len(sayfa.extract_text() or "") < SERIT_YAZI_ESIGI
                                      and bool(buyuk_resimler(sayfa, SERIT_EN, SERIT_BOY)))


# Yazı katmanı neden kullanılamaz (None ise iyidir).
def yazi_sorunu(metin: str, resim_orani: float) -> str | None:
    if len(metin.strip()) < YAZI_ESIGI:
        return "yazı yok"
    if md.kalinti_kusurlari(metin):
        return "bozuk font"
    # Harfleri dağılmış katman ("Ista -; nb A. u b l a O n k t a"): parçaların çoğu sözlükte değil ve çoğu tek harf.
    # Sadece Türkçe karakter kullanmayan ("yururluge") ama düzgün yazı katmanı buna girmez.
    cop, parca = md.cop_orani(metin)
    parcalar = metin.split()
    tek_harf = sum(1 for p in parcalar if len(p) == 1 and p.isalpha()) / max(1, len(parcalar))
    if parca >= 20 and cop >= 0.3 and tek_harf >= 0.25:
        return "harfleri dağılmış yazı katmanı"
    if len(metin) < KARISIK_YAZI_ESIGI and resim_orani > KARISIK_RESIM_ORANI:
        return "sayfanın çoğu resim"
    return None


def _hucre(deger) -> str:
    return " ".join(str(deger).split()) if deger not in (None, "") else ""


# Bulunan tablo güvenilir mi: en az 2 satır ve 2 sütun, boş hücre oranı yarıdan az.
def _tablo_guvenilir(satirlar: list[list]) -> bool:
    if len(satirlar) < 2:
        return False
    sutun = max(len(s) for s in satirlar)
    if sutun < 2 or any(len(s) != sutun for s in satirlar):
        return False
    hucreler = [h for s in satirlar for h in s]
    return sum(1 for h in hucreler if _hucre(h) == "") / len(hucreler) < TABLO_BOS_ORANI


def _tablo_html(satirlar: list[list]) -> str:
    govde = []
    for s in satirlar:
        hucreler, i = [], 0
        while i < len(s):
            yayilma = 1
            # pdfplumber birleşik hücrenin devamını None verir.
            while i + yayilma < len(s) and s[i + yayilma] is None:
                yayilma += 1
            oz = f' colspan="{yayilma}"' if yayilma > 1 else ""
            ic = html_lib.escape("" if s[i] is None else str(s[i]), quote=False).replace("\n", "<br>")
            hucreler.append(f"<td{oz}>{ic}</td>")
            i += yayilma
        govde.append("<tr>" + "".join(hucreler) + "</tr>")
    return '<div class="tablo"><table>' + "".join(govde) + "</table></div>"


def _goruntu_html(yol: str, alt: str, sinif: str = "sayfa-goruntusu") -> str:
    return f'<figure class="{sinif}"><img data-yol="{html_lib.escape(yol)}" alt="{html_lib.escape(alt)}"></figure>'


TARAMA_SINIFI = "sayfa-goruntusu tarama"  # ilk açılışta çizilen tam sayfa görüntüsü; maile girmez (kayit_okuma.parcalar)


SAYFA_ASLI = '<details class="sayfa-asli"><summary>Sayfanın aslı (taranmış görüntü)</summary>'


def tarama_gorunumu(yol: str, no: int, yazi: list[str]) -> list[str]:
    """Taranmış düz yazı sayfası: OCR yazısı (satırlar sayfadaki yerinde), sayfanın görüntüsü altında açılır bölümde
    (dosyası ilk açılışta çizilir). Kullanıcı kararı 2026-11-30: yazı önde, görüntü istenince."""
    return yazi + [SAYFA_ASLI + _goruntu_html(yol, f"s. {no}", TARAMA_SINIFI) + "</details>"]


# Satırın yeri: sol ve sağ kenardan boşluk, yazı alanının genişliğine oranla.
ORTA_EN_AZ, ORTA_FARK, SAG_KENAR, SAG_EN_AZ, GIRINTI_EN_AZ = 0.12, 0.08, 0.04, 0.2, 0.25
DOLU_SATIR = 0.03


def _satir_sinifi(parcalar: list, sol: int, genislik: int) -> str:
    if len(parcalar) > 1:
        return "parcali"
    bos_sol = (parcalar[0][0] - sol) / genislik
    bos_sag = (sol + genislik - parcalar[0][1]) / genislik
    if bos_sol > ORTA_EN_AZ and abs(bos_sol - bos_sag) < ORTA_FARK:
        return "orta"
    if bos_sag < SAG_KENAR and bos_sol > SAG_EN_AZ:
        return "sag"
    return "girinti" if bos_sol > GIRINTI_EN_AZ else "sol"


OKUNAMAYAN_BOLGE = ('<p class="okunamayan">[Okunamayan bölüm (tablo, işaretli liste, damga ya da imza); '
                    'sayfanın aslına bakın]</p>')


KENARLI_SATIR = 3


def _okunamaz_satir(yazi: str) -> bool:
    # anlamsiz_satir_mi rakamlı parçaları saymaz; "E.2015/41, K.2017/98, § 182;" gibi atıf satırında iki "§" yeter.
    # Satırın çoğu sözlükte ya da rakamlıysa okunurdur (cop_orani).
    return (md.bozuk_satir_mi(yazi) or md._kisa_gurultu(yazi)
            or (md.anlamsiz_satir_mi(yazi) and md.cop_orani(yazi)[0] >= 0.5))


def _duz_yazi_satiri(parcalar: list) -> bool:
    """Cümle satırı: tek parça (tablo satırı sütun boşluklarıyla parçalı gelir), en az 6 kelime, çoğu sözlükte ya da
    rakamlı. Altı çizili paragrafın çizgileri tablo sanılmasın."""
    yazi = parcalar[0][2]
    return len(parcalar) == 1 and len(yazi.split()) >= 6 and md.cop_orani(yazi)[0] < 0.25


def okunamayan_bolgeler(satirlar: list[str]) -> list[tuple[int, int]]:
    """OCR'ın harf yığınına çevirdiği bölgeler (işaret kutulu liste, çizgisiz tablo, damga, imza), [ilk, son] satır
    numaralarıyla. Arada en fazla 2 kısa (en çok 3 kelimelik) satır kalan bölgeler birleşir; "|" içeren komşu satır
    (tablo kenarı) bölgeye katılır. Art arda 3+ "|"li satır tablodur. Tek başına duran 1-3 harflik kırıntı ("O") da
    bölge olarak döner; duzenli_gorunum onu keser değil atar."""
    kotu = [_okunamaz_satir(y) for y in satirlar]
    # Art arda en az 3 satırda "|": tablo kenarı ya da işaret kutusu ("| DA Yakıt Naftası", "| OL| Biodizel Türleri").
    i = 0
    while i < len(satirlar):
        j = i
        while j < len(satirlar) and "|" in satirlar[j]:
            j += 1
        if j - i >= KENARLI_SATIR:
            kotu[i:j] = [True] * (j - i)
        i = max(j, i + 1)
    for i in range(len(kotu)):  # iki okunamaz satır arasında kalan en fazla 2 satır da bölgenin parçası
        if not kotu[i] and len(satirlar[i].split()) <= 3 and any(kotu[max(0, i - j)] for j in (1, 2)) and any(
                kotu[k] for k in range(i + 1, min(len(kotu), i + 3))):
            kotu[i] = True
    degisti = True
    while degisti:
        degisti = False
        for i, y in enumerate(satirlar):
            if not kotu[i] and "|" in y and ((i and kotu[i - 1]) or (i + 1 < len(kotu) and kotu[i + 1])):
                kotu[i] = degisti = True
    bolgeler, i = [], 0
    while i < len(kotu):
        if not kotu[i]:
            i += 1
            continue
        j = i
        while j + 1 < len(kotu) and kotu[j + 1]:
            j += 1
        bolgeler.append((i, j))
        i = j + 1
    return bolgeler


CIZGI_EN_AZ = 0.25    # yatay çizgi: sayfa genişliğinin en az bu kadarı kesintisiz koyu
CIZGI_ARALIGI = 0.05  # aynı tablonun ardışık çizgileri arasında en fazla (satır %2-3,3, iki tablo arası %7,8; 2026-11-30)
TABLO_CIZGISI = 3     # en az bu kadar yatay çizgi: tablo (iki satır); tek çizgi altı çizili yazı ya da imza çizgisidir
DIKEY_EN_AZ = 0.06    # dikey çerçeve çizgisi: sayfa yüksekliğinin en az bu kadarı kesintisiz koyu


def cizgili_tablolar(gorsel) -> list[tuple[float, float]]:
    """Sayfa görüntüsündeki çizgili tabloların [üst, alt] aralığı, sayfa yüksekliğine oranla. Taranmış tablo hücrelerini
    OCR çoğu zaman hiç okumaz ya da harf yığınına çevirir (EPDK tarifesi, 2026-11-30); tablo görüntü olarak gösterilir."""
    g = gorsel.convert("L").point(lambda v: 255 if v < 200 else 0)  # soluk (gri) çizgiler de
    gen, yuk = g.size
    veri = g.tobytes()
    satirlar = [y for y in range(yuk)
                if max(map(len, veri[y * gen:(y + 1) * gen].split(b"\x00"))) >= CIZGI_EN_AZ * gen]
    cizgiler: list[int] = []
    for y in satirlar:  # kalın çizginin ardışık pikselleri tek çizgi
        if not cizgiler or y - cizgiler[-1] > 3:
            cizgiler.append(y)
        else:
            cizgiler[-1] = y
    tablolar, grup = [], cizgiler[:1]
    for y in cizgiler[1:] + [None]:
        if y is not None and y - grup[-1] <= CIZGI_ARALIGI * yuk:
            grup.append(y)
            continue
        if len(grup) >= TABLO_CIZGISI:
            tablolar.append((grup[0] / yuk, grup[-1] / yuk))
        grup = [y]
    # Dikey çerçeve çizgisi: satırları uzun tabloda (BM yaptırım listesi, pasaport satırı sayfanın %15'i) yatay çizgiler
    # arası CIZGI_ARALIGI'nı aşar; dikey çizginin boyu tablonun tamamıdır. Uzunluğunun içinde en az iki yatay çizgi
    # olmalı (kenar çizgisi, kutu içindeki dikey çizgi tablo değil).
    dik = g.transpose(Image.Transpose.TRANSPOSE)  # sütunlar satır olur: x. satır, içinde y sırasıyla
    dveri = dik.tobytes()
    for x in range(gen):
        sutun = dveri[x * yuk:(x + 1) * yuk]
        bas, uzun = _en_uzun_kosu(sutun)
        if uzun < DIKEY_EN_AZ * yuk:
            continue
        ust, alt = bas, bas + uzun
        if sum(1 for c in cizgiler if ust - 3 <= c <= alt + 3) >= 2:
            tablolar.append((ust / yuk, alt / yuk))
    tablolar.sort()
    birlesik: list[list[float]] = []
    for ust, alt in tablolar:  # üst üste binen aralıklar tek tablo
        if birlesik and ust <= birlesik[-1][1] + 0.005:
            birlesik[-1][1] = max(birlesik[-1][1], alt)
        else:
            birlesik.append([ust, alt])
    return [(u, a) for u, a in birlesik]


def _en_uzun_kosu(veri: bytes) -> tuple[int, int]:
    """Koyu (255) piksellerin en uzun kesintisiz koşusu: (başı, uzunluğu)."""
    en, bas, yer = 0, 0, 0
    for parca in veri.split(b"\x00"):
        if len(parca) > en:
            en, bas = len(parca), yer
        yer += len(parca) + 1
    return bas, en


def duzenli_gorunum(duzen: dict, kes=None, tablolar: list[tuple[float, float]] = ()) -> str:
    """OCR sayfasının görünümü, satırlar sayfadaki yerinde: ortalanmış ve sağa yaslı satırlar öyle, aynı satırda solda ve
    sağda duran yazılar ("Karar No: … Karar Tarihi: …", imza blokları) yan yana. Sola yaslı satırlar paragraf olarak
    birleşir (metin_duzen.satirlari_birlestir), yapı ve başlık sınıfları (html_okuma.paragraf_html) korunur.
    OCR'ın okuyamadığı bölge (okunamayan_bolgeler) yazı olarak gösterilmez: `kes(üst, alt)` (sayfa yüksekliğine oranla)
    o bölgeyi sayfadan kesip görüntü HTML'i döner; satırların dikey yeri yoksa (eski önbellek) ya da `kes` verilmemişse
    yerinde "okunamayan bölüm" notu durur. `tablolar` sayfa görüntüsünde bulunan çizgili tabloların [üst, alt] aralığı
    (cizgili_tablolar): içindeki OCR satırları atılır, tablo bütün olarak kesilip yerinde gösterilir."""
    satirlar = [(s[0], s[1], s[2:4]) for s in duzen.get("s") or [] if s[1]]
    if not satirlar:
        return ""
    sol = min(parcalar[0][0] for _, parcalar, _ in satirlar)
    genislik = max(max(parcalar[-1][1] for _, parcalar, _ in satirlar) - sol, 1)
    yazilar = [" ".join(p[2] for p in parcalar) for _, parcalar, _ in satirlar]
    boy = duzen.get("y") or 0
    dikey = [d if boy and len(d) == 2 else None for _, _, d in satirlar]
    merkez = [(d[0] + d[1]) / 2 / boy if d else None for d in dikey]
    atla: set[int] = set()
    kesimler: dict[int, list] = {}  # satır numarası -> o satırdan önce gösterilecek kesimler ([üst, alt] ya da None)
    for ust, alt in tablolar if boy else ():
        icinde = [n for n, m in enumerate(merkez) if m is not None and ust <= m <= alt]
        if icinde and sum(_duz_yazi_satiri(satirlar[n][1]) for n in icinde) >= 0.6 * len(icinde):
            continue  # çizgiler arası düzgün okunmuş cümleler: altı çizili yazı, tablo değil
        atla.update(icinde)
        yer = icinde[0] if icinde else next((n for n, m in enumerate(merkez) if m is not None and m > alt), len(satirlar))
        kesimler.setdefault(yer, []).append((ust, alt, TABLO_PAYI))  # çizgiden çizgiye, üstteki yazı girmesin
    kalan = [n for n in range(len(satirlar)) if n not in atla]
    for ilk, son in okunamayan_bolgeler([yazilar[n] for n in kalan]):
        bolge = kalan[ilk:son + 1]
        atla.update(bolge)
        if len(bolge) == 1 and md._kisa_gurultu(yazilar[bolge[0]]):
            continue  # tek başına kırıntı: atılır
        aralik = None
        if all(dikey[n] for n in bolge):
            # Kesim komşu okunur satırlara kadar uzar: OCR'ın hiç görmediği tablo satırı da (ilk/son satır) içinde kalır.
            ust, alt = dikey[bolge[0]][0] / boy, dikey[bolge[-1]][1] / boy
            if bolge[0] > 0 and dikey[bolge[0] - 1]:
                ust = (ust + dikey[bolge[0] - 1][1] / boy) / 2
            if bolge[-1] + 1 < len(satirlar) and dikey[bolge[-1] + 1]:
                alt = (alt + dikey[bolge[-1] + 1][0] / boy) / 2
            aralik = (ust, alt)
        kesimler.setdefault(bolge[0], []).append(aralik)
    cikti: list[str] = []
    bekleyen: list[str] = []
    onceki_par = None
    dolu = False  # önceki satır sağ kenara kadar dolu: sonraki satır aynı paragrafın devamı

    def bosalt() -> None:
        if bekleyen:
            # Büyük harfli başlık da sayfada solda duruyor, ortalanmaz.
            html = html_okuma.duz_metinden_gorunum(md.satirlari_birlestir("\n".join(bekleyen)))
            cikti.append(html.replace('<p class="baslik orta">', '<p class="baslik">'))
            bekleyen.clear()

    def yuzde(x: float) -> str:
        return f"{max(0.0, min(100.0, 100 * x / genislik)):.1f}%"

    for n in range(len(satirlar) + 1):
        if n in kesimler:
            bosalt()
            onceki_par, dolu = None, False
            for aralik in kesimler[n]:
                cikti.append((kes(*aralik) if kes and aralik else None) or OKUNAMAYAN_BOLGE)
        if n == len(satirlar):
            break
        if n in atla:
            continue
        par, parcalar, _ = satirlar[n]
        sinif = _satir_sinifi(parcalar, sol, genislik)
        if sinif == "sol":
            yazi = parcalar[0][2]
            if (dolu and bekleyen and bekleyen[-1] and not re.search(r"\w-$", bekleyen[-1])
                    and not md._yapi_satiri(yazi) and not md._baslik_satiri(yazi)):
                bekleyen[-1] += " " + yazi  # iki yana yaslı paragrafın devamı (büyük harfle başlasa da)
            else:
                if onceki_par is not None and par != onceki_par:
                    bekleyen.append("")  # Tesseract'ın paragraf sınırı
                bekleyen.append(yazi)
            onceki_par = par
            dolu = (sol + genislik - parcalar[0][1]) / genislik < DOLU_SATIR
            continue
        bosalt()
        onceki_par, dolu = None, False
        if sinif == "parcali":
            hucreler = []
            for n, (x0, _, yazi) in enumerate(parcalar):
                bitis = parcalar[n + 1][0] if n + 1 < len(parcalar) else sol + genislik
                bas = f"margin-left:{yuzde(x0 - sol)};" if n == 0 else ""
                hucreler.append(f'<span style="{bas}width:{yuzde(bitis - x0)}">'
                                f'{html_lib.escape(md.paragraflari_duzenle(yazi), quote=False)}</span>')
            cikti.append('<p class="ocr-parcali">' + "".join(hucreler) + "</p>")
            continue
        yazi = md.paragraflari_duzenle(parcalar[0][2])
        html = html_okuma.paragraf_html(yazi)
        if html.startswith('<p class="baslik orta">'):
            html = html.replace("baslik orta", "baslik" if sinif == "girinti" else f"baslik {sinif}", 1)
        else:
            html = f'<p class="{"ocr-girinti" if sinif == "girinti" else sinif}">{html_lib.escape(yazi, quote=False)}</p>'
        if sinif == "girinti":
            html = html.replace("<p ", f'<p style="padding-left:{yuzde(parcalar[0][0] - sol)}" ', 1)
        cikti.append(html)
    bosalt()
    return "\n".join(c for c in cikti if c)


def sayfayi_ciz(pdf_yolu: Path, no: int, hedef: Path) -> None:
    """PDF'in `no`. sayfasının panel görüntüsü (yarım yazılmış dosya görünmesin diye geçici adla)."""
    belge = pypdfium2.PdfDocument(str(pdf_yolu))
    try:
        gecici = hedef.with_name(hedef.name + ".yaziliyor")
        _render(belge, no - 1, gecici, GORUNTU_DPI)
        gecici.replace(hedef)
    finally:
        belge.close()


class _Onbellek:
    """OCR sonuçları, sayfa sayfa. İş yarıda kalırsa okunmuş sayfalar yeniden okunmaz."""

    def __init__(self, yol: Path | None):
        self.yol = yol
        self.veri: dict[str, str] = {}
        if yol and yol.exists():
            try:
                self.veri = json.loads(yol.read_text("utf-8"))
            except (OSError, ValueError):
                self.veri = {}

    def al(self, no: int) -> str | None:
        return self.veri.get(str(no))

    def duzen(self, no: int) -> dict | None:
        """Satırların sayfadaki yeri (ocr.satir_duzeni); eski önbellekte yok."""
        return self.veri.get(f"d{no}")

    def koy(self, no: int, metin: str, duzen: dict | None = None) -> None:
        self.veri[str(no)] = metin
        if duzen:
            self.veri[f"d{no}"] = duzen
        if self.yol:
            self.yol.parent.mkdir(parents=True, exist_ok=True)
            gecici = self.yol.with_suffix(".yaziliyor")
            gecici.write_text(json.dumps(self.veri, ensure_ascii=False), "utf-8")
            gecici.replace(self.yol)


def _render(pdf: pypdfium2.PdfDocument, i: int, hedef: Path, dpi: int, donme: int = 0) -> None:
    hedef.parent.mkdir(parents=True, exist_ok=True)
    gorsel = pdf[i].render(scale=dpi / 72).to_pil()
    if donme:  # yan ya da ters taranmış sayfa düz gösterilir (ocr.goruntu_oku)
        gorsel = gorsel.rotate(-donme, expand=True)
    gorsel.save(hedef, format="PNG", optimize=True)


@dataclass
class _Okunus:
    """Bir PDF okunurken sayfa sayfa biriken sonuçlar ve görüntülerin yazılacağı yer."""
    pdf_yolu: Path
    kok: Path
    goruntu_klasoru: str
    metin: dict[int, str] = field(default_factory=dict)
    gorunum: dict[int, list[str]] = field(default_factory=dict)
    bilgi: dict[int, dict] = field(default_factory=dict)
    arama: dict[int, str] = field(default_factory=dict)
    kusurlar: list[str] = field(default_factory=list)
    ocr_acik: bool | None = None  # None: Tesseract varsa
    duzen: dict[int, dict] = field(default_factory=dict)  # OCR sayfasında satırların yeri (ocr.satir_duzeni)

    def goruntu_yolu(self, i: int, ek: str = "") -> str:
        return f"{self.goruntu_klasoru}/s{i + 1}{ek}.png"

    # Yazı ya da OCR ile okunmuş düz metin sayfası (sınıflı paragraflar).
    def duz_sayfa(self, i: int, metin: str, onceki_gorunum: list[str] | None = None) -> None:
        self.metin[i] = metin
        self.gorunum[i] = (onceki_gorunum or []) + [html_okuma.duz_metinden_gorunum(metin)]
        self.bilgi[i]["karakter"] = len(metin)


def _okuma_bicimi(yontemler: set[str]) -> str:
    """Sayfaların okunuşundan belgenin okuma biçimi: pdf_metin / ocr / karisik / okunamadi."""
    okuyan = yontemler - {"okunamadi"}
    if not okuyan:
        return "okunamadi"
    if okuyan <= {"yazi"}:
        return "pdf_metin"
    return "karisik" if "yazi" in okuyan else "ocr"


def pdf_oku(pdf_yolu: Path, kok: Path, goruntu_klasoru: str, onbellek_yolu: Path | None = None,
            ocr_acik: bool | None = None, paralel: int | None = None,
            ilerle=lambda yapilan, toplam: None, en_fazla_ocr: int | None = None) -> PdfOkuma:
    """`kok` arşiv klasörü; sayfa ve tablo görüntüleri kok/goruntu_klasoru altına yazılır, yolları ona göre döner.
    `ocr_acik` verilmezse Tesseract varsa OCR yapılır. `en_fazla_ocr` verilirse sadece ilk o kadar taranmış sayfa
    OCR'lanır (günlük tarama; arşivde sınır yok), kalanlar "okunamadı" olur ve metne not düşülür."""
    o = _Okunus(pdf_yolu, kok, goruntu_klasoru, ocr_acik=ocr_acik)
    ocr_gereken: list[tuple[int, str]] = []
    with pdfplumber.open(str(pdf_yolu)) as pdf:
        sayfa_sayisi = len(pdf.pages)
        for i, sayfa in enumerate(pdf.pages):
            o.bilgi[i] = {"no": i + 1, "yontem": "yazi", "karakter": 0, "uyari": [], "goruntu": None,
                          "tablo_yapi": 0, "tablo_goruntu": 0}
            if (yazi := _yazi_katmanini_oku(o, sayfa, i)) is not None:
                ocr_gereken.append((i, yazi))
            ilerle(i + 1, sayfa_sayisi)
    if en_fazla_ocr is not None and len(ocr_gereken) > en_fazla_ocr:
        for i, yazi in ocr_gereken[en_fazla_ocr:]:
            _okunamadi(o, i, yazi, OcrSiniri(f"otomatik okuma ilk {en_fazla_ocr} taranmış sayfayla sınırlı"))
        ocr_gereken = ocr_gereken[:en_fazla_ocr]
    if ocr_gereken:
        acik = ocr.ocr_kullanilabilir() if ocr_acik is None else ocr_acik
        sonuclar = _ocr_calistir(pdf_yolu, [i for i, _ in ocr_gereken], acik, paralel or ocr.paralel_sayisi(),
                                 _Onbellek(onbellek_yolu), o.duzen)
        _ocr_sonuclarini_yaz(o, ocr_gereken, sonuclar)
    sirali = range(sayfa_sayisi)
    metin = "\n\n".join(o.metin[i] for i in sirali if o.metin.get(i))
    gorunum = "\n".join(f'<section class="sayfa" data-sayfa="{i + 1}"><p class="sayfa-no">s. {i + 1}</p>'
                        + "\n".join(o.gorunum.get(i, [])) + "</section>" for i in sirali)
    return PdfOkuma(metin=metin, gorunum=gorunum, okuma=_okuma_bicimi({b["yontem"] for b in o.bilgi.values()}),
                    sayfa_sayisi=sayfa_sayisi, sayfalar=[o.bilgi[i] for i in sirali],
                    arama_metni="\n\n".join(o.arama[i] for i in sorted(o.arama)),
                    kusurlar=o.kusurlar + md.kalinti_kusurlari(metin))


def _yazi_katmanini_oku(o: _Okunus, sayfa, i: int) -> str | None:
    """Yazı katmanı iyiyse sayfayı yazar ve None döner; değilse OCR'a gidecek ham yazıyı döner."""
    bilgi = o.bilgi[i]
    try:
        yazi = md.temizle(sayfa.extract_text() or "")
        sorun = yazi_sorunu(yazi, _resim_orani(sayfa))
        if sorun is None and len(yazi) < SERIT_YAZI_ESIGI and buyuk_resimler(sayfa, SERIT_EN, SERIT_BOY):
            sorun = "yazının bir kısmı resim"
        if sorun:
            bilgi["uyari"].append(sorun)
            return yazi
        metin, gorunum = _yazili_sayfa(sayfa, i, o)
        o.metin[i], o.gorunum[i], bilgi["karakter"] = "\n".join(metin), gorunum, len("\n".join(metin))
        return None
    except Exception as e:  # tek sayfanın hatası belgeyi düşürmesin
        log.warning("PDF sayfası okunamadı %s s.%d: %r", o.pdf_yolu, i + 1, e)
        bilgi["uyari"].append(f"yazı katmanı okunamadı: {e!r}"[:200])
        return ""
    finally:
        if hasattr(sayfa, "close"):
            sayfa.close()


def _tablolari_bul(sayfa, bilgi: dict) -> list:
    cizgi = len(sayfa.lines) + len(sayfa.rects)
    if cizgi > TABLO_ARAMA_EN_FAZLA_CIZGI:
        # Vektör çizim (harita, kroki): tablo araması dakikalarca sürebiliyor ve tablo bulmuyor.
        bilgi["uyari"].append(f"çizim sayfası ({cizgi} çizgi), tablo aranmadı")
        return []
    if cizgi < 4:
        return []
    try:
        return sorted(sayfa.find_tables(), key=lambda t: t.bbox[1])
    except Exception as e:
        bilgi["uyari"].append(f"tablo bulunamadı: {e!r}"[:200])
        return []


def _tablo_ekle(sayfa, tablo, i: int, n: int, o: _Okunus, metin: list[str], gorunum: list[str]) -> None:
    """Tablonun satırları metne ("hücre | hücre"); görünüme güvenilirse HTML tablo, değilse sayfadan kesilmiş görüntü."""
    bilgi = o.bilgi[i]
    satirlar = tablo.extract() or []
    satir_metni = [md.paragraflari_duzenle(s) for s in (" | ".join(_hucre(h) for h in r if _hucre(h)) for r in satirlar)
                   if s.strip()]
    if satir_metni:
        metin.append("\n".join(satir_metni))
    if _tablo_guvenilir(satirlar):
        gorunum.append(_tablo_html(satirlar))
        bilgi["tablo_yapi"] += 1
        return
    x0, top, x1, bottom = tablo.bbox
    yol = o.goruntu_yolu(i, f"-tablo{n + 1}")
    hedef = o.kok / yol
    if not hedef.exists():
        hedef.parent.mkdir(parents=True, exist_ok=True)
        kutu = (max(0, x0 - 4), max(0, top - 4), min(sayfa.width, x1 + 4), min(sayfa.height, bottom + 4))
        sayfa.crop(kutu).to_image(resolution=GORUNTU_DPI).save(str(hedef))
    gorunum.append(_goruntu_html(yol, f"s. {i + 1} tablo {n + 1}", "tablo-goruntusu"))
    bilgi["tablo_goruntu"] += 1


def _sekil_ekle(sayfa, kutu, i: int, n: int, o: _Okunus, metin: list[str], gorunum: list[str]) -> None:
    """Yazının arasındaki resim: görünümde sayfadan kesilmiş görüntü, içinde okunan yazı varsa metinde."""
    yol = o.goruntu_yolu(i, f"-sekil{n + 1}")
    hedef = o.kok / yol
    if not hedef.exists():
        hedef.parent.mkdir(parents=True, exist_ok=True)
        sayfa.crop(kutu).to_image(resolution=GORUNTU_DPI).save(str(hedef))
    gorunum.append(_goruntu_html(yol, f"s. {i + 1} görsel {n + 1}"))
    o.bilgi[i]["sekil"] = n + 1
    if o.ocr_acik is False:
        return
    yazi, durum = resim_oku(hedef)
    if durum == "metin":
        metin.append(yazi)
        gorunum.append('<details class="ocr-metni"><summary>OCR ile okunan yazı</summary>'
                       + html_okuma.duz_metinden_gorunum(yazi) + "</details>")


def _sekilli_sayfa(sayfa, i: int, o: _Okunus, tablolar: list, sekiller: list, metin: list[str], gorunum: list[str],
                   yazi_ekle) -> None:
    """Yazı, tablolar ve resimler sayfadaki sırasıyla. Resmin yanındaki yazı kaybolmaz: yazı resmin üst kenarında
    bölünür, resmin hizasındaki satırlar resimden sonra gelir."""
    def serit(ust: float, alt: float) -> str:
        # Harf, orta noktasının düştüğü şeride girer (kesim çizgisindeki satır iki kez yazılmasın).
        return sayfa.filter(lambda n: n["object_type"] != "char" or ust <= (n["top"] + n["bottom"]) / 2 < alt
                            ).extract_text() or ""

    ust, tablo_no, sekil_no = sayfa.bbox[1], 0, 0
    parcalar = [(t.bbox[1], 0, t) for t in tablolar] + [(k[1], 1, k) for k in sekiller]
    for top, sekil_mi, parca in sorted(parcalar, key=lambda x: x[:2]):
        if top > ust:
            yazi_ekle(serit(ust, top))
            ust = top
        if sekil_mi:
            _sekil_ekle(sayfa, parca, i, sekil_no, o, metin, gorunum)
            sekil_no += 1
        else:
            _tablo_ekle(sayfa, parca, i, tablo_no, o, metin, gorunum)
            tablo_no += 1
            ust = max(ust, parca.bbox[3])
    yazi_ekle(serit(ust, sayfa.bbox[3] + 1))


def _yazili_sayfa(sayfa, i: int, o: _Okunus) -> tuple[list[str], list[str]]:
    """Yazı katmanı iyi olan sayfa. Tablo varsa tablonun üstü, tablo, altı sırasıyla."""
    metin, gorunum = [], []

    def yazi_ekle(parca: str) -> None:
        if duz := md.satirlari_birlestir(parca):
            metin.append(duz)
            gorunum.append(html_okuma.duz_metinden_gorunum(duz))

    tablolar = _tablolari_bul(sayfa, o.bilgi[i])
    if sekiller := _sekiller(sayfa):
        _sekilli_sayfa(sayfa, i, o, tablolar, sekiller, metin, gorunum, yazi_ekle)
        return metin, gorunum
    if not tablolar:
        yazi_ekle(sayfa.extract_text() or "")
        return metin, gorunum
    ust = 0.0
    for n, t in enumerate(tablolar):
        top, bottom = t.bbox[1], t.bbox[3]
        if top > ust + 1:
            yazi_ekle(sayfa.crop((0, ust, sayfa.width, min(top, sayfa.height))).extract_text() or "")
        _tablo_ekle(sayfa, t, i, n, o, metin, gorunum)
        ust = max(ust, bottom)
    if ust < sayfa.height - 1:
        yazi_ekle(sayfa.crop((0, ust, sayfa.width, sayfa.height)).extract_text() or "")
    return metin, gorunum


def _ocr_calistir(pdf_yolu: Path, sayfalar: list[int], acik: bool, paralel: int,
                  onbellek: _Onbellek, duzenler: dict[int, dict] | None = None) -> dict[int, str | Exception]:
    """Sayfaları OCR'lar (paralel), sonucu önbelleğe yazar. Önbellekte olanlar yeniden okunmaz. Okunamayan sayfanın
    sonucu hata nesnesidir; OCR kapalıysa önbellekte olmayan sayfa sonuçta hiç yer almaz. Satırların sayfadaki yeri
    (varsa) `duzenler`e yazılır."""
    duzenler = {} if duzenler is None else duzenler
    sonuclar: dict[int, str | Exception] = {i: o for i in sayfalar if (o := onbellek.al(i)) is not None}
    duzenler.update({i: d for i in sonuclar if (d := onbellek.duzen(i))})
    if acik:
        # Satırların yeri dikey konumsuz saklanmışsa (2026-11-30 öğlen okumaları) sayfa yeniden okunur: okunamayan
        # bölge (tablo, damga) ancak dikey konumla sayfadan kesilebilir. Hiç yer bilgisi olmayan eski önbellek aynen kalır.
        for i in [i for i, d in duzenler.items() if "y" not in d]:
            sonuclar.pop(i, None)
            duzenler.pop(i)
    bekleyen = [i for i in sayfalar if i not in sonuclar]
    if not (bekleyen and acik):
        return sonuclar
    pdf = pypdfium2.PdfDocument(str(pdf_yolu))
    try:
        with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=paralel) as havuz:
            isler: dict[int, Future] = {}

            def topla(bitene_kadar: bool) -> None:
                for no in [n for n in isler if bitene_kadar or isler[n].done()]:
                    try:
                        sonuc = isler.pop(no).result()
                        metin, duzen = sonuc if isinstance(sonuc, tuple) else (sonuc, None)
                        sonuclar[no] = metin
                        if duzen:
                            duzenler[no] = duzen
                        onbellek.koy(no, metin, duzen)
                    except Exception as e:
                        sonuclar[no] = e
                    (Path(tmp) / f"{no}.png").unlink(missing_ok=True)

            for i in bekleyen:
                png = Path(tmp) / f"{i}.png"
                try:
                    _render(pdf, i, png, ocr.DPI)  # pdfium iş parçacığı güvenli değil, ana iş parçacığında
                except Exception as e:
                    sonuclar[i] = e
                    continue
                isler[i] = havuz.submit(ocr.goruntu_oku, png, ocr.SAYFA_ZAMAN_ASIMI, paralel > 1, duzen=True)
                # Diskte en fazla 2 x paralel sayfa görüntüsü dursun: en eski iş bitene kadar bekle.
                while len(isler) >= 2 * paralel:
                    isler[next(iter(isler))].exception()
                    topla(False)
            topla(True)
    finally:
        pdf.close()
    return sonuclar


def _cumle_satiri_mi(satir: str) -> bool:
    """En az 5 sözlük kelimesi olan ve küçük harfi büyük harfinden çok olan satır (başlık değil, cümle)."""
    if sum(c.islower() for c in satir) <= sum(c.isupper() for c in satir):
        return False
    return sum(1 for k in md._KELIME.findall(md.kucuk(satir)) if k in md.sozluk()) >= 5


def ocr_sinifi(sonuc: str) -> tuple[str, str | None]:
    """OCR sonucunun sınıfı ve uyarısı (çöp oranı ölçümüyle, GURULTULU_COP / GORSEL_COP):
    "gorsel"       harita, fotoğraf: yazı anlamsız, metne girmez, sadece arama; panelde sayfa görüntüsü
    "ocr_goruntu"  taranmış tablo, kroki, az yazılı sayfa: panelde görüntü, yazı metinde
    "ocr"          düz OCR metni. Gürültü (damga, imza, kenar lekesi) tek başına görüntü sebebi değildir, yazı önde
                   gösterilir, uyarısı yazılır (kullanıcı kararı 2026-11-30: 3.084 düz yazı sayfası resim çıkıyordu)."""
    cop, parca = md.cop_orani(sonuc)
    if not sonuc.strip() or cop >= GORSEL_COP or md.anlamsiz_mi(sonuc, en_az_kelime=20):
        return "gorsel", None
    if sum(1 for s in sonuc.split("\n") if s.count("|") >= 2) >= 5:
        return "ocr_goruntu", "taranmış tablo"
    # Az yazılı sayfa (kroki, şekil etiketi) görüntüyle gösterilir; içinde düzgün bir cümle satırı varsa (kısa karar
    # sayfası) metin olarak kalır. Büyük harfli başlık satırı ("MERSİN İLİ ... KOORDİNAT ÇİZELGESİ") cümle sayılmaz.
    if parca < AZ_YAZI and not any(_cumle_satiri_mi(s) for s in sonuc.split("\n")):
        return "ocr_goruntu", "az yazılı sayfa"
    # Çizgisiz tablo ya da grafik: satırlar anlamsız kısa parçalarla dolu (tuhaf işaret yığını yok, çöp oranı düşük).
    if md.anlamsiz_satir_sayisi(sonuc) >= md.ANLAMSIZ_SATIR_ESIGI:
        return "ocr_goruntu", ANLAMSIZ_UYARISI
    # Çizgisiz sayı tablosu: sayılar okunur ama sütun düzeni kaybolur.
    if md.sayi_tablosu_var_mi(sonuc):
        return "ocr_goruntu", TABLO_UYARISI
    # Sayfada tablo/grafik/şekil başlığı var: içeriği ne olursa olsun düzen OCR'da kaybolur.
    if md.gorsel_basligi_var_mi(sonuc):
        return "ocr_goruntu", BASLIK_UYARISI
    return "ocr", (gurultu_uyarisi(cop) if cop >= GURULTULU_COP else None)


def gurultu_uyarisi(cop: float) -> str:
    return f"OCR gürültülü (%{cop * 100:.0f})"


class OcrSiniri(Exception):
    pass


def _okunamadi(o: _Okunus, i: int, yazi: str, sonuc: Exception | None) -> None:
    neden = ("OCR yapılamadı (Tesseract yok)" if sonuc is None else str(sonuc) if isinstance(sonuc, OcrSiniri)
             else f"OCR hatası: {sonuc}")
    o.bilgi[i]["yontem"] = "okunamadi"
    o.bilgi[i]["uyari"].append(neden[:200])
    o.kusurlar.append(f"s. {i + 1} okunamadı: {neden[:120]}")
    # Yazı katmanında az da olsa temiz yazı varsa o kalır.
    if len(yazi.strip()) >= YAZI_ESIGI and not md.kalinti_kusurlari(yazi):
        o.duz_sayfa(i, md.satirlari_birlestir(yazi))


BOLGE_PAYI = 0.006  # kesilen bölgenin üstüne ve altına sayfa yüksekliğine oranla pay (harf kuyrukları kesilmesin)
TABLO_PAYI = 0.002  # çizgili tabloda çizginin kalınlığı kadar


def _bolge_kesici(o: "_Okunus", g, i: int):
    """duzenli_gorunum'un `kes`i: bölgeyi (tablo, okunamayan yazı) sayfa görüntüsünden (`g`) tam genişlikte kesip
    s<N>-b<k>.png olarak yazar. Bölge görüntüsü belgedeki tablo/görsel sayılır (maile de girer, kayit_okuma.parcalar)."""
    yazilan: list[str] = []

    def kes(ust: float, alt: float, pay: float = BOLGE_PAYI) -> str | None:
        try:
            kutu = (0, max(0, int((ust - pay) * g.height)), g.width,
                    min(g.height, int((alt + pay) * g.height) + 1))
            if kutu[3] - kutu[1] < 8:
                return None
            yol = o.goruntu_yolu(i, f"-b{len(yazilan) + 1}")
            hedef = o.kok / yol
            hedef.parent.mkdir(parents=True, exist_ok=True)
            g.crop(kutu).save(hedef, format="PNG", optimize=True)
            yazilan.append(yol)
            return _goruntu_html(yol, f"s. {i + 1} tablo/görsel")
        except Exception:
            log.exception("Okunamayan bölge kesilemedi: s. %s", i + 1)
            return None

    return kes


def _ocr_sonuclarini_yaz(o: _Okunus, gereken: list[tuple[int, str]], sonuclar: dict[int, str | Exception]) -> None:
    goruntu_pdf = None
    try:
        for i, yazi in gereken:
            sonuc = sonuclar.get(i)
            if sonuc is None or isinstance(sonuc, Exception):
                _okunamadi(o, i, yazi, sonuc)
                continue
            sinif, uyari = ocr_sinifi(sonuc)
            bilgi = o.bilgi[i]
            bilgi["yontem"] = sinif
            if uyari:
                bilgi["uyari"].append(uyari)
            if sinif == "ocr":
                o.duz_sayfa(i, md.satirlari_birlestir(sonuc))
                if o.duzen.get(i):
                    goruntu_pdf = goruntu_pdf or pypdfium2.PdfDocument(str(o.pdf_yolu))
                    try:
                        g = goruntu_pdf[i].render(scale=GORUNTU_DPI / 72).to_pil()
                        if donme := o.duzen[i].get("donme"):
                            # Yan/ters taranmış sayfa: satır yerleri düzeltilmiş görüntüye göre; sayfanın aslı da düz
                            # çizilir (ilk açılışta çizilen dönük olurdu).
                            g = g.rotate(-donme, expand=True)
                            bilgi["donme"] = donme
                            (o.kok / o.goruntu_yolu(i)).parent.mkdir(parents=True, exist_ok=True)
                            g.save(o.kok / o.goruntu_yolu(i), format="PNG", optimize=True)
                        kes, tablolar = _bolge_kesici(o, g, i), cizgili_tablolar(g)
                    except Exception:
                        log.exception("Sayfa görüntüsü çizilemedi: s. %s", i + 1)
                        kes, tablolar = None, []
                    yazi = [duzenli_gorunum(o.duzen[i], kes, tablolar)]
                else:
                    yazi = o.gorunum[i]
                o.gorunum[i] = tarama_gorunumu(o.goruntu_yolu(i), i + 1, yazi)
                continue
            yol = o.goruntu_yolu(i)
            if not (o.kok / yol).exists():
                goruntu_pdf = goruntu_pdf or pypdfium2.PdfDocument(str(o.pdf_yolu))
                _render(goruntu_pdf, i, o.kok / yol, GORUNTU_DPI, (o.duzen.get(i) or {}).get("donme", 0))
            bilgi["goruntu"] = yol
            if donme := (o.duzen.get(i) or {}).get("donme"):
                bilgi["donme"] = donme
            resim = _goruntu_html(yol, f"s. {i + 1}")
            if sinif == "gorsel":
                o.arama[i] = sonuc
                o.metin[i] = (f"[s. {i + 1}: görüntü olarak saklandı (harita, şekil ya da okunamayan tablo), "
                              "orijinal PDF'e bakınız]")
                o.gorunum[i] = [resim]
                continue
            metin = md.satirlari_birlestir(sonuc)
            o.duz_sayfa(i, metin)
            o.gorunum[i] = [resim, '<details class="ocr-metni"><summary>OCR ile okunan yazı</summary>'
                            + html_okuma.duz_metinden_gorunum(metin) + "</details>"]
    finally:
        if goruntu_pdf is not None:
            goruntu_pdf.close()


# Bir resim dosyasını (HTML sayfasındaki gövde resmi, ek içindeki resim) okur. Anlamsızsa (fotoğraf, harita) boş döner.
def resim_oku(yol: Path) -> tuple[str, str]:
    """(metin, durum). durum: "metin", "gorsel" (anlamsız/boş), "okunamadi"."""
    if not ocr.ocr_kullanilabilir():
        return "", "okunamadi"
    try:
        metin = ocr.goruntu_oku(yol)
    except Exception as e:
        log.warning("Resim okunamadı %s: %r", yol, e)
        return "", "okunamadi"
    if not metin.strip() or md.anlamsiz_mi(metin, en_az_kelime=15):
        return metin, "gorsel"
    return md.satirlari_birlestir(metin), "metin"


def ocr_onbellek_yolu(kok: Path, sha: str) -> Path:
    return kok / "onbellek" / "ocr" / f"{sha[:16]}.json"
