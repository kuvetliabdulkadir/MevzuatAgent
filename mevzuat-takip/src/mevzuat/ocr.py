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
def _komut(goruntu_yolu: str) -> list[str]:
    # stdout sonucu dosyaya değil ekrana yazdırır, biz oradan okuyoruz. --psm 6 sayfayı düz bir yazı bloğu gibi okutur.
    komut = [tesseract_yolu(), goruntu_yolu, "stdout", "-l", DIL, "--psm", "6"]
    # Türkçe dil dosyası özel bir klasördeyse onu da söyle.
    if tessdata := os.environ.get("MEVZUAT_TESSDATA"):
        komut += ["--tessdata-dir", tessdata]
    return komut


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
def goruntu_oku(goruntu: Path, zaman_asimi: int = SAYFA_ZAMAN_ASIMI, tek_cekirdek: bool = False) -> str:
    ortam = {**os.environ, "OMP_THREAD_LIMIT": "1"} if tek_cekirdek else None
    try:
        sonuc = subprocess.run(_komut(str(goruntu)), capture_output=True, timeout=zaman_asimi, env=ortam)
    except subprocess.TimeoutExpired as e:
        raise OcrHatasi(f"OCR {zaman_asimi} sn içinde bitmedi") from e
    if sonuc.returncode != 0:
        raise OcrHatasi(f"Tesseract hata verdi: {sonuc.stderr.decode('utf-8', 'replace')[:300]}")
    return sonuc.stdout.decode("utf-8", "replace").replace("\r\n", "\n").strip()


# Bir resmi satır konumlarıyla okur (Tesseract TSV): [(yazı, sol, üst, sağ, alt)], piksel. Taranmış sayfada okunamayan
# bölgenin yerini bulmak için (pdf_okuma, taranmis_bolge).
def satir_konumlari(goruntu: Path, zaman_asimi: int = SAYFA_ZAMAN_ASIMI) -> list[tuple[str, int, int, int, int]]:
    # "tsv" ayar dosyası her tessdata klasöründe yok (tessdata_best), ayar doğrudan verilir.
    komut = _komut(str(goruntu)) + ["-c", "tessedit_create_tsv=1", "-c", "tessedit_create_txt=0"]
    try:
        sonuc = subprocess.run(komut, capture_output=True, timeout=zaman_asimi)
    except subprocess.TimeoutExpired as e:
        raise OcrHatasi(f"OCR {zaman_asimi} sn içinde bitmedi") from e
    if sonuc.returncode != 0:
        raise OcrHatasi(f"Tesseract hata verdi: {sonuc.stderr.decode('utf-8', 'replace')[:300]}")
    satirlar: dict[tuple, list] = {}
    for satir in sonuc.stdout.decode("utf-8", "replace").splitlines()[1:]:
        p = satir.split(chr(9))  # sekme
        if len(p) < 12 or p[0] != "5" or not p[11].strip():
            continue
        anahtar = (int(p[2]), int(p[3]), int(p[4]))
        sol, ust, gen, yuk = (int(x) for x in p[6:10])
        if (s := satirlar.get(anahtar)) is None:
            satirlar[anahtar] = [p[11], sol, ust, sol + gen, ust + yuk]
        else:
            s[0] += " " + p[11]
            s[1], s[2], s[3], s[4] = min(s[1], sol), min(s[2], ust), max(s[3], sol + gen), max(s[4], ust + yuk)
    return sorted((tuple(s) for s in satirlar.values()), key=lambda s: (s[2], s[1]))
