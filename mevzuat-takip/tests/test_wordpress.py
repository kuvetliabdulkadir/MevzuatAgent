import json
from pathlib import Path

from mevzuat.sources import wordpress

FIXTURE = Path(__file__).parent / "fixtures" / "masak_posts.json"


def test_parse_posts():
    duyurular = wordpress.parse_posts(json.loads(FIXTURE.read_text(encoding="utf-8")))
    assert len(duyurular) == 10
    ilk = duyurular[0]
    assert ilk.id == 6522
    assert ilk.baslik.startswith("BMGK Tarafından")
    assert "&#" not in ilk.baslik
    assert ilk.yayin.year == 2026


def test_temizle_entity_ve_etiket():
    assert wordpress.temizle("A &#8211; <b>B</b>  C") == "A – B C"


# ---- adres kalıbı, servisin gövdesi belge olarak ------------------------------------------------------------

from datetime import date, datetime  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402

from mevzuat.sources import kaynak_olustur  # noqa: E402

API = "https://masak.hmb.gov.tr/portal/v2/posts"
POST = {"id": 6718, "date": "2026-11-18T14:43:04", "modified": "2026-11-18T14:43:53", "slug": "uyum-gorevlisi",
        "link": "https://api-masak.hmb.gov.tr/2026/11/18/uyum-gorevlisi/", "title": {"rendered": "Uyum Görevlisi"}}
GOVDE = "<p>Bilindiği üzere yükümlülükler...</p><table><tr><td>A</td><td>B</td></tr></table>"


def _client():
    def handler(r):
        if r.url.path.endswith("/posts"):
            return httpx.Response(200, json=[POST], headers={"X-WP-TotalPages": "1"})
        if r.url.params.get("_fields") == "content":
            return httpx.Response(200, json={"content": {"rendered": GOVDE}})
        return httpx.Response(200, json={k: POST[k] for k in ("id", "slug", "link")})
    return httpx.Client(transport=httpx.MockTransport(handler))


def _tara(kaynak):
    return next(kaynak.tara(_client(), "2026-11-17T10:00:00", date(2026, 11, 18), datetime(2026, 11, 18, 18)))


def test_adres_kalibi_varsa_duyuru_adresi_kaliptan():
    k = kaynak_olustur("masak", "wordpress", {"api_url": API, "adres_kalibi": "https://masak.hmb.gov.tr/duyuru/{slug}"}, "MASAK")
    adim = _tara(k)
    assert adim.kayitlar[0].url == "https://masak.hmb.gov.tr/duyuru/uyum-gorevlisi" and adim.bilgi == {}
    assert k.guncel_adres(_client(), "6718") == "https://masak.hmb.gov.tr/duyuru/uyum-gorevlisi"


def test_kalip_yokken_acilmayan_adres_ozete_uyari(monkeypatch):
    monkeypatch.setattr(wordpress, "adres_cozulur", lambda host: host != "api-masak.hmb.gov.tr")
    k = kaynak_olustur("masak", "wordpress", {"api_url": API}, "MASAK")
    adim = _tara(k)
    assert adim.kayitlar[0].url == POST["link"]
    assert "api-masak.hmb.gov.tr" in adim.bilgi["uyari"] and k.guncel_adres(_client(), "6718") is None


@pytest.mark.parametrize("kalip", ["masak.hmb.gov.tr/duyuru/{slug}", "https://masak.hmb.gov.tr/duyuru/",
                                   "https://x.gov.tr/{slug}/{yok}"])
def test_hatali_adres_kalibi_kaydedilmez(kalip):
    with pytest.raises(ValueError):
        kaynak_olustur("masak", "wordpress", {"api_url": API, "adres_kalibi": kalip}, "MASAK")


def test_icerik_servisin_govdesini_belge_olarak_verir():
    """Site JavaScript'le oluşuyor; rapora giren belge sitenin boş kabuğu değil, servisin verdiği gövde."""
    ic = kaynak_olustur("masak", "wordpress", {"api_url": API}, "MASAK").icerik(_client(), "6718", POST["link"])
    assert "Bilindiği üzere" in ic.metin and ic.belge_turu == "html" and GOVDE.encode() in ic.belge
