"""Rapora giren belgenin arşivle aynı okunuşu: HTML sayfa (kopya, ekler, resimler, gerçek tablolar), taranmış PDF'in
sayfa görüntüleri, mailde gömülü görüntü, arşiv penceresi ve günlük işin belgeyi saklaması."""
import io
from datetime import date, datetime
from email import message_from_bytes
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from mevzuat import kayit_okuma, rapor
from mevzuat.db import ArsivMevzuat, ArsivSurumu, Calisma, Kayit, KayitOkumasi, Rapor, init_db
from mevzuat.mail import mesaj_olustur
from mevzuat.web import uygulama_olustur
from mevzuat.web.guvenlik import kullanici_ekle

FIXTURES = Path(__file__).parent / "fixtures"
PAROLA = "dogru-parola-123"
RG_EKLI = "https://www.resmigazete.gov.tr/eskiler/2026/11/20261126-4.htm"


# --- taranmış sayfa: sayfanın görüntüsü, OCR yazısı altında ------------------------------------------------------

def test_taranmis_sayfa_goruntuyle_gosterilir(tmp_path):
    # RG ÖTV kararı, gövdesi resim: OCR'lı her sayfa panelde sayfanın görüntüsüyle (düz yazı sayfasınınki ilk açılışta
    # çizilir), OCR yazısı altında açılır bölümde; metin değişmez.
    from conftest import turkce_ocr_var
    if not turkce_ocr_var():
        pytest.skip("Türkçe OCR yok")
    from mevzuat import pdf_okuma
    yol = tmp_path / "b.pdf"
    yol.write_bytes((FIXTURES / "rg_20261001-3-3_govde_gorsel.pdf").read_bytes())
    p = pdf_okuma.pdf_oku(yol, tmp_path, "goruntu/x")
    for s in p.sayfalar:
        if s["yontem"] in ("ocr", "ocr_goruntu"):
            bolum = p.gorunum.split(f'data-sayfa="{s["no"]}"')[1].split("</section>")[0]
            assert "<figure" in bolum and ('<details class="ocr-metni">' in bolum or '<details class="sayfa-asli">' in bolum)


# --- veritabanı ve kayıtlar ------------------------------------------------------------------------------------

@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("MEVZUAT_ARSIV_KLASORU", str(tmp_path / "arsiv"))
    e = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    init_db(e)
    with Session(e) as s:
        kullanici_ekle(s, "onay@firma.com", "Ayşe Onay", "onaylayici", PAROLA)
        s.add(Calisma(id=1, baslangic=datetime(2026, 11, 28, 7), durum="BASARILI", ozet={}))
        s.add(Rapor(id=38, olusturuldu=datetime(2026, 11, 28, 8), durum="ONAY_BEKLIYOR", konu="Rapor", kayit_sayisi=1))
        s.commit()
    return e


def _kayit(s: Session, **alanlar) -> Kayit:
    v = dict(kaynak="resmi_gazete", dis_id="https://www.resmigazete.gov.tr/eskiler/2026/11/20261128-20.pdf",
             yayin_tarihi=date(2026, 11, 28), baslik="Enerji Piyasası Düzenleme Kurulunun 15074 Sayılı Kararı",
             tur="KURUL KARARI", url="https://www.resmigazete.gov.tr/eskiler/2026/11/20261128-20.pdf",
             kaynakca="Resmî Gazete, 28.11.2026, Sayı: 33444, KURUL KARARI: Enerji…", ilgili=True, sayi=33444,
             eslesmeler={"Araç": ["motorin (içerikte)"]}, is_kollari=["Oto kiralama"],
             icerik="MADDE 1- İşaretli petrollere depolama hizmeti. KIYMETLİ maden değil, motorin türleri.",
             icerik_durumu="OCR_ILE_OKUNDU", ilk_gorulme=datetime(2026, 11, 28, 7), calisma_id=1, rapor_id=38)
    v.update(alanlar)
    k = Kayit(**v)
    s.add(k)
    s.flush()
    return k


class _Istemci:
    """Sahte istemci: verilen adresler dosya verir, kalanı 404 (sayfanın eki ve resmi)."""

    def __init__(self, dosyalar: dict[str, tuple[bytes, str]]):
        self.dosyalar, self.istenen = dosyalar, []

    def get(self, url: str) -> httpx.Response:
        self.istenen.append(url)
        istek = httpx.Request("GET", url)
        if url in self.dosyalar:
            veri, tur = self.dosyalar[url]
            return httpx.Response(200, content=veri, headers={"content-type": tur}, request=istek)
        return httpx.Response(404, request=istek)


def _gif() -> bytes:
    t = io.BytesIO()
    Image.new("RGB", (40, 20), "white").save(t, format="GIF")
    return t.getvalue()


def test_rg_html_sayfasi_arsivle_ayni_okunur(engine, tmp_path):
    """RG'nin HTML sayfası: düzen tablosu belgenin kendisi (tablo değil), içindeki veri tablosu gerçek tablo, "Eki için
    tıklayınız" eki sayfanın klasöründen indirilir ve okunur, gövde resmi indirilir, sayfanın kopyası saklanır."""
    kok = tmp_path / "arsiv"
    ek = (FIXTURES / "rg_20260918-8_karisik.pdf").read_bytes()
    ist = _Istemci({"https://www.resmigazete.gov.tr/eskiler/2026/11/20261126-4-1.pdf": (ek, "application/pdf"),
                    "https://www.resmigazete.gov.tr/eskiler/2026/11/20261126-4_dosyalar/image002.gif": (_gif(), "image/gif")})
    veri = (FIXTURES / "rg_20261126-4_ekli_resimli.htm").read_bytes()
    with Session(engine) as s:
        k = _kayit(s, url=RG_EKLI, dis_id=RG_EKLI, tur="TEBLİĞLER", icerik="eski", icerik_durumu="TAMAM",
                   baslik="İthalatta Haksız Rekabetin Önlenmesine İlişkin Tebliğ (Tebliğ No: 2026/33)")
        ko = kayit_okuma.oku_ve_sakla(s, ist, k, veri, "text/html", kok, datetime(2026, 11, 26, 8))
        s.commit()
        satirlar = k.icerik.split("\n")
        assert satirlar[0] == "26 Kasım 2026 PERŞEMBE | Resmî Gazete | Sayı : 33442"
        assert "Amaç ve kapsam" in satirlar and any(x.startswith("MADDE 1- (1) Bu Tebliğin amacı;") for x in satirlar)
        assert (kok / ko.sayfa_yolu).read_bytes() == veri
        assert [e["durum"] for e in ko.ekler] == ["indi"] and (kok / ko.ekler[0]["yol"]).read_bytes() == ek
        assert [r["durum"] for r in ko.resimler] == ["indi"]
        # Sayfa başlığı tablosu (ilk paragraftan önce) belgedeki tablo sayılmaz; gövde resmi görüntüdür.
        parcalar = kayit_okuma.parcalar(ko)
        assert [p["tur"] for p in parcalar] == ["goruntu"] and parcalar[0].get("sha")


def test_rg_html_veri_tablosu_gercek_tablo(engine, tmp_path):
    veri = (FIXTURES / "rg_20261111-3_tablolu.htm").read_bytes()
    with Session(engine) as s:
        k = _kayit(s, url="https://www.resmigazete.gov.tr/eskiler/2026/11/20261111-3.htm", tur="TEBLİĞLER")
        ko = kayit_okuma.oku_ve_sakla(s, _Istemci({}), k, veri, "text/html", tmp_path / "arsiv", datetime(2026, 11, 11))
        tablolar = [p for p in kayit_okuma.parcalar(ko) if p["tur"] == "tablo"]
        assert len(tablolar) == 1 and tablolar[0]["satirlar"][0][0] == ("GTİP", 1)
        assert any(len(sat) == 5 for sat in tablolar[0]["satirlar"])
        assert "9021.29.00.00.00 | Diğerleri (Protez dişlerin bağlantı parçaları)" in k.icerik


def _okuma_yaz(s: Session, k: Kayit, kok: Path) -> None:
    """Saklanmış bir okuma: görünümde gerçek tablo, kesilmiş tablo görüntüsü; PDF kopyası."""
    (kok / "goruntu" / "abc").mkdir(parents=True, exist_ok=True)
    t = io.BytesIO()
    Image.new("L", (300, 120), 255).save(t, format="PNG")
    (kok / "goruntu" / "abc" / "s3-bolge1.png").write_bytes(t.getvalue())
    (kok / "pdf" / f"rapor.{k.id}").mkdir(parents=True, exist_ok=True)
    (kok / "pdf" / f"rapor.{k.id}" / "belge.pdf").write_bytes(b"%PDF-1.4 deneme")
    s.add(KayitOkumasi(
        kayit_id=k.id, okundu=datetime(2026, 11, 28, 8), okuyucu_surumu=2, okuma="ocr", pdf_yolu=f"pdf/rapor.{k.id}/belge.pdf",
        gorunum='<section class="sayfa" data-sayfa="1"><p class="sayfa-no">s. 1</p>'
                '<div class="tablo"><table><tr><td>Tarih</td><td>Sayı</td></tr></table></div>'
                '<p class="madde"><b>MADDE 1-</b> Depolama tarifesi.</p>'
                '<div class="tablo"><table><tr><td colspan="2">Petrol</td></tr><tr><td>Benzin</td><td>6,00 TL</td></tr></table></div>'
                '</section><section class="sayfa" data-sayfa="3"><p class="sayfa-no">s. 3</p><p>Fiyatlar</p>'
                '<figure class="bolge-goruntusu"><img data-yol="goruntu/abc/s3-bolge1.png" alt="s. 3 tablo (taranmış)"></figure>'
                '</section>',
        ekler=[], resimler=[], sayfalar=[{"no": 1, "yontem": "ocr"}, {"no": 3, "yontem": "ocr"}], kusurlar=[]))
    s.flush()


def test_mailde_tablo_ve_gomulu_goruntu(engine, tmp_path):
    with Session(engine) as s:
        k = _kayit(s)
        _okuma_yaz(s, k, tmp_path / "arsiv")
        s.commit()
        mail = rapor.rapor_olustur([k], date(2026, 11, 28), ek_ekle=False, session=s)
    assert len(mail.gomulu) == 1 and mail.gomulu[0].mime == "image/png"
    assert f'src="cid:{mail.gomulu[0].cid}"' in mail.html
    assert '<td colspan="2"' in mail.html and ">6,00 TL</td>" in mail.html and ">Tarih</td>" not in mail.html
    assert "Belgedeki tablo ve görseller" in mail.html and "2 tablo/görsel" in mail.metin
    mail.alicilar = ["a@firma.com"]
    msg = message_from_bytes(mesaj_olustur(mail, "rapor@firma.com").as_bytes())
    assert [p["Content-ID"] for p in msg.walk() if p.get_content_type() == "image/png"] == [f"<{mail.gomulu[0].cid}>"]


def _post(c, yol, veri=None):
    return c.post(yol, json=veri or {}, headers={"X-CSRF-Token": c.get("/panel/api/oturum").json()["csrf"]})


def test_rapora_girenler_arsivde_arsiv_kaydi_gibi(engine, tmp_path):
    with Session(engine) as s:
        k = _kayit(s)
        _okuma_yaz(s, k, tmp_path / "arsiv")
        _kayit(s, dis_id="x5", url="https://ornek.gov.tr/x5", baslik="Gümüş Duyurusu", tur="Duyuru", sayi=None)
        _kayit(s, dis_id="x7", url="https://ornek.gov.tr/x7", baslik="Çıkarılan Gümüş Kararı", haric=True)
        _kayit(s, dis_id="x2", url="https://ornek.gov.tr/x2", baslik="Başka Tebliğ", tur="TEBLİĞLER", sayi=33440,
               icerik="altın ve gümüş", eslesmeler={"Kuyum": ["altın (içerikte)"]}, icerik_durumu="TAMAM",
               yayin_tarihi=date(2026, 11, 27))
        _kayit(s, dis_id="x3", url="https://ornek.gov.tr/x3", baslik="Raporlanmamış", rapor_id=None)
        y = _kayit(s, dis_id="x4", url="https://ornek.gov.tr/x4", tur="YÖNETMELİKLER", sayi=33399,
                   baslik="Tehlikeli Maddelerin Demiryolu ile Taşınması Hakkında Yönetmelikte Değişiklik Yapılmasına Dair Yönetmelik",
                   icerik="MADDE 1- 16/7/2015 tarihli Yönetmeliğin 3 üncü maddesi değiştirilmiştir.",
                   icerik_durumu="TAMAM", yayin_tarihi=date(2026, 10, 13))
        s.add(ArsivMevzuat(anahtar="7.5.20934", tur="TumYonetmelik", url="u", bicim="html",
                           ad="TEHLİKELİ MADDELERİN DEMİRYOLU İLE TAŞINMASI HAKKINDA YÖNETMELİK",
                           ilk_gorulme=datetime(2026, 11, 1), son_gorulme=datetime(2026, 11, 1), durum="TAMAM"))
        s.commit()
        kayit_id, yon_id = k.id, y.id
    c = TestClient(uygulama_olustur(engine, None, None, "t" * 40, ek_ekle=False, arayuz=None))
    _post(c, "/panel/api/giris", {"eposta": "onay@firma.com", "parola": PAROLA})
    a = f"rapor.{kayit_id}"
    # Liste: arşivle aynı listede, türü kendi türünden; duyuru ve dağıtımdan çıkarılan arşive girmez.
    liste = c.get("/panel/api/arsiv/liste").json()
    assert liste["toplam"] == 4
    turler = {r["anahtar"]: r["tur"] for r in liste["satirlar"]}
    assert turler[a] == "RgDiger" and turler[f"rapor.{yon_id}"] == "TumYonetmelik"
    yonetmelikler = c.get("/panel/api/arsiv/liste", params={"tur": "TumYonetmelik"}).json()["satirlar"]
    assert [r["anahtar"] for r in yonetmelikler] == [f"rapor.{yon_id}", "7.5.20934"]
    yon = next(r for r in liste["satirlar"] if r["anahtar"] == f"rapor.{yon_id}")
    assert yon["degistirdigi"]["anahtar"] == "7.5.20934"
    # "Adında ara" başlıkta; "Metninde ara" arşivin kuralıyla metinde.
    assert [r["anahtar"] for r in c.get("/panel/api/arsiv/liste", params={"ara": "15074"}).json()["satirlar"]] == [a]
    assert c.get("/panel/api/arsiv/liste", params={"ara": "gümüş"}).json()["toplam"] == 0
    r = c.get("/panel/api/arsiv/ara", params={"q": "kıymetli motorin"}).json()
    assert [x["anahtar"] for x in r["sonuclar"]] == [a] and "<mark>KIYMETLİ</mark>" in r["sonuclar"][0]["parcalar"][0]["parca"]
    assert c.get("/panel/api/arsiv/ara", params={"q": "gümüş"}).json()["toplam"] == 1
    assert c.get("/panel/api/arsiv/liste", params={"konu": "Kuyum"}).json()["toplam"] == 1
    assert c.get("/panel/api/arsiv/liste", params={"durum": "HATA"}).json()["toplam"] == 0
    # Pencere: saklanan okuma arşiv sürümü gibi; görünümdeki görüntüler arşivin adresinden; PDF kopyası diskten.
    d = c.get(f"/panel/api/arsiv/mevzuat/{a}").json()
    assert d["rapor_id"] == 38 and d["surumler"][0]["site_pdf"] and d["surumler"][0]["okuma"] == "ocr"
    assert d["surumler"][0]["sayfa_sayisi"] == 2 and d["konular"][0]["kanit"][0]["kelime"] == "motorin"
    g = c.get(f"/panel/api/arsiv/mevzuat/{a}/gorunum").json()["gorunum"]
    assert "6,00 TL" in g and "/panel/api/arsiv/goruntu?yol=goruntu/abc/s3-bolge1.png" in g
    gezinme = {"sec-fetch-mode": "navigate"}  # resme tıklama / yeni sekmede açma
    assert c.get("/panel/api/arsiv/goruntu", params={"yol": "goruntu/abc/s3-bolge1.png"}, headers=gezinme).status_code == 200
    p = c.get(f"/panel/api/arsiv/mevzuat/{a}/pdf", headers=gezinme)
    assert p.status_code == 200 and p.content == b"%PDF-1.4 deneme" and "frame-ancestors 'self'" in p.headers["content-security-policy"]
    assert c.get(f"/panel/api/arsiv/mevzuat/{a}/pdf", params={"tur": "sayfa"}).status_code == 404
    # Okuması saklanmamış kayıt metinden gösterilir.
    assert "16/7/2015 tarihli Yönetmeliğin" in c.get(f"/panel/api/arsiv/mevzuat/rapor.{yon_id}/gorunum").json()["gorunum"]
    asil = c.get("/panel/api/arsiv/mevzuat/7.5.20934").json()
    assert [x["anahtar"] for x in asil["rg_degisiklikleri"]] == [f"rapor.{yon_id}"]
    assert c.get("/panel/api/arsiv/mevzuat/rapor.999").status_code == 404
    assert [t["kod"] for t in c.get("/panel/api/arsiv/durum").json()["ek_turler"]] == ["RgDiger"]
    # Günlük takip: RG'de değişikliği yayımlanan asıl mevzuat, değişiklik sürümü gelene kadar her gün kontrol edilir.
    from mevzuat import rapor_arsivi
    with Session(engine) as s:
        assert rapor_arsivi.takip_edilecekler(s, date(2026, 10, 20)) == {"7.5.20934"}
        assert rapor_arsivi.takip_edilecekler(s, date(2026, 12, 20)) == set()
        s.add(ArsivSurumu(anahtar="7.5.20934", surum_no=2, cekildi=datetime(2026, 10, 15), ozet="0" * 64, metin="x",
                          okuma="html", surum_turu="degisiklik"))
        s.commit()
        assert rapor_arsivi.takip_edilecekler(s, date(2026, 10, 20)) == set()
    # Rapor penceresi: belgedeki tablo ve görüntü (sayfa başlığı tablosu hariç) ve belgenin kopyası.
    kalem = next(x for x in c.get("/panel/api/raporlar/38").json()["kalemler"] if x["id"] == kayit_id)
    assert [g["tur"] for g in kalem["gorseller"]] == ["tablo", "goruntu"] and kalem["belge_var"]
    assert kalem["arsiv_anahtari"] == a and kalem["gorseller"][1]["url"].startswith("/panel/api/arsiv/goruntu?yol=")


def test_pipeline_ilgili_kaydin_belgesini_arsivle_ayni_saklar(engine, tmp_path, monkeypatch):
    from mevzuat import pipeline
    from mevzuat.icerik import Icerik

    veri = (FIXTURES / "rg_20261111-3_tablolu.htm").read_bytes()

    class Kaynak:
        def icerik(self, client, dis_id, url):
            return Icerik("MADDE 1- tablo", belge=veri, belge_turu="text/html")

    with Session(engine) as s:
        k = _kayit(s, url="https://www.resmigazete.gov.tr/eskiler/2026/11/20261111-3.htm", icerik=None,
                   icerik_durumu="BEKLIYOR", rapor_id=None)
        s.commit()
        monkeypatch.setattr(pipeline, "icerikle_puanla", lambda kayit, *a, **kw: None)
        monkeypatch.setattr(pipeline, "ISTEK_ARASI_BEKLEME", 0)
        pipeline._icerik_cek(s, httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))),
                             {"resmi_gazete": Kaynak()}, [])
        ko = s.get(KayitOkumasi, k.id)
        assert ko is not None and ko.okuma == "html" and (tmp_path / "arsiv" / ko.sayfa_yolu).exists()
        assert "9021.29.00.00.00" in k.icerik and k.icerik_durumu == "TAMAM"


def test_bos_sayfa_okundu_diye_saklanmaz(engine, tmp_path):
    """JavaScript'le oluşan sayfanın kabuğu (metin, resim, ek yok) boş okuma olarak kaydedilmez; hata verir."""
    kabuk = (b"<html><head><title>GIB</title></head><body><div id='__next'></div>"
             b"<script src='/a.js'></script></body></html>")
    with Session(engine) as s:
        k = _kayit(s, url="https://gib.gov.tr/duyuru-arsivi/guncel/1_x", kaynak="gib_mevzuat", icerik="servisten metin")
        with pytest.raises(ValueError, match="okunacak içerik yok"):
            kayit_okuma.oku_ve_sakla(s, _Istemci({}), k, kabuk, "text/html", tmp_path / "arsiv", datetime(2026, 11, 29))
        assert s.get(KayitOkumasi, k.id) is None and k.icerik == "servisten metin"


def test_servis_govdesi_arsivle_ayni_okunur(engine, tmp_path):
    """Servisten gelen gövde (GİB, WordPress) tek başına sayfa olarak okunur: tablo gerçek tablo, metin kaydın metni."""
    from mevzuat.icerik import govde_icerigi

    ic = govde_icerigi("<p>Kurumlar vergisi sirküleri yayımlandı, oranlar aşağıdaki tabloda.</p>"
                       "<table><tr><td>Oran</td><td>Yıl</td></tr><tr><td>%25</td><td>2026</td></tr></table>")
    with Session(engine) as s:
        k = _kayit(s, url="https://gib.gov.tr/duyuru-arsivi/guncel/1_x", kaynak="gib_mevzuat")
        ko = kayit_okuma.oku_ve_sakla(s, _Istemci({}), k, ic.belge, ic.belge_turu, tmp_path / "arsiv",
                                      datetime(2026, 11, 29), ic.charset)
        assert "Kurumlar vergisi" in k.icerik and [p["tur"] for p in kayit_okuma.parcalar(ko)] == ["tablo"]


# --- taranmış grafik ve çizgisiz tablo: anlamsız satırlı OCR sayfası görüntüyle ---------------------------------

GRAFIK_TABLO = """GRAFİK I: 7- TCMB Net Fonlaması (Milyar TL) ve Faiz Oranları (Yüzde)
800 60
600 Dr — e — a, Para,
200 Wi. dik YEm pi
0 ey El Hel EE
-600 NE ; a İ: : 20
TABLO I: 22- TCMB Net Döviz Alımları (Milyon Dolar)
2002 25 795 e 16 12 s 824
2003 34 5 652 z 4229 $ s 9915
2022 17 623 # ş # # 17971 -348
Kaynak: TCMB İstatistikleri, Piyasa Verileri, Aylık Döviz Alım Satım Tutarları"""


@pytest.mark.parametrize("satir", ["600 Dr — e — a, Para,", "2003 34 5 652 z 4229 $ s 9915", "A m m m ——",
                                   "e a a İn İm e e İİ", "0 ey El Hel EE"])
def test_anlamsiz_satir(satir):
    from mevzuat import metin_duzen as md
    assert md.anlamsiz_satir_mi(satir)


@pytest.mark.parametrize("satir", [
    "2022A02-183055 Muhtelif İşler 8İl BİT, Etüt-Proje, Müşavirlik, Makine- 2022-2022 14.080.000 14.080.000",
    "A30/1 401859.52 4456810.12 |A30/2 401865.52 4456809.93",
    "2914.50.00 85 * 4,4'-dihidroksibenzofenon (CAS RN 611-99-4). o 31.12.2021",
    "Tedbir 975.1. Türkiye'nin çok | Dışişleri Bakanlığı (S), 1. Türkiye'nin çok taraflı kalkınma",
    "MADDE 1- (1) Bu Kararın amacı, 2027 yılı programının uygulanmasına ilişkin usul ve esasları belirlemektir.",
    "2008 5 7 584 100 - - - 7 489"])
def test_okunur_satir_anlamsiz_sayilmaz(satir):
    from mevzuat import metin_duzen as md
    assert not md.anlamsiz_satir_mi(satir)


def test_grafik_ve_cizgisiz_tablo_sayfasi_goruntuyle_gosterilir():
    from mevzuat import pdf_okuma
    assert pdf_okuma.ocr_sinifi(GRAFIK_TABLO)[0] == "ocr_goruntu"
    duz = "\n".join(["MADDE 3- (1) Bu Karar kapsamında yürütülecek faaliyetler Bakanlıkça belirlenir ve uygulanır."] * 20)
    assert pdf_okuma.ocr_sinifi(duz) == ("ocr", None)
    # Çöp oranı düşük (sayfanın çoğu düzgün yazı) ama içinde çizgisiz bir tablo var: yeni kural yakalar.
    tablolu = duz + "\n2002 25 795 e 16 12 s 824\n2003 34 5 652 z 4229 $ s 9915\n2013 12 664 8 17 610 5 s s -4 949"
    assert pdf_okuma.ocr_sinifi(tablolu) == ("ocr_goruntu", pdf_okuma.ANLAMSIZ_UYARISI)


def _eski_okuma(kok: Path) -> tuple[str, list[dict], Path]:
    """Kural gelmeden önceki okuma: iki düz OCR sayfası, ikincisi grafik/tablo çöpü."""
    from mevzuat import html_okuma
    from mevzuat.arsiv_cekim import dosya_yaz

    veri = (FIXTURES / "rg_20261001-3-2_taranmis.pdf").read_bytes()
    pdf_yolu = dosya_yaz(kok, "pdf", "20.5.1", "metin.pdf", veri)
    duz = "MADDE 1- Bu Kararın amacı programın uygulanmasıdır.\nMADDE 2- Bu Karar yayımı tarihinde yürürlüğe girer."
    gorunum = "\n".join(f'<section class="sayfa" data-sayfa="{n}"><p class="sayfa-no">s. {n}</p>'
                        + html_okuma.duz_metinden_gorunum(m) + "</section>" for n, m in ((1, duz), (2, GRAFIK_TABLO)))
    sayfalar = [{"no": n, "yontem": "ocr", "karakter": 10, "uyari": [], "goruntu": None, "tablo_yapi": 0,
                 "tablo_goruntu": 0} for n in (1, 2)]
    return gorunum, sayfalar, pdf_yolu


def test_eski_okumanin_gorunumu_onarilir(tmp_path):
    from mevzuat import gorunum_onarimi as go

    kok = tmp_path / "arsiv"
    gorunum, sayfalar, pdf_yolu = _eski_okuma(kok)
    yeni, yeni_sayfalar, n = go.gorunumu_onar(gorunum, sayfalar, kok / pdf_yolu, kok)
    assert n == 2 and yeni_sayfalar[0] == sayfalar[0] and sayfalar[1]["yontem"] == "ocr"  # girdi bozulmaz
    s2 = yeni_sayfalar[1]
    assert s2["yontem"] == "ocr_goruntu" and (kok / s2["goruntu"]).exists() and go.pdf_okuma.ANLAMSIZ_UYARISI in s2["uyari"]
    bolum1, bolum2 = yeni.split("</section>")[:2]
    # Düz yazı sayfası: yazı önde, görüntüsü altında açılır bölümde, ilk açılışta çizilir (dosya yok, sayfa bilgisi
    # değişmez).
    assert 'class="sayfa-goruntusu tarama"' in bolum1 and "Bu Kararın amacı" in bolum1
    assert bolum1.index("Bu Kararın amacı") < bolum1.index('<details class="sayfa-asli">') < bolum1.index("<figure")
    assert yeni_sayfalar[0]["goruntu"] is None and not list((kok / "goruntu").rglob("s1.png"))
    # Sayfa görüntüsü, OCR yazısı altında açılır (arama ve metin aynı kalır).
    assert bolum2.index("<figure") < bolum2.index('<details class="ocr-metni">') < bolum2.index("TCMB Net Döviz")
    assert go.gorunumu_onar(yeni, yeni_sayfalar, kok / pdf_yolu, kok)[2] == 0  # ikinci kez dokunmaz


def test_surum4_tarama_duzeni_yazi_one_alinir():
    from mevzuat import gorunum_onarimi as go, pdf_okuma
    eski = ('<section class="sayfa" data-sayfa="1"><p class="sayfa-no">s. 1</p>'
            f'<figure class="{pdf_okuma.TARAMA_SINIFI}"><img data-yol="goruntu/ab/s1.png" alt="s. 1"></figure>'
            '<details class="ocr-metni"><summary>OCR ile okunan yazı</summary><p>MADDE 1- Yazı.</p></details></section>')
    yeni, n = go.yazi_one(eski)
    assert n == 1 and '<details class="ocr-metni">' not in yeni
    assert yeni.index("MADDE 1") < yeni.index('<details class="sayfa-asli">') < yeni.index("<figure")
    assert go.yazi_one(yeni) == (yeni, 0)
    sayfalar = [{"no": 1, "yontem": "ocr", "goruntu": None}]
    assert go.gorunumu_onar(eski, sayfalar, None, Path("."))[::2] == (yeni, 1)  # PDF'siz de yapılır


def test_sadece_gurultulu_duz_yazi_sayfasi_yaziya_doner():
    from mevzuat import gorunum_onarimi as go, html_okuma, pdf_okuma
    duz = "\n".join(["104. Açıklanan nedenlerle itiraz konusu kuralın Anayasa'ya aykırı olduğuna karar verilmiştir."] * 6)
    bolum = ('<section class="sayfa" data-sayfa="{n}"><p class="sayfa-no">s. {n}</p>\n'
             '<figure class="sayfa-goruntusu"><img data-yol="goruntu/ab/s{n}.png" alt="s. {n}"></figure>\n'
             '<details class="ocr-metni"><summary>OCR ile okunan yazı</summary>{y}</details></section>')
    gorunum = (bolum.format(n=1, y=html_okuma.duz_metinden_gorunum(duz))
               + bolum.format(n=2, y=html_okuma.duz_metinden_gorunum(GRAFIK_TABLO)))
    sayfalar = [{"no": n, "yontem": "ocr_goruntu", "goruntu": f"goruntu/ab/s{n}.png", "uyari": ["OCR gürültülü (%17)"]}
                for n in (1, 2)]
    yeni, yeni_sayfalar, n = go.gurultuluyu_yaziya(gorunum, sayfalar)
    assert n == 1 and sayfalar[0]["yontem"] == "ocr_goruntu"  # girdi bozulmaz
    assert [s["yontem"] for s in yeni_sayfalar] == ["ocr", "ocr_goruntu"]  # grafik/tablo sayfası görüntü kalır
    b1 = yeni.split("</section>")[0]
    assert b1.index("104. Açıklanan") < b1.index('<details class="sayfa-asli">') < b1.index(pdf_okuma.TARAMA_SINIFI)
    assert go.gurultuluyu_yaziya(yeni, yeni_sayfalar)[2] == 0
    assert pdf_okuma.ocr_sinifi(duz + "\n«$<> ¢ £ §")[0] == "ocr"


TSV = "\n".join([
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
    "1\t1\t0\t0\t0\t0\t0\t0\t1600\t2200\t-1\t",
    *[f"5\t1\t1\t{p}\t{l}\t{w}\t{x}\t0\t{g}\t30\t90\t{t}" for p, l, w, x, g, t in [
        (1, 1, 1, 600, 180, "KURUL"), (1, 1, 2, 800, 200, "KARARI"),
        (2, 1, 1, 100, 200, "Karar"), (2, 1, 2, 320, 100, "No:"), (2, 1, 3, 1100, 200, "Tarih:"),
        (2, 1, 4, 1320, 180, "26/11/2026"),
        (3, 1, 1, 100, 300, "Kurulun"), (3, 1, 2, 420, 1080, "toplantısında;"), (3, 2, 1, 100, 400, "Ticaret"),
        (3, 2, 2, 520, 300, "yapılır."),
        (4, 1, 1, 1200, 300, "Başkan")]],
])


def test_ocr_satir_duzeni_ve_gorunumu():
    from mevzuat import ocr, pdf_okuma
    d = ocr.satir_duzeni(TSV)
    assert d["g"] == 1600 and len(d["s"]) == 5
    assert [len(s[1]) for s in d["s"]] == [1, 2, 1, 1, 1]  # "Karar No: … Tarih: …" iki parça
    assert d["y"] == 2200 and d["s"][0][2:] == [0, 30]  # satırın üstü ve altı (bölge kesmek için)
    html = pdf_okuma.duzenli_gorunum(d)
    assert '<p class="baslik orta"><b>KURUL KARARI</b></p>' in html
    assert '<p class="ocr-parcali"><span style="margin-left:0.0%;' in html and ">Tarih: 26/11/2026</span>" in html
    # Sağ kenara kadar dolu satırın devamı büyük harfle başlasa da aynı paragraf.
    assert "<p>Kurulun toplantısında; Ticaret yapılır.</p>" in html
    assert '<p class="sag">Başkan</p>' in html
    assert pdf_okuma.tarama_gorunumu("g/s1.png", 1, [html])[-1].startswith('<details class="sayfa-asli">')


def test_okunamayan_bolge_ve_cizgili_tablo_goruntu_olarak_kesilir():
    from PIL import Image, ImageDraw

    from mevzuat import pdf_okuma
    # İşaret kutulu liste (EPDK tarifesi): "|" ile başlayan art arda satırlar ve harf yığını bir bölge; tek başına
    # duran "O" kırıntısı atılır.
    satirlar = ["Tesiste aşağıdaki petroller depolanacaktır.", "HAMPETROr..,....,..,.,.,.,.,... | |",
                "| DA Yakıt Naftası", "| A Gazyağı", "| OD Fuel Oil Türleri", "(*) Depolanacak petroller işaretlenir.",
                "Tarifeye konu hizmet depolama hizmetini kapsar.", "O", "MADDE 2- Bedeller arz talep esaslıdır."]
    assert pdf_okuma.okunamayan_bolgeler(satirlar) == [(1, 4), (7, 7)]
    duzen = {"g": 1000, "y": 1000, "s": [[n, [[100, 100 + 9 * len(y), y]], 100 * n + 10, 100 * n + 40]
                                         for n, y in enumerate(satirlar)]}
    kesilen = []
    html = pdf_okuma.duzenli_gorunum(duzen, lambda ust, alt, pay=0: kesilen.append((ust, alt)) or "<figure>K</figure>")
    assert "HAMPETRO" not in html and "Gazyağı" not in html and "<p>O</p>" not in html
    assert html.index("depolanacaktır.") < html.index("<figure>K</figure>") < html.index("(*) Depolanacak")
    assert kesilen == [(0.075, 0.475)]  # komşu okunur satırlarla arasının ortasına kadar
    # Kesici yoksa (dikey yer bilinmiyor) yerinde not durur.
    assert pdf_okuma.OKUNAMAYAN_BOLGE in pdf_okuma.duzenli_gorunum(duzen)
    # Çizgili tablo: 4 yatay çizgi tablo, tek çizgi (imza çizgisi) değil; içindeki OCR satırları atılır.
    g = Image.new("RGB", (1000, 1000), "white")
    c = ImageDraw.Draw(g)
    for y in (300, 330, 360, 390, 800):
        c.line((100, y, 900, y), fill=(150, 150, 150), width=2)
    tablolar = pdf_okuma.cizgili_tablolar(g)
    assert len(tablolar) == 1 and abs(tablolar[0][0] - 0.3) < 0.003 and abs(tablolar[0][1] - 0.39) < 0.003
    duzen = {"g": 1000, "y": 1000, "s": [[0, [[100, 600, "Fiyat listesi aşağıdadır."]], 250, 280],
                                         [1, [[100, 400, "Benzin Türleri M3 6,00 TL"]], 335, 355],
                                         [2, [[100, 600, "Fiyatlara vergi eklenir."]], 450, 480]]}
    html = pdf_okuma.duzenli_gorunum(duzen, lambda ust, alt, pay=0: "<figure>T</figure>", tablolar)
    assert "Benzin" not in html and html.index("aşağıdadır.") < html.index("<figure>T</figure>") < html.index("vergi")
    # Altı çizili paragraf: çizgiler arasında düzgün cümleler var, tablo sayılmaz, yazı olarak kalır.
    duzen["s"][1][1][0][2] = "belirlenen kıdem tazminatlarının yıllık miktarı Devlet memurlarına ödenecek ikramiyeyi geçemez."
    html = pdf_okuma.duzenli_gorunum(duzen, lambda ust, alt, pay=0: "<figure>T</figure>", tablolar)
    assert "<figure>T</figure>" not in html and "ikramiyeyi geçemez." in html
    # Atıf satırı ("§" OCR'da "$") okunamaz satır değil.
    assert not pdf_okuma._okunamaz_satir("E.2015/41, K.2017/98, 4/5/2017, $ 182; E.2019/110, K.2021/85, 11/11/2021, $ 21;")


def test_yan_taranmis_sayfa_dondurulup_okunur(tmp_path, monkeypatch):
    from PIL import Image

    from mevzuat import ocr
    sayfa = tmp_path / "s.png"
    Image.new("RGB", (300, 200), "white").save(sayfa)
    okunan = []
    duz = ("Bu Yönetmeliğin amacı, kurum ve kuruluşların görev ve yetkilerine ilişkin usul ve esasları belirlemektir. "
           * 4)

    def oku(g, zaman, tek, duzen):
        with Image.open(g) as r:
            okunan.append(r.size)
        return (duz, {"g": 200, "y": 300, "s": []}) if len(okunan) > 1 else ("ıııı ŞŞ ççç", {"g": 300, "y": 200, "s": []})

    monkeypatch.setattr(ocr, "_goruntu_oku", oku)
    monkeypatch.setattr(ocr, "yon_bul", lambda *a: 90)
    metin, yer = ocr.goruntu_oku(sayfa, duzen=True)
    assert metin == duz and yer["donme"] == 90 and okunan == [(300, 200), (200, 300)]
    # Düz okunmuş iyi sayfada yöne bakılmaz.
    okunan.clear()
    monkeypatch.setattr(ocr, "_goruntu_oku", lambda *a: (duz, None))
    monkeypatch.setattr(ocr, "yon_bul", lambda *a: (_ for _ in ()).throw(AssertionError("yöne bakılmamalı")))
    assert ocr.goruntu_oku(sayfa, duzen=True) == (duz, None)


def test_onarim_bir_kez_calisir_metne_dokunmaz(engine, tmp_path):
    from mevzuat import gorunum_onarimi as go

    kok = tmp_path / "arsiv"
    gorunum, sayfalar, pdf_yolu = _eski_okuma(kok)
    with Session(engine) as s:
        k = _kayit(s)
        s.add(KayitOkumasi(kayit_id=k.id, okundu=datetime(2026, 11, 29), okuyucu_surumu=1, okuma="ocr",
                           gorunum=gorunum, sayfalar=sayfalar, pdf_yolu=pdf_yolu, ekler=[], resimler=[], kusurlar=[]))
        s.commit()
        icerik = k.icerik
        assert go.gerekli_mi(s)
        assert go.onar(s, kok) == {"belge": 1, "sayfa": 2, "pdf_yok": 0}
        ko = s.get(KayitOkumasi, k.id)
        assert ko.sayfalar[1]["yontem"] == "ocr_goruntu" and s.get(Kayit, k.id).icerik == icerik
        assert not go.gerekli_mi(s)
        assert [p["tur"] for p in kayit_okuma.parcalar(ko)] == ["goruntu"]


def test_cizgisiz_sayi_tablosu_goruntuyle_gosterilir(tmp_path):
    """Sayıları doğru okunmuş ama sütun düzeni kaybolmuş taranmış tablo (2026 Yıllık Program, TABLO I: 1)."""
    from mevzuat import gorunum_onarimi as go, html_okuma, metin_duzen as md, pdf_okuma

    tablo = """TABLO I: 1- Dünya Ekonomisinde Temel Göstergeler
2024 2025(1) 2026(1) 2025(2) 2026(2)
Büyüme (Yüzde Değişim)
Dünya 3,3 3,2 31 0,4 01
Gelişmiş Ekonomiler 1,8 1,6 1,6 0,2 01
ABD 28 20 21 0,2 0,4
Japonya 0,1 Li 0,6 0,5 0,0
Avro Bölgesi 0,9 12 ii 0,4 0,1
Kaynak: IMF Dünya Ekonomik Görünüm Raporu Ekim 2025"""
    assert md.sayi_tablosu_var_mi(tablo) and md.anlamsiz_satir_sayisi(tablo) < md.ANLAMSIZ_SATIR_ESIGI
    assert pdf_okuma.ocr_sinifi(tablo + "\n" + "Dünya ekonomisi 2024 yılında yüzde 3,3 oranında büyümüştür. " * 30) == (
        "ocr_goruntu", pdf_okuma.TABLO_UYARISI)
    # Metinde geçen tek tük sayılı cümle tablo sayılmaz.
    assert not md.sayi_tablosu_var_mi("Madde 5 uyarınca 2024 yılında 3 ay içinde 12 gün süreyle.\n" * 2
                                       + "Bu Karar yayımı tarihinde yürürlüğe girer.")
    kok = tmp_path / "arsiv"
    gorunum, sayfalar, pdf_yolu = _eski_okuma(kok)
    gorunum = gorunum.replace(html_okuma.duz_metinden_gorunum(GRAFIK_TABLO), html_okuma.duz_metinden_gorunum(tablo))
    _, yeni, n = go.gorunumu_onar(gorunum, sayfalar, kok / pdf_yolu, kok)
    assert n == 2 and yeni[1]["yontem"] == "ocr_goruntu" and pdf_okuma.TABLO_UYARISI in yeni[1]["uyari"]


@pytest.mark.parametrize("satir,beklenen", [
    ("GRAFİK I: 1- Sektörel Büyüme Hızları (Zincirlenmiş Hacim, Yüzde Değişme)", True),
    ("TABLO I: 22- TCMB Net Döviz Alımları", True),
    ("Tablo 3: Yatırım tutarları", True),
    ("Şekil 2.1. Başvuru akışı", True),
    ("Tablo-1", True),
    ("Tablo 1'de belirtilen oranlar uygulanır.", False),
    ("Tabloda yer alan kurumlar", False),
    ("MADDE 4- (1) Grafik tasarım hizmetleri bu kapsamdadır.", False),
])
def test_tablo_grafik_basligi(satir, beklenen):
    from mevzuat import metin_duzen as md
    assert md.gorsel_basligi_var_mi("Önceki satır\n" + satir) is beklenen


def test_basligi_olan_taranmis_sayfa_goruntuyle():
    """Sayfa 10 gibi: küçük grafik, bozuk satır az ama başlığı var."""
    from mevzuat import pdf_okuma
    yazi = ("Tarımda ise sürdürülebilir büyümeye katkının uzun dönem eğilimleriyle uyumlu şekilde gerçekleşmesi "
            "beklenmektedir.\n" * 15 + "GRAFİK I: 1- Sektörel Büyüme Hızları\n10\n8\n6 5,0\n2023 2024 2025(1 2026(2)")
    assert pdf_okuma.ocr_sinifi(yazi) == ("ocr_goruntu", pdf_okuma.BASLIK_UYARISI)


def test_taranmis_sayfa_goruntusu_ilk_acilista_cizilir(engine, tmp_path):
    """Düz yazı sayfasının görüntüsü panel istediğinde saklı PDF'ten çizilir; uydurma adres çizilmez."""
    from mevzuat import arsiv, gorunum_onarimi as go

    kok = tmp_path / "arsiv"
    gorunum, sayfalar, pdf_yolu = _eski_okuma(kok)
    with Session(engine) as s:
        k = _kayit(s)
        s.add(KayitOkumasi(kayit_id=k.id, okundu=datetime(2026, 11, 29), okuyucu_surumu=1, okuma="ocr",
                           gorunum=gorunum, sayfalar=sayfalar, pdf_yolu=pdf_yolu, ekler=[], resimler=[], kusurlar=[]))
        s.commit()
        go.onar(s, kok)
        yol = f"{go._klasor(kok / pdf_yolu)}/s1.png"
        assert arsiv.goruntu_bul(yol, kok) is None
        tam = arsiv.goruntu_bul_ya_da_ciz(s, yol, kok)
        assert tam is not None and tam.read_bytes()[:4] == bytes([0x89, 0x50, 0x4E, 0x47])
        assert arsiv.goruntu_bul_ya_da_ciz(s, "goruntu/0123456789abcdef/s1.png", kok) is None  # böyle PDF yok
        assert arsiv.goruntu_bul_ya_da_ciz(s, f"{go._klasor(kok / pdf_yolu)}/s99.png", kok) is None  # sayfa yok
        # Tam sayfa tarama görüntüsü maile girmez; tablo sayfasınınki girer.
        assert [p["tur"] for p in kayit_okuma.parcalar(s.get(KayitOkumasi, k.id))] == ["goruntu"]
