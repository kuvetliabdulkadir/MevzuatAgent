from mevzuat.metin_duzen import paragraflari_birlestir

# Resmî Gazete HTML'inden çıkan metin: her span ayrı satır, cümleler ortadan kırık (VUK Genel Tebliği Sıra No: 598).
KIRIK = """24 Kasım 2026 SALI
Resmî Gazete
Sayı : 33440
TEBLİĞ
Hazine
ve Maliye Bakanlığı (Gelir İdaresi Başkanlığı)’
ndan
:
VERGİ
USUL KANUNU GENEL TEBLİĞİ (SIRA NO: 509)’NDE
DEĞİŞİKLİK
YAPILMASINA DAİR TEBLİĞ
(SIRA
NO: 598)
MADDE 1-
19/10/2019 tarihli ve 30923 sayılı Resmî
Gazete’de yayımlanan Vergi Usul Kanunu Genel Tebliği (Sıra No: 509)’
nin
“
II.Tanımlar
ve
kısaltmalar” başlıklı bölümünde yer alan “Bilgi Fişi” tanımı yürürlükten
kaldırılmıştır.
MADDE 7-
Aynı Tebliğin “V.
5.2
.
e-Arşiv Faturanın Düzenlenmesi ve İletilmesi” başlıklı bölümünün dokuzuncu fıkrası
yürürlükten kaldırılmıştır.
MADDE 14-
Başkanlık tarafından
ynokc
.
gib
.gov.tr
adreslerinde yayımlanacak kılavuzlarda belirtilenler.
MADDE 15- Bu Tebliğ
1/1/2027
tarihinde yürürlüğe girer."""


def test_kirik_satirlar_paragraf_olur():
    p = paragraflari_birlestir(KIRIK).split("\n")
    assert "Hazine ve Maliye Bakanlığı (Gelir İdaresi Başkanlığı)’ndan:" in p
    assert "VERGİ USUL KANUNU GENEL TEBLİĞİ (SIRA NO: 509)’NDE DEĞİŞİKLİK YAPILMASINA DAİR TEBLİĞ (SIRA NO: 598)" in p
    assert ("MADDE 1- 19/10/2019 tarihli ve 30923 sayılı Resmî Gazete’de yayımlanan Vergi Usul Kanunu Genel Tebliği "
            "(Sıra No: 509)’nin “II.Tanımlar ve kısaltmalar” başlıklı bölümünde yer alan “Bilgi Fişi” tanımı "
            "yürürlükten kaldırılmıştır.") in p
    assert any(x.startswith("MADDE 7- Aynı Tebliğin “V. 5.2. e-Arşiv Faturanın") for x in p)
    assert "MADDE 14- Başkanlık tarafından ynokc.gib.gov.tr adreslerinde yayımlanacak kılavuzlarda belirtilenler." in p
    assert p[-1] == "MADDE 15- Bu Tebliğ 1/1/2027 tarihinde yürürlüğe girer."
    # Maddeler arasında boş satır.
    assert p[p.index("MADDE 15- Bu Tebliğ 1/1/2027 tarihinde yürürlüğe girer.") - 1] == ""


def test_duzgun_metin_bozulmaz():
    duzgun = "MADDE 1- (1) Bu Yönetmeliğin amacı şudur.\n(2) İkinci fıkra.\na) Birinci bent,\nb) İkinci bent."
    assert paragraflari_birlestir(duzgun) == duzgun
    tablo = "Ürün | Tutar\nBenzin | 15,54\nMotorin | 12,36"
    assert paragraflari_birlestir(tablo) == tablo
