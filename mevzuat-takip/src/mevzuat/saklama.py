"""Eski reddedilmiş raporların silinmesi. Günlük iş her çalışmada çağırır.

Süre paneldeki ayar ya da .env'deki MEVZUAT_SAKLAMA_GUN, varsayılan 0: hiçbir rapor silinmez.
Süre verilirse silinenler.
  - Reddedilmiş raporlar, varsa dağıtım mailleri ve rapordaki kalemler, okunmuş metinleriyle.
Silinmeyenler.
  - Onaylanmış, gönderilmiş ve onay bekleyen raporlar.
  - Denetim kaydı, hiçbir zaman.
  - Rapora girmemiş kayıtlar. Tarama aynı duyuruyu ikinci kez eklemesin ve konu önizlemesi 90 günü görebilsin diye kalır.
  - Takip edilen mevzuatın metin sürümleri, değişiklik farkı bunlardan çıkar.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from mevzuat.db import Gonderim, Kayit, KayitOkumasi, Rapor, TaramaIstegi
from mevzuat.web.guvenlik import denetle

# Süresi dolunca silinebilen tek rapor durumu.
SILINEBILIR_DURUM = "REDDEDILDI"


# Hangi tablodan kaç satır silindi.
@dataclass
class Silinenler:
    rapor: int = 0
    kayit: int = 0
    gonderim: int = 0


# Süresi dolan reddedilmiş raporları siler, commit eder.
def eskileri_sil(session: Session, gun: int, simdi: datetime | None = None) -> Silinenler:
    simdi = simdi or datetime.now()
    sonuc = Silinenler()
    if gun <= 0:
        return sonuc
    sinir = simdi - timedelta(days=gun)

    # Süre ret kararından başlar, karar zamanı yoksa oluşturulmadan.
    bitis = func.coalesce(Rapor.karar_zamani, Rapor.olusturuldu)
    idler = list(session.scalars(select(Rapor.id).where(Rapor.durum == SILINEBILIR_DURUM, bitis < sinir)))
    if idler:
        # "Şimdi tara" isteği bu raporu gösteriyorsa bağlantı kaldırılır, isteğin kendisi kalır.
        session.execute(update(TaramaIstegi).where(TaramaIstegi.rapor_id.in_(idler)).values(rapor_id=None))
        sonuc.gonderim = session.execute(delete(Gonderim).where(Gonderim.rapor_id.in_(idler))).rowcount
        # Kalemler de silinir. Bağlantısı kaldırılsaydı "henüz raporlanmadı" sayılıp yeni rapora girerdi.
        # Kalemin saklanan okuması kaleme bağlıdır, önce o silinir (yoksa PostgreSQL silmeyi reddeder).
        kalemler = select(Kayit.id).where(Kayit.rapor_id.in_(idler))
        session.execute(delete(KayitOkumasi).where(KayitOkumasi.kayit_id.in_(kalemler))
                        .execution_options(synchronize_session=False))
        # Silinen kalemi tekrar eden kayıtların bağlantısı kalkar, kendileri ilgisiz olarak kalır.
        session.execute(update(Kayit).where(Kayit.tekrar_id.in_(kalemler)).values(tekrar_id=None)
                        .execution_options(synchronize_session=False))
        sonuc.kayit = session.execute(delete(Kayit).where(Kayit.rapor_id.in_(idler))).rowcount
        sonuc.rapor = session.execute(delete(Rapor).where(Rapor.id.in_(idler))).rowcount

    # Silme işleminin kendisi denetime yazılır.
    if sonuc.rapor:
        denetle(session, "eski_kayitlar_silindi", None, None, saklama_gun=gun, rapor=sonuc.rapor,
                kayit=sonuc.kayit, gonderim=sonuc.gonderim)
    session.commit()
    return sonuc
