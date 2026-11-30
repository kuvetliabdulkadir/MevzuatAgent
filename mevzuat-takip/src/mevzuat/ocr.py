"""Taranmış PDF'ler için OCR (Tesseract, Türkçe).

Önemli, OCR çıktısı güvenilir değildir. 1 Ekim 2026'daki ölçüm (tessdata_best, 300 DPI) şöyleydi.
  - ÖTV kararında tablodaki 6 tutarın 6'sı da doğru okundu, ama "(I) sayılı liste" ifadesi "(D)" ya da "(DD)" diye okundu.
  - Malvarlığı dondurma listesinde "(KTJ)" yerine "(KT)" okundu, Kiril ve Arapça isimler anlamsız çıktı.
Bu yüzden OCR metni sınıflandırma için, yani hangi iş koluna ait olduğunu bulmak için kullanılır. Raporda "otomatik okunmuş
taslak" olarak işaretlenir. Hukuki dayanak her zaman orijinal belgedir.

Kurulum aşağıda.
  Linux     apt install tesseract-ocr tesseract-ocr-tur
  Windows   winget install UB-Mannheim.TesseractOCR, sonra tur.traineddata (tessdata_best) indirilir
Ayar olarak MEVZUAT_TESSERACT çalıştırılabilir dosyayı, MEVZUAT_TESSDATA dil dosyalarının klasörünü gösterir.
"""
# OCR resimdeki yazıyı okuyup metne çevirmek demek. Resmî Gazete PDF'lerinin çoğu taranmış resim olduğu için şart.
# Bu dosya PDF sayfalarını resme çevirip Tesseract programına okutuyor.

import logging
# os.environ, ortam değişkenlerini (.env'deki ayarları) okumak için.
import os
# re, Tesseract'ın yön çıktısını ("Rotate: 90") okumak için.
import re
# shutil.which, bir programın bilgisayarda kurulu olup olmadığını ve yerini bulur.
import shutil
# subprocess, başka bir programı (Tesseract) çalıştırıp çıktısını almak için.
import subprocess
# cache, fonksiyonun sonucunu hatırlar, ikinci çağrıda tekrar hesaplamaz.
from functools import cache
from pathlib import Path


log = logging.getLogger(__name__)

# Resim çözünürlüğü, 300 nokta/inç. Daha düşük olursa OCR daha çok hata yapıyor.
DPI = 300
# Tesseract'a "Türkçe oku" demek için dil kodu.
DIL = "tur"
SAYFA_ZAMAN_ASIMI = 120  # saniye
# Windows'ta Tesseract genelde buraya kurulur, ayar yoksa burada da ararız.
WINDOWS_VARSAYILAN = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")


# Tesseract programının yerini bulur. Bir kez bulur, sonra hatırlar, @cache bunu sağlıyor.
@cache
def tesseract_yolu() -> str | None:
    """Kullanılabilir Tesseract yolu. Yoksa None döner ve sistem OCR olmadan çalışmaya devam eder."""
    # Önce .env'deki ayara, yoksa sistemde kurulu "tesseract" komutuna bak.
    aday = os.environ.get("MEVZUAT_TESSERACT") or shutil.which("tesseract")
    # Hâlâ yoksa Windows'un standart kurulum yerine bak.
    if not aday and WINDOWS_VARSAYILAN.exists():
        aday = str(WINDOWS_VARSAYILAN)
    # Hiç yoksa uyar ama çökme, taranmış PDF'ler "OCR gerekli" diye işaretlenip geçilir.
    if not aday:
        log.warning("Tesseract bulunamadı; taranmış PDF'ler OCR_GEREKLI olarak kalacak.")
        return None
    return aday


# OCR yapılabilir mi, yani Tesseract bulundu mu.
def ocr_kullanilabilir() -> bool:
    return tesseract_yolu() is not None


# Tesseract'ı çalıştırmak için komut satırını hazırlar, "tesseract resim.png stdout -l tur --psm 6".
def _komut(goruntu_yolu: str, cikti: str = "stdout", bicimler: tuple[str, ...] = ()) -> list[str]:
    # stdout sonucu dosyaya değil ekrana yazdırır, biz oradan okuyoruz. --psm 6 sayfayı düz bir yazı bloğu gibi okutur.
    komut = [tesseract_yolu(), goruntu_yolu, cikti, "-l", DIL, "--psm", "6"]
    # Türkçe dil dosyası özel bir klasördeyse onu da söyle.
    if tessdata := os.environ.get("MEVZUAT_TESSDATA"):
        komut += ["--tessdata-dir", tessdata]
    return komut + list(bicimler)


# Aynı anda kaç Tesseract çalışsın (arşivde büyük belgeler sayfa sayfa paralel okunur). Varsayılan çekirdek sayısının yarısı.
def paralel_sayisi() -> int:
    deger = os.environ.get("MEVZUAT_OCR_PARALEL", "").strip()
    if deger.isdigit() and int(deger) > 0:
        return int(deger)
    return max(1, (os.cpu_count() or 2) // 2)


class OcrHatasi(RuntimeError):
    pass


# Bir resim dosyasını okur. Paralel çalışırken her Tesseract tek iş parçacığı kullanır (OMP_THREAD_LIMIT=1),
# yoksa çekirdekler birbirini boğar.
#
# `duzen` verilirse aynı okumada satırların sayfadaki yeri de alınır (tsv); dönüş (metin, satir_duzeni(...)) olur.
def goruntu_oku(goruntu: Path, zaman_asimi: int = SAYFA_ZAMAN_ASIMI, tek_cekirdek: bool = False,
                duzen: bool = False) -> str | tuple[str, dict | None]:
    """`duzen` verilirse yan ya da ters taranmış sayfa da okunur: ilk okuma kötüyse (yon_gerekli) sayfanın yönü bulunur,
    görüntü düzeltilip yeniden okunur; daha iyiyse o alınır ve satır düzenine "donme" (derece) yazılır. Sayfa
    görüntüsü ve kesimler aynı dönmeyle çizilir (pdf_okuma)."""
    metin_yer = _goruntu_oku(goruntu, zaman_asimi, tek_cekirdek, duzen)
    if not duzen or not yon_gerekli(metin_yer[0]):
        return metin_yer
    donme = yon_bul(goruntu, zaman_asimi, tek_cekirdek)
    if not donme:
        if metin_yer[1] is not None:
            metin_yer[1]["donme"] = 0  # yöne bakıldı, düz (önbellekteki sayfa yeniden denenmez)
        return metin_yer
    from PIL import Image
    duz = goruntu.with_name(goruntu.stem + "-duz.png")
    try:
        with Image.open(goruntu) as g:
            g.rotate(-donme, expand=True).save(duz)
        metin, yer = _goruntu_oku(duz, zaman_asimi, tek_cekirdek, True)
    finally:
        duz.unlink(missing_ok=True)
    from mevzuat import metin_duzen as md
    if md.cop_orani(metin)[0] >= md.cop_orani(metin_yer[0])[0] and len(metin) <= len(metin_yer[0]):
        return metin_yer
    if yer is not None:
        yer["donme"] = donme
    return metin, yer


YON_COP = 0.3        # ilk okumada bu kadar anlamsız parça varsa ya da
YON_AZ_KELIME = 30   # bu kadardan az kelime çıktıysa sayfanın yönüne bakılır (yan/ters taranmış sayfa)
YON_GUVEN = 2.0      # Tesseract'ın yön güveni bundan azsa sayfa döndürülmez


def yon_gerekli(metin: str) -> bool:
    from mevzuat import metin_duzen as md
    cop, parca = md.cop_orani(metin)
    return parca < YON_AZ_KELIME or cop >= YON_COP


def yon_bul(goruntu: Path, zaman_asimi: int = SAYFA_ZAMAN_ASIMI, tek_cekirdek: bool = False) -> int:
    """Sayfayı düz okumak için gereken dönme (0, 90, 180, 270; PIL'de rotate(-dönme)). Bulunamazsa 0."""
    komut = [tesseract_yolu(), str(goruntu), "stdout", "--psm", "0", "-l", "osd"]
    if tessdata := os.environ.get("MEVZUAT_TESSDATA"):
        komut += ["--tessdata-dir", tessdata]
    ortam = {**os.environ, "OMP_THREAD_LIMIT": "1"} if tek_cekirdek else None
    try:
        sonuc = subprocess.run(komut, capture_output=True, timeout=zaman_asimi, env=ortam)
    except subprocess.TimeoutExpired:
        return 0
    cikti = sonuc.stdout.decode("utf-8", "replace")
    try:
        donme = int(re.search(r"Rotate:\s*(\d+)", cikti).group(1))
        guven = float(re.search(r"Orientation confidence:\s*([\d.]+)", cikti).group(1))
    except (AttributeError, ValueError):
        return 0  # yazı çok az, yön bulunamadı
    return donme % 360 if guven >= YON_GUVEN and donme % 360 in (90, 180, 270) else 0


def _goruntu_oku(goruntu: Path, zaman_asimi: int, tek_cekirdek: bool, duzen: bool):
    ortam = {**os.environ, "OMP_THREAD_LIMIT": "1"} if tek_cekirdek else None
    taban = goruntu.with_name(goruntu.stem + "-ocr")
    # "txt tsv" ayar dosyaları her tessdata klasöründe yok (MEVZUAT_TESSDATA), aynı ayarlar -c ile verilir.
    bicimler = ("-c", "tessedit_create_txt=1", "-c", "tessedit_create_tsv=1")
    komut = _komut(str(goruntu), str(taban), bicimler) if duzen else _komut(str(goruntu))
    try:
        sonuc = subprocess.run(komut, capture_output=True, timeout=zaman_asimi, env=ortam)
    except subprocess.TimeoutExpired as e:
        raise OcrHatasi(f"OCR {zaman_asimi} sn içinde bitmedi") from e
    if sonuc.returncode != 0:
        raise OcrHatasi(f"Tesseract hata verdi: {sonuc.stderr.decode('utf-8', 'replace')[:300]}")
    if not duzen:
        return sonuc.stdout.decode("utf-8", "replace").replace("\r\n", "\n").strip()
    txt, tsv = taban.with_suffix(".txt"), taban.with_suffix(".tsv")
    try:
        metin = txt.read_text("utf-8", "replace").replace("\r\n", "\n").strip()
        try:
            yer = satir_duzeni(tsv.read_text("utf-8", "replace"))
        except (OSError, ValueError):
            yer = None
        return metin, yer
    finally:
        txt.unlink(missing_ok=True)
        tsv.unlink(missing_ok=True)


BOSLUK_ORANI = 0.05  # satırda kelimeler arası bu kadar (sayfa genişliğine oranla) boşluk varsa ayrı parça (sağ/sol)


def satir_duzeni(tsv: str) -> dict | None:
    """Tesseract tsv çıktısından satırların sayfadaki yeri: {"g": sayfa genişliği, "y": sayfa yüksekliği, "s": [[paragraf,
    [[x0, x1, yazı], ...], üst, alt], ...]}. Satırdaki büyük boşluk ("Karar No: 1 ......... Karar Tarihi: 2") satırı
    parçalara böler. Üst/alt, okunamayan bölgenin (tablo, damga) sayfadan kesilmesi içindir (pdf_okuma.duzenli_gorunum)."""
    genislik = yukseklik = 0
    satirlar: dict[tuple, list] = {}
    dikey: dict[tuple, list] = {}
    paragraflar: dict[tuple, int] = {}
    for n, satir in enumerate(tsv.splitlines()):
        a = satir.split("\t")
        if n == 0 or len(a) < 12 or not a[0].isdigit():
            continue
        seviye, blok, par, sat = int(a[0]), int(a[2]), int(a[3]), int(a[4])
        sol, ust, gen, yuk = int(a[6]), int(a[7]), int(a[8]), int(a[9])
        if seviye == 1:
            genislik, yukseklik = gen, yuk
        elif seviye == 5 and a[11].strip():
            paragraflar.setdefault((blok, par), len(paragraflar))
            satirlar.setdefault((blok, par, sat), []).append((sol, sol + gen, a[11].strip()))
            d = dikey.setdefault((blok, par, sat), [ust, ust + yuk])
            d[0], d[1] = min(d[0], ust), max(d[1], ust + yuk)
    if not genislik or not satirlar:
        return None
    esik = BOSLUK_ORANI * genislik
    sonuc = []
    for (blok, par, sat), kelimeler in satirlar.items():
        parcalar: list[list] = []
        for x0, x1, yazi in sorted(kelimeler):
            if parcalar and x0 - parcalar[-1][1] <= esik:
                parcalar[-1][1], parcalar[-1][2] = x1, parcalar[-1][2] + " " + yazi
            else:
                parcalar.append([x0, x1, yazi])
        sonuc.append([paragraflar[(blok, par)], parcalar, *dikey[(blok, par, sat)]])
    return {"g": genislik, "y": yukseklik, "s": sonuc}


