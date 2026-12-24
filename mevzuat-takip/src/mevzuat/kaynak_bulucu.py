"""Panelden kaynak eklerken tipi ve ayarları adresten kendiliğinden bulur. Kullanıcı sadece sitenin adresini girer.

Yollar en sağlamdan en kırılgana doğru sırayla denenir, ilk uyan seçilir.
  1. WordPress API. Sayfadaki <link rel="https://api.w.org/"> etiketine, /wp-json/wp/v2/posts adresine ya da adresin kendisine bakılır.
  2. RSS ya da Atom akışı. Adresin kendisi akış olabilir, sayfada <link rel="alternate" type="...rss/atom..."> olabilir, /feed ya da /rss olabilir.
  3. Düz HTML. Sayfada tekrar eden "tarih ve başlık linki" kutuları aranır. Liste, başlık ve tarih seçicileri
     bunlardan çıkarılır ve gerçekten okuyabildiği doğrulanır. İçerik seçicisi ilk duyuru sayfalarının ana metin
     kutusundan çıkarılır ve hepsinde çalıştığı doğrulanır.
  4. Tarayıcı. Sayfa JavaScript'le doluyorsa sunucudaki Chromium'da açılır ve aynı liste orada aranır; duyurular bir
     düğmenin ya da sekmenin arkasındaysa ona basılır.
Ana sayfa ya da yanlış sayfa girilmişse sitedeki "Duyurular" bağlantıları da aynı yollarla denenir. Yine bulunamazsa
sayfadaki bağlantı listeleri örnekleriyle döner (`adaylar`), kullanıcı duyuru olanı seçer. Site otomatik erişimi
engelliyorsa (güvenlik duvarı, robot doğrulaması) bu açıkça söylenir, aşılmaya çalışılmaz.

Hiçbir şey kaydetmez. Her istek iç ağ kontrolünden geçer, yönlendirmeler de elle takip edilip kontrol edilir.
"""

# Panelde "Yeni kaynak" eklerken sadece adres girilir, bu dosya o adresin hangi tipte okunabileceğini kendisi bulur.
# Önce WordPress servisi, sonra RSS akışı, en son sayfadaki listeden seçicileri tahmin etmeyi dener.
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
# urlencode sözlüğü adres parametresine çevirir, urlsplit adresi parçalarına ayırır.
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
# Node, HTML ağacındaki tek bir düğüm (etiket).
from selectolax.lexbor import LexborHTMLParser as HTMLParser, LexborNode as Node

from mevzuat.filtre import tr_kucuk
from mevzuat.http import make_client
from mevzuat.icerik import ana_icerik_dugumu, ana_metin, gizlileri_at, html_coz
from mevzuat.kaynak_yonetimi import (
    DENE_EN_FAZLA_BAYT,
    DENE_ZAMAN_ASIMI,
    TIP_FORMLARI,
    Cozumleyici,
    guvenli_url,
)
from mevzuat.sources import tarayici
from mevzuat.sources.liste import BelgeCikti, engel_sayfasi_mi, parse_icerik, parse_liste, tarih_oku
from mevzuat.sources.rss import akis_mi, parse_akis
from mevzuat.sources.wordpress import parse_posts

# Bir adreste en fazla 3 yönlendirme takip edilir.
EN_FAZLA_YONLENDIRME = 3
EN_AZ_OGE = 3  # bundan az duyuru okunan liste "bulundu" sayılmaz
# Panelde gösterilecek örnek duyuru sayısı.
ORNEK_SAYISI = 8
ICERIK_SAYFA_SAYISI = 3  # içerik seçicisi bu kadar duyuru sayfasında denenir
# CSS sınıf/kimlik adı olarak güvenle yazılabilecek kalıp (özel karakter yok).
_SINIF = re.compile(r"^[A-Za-z_][\w-]*$")
# Özellik değeri olarak güvenle yazılabilecek kalıp.
_DEGER = re.compile(r"^[\w-]+$")


# "Bu yol uymadı" anlamında iç hata, mesajı panelde "neden olmadı" diye gösterilir.
class _Yok(Exception):
    """Bu yol uymadı. Mesaj panelde "neden olmadı" olarak gösterilir."""


# Site otomatik erişimi engelliyor.
class _Engelli(_Yok):
    pass


# İndirilen bir sayfa, son adresi, ham baytları, içerik türü ve harf kodlaması.
@dataclass
class _Sayfa:
    url: str
    veri: bytes
    tur: str
    charset: str | None

    # Baytları doğru harf kodlamasıyla yazıya çevirip verir.
    @property
    def html(self) -> str:
        return html_coz(self.veri, self.charset)


# Adresi indirir, yönlendirme varsa her yeni adresi de güvenlik kontrolünden geçirerek elle takip eder.
def _getir(client: httpx.Client, url: str, cozumle: Cozumleyici | None, semalar=("https",)) -> _Sayfa:
    """Yönlendirmeler elle takip edilir, ilki dahil her adres iç ağ kontrolünden geçer."""
    # En fazla 3 yönlendirme + 1 asıl istek.
    for _ in range(EN_FAZLA_YONLENDIRME + 1):
        # Her adımda adresi kontrol et (yönlendirme iç ağa götürmesin).
        url = guvenli_url(url, cozumle, semalar)
        r = client.get(url)
        # Yönlendirme cevabıysa yeni adrese geç.
        if r.is_redirect and "location" in r.headers:
            url = urljoin(url, r.headers["location"])
            continue
        r.raise_for_status()
        return _Sayfa(url, r.content, r.headers.get("content-type", "").lower(), r.charset_encoding)
    # Döngü bitti ama hâlâ yönlendiriyorsa vazgeç.
    raise _Yok("çok fazla yönlendirme")


# Adresin kökünü verir, örneğin "https://site.gov.tr/a/b" adresinden "https://site.gov.tr" kalır.
def _koken(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


# Panelde gösterilecek tek örnek duyuru.
def _ornek(baslik: str, tarih, url: str) -> dict:
    return {"baslik": baslik, "tarih": tarih.isoformat(), "url": url}


# ---- 1. WordPress --------------------------------------------------------------------------------------

# Birinci yol, site WordPress mi diye bakar. Olası API adreslerini sırayla dener, yazı dönen ilk adres kazanır.
def _wordpress(client, sayfa: _Sayfa, agac: HTMLParser | None, cozumle) -> dict:
    adaylar = []
    # Girilen adres zaten bir API adresi gibiyse onu dene.
    if "wp-json" in sayfa.url or sayfa.url.rstrip("/").endswith("/posts"):
        adaylar.append(sayfa.url.split("?")[0].rstrip("/"))
    # Sayfada WordPress'in "API burada" etiketi varsa ondan adres üret.
    if agac is not None:
        for link in agac.css('link[rel="https://api.w.org/"]'):
            if href := link.attributes.get("href"):
                adaylar.append(urljoin(sayfa.url, href).rstrip("/") + "/wp/v2/posts")
    # Son çare, standart WordPress adresi.
    adaylar.append(_koken(sayfa.url) + "/wp-json/wp/v2/posts")
    son_hata = "WordPress API'si yok"
    # Tekrarları atıp sırayla dene.
    for api in dict.fromkeys(adaylar):
        try:
            # Sadece birkaç yazı ve gerekli alanları iste.
            r = client.get(guvenli_url(api, cozumle) + "?" + urlencode(
                {"per_page": ORNEK_SAYISI, "_fields": "id,date,modified,title,link"}))
            # Cevap 200 ve JSON değilse bu adres değil.
            if r.status_code != 200 or "json" not in r.headers.get("content-type", ""):
                continue
            yazilar = parse_posts(r.json())
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            son_hata = f"WordPress API'si okunamadı ({e.__class__.__name__})"
            continue
        # Yazı geldiyse WordPress bulundu.
        if yazilar:
            return {"tip": "wordpress", "ayarlar": {"api_url": api},
                    "aciklama": "Sitenin WordPress veri servisi bulundu; en sağlam yol.",
                    "ornekler": [_ornek(y.baslik, y.yayin.date(), y.url) for y in yazilar]}
    raise _Yok(son_hata)


# ---- 2. RSS/Atom ---------------------------------------------------------------------------------------

# İkinci yol, sitenin RSS ya da Atom akışı var mı diye bakar.
def _rss(client, sayfa: _Sayfa, agac: HTMLParser | None, cozumle) -> dict:
    adaylar: list[str | _Sayfa] = []
    # Girilen adresin kendisi akışsa ilk aday o.
    if akis_mi(sayfa.veri):
        adaylar.append(sayfa)
    # Sayfada "alternatif: RSS" etiketi varsa adresini aday yap.
    if agac is not None:
        for link in agac.css('link[rel="alternate"]'):
            tur = (link.attributes.get("type") or "").lower()
            if ("rss" in tur or "atom" in tur) and (href := link.attributes.get("href")):
                adaylar.append(urljoin(sayfa.url, href))
    # Yaygın akış adresleri, önce girilen sayfanın altında (Reddit gibi "/.rss" dahil), sonra sitenin kökünde.
    kok = _koken(sayfa.url)
    taban = sayfa.url.split("#")[0].split("?")[0].rstrip("/")
    if taban != kok:
        adaylar += [taban + "/.rss", taban + "/feed", taban + "/rss"]
    adaylar += [kok + "/feed", kok + "/rss"]
    gorulen = set()
    # Her adayı indir, gerçekten akışsa ve içinden duyuru okunuyorsa bulundu.
    for aday in adaylar:
        try:
            akis = aday if isinstance(aday, _Sayfa) else _getir(client, aday, cozumle)
        except (httpx.HTTPError, ValueError, _Yok):
            continue
        if akis.url in gorulen or not akis_mi(akis.veri):
            continue
        gorulen.add(akis.url)
        try:
            ogeler = parse_akis(akis.veri, akis.url)
        except ValueError:
            continue
        if ogeler:
            # En yeni duyurular önce.
            ogeler.sort(key=lambda o: o.tarih, reverse=True)
            return {"tip": "rss", "ayarlar": {"akis_url": akis.url},
                    "aciklama": "Sitenin duyuru akışı (RSS/Atom) bulundu; site tasarımı değişse de bozulmaz.",
                    "ornekler": [_ornek(o.baslik, o.tarih, o.url) for o in ogeler[:ORNEK_SAYISI]],
                    "icerik_urls": _icerik_urls(ogeler)}
    raise _Yok("RSS/Atom akışı yok")


# ---- 3. düz HTML ---------------------------------------------------------------------------------------

# 3. YOL için yardımcılar. Bir düğümün basit CSS seçicisi, "div.duyuru.liste".
def _basit(d: Node) -> str:
    """etiket.sinif1.sinif2 (CSS'te kaçış gerektiren sınıflar alınmaz)."""
    siniflar = [s for s in (d.attributes.get("class") or "").split() if _SINIF.match(s)]
    return d.tag + "".join(f".{s}" for s in siniflar)


# Düğümün kimliği (id) varsa "div#icerik", yoksa basit seçici.
def _kimlikli(d: Node) -> str:
    kimlik = d.attributes.get("id") or ""
    return f"{d.tag}#{kimlik}" if _SINIF.match(kimlik) else _basit(d)


# Düğümün metni, tek satır halinde.
def _metin(d: Node) -> str:
    return " ".join(d.text(separator=" ", strip=True).split())


# Kutudaki en uzun metinli gerçek linki bulur (duyuru başlığı genelde budur).
def _baslik_linki(kutu: Node) -> Node | None:
    """Kutudaki duyuru linki. Metni en uzun olan, en az 10 karakterlik gerçek link seçilir, kutunun kendisi de olabilir."""
    en, uzunluk = None, 9
    for link in kutu.css("a[href]"):
        href = (link.attributes.get("href") or "").strip()
        if not href or href.startswith(("javascript:", "#", "mailto:")):
            continue
        if len(_metin(link)) > uzunluk:
            en, uzunluk = link, len(_metin(link))
    return en


# Bir düğümün başka bir kutunun içinde olup olmadığına bakar.
def _icinde(d: Node, kutu: Node) -> bool:
    while d is not None:
        if d.mem_id == kutu.mem_id:
            return True
        d = d.parent
    return False


# Bir hedef düğüm için olası seçiciler, sınıflı hali, özellikli hali, sadece etiket adı.
def _goreli_adaylar(hedef: Node) -> list[str]:
    adaylar = [_basit(hedef)]
    for ad, deger in hedef.attributes.items():
        if ad not in ("class", "id", "href", "style") and deger and _DEGER.match(deger):
            adaylar.append(f'{hedef.tag}[{ad}="{deger}"]')
    adaylar.append(hedef.tag)
    return list(dict.fromkeys(adaylar))


# Bütün kutularda kendi hedefini bulabilen seçiciyi seçer (en az %80'inde tutmalı).
def _goreli_secici(kutular: list[Node], hedefler: list[Node]) -> str | None:
    """Kutuların en az %80'inde kendi hedefini (ilk eşleşme olarak) bulan en dar seçici. Adaylar bütün
    hedeflerden toplanır (bir öğede sınıf eksik olabilir)."""
    adaylar = dict.fromkeys(s for h in hedefler for s in _goreli_adaylar(h))
    # Önce daha belirli (sınıflı/özellikli) seçicileri dene.
    for secici in sorted(adaylar, key=lambda s: (s == s.split(".")[0].split("[")[0], "[" in s)):
        tutan = sum(1 for k, h in zip(kutular, hedefler)
                    if (n := k.css_first(secici)) is not None and n.mem_id == h.mem_id)
        if tutan >= 0.8 * len(kutular):
            return secici
    return None


# Kutunun başlık düğümü, genelde başlık linki, kutunun tamamı linkse içindeki ilk uzun yazı.
def _baslik_dugumu(kutu: Node, tarih_idler: set[int]) -> Node | None:
    link = _baslik_linki(kutu)
    if link is None:
        return None
    if link.mem_id != kutu.mem_id:
        return link
    # Bütün kutu bir link (ör. Rekabet Kurumu, <a><table>…), başlık, tarih olmayan ve metni yeterince uzun İLK iç
    # düğüm (başlık özetten önce gelir, en uzunu seçmek bazen özeti seçer).
    for d in kutu.traverse():
        if d.mem_id in tarih_idler or d.tag in ("-text", "script", "style"):
            continue
        if len(d.text(deep=False, strip=True)) >= 10:
            return d
    return None


# 3. YOL, Sayfada tekrar eden "tarih + başlık linki" kutularını bulup liste/başlık/tarih seçicilerini çıkarır.
def liste_bul(html: str, url: str) -> dict:
    """Duyuru listesi sayfasından seçicileri bulur. {oge, baslik, tarih, ogeler} döner, bulamazsa _Yok döner.
    Önce tarihi ayrı bir alanda olan listeler aranır. Yoksa tarihi başlığın içinde yazan listeler aranır,
    örneğin Ticaret Bakanlığı'ndaki gibi "… Toplantısı - 01.10.2026"."""
    # Önce tarihi ayrı alanda olan listeleri dene, olmazsa başlığın içinde, en son bağlantının başında ya da sonunda olanları.
    ilk = None
    for tarih_yeri in ("ayri", "baslikta", "baglantida"):
        try:
            return _liste_bul(html, url, tarih_yeri)
        except _Yok as e:
            ilk = ilk or e
    raise ilk


# Adresin alan adı, "www." ve alt alan adı farkı sayılmaz (duyuru.kurum.gov.tr ile www.kurum.gov.tr aynı site).
def _site(adres: str) -> str:
    parcalar = (urlsplit(adres).hostname or "").split(".")
    return ".".join(parcalar[-3:] if len(parcalar[-1]) == 2 else parcalar[-2:])


# Bağlantının yazısı tarihle başlıyor ya da bitiyor mu ("01.07.2026 Basın Açıklaması", BDDK).
def _tarihli_baglanti(d: Node) -> bool:
    kelimeler = _metin(d).split()
    return len(kelimeler) > 3 and bool(tarih_oku(" ".join(kelimeler[:3])) or tarih_oku(" ".join(kelimeler[-3:])))


# Asıl arama. tarih_yeri: "ayri" kendi kutusunda, "baslikta" başlık yazısının içinde (ör. "... Toplantısı - 01.10.2026"),
# "baglantida" doğrudan duyuru bağlantısının içinde.
def _liste_bul(html: str, url: str, tarih_yeri: str) -> dict:
    tarih_baslikta = tarih_yeri != "ayri"
    # Sayfayı ağaca çevir, kod bloklarını sil.
    agac = HTMLParser(html)
    for d in agac.css("script, style, noscript"):
        d.decompose()
    govde = agac.body
    if govde is None:
        raise _Yok("sayfa boş")
    # Önce sayfadaki tarih gibi görünen bütün kısa yazıları bul.
    tarihler = []
    for d in govde.traverse():
        if tarih_yeri == "baglantida":
            if d.tag == "a" and _tarihli_baglanti(d):
                tarihler.append(d)
            continue
        if d.tag in ("-text", "a"):  # başlık linkindeki tarih ("… 01.10.2026 tarihli …") liste tarihi değildir
            continue
        metin = _metin(d)
        if 5 <= len(metin) <= (250 if tarih_baslikta else 40) and tarih_oku(metin):
            tarihler.append(d)
    idler = {d.mem_id for d in tarihler}
    # En içteki tarih düğümleri (üstleri de aynı tarihi içeriyor ama daha genel).
    tarihler = [d for d in tarihler if not any(c.mem_id in idler and c.mem_id != d.mem_id for c in d.traverse())]
    # Tarih başlığın içindeyse başlık düğümü tarih düğümünün kendisi olabilir.
    tarih_idler = set() if tarih_baslikta else {d.mem_id for d in tarihler}
    # Hiç tarih yoksa liste de yok.
    if not tarihler:
        raise _Yok("sayfada tarih bulunamadı")

    # Sonra her tarihin içinde bulunduğu ve başlık linki olan en küçük kutuyu bul, en fazla 8 kat yukarı çık.
    # Her tarih için onu içeren en küçük "başlık linkli" kutu, kutular yapılarına göre gruplanır.
    gruplar: dict[tuple[str, str], dict[int, tuple[Node, Node]]] = {}
    for t in tarihler:
        kutu = t
        # Aynı kutuda birden çok tarihli bağlantı varsa her duyurunun kutusu bağlantının kendisidir.
        if tarih_yeri == "baglantida" and sum(a.mem_id in idler for a in t.parent.css("a")) > 1:
            gruplar.setdefault((_basit(t), _kimlikli(t.parent)), {})[t.mem_id] = (t, t)
            continue
        for _ in range(8):
            kutu = kutu.parent
            if kutu is None or kutu.tag in ("body", "html"):
                kutu = None
                break
            if _baslik_linki(kutu) is not None:
                break
        else:
            kutu = None
        if kutu is None:
            continue
        # Kutuyu yapısına göre grupla, aynı biçimdeki kutular aynı listenin elemanlarıdır.
        imza = (_basit(kutu), _kimlikli(kutu.parent) if kutu.parent is not None else "")
        gruplar.setdefault(imza, {}).setdefault(kutu.mem_id, (kutu, t))

    # Sonra en kalabalık gruptan başlayarak her grup için seçicileri dene.
    adaylar = sorted(gruplar.items(), key=lambda g: len(g[1]), reverse=True)
    baska_sitede = None
    for (oge_basit, ebeveyn), uyeler in adaylar:
        # 3'ten az elemanlı grup liste sayılmaz (sıralı olduğu için sonrakiler de az).
        if len(uyeler) < EN_AZ_OGE:
            break
        # Her kutunun başlığını bul, başlığı olmayan kutu duyuru değildir.
        uclu = [(k, t, b) for k, t in uyeler.values() if (b := _baslik_dugumu(k, tarih_idler)) is not None]
        if len(uclu) < EN_AZ_OGE:
            continue
        kutular, tarih_dugumleri, basliklar = (list(x) for x in zip(*uclu))
        # Başlık ve tarih için bütün kutularda çalışan seçicileri bul.
        baslik = _goreli_secici(kutular, basliklar)
        tarih = _goreli_secici(kutular, tarih_dugumleri)
        if baslik is None or tarih is None:
            continue
        dede = kutular[0].parent.parent if kutular[0].parent is not None else None
        # Tercih sırası, "üst > öğe" (yeterince dar), sadece öğe (çok genel, "a" gibi), dede dahil (düzen sınıflarına
        # bağlanır, site tasarımı değişince kırılır). Bu gruptaki duyuruların sayısını tam tutan önce seçilir.
        secenekler = [f"{ebeveyn} > {oge_basit}", oge_basit]
        if dede is not None and dede.tag not in ("body", "html"):
            secenekler.append(f"{_kimlikli(dede)} > {ebeveyn} > {oge_basit}")
        sonuclar = []
        # Her öğe seçicisi adayıyla listeyi gerçekten okumayı dene, en az 3 duyuru okunmalı.
        for oge in dict.fromkeys(secenekler):
            try:
                ogeler = parse_liste(html, url, oge, baslik, tarih)
            except ValueError:
                continue
            if len(ogeler) >= EN_AZ_OGE:
                sonuclar.append((abs(len(ogeler) - len(uyeler)), secenekler.index(oge), oge, ogeler))
        # Okunan sayı gruptaki kutu sayısına en yakın (ve tercih sırası önde) olanı seç.
        if sonuclar:
            _, _, oge, ogeler = min(sonuclar, key=lambda s: s[:2])
            bulunan = {"oge": oge, "baslik": baslik, "tarih": tarih, "ogeler": ogeler}
            # Bağlantıların çoğu başka siteye gidiyorsa (video, sosyal medya kutusu) önce öteki listelere bakılır.
            if sum(_site(o.url) == _site(url) for o in ogeler) * 2 >= len(ogeler):
                return bulunan
            baska_sitede = baska_sitede or bulunan
    if baska_sitede:
        return baska_sitede
    raise _Yok("sayfada tekrar eden \"tarih + başlık linki\" kutuları bulunamadı")


# Metin alanının aranacağı duyurular, doğrudan PDF'e gidenler en sona (onlarda aranacak sayfa yok).
def _icerik_urls(ogeler) -> list[tuple[str, str]]:
    sirali = sorted(ogeler, key=lambda o: urlsplit(o.url).path.lower().endswith(".pdf"))
    return [(o.url, o.baslik) for o in sirali[:ICERIK_SAYFA_SAYISI]]


# Düğümün metni, boş olmayan satırlar listesi olarak.
def _satirlar(d: Node) -> list[str]:
    return [s for s in (" ".join(x.split()) for x in d.text(separator="\n").splitlines()) if s]


# Duyuru sayfasında asıl metnin kutusunu bulur, diğer duyuru sayfalarında da olan satırlar (menü vb.) gürültü sayılır.
def _icerik_kutusu(agac: HTMLParser, ortak: set[str]) -> Node | None:
    """Sayfaya özgü satırların (diğer duyuru sayfalarında olmayan) hepsini kapsayan en dar kutu. Menü, gizli
    KVKK penceresi, sayfa altı gibi her sayfada aynı olan metin "gürültü" sayılır."""
    govde = agac.body
    if govde is None:
        return None
    # Bu sayfaya özgü toplam yazı miktarı, çok azsa vazgeç.
    ozgu_toplam = sum(len(s) for s in _satirlar(govde) if s not in ortak)
    if ozgu_toplam < 30:
        return None
    en_iyi, en_iyi_puan = None, 0.0
    # Her kutuya puan ver, özgü yazı çok, ortak (gürültü) yazı az olan kazanır.
    for d in govde.traverse():
        if d.tag in ("-text", "script", "style", "a", "span", "p", "li", "h1", "h2", "h3", "h4", "b", "strong"):
            continue
        satirlar = _satirlar(d)
        ozgu = sum(len(s) for s in satirlar if s not in ortak)
        if ozgu < 0.6 * ozgu_toplam:  # duyurunun çoğunu kapsamayan kutu (ör. sadece başlık) değil
            continue
        gurultu = sum(len(s) for s in satirlar if s in ortak)
        puan = ozgu - 0.5 * gurultu
        if puan >= en_iyi_puan:  # eşitlikte içteki (sonra gelen) kutu, aynı metni taşıyan en dar kutu
            en_iyi, en_iyi_puan = d, puan
    return en_iyi


# Bulunan metin kutusu için seçici adayları, kendisi ya da kimliği/sınıfı olan yakın üstü.
def _icerik_adaylari(d: Node) -> list[str]:
    """Kutunun seçici adayları. Önce kutunun kendisi (id ya da sınıf), yoksa id ya da sınıfı olan en yakın üst öğe."""
    adaylar = []
    ust = d
    for _ in range(4):
        if ust is None or ust.tag in ("body", "html"):
            break
        if _SINIF.match(ust.attributes.get("id") or ""):
            adaylar.append(_kimlikli(ust))
        if ust.attributes.get("class"):
            adaylar.append(_basit(ust))
        ust = ust.parent
    return adaylar


# Metnin 3 harften uzun kelimeleri (Türkçe küçük harfle).
def _kelimeler(metin: str) -> set[str]:
    return {k for k in re.findall(r"\w+", tr_kucuk(metin)) if len(k) >= 3}


# Bulunan metin, duyurunun başlığındaki kelimelerin en az yüzde 60'ını içermeli.
def _basligi_iceriyor(metin: str, baslik: str) -> bool:
    """Duyuru sayfasında bulunan metin o duyurunun başlığını, en azından kelimelerinin çoğunu içermeli. İçermiyorsa yanlış
    alan seçilmiştir, örneğin menü ya da haber kutusu."""
    kelimeler = _kelimeler(baslik)
    return not kelimeler or len(kelimeler & _kelimeler(metin)) >= 0.6 * len(kelimeler)


# İçerik seçicisini bulur, ilk 3 duyuru sayfasını indirip karşılaştırır, hepsinde doğru metni veren seçiciyi seçer.
def icerik_secicisi_bul(client, duyurular: list[tuple[str, str]], cozumle, getir=None) -> tuple[str, str]:
    """Bütün duyuru sayfalarında (adres ve başlık) o sayfanın kendi metnini bulan seçiciyi ve ilk sayfadan bir parçayı döner.
    Sayfalar karşılaştırılır, her sayfada aynı olan metin (menü gibi) içerik sayılmaz."""
    getir = getir or (lambda u: _getir(client, u, cozumle, ("https", "http")))
    sayfalar, basliklar, belge_var, engel_var = [], [], False, False
    # İlk 3 duyuru sayfasını indir.
    for u, baslik in duyurular[:ICERIK_SAYFA_SAYISI]:
        try:
            sayfa = getir(u)
        except (httpx.HTTPError, ValueError, _Yok):
            continue
        # Duyuru web sayfası değil doğrudan PDF, metni taramada belgenin kendisinden okunur.
        if "pdf" in sayfa.tur or sayfa.veri[:5] == b"%PDF-":
            belge_var = True
            continue
        # Site bu sayfada güvenlik uyarısı gösterdi, öteki sayfalara bakılır.
        if engel_sayfasi_mi(sayfa.html):
            engel_var = True
            continue
        sayfalar.append(sayfa.html)
        basliklar.append(baslik)
    # Bütün duyurular PDF ise seçici yok, ileride sayfa olarak gelen duyurunun ana metni kendiliğinden bulunur.
    if not sayfalar and belge_var:
        return "", "Duyurular doğrudan PDF belgesi, metin taramada belgeden okunur."
    if not sayfalar:
        raise _Yok("site duyuru sayfalarında otomatik erişimi engelledi" if engel_var else "duyuru sayfaları açılamadı")
    # Her sayfanın ağacını hazırla (kod blokları ve gizli öğeler silinmiş).
    agaclar = []
    for html in sayfalar:
        agac = HTMLParser(html)
        for d in agac.css("script, style, noscript"):
            d.decompose()
        gizlileri_at(agac)
        agaclar.append(agac)
    # Her sayfanın satır kümesi (sayfalar arası ortak satırları bulmak için).
    satir_kumeleri = [set(_satirlar(a.body)) if a.body is not None else set() for a in agaclar]
    adaylar = []
    # İlk iki sayfada metin kutusunu bul, seçici adaylarını topla.
    for i, agac in enumerate(agaclar[:2]):
        if len(agaclar) > 1:
            ortak = set.intersection(*(k for j, k in enumerate(satir_kumeleri) if j != i)) & satir_kumeleri[i]
            kutu = _icerik_kutusu(agac, ortak)
        else:  # tek sayfa, karşılaştıracak başka sayfa yok, ana metin tahmini
            kutu = ana_icerik_dugumu(agac, en_az=30)
        if kutu is not None:
            adaylar += _icerik_adaylari(kutu)
    # Ana metin kendiliğinden bulunuyor mu. Başlığı metnin dışında gösteren sayfalar olabilir, çoğunda geçmesi yeter.
    ana = [ana_metin(h) for h in sayfalar]
    ana_olur = (all(len(m) >= 30 for m in ana) and len(set(ana)) == len(ana)
                and sum(_basligi_iceriyor(m, b) for m, b in zip(ana, basliklar)) * 2 > len(ana))
    # Her adayı (ve genel "article", "main" seçicilerini) bütün sayfalarda dene.
    # Karşılaştıracak ikinci sayfa yoksa seçilen kutu yalnız başlık olabilir, ana metin daha güvenli.
    for secici in dict.fromkeys([*adaylar, "article", "main"]) if len(sayfalar) > 1 or not ana_olur else ():
        try:
            metinler = [parse_icerik(h, secici) for h in sayfalar]
        except ValueError:
            continue
        # Alan sitenin menüsünü de kapsıyorsa (menüdeki sözler duyuruda geçiyor sanılır) ana metin yeğlenir.
        if ana_olur and any((k := a.css_first(secici)) is not None and k.css_first("nav, footer") for a in agaclar):
            continue
        # Her sayfada metin var, sayfalar arasında farklı (her yerde aynı olan kutu içerik değildir) ve o duyurunun
        # başlığını içeriyor.
        if (all(len(m) >= 30 for m in metinler) and len(set(metinler)) == len(metinler)
                and all(_basligi_iceriyor(m, b) for m, b in zip(metinler, basliklar))):
            return secici, metinler[0]
    # Ortak seçici yok: seçici boş kalır, taramada da ana metin okunur.
    if ana_olur:
        return "", ana[0]
    raise _Yok("duyuru sayfalarında metin alanı bulunamadı")


# 3. YOL'un kendisi, sayfadan listeyi bul, örnekleri ve içerik sayfası adreslerini hazırla.
def _html(client, sayfa: _Sayfa, agac: HTMLParser | None, cozumle) -> dict:
    if agac is None:
        raise _Yok("adres bir web sayfası değil")
    if not sayfa.url.startswith("https://"):
        raise _Yok("liste sayfası https değil")
    liste = liste_bul(sayfa.html, sayfa.url)
    ogeler = sorted(liste["ogeler"], key=lambda o: o.tarih, reverse=True)
    return {"tip": "html", "ayarlar": {"liste_url": sayfa.url, "oge": liste["oge"], "baslik": liste["baslik"],
                                       "tarih": liste["tarih"]},
            "aciklama": f"Sayfadaki duyuru listesi okundu ({len(ogeler)} duyuru). Site tasarımı değişirse "
                        "ayarların güncellenmesi gerekir.",
            "ornekler": [_ornek(o.baslik, o.tarih, o.url) for o in ogeler[:ORNEK_SAYISI]],
            "icerik_urls": _icerik_urls(ogeler)}


# ---- 4. tarayıcı ----------------------------------------------------------------------------------------

# Robot doğrulaması kutusu. Ancak liste bulunamadıysa ve sayfada başka yazı yoksa engel sayılır.
_CAPTCHA = 'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="challenges.cloudflare"], .g-recaptcha, .h-captcha, .cf-turnstile'
_ENGEL_KODLARI = {401, 403, 406, 429}
ENGEL_ACIKLAMASI = ("Bu site otomatik erişimi engelliyor (güvenlik duvarı ya da robot doğrulaması), bu yüzden kendiliğinden "
                    "takip edilemez. Sitenin RSS ya da veri servisi adresi varsa onu girin.")
# Duyuruları gösteren düğme ve sekmelerin yazısı.
_DUGME = re.compile(r"duyuru|haber|basın a|kurul karar|tümünü|tümü$|listele|göster|sorgula|^ara$")
_DUGME_DEGIL = re.compile(r"giriş|çerez|kabul|kapat|menü|sil|gönder|kaydet|english")
DUGME_SAYISI = 4
TARAYICI_BEKLEME = 10  # sn, duyuruların sayfaya gelmesi için
BUTCE = 60.0  # sn, bütün aramanın süresi


def _engelli_mi(html: str, durum: int | None = None) -> bool:
    if durum in _ENGEL_KODLARI:
        return True
    if engel_sayfasi_mi(html):
        return True
    agac = HTMLParser(html)
    for d in agac.css("script, style"):
        d.decompose()
    return bool(agac.css_first(_CAPTCHA)) and agac.body is not None and len(_metin(agac.body)) < 1500


def _tarayici_sayfasi(sekme: "tarayici.Sayfa") -> _Sayfa:
    return _Sayfa(sekme.url, sekme.html().encode("utf-8"), "text/html", "utf-8")


def _liste_var_mi(sekme: "tarayici.Sayfa") -> bool:
    try:
        liste_bul(sekme.html(), sekme.url)
    except _Yok:
        return False
    return True


# Sayfayı açar, duyuru listesi gelene ya da sayfa değişmeyi bırakana kadar bekler.
def _tarayicida_ac(sekme: "tarayici.Sayfa", adres: str, cozumle) -> bool:
    try:
        sekme.ac(guvenli_url(adres, cozumle))
    except (ValueError, BelgeCikti) as e:
        raise _Yok(str(e)) from e
    onceki, ayni = 0, 0
    for _ in range(TARAYICI_BEKLEME):
        sekme.bekle(1000)
        if _liste_var_mi(sekme):
            return True
        uzunluk = len(sekme.html())
        ayni = ayni + 1 if uzunluk == onceki else 0
        onceki = uzunluk
        if ayni >= 4:
            break
    return False


# Duyuru sayfası tarayıcıda açılır, taramada da öyle okunacak.
def _tarayici_detay(sekme: "tarayici.Sayfa", client, cozumle) -> Callable[[str], _Sayfa]:
    def getir(u: str) -> _Sayfa:
        if urlsplit(u).path.lower().endswith(".pdf"):
            return _Sayfa(u, b"%PDF-", "application/pdf", None)
        try:
            sekme.ac(guvenli_url(u, cozumle, ("https", "http")))
        except BelgeCikti:
            return _Sayfa(u, b"%PDF-", "application/pdf", None)
        sekme.dolmasini_bekle("body")
        return _tarayici_sayfasi(sekme)
    return getir


# Dördüncü yol, sayfayı tarayıcıda açar. Liste yoksa duyuruları açan düğmelere basmayı dener.
def _tarayici_yolu(sekme: "tarayici.Sayfa", client, adres: str, cozumle, dugmeler: bool, bitis: float) -> dict:
    tikla = ""
    if not _tarayicida_ac(sekme, adres, cozumle):
        if _engelli_mi(sekme.html(), sekme.durum):
            raise _Engelli("site otomatik erişimi engelliyor")
        adaylar = [y for y in sekme.dugmeler() if _DUGME.search(tr_kucuk(y)) and not _DUGME_DEGIL.search(tr_kucuk(y))]
        for yazi in adaylar[:DUGME_SAYISI] if dugmeler else ():
            if time.monotonic() > bitis:
                break
            try:
                if tarayici.tikla_ve_bekle(sekme, yazi, lambda: _liste_var_mi(sekme)):
                    tikla = yazi
                    break
                if sekme.url.split("#")[0] != adres.split("#")[0]:
                    sekme.ac(guvenli_url(adres, cozumle))
            except (ValueError, BelgeCikti):
                continue
    sonuc = _html(client, _tarayici_sayfasi(sekme), HTMLParser(sekme.html()), cozumle)
    sonuc["tip"] = "tarayici"
    if tikla:
        # Düğmeye girilen sayfada basılır, sayfanın son adresinde değil.
        sonuc["ayarlar"] |= {"liste_url": adres, "tikla": tikla}
    sonuc["aciklama"] = "Bu sitenin duyuruları JavaScript ile yükleniyor, sayfa tarayıcıda açılarak okunacak. " + sonuc["aciklama"]
    return sonuc


# ---- sitedeki duyuru sayfası ve kullanıcının seçeceği listeler ------------------------------------------

_DUYURU_BAGLANTISI = re.compile(r"(?:(?:tüm|bütün|basın|genel|kurum)\s+)?duyuru(?:lar|lar[ıi]|lar[ıi]m[ıi]z)?(?:\s+ve\s+haberler)?|"
                                r"haberler\s+(?:ve|&)\s+duyurular|(?:tüm\s+)?haberler|basın\s+(?:açıklamaları|bültenleri)")
BAGLANTI_SAYISI = 3
ADAY_SAYISI = 4
ADAY_ORNEK = 4


def _karsilama_gec(client, sayfa: _Sayfa, cozumle) -> _Sayfa:
    """Birkaç bağlantılı karşılama sayfasıysa "Ana sayfayı ziyaret et" bağlantısının gittiği sayfa."""
    if "html" not in sayfa.tur or urlsplit(sayfa.url).path.strip("/"):
        return sayfa
    baglantilar = HTMLParser(sayfa.html).css("a[href]")
    if len(baglantilar) <= 15:
        for a in baglantilar:
            adres = urljoin(sayfa.url, a.attributes["href"] or "")
            if "ana sayfa" in tr_kucuk(_metin(a)) and _site(adres) == _site(sayfa.url) and adres != sayfa.url:
                try:
                    return _getir(client, adres, cozumle)
                except (httpx.HTTPError, _Yok):
                    break
    return sayfa


def _duyuru_baglantilari(agac: HTMLParser, url: str) -> list[str]:
    """Sayfadaki "Duyurular", "Tüm Duyurular", "Haberler" gibi bağlantılar (aynı site). Duyuru yazanlar önce."""
    bulunan: dict[str, int] = {}
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    for a in agac.css("a[href]"):
        yazi = tr_kucuk(_metin(a)).strip(" :»›>")
        # Yazısı "Tümünü gör" olsa da adresi /duyurular ile bitiyorsa duyuru sayfasıdır.
        yol = urlsplit(a.attributes.get("href") or "").path.rstrip("/").lower()
        if yol.endswith(("/duyurular", "/tum-duyurular", "/duyuru")):
            yazi = "tüm duyurular"
        elif not _DUYURU_BAGLANTISI.fullmatch(yazi):
            continue
        adres = urljoin(url, (a.attributes.get("href") or "").strip()).split("#")[0]
        p = urlsplit(adres)
        if p.scheme != "https" or (p.hostname or "").removeprefix("www.") != host or adres.rstrip("/") == url.split("#")[0].rstrip("/"):
            continue
        sira = 0 if yazi.startswith(("tüm duyuru", "bütün duyuru")) else 1 if "duyuru" in yazi else 2
        bulunan[adres] = min(sira, bulunan.get(adres, 9))
    return sorted(bulunan, key=bulunan.get)[:BAGLANTI_SAYISI]


def aday_listeler(html: str, url: str) -> list[dict]:
    """Sayfada aynı biçimde tekrar eden bağlantı listeleri, uzun yazılılar önce. Tarih aranmaz; hangisinin duyuru olduğunu
    kullanıcı örneklere bakarak seçer."""
    agac = HTMLParser(html)
    for d in agac.css("script, style, noscript, nav, footer"):
        d.decompose()
    gruplar: dict[tuple[str, str], list[Node]] = {}
    for a in agac.css("a[href]"):
        if len(_metin(a)) < 20 or a.parent is None or _baslik_linki(a) is None:
            continue
        kutu = a if len(a.parent.css("a[href]")) > 1 or a.parent.tag == "body" else a.parent
        gruplar.setdefault((f"{_kimlikli(kutu.parent)} > {_basit(kutu)}", _basit(a)), []).append(a)
    adaylar = []
    for (oge, baslik), uyeler in gruplar.items():
        if len(uyeler) < EN_AZ_OGE:
            continue
        try:
            ogeler = parse_liste(html, url, oge, baslik, "")
        except ValueError:
            continue
        if len(ogeler) >= EN_AZ_OGE:
            ortalama = sum(len(o.baslik) for o in ogeler) / len(ogeler)
            if ortalama < 20:  # "Görevimiz", "Organizasyon" gibi menü
                continue
            adaylar.append((min(ortalama, 100) * min(len(ogeler), 10), oge, baslik, ogeler))
    adaylar.sort(key=lambda a: -a[0])
    return [{"ayarlar": {"liste_url": url, "oge": oge, "baslik": baslik},
             "ornekler": [_ornek(o.baslik, o.tarih, o.url) for o in ogeler[:ADAY_ORNEK]]}
            for _, oge, baslik, ogeler in adaylar[:ADAY_SAYISI]]


# ---- hepsi ---------------------------------------------------------------------------------------------

# Denenecek yolların sırası (en sağlamdan en kırılgana).
_YOLLAR: list[tuple[str, Callable]] = [("WordPress API", _wordpress), ("RSS/Atom akışı", _rss), ("Düz HTML listesi", _html)]


# Hiçbir yol bulamazsa sayfa JavaScript ile mi doluyor diye bakar, öyleyse kullanıcıya bunu söyleriz.
def _javascript_mi(sayfa: _Sayfa, adimlar: list[dict]) -> bool:
    """Listenin sayfaya JavaScript'le sonradan yüklenip yüklenmediğine bakar. "JavaScript'i açın" yazısı varsa ya da betik çok ve sayfada
    hiç tarih yoksa öyle sayılır. Bu durumda menüler düz HTML'de olsa da duyuru listesi yoktur."""
    agac = HTMLParser(sayfa.html)
    betik = len(agac.css("script"))
    for d in agac.css("script, style"):
        d.decompose()
    gorunen = " ".join((agac.body.text(separator=" ") if agac.body else "").split()).lower()
    tarihsiz = any(a["not"] == "sayfada tarih bulunamadı" for a in adimlar)
    return "enable javascript" in gorunen or "javascript'i" in gorunen or (betik >= 3 and (tarihsiz or len(gorunen) < 400))


# Asıl fonksiyon bu. Adresi alır, üç yolu sırayla dener, ilk bulunanı ya da neden bulunamadığını döner.
def bul(adres: str, client: httpx.Client | None = None, cozumle: Cozumleyici | None = None) -> dict:
    """Bir sözlük döner. Alanları bulundu, tip, tip_etiketi, ayarlar, aciklama, onerilen_ad, ornekler, icerik_ornegi ve adimlar.
    adimlar her biri yol, sonuc ve not alanı olan bir listedir. Adrese hiç ulaşılamazsa ValueError verir."""
    # Adres "www.kurum.gov.tr" ya da http:// ile yapıştırılmış olabilir.
    adres = adres.strip()
    if adres and "://" not in adres:
        adres = "https://" + adres
    adres = re.sub(r"^http://", "https://", adres, flags=re.I)
    # İstemci verilmediyse kısa zaman aşımlı, boyut sınırlı kendi istemcimizi aç.
    kendi = client is None
    client = client or make_client(zaman_asimi=DENE_ZAMAN_ASIMI, en_fazla_bayt=DENE_EN_FAZLA_BAYT)
    try:
        yollar = _YOLLAR
        adimlar = []
        engel, engel_kodu = None, None
        try:
            # Adresi indir, ulaşılamıyorsa anlaşılır hata.
            try:
                sayfa = _getir(client, adres, cozumle)
            except httpx.HTTPStatusError as e:
                kok = urljoin(adres, "/")
                if e.response.status_code != 404 or adres == kok:
                    raise
                # Sayfa kaldırılmış ya da adres yanlış yazılmış, sitenin ana sayfasından duyuru sayfası aranır.
                adimlar.append({"yol": "Sayfa", "sonuc": "yok", "not": "böyle bir sayfa yok (404), sitenin ana sayfasından aranıyor"})
                try:
                    sayfa = _getir(client, kok, cozumle)
                except httpx.HTTPError:
                    raise e from None
            sayfa = _karsilama_gec(client, sayfa, cozumle)
        except _Yok as e:
            raise ValueError(f"Adres açılamadı: {e}") from e
        except httpx.HTTPStatusError as e:
            # Site sayfayı engelledi ya da sayfa yok (403, 404). Akış adresleri yine açık olabilir, sadece onları dene.
            engel, engel_kodu = ValueError(f"Adrese ulaşılamadı: {e.__class__.__name__} ({e})"), e.response.status_code
            sayfa = _Sayfa(adres, b"", "", None)
            yollar = [y for y in _YOLLAR if y[1] is _rss]
            adimlar.append({"yol": "Sayfa", "sonuc": "yok",
                            "not": f"sayfa açılmadı ({e.response.status_code}), sadece akış adresleri denendi"})
        except httpx.TimeoutException as e:
            raise ValueError("Adrese ulaşılamadı: site zamanında yanıt vermedi. Birkaç dakika sonra yeniden deneyin.") from e
        except httpx.HTTPError as e:
            raise ValueError(f"Adrese ulaşılamadı: {e.__class__.__name__} ({e})") from e
        # Sayfa akış ya da JSON değilse HTML ağacına çevir.
        agac = None if engel or akis_mi(sayfa.veri) or "json" in sayfa.tur else HTMLParser(sayfa.html)
        # Sayfanın <title>'ı önerilen ad olarak kullanılır.
        baslik = agac.css_first("title") if agac is not None else None
        onerilen = " ".join(baslik.text().split())[:100] if baslik is not None else ""
        bitis = time.monotonic() + BUTCE

        # Bir yolu dener, sonucu "adımlar" listesine yazar (panelde gösteriliyor). Bulunduysa panelin istediği cevabı döner.
        def dene(ad: str, yol: Callable[[], dict], getir=None) -> dict | None:
            try:
                sonuc = yol()
                icerik_ornegi = None
                # HTML, RSS ve tarayıcı için içerik seçicisini de bulmaya çalış.
                if "icerik_urls" in sonuc:
                    try:
                        secici, icerik_ornegi = icerik_secicisi_bul(client, sonuc.pop("icerik_urls"), cozumle, getir)
                    except _Yok as e:
                        if sonuc["tip"] != "rss":
                            raise _Yok(f"liste bulundu ama {e}") from e
                    else:
                        sonuc["ayarlar"] |= {"icerik": secici} if secici else {}
            except _Yok as e:
                adimlar.append({"yol": ad, "sonuc": "yok", "not": str(e)})
                if isinstance(e, _Engelli):
                    raise
                return None
            except httpx.HTTPError as e:
                adimlar.append({"yol": ad, "sonuc": "yok", "not": f"istek başarısız ({e.__class__.__name__})"})
                return None
            adimlar.append({"yol": ad, "sonuc": "bulundu", "not": sonuc["aciklama"]})
            return {"bulundu": True, **sonuc, "tip_etiketi": TIP_FORMLARI[sonuc["tip"]].etiket,
                    "onerilen_ad": onerilen, "icerik_ornegi": (icerik_ornegi or "")[:500] or None, "adimlar": adimlar}

        def baska_sayfa(adres: str) -> dict:
            s = _getir(client, adres, cozumle)
            return _html(client, s, HTMLParser(s.html), cozumle)

        baglantilar = _duyuru_baglantilari(agac, sayfa.url) if agac is not None else []
        # Ana sayfa girildiyse önce sitenin duyuru sayfasına bakılır, ana sayfadaki liste haber kutusu olabilir.
        ana_sayfa = urlsplit(sayfa.url).path.strip("/").lower() in ("", "tr", "index.html", "index.aspx", "anasayfa", "default.aspx")

        def baglantilari_dene() -> dict | None:
            for adres_ in baglantilar:
                if time.monotonic() < bitis and (r := dene(f"Sitedeki duyuru sayfası ({adres_})", lambda: baska_sayfa(adres_))):
                    return r
            return None

        for ad, yol in yollar:
            if yol is _html and ana_sayfa and (r := baglantilari_dene()):
                return r
            if r := dene(ad, lambda: yol(client, sayfa, agac, cozumle)):
                return r
        # Sayfa açılmamıştı ve akış da bulunamadıysa asıl hatayı ver.
        if engel:
            if engel_kodu in _ENGEL_KODLARI:
                return {"bulundu": False, "aciklama": ENGEL_ACIKLAMASI, "onerilen_ad": onerilen, "adimlar": adimlar}
            raise engel
        if agac is None:
            return {"bulundu": False, "aciklama": "Otomatik bulunamadı; duyuruların listelendiği web sayfasının adresini girin.",
                    "onerilen_ad": onerilen, "adimlar": adimlar}

        # Düz sayfada yoksa tarayıcıda aç. Engel sayfası geldiyse tarayıcıyla zorlanmaz.
        engelli = duz_engelli = _engelli_mi(sayfa.html)
        javascript = _javascript_mi(sayfa, adimlar)
        aday_html, aday_url, aday_tip = sayfa.html, sayfa.url, "html"
        if not engelli:
            try:
                with tarayici.ac() as sekme:
                    getir = _tarayici_detay(sekme, client, cozumle)
                    # Ana sayfada kendi listesi değil önce duyuru sayfası aranır (düz sayfada bağlantı görünmüyor olabilir).
                    if ana_sayfa:
                        _tarayicida_ac(sekme, sayfa.url, cozumle)
                        baglantilar = baglantilar or _duyuru_baglantilari(HTMLParser(sekme.html()), sekme.url)
                        for adres_ in baglantilar[:2]:
                            if r := dene(f"Tarayıcıda açma ({adres_})",
                                         lambda: _tarayici_yolu(sekme, client, adres_, cozumle, False, bitis), getir):
                                return r
                    if r := dene("Tarayıcıda açma", lambda: _tarayici_yolu(sekme, client, sayfa.url, cozumle, True, bitis), getir):
                        return r
                    if javascript:
                        _tarayicida_ac(sekme, sayfa.url, cozumle)
                        aday_html, aday_url, aday_tip = sekme.html(), sekme.url, "tarayici"
                        baglantilar = baglantilar or _duyuru_baglantilari(HTMLParser(aday_html), aday_url)
                    if not ana_sayfa and (r := baglantilari_dene()):
                        return r
                    for adres_ in baglantilar[:2] if not ana_sayfa and time.monotonic() < bitis else ():
                        if r := dene(f"Tarayıcıda açma ({adres_})",
                                     lambda: _tarayici_yolu(sekme, client, adres_, cozumle, False, bitis), getir):
                            return r
            except _Engelli:
                engelli = True
            except tarayici.TarayiciYok as e:
                adimlar.append({"yol": "Tarayıcıda açma", "sonuc": "yok", "not": str(e)})
                if not ana_sayfa and (r := baglantilari_dene()):
                    return r
            except _Yok as e:
                adimlar.append({"yol": "Tarayıcıda açma", "sonuc": "yok", "not": str(e)})
        # Hiçbir yol olmadı, sayfadaki listeleri kullanıcıya göster. Site yalnız tarayıcıyı engelliyorsa düz sayfadakiler.
        adaylar = [{**a, "tip": aday_tip} for a in aday_listeler(aday_html, aday_url)
                   ] if aday_url.startswith("https://") and not duz_engelli else []
        if engelli and not adaylar:
            aciklama = ENGEL_ACIKLAMASI
        elif adaylar:
            aciklama = "Duyuru listesi kendiliğinden seçilemedi. Aşağıdakilerden hangisi duyurular ise onu seçin."
        elif javascript:
            aciklama = ("Duyuru listesi bu sayfaya JavaScript'le sonradan yükleniyor ve okunamadı. Duyuruların listelendiği "
                        "sayfanın adresini girdiğinizden emin olun; sitenin RSS adresi varsa onu da girebilirsiniz.")
        else:
            aciklama = "Bu sayfada duyuru listesi bulunamadı. Duyuruların listelendiği sayfayı açıp adresini buraya yapıştırın."
        return {"bulundu": False, "aciklama": aciklama, "onerilen_ad": onerilen, "adimlar": adimlar, "adaylar": adaylar}
    finally:
        if kendi:
            client.close()
