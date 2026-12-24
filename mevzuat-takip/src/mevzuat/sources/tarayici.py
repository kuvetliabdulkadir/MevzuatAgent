"""İçeriği JavaScript ile oluşan siteler. Sayfa gerçek bir tarayıcıda (Playwright ve Chromium) açılır, oluşan HTML düz
HTML tipiyle aynı şekilde okunur (sources/liste.py). Sayfa başına birkaç saniye sürer, düz HTML'i ya da veri servisi olan
kaynakta kullanılmaz. Panelde "Adresten bul" gerekirse bu tipi kendisi seçer.

Duyuruları ancak bir düğmeye ya da sekmeye basınca gösteren sayfalarda `tikla` ayarı düğmenin üstünde yazandır.

Güvenlik. Tarayıcının bütün istekleri vekil.py'den geçer, iç ağ adreslerine çıkamaz. Kendini gizlemez ve robot doğrulaması
(captcha) aşılmaz; site otomatik erişimi engelliyorsa kaynak hata verir.

Kurulum. Docker imajında hazır gelir. Docker'sız kurulumda `uv sync --extra tarayici` ve
`playwright install --with-deps --only-shell chromium`. MEVZUAT_CHROMIUM verilirse o çalıştırılabilir dosya kullanılır.
"""

import os
import threading
from collections.abc import Callable
from contextlib import contextmanager
from importlib.util import find_spec

from mevzuat.sources.liste import (  # noqa: F401 (eski içe aktarımlar)
    BelgeCikti,
    ListeKaynagi,
    Oge,
    parse_icerik,
    parse_liste,
)
from mevzuat.sources.vekil import guvenli_vekil

SAYFA_ZAMAN_ASIMI_MS = 30_000
TIKLAMA_ZAMAN_ASIMI_MS = 8_000
DOLMA_SANIYE = 8
# Aynı anda en çok bu kadar tarayıcı açılır (her biri birkaç yüz MB bellek).
_ayni_anda = threading.BoundedSemaphore(2)
# Okumaya yaramayan, sayfayı yavaşlatan istekler.
_GEREKSIZ = {"image", "media", "font"}


# Tarayıcı kurulu değil ya da açılamadı.
class TarayiciYok(ValueError):
    pass


def kurulu_mu() -> bool:
    return find_spec("playwright") is not None


class Sayfa:
    """Tarayıcıda açık tek sekme. Playwright hataları anlaşılır ValueError'a çevrilir."""

    def __init__(self, sekme):
        self._sekme = sekme
        self.durum: int | None = None

    @property
    def url(self) -> str:
        return self._sekme.url

    def html(self) -> str:
        from playwright.sync_api import Error
        try:
            return self._sekme.content()
        except Error:  # sayfa o an başka adrese geçiyor
            self.bekle(1000)
            return self._sekme.content()

    def bekle(self, ms: int) -> None:
        self._sekme.wait_for_timeout(ms)

    def ac(self, url: str) -> None:
        from playwright.sync_api import Error
        try:
            cevap = self._sekme.goto(url, wait_until="domcontentloaded", timeout=SAYFA_ZAMAN_ASIMI_MS)
        except Error as e:
            if "Download is starting" in str(e):
                raise BelgeCikti(b"", "") from e
            raise ValueError(f"Sayfa tarayıcıda açılamadı: {url} ({str(e).splitlines()[0][:150]})") from e
        self.durum = cevap.status if cevap else None

    def secici_bekle(self, secici: str) -> None:
        from playwright.sync_api import Error
        try:
            self._sekme.wait_for_selector(secici, state="attached", timeout=SAYFA_ZAMAN_ASIMI_MS)
        except Error as e:
            raise ValueError(f"Sayfada beklenen alan çıkmadı ({secici!r}); site tasarımı değişmiş ya da site otomatik "
                             f"erişimi engelliyor olabilir: {self.url}") from e

    def dolmasini_bekle(self, secici: str) -> None:
        """Alan sayfada olsa da yazısı sonradan gelebilir: istekler bitene ve yazı değişmez olana kadar bekler."""
        from playwright.sync_api import Error
        try:
            self._sekme.wait_for_load_state("networkidle", timeout=DOLMA_SANIYE * 1000)
        except Error:  # sürekli istek yapan sayfa
            pass
        onceki, ayni = -1, 0
        for _ in range(DOLMA_SANIYE):
            try:
                uzunluk = self._sekme.evaluate(
                    "s => [...document.querySelectorAll(s)].reduce((n, d) => n + d.textContent.trim().length, 0)", secici)
            except Error:  # sayfa o an başka adrese geçiyor
                uzunluk = 0
            ayni = ayni + 1 if uzunluk == onceki else 0
            if uzunluk and ayni >= 2:
                return
            onceki = uzunluk
            self.bekle(1000)

    def tikla(self, yazi: str) -> None:
        """Üstünde tam bu yazı olan görünür düğmeye, sekmeye ya da bağlantıya basar."""
        from playwright.sync_api import Error
        hedef = self._sekme.locator("button, a, [role=tab], [role=button], summary, label, li, span, div")
        hedef = hedef.get_by_text(yazi, exact=True).or_(self._sekme.get_by_role("button", name=yazi, exact=True))
        try:
            hedef.locator("visible=true").first.click(timeout=TIKLAMA_ZAMAN_ASIMI_MS)
        except Error as e:
            raise ValueError(f"Sayfadaki {yazi!r} düğmesine basılamadı; site tasarımı değişmiş olabilir") from e

    def dugmeler(self) -> list[str]:
        """Sayfayı değiştirmeyen (başka adrese gitmeyen) görünür düğme ve sekmelerin yazıları."""
        return self._sekme.evaluate("""() => {
            const sonuc = [];
            for (const d of document.querySelectorAll(
                    'button, [role=tab], [role=button], summary, a[href^="#"], a[href^="javascript"], a:not([href]), ' +
                    'input[type=button], input[type=submit]')) {
                const yazi = (d.innerText || d.value || '').trim().replace(/\\s+/g, ' ');
                if (yazi && yazi.length <= 40 && d.offsetParent !== null) sonuc.push(yazi);
            }
            return [...new Set(sonuc)];
        }""")


@contextmanager
def ac():
    """Tarayıcıyı ve boş bir sekmeyi açar, çıkınca kapatır."""
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as e:
        raise TarayiciYok("Sunucuda tarayıcı (Chromium) kurulu değil.") from e
    with _ayni_anda, guvenli_vekil() as vekil, sync_playwright() as p:
        try:
            tarayici = p.chromium.launch(
                executable_path=os.environ.get("MEVZUAT_CHROMIUM") or None, proxy={"server": vekil},
                args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"])
        except Error as e:
            raise TarayiciYok(f"Tarayıcı (Chromium) başlatılamadı: {str(e).splitlines()[0][:150]}") from e
        try:
            baglam = tarayici.new_context(locale="tr-TR", service_workers="block", accept_downloads=False)
            baglam.route("**/*", lambda r: r.abort() if r.request.resource_type in _GEREKSIZ else r.continue_())
            yield Sayfa(baglam.new_page())
        finally:
            tarayici.close()


def sayfa_html(url: str, bekle: str, tikla: str = "") -> str:
    """Sayfayı açar, gerekiyorsa düğmeye basar, `bekle` seçicisi sayfada olunca oluşan HTML'i döner."""
    with ac() as sayfa:
        sayfa.ac(url)
        if tikla:
            tikla_ve_bekle(sayfa, tikla, lambda: True)
        sayfa.secici_bekle(bekle)
        sayfa.dolmasini_bekle(bekle)
        return sayfa.html()


def tikla_ve_bekle(sayfa: Sayfa, yazi: str, tamam: Callable[[], bool], saniye: int = 6) -> bool:
    """Düğmeye basar, `tamam` doğru olana kadar bekler."""
    sayfa.tikla(yazi)
    for _ in range(saniye):
        sayfa.bekle(1000)
        if tamam():
            return True
    return False


# Tarayıcı tipi kaynak, liste.py'deki her şeyi miras alır, sadece sayfaları Chromium'la indirir.
class TarayiciKaynagi(ListeKaynagi):
    def __init__(self, *args, tikla: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self.tikla = tikla.strip()

    # Liste sayfasını aç, duyurular gelene kadar bekle.
    def _liste_html(self, client) -> str:
        return (sayfa_html(self.liste_url, self.oge_secici, self.tikla) if self.tikla
                else sayfa_html(self.liste_url, self.oge_secici))

    # Duyuru sayfasını aç, metin alanı gelene kadar bekle. Duyuru adresi sitenin kendi sayfasından geldiği için önce
    # adres kontrolünden geçer (vekil de ayrıca kontrol eder).
    def _detay_html(self, client, url: str) -> str:
        from mevzuat.kaynak_yonetimi import guvenli_url

        try:
            return sayfa_html(guvenli_url(url, semalar=("https", "http")), self.icerik_secici or "body")
        except BelgeCikti:
            cevap = self._belge_indir(client, url)
            raise BelgeCikti(cevap.content, cevap.headers.get("content-type", "")) from None

    # Doğrudan PDF olan duyuru da aynı adres kontrolünden geçer.
    def _belge_indir(self, client, url: str):
        from mevzuat.kaynak_yonetimi import guvenli_url

        return super()._belge_indir(client, guvenli_url(url, semalar=("https", "http")))
