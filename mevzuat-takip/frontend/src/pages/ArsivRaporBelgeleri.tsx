// Arşivde "Rapora giren diğer belgeler": arşiv türü olmayan (mevzuat.gov.tr'de bulunmayan) ama rapora giren belgeler,
// örneğin Resmî Gazete'deki kurul kararları, ilanlar ve kurum duyuruları. Arşiv listesinde arşiv sonuçlarıyla aynı
// listede, aynı aramayla çıkar (ArsivPage.Liste); türlerde "Rapora giren diğer belgeler" seçilince sadece bunlar.
import React, { useEffect, useState } from 'react';
import { FileText, Loader2, X } from 'lucide-react';
import { api } from '../api';
import { RaporBelgesi, RaporBelgesiOzeti } from '../types/api';
import { tarihSaat } from '../tarih';
import { BelgeGorselleri } from '../components/BelgeGorselleri';

// Arşiv listesindeki türlerden biri gibi seçilir (sunucuda arşiv türü değil, /arsiv/rapor-belgeleri).
export const RAPOR_TURU = 'RAPOR';

// Arşiv satırlarıyla aynı görünüm; "Rapora girdi" etiketiyle ayrılır.
export const RaporBelgesiSatiri: React.FC<{ r: RaporBelgesiOzeti; onSec: (id: number) => void }> = ({ r, onSec }) => (
  <button type="button" onClick={() => onSec(r.id)}
    className="w-full text-left px-4 sm:px-5 py-2.5 hover:bg-paper-100 cursor-pointer flex flex-col sm:flex-row sm:items-start justify-between gap-1">
    <span className="text-stone-800 min-w-0">
      <span className="font-medium">{r.baslik}</span>
      <span className="block text-stone-500">
        {r.tur_adi} · {tarihSaat(r.yayin_tarihi)}{r.is_kollari.length > 0 && ` · ${r.is_kollari.join(', ')}`}
        {r.gorsel_sayisi > 0 && ` · ${r.gorsel_sayisi} tablo/görsel`}{r.belge_var && ' · PDF saklı'}
      </span>
      {/* Parça sunucuda HTML kaçışlı üretilir, sadece <mark> içerir (kayit_belgesi._parca). */}
      {r.parca && <span className="block arsiv-arama-parcasi" dangerouslySetInnerHTML={{ __html: r.parca }} />}
    </span>
    <span className="shrink-0 text-amber-800">
      Rapora girdi · Rapor #{r.rapor_id}{r.haric && ' (dağıtımdan çıkarıldı)'}
    </span>
  </button>
);

export const RaporBelgesiPenceresi: React.FC<{ kayitId: number; onKapat: () => void }> = ({ kayitId, onKapat }) => {
  const [b, setB] = useState<RaporBelgesi | null>(null);
  const [hata, setHata] = useState('');
  useEffect(() => {
    api.get<RaporBelgesi>(`/arsiv/rapor-belgeleri/${kayitId}`).then(setB).catch((e) => setHata(e.message));
  }, [kayitId]);
  useEffect(() => {
    const kapat = (e: KeyboardEvent) => { if (e.key === 'Escape') onKapat(); };
    window.addEventListener('keydown', kapat);
    return () => window.removeEventListener('keydown', kapat);
  }, [onKapat]);
  return (
    <div className="fixed inset-0 z-50 bg-stone-950/50 flex items-stretch sm:items-center justify-center p-0 sm:p-6" onClick={onKapat}>
      <div role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}
        className="bg-white w-full max-w-4xl sm:rounded-xl border border-paper-300 flex flex-col max-h-full text-xs">
        <div className="px-4 sm:px-5 py-3 border-b border-paper-200 flex items-start justify-between gap-3">
          <div className="min-w-0">
            <p className="font-semibold text-stone-900 text-sm">{b?.baslik ?? 'Belge'}</p>
            {b && (
              <p className="text-stone-500">
                {b.tur_adi} · {tarihSaat(b.yayin_tarihi)} · <a href={`/?rapor=${b.rapor_id}`} className="text-petrol underline">Rapor #{b.rapor_id}</a>
                {b.is_kollari.length > 0 && ` · ${b.is_kollari.join(', ')}`}
              </p>
            )}
          </div>
          <button type="button" onClick={onKapat} aria-label="Kapat" className="p-1 rounded hover:bg-paper-200 cursor-pointer shrink-0"><X className="w-4 h-4" /></button>
        </div>
        {hata && <p className="px-5 py-3 text-rose-700">{hata}</p>}
        {!b && !hata && <p className="px-5 py-3 text-stone-500 flex items-center gap-1.5"><Loader2 className="w-3.5 h-3.5 animate-spin" /> Yükleniyor…</p>}
        {b && (
          <div className="overflow-y-auto flex-1 px-4 sm:px-5 py-3 space-y-3">
            <div className="flex flex-wrap gap-3 text-[11px]">
              {b.belge_var && (
                <a href={`/panel/api/kayit-belgesi/${b.id}`} target="_blank" rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 font-medium text-sky-800 underline"><FileText className="w-3.5 h-3.5" /> Saklanan PDF</a>
              )}
              {b.url && <a href={b.url} target="_blank" rel="noopener noreferrer" className="font-medium text-sky-800 underline">Kaynağa git ↗</a>}
            </div>
            <p className="text-[11px] text-stone-500"><strong>Kaynakça:</strong> {b.kaynakca}</p>
            <BelgeGorselleri gorseller={b.gorseller} />
            {b.okunamadi && (
              <div className="p-2 rounded-sm bg-amber-50 border border-amber-200 text-amber-900">Belgenin metni okunamadı; saklanan PDF'e ya da kaynağa bakın.</div>
            )}
            {b.metin && (
              <div>
                <strong className="block mb-1">Metin{b.ocr && <span className="text-amber-700"> — taranmış belgeden otomatik okundu, rakam ve isimleri PDF'ten doğrulayın</span>}</strong>
                <pre className="whitespace-pre-wrap [overflow-wrap:anywhere] font-sans bg-paper-100 p-3 rounded-sm border border-paper-200">{b.metin}</pre>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
};
