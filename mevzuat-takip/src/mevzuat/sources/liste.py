"""Duyuru listesi sayfası olan kaynakların ortak kısmı, CSS seçicileriyle okunur.

Sayfanın nasıl indirildiği tipe göre değişir. `html` tipinde düz HTML httpx ile, `tarayici` tipinde JavaScript'le
oluşan sayfa Chromium ile indirilir. Liste ayrıştırma, tarih okuma, tarama ve içerik çıkarma ikisinde aynıdır.

Sadece listenin ilk sayfası okunur. Günlük çalışmada bu yeterli, ama iki çalışma arasında bir sayfadan
fazla duyuru çıkarsa eskiler kaçabilir. Bu durumda çalışma özetine uyarı yazılır.
"""
# Kısaca, bir duyuru listesi sayfasının HTML'ini alıp içinden "başlık, link, tarih" üçlülerini çıkaran ortak kod.
# CSS seçici, HTML içinde bir parçayı tarif eden adres demek. Örneğin "div.duyuru a" duyuru kutusundaki linki gösterir.

# logging, ekrana/loga uyarı yazmak için.
import logging
# re, düzenli ifadeler (regex). Metin içinde "02.10.2026" gibi kalıpları bulmak için.
import re
from collections.abc import Iterator
from dataclasses import dataclass
# timedelta, "1 gün", "7 gün" gibi süreler.
from datetime import date, datetime, timedelta
# urljoin, "/duyuru/5" gibi yarım linki sitenin adresiyle birleştirip tam adres yapar. urlparse, adresi parçalarına ayırır.
from urllib.parse import urljoin, urlparse

import httpx
# selectolax, HTML'i hızlıca okuyup CSS seçiciyle içinden parça bulmamızı sağlayan kütüphane.
from selectolax.lexbor import LexborHTMLParser as HTMLParser, SelectolaxError

# tr_kucuk Türkçe'ye uygun küçük harfe çevirir, büyük İ küçük i olur, büyük I küçük ı olur.
from mevzuat.filtre import tr_kucuk
# belge_icerigi, PDF ya da HTML baytlarını metne çevirir. html_metni, HTML'i düz metne çevirir.
from mevzuat.icerik import Icerik, ana_metin_html, belge_icerigi, govde_icerigi, html_metni
from mevzuat.sources.base import KayitTaslagi, TaramaAdimi

# Bu dosyaya ait log yazıcısı. Loglarda "mevzuat.sources.liste" adıyla görünür.
log = logging.getLogger(__name__)

# Ay adından ay numarasına giden sözlük, ocak 1, şubat 2 diye gider. enumerate sırayla numara verir, start=1 sayesinde 1'den başlar.
AYLAR = {ay: i for i, ay in enumerate(
    ["ocak", "şubat", "mart", "nisan", "mayıs", "haziran", "temmuz", "ağustos", "eylül", "ekim", "kasım", "aralık"],
    start=1)}
# Rakamlı tarih kalıbı, gün . ay . yıl (ayraç nokta, eğik çizgi ya da tire olabilir). Ör. 02.10.2026, 2/10/2026.
# Kalıbın başındaki ve sonundaki ek kısımlar önünde ve arkasında başka rakam olmasın demek, böylece 123.10.20261 gibi şeyler yakalanmaz.
_SAYISAL = re.compile(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{4})(?!\d)")
# Ayların üç harfli kısaltmaları, TCMB akışı "1 Eki 2026" yazıyor.
AY_KISALTMALARI = {ay[:3]: no for ay, no in AYLAR.items()}
# Yazıyla tarih kalıbı, "2 ekim 2026" ya da "2 eki. 2026". Önce tam adlar denenir, "mart" yerine "mar" yakalanmasın.
_YAZIYLA = re.compile(r"(?<!\d)(\d{1,2})\s+(" + "|".join([*AYLAR, *AY_KISALTMALARI]) + r")\.?\s+(\d{4})(?!\d)")
# Yılı yazılmamış tarih, "08 Ara" (Takasbank). Sadece metnin tamamı buysa, cümle içindeki "5 mart" tarih sayılmaz.
_YILSIZ = re.compile(r"(\d{1,2})\s+(" + "|".join([*AYLAR, *AY_KISALTMALARI]) + r")\.?")
YILSIZ_ILERI_GUN = 31  # bundan daha ileride kalan yılsız tarih geçen yılındır


# Tarihsiz listenin ilk taramasındaki checkpoint: o an listede duranlar eski sayılır.
ILK = "ILK"


# Duyuru adresi web sayfası değil belge (PDF) verdi. Uzantısız adreslerde ancak indirince anlaşılır.
class BelgeCikti(Exception):
    def __init__(self, veri: bytes, tur: str):
        super().__init__("duyuru adresi bir belge")
        self.veri, self.tur = veri, tur


# Sitenin güvenlik duvarının duyuru yerine gösterdiği sayfa. Yazısı kısadır, uzun metinde geçen aynı sözler engel sayılmaz.
_ENGEL_YAZISI = re.compile(r"web page blocked|has been blocked|erişim(?:iniz)? engellen|access denied|request blocked|"
                           r"attack id|robot olmad|not a robot|verify you are human|checking your browser|just a moment|"
                           r"güvenlik doğrulama|talebinizde bir sorun|unusual traffic")


def engel_sayfasi_mi(html: str) -> bool:
    agac = HTMLParser(html)
    for d in agac.css("script, style, noscript"):
        d.decompose()
    yazi = tr_kucuk(" ".join(agac.body.text(separator=" ").split())) if agac.body is not None else ""
    return len(yazi) < 1500 and bool(_ENGEL_YAZISI.search(yazi))


# Listeden okunan tek bir duyuru, başlık, adres, tarih.
@dataclass(frozen=True)
class Oge:
    baslik: str
    url: str
    tarih: date


# Sitedeki tarih yazısını (ör. "Yayın tarihi: 2 Ekim 2026") gerçek bir tarihe çevirir. Okuyamazsa None.
def tarih_oku(metin: str, bicim: str | None = None, bugun: date | None = None) -> date | None:
    """Tarih düğümünün metnini tarihe çevirir. Önce verilen biçim tam eşleşme olarak denenir, sonra metnin içinde
    "02.10.2026", "2.10.2026", "02-10-2026" ya da "2 Ekim 2026" gibi biçimler aranır. Yılsız "08 Ara" en son geçen
    8 Aralık sayılır (bugun verilmezse sistem tarihi). Bulunamazsa None döner."""
    # Fazla boşlukları ve satır sonlarını tek boşluğa indir.
    metin = " ".join(metin.split())
    # Ayarda özel bir tarih biçimi verilmişse (ör. "%d.%m.%Y") önce onu dene.
    if bicim:
        try:
            return datetime.strptime(metin, bicim).date()
        # Uymadıysa sorun değil, aşağıdaki genel kalıplara geç.
        except ValueError:
            pass
    try:
        # := "bul ve aynı anda m'ye ata". Rakamlı tarih bulunduysa m[1]=gün, m[2]=ay, m[3]=yıl.
        if m := _SAYISAL.search(metin):
            return date(int(m[3]), int(m[2]), int(m[1]))
        # Yoksa yazıyla tarihi ara (önce Türkçe küçük harfe çevirip).
        if m := _YAZIYLA.search(tr_kucuk(metin)):
            return date(int(m[3]), AYLAR.get(m[2]) or AY_KISALTMALARI[m[2]], int(m[1]))
        if m := _YILSIZ.fullmatch(tr_kucuk(metin)):
            bugun = bugun or date.today()
            ay, gun = AYLAR.get(m[2]) or AY_KISALTMALARI[m[2]], int(m[1])
            # 29 Şubat sadece artık yılda vardır, takvimde olan en yakın yıl alınır.
            for yil in range(bugun.year + 1, bugun.year - 4, -1):
                try:
                    aday = date(yil, ay, gun)
                except ValueError:
                    continue
                if aday <= bugun + timedelta(days=YILSIZ_ILERI_GUN):
                    return aday
    # Kalıba uyuyor ama 31 Şubat gibi takvimde olmayan bir günse tarih yok say.
    except ValueError:  # 31.02.2026 gibi
        return None
    # Hiçbir kalıp tutmadı.
    return None


# Başlığın linkini bulur. Başlığın kendisi link değilse yukarı doğru (onu saran kutulara) bakar.
def _link(baslik_dugumu, kutu) -> str | None:
    """Başlığın adresi. Başlık düğümünün kendi href'i varsa o, yoksa onu saran en yakın link alınır, öğenin kendisi de olabilir.
    Bazı sitelerde bütün kutu bir linktir ve başlık içinde düz metindir, örneğin Rekabet Kurumu'nda <a><table>… yapısı var."""
    # Başlık düğümünden başla.
    dugum = baslik_dugumu
    # Kutunun dışına çıkana kadar yukarı tırman.
    while dugum is not None:
        # Bu düğüm bir <a> (link) ise href'ini al, değilse boş.
        href = (dugum.attributes.get("href") or "").strip() if dugum.tag == "a" else ""
        # Gerçek bir adres olmalı, javascript, # ve mailto ile başlayanlar link sayılmaz.
        if href and not href.startswith(("javascript:", "#", "mailto:")):
            return href
        # Duyuru kutusunun kendisine geldik ve hâlâ link yoksa bu kutuda link yok demektir.
        if dugum.mem_id == kutu.mem_id:
            return None
        # Bir üst düğüme çık.
        dugum = dugum.parent
    return None


# Liste sayfasının HTML'inden bütün duyuruları (başlık, tam adres, tarih) çıkarır.
def parse_liste(html: str, taban_url: str, oge: str, baslik: str, tarih: str,
                tarih_bicimi: str | None = None, bugun: date | None = None) -> list[Oge]:
    """tarih boşsa listede tarih yok demektir, her duyuruya bugünün tarihi yazılır (görüldüğü gün)."""
    # Bulunan duyurular ve daha önce gördüğümüz adresler (aynısı iki kez eklenmesin).
    sonuc = []
    gorulen = set()
    # "oge" seçicisine uyan her kutu bir duyuru adayı.
    for kutu in HTMLParser(html).css(oge):
        # Kutunun içinde başlığı ve tarihi bul. css_first ilk eşleşeni verir.
        baslik_dugumu, tarih_dugumu = kutu.css_first(baslik), kutu.css_first(tarih) if tarih else None
        # Başlık varsa linkini bul.
        href = _link(baslik_dugumu, kutu) if baslik_dugumu is not None else None
        # Linki ya da tarihi olmayan kutu duyuru değildir, atla.
        if href is None or (tarih and tarih_dugumu is None):
            continue  # öğe seçicisi başka kutuları da yakalayabilir (ör. sayfa düzeni ızgarası)
        link = baslik_dugumu
        # Yarım linki tam adrese çevir.
        url = urljoin(taban_url, href)
        # Tarih yazısını gerçek tarihe çevir.
        # Gün, ay ve yıl ayrı kutulardaysa ("23" "ARA" "2026", BTK) araya boşluk konur.
        gun = tarih_oku(tarih_dugumu.text(separator=" "), tarih_bicimi, bugun) if tarih else bugun or date.today()
        # Aynı duyuru zaten eklendiyse ya da tarih okunamadıysa atla.
        if url in gorulen or gun is None:
            continue  # iç içe kutular aynı duyuruyu iki kez verebilir, tarihsiz kutu duyuru değildir
        gorulen.add(url)
        # Başlıktaki fazla boşlukları temizleyip listeye ekle.
        ad = " ".join(link.text().split())
        # Site uzun başlığı "..." ile kesmişse tamamı genelde bağlantının title özelliğinde durur.
        tam = " ".join((link.attributes.get("title") or "").split())
        if ad.endswith(("...", "…")) and tam.startswith(ad.rstrip(".… ")):
            ad = tam
        sonuc.append(Oge(baslik=ad, url=url, tarih=gun))
    return sonuc


# Duyuru sayfasından sadece asıl metnin olduğu kısmı (menü, alt bilgi hariç) alıp düz metne çevirir.
def parse_icerik(html: str, secici: str) -> str:
    return html_metni(icerik_alani(html, secici))


# Duyuru sayfasındaki metin alanının HTML'i.
def icerik_alani(html: str, secici: str) -> str:
    dugum = HTMLParser(html).css_first(secici)
    # Metin alanı bulunamadıysa site tasarımı değişmiş demektir, sessizce boş dönmek yerine hata.
    if dugum is None:
        raise ValueError(f"İçerik alanı bulunamadı ({secici!r}); site tasarımı değişmiş olabilir")
    return dugum.html


# Liste tipli bütün kaynakların ortak sınıfı. html ve tarayici tipleri bundan türer.
class ListeKaynagi:
    """Alt sınıf sadece sayfanın nasıl indirileceğini söyler, bunun için `_liste_html` ve `_detay_html` yazılır."""

    # Kaynak kurulurken çalışan fonksiyon, ayarları alıp kontrol eder ve nesneye kaydeder.
    def __init__(
        self,
        # Kaynağın kısa adı ve raporda görünen adı.
        ad: str,
        etiket: str,
        # Duyuru listesinin adresi.
        liste_url: str,
        # Seçiciler, her duyurunun kutusu, kutudaki başlık, kutudaki tarih, duyuru sayfasındaki metin alanı.
        oge: str,
        baslik: str,
        # tarih boşsa listede tarih yok, duyuru ilk görüldüğü günle kaydedilir. icerik boşsa ana metin kendiliğinden bulunur.
        tarih: str = "",
        icerik: str = "",
        # İsteğe bağlı özel tarih biçimi.
        tarih_bicimi: str | None = None,
        # Kaç gün geriye bakılsın (aşağıda açıklama var).
        ortusme_gun: int = 1,
    ):
        # Zorunlu alanların hepsini sırayla kontrol et.
        for alan, deger in (("liste_url", liste_url), ("oge", oge), ("baslik", baslik), ("tarih", tarih),
                            ("icerik", icerik)):
            # Boş bırakıldıysa hata ver.
            if not str(deger).strip():
                if alan in ("tarih", "icerik"):
                    continue
                raise ValueError(f"{alan} boş olamaz")
            # Adres dışındakiler CSS seçici, boş bir sayfada deneyerek yazımı doğru mu bakıyoruz.
            if alan != "liste_url":
                try:
                    HTMLParser("<html></html>").css(deger)
                # Lexbor yanlış yazılmış seçicide kendi hatasını (SelectolaxError) verir.
                except (ValueError, SelectolaxError) as e:
                    raise ValueError(f"{alan} seçicisi geçersiz: {deger!r}") from e
        # Kontrol geçti, ayarları nesnenin üstüne kaydet.
        self.ad = ad
        self.etiket = etiket
        self.liste_url = liste_url
        self.oge_secici = oge
        self.baslik_secici = baslik
        self.tarih_secici = tarih
        self.icerik_secici = icerik
        self.tarih_bicimi = tarih_bicimi
        # Liste sadece gün bilgisi veriyor, checkpoint gününden bu kadar geriye bakılır.
        # Tekrar gelen kayıtlar dis_id (duyuru adresi) ile elenir.
        self.ortusme = timedelta(days=ortusme_gun)

    # Liste sayfasını indirmek alt sınıfın işi. Burada yazılmadıysa çağrılınca hata verir.
    def _liste_html(self, client: httpx.Client) -> str:
        raise NotImplementedError

    # Tek duyuru sayfasını indirmek de alt sınıfın işi.
    def _detay_html(self, client: httpx.Client, url: str) -> str:
        raise NotImplementedError

    # Duyuru doğrudan bir PDF dosyasıysa onu indirir. html tipi buna adres kontrolü ekliyor.
    def _belge_indir(self, client: httpx.Client, url: str) -> httpx.Response:
        """Doğrudan PDF olan duyurunun ham dosyasını indirir. Alt sınıf adres kontrolü ekleyebilir, html tipi guvenli_url ekliyor."""
        response = client.get(url)
        response.raise_for_status()
        return response

    # Asıl tarama, listeyi oku, checkpoint'ten sonraki duyuruları seç, bir adım olarak ver.
    def tara(
        self, client: httpx.Client, checkpoint: str | None, bugun: date, simdi: datetime
    ) -> Iterator[TaramaAdimi]:
        # Liste sayfasını indir ve içinden duyuruları çıkar.
        ogeler = parse_liste(self._liste_html(client), self.liste_url, self.oge_secici, self.baslik_secici,
                             self.tarih_secici, self.tarih_bicimi, bugun)
        # Hiç duyuru bulunamadıysa.
        if not ogeler:
            # Sessizce "yeni duyuru yok" demek yerine hata, seçiciler büyük ihtimalle bozuldu. Checkpoint
            # ilerlemez, çalışma HATALI olur, yöneticiye sağlık uyarısı gider, panelde kaynakta kırmızı uyarı çıkar.
            raise ValueError(f"{self.ad}: listede hiç duyuru okunamadı; seçicileri kontrol edin")

        if not self.tarih_secici:
            yield self._tarihsiz_adim(ogeler, checkpoint, bugun)
            return

        # İlk çalıştırmada geçmiş taranmaz, bugünden başlanır.
        # esik, bundan eski duyuruların alınmayacağı tarih. Checkpoint varsa ondan 1 gün öncesi, yoksa bugün.
        esik = (date.fromisoformat(checkpoint) if checkpoint else bugun) - (self.ortusme if checkpoint else timedelta())
        bilgi = {}
        # Listedeki EN ESKİ duyuru bile eşikten yeniyse, liste sayfası dolmuş olabilir, arada kaçan duyuru olabilir.
        if min(o.tarih for o in ogeler) >= esik and checkpoint:
            log.warning("%s: listenin tamamı yeni; ilk sayfadan eski duyurular kaçmış olabilir", self.ad)
            # Bu uyarı çalışma özetine yazılır, yönetici görür.
            bilgi = {"uyari": "liste sayfası doldu, eski duyurular kaçmış olabilir"}
        # Eşikten yeni her duyuru için bir kayıt taslağı hazırla.
        kayitlar = [
            KayitTaslagi(
                # Duyurunun adresi aynı zamanda kimliği (aynısı tekrar gelirse veritabanı yakalar).
                dis_id=o.url,
                yayin_tarihi=o.tarih,
                baslik=o.baslik,
                url=o.url,
                # Raporda görünecek kaynak satırı, "Rekabet Kurumu, 02.10.2026: Başlık".
                kaynakca=f"{self.etiket}, {o.tarih:%d.%m.%Y}: {o.baslik}",
                tur="Duyuru",
            )
            for o in ogeler
            if o.tarih >= esik
        ]
        # Tek bir adım olarak ver. Checkpoint bugüne ilerler, bir dahaki tarama bugünden devam eder.
        yield TaramaAdimi(kayitlar, checkpoint=bugun.isoformat(), bilgi=bilgi)

    # Tarihi olmayan liste: hangisinin yeni olduğu tarihten değil, daha önce görülüp görülmediğinden anlaşılır.
    def _tarihsiz_adim(self, ogeler: list[Oge], checkpoint: str | None, bugun: date) -> TaramaAdimi:
        """Listedeki her duyuru verilir, önceden görülenleri veritabanı eler. İlk taramada listede duranların yeni olup
        olmadığı bilinemez, hepsi eski sayılır; sonraki taramalarda yeni çıkanlar rapora girer."""
        ilk = checkpoint in (None, ILK)
        return TaramaAdimi(
            [KayitTaslagi(dis_id=o.url, yayin_tarihi=bugun, baslik=o.baslik, url=o.url, tur="Duyuru", eski=ilk,
                          kaynakca=f"{self.etiket}, {bugun:%d.%m.%Y} (sitede görüldüğü gün): {o.baslik}")
             for o in ogeler],
            checkpoint=bugun.isoformat(),
            bilgi={"not": "listede tarih yok, bundan sonra eklenen duyurular gelecek"} if ilk else {})

    # Tek bir duyurunun tam metnini getirir.
    def icerik(self, client: httpx.Client, dis_id: str, url: str) -> Icerik:
        # Adres .pdf ile bitiyorsa duyuru bir sayfa değil, doğrudan PDF dosyası.
        if urlparse(url).path.lower().endswith(".pdf"):
            # Bazı duyurular sayfa değil doğrudan PDF (ör. TCMB'de konuşma metinleri), içerik seçicisi uygulanamaz,
            # tarayıcı da gerekmez. Dosya indirilir, PDF okuyucusundan geçer (taranmışsa OCR).
            response = self._belge_indir(client, url)
            return belge_icerigi(response.content, response.headers.get("content-type", ""))
        # Normal durum, duyuru sayfasını indir, metin alanını çıkar (alan, rapora girerse saklanacak belge olur).
        try:
            html = self._detay_html(client, url)
        except BelgeCikti as b:
            return belge_icerigi(b.veri, b.tur)
        # Uyarı sayfası duyuru metni sanılıp kaydedilmesin, sonraki taramada yeniden denenir.
        if engel_sayfasi_mi(html):
            raise ValueError(f"Site bu sayfada otomatik erişimi engelledi: {url}")
        return govde_icerigi(icerik_alani(html, self.icerik_secici) if self.icerik_secici else ana_metin_html(html))

    # "N gün öncesinden başla" denemeleri için checkpoint değeri, N gün önceki tarih (ör. "2026-09-05").
    def geriye_checkpoint(self, bugun: date, simdi: datetime, gun: int) -> str:
        return (bugun - timedelta(days=gun)).isoformat() if self.tarih_secici else ILK
