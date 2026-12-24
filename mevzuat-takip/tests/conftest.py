from contextlib import contextmanager

import pytest

from mevzuat import ocr


@pytest.fixture(autouse=True)
def ocr_varsayilan_kapali(request, monkeypatch):
    """Testler makinede Tesseract olup olmamasına göre farklı sonuç vermesin.
    Gerçek OCR'ı deneyen testler @pytest.mark.ocr ile işaretlenir."""
    if "ocr" not in request.keywords:
        monkeypatch.setattr(ocr, "tesseract_yolu", lambda: None)


@pytest.fixture(autouse=True)
def gecici_arsiv_klasoru(tmp_path, monkeypatch):
    """Testler projenin arşiv klasörüne (OCR önbelleği, belge kopyaları) yazmaz, okumaz."""
    monkeypatch.setenv("MEVZUAT_ARSIV_KLASORU", str(tmp_path / "arsiv"))


def turkce_ocr_var() -> bool:
    """Gerçek OCR testleri için: Tesseract VE Türkçe dil dosyası var mı?"""
    import os
    import subprocess

    yol = ocr.tesseract_yolu()
    if not yol:
        return False
    komut = [yol, "--list-langs"]
    if tessdata := os.environ.get("MEVZUAT_TESSDATA"):
        komut += ["--tessdata-dir", tessdata]
    return "tur" in subprocess.run(komut, capture_output=True, text=True).stdout.split()


@pytest.fixture(autouse=True)
def gercek_tarayici_yok(monkeypatch):
    """Testler gerçek Chromium açmaz, internete çıkmaz. Tarayıcı kaynağını deneyen testler
    tarayici.sayfa_html'i kaydedilmiş sayfalarla değiştirir."""
    from mevzuat.sources import tarayici

    def yasak(url, bekle):
        raise RuntimeError(f"Testte gerçek tarayıcı açılmaz: {url}")

    @contextmanager
    def kurulu_degil():
        raise tarayici.TarayiciYok("Testte gerçek tarayıcı açılmaz.")
        yield

    monkeypatch.setattr(tarayici, "sayfa_html", yasak)
    monkeypatch.setattr(tarayici, "ac", kurulu_degil)


@pytest.fixture(autouse=True)
def wordpress_dns_yok(monkeypatch):
    """WordPress taraması duyuru adreslerinin alan adını DNS'te arar; testler internete çıkmaz, adres var sayılır.
    Çözülemeyen adresi deneyen test bunu kendisi değiştirir."""
    from mevzuat.sources import wordpress

    monkeypatch.setattr(wordpress, "adres_cozulur", lambda host: True)


@pytest.fixture(autouse=True)
def gercek_surec_baslatma_yok(monkeypatch):
    """Zamanlayıcı testte gerçek süreç açmaz (gerçek sitelere istek atıp çalışma klasöründe mevzuat.db açıyordu)."""
    import types

    from mevzuat import zamanlama

    sahte = types.SimpleNamespace(pid=0, returncode=0, poll=lambda: 0, wait=lambda timeout=None: 0,
                                  terminate=lambda: None, kill=lambda: None)
    monkeypatch.setattr(zamanlama, "subprocess", types.SimpleNamespace(Popen=lambda *a, **k: sahte))
