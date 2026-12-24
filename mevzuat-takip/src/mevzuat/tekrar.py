"""Aynı düzenlemenin başka kaynaktan ikinci kez rapora girmesini önler. Kaynaktan bağımsız.

Asıl kayıt Resmî Gazete sayısı bilinen kayıttır. Sonradan başka kaynaktan gelen kayıt ancak AYNI DEĞİŞİKLİĞİ anlattığı
kanıtlanırsa tekrar sayılır; mevzuatın adının aynı olması yetmez. Emin olunmayan kayıt ayrı kalır. Kanıtlar.
  - Duyuru: başlığı asıl kayıtla aynı ya da "12131 Sayılı Cumhurbaşkanı Kararı Resmî Gazete'de Yayımlandı" ve karar
    sayıları aynı. "... kararına ilişkin rehber" tekrar değildir, yeni bir belgedir.
  - Güncel metni değişen mevzuat: asıl kayıt bu mevzuatı değiştiriyor, eklenen her ifade asıl kaydın metninde geçiyor ve
    metindeki notlar aynı Resmî Gazete'yi gösteriyor. Tek bir açıklanamayan fark varsa (aynı mevzuat ertesi gün yeniden
    değişmişse, başka bir Resmî Gazete'nin değişikliği de işlenmişse) kayıt rapora ayrı girer.
Asıl kayıt ilgisiz bulunmuşsa ya da ikinci kayıt başka iş kollarına da gidecekse yine ayrı kalır.
Tekrar silinmez: ilgisiz yapılır, tekrar_id asıl kaydı gösterir ve rapor kaleminin altında "ayrıca" diye görünür.
"""

import re
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from mevzuat.db import Kayit
from mevzuat.filtre import tr_kucuk

DUYURU_GUN = 10  # duyuru asıl kayıttan en çok bu kadar gün sonra (ya da 1 gün önce) çıkar
METIN_GUN = 45  # güncel metin sitede bu kadar gecikebilir
EN_KISA_BASLIK = 20  # bundan kısa sade başlık ("Duyuru") karşılaştırılmaz
KISA_IFADE = 4  # notlu maddede bu kadar kelimelik, rakamsız ekleme aynı değişikliğin parçası sayılır
ORTUSME = 0.8  # eklenen uzun ifadenin dörtlü kelime dizilerinden asıl metinde bulunması gereken oran

# --- başlık -------------------------------------------------------------------------------------------------

# Numara etiketleri ("Tebliğ No:", "Sıra No:", "Sayı:") ve duyuru kuyruğu ("Resmî Gazete'de yayımlandı") atılır.
_NO_ETIKETI = re.compile(r"\b(?:tebliğ|sıra|seri|karar)?\s*(?:no|sayı|sayısı|numarası)\s*[:.]", re.IGNORECASE)
_DUYURU_KUYRUGU = re.compile(r"\s*(?:(?:resmi|resmî) gazete[’'`]?de\s*)?yayımlan(?:dı|mıştır)\W*$")
_KARAR_DUYURUSU = re.compile(
    r"^\W*(\d{3,5}) sayılı cumhurbaşkanı kararı(?: \d{1,2}/\d{1,2}/\d{4} tarihli ve \d{5} sayılı)?$")
_KARAR_SAYISI = re.compile(r"karar\s+sayısı\s*:?\s*(\d{3,5})\b")


def sade_baslik(baslik: str) -> str:
    """Sadece harf ve rakamlar, küçük harf. Numara etiketi atılır, numaranın kendisi kalır."""
    kucuk = _DUYURU_KUYRUGU.sub("", tr_kucuk(baslik).strip())
    return re.sub(r"[^0-9a-zçğıöşü]", "", _NO_ETIKETI.sub(" ", kucuk))


def ayni_baslik(a: str, b: str) -> bool:
    x, y = sade_baslik(a), sade_baslik(b)
    if min(len(x), len(y)) < EN_KISA_BASLIK:
        return False
    if x == y:
        return True
    # Başlıklar bazen sonda farklılaşıyor (karar sayısı yazımı gibi), ikisi de uzunsa ilk 80 harf yeterli. Ama ikisinde
    # de diğerinde olmayan numara varsa ("Seri No: 336" ve "Seri No: 337") bunlar ayrı düzenlemedir.
    n, m = set(re.findall(r"\d+", a)), set(re.findall(r"\d+", b))
    return min(len(x), len(y)) >= 80 and x[:80] == y[:80] and not (n - m and m - n)


def _duyurulan_karar(baslik: str) -> str | None:
    kucuk = tr_kucuk(baslik).strip()
    sade = _DUYURU_KUYRUGU.sub("", kucuk)
    if sade != kucuk and (m := _KARAR_DUYURUSU.match(sade.strip())):
        return m.group(1)
    m = re.search(r"\(karar\s+sayısı\s*:?\s*(\d{3,5})\)\W*$", sade)
    return m.group(1) if m else None


def _karar_sayisi(asil: Kayit) -> str | None:
    """Asıl kaydın kendi karar sayısı: başlığından, yoksa belgenin başındaki "Karar Sayısı: 12131" satırından."""
    m = _KARAR_SAYISI.search(tr_kucuk(asil.baslik)) or _KARAR_SAYISI.search(tr_kucuk((asil.icerik or "")[:400]))
    return m.group(1) if m else None


# --- güncel metin farkı ---------------------------------------------------------------------------------------

# "(Değişik:RG-16/12/2026-33462)(4)"; fark parçası notun ortasından başlayabilir ("ibare:RG-4/12/2026-33450)").
_RG_NOTU = re.compile(r"\(?[^()|]{0,40}RG\s*[-–:]\s*\d{1,2}/\d{1,2}/\d{4}\s*[-–]\s*(\d{5})\)(?:\(\d+\))?")
# Metnin sonundaki değişiklik tablosunun satırı: "7. | 15/12/2026 | 33461"
_RG_SATIRI = re.compile(r"(?:\d+\.\s*\|\s*)?(\d{1,2}/\d{1,2}/\d{4})\s*\|\s*(\d{5})\b")
_TABLO_BASLIGI = re.compile(r"yayımlandığı\s+resm[iî]\s+gazete", re.IGNORECASE)
_YURURLUK_NOTU = re.compile(r"^\W*(?:\d+\W+)?bu değişiklik (\d{1,2}/\d{1,2}/\d{4}) tarihinde yürürlüğe girer\W*$")


def _kelimeler(metin: str) -> list[str]:
    return re.findall(r"[0-9a-zçğıöşüâîû]+", tr_kucuk(metin))


class _AsilMetin:
    def __init__(self, metin: str):
        self.kelimeler = _kelimeler(metin)
        self.duz = " " + " ".join(self.kelimeler) + " "
        self.dortlu = {tuple(self.kelimeler[i:i + 4]) for i in range(len(self.kelimeler) - 3)}

    def geciyor(self, kelimeler: list[str]) -> bool:
        if not kelimeler or " " + " ".join(kelimeler) + " " in self.duz:
            return True
        diziler = [tuple(kelimeler[i:i + 4]) for i in range(len(kelimeler) - 3)]
        # Uzun ifadede küçük yazım farkı olabilir, ama rakamlar (oran, tutar, tarih) birebir geçmeli.
        return bool(diziler) and sum(d in self.dortlu for d in diziler) >= ORTUSME * len(diziler) and all(
            f" {k} " in self.duz for k in kelimeler if any(c.isdigit() for c in k))


def _ekleme_acik(parca: str, asil: _AsilMetin, sayi: str, eski: str, notlu: bool) -> bool:
    """Metne eklenen ifade asıl kayıtla açıklanıyor mu."""
    # Başka bir Resmî Gazete'nin notu yeni eklenmişse bu başka bir değişikliktir.
    if any(n != sayi and n not in eski for n in _RG_NOTU.findall(parca)):
        return False
    satirlar = _RG_SATIRI.findall(parca)
    if any(s == sayi for _, s in satirlar) and (_TABLO_BASLIGI.search(parca) or not _kelimeler(_RG_SATIRI.sub(" ", parca))):
        return True
    if m := _YURURLUK_NOTU.match(tr_kucuk(parca)):
        return asil.geciyor(_kelimeler(m.group(1)))
    for ifade in re.split(r"\|", _RG_NOTU.sub("|", parca)):
        # Tablo sıra numarası ve dipnot işareti ("5", "(4)") ifadenin parçası değildir.
        k = _kelimeler(re.sub(r"\(\d{1,2}\)", " ", ifade))
        if "|" in parca or _RG_NOTU.search(parca):
            while k and re.fullmatch(r"\d{1,2}", k[0]):
                k = k[1:]
            while k and re.fullmatch(r"\d{1,2}", k[-1]):
                k = k[:-1]
        if asil.geciyor(k):
            continue
        if not (notlu and len(k) <= KISA_IFADE and not any(c.isdigit() for x in k for c in x)):
            return False
    return True


def ayni_degisiklik(degisiklikler: list[dict], asil_metin: str, sayi: int) -> bool:
    """Güncel metindeki bütün farklar `sayi` numaralı Resmî Gazete'de yayımlanan asıl metinle açıklanıyor mu."""
    no, asil = str(sayi), _AsilMetin(asil_metin)
    # Eski kayıtlarda ekleme/çıkarma listesi yok, neyin değiştiği bilinmez.
    if not asil.kelimeler or not degisiklikler or any("giren" not in d or "cikan" not in d for d in degisiklikler):
        return False
    notlu = {d["bolum"] for d in degisiklikler if any(no in _RG_NOTU.findall(p) for p in d["giren"] or [])}
    if not notlu:
        return False
    for d in degisiklikler:
        giren, cikan = d["giren"] or [], d["cikan"] or []
        if not giren and not cikan:
            return False  # farkın ne olduğu yazılmamış
        # Sadece harf büyüklüğü ya da noktalama değişmiş.
        if [k for p in giren for k in _kelimeler(p)] == [k for p in cikan for k in _kelimeler(p)]:
            continue
        if not all(_ekleme_acik(p, asil, no, d.get("eski") or "", d["bolum"] in notlu) for p in giren):
            return False
        # Çıkarılan eski metin asıl kayıtta yazmayabilir; notlu maddede doğaldır, notsuz maddede asıl metinde geçmeli.
        if d["bolum"] not in notlu and not all(asil.geciyor(_kelimeler(_RG_NOTU.sub(" ", p))) for p in cikan):
            return False
    return True


# --- işaretleme -----------------------------------------------------------------------------------------------

def _tekrar_mi(session: Session, k: Kayit, asil: Kayit) -> bool:
    gun = (k.yayin_tarihi - asil.yayin_tarihi).days
    if k.degisiklikler:
        from mevzuat import rapor_arsivi

        if not 0 <= gun <= METIN_GUN:
            return False
        hedef = rapor_arsivi.degistirdigi(session, asil.baslik)
        return bool(hedef and k.dis_id.split("@")[0] == hedef["anahtar"]
                    and ayni_degisiklik(k.degisiklikler, asil.icerik or "", asil.sayi))
    if not -1 <= gun <= DUYURU_GUN:
        return False
    karar = _duyurulan_karar(k.baslik)
    return ayni_baslik(k.baslik, asil.baslik) or bool(karar and karar == _karar_sayisi(asil))


def asil_kayit(session: Session, k: Kayit) -> Kayit | None:
    """Kaydın anlattığı değişikliği daha önce (ya da aynı çalışmada) getiren, ilgili bulunmuş Resmî Gazete kaydı."""
    if k.sayi is not None:
        return None
    adaylar = session.scalars(
        select(Kayit).where(Kayit.kaynak != k.kaynak, Kayit.sayi.is_not(None), Kayit.ilgili.is_(True),
                            Kayit.yayin_tarihi.between(k.yayin_tarihi - timedelta(days=METIN_GUN),
                                                       k.yayin_tarihi + timedelta(days=1)))
        .order_by(Kayit.yayin_tarihi.desc(), Kayit.id.desc()))
    for asil in adaylar:
        # Asıl kaydın gitmediği iş koluna gidecek kayıt gizlenmez, o ekip haberi hiç almamış olur.
        if set(k.is_kollari or []) <= set(asil.is_kollari or []) and _tekrar_mi(session, k, asil):
            return asil
    return None


def isaretle(session: Session) -> int:
    """Henüz rapora girmemiş ilgili kayıtların tekrar olanlarını asıl kayda bağlar. İçerikler okunduktan sonra çağrılır."""
    sayac = 0
    for k in session.scalars(select(Kayit).where(Kayit.ilgili.is_(True), Kayit.rapor_id.is_(None),
                                                 Kayit.sayi.is_(None), Kayit.icerik_durumu != "BEKLIYOR")).all():
        if (asil := asil_kayit(session, k)) is not None:
            k.tekrar_id, k.ilgili = asil.id, False
            sayac += 1
    return sayac


def ayrica(session: Session, kayit_idler: list[int]) -> dict[int, list[Kayit]]:
    """Asıl kayıt → onu tekrar eden kayıtlar (rapor kaleminde "ayrıca şurada da yayımlandı" satırı için)."""
    sonuc: dict[int, list[Kayit]] = {}
    for k in session.scalars(select(Kayit).where(Kayit.tekrar_id.in_(kayit_idler)).order_by(Kayit.id)):
        sonuc.setdefault(k.tekrar_id, []).append(k)
    return sonuc
