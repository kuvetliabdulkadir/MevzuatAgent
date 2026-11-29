"""Rapora giren belgelerin arşivde arşiv kaydı gibi görünmesi.

Arşiv (arsiv_* tabloları) mevzuat.gov.tr'nin birebir kopyasıdır; Resmî Gazete'deki yönetmelik/tebliğ değişiklikleri,
kurul kararları ve kurum duyuruları orada yoktur (site değişikliği asıl metne işler, ayrı belge tutmaz). Bu belgeler
kayitlar tablosunda durur. Burada rapora girmiş (rapor_id dolu) kayıtlar arşivin liste, arama ve pencere uç noktalarına
`rapor.<kayıt no>` anahtarıyla, arşiv kaydının biçiminde katılır. Arşiv tablolarına yazılmaz: haftalık kontrol, siteden
kalkma sayımı ve teslim kontrolü bunları görmez.

Tür, kaydın türünden çıkar (siteye özel kural yok): yönetmelik → Yönetmelik, tebliğ → Tebliğ, Cumhurbaşkanı kararı →
CB Kararı ...; kalanlar (kurul/yargı kararı, andlaşma, ilan) "Diğer RG belgeleri". Arşive sadece mevzuat girer (karar
2026-11-29): kurum duyuruları ve dağıtımdan çıkarılan kalemler arşivde görünmez. Raporun reddedilmesi kalemi
arşivden çıkarmaz (ret başka nedenle de olabilir; içindeki mevzuat yine mevzuattır).
Değişiklik metni ("X Yönetmeliğinde Değişiklik Yapılmasına Dair Yönetmelik") başlığından arşivdeki X'e bağlanır.
"""

import re
import time
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from mevzuat.db import ArsivMevzuat, ArsivSurumu, Kayit, KayitOkumasi
from mevzuat.filtre import tr_kucuk
from mevzuat import turkce_ek

ONEK = "rapor."
# Arşivin kendi türlerine (arsiv.TURLER) ek olarak bu belgeler için iki tür.
EK_TURLER = {"RgDiger": "Diğer RG belgeleri (kurul ve yargı kararları, andlaşmalar, ilanlar)"}
DUYURU = "Duyuru"  # arşive girmez

# Kaydın tür adından arşiv türüne (sıra önemli: "cumhurbaşkanı kararnamesi" "karar"dan önce).
_TUR_KURALLARI = (
    ("duyuru", "Duyuru"),
    ("kanun hükmünde", "KHK"),
    ("kararname", "CumhurbaskaniKararnameleri"),
    ("genelge", "CumhurbaskanligiGenelgeleri"),
    ("cumhurbaşkanı karar", "CumhurbaskaniKararlari"),
    ("cumhurbaşkanlığı karar", "CumhurbaskaniKararlari"),
    ("yönetmeli", "TumYonetmelik"),
    ("tebli", "Teblig"),
    ("tüzü", "Tuzuk"),
    ("kanun", "Kanun"),
)


def anahtar(kayit_id: int) -> str:
    return f"{ONEK}{kayit_id}"


def kayit_no(anahtar_: str) -> int | None:
    if not anahtar_.startswith(ONEK) or not anahtar_[len(ONEK):].isdigit():
        return None
    return int(anahtar_[len(ONEK):])


def tur_kodu(k: Kayit) -> str:
    t = tr_kucuk(f"{k.tur} {k.bolum or ''}")
    for parca, kod in _TUR_KURALLARI:
        if parca in t:
            return kod
    return "RgDiger" if k.sayi else "Duyuru"  # Resmî Gazete sayısı olan belge duyuru değildir


def tur_adi(kod: str) -> str:
    from mevzuat.arsiv import TURLER
    return TURLER.get(kod) or EK_TURLER.get(kod) or kod


def _arsivde_olanlar(session: Session, kayitlar: list[Kayit]) -> set[int]:
    """Adresi arşivdeki bir mevzuata çıkan kayıtlar (mevzuat.gov.tr'den gelen değişen/yeni mevzuat): onlar zaten arşivde."""
    from mevzuat.arsiv import anahtar_bul
    adaylar = {k.id: anahtar_bul(k.url) for k in kayitlar if "mevzuat.gov.tr" in (k.url or "")}
    if not adaylar:
        return set()
    var = set(session.scalars(select(ArsivMevzuat.anahtar).where(ArsivMevzuat.anahtar.in_(set(adaylar.values())))))
    return {i for i, a in adaylar.items() if a in var}


def kayitlar(session: Session, tur: str = "", konu: str = "", icerikli: bool = False) -> list[Kayit]:
    """Arşivde gösterilecek rapor belgeleri, yeniden eskiye. `konu` "*" ise herhangi bir konuyla eşleşenler."""
    q = select(Kayit).where(Kayit.rapor_id.is_not(None), Kayit.haric.is_(False))
    if not icerikli:
        q = q.options(defer(Kayit.icerik))
    hepsi = list(session.scalars(q.order_by(Kayit.yayin_tarihi.desc(), Kayit.id.desc())))
    arsivde = _arsivde_olanlar(session, hepsi)
    sonuc = []
    for k in hepsi:
        kod = tur_kodu(k)
        if k.id in arsivde or kod == DUYURU or (tur and kod != tur):
            continue
        if konu and not (k.eslesmeler and (konu == "*" or konu in k.eslesmeler)):
            continue
        sonuc.append(k)
    return sonuc


# --- değiştirdiği mevzuat ------------------------------------------------------------------------------

_DEGISIKLIK = re.compile(r"^(.+?)\s+(?:Bazı\s+Maddelerinde\s+|Ek(?:inde|lerinde)?\s+)?(?:Değişiklik|Ek\s+Madde)", re.IGNORECASE)
_DIZIN: dict = {"zaman": 0.0, "sozluk": {}}
_DIZIN_OMRU = 600  # sn


def _kelimeler(ad: str) -> list[str]:
    ad = re.sub(r"[’'][^\s)]*", "", ad)  # "(Sıra No: 509)’nde" → "(Sıra No: 509)", "Yönetmeliği'nin" → "Yönetmeliği"
    return re.sub(rf"[^{turkce_ek.HARF}0-9]+", " ", tr_kucuk(ad)).split()


def _dizin(session: Session) -> dict:
    """Arşivdeki mevzuat adları, son kelimesi dışındaki kelimelere göre (adlar 10 dakikada bir yeniden okunur)."""
    if time.monotonic() - _DIZIN["zaman"] > _DIZIN_OMRU or not _DIZIN["sozluk"]:
        sozluk: dict = {}
        for a, ad, mulga, kalkti, rg in session.execute(select(
                ArsivMevzuat.anahtar, ArsivMevzuat.ad, ArsivMevzuat.mulga, ArsivMevzuat.kalkti, ArsivMevzuat.rg_tarihi)):
            k = _kelimeler(ad)
            if len(k) >= 2:
                sozluk.setdefault(tuple(k[:-1]), []).append((k[-1], a, ad, bool(mulga or kalkti), rg or date.min))
        _DIZIN.update(zaman=time.monotonic(), sozluk=sozluk)
    return _DIZIN["sozluk"]


def _ortak_bas(a: str, b: str) -> int:
    n = 0
    while n < min(len(a), len(b)) and a[n] == b[n]:
        n += 1
    return n


def degistirdigi(session: Session, baslik: str) -> dict | None:
    """"X Yönetmeliğinde Değişiklik Yapılmasına Dair Yönetmelik" → arşivdeki X ({anahtar, ad}) ya da None.
    Son kelimenin eki farklı olabilir (Yönetmeliğinde/Yönetmelik, Kanununda/Kanunu); diğer kelimeler aynı olmalı."""
    m = _DEGISIKLIK.match(baslik.strip())
    if not m:
        return None
    k = _kelimeler(m.group(1))
    if len(k) < 2:
        return None
    adaylar = []
    for son, a, ad, kalkmis, rg in _dizin(session).get(tuple(k[:-1]), []):
        ortak = _ortak_bas(son, k[-1])
        if son == k[-1] or ortak >= min(4, len(son)) and (ortak >= len(son) - 2):
            adaylar.append((kalkmis, -rg.toordinal(), a, ad))
    if not adaylar:
        return None
    _, _, a, ad = min(adaylar)  # yürürlükte olan, en yeni
    return {"anahtar": a, "ad": ad}


def takip_edilecekler(session: Session, bugun: date, gun: int = 30) -> set[str]:
    """Son `gun` günde Resmî Gazete'de değişikliği yayımlanan, ilgili bulunan ve o tarihten beri arşivde değişiklik
    sürümü olmayan asıl mevzuat. Günlük takip bunları her gün yeniden çeker: site metni güncelleyince v2 olur.
    Sitenin "bugün güncellenenler" listesine güvenmek gerekmez."""
    from datetime import timedelta
    q = (select(Kayit.baslik, Kayit.yayin_tarihi).where(Kayit.ilgili.is_(True), Kayit.haric.is_(False),
                                                        Kayit.sayi.is_not(None),
                                                        Kayit.yayin_tarihi >= bugun - timedelta(days=gun)))
    sonuc = set()
    for baslik, tarih in session.execute(q):
        if (d := degistirdigi(session, baslik)) is None:
            continue
        guncel = session.scalar(select(ArsivSurumu.id).where(
            ArsivSurumu.anahtar == d["anahtar"], ArsivSurumu.surum_turu == "degisiklik",
            ArsivSurumu.cekildi >= datetime.combine(tarih, datetime.min.time())).limit(1))
        if guncel is None:
            sonuc.add(d["anahtar"])
    return sonuc


def degisiklikleri(session: Session, arsiv_anahtari: str) -> list[dict]:
    """Arşivdeki bir mevzuatı değiştiren, rapora girmiş Resmî Gazete belgeleri (yeniden eskiye)."""
    sonuc = []
    for k in kayitlar(session):
        if (d := degistirdigi(session, k.baslik)) and d["anahtar"] == arsiv_anahtari:
            sonuc.append({"anahtar": anahtar(k.id), "ad": k.baslik, "rg_tarihi": k.yayin_tarihi.isoformat(),
                          "rg_sayisi": k.sayi, "rapor_id": k.rapor_id})
    return sonuc


# --- arşiv biçiminde künye, liste, arama ---------------------------------------------------------------

def kunye(session: Session, k: Kayit) -> dict:
    """arsiv._kunye_json biçimi ve rapor bilgisi."""
    kod = tur_kodu(k)
    return {"anahtar": anahtar(k.id), "ad": k.baslik, "tur": kod, "tur_adi": tur_adi(kod), "url": k.url,
            "bicim": "pdf" if (k.url or "").lower().split("?")[0].endswith(".pdf") else "html",
            "rg_tarihi": k.yayin_tarihi.isoformat(), "rg_sayisi": k.sayi, "mulga": False, "kalkti": None,
            "durum": "TAMAM" if k.icerik_durumu in ("TAMAM", "OCR_ILE_OKUNDU") else "SITEDE_YOK",
            "surum_sayisi": 1, "son_cekim": k.ilk_gorulme.isoformat(timespec="seconds"), "son_hata": None,
            "ilk_gorulme": k.ilk_gorulme.isoformat(timespec="seconds"), "kalite": "temiz",
            "konular": sorted(k.eslesmeler or {}), "degisiklik_sayisi": 0, "son_degisiklik": None,
            "rapor_id": k.rapor_id, "kaynakca": k.kaynakca, "degistirdigi": degistirdigi(session, k.baslik)}


def _durum_uyar(durum: str, surum: str) -> bool:
    """Arşiv süzgeçleri: rapor belgesi okunmuş sayılır; sürüm süzgeci (v1, son 7 gün…) sadece arşivin kendi sürümleri."""
    return durum in ("", "TAMAM") and not surum


def liste_satirlari(session: Session, ara: str = "", tur: str = "", konu: str = "", durum: str = "",
                    surum: str = "") -> list[dict]:
    """Arşivin "Adında ara"sıyla aynı: aranan ifade başlıkta (büyük/küçük harf, Türkçe İ/ı fark etmez) ya da anahtar."""
    if not _durum_uyar(durum, surum):
        return []
    ara = ara.strip()
    aranan = tr_kucuk(ara)
    return [kunye(session, k) for k in kayitlar(session, tur, konu)
            if not ara or ara == anahtar(k.id) or aranan in tr_kucuk(k.baslik)]


def metni(k: Kayit) -> str:
    """Aranan ve (okuma yoksa) gösterilen metin: okunamayan OCR satırları ayıklanmış, adresler silinmiş."""
    from mevzuat.metin_duzen import okunamayanlari_ayikla
    from mevzuat.rapor import linksiz
    return linksiz(okunamayanlari_ayikla((k.icerik or "").replace("\r\n", "\n"),
                                         ocr=k.icerik_durumu == "OCR_ILE_OKUNDU"))


def arama_sonuclari(session: Session, terimler: list[str], tur: str = "", konu: str = "") -> dict[str, dict]:
    """Arşivin "Metninde ara"sıyla aynı kural (arama.py): terimlerin hepsi aynı maddede (ek kuralıyla) ya da başlıkta.
    Dönüş anahtar → arama._sonuc biçimi; sıralama ve sayfalama arşiv sonuçlarıyla birlikte arama.ara'da yapılır."""
    from mevzuat import arama
    from mevzuat.surum import bolumler

    if not terimler:
        return {}
    sonuc = {}
    for k in kayitlar(session, tur, konu, icerikli=True):
        a = anahtar(k.id)
        baslikta = all(turkce_ek.var_mi(t, tr_kucuk(k.baslik)) for t in terimler)
        metin = metni(k)
        adaylar = [(a, ad, i, tr_kucuk(ozgun), ozgun) for i, (ad, ozgun) in enumerate(bolumler(metin).items())] if metin else []
        maddeler = arama._maddelerde_bul(adaylar, terimler).get(a, [])
        if not (baslikta or maddeler):
            continue
        maddeler = sorted(maddeler, key=lambda p: (-p["gecis"], p["sira"]))
        sonuc[a] = {"anahtar": a, "ad": k.baslik, "tur": tur_kodu(k), "rg_tarihi": k.yayin_tarihi.isoformat(),
                    "baslikta": baslikta, "madde_sayisi": len(maddeler), "gecis": sum(p["gecis"] for p in maddeler),
                    "parcalar": [{"bolum": p["bolum"], "parca": p["parca"]} for p in maddeler[:arama.MEVZUAT_BASINA_PARCA]],
                    "rapor_id": k.rapor_id}
    return sonuc


# --- arşiv penceresi --------------------------------------------------------------------------------------

def _kayit(session: Session, anahtar_: str) -> Kayit | None:
    no = kayit_no(anahtar_)
    k = session.get(Kayit, no) if no is not None else None
    return k if k is not None and k.rapor_id is not None else None


def _okuma(k: Kayit) -> str:
    """Okuması saklanmamış (eski) kayıt için okuma biçimi."""
    if k.icerik_durumu == "OCR_ILE_OKUNDU":
        return "ocr"
    return "okunamadi" if k.icerik_durumu in ("OCR_GEREKLI", "HATA") else "html"


def _kanit(k: Kayit, kelime: str) -> dict:
    icerikte = kelime.endswith(")") and "(" in kelime
    temiz = kelime.rsplit(" (", 1)[0] if icerikte else kelime
    parca = ""
    if icerikte and k.icerik:
        duz = " ".join(k.icerik.split())
        if (yer := tr_kucuk(duz).find(tr_kucuk(temiz))) >= 0:
            parca = ("…" if yer > 90 else "") + duz[max(0, yer - 90):yer + len(temiz) + 90] + "…"
    return {"kelime": temiz, "bolum": "metin", "tur": "govde" if icerikte else "baslik", "parca": parca}


def detay(session: Session, anahtar_: str) -> dict | None:
    """arsiv.detay biçimi: tek sürüm (v1, belgenin alındığı an). Okuma saklıysa (kayit_okuma) arşiv sürümünün bütün
    bilgileri: okuma biçimi, sayfalar, resimler, ekler, belgenin kopyası."""
    from mevzuat.arsiv import _ek_json
    k = _kayit(session, anahtar_)
    if k is None:
        return None
    ko = session.get(KayitOkumasi, k.id)
    metin = metni(k)
    sayfalar = (ko.sayfalar if ko else None) or []
    surum = {"surum_no": 1, "cekildi": (ko.okundu if ko else k.ilk_gorulme).isoformat(timespec="seconds"),
             "okuma": ko.okuma if ko else _okuma(k), "uzunluk": len(metin), "surum_turu": "ilk",
             "kalite": "kusurlu" if ko and ko.kusurlar else "temiz",
             "kalite_notlari": (ko.kusurlar if ko else None) or [], "okuyucu_surumu": ko.okuyucu_surumu if ko else 1,
             "pdf": bool(ko and ko.pdf_yolu), "site_pdf": bool(ko and ko.pdf_yolu),
             "site_pdf_turu": "asil" if ko and ko.pdf_yolu else None, "sayfa_kopyasi": bool(ko and ko.sayfa_yolu),
             "gorunum_var": True, "sayfa_sayisi": len(sayfalar),
             "sayfa_yontemleri": {y: sum(1 for p in sayfalar if p.get("yontem") == y)
                                  for y in {p.get("yontem") for p in sayfalar}},
             "resim_sayisi": len((ko.resimler if ko else None) or []),
             "ekler": [_ek_json(session, e) for e in ((ko.ekler if ko else None) or [])], "rg_yeni": []}
    konular = [{"konu": konu, "kanit": [_kanit(k, x) for x in kelimeler if not x.startswith("(")]}
               for konu, kelimeler in (k.eslesmeler or {}).items()]
    return {**kunye(session, k), "surumler": [surum], "konular": konular, "rg_degisiklikleri": []}


def gorunum(session: Session, anahtar_: str, taban: str) -> dict | None:
    """arsiv.gorunum biçimi: saklanan okumanın görünümü (arşivdeki gibi: tablolar, resimler, sayfa ve tablo
    görüntüleri). Okuma saklanmamışsa metinden kurulur."""
    from mevzuat.arsiv import gorunum_adresleri
    from mevzuat.html_okuma import duz_metinden_gorunum
    k = _kayit(session, anahtar_)
    if k is None:
        return None
    ko = session.get(KayitOkumasi, k.id)
    html = ko.gorunum if ko and ko.gorunum else duz_metinden_gorunum(metni(k))
    return {"anahtar": anahtar_, "surum_no": 1, "okuma": ko.okuma if ko else _okuma(k),
            "gorunum": gorunum_adresleri(html, taban), "sayfalar": (ko.sayfalar if ko else None) or []}


def metin_json(session: Session, anahtar_: str) -> dict | None:
    k = _kayit(session, anahtar_)
    if k is None:
        return None
    ko = session.get(KayitOkumasi, k.id)
    return {"anahtar": anahtar_, "surum_no": 1, "cekildi": k.ilk_gorulme.isoformat(timespec="seconds"),
            "okuma": ko.okuma if ko else _okuma(k), "metin": metni(k)}


def dosya(session: Session, anahtar_: str, tur: str = "pdf", kok=None):
    """Belgenin saklanan kopyası: (tam yol, indirme adı, biçim) ya da None. `tur` "pdf" ya da "sayfa" (HTML kopyası)."""
    from mevzuat.arsiv import _guvenli_yol
    k = _kayit(session, anahtar_)
    ko = session.get(KayitOkumasi, k.id) if k is not None else None
    yol = (ko.sayfa_yolu if tur == "sayfa" else ko.pdf_yolu) if ko is not None else None
    tam = _guvenli_yol(kok, yol) if yol else None
    if tam is None:
        return None
    return tam, f"{anahtar_}.{'html' if tur == 'sayfa' else 'pdf'}", "html" if tur == "sayfa" else "pdf"
