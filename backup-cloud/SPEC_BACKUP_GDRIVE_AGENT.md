# Specifiche per agente di sviluppo — backup-cloud

**Stato:** implementazione iniziale disponibile — job singoli, replica raw mirror manuale; provider cloud e filesystem da collaudare/definire. Sintassi e limiti effettivi: `README.md`.  
**Piattaforma di riferimento:** Ubuntu 24.04 / Linux  
**Sorgente:** remote `gdrive:` configurato in rclone  
**Destinazioni:** disco locale oppure remote rclone già configurato; default locale `$HOME/.gdrive`  
**Architettura:** Bash principale + Python 3 (libreria standard ove possibile) + rclone + systemd user timer

## 1. Mandato dell'agente

**Ambito delle modalità:** i requisiti di creazione dello storico e retention nelle sezioni 1–9 riguardano la modalità `versioned`. La modalità `raw`, descritta nella sezione 11, replica un'alberatura locale già esistente senza aggiungere storico o applicare una propria retention. I controlli di accesso, integrità, anomalie, path e concorrenza valgono per entrambe le modalità, con verifiche adattate al rispettivo contratto.

Realizzare, a partire dallo script originale `backup-gdrive.sh` riportato sotto, con nuovo nome pubblico `backup-cloud`, un sistema di backup periodico **unidirezionale** da Google Drive a disco locale oppure a un altro cloud tramite rclone, incrementale, con conservazione delle versioni precedenti, retention configurabile (90 giorni predefiniti), controlli preventivi di anomalie, notifiche configurabili e test automatizzati. Non trasformarlo in una sincronizzazione bidirezionale.

**Vincolo fondamentale:** in caso di errore, incertezza sull'inventario, anomalia bloccante o controllo non completato, **non modificare la copia `current`, non cancellare versioni storiche e non aggiornare il riferimento dell'ultimo backup valido**. Fail closed.

L'agente deve implementare codice funzionante, test e documentazione, non limitarsi a produrre uno schema. Non eseguire operazioni distruttive sui dati reali dell'utente durante sviluppo o collaudo.

## 2. Base di partenza e modifiche richieste

Il file originale contiene:

```bash
#!/bin/bash
set -euo pipefail

DEST="$HOME/.gdrive"
DATE=$(date +%Y-%m-%d_%H-%M-%S)

rclone sync gdrive: "$DEST/current" \
    --backup-dir "$DEST/history/$DATE" \
    --create-empty-src-dirs \
    --log-file=/var/log/rclone-gdrive.log \
    --log-level INFO \
    --stats 30s

HISTORY="$DEST/history"
CUTOFF=$(date -d '90 days ago' +%Y-%m-%d_%H-%M-%S)

for dir in "$HISTORY"/????-??-??_??-??-??; do
    [ -d "$dir" ] || continue
    name=${dir##*/}
    if [[ "$name" < "$CUTOFF" ]]; then
        echo "Elimino backup storico: $dir"
        rm -rf -- "$dir"
    fi
done
```

Preservare l'impostazione `rclone sync ... --backup-dir`, ma correggere: log in `/var/log` non scrivibile da utenti ordinari; assenza di lock; assenza di preflight; assenza di rilevazione anomalie; cancellazione storici senza controllo di integrità/contesto; nessuna gestione dell'inventario; assenza di approvazione e notifiche.

## 3. Requisiti funzionali

### RF-01 — Backup e versionamento

- Backup da un remote Google Drive configurato (es. `gdrive:`) a una destinazione locale o cloud configurata per job, incrementale mediante `rclone sync`. Default locale: `$HOME/.gdrive/current`.
- Versioni sovrascritte e file cancellati dalla sorgente devono essere archiviati in `<destination>/history/<RUN_ID>/` tramite `--backup-dir` (non eliminati immediatamente). `current` e `history` devono appartenere alla stessa destinazione rclone, in percorsi separati e non sovrapposti.
- `RUN_ID` univoco, ad esempio timestamp UTC + suffisso univoco; nessuna collisione anche in esecuzioni ravvicinate.
- Non eseguire `sync` se la sorgente è illeggibile, vuota in modo inatteso, parzialmente enumerata o se il filesystem di destinazione non è idoneo.
- Supportare file e cartelle con spazi, caratteri Unicode e nomi particolari; nessuna interpolazione di path non validata.
- Gestire esplicitamente documenti nativi Google Docs/Sheets/Slides: esportazione configurabile (es. DOCX/XLSX/PPTX/PDF), inventario coerente con il risultato effettivamente salvato, documentare perdita di caratteristiche non esportabili e limiti di fedeltà.
- Non considerare il backup una copia completa di permessi, commenti, cronologia versioni e altri metadati Google Drive non esportati.

### RF-02 — Inventari e confronto

- Prima di ogni backup, generare un inventario completo della sorgente usando `rclone lsjson` ricorsivo con metadati appropriati; validare codice di uscita, schema, conteggi, errori e completezza ragionevolmente verificabile.
- Registrare per file: percorso normalizzato, tipo, dimensione (se disponibile), timestamp, ID stabile del provider (se disponibile), hash (se disponibile), eventuale formato di esportazione. Gli attributi assenti non devono essere inventati.
- Usare un inventario di riferimento **dell'ultimo backup completato e verificato**, conservato in modo atomico; mantenere separati inventario candidato e inventario sospetto.
- Rilevare aggiunte, modifiche, rimozioni, spostamenti/rinomine (se identificabili mediante ID), cambiamenti di dimensione, cartelle scomparse e variazioni aggregate.
- Calcolare metriche sia in numero di file sia in byte; i documenti Google nativi con dimensione assente non devono alterare indebitamente le percentuali sui byte.
- La prima esecuzione (bootstrap) non dispone di baseline: prevedere un'esplicita inizializzazione, con riepilogo e conferma, oppure una modalità unattended autorizzata in configurazione. Non inferire che una sorgente vuota sia corretta.

### RF-03 — Soglie statiche e storiche

Implementare soglie configurabili e un motore di regole con severità `INFO`, `WARN`, `BLOCK`. Valori iniziali **proposti e da validare**, non universali:

| Metrica | Soglia iniziale | Reazione |
|---|---:|---|
| File rimossi rispetto alla baseline | >5% **oppure** >100 file | BLOCK |
| Riduzione byte complessivi | >10% | BLOCK |
| File modificati | >20% | WARN (configurabile BLOCK) |
| Scomparsa di directory protette | almeno 1 | BLOCK |
| Inventario sorgente vuoto dopo baseline non vuota | qualsiasi | BLOCK |
| Errori di scansione/autenticazione, manifest non valido | qualsiasi | BLOCK |
| Molti file diventati vuoti o molto piccoli | soglia configurabile | WARN/BLOCK |
| Cambiamento massivo di estensioni o rinomine | soglia configurabile | WARN/BLOCK |

- Prevedere **soglie assolute e percentuali** con logica dichiarata, protezione da divisione per zero e dataset piccoli.
- Consentire whitelist/esclusioni mirate, motivate e tracciate; evitare che una regola di esclusione nasconda errori globali.
- Analisi statistica su una finestra configurabile (default 30 backup validi): confrontare il volume di cambiamenti con distribuzioni storiche robuste (es. mediana e MAD), con gestione del caso MAD=0, pochi campioni e attività stagionale. Le regole statiche restano sempre attive; le statistiche non devono ridurre le protezioni statiche.
- Se mancano campioni storici sufficienti, usare soltanto le soglie statiche e registrare che il modello statistico è in warm-up.
- Conservare i motivi dettagliati della decisione e le metriche che l'hanno determinata.

### RF-04 — Comportamento in caso di anomalia

- `BLOCK`: interrompere **prima** di `rclone sync`, non eseguire retention, non aggiornare baseline; produrre report e notifica.
- `WARN`: per impostazione predefinita continuare solo se non vi sono rischi distruttivi o condizioni incerte; tutte le decisioni devono essere esplicite e configurabili. Non trattare errori di lettura come WARN.
- Se `rclone sync` fallisce o il controllo successivo fallisce, non effettuare retention né avanzare la baseline. Segnalare che `current` potrebbe essere **parzialmente modificata** e lo storico parzialmente popolato: `rclone sync` non è transazionale. Evitare false dichiarazioni di rollback automatico.
- Per la protezione supplementare usare, dove supportato e verificato, `--max-delete` e altri limiti di rclone. Non presumere che `--max-delete` protegga da sovrascritture, cifratura o alterazioni massive.

### RF-05 — Approvazione CLI per singola esecuzione

- CLI esemplificativa: `backup-cloud status`, `backup-cloud run`, `backup-cloud approve <RUN_ID>`, `backup-cloud reject <RUN_ID>`, `backup-cloud report <RUN_ID>`, `backup-cloud dry-run`.
- L'approvazione deve riferirsi a un **inventario candidato specifico**, identificato da hash e RUN_ID, e indicare le regole bypassate; registrare timestamp, utente locale e motivazione opzionale.
- Dopo l'approvazione, prima di operare, rigenerare/ricontrollare l'inventario: se è cambiato, **invalidare l'approvazione** e richiederne una nuova. Non prevedere un `--force` permanente che disattivi tutti i controlli.
- L'approvazione può bypassare solo soglie di variazione dati esplicitamente selezionate; non può bypassare errori di autenticazione, manifest incompleti, path insicuri, fallimenti di lock o integrità.
- L'approvazione vale una volta e non può essere riutilizzata.

### RF-06 — Retention

- Retention predefinita di **90 giorni**, configurabile.
- Applicarla alle cartelle `history/<RUN_ID>` usando il timestamp di **archiviazione** (RUN_ID o manifest), non il mtime dei file originali.
- Eseguire la pulizia solo dopo un backup riuscito, controlli post-backup riusciti e assenza di anomalie bloccanti. Mai durante il bootstrap o una prima esecuzione non approvata.
- Per la prima versione, cancellare solo directory storiche riconosciute, con manifest valido e percorso sotto una root canonica verificata; nessuna cancellazione mediante glob non validati o path ricavati direttamente da dati remoti.
- Modalità di anteprima della pulizia, registrazione dettagliata di elementi/byte rimossi e controllo dello spazio disponibile.
- Documentare che retention di 90 giorni delle versioni precedenti **non equivale a snapshot giornalieri completi**; una versione modificata più volte ha una propria storia di sostituzioni.
- Se una cancellazione storica fallisce, segnalare l'errore e mantenere lo stato coerente, senza considerare riuscita la manutenzione.

### RF-07 — Notifiche e osservabilità

- Canali configurabili: log locale obbligatorio; email SMTP e webhook HTTP(S) opzionali.
- Eventi: bootstrap, backup riuscito (riepilogo configurabile), WARN, BLOCK, errore di sync, errore di verifica, retention fallita, errore di notifica, spazio insufficiente.
- Log strutturati (JSON Lines preferito) con RUN_ID, timestamp UTC, severità, codice evento, metriche e stato; log leggibili anche da terminale. Non registrare token OAuth, password o segreti.
- I segreti devono stare in file con permessi restrittivi o variabili d'ambiente protette, mai nel repository o in argomenti di processo visibili quando evitabile.
- Un fallimento della notifica non deve essere interpretato come backup riuscito; registrarlo distintamente e restituire uno stato riconoscibile.

### RF-08 — Integrità e sicurezza

- Preflight: verificare dipendenze, configurazione rclone, accesso al remote, scrivibilità e spazio del filesystem, correttezza delle directory, assenza di symlink pericolosi e lock esclusivo (`flock`).
- Verifica post-backup: esito di rclone, confronto inventario/manifest di destinazione, verifica di dimensioni e hash ove tecnicamente disponibili. Fornire modalità `verify` separata con verifica più approfondita, eventualmente campionaria, e documentare limiti degli hash Google Docs esportati.
- Prevedere protezioni contro la cancellazione accidentale o malevola: account/permessi separati, eventuali snapshot filesystem read-only e supporto progettuale per storage immutabile in futuro. **Non dichiarare immutabile una directory locale scrivibile dallo stesso account che esegue il backup.**
- Per v1 prevedere destinazioni locali e remote rclone compatibili con il versionamento richiesto; controllare le capacità del backend prima del trasferimento. Storage immutabile/WORM resta un'estensione, senza simulare garanzie non presenti. Rclone e i remote devono essere già configurati dall'utente: il programma non crea account, remote o credenziali.
- Non eseguire come root salvo necessità motivata. Applicare umask restrittiva (es. `077`).
- Prevedere esclusione delle directory locali di log, stato e lock dalle eventuali scansioni della copia `current`.

### RF-09 — Pianificazione

- Per il backup `versioned`, fornire `systemd --user` service e timer di esempio, con periodicità giornaliera configurabile, `Persistent=true` ove appropriato e comportamento documentato se l'utente non ha una sessione attiva (lingering opzionale). La replica `raw` è invocata dall'utente: nessun timer dedicato, avvio automatico o concatenamento con il job primario.
- Evitare esecuzioni concorrenti anche se il timer viene avviato manualmente.
- Definire exit code distinti almeno per successo, warning, blocco anomalia, errore sorgente, errore trasferimento, errore verifica e errore retention.

## 4. Struttura proposta

```text
backup-cloud/
├── backup-cloud                # entry point e orchestrazione
├── backup_guard.py             # inventari, diff, regole, approvazioni, report
├── config/                     # un JSON per job, esempi senza credenziali
│   ├── gdrive-local.example.json
│   └── gdrive-cloud.example.json
├── systemd/
│   ├── backup-cloud@.service
│   └── backup-cloud@.timer
├── tests/
│   ├── test_inventory.py
│   ├── test_rules.py
│   ├── test_approval.py
│   ├── test_retention.py
│   └── test_integration.py
└── README.md
```

Layout dati predefinito per una destinazione locale (su cloud, stessa separazione `current/` e `history/` sotto la root remota):

```text
$HOME/.gdrive/
├── current/                     # ultima copia disponibile
├── history/<RUN_ID>/            # versioni rimosse o sovrascritte
└── .backup-cloud/manifests/      # manifest portabili degli archivi
```

Stato e log sempre locali, separati per job:

```text
${XDG_STATE_HOME:-$HOME/.local/state}/backup-cloud/<JOB_ID>/
├── baseline.json                # ultimo backup validato
├── runs/<RUN_ID>.json            # report, inventari candidati e approvazioni
├── metrics.json                  # finestra delle esecuzioni valide
├── archives/<RUN_ID>.json         # manifest locali di retention
├── status.json                   # validità dei dati e ultima operazione
├── logs/
└── backup.lock
```

Non collocare file di stato e log dentro `current`. Le scritture di baseline/approvazioni devono essere atomiche (file temporaneo, flush/fsync dove opportuno, rename atomico) e protette da lock.

## 5. Sequenza operativa obbligatoria

1. Acquisire lock esclusivo e caricare configurazione validata.
2. Eseguire preflight locale e remoto; fallire in sicurezza in caso di errore.
3. Acquisire inventario completo e candidato, conservarlo separatamente.
4. Confrontarlo con la baseline; calcolare statistiche e regole statiche/storiche.
5. Su BLOCK: salvare report, notificare e uscire senza `sync` e senza retention.
6. Se esiste un'approvazione valida, controllare corrispondenza esatta di RUN_ID/hash inventario e regole bypassabili; consumarla una sola volta.
7. Eseguire `rclone sync` con `--backup-dir`, limiti di sicurezza e log.
8. Eseguire verifiche post-backup; se falliscono, preservare la baseline e lo storico e segnalare possibile stato parziale.
9. Solo dopo esito positivo, promuovere atomicamente l'inventario a baseline e registrare le metriche del backup valido.
10. Eseguire retention con controlli di path, timestamp e manifest; notificare l'esito.
11. Rilasciare lock e restituire exit code appropriato.

**Nota TOCTOU:** Google Drive può cambiare tra inventario e sync. Implementare un controllo di coerenza pre/post e dichiarare i limiti: `rclone` non fornisce uno snapshot atomico di Google Drive. Se la sorgente cambia in modo rilevante, non promuovere una baseline non corrispondente. Per le operazioni di cancellazione/sovrascrittura ad alto rischio, valutare una fase di staging o un piano di trasferimento basato su manifest, senza dichiarare garanzie che il backend non offre.

## 6. Configurazione iniziale indicativa

```json
{
  "schema_version": 1,
  "job_id": "gdrive-local",
  "mode": "versioned",
  "source": "gdrive:",
  "destination": "/mnt/backup/gdrive",
  "retention_days": 90,
  "history_window_runs": 30,
  "bootstrap_requires_approval": true,
  "thresholds": {
    "deleted_files_pct_block": 5,
    "deleted_files_absolute_block": 100,
    "total_bytes_reduction_pct_block": 10,
    "modified_files_pct_warn": 20,
    "protected_directories": []
  },
  "notifications": {
    "log": true,
    "email": { "enabled": false },
    "webhook": { "enabled": false }
  },
  "verify": { "mode": "metadata" }
}
```

La sintassi definitiva deve essere documentata, validata con schema o controlli equivalenti e mantenuta retrocompatibile ove possibile. Le soglie iniziali sono esempi da tarare sui dati reali. Definire esplicitamente se il superamento usa `>` o `>=` e testare i valori al confine.

## 7. Test e criteri di accettazione

### Test unitari obbligatori

- Inventari identici, nuovi file, modifiche, rimozioni, rinomine con ID stabile, timestamp assenti, dimensioni assenti, documenti Google nativi.
- Soglie percentuali/assolute, denominatore zero, MAD zero, finestra storica insufficiente, cartelle protette.
- Path con spazi/Unicode, symlink, directory di retention non riconosciute, timestamp non validi.
- Approvazione valida, scaduta, riutilizzata, associata a inventario diverso e tentativo di bypassare errore non autorizzabile.
- Errori SMTP/webhook, nessun segreto nei log.

### Test di integrazione obbligatori

- Usare remote `rclone` di test o backend locale simulato, **mai il Drive reale dell'utente**; usare directory temporanee isolate.
- Prima esecuzione con bootstrap, successiva senza cambiamenti, aggiornamento file, eliminazione, recupero di una versione da history.
- Cancellazione massiva, modifica massiva, directory scomparsa, sorgente vuota, errore di autenticazione simulato, scansione incompleta.
- Sync interrotto a metà: nessuna promozione della baseline, nessuna retention, messaggio di stato parziale.
- Due esecuzioni contemporanee: solo una acquisisce il lock.
- Retention: file originariamente vecchio ma archiviato oggi non viene eliminato; storia scaduta viene eliminata soltanto dopo backup valido; nessuna cancellazione fuori dalla root.
- Test del ripristino di un file sovrascritto e di una directory cancellata, con istruzioni riproducibili.
- Verificare timer e service con strumenti di validazione systemd, se disponibili.

### Criteri di accettazione

1. Nessuna cancellazione di `current` o `history` prima di preflight e analisi riusciti.
2. Un'anomalia bloccante lascia intatti `current`, `history` e baseline.
3. In caso di sync fallito, lo script non dichiara rollback riuscito e non avvia retention.
4. La retention usa l'età dell'archiviazione, non l'mtime dei file originali.
5. Un'approvazione vale per una sola esecuzione e uno specifico inventario.
6. Un file modificato o cancellato può essere recuperato dallo storico finché non scade la retention.
7. Nessun segreto nei log o nel repository.
8. Tutti i test automatizzati passano; README documenta installazione, configurazione, bootstrap, restore, troubleshooting e limiti.

## 8. Priorità di implementazione

**Fase 1 (MVP obbligatorio):** refactoring Bash, lock, preflight, log locali, inventari Python, soglie statiche, BLOCK fail-closed, backup-dir, retention sicura, approvazione per singola esecuzione, unit/integration test, README e systemd timer.

**Fase 2 (obbligatoria per completare la v1):** statistiche storiche, notifiche email/webhook configurabili, verifiche approfondite di integrità, test di recupero e reportistica.

**Fase 3 (estensioni, non blocca v1):** ulteriori backend verificati, storage immutabile/WORM, snapshot filesystem protetti, quarantena non distruttiva, dashboard.

## 9. Istruzioni operative all'agente

- Prima di modificare i file, ispezionare il repository e lo script originale; conservare il file originale o documentare il diff.
- Non richiedere credenziali reali per eseguire test; predisporre mock e fixture.
- Evitare dipendenze Python non necessarie; se introdotte, dichiarare versioni e motivazione.
- Usare `shellcheck` e test Bash dove disponibili; controllare la sintassi con `bash -n`.
- Non introdurre cancellazioni irreversibili senza test di sicurezza dei path e modalità dry-run.
- Per ogni requisito indicare file di implementazione e test corrispondenti.
- Consegnare codice, esempi di configurazione, unit systemd, README, comandi di installazione/test e una tabella requisiti → test.
- Se una garanzia richiesta non è tecnicamente realizzabile con `rclone`/Google Drive, documentare il limite e proporre mitigazioni senza promettere atomicità o immutabilità inesistenti.


## 10. Proposta di configurazione multi-destinazione

### Decisioni e prerequisiti

- Nome pubblico del programma: `backup-cloud`; implementazione prevista: entry point Bash e supporto Python.
- Rclone è installato e già configurato dall'utente. I JSON contengono riferimenti ai remote esistenti, mai token o password. Il programma usa la configurazione rclone disponibile all'utente di esecuzione, anche sotto systemd.
- Sorgente in modalità `versioned`: Google Drive; in modalità `raw`: alberatura locale esistente. Destinazione: directory locale o remote rclone compatibile. La scelta del provider cloud può essere rinviata senza cambiare il modello di configurazione.

### Modello proposto: un JSON per job

Ogni invocazione opera su un solo job, con un peer sorgente e un peer destinazione. Non prevedere comandi aggregati, fan-out o catene automatiche. Un job descrive una coppia sorgente/destinazione e le sue politiche. Per salvare Google Drive sia su disco sia su cloud usare due job indipendenti, ciascuno con baseline, lock, approvazioni e log propri; in modalità `versioned`, anche retention propria. Iniziare con file autonomi e nessuna ereditarietà implicita; estrarre impostazioni condivise solo se necessario.

Esempio minimo locale:

```json
{
  "schema_version": 1,
  "job_id": "gdrive-local",
  "mode": "versioned",
  "source": "gdrive:",
  "destination": "/mnt/backup/gdrive",
  "retention_days": 90
}
```

Esempio minimo cloud, con `cloud_backup:` come nome illustrativo di un remote già configurato:

```json
{
  "schema_version": 1,
  "job_id": "gdrive-cloud",
  "mode": "versioned",
  "source": "gdrive:",
  "destination": "cloud_backup:backups/gdrive",
  "retention_days": 90
}
```

In modalità `versioned`, la destinazione identifica una root riservata al programma: aggiungere `current/` e `history/<RUN_ID>/` automaticamente. Gli esempi minimi ereditano solo i default documentati del programma; non disattivano controlli, verifiche o approvazione bootstrap.

CLI proposta, da implementare e documentare:

```bash
backup-cloud --config config/gdrive-local.json dry-run
backup-cloud --config config/gdrive-local.json run
backup-cloud --config config/gdrive-cloud.json run
backup-cloud --config config/gdrive-cloud.json status
```

### Isolamento e protezioni richieste

- Validare schema, chiavi sconosciute, ID univoci e destinazioni non sovrapposte; vietare sovrapposizioni tra sorgente e destinazione. Identificare alias e limiti di rilevamento documentabili.
- Legare baseline e approvazioni anche all'identità della configurazione: cambiare sorgente, destinazione, filtri o formato di esportazione richiede nuova inizializzazione, senza riutilizzare approvazioni precedenti.
- Per job distinti, impedire scritture concorrenti sulla stessa destinazione; il lock per job da solo non protegge da destinazioni condivise. Per v1, un solo host scrittore per destinazione; il lock locale non è distribuito.
- Su disco verificare mount atteso quando configurato, scrivibilità e spazio; su cloud verificare accesso e capacità del backend. Una quota non disponibile non equivale a spazio illimitato: dichiarare la limitazione e la politica applicata.
- Retention remota tramite API rclone, mai trattando un percorso remoto come path locale. Eliminare solo prefissi gestiti con manifest valido; verificare il contenuto prima della cancellazione e offrire anteprima.
- In modalità `versioned`, verificare compatibilità di `--backup-dir`: stesso remote della destinazione e supporto a move/copy lato server. Se mancano le capacità richieste, bloccare il job senza degradare a cancellazioni prive di storico.
- Valutare hash, dimensioni, precisione timestamp, nomi ed esportazioni per ciascuna coppia di backend; nessuna dichiarazione universale di verifica completa.
- Tra provider diversi, prevedere normalmente traffico attraverso la macchina che esegue rclone, senza richiedere una copia locale completa di staging. Valutare banda, quote ed eventuali costi del provider selezionato.
- Testare localmente con backend simulati; i test di capacità su un provider reale richiedono un'area di collaudo dedicata, mai i dati di produzione.

### Punti ancora da discutere

- Frequenza del backup `versioned`, eventualmente pianificato dall'utente; la replica `raw` viene avviata manualmente.
- Filesystem del disco esterno e fedeltà richiesta per permessi, symlink e altri metadati.
- Cifratura della copia remota e requisiti di ripristino dello stato locale.
- Provider effettivo e verifica delle sue capacità prima di dichiararlo supportato.

Riferimenti tecnici: [rclone paths e backup-dir](https://rclone.org/docs/), [rclone sync](https://rclone.org/commands/rclone_sync/).


## 11. Modalità raw: replica di un backup esistente

### Scopo e struttura

Copiare l'intera alberatura sorgente così come organizzata, senza introdurre un nuovo livello `current/`, senza `--backup-dir` e senza calcolare scadenze. Caso d'uso: backup versionato Google Drive → disco locale, poi replica disco locale → disco esterno.

```text
/mnt/backup/gdrive/                 /media/usb/repliche/gdrive/
├── current/                       ├── current/
└── history/                       └── history/
```

Copiare il contenuto della root sorgente, compresa tutta la `history/` esistente. Nessuna gestione speciale dei file storici nella replica: sono normali dati sorgente. Stato e log del job raw restano esterni all'alberatura copiata. La replica dei dati non costituisce automaticamente un backup dello stato operativo conservato sotto XDG_STATE_HOME.

### Politica confermata: mirror

Per la prima versione, la modalità `raw` supporta soltanto `destination_policy: "mirror"`, da dichiarare esplicitamente nel JSON. La scelta è stata confermata dall'utente; eventuali politiche alternative sono rinviate.

| Elemento nella sorgente | Comportamento sulla destinazione |
|---|---|
| Nuovo file | Copia |
| File modificato sullo stesso path | Sostituisce senza conservare la versione precedente |
| File rimosso | Elimina la copia dopo i controlli previsti |
| Directory storica eliminata dal job principale | Elimina anche la directory storica replicata |

La semantica è quella di `rclone sync`, senza `--backup-dir`: l'albero della destinazione viene allineato alla sorgente dopo un'esecuzione riuscita e verificata. Trasferimenti interrotti possono lasciare una replica parziale.

Quando il job principale elimina una cartella storica scaduta, la successiva replica elimina la stessa cartella dal disco esterno. È propagazione di una rimozione, non retention autonoma: il disco esterno non conserva una storia più lunga del backup primario.

Mostrare rimozioni e sovrascritture nel dry-run; mantenere soglie, controlli e approvazioni puntuali previsti. Rifiutare per ora valori di `destination_policy` diversi da `mirror`. La politica `keep_extra` (`rclone copy`) resta fuori dall'ambito iniziale: conserva extra ma può sovrascrivere file e lasciare dati obsoleti in `current/`.

### Configurazione proposta

```json
{
  "schema_version": 1,
  "job_id": "local-external",
  "mode": "raw",
  "source": "/mnt/backup/gdrive",
  "destination": "/media/usb/repliche/gdrive",
  "destination_policy": "mirror",
  "source_job_id": "gdrive-local"
}
```

`source_job_id` non avvia il job sorgente e non crea una catena: serve solo a individuarne stato e lock. È facoltativo per alberature generiche, necessario quando si replica un backup gestito da un altro job sullo stesso host per coordinarne l'accesso. Validare che identifichi il job che scrive effettivamente la root sorgente. La modalità raw rifiuta `retention_days` e le impostazioni di creazione dello storico; rendere `mode` esplicito in tutti i job.

### Coerenza e controlli

- Il job raw deve leggere una sorgente stabile: coordinare lock del job produttore e del consumatore, con ordine deterministico che eviti deadlock, oppure usare uno snapshot filesystem verificato. Il lock della sorgente deve impedire anche retention e modifiche manuali effettuate tramite il programma durante tutta la copia. Le modifiche esterne non rispettano questi lock: documentare il limite e verificare gli inventari pre/post.
- Se la sorgente è un backup gestito, richiedere che l'ultimo tentativo di aggiornamento sia completato e verificato; dopo un sync primario interrotto bloccare la replica finché non viene ristabilita una sorgente valida. La sola presenza della baseline precedente non dimostra che `current/` sia coerente.
- Verificare mount e identità dei volumi sorgente/destinazione configurati, così un disco assente non viene scambiato per una directory vuota o per una directory sul filesystem di sistema. Una sorgente vuota inattesa deve bloccare il job. Se il disco esterno manca, non eseguire la replica e restituire uno stato distinto di mancata esecuzione con motivo ed exit code non zero; non creare directory sostitutive, non annullare il backup primario già completato e non pianificare tentativi automatici. La successiva invocazione è a carico dell'utente.
- Operare soltanto in una sottodirectory dedicata del disco esterno. Il bootstrap su destinazione non vuota richiede inventario e approvazione esplicita; nessuna rimozione di dati estranei durante l'adozione.
- Confermato dall'utente: mantenere preflight, controlli sulle sovrascritture, soglie sulle rimozioni, approvazioni manuali puntuali e dry-run anche senza retention. Il superamento di una soglia bloccante richiede approvazione manuale valida prima di procedere. Le rimozioni attese di storico vanno rendicontate separatamente, senza bypassare automaticamente le soglie di sicurezza.
- Verifica finale: confrontare l'intero insieme dei path e contenuti verificabili tra sorgente e destinazione; gli extra residui impediscono di dichiarare la replica mirror completata.
- Definire la fedeltà supportata: file, directory vuote, timestamp, symlink, permessi e altri metadati dipendono dal filesystem e dalle opzioni. Non promettere una copia bit-per-bit di tutti i metadati; bloccare incompatibilità che causerebbero collisioni o perdita di dati.
- Testare aggiunte, modifiche, rinomine, rimozioni, scadenza dello storico primario, extra in destinazione, sorgente in aggiornamento, precedente sync fallito, disco assente, sorgente vuota, nomi incompatibili e interruzione della copia. Verificare che non venga creato uno storico aggiuntivo e che non parta retention autonoma.

Riferimenti: [rclone copy](https://rclone.org/commands/rclone_copy/), [rclone sync](https://rclone.org/commands/rclone_sync/).


## 12. Link, permessi e filesystem: distinzione dei requisiti

- Google Drive usa shortcut e permessi di condivisione, che non equivalgono a symlink e permessi POSIX. Nel comportamento ordinario del backend Drive, rclone scarica il contenuto referenziato dagli shortcut, incluse le directory, senza trasformarli automaticamente in symlink locali. Rappresentare correttamente gli shortcut nell'inventario e segnalare target inaccessibili o cicli; una scansione incompleta non autorizza il sync.
- I permessi di condivisione Drive non si traducono automaticamente in proprietario, gruppo e bit `rwx` Linux. I file locali ricevono i permessi risultanti da creazione, umask e regole del filesystem. Rclone offre funzioni per leggere alcuni metadati Drive, ma questo non equivale a ripristinare le condivisioni come permessi locali. L'eventuale conservazione separata di tali metadati richiede un requisito esplicito.
- La replica raw può comunque incontrare permessi o symlink creati localmente: non inferire che il download ordinario da Drive produca symlink POSIX. La scelta di preservare, seguire o rifiutare symlink locali e la conservazione dei permessi restano da definire insieme al filesystem di destinazione, senza omissioni silenziose.
- Filesystem del disco esterno: questione aperta. Non assumere supporto POSIX uniforme; documentare e verificare capacità e limitazioni prima di promettere fedeltà dei metadati.

Riferimenti: [Drive shortcuts](https://rclone.org/drive/#shortcuts), [Drive metadata](https://rclone.org/drive/#metadata), [backend locale](https://rclone.org/local/).


## 13. Implementazione e collaudo iniziali

L'entry point `backup-cloud` richiama `backup_guard.py` (sola libreria standard). Gli esempi JSON sono in `config/`, il wrapper da installare in `../bin/pegaso-backup-cloud` è conservato anche in `scripts/`, e `tests/test_backup_cloud.py` contiene test unitari e integrazioni con rclone locale/alias isolato. `README.md` documenta configurazione definitiva, exit code, bootstrap, ripristino, limiti e tabella requisiti → test.

I test non accedono a Google Drive o ad altri account reali. Prima di dichiarare supportato un provider cloud specifico occorre collaudare capacità, esportazioni, verifiche, quota e retention in un'area dedicata. La preservazione di permessi, ACL e symlink locali resta fuori dall'ambito iniziale: symlink e file speciali bloccano la scansione, senza omissioni silenziose. I backend che non possono conservare directory vuote vengono bloccati se l'inventario ne contiene.

Le verifiche ordinarie usano gli hash disponibili e passano al confronto dei contenuti scaricati se mancano hash comuni/dimensioni; `verify` forza sempre il confronto integrale. Non è predisposta una pianificazione interna della verifica: l'eventuale invocazione periodica resta esterna. Non esiste pulizia autonoma dello storico o orchestrazione di più job.


## 14. Gestione degli omonimi Drive implementata

La politica predefinita `drive_name_policy: "id"` conserva tutti gli omonimi tramite ID forniti da Drive e manifest persistente. `drive_mapping.py` assegna nomi portabili, conserva prenotazioni per oggetti rimossi e rilegge per ID i rami con cartelle duplicate. Nessuna modifica dei nomi sorgente. I documenti esportati mantengono l'estensione del formato configurato.

Il flusso Drive acquisisce per ID i soli contenuti necessari in staging sulla destinazione; verifica i contenuti e la coerenza dei peer prima del commit. Il commit usa spostamenti verso lo storico e `rclone move --backup-dir` dai file preparati, poiché `rclone sync` per nomi non può distinguere omonimi. Le altre sorgenti e la replica raw mantengono il flusso sync esistente. Gli export privi di dimensione/hash vengono acquisiti una volta in un file temporaneo e verificati tramite una ricevuta del contenuto catturato.

Le associazioni sono registrate in `drive-name-reservations.json` prima del trasferimento e in `drive-state.json` dopo verifica; copie portabili sono in `.backup-cloud/name-map.json` e `.backup-cloud/maps/<RUN_ID>.json`. I manifest storici conservano lo stato precedente. Mancanza dei registri necessari comporta blocco, senza riassegnazione silenziosa. Le approvazioni includono l'hash della mappatura.

Test aggiuntivi in `tests/test_drive_mapping.py`: ordine di elenco variabile, aggiunta/rimozione di omonimi, rinomine, ID mancanti o ripetuti, cartelle duplicate e annidate, collisioni di esportazione/Unicode, staging corrotto, sorgente variabile, interruzioni, ripristino, retention e replica raw. Il README descrive sintassi effettiva, gestione delle prenotazioni e limiti, incluse esclusioni per path non disponibili con la mappatura ID.


## 15. Collegamenti Drive dangling

Gli oggetti segnalati da rclone come `application/vnd.google-apps.shortcut.dangling` non vengono scaricati come contenuti: la modalità ID conserva un descrittore JSON con provenienza e indicazione esplicita del bersaglio non disponibile. Il report e l'exit code segnalano WARN; nessuna dichiarazione di copia del contenuto mancante. Un collegamento precedentemente leggibile diventato dangling richiede approvazione prima di archiviare il vecchio contenuto e sostituirlo con il descrittore. Restano bloccanti gli errori di scansione o autenticazione.

I report dei trasferimenti falliti conservano anche fase e file coinvolto; gli errori vengono stampati su stderr. Lo staging è sotto `.backup-cloud/staging/`, non in `current/`: un trasferimento interrotto durante la preparazione può lasciare solo questa directory nascosta nella destinazione. La copia corrente viene aggiornata dopo acquisizione completa e verifiche preliminari riuscite.


## 16. Ciclo di vita e pulizia dello staging

Ogni nuovo staging è registrato da un manifest `.owner.json` prima della prima acquisizione. Dopo un backup Drive verificato, eliminare anche i residui riconosciuti dei run precedenti. Conservare temporaneamente lo staging fallito fino a un successivo successo o a una pulizia esplicita; non applicare la retention degli archivi allo staging.

Comandi `staging-preview` e `staging-clean`: stessa esclusione reciproca dei backup, controlli di destinazione/mount, provenienza tramite report, identità e manifest, nessuna scrittura a `current`, `history`, baseline o registri dei nomi. I processi rclone ereditano i lock, così l'interruzione del solo processo Python non consente di eliminare un'area ancora in scrittura. I run legacy `transferring` senza prova di questa protezione restano esclusi.

Directory sconosciute o non coerenti sono riportate e preservate. I vecchi run senza marker sono riconoscibili tramite report e soli path registrati. La pulizia manuale non richiede sorgente disponibile né spazio sopra la riserva. Errori della manutenzione automatica restituiscono 110 mantenendo validi i dati appena verificati. Test dedicati in `tests/test_staging_cleanup.py`.
