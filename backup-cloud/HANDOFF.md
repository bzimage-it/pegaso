# Handoff — backup-cloud

Aggiornato al 2026-11-08. Punto di ripresa dopo implementazione di gestione errori/esclusioni e studio della crittografia. Leggere `TODO.md` per la proposta futura; non assumere che i vecchi report descrivano lo stato reale attuale.

## Richiesta appena gestita e limiti di autorizzazione

L'utente ha chiesto di raccogliere tutta la discussione sulla crittografia in uno specifico capitolo di `TODO.md`, aggiornare `AGENTS.md`, tenere traccia delle scelte aperte, fare handoff e prepararsi al commit.

La modalità GPG e la CLI `repo` non sono implementate e non sono state autorizzate: la richiesta è documentale. Non modificarne software/configurazioni né migrare dati fino a un ordine esplicito. `AGENTS.md` è stato aggiornato su richiesta dell'utente: il precedente vincolo di non toccarlo riguardava la vecchia richiesta di crearlo solo se assente, non questa modifica esplicita.

## Stato del programma effettivamente implementato

Python 3.10+ con libreria standard; Bash e rclone installato/configurato separatamente. Una coppia sorgente/destinazione per invocazione.

- `versioned`: copia corrente in `current/`, versioni sostituite/rimosse in `history/<RUN_ID>/`, metadati portabili sotto `.backup-cloud/`. Retention predefinita di 90 giorni dall'archiviazione, dopo verifica riuscita.
- `raw` con `destination_policy: mirror`: replica manuale dell'intero albero locale, compreso lo storico, verso locale o remote compatibile; nessuna propria retention. `source_job_id` controlla baseline e stato del produttore. Non avvia quel job.
- Bootstrap e anomalie richiedono approvazione puntuale, monouso, legata al piano; `approve` non trasferisce, segue `run --approved RUN_ID`.
- Fallimenti non promuovono baseline e non eseguono retention; il commit dei dati non è transazionale. Non promettere rollback o immutabilità dello storico.
- Progresso/heartbeat su stderr, risultato JSON su stdout; `--quiet` sopprime il progresso. Niente segreti o diagnostica provider grezza nei log.

## File e documentazione

- `backup-cloud`: launcher Bash; `backup_guard.py`: CLI, configurazione, inventari, controlli, trasferimenti, verifica, retention, staging e notifiche.
- `drive_mapping.py`: identità e namespace Drive; `scripts/pegaso-backup-cloud`: wrapper installabile in `../bin/`.
- `config/*.example.json`: esempi; configurazioni personali ignorate da Git.
- `tests/test_backup_cloud.py`, `tests/test_drive_mapping.py`, `tests/test_staging_cleanup.py`: fixture isolate, backend locali e Drive simulato.
- `README.md`: comportamento corrente; `SPEC_BACKUP_GDRIVE_AGENT.md`: specifica originale e successive integrazioni, da confrontare con il codice per le estensioni recenti.
- `TODO.md`: capitolo completo sulla crittografia futura, manifest e recupero; `AGENTS.md`: guida ora coerente con il progetto implementato.

## Modifiche implementate durante questa conversazione

### Errori individuali e riuso dello staging Drive

Il ciclo per ID raccoglie gli errori di acquisizione in `failed_files` e continua sugli altri file. Se ne manca almeno uno, termina `partial` con codice 50 prima di modificare `current/`; baseline e storico restano invariati e non viene eseguita retention. Errori di scansione, integrità e sicurezza restano bloccanti.

Ogni file preparato viene verificato e ottiene una piccola ricevuta persistente sotto `prepared/<RUN_ID>/` nella root di stato. Al successivo tentativo, staging riconosciuti tramite gli stessi controlli di proprietà della pulizia possono essere riutilizzati se firma della sorgente, dimensioni e hash coincidono. Il contenuto viene ricontrollato e copiato nel nuovo staging; `reused_files` indica il run d'origine. Nuovo piano e nuova approvazione se richiesta: una vecchia approvazione consumata non si riattiva.

Vecchi run senza ricevute consentono riuso solo per file con dimensione/MD5 sorgente verificabili. Export senza ricevuta o senza metadati affidabili vengono riacquisiti. Contenuti alterati o cambiati in sorgente non vengono riutilizzati. Nel formato attuale lo staging può contenere tutti i file del piano: il limite al singolo file è soltanto una proposta GPG futura.

### Esclusioni con motivazione individuale

Formato attuale:

```json
"exclude_drive_ids": [
  {"id": "ID_DEL_FILE", "reason": "Motivazione specifica"}
]
```

ID validi/univoci e motivazione testuale non vuota sono obbligatori. Esclusioni solo di file su Drive con politica ID. I report `exclude_drive_ids` ed `excluded_files` contengono le motivazioni. Il vecchio formato lista di stringhe più `exclusion_reason` globale resta accettato e viene normalizzato.

Le modifiche agli ID rispetto alla baseline richiedono `drive_exclusions_changed`; cambiare una motivazione invalida un'approvazione pendente. Le esclusioni attive producono warning/codice 10 anche dopo backup verificato. Se un file prima copiato viene escluso, la copia viene archiviata nello storico dopo approvazione. Le baseline continuano a conservare la lista semplice di ID; la migrazione del formato di configurazione non azzera la baseline.

### Pulizia staging e invarianti Drive da preservare

`staging-preview` e `staging-clean` operano sotto lock e senza accesso alla sorgente, anche con spazio sotto riserva. Un backup Drive verificato pulisce i residui precedenti riconosciuti. Non pulire prima di una ripresa se si vuole riusare quei contenuti.

Proprietà tramite report e `.owner.json`, verifica identità/candidato e inventario prima della cancellazione; esclusione di directory sconosciute, manifest incoerenti e legacy `transferring` senza prova di lock ereditato. I processi rclone ereditano i lock. Symlink o modifiche inattese bloccano. Exit 90: lock; 110: pulizia fallita dopo dati verificati; 10: warning/esclusioni.

Drive ammette omonimi: nomi distinti con suffissi `__gdrive_ID`, anche per cartelle duplicate; prenotazioni durature in `drive-name-reservations.json` prima del trasferimento, `drive-state.json` con ricevute dopo verifica. Mai ricostruire silenziosamente registri obbligatori mancanti o riassegnare nomi riservati. Shortcut dangling diventano descrittori JSON espliciti; target precedentemente leggibile perso richiede approvazione.

## Studio futuro GPG: sintesi e questioni aperte

Il dettaglio autorevole della discussione è in `TODO.md`, capitolo «Crittografia del backup e recupero indipendente dalla sorgente».

L'utente accetta PC acceso e temporanei per il file più grande, senza streaming e senza copia locale completa. Proposta: acquisire un file, cifrarlo con chiave pubblica GPG dell'utente, caricarlo/verificarlo, eliminare i temporanei. Picco circa due volte il file più grande più margine. Estensione indipendente da Drive/Koofr, con controllo delle capacità dei peer.

Nomi opachi degli oggetti e manifest completi JSON UTF-8 cifrati sono ancora proposti. Distinguere identità logica, ID provider e versione dell'oggetto. Incrementali i contenuti; ciascun manifest completo deve bastare al ripristino con gli oggetti referenziati, senza catena obbligatoria. Senza ID stabili, non promettere riconoscimento universale delle rinomine.

Proposta CLI separata dalla sorgente: `repo runs/find/versions/select/restore`, ricerca metadati tramite manifest, selezione JSON con riferimenti fissi, recupero in locale con chiave privata e verifica del contenuto originale. `latest` non ripiega silenziosamente sullo storico; `--last-existing` è esplicito. Glob `--name` proposto secondo `fnmatch.fnmatchcase`; semantica di `--path`/`**` aperta.

Da decidere prima di implementare: schema e protocollo di completamento/crash recovery; conferma layout opaco; autenticità/firme/rollback; scelta subkey e rotazione; limiti workspace; retention e garbage collection; indice locale e privacy; sintassi definitiva della CLI e ripristino indipendente. Nessuna chiave privata sul writer se deve solo cifrare; consultazione manifest cifrati e prova di recupero richiedono invece la privata. Verificare il cifrato caricato non prova automaticamente la decifrabilità.

## Situazione reale riferita dall'utente

Nei comandi recenti l'utente usa `config/gdrive-local.json`, job `gdrive-local`, sorgente Drive e destinazione `~/.gdrive`. In un handoff precedente era citato anche `~/.backup-cloud.json`: verificare quale file venga effettivamente passato, senza assumere che siano equivalenti.

Un vecchio run del 24 ottobre era `partial`, exit 50: `copyid` falliva su un documento che mostrava errori anche nel browser; il controllo rclone manuale ha restituito HTTP 404. È stata poi inserita dall'utente un'esclusione individuale nella configurazione personale. Non inserire quel report o inventario nel commit.

È stato segnalato anche un errore di autenticazione Drive: è stata illustrata la procedura `rclone config reconnect`, ma non presumere che l'accesso sia ora valido. La versione rclone storicamente osservata era `v1.60.1-DEV`; non è una verifica della versione attuale.

L'utente dichiara di aver configurato Koofr ed è stato guidato a testare quota, lettura e un piccolo upload; l'esito non è stato riportato. Sono state spiegate sia copia diretta Drive→Koofr sia replica del backup locale. Nessun job Koofr reale o migrazione è stato eseguito dai nostri strumenti. Nessun abbonamento o provider scelto va considerato una decisione architetturale definitiva.

## Verifiche per l'handoff

Verifica completa per questo handoff: `python3 -m unittest discover -s tests -v` — **89 test superati**, 94,394 secondi, su dati isolati. Log locale temporaneo: `/tmp/backup-cloud-handoff-tests.log` (non necessario al ripristino o al commit).

Superati anche `python3 -m py_compile backup_guard.py drive_mapping.py`, `bash -n backup-cloud scripts/pegaso-backup-cloud` e `shellcheck backup-cloud scripts/pegaso-backup-cloud`. Il confronto `cmp` conferma che il wrapper installato `../bin/pegaso-backup-cloud` coincide con la sorgente. `git check-ignore` conferma l'esclusione di report, session launcher, configurazione personale e relativa copia editor.

## Preparazione del commit

Il repository effettivo è il padre `pegaso`. Alla verifica iniziale `backup-cloud/` era interamente non tracciata; anche `../bin/pegaso-backup-cloud` è non tracciato. Esistono modifiche estranee a script, binari e fogli di calcolo: non ripristinarle, includerle o fare staging globale.

`.gitignore` ora esclude, oltre a configurazioni personali e bytecode, copie editor in `config/*~`, report radice `*.out`/`*.out.json` e `codex-lastsession.sh`. File personali esistenti sono conservati sul disco; la preparazione non li cancella.

Perimetro verificato: 18 file candidati sotto `backup-cloud/`: `.gitignore`, `AGENTS.md`, `HANDOFF.md`, `TODO.md`, `README.md`, specifica originale, launcher e moduli Python, wrapper sorgente in `scripts/`, tre JSON di esempio, due unit systemd e tre file di test. Il wrapper installato `../bin/pegaso-backup-cloud` può essere incluso come diciannovesimo file dello stesso progetto: coincide con la sorgente, ma va selezionato esplicitamente. Non fare `git add .` o `git add -A` nel padre.

Titolo proposto per un primo commit del progetto: `add guarded cloud backups and encryption roadmap`. Descrivere backup/versioni, gestione errori/ripresa/esclusioni, test e roadmap GPG non implementata. In questo intervento sono state modificate soltanto documentazione e `.gitignore`; codice e configurazioni personali sono rimasti quelli già presenti. **Nessun file è stato messo in staging e nessun commit è stato creato.** La preparazione ha verificato il perimetro, non modificato l'indice Git del padre.

## Ripresa

Riprendere dal perimetro del commit o da nuove indicazioni dell'utente. La crittografia resta backlog. Non avviare backup, approvazioni, pulizie su dati reali o timer per verificare documentazione/codice. Scrivere nel workspace o in `/tmp`; modifiche al parent `bin/`, home o metadati Git esterni richiedono i permessi previsti dall'ambiente.
