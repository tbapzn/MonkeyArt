# MonkeyArt

## Cloudflare R2 per immagini e catalogo

L'app non usa Supabase a runtime: il backend riceve le immagini, le ottimizza con Pillow e le carica su Cloudflare R2. Anche il catalogo (`catalog/site_catalog.json`) è salvato nello stesso bucket, così non si perde quando Render riavvia il servizio. Il sito continua a leggere il catalogo tramite `/api/catalog`; le immagini sono servite dall'URL pubblico del bucket.

### Prima della migrazione

Il cambio di codice non trasferisce da solo i dati che si trovano già su Supabase. Prima di togliere i Secrets Supabase da Render, esegui una sola volta lo script di migrazione con i Secrets Supabase ancora disponibili. Lo script copia in R2 il catalogo e le immagini Supabase referenziate, converte le immagini supportate in WebP (le GIF rimangono GIF) e aggiorna gli URL nel catalogo. Non cancella i dati Supabase.

1. Abilita l'URL pubblico `r2.dev` del bucket `artwork` in Cloudflare (o usa un dominio personalizzato). Il bucket deve consentire la lettura pubblica degli oggetti per mostrare le immagini.
2. Configura temporaneamente le variabili R2 e Supabase nell'ambiente dove esegui lo script (`R2_ENDPOINT`, `R2_BUCKET`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_PUBLIC_BASE_URL`, `SUPABASE_URL`, `SUPABASE_SECRET_KEY` e `SUPABASE_STORAGE_BUCKET`). Non inserire mai le chiavi nel file o in chat.
3. Installa `requirements.txt` ed esegui `python migrate_supabase_to_r2.py`. Il processo interrompe la scrittura del catalogo se un'immagine Supabase non è scaricabile o convertibile; gli oggetti già copiati possono rimanere in R2 ma il catalogo non viene pubblicato a metà.
4. Controlla che il catalogo R2 esista e che il sito mostri le opere. Poi distribuisci questo codice e rimuovi i tre Secrets Supabase da Render.

Lo script migra i file immagine sotto il bucket Supabase configurato e lascia inalterati gli URL che non appartengono allo storage pubblico Supabase (per esempio immagini statiche del sito). Fai comunque un backup prima di procedere e non cancellare il progetto Supabase finché non hai verificato il risultato.

### Variabili richieste su Render dopo la migrazione

```text
APP_ENV=production
FLASK_SECRET_KEY=<segreto casuale lungo per le sessioni Flask>
MONKEYART_ADMIN_PASSWORD=<password admin di almeno 14 caratteri>
R2_ENDPOINT=https://<ACCOUNT_ID>.r2.cloudflarestorage.com
R2_BUCKET=artwork
R2_ACCESS_KEY_ID=<Access Key ID S3 di R2>
R2_SECRET_ACCESS_KEY=<Secret Access Key S3 di R2>
R2_PUBLIC_BASE_URL=https://pub-....r2.dev
```

Importante: `R2_ENDPOINT` è l'endpoint S3 mostrato nelle impostazioni R2 e deve terminare con `.r2.cloudflarestorage.com`. `R2_PUBLIC_BASE_URL` è invece l'URL `r2.dev` assegnato al bucket. Non usare l'URL `r2.dev` come endpoint S3 e non aggiungere `/artwork` ai valori. `MONKEYART_HOST` può essere rimosso; il codice usa `0.0.0.0` come host e la porta `PORT` fornita da Render.

### Avvio locale

In sviluppo, se R2 non è configurato, catalogo e upload usano `data/` e `uploads/` locali. In produzione, invece, le quattro variabili R2 sono obbligatorie.
