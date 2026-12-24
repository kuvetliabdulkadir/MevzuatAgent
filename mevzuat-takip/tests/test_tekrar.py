"""Aynı düzenleme ikinci kez rapora girmez; yeni sürüm, başka değişiklik ve emin olunmayan kayıt ayrı kalır."""

from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from mevzuat import pipeline, rapor, rapor_arsivi, tekrar
from mevzuat.db import ArsivMevzuat, Calisma, Kayit, Rapor, init_db

RG_METNI = """16 Aralık 2026 Resmî Gazete Sayı : 33462 TEBLİĞ
MADDE 1- Vergi Usul Kanunu Genel Tebliği (Sıra No: 465)'nin 3 üncü maddesi aşağıdaki şekilde değiştirilmiştir.
"ÖKC firmaları tarafından, Bakanlıktan onay alınarak imal veya ithal edilen cihazlar için ceza oranı yüzde 25 olarak uygulanır."
MADDE 2- Bu Tebliğ 1/1/2027 tarihinde yürürlüğe girer."""
ANA = "Vergi Usul Kanunu Genel Tebliği (Sıra No: 465)"


def _fark(bolum="Madde 3", giren=(), cikan=(), eski=""):
    return {"bolum": bolum, "tur": "değişti", "eski": eski, "yeni": "", "giren": list(giren), "cikan": list(cikan)}


NOTLU = _fark(giren=["(Değişik:RG-16/12/2026-33462)", "ceza oranı yüzde 25 olarak uygulanır"], cikan=["eski oran yüzde 10"])


@pytest.mark.parametrize("farklar", [
    [NOTLU],
    # Sitenin eklediği dipnot, değişiklik tablosu satırı ve harf büyüklüğü yeni bilgi değildir.
    [NOTLU, _fark("Madde 13", ["7. | 16/12/2026 | 33462"]), _fark("Madde 9", ["Hükmünün"], ["hükmünün"]),
     _fark("Madde 10", ["(5) Bu değişiklik 1/1/2027 tarihinde yürürlüğe girer."])],
    # Fark parçası notun ortasından başlayabilir.
    [_fark(giren=["ibare:RG-16/12/2026-33462)", "Bakanlıktan onay alınarak"])],
])
def test_ayni_degisiklik(farklar):
    assert tekrar.ayni_degisiklik(farklar, RG_METNI, 33462)


@pytest.mark.parametrize("farklar", [
    # Aynı tebliğ ertesi gün yeniden değişti: metin Resmî Gazete'dekinde yok.
    [_fark("Madde 4", ["müşteri yetkili servise yönlendirilecektir"], ["müşteri servise yönlendirilir"])],
    [NOTLU, _fark("Madde 4", ["müşteri yetkili servise yönlendirilecektir"])],
    # Başka bir Resmî Gazete'nin değişikliği de işlenmiş.
    [NOTLU, _fark("Madde 5", ["(Ek:RG-20/12/2026-33466)"])],
    # Oran Resmî Gazete'dekinden farklı.
    [_fark(giren=["(Değişik:RG-16/12/2026-33462)", "ceza oranı yüzde 30 olarak uygulanır"])],
    # Notsuz maddeden açıklaması olmayan hüküm çıkarılmış.
    [NOTLU, _fark("Madde 6", cikan=["Mükelleflere altı ay ek süre verilir"])],
    # Eski biçim kayıt, neyin eklendiği yazılı değil.
    [{"bolum": "Madde 3", "tur": "değişti", "eski": "a", "yeni": "(Değişik:RG-16/12/2026-33462) b"}],
    [],
])
def test_yeni_degisiklik_tekrar_sayilmaz(farklar):
    assert not tekrar.ayni_degisiklik(farklar, RG_METNI, 33462)


def test_baslikta_numara_farkliysa_ayni_degildir():
    uzun = "Gelir Vergisi Genel Tebliği (Seri No: 309)'nde Değişiklik Yapılmasına Dair Uzun Adlı Bir Tebliğ Daha Yayımlanması Hakkında (Seri No: {})"
    assert not tekrar.ayni_baslik(uzun.format(336), uzun.format(337))
    assert tekrar.ayni_baslik(uzun.format(336), uzun.format(336).replace("Seri No: 336", "Sayı: 336"))


@pytest.fixture
def s():
    rapor_arsivi._DIZIN.update(zaman=0.0, sozluk={})
    engine = create_engine("sqlite://")
    init_db(engine)
    with Session(engine) as s:
        s.add(Calisma(id=1, baslangic=datetime(2026, 12, 16, 7), durum="BASARILI", ozet={}))
        s.commit()
        yield s
    rapor_arsivi._DIZIN.update(zaman=0.0, sozluk={})


def _kayit(s, kaynak, dis_id, baslik, gun=16, sayi=None, icerik="metin", is_kollari=("Vergi",), ilgili=True, farklar=None):
    k = Kayit(kaynak=kaynak, dis_id=dis_id, yayin_tarihi=date(2026, 12, gun), baslik=baslik, url="https://ornek.gov.tr/" + dis_id,
              kaynakca=f"{kaynak} {dis_id}", ilgili=ilgili, eslesmeler={"Vergi": ["vergi"]} if ilgili else {},
              is_kollari=list(is_kollari), icerik=icerik, icerik_durumu="TAMAM", sayi=sayi, degisiklikler=farklar,
              ilk_gorulme=datetime(2026, 12, gun, 7), calisma_id=1)
    s.add(k)
    s.commit()
    return k


KARAR = "Bazı Mallara Uygulanan Özel Tüketim Vergisi Tutarlarının Yeniden Belirlenmesi Hakkında Karar (Karar Sayısı: 12131)"
DUYURU = "12131 Sayılı Cumhurbaşkanı Kararı Resmi Gazete'de Yayımlandı"


def test_karar_duyurusu_asil_kayda_baglanir(s):
    asil = _kayit(s, "resmi_gazete", "rg", KARAR, sayi=33462)
    duyuru = _kayit(s, "gib", "g1", DUYURU)
    rehber = _kayit(s, "gib", "g2", "12131 Sayılı Cumhurbaşkanı Kararına İlişkin Rehber Yayımlandı")
    baska = _kayit(s, "gib", "g3", "12132 Sayılı Cumhurbaşkanı Kararı Resmi Gazete'de Yayımlandı")
    assert tekrar.isaretle(s) == 1
    assert (duyuru.tekrar_id, duyuru.ilgili) == (asil.id, False)
    assert asil.ilgili and rehber.ilgili and baska.ilgili
    # Yeniden okunup puanlansa da rapora geri dönmez.
    pipeline.icerikle_puanla(duyuru, [])
    assert duyuru.tekrar_id == asil.id and not duyuru.ilgili


def test_asil_kayit_ilgisizse_ya_da_baska_ekibe_gidecekse_gizlenmez(s):
    _kayit(s, "resmi_gazete", "rg", KARAR, sayi=33462, ilgili=False)
    duyuru = _kayit(s, "gib", "g1", DUYURU)
    assert tekrar.isaretle(s) == 0 and duyuru.ilgili
    _kayit(s, "resmi_gazete", "rg2", KARAR, sayi=33462, is_kollari=["Kuyum"])
    assert tekrar.isaretle(s) == 0 and duyuru.ilgili


def test_guncel_metin_ayni_degisiklikse_baglanir_yeni_surum_ayri_kalir(s):
    s.add(ArsivMevzuat(anahtar="9.5.1", ad="VERGİ USUL KANUNU GENEL TEBLİĞİ (SIRA NO: 465)", tur="TEBLIG", bicim="html",
                       url="https://ornek.gov.tr/a", son_gorulme=datetime(2026, 12, 16),
                       durum="TAMAM", surum_sayisi=3, ilk_gorulme=datetime(2026, 11, 1)))
    asil = _kayit(s, "resmi_gazete", "rg", f"{ANA}’nde Değişiklik Yapılmasına Dair Tebliğ (Sıra No: 601)", sayi=33462, icerik=RG_METNI)
    v2 = _kayit(s, "mevzuat_gov", "9.5.1@v2", f"{ANA} — güncel metni değişti", farklar=[NOTLU])
    v3 = _kayit(s, "mevzuat_gov", "9.5.1@v3", f"{ANA} — güncel metni değişti", gun=17,
                farklar=[_fark("Madde 4", ["müşteri yetkili servise yönlendirilecektir"], ["müşteri servise yönlendirilir"])])
    baska = _kayit(s, "mevzuat_gov", "9.5.2@v2", "Başka Tebliğ — güncel metni değişti", farklar=[NOTLU])
    assert tekrar.isaretle(s) == 1
    assert v2.tekrar_id == asil.id and not v2.ilgili
    assert v3.ilgili and v3.tekrar_id is None and baska.ilgili


def test_kart_kalemleri_tekrari_asil_kalemin_altinda_gosterir(s):
    r = Rapor(olusturuldu=datetime(2026, 12, 16, 8), durum="REDDEDILDI", konu="Rapor", kayit_sayisi=1)
    s.add(r)
    s.flush()
    asil = _kayit(s, "resmi_gazete", "rg", KARAR, sayi=33462, icerik=RG_METNI)
    asil.rapor_id = r.id
    _kayit(s, "gib", "g1", DUYURU)
    tekrar.isaretle(s)
    s.commit()
    kalem, = rapor.kart_kalemleri(s, [r.id])[r.id]
    assert kalem["baslik"] == KARAR and kalem["ozet"] and kalem["konular"] == ["Vergi"]
    assert [a["kaynakca"] for a in kalem["ayrica"]] == ["gib g1"]
