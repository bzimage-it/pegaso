# backup-cloud

Backup unidirezionale tramite **rclone già configurato**, con un JSON per job e una sola coppia sorgente/destinazione per invocazione. Python 3.10+ e Bash; nessuna dipendenza Python esterna. Sviluppato e collaudato su Linux con Python 3.12 e rclone 1.60.1.

## Modalità

- **`versioned`**: salva in `<destination>/current/`; sposta file sostituiti o rimossi in `history/<RUN_ID>/`. Retention predefinita: 90 giorni dalla data di archiviazione, applicata solo dopo un backup verificato. Destinazione locale o remote rclone con move/copy lato server.
- **`raw` + `mirror`**: replica l'intera alberatura locale nella destinazione, comprese `current/`, `history/` e gli eventuali manifest `.backup-cloud/`. Nessun livello aggiuntivo, nessuno storico supplementare, nessuna retention autonoma. Propaga anche le cancellazioni dello storico primario. È invocata manualmente dall'utente.

I file modificati vengono sostituiti; quelli assenti nella sorgente vengono rimossi dalla destinazione dopo i controlli. Usare sempre una directory di destinazione dedicata. `raw` non supporta `keep_extra`.

## Preparazione

Installare `rclone`, `python3` e `bash` tramite il gestore pacchetti di sistema. Configurare i remote separatamente con rclone. Non inserire credenziali nei JSON del progetto. Il programma non crea account o remote e non richiede credenziali per i test.

Dalla directory `backup-cloud/`:

```bash
cp config/gdrive-local.example.json config/gdrive-local.json
# Modificare source, destination e politiche nel JSON.
./backup-cloud --config config/gdrive-local.json dry-run
```

Gli esempi sono in `config/`: `gdrive-local`, `gdrive-cloud` e `local-external`. I percorsi locali devono essere assoluti; `~` viene espanso. Il nome `cloud_backup:` è un segnaposto per un remote esistente. I JSON personali in `config/` sono ignorati da Git. Non avviare gli esempi prima di averne verificato i percorsi.

Il remote deve avere esattamente il nome restituito da `rclone listremotes`, comprese maiuscole, spazi e punti. Per esempio, se il comando mostra `GDrive bzimage.it:`, nel JSON usare `"source": "GDrive bzimage.it:"`; `gdrive:` negli esempi non viene sostituito automaticamente. I [nomi remote rclone](https://rclone.org/docs/#valid-remote-names) possono contenere spazi e punteggiatura supportata. Il preflight segnala un nome assente mostrando i remote disponibili, senza collegarsi al provider.


Il wrapper `../bin/pegaso-backup-cloud` passa gli argomenti al programma, preserva la directory corrente, il codice di uscita e i segnali. Supporta anche l'invocazione tramite symlink. La sua sorgente installabile è `scripts/pegaso-backup-cloud` (predisposta per la posizione `pegaso/bin/`):

```bash
install -m 755 scripts/pegaso-backup-cloud ../bin/pegaso-backup-cloud
../bin/pegaso-backup-cloud --help
```

## Bootstrap e approvazioni

La prima esecuzione prepara un report e si blocca con exit code **20**, senza modificare i dati di destinazione. Lo stesso vale per anomalie oltre soglia. L'output contiene `run_id`, piano dei file aggiunti/modificati/rimossi e regole applicate.

```bash
./backup-cloud --config config/gdrive-local.json run
./backup-cloud --config config/gdrive-local.json report RUN_ID
./backup-cloud --config config/gdrive-local.json approve RUN_ID --reason 'Inventario verificato'
./backup-cloud --config config/gdrive-local.json run --approved RUN_ID
```

Sostituire `RUN_ID` con l'identificativo stampato. `approve` registra l'autorizzazione, **non avvia il backup**; mostra le regole autorizzate. Per selezionarle esplicitamente usare `--rule CODICE` ripetuto per tutti i BLOCK bypassabili del report. `reject RUN_ID` rifiuta il candidato. Le approvazioni scadono dopo 24 ore, valgono una sola volta e vengono invalidate se cambiano sorgente, destinazione, baseline o configurazione. Nessun `--force` permanente. Errori di scansione, sorgenti vuote, path insicuri e lock non si possono approvare.

`bootstrap_requires_approval: false` permette il bootstrap unattended **solo su una destinazione vuota** e con sorgente non vuota. Una destinazione già popolata richiede sempre approvazione. Cambiare identità del job richiede un nuovo bootstrap; usare preferibilmente un nuovo `job_id` e una destinazione distinta. Lo storico della vecchia identità non viene eliminato automaticamente.

## Uso quotidiano

```bash
./backup-cloud --config config/gdrive-local.json run
./backup-cloud --config config/gdrive-local.json status
./backup-cloud --config config/gdrive-local.json verify
./backup-cloud --config config/gdrive-local.json retention-preview
# Replica manuale, indipendente dal comando precedente:
./backup-cloud --config config/local-external.json run
```

Il terminale mostra subito le fasi operative su **stderr**, con orario, inventari completati, numero di file nel piano e risultato finale. Durante ogni operazione rclone o controllo locale prolungato, un messaggio ogni 10 secondi conferma che è ancora in corso, con il tempo trascorso. Il messaggio non è una percentuale di avanzamento e non inoltra la diagnostica grezza del provider. Al termine di `run` e `dry-run`, dopo il JSON, viene ristampata una riga finale `RUN_ID: ...` su stderr. `--quiet` disabilita anche questa riga. Il risultato JSON resta su **stdout**, quindi può essere rediretto separatamente:

```bash
./backup-cloud --config config/gdrive-local.json dry-run > report.json
# Solo risultato ed eventuali errori, senza messaggi di progresso:
./backup-cloud --config config/gdrive-local.json --quiet dry-run
```

`dry-run` esegue inventari, controlli e anteprima rclone, senza scrivere sui peer; può creare report e log nello stato locale. Anche un dry-run può restituire 20 quando richiede approvazione. `verify` legge e confronta integralmente i contenuti senza aggiornare la baseline né applicare retention. `retention-preview` elenca soltanto archivi scaduti validati, senza eliminarli. Non esiste un comando di pulizia autonoma.

Per la replica locale è obbligatorio `destination_mount`, corrispondente al vero mountpoint del disco esterno. Se il volume manca, il job restituisce **100**, senza creare directory sostitutive o pianificare tentativi automatici. Il backup primario già completato resta valido. Facoltativamente, `destination_device: "/dev/disk/by-uuid/UUID"` verifica anche l'identità del device; sono disponibili analogamente `source_mount` e `source_device`.

`source_job_id` nella replica identifica il job che produce la sorgente, per controllarne stato e baseline. Non lo avvia. Se il produttore è rimasto in stato parziale o ha fallito la manutenzione, la replica si blocca. Viene confrontata anche la copia corrente con la baseline del produttore, per rilevare alterazioni successive verificabili tramite dimensioni e hash disponibili. Tutti i comandi che operano sui peer usano un lock esclusivo condiviso sotto la stessa root di stato: niente letture della replica durante sync o retention. `status` e `report` sono consultabili anche durante un job.

## Configurazione

Chiavi sconosciute, duplicate e valori non validi vengono rifiutati. `schema_version`, `job_id`, `mode`, `source` e `destination` sono obbligatori. `raw` richiede `destination_policy: "mirror"` e rifiuta `retention_days` ed esclusioni. Ogni destinazione è riservata a un job; registrazioni sovrapposte vengono bloccate. Il cambio della politica dei nomi richiede un nuovo bootstrap; le approvazioni precedenti non sono riutilizzabili.

| Opzione | Default / significato |
|---|---|
| `retention_days` | 90, solo `versioned`, intero positivo |
| `bootstrap_requires_approval` | `true` |
| `history_window_runs` | 30 backup verificati |
| `approval_ttl_hours` | 24 |
| `command_timeout_seconds` | 3600 per singolo processo rclone |
| `min_free_bytes` | 104857600 di riserva; per disco locale si aggiunge la stima dei file da trasferire |
| `drive_name_policy` | `id` per sorgenti Drive versioned; `block` per rifiutare gli omonimi |
| `export_formats` | `["docx", "xlsx", "pptx", "svg"]` |
| `verify.mode` | `metadata` oppure `download` |
| `exclude` | Pattern rclone, solo `versioned`; richiedono `exclusion_reason` |

Le soglie usano sempre **`>`**, non `>=`. `deleted_files_pct_block: 5` **oppure** `deleted_files_absolute_block: 100` bloccano rimozioni eccessive. `total_bytes_reduction_pct_block: 10` blocca riduzioni di byte comparabili. Le dimensioni sconosciute vengono escluse dai confronti sui byte. Questi controlli riguardano sia la baseline sorgente sia il contenuto effettivo da rimuovere/sostituire sulla destinazione.

`modified_files_pct_warn: 20` avvisa sulle modifiche; `modified_files_block: true` trasforma l'avviso in blocco. `protected_directories: ["Documenti"]` protegge directory esistenti nella baseline. Altri default: `small_files_bytes: 1024`, `small_files_pct_block: 20`, `renamed_files_pct_block: 20`, `extension_changes_pct_block: 20`. Le rinomine usano ID stabili solo se disponibili e univoci; i cambi di estensione considerano anche nomi con stesso percorso senza suffisso.

La statistica usa mediana e MAD su `history_window_runs`, con `history_min_samples: 7`, `history_mad_multiplier: 6`, e MAD minimo pari a 1. Durante il warm-up restano tutte le soglie statiche. Le soglie iniziali vanno tarate sui propri dati, soprattutto per dataset piccoli e scadenze di molti archivi nella replica.

### Omonimi Drive e nomi locali stabili

Per sorgenti Google Drive versioned, `drive_name_policy: "id"` è il default: conserva tutti gli oggetti senza rinominarli o modificarli su Drive. Gli omonimi inizialmente scoperti ricevono nomi locali come `Report__gdrive_ID_COMPLETO.docx`; cartelle omonime ricevono un suffisso analogo. Sono gestite anche collisioni di maiuscole/Unicode, file contro directory ed estensioni prodotte dall'esportazione.

Gli ID provengono da Drive, non vengono generati dal backup. Un oggetto nuovo o una copia è una nuova identità anche se ha lo stesso nome. L'associazione usa ID e ramo di appartenenza: uno shortcut può rappresentare un'ulteriore occorrenza dello stesso contenuto. La scansione non dipende dall'ordine restituito dal provider. Le cartelle con stesso percorso vengono rilette separatamente tramite ID, senza fondere i loro figli. Una root sorgente espressa come sottopercorso deve essere risolvibile senza ambiguità; altrimenti configurare un remote rclone con `root_folder_id` esplicito.

Il manifest conserva nome esportato visto da rclone, percorso sorgente, ID, identità del padre e percorso nel backup. Un nome già assegnato resta riservato anche dopo la rimozione dell'oggetto o un tentativo incompleto: un altro file non lo eredita. Se un file era già salvato senza suffisso e arriva un omonimo, il primo mantiene il percorso e il nuovo riceve un suffisso. Una rinomina effettiva della sorgente aggiorna il percorso; i figli di una cartella mantengono le proprie associazioni. I nomi troppo lunghi vengono abbreviati conservando ID ed estensione; eventuali ulteriori collisioni hanno un disambiguatore registrato.

Le prenotazioni sono salvate atomicamente **prima** di iniziare il trasferimento in `drive-name-reservations.json`, senza promuovere la baseline. Dopo la verifica, `drive-state.json` conserva mappatura e ricevute dei contenuti acquisiti. Copie portabili vengono scritte in `.backup-cloud/name-map.json` e `.backup-cloud/maps/<RUN_ID>.json`. Gli archivi conservano anche i manifest precedenti per risalire ai nomi delle versioni storiche. La replica raw copia questi file senza trasformazioni.

Non cancellare questi registri per risolvere un errore: se manca il manifest necessario a una baseline o a un tentativo incompleto, il programma si blocca anziché assegnare nuovi nomi. Ripristinare lo stato locale da una copia protetta; il manifest portabile può aiutare, ma non ricostruisce automaticamente baseline, autorizzazioni e prenotazioni di tentativi falliti. I manifest per run restano disponibili come metadati di audit; la retention dei contenuti riguarda `history/`.

`drive_name_policy: "block"` mantiene il comportamento precedente, bloccando le collisioni con percorsi e ID nella diagnostica. In modalità ID, le esclusioni per pattern di path sono attualmente rifiutate: usare una root sorgente dedicata; nessun filtro viene applicato in modo ambiguo. Altri backend e la replica raw continuano a rifiutare collisioni non rappresentabili.

### Collegamenti Drive con bersaglio non disponibile

Rclone può elencare un collegamento con MIME `application/vnd.google-apps.shortcut.dangling`, ma non può scaricarne il bersaglio. La modalità ID conserva allora un descrittore `<nome>.gdrive-shortcut.json`, con ID, percorso originale, timestamp, stato `unavailable` e `target_content_copied: false`. Il nome passa attraverso la stessa gestione delle collisioni; nessun file reale viene sovrascritto dal descrittore per una coincidenza di nomi.

Questa rappresentazione produce un avviso esplicito e codice **10**, anche quando i file disponibili sono stati salvati e verificati correttamente. Non significa che il contenuto mancante sia stato recuperato. Se un collegamento prima leggibile diventa dangling, serve approvazione del blocco `shortcut_target_unavailable` prima di archiviare il vecchio contenuto e sostituirlo con il descrittore. Errori generali di autenticazione/scansione restano bloccanti.

Durante la preparazione per ID, `current/` non viene aggiornata: i contenuti acquisiti restano in `.backup-cloud/staging/<RUN_ID>/data/`, visibile con `ls -a` o `du`. Solo dopo acquisizione completa e controlli riusciti vengono trasferiti in `current/`. Se la preparazione fallisce, la destinazione può sembrare vuota con un normale `ls`, pur contenendo dati nello staging nascosto. Il report conserva errore, fase e file coinvolto; l'errore viene mostrato anche su stderr. Un'approvazione già consumata non viene riattivata dopo un errore: preparare e approvare un nuovo piano.

### Errori sui singoli file e ripresa

Durante la preparazione Drive per ID, un errore di acquisizione viene aggiunto a `failed_files` e il programma continua con gli altri file. Se almeno un file manca, il run termina `partial` con codice **50**: `current/`, baseline e storico restano invariati e non viene eseguita retention. Errori di scansione, integrità, percorsi o controlli preliminari restano bloccanti. Questo comportamento non modifica i job senza mappatura Drive.

Ogni contenuto preparato viene verificato tramite MD5 e accompagnato da una piccola ricevuta persistente nella root di stato, sotto `prepared/<RUN_ID>/`. Un nuovo `run` può riutilizzarlo dallo staging riconosciuto, se identità, firma della sorgente e hash del contenuto coincidono. `reused_files` elenca file e run di provenienza. La copia riutilizzata viene verificata anche nel nuovo staging; i vecchi staging vengono puliti soltanto dopo un backup riuscito. Serve spazio per entrambe le copie durante il recupero. Non eseguire `staging-clean` prima di ritentare se si desidera riutilizzare questi dati.

Per i tentativi prodotti da versioni precedenti, il recupero automatico è possibile solo quando il vecchio inventario contiene dimensione e MD5 verificabili. Gli export senza ricevuta oppure senza timestamp/hash sorgente affidabile devono essere acquisiti nuovamente. La ripresa usa un nuovo piano: un'approvazione già consumata non è riutilizzabile.

### Esclusioni esplicite per ID Drive

Per escludere un file non recuperabile, aggiungere al JSON del job, mantenendo le altre impostazioni:

```json
{
  "exclude_drive_ids": [
    {
      "id": "ID_PRIMO_FILE",
      "reason": "Documento non più accessibile"
    },
    {
      "id": "ID_SECONDO_FILE",
      "reason": "Escluso perché contiene dati temporanei"
    }
  ]
}
```

Ogni elemento richiede un `id` univoco e una `reason` testuale non vuota. Sono ammessi solo ID di file, con sorgente Drive `versioned` e `drive_name_policy: "id"`; le directory non sono escludibili. La scansione resta completa e le associazioni dei nomi restano riservate. Il report conserva ID e motivazioni in `exclude_drive_ids`; ogni elemento di `excluded_files` include la propria `reason`. Un ID non presente resta nell'elenco configurato, ma non compare fra i file esclusi trovati.

Ogni modifica agli ID della lista, compresa la rimozione delle esclusioni, produce il blocco approvabile `drive_exclusions_changed` rispetto all'ultimo backup verificato. Eseguire `dry-run`, controllare esclusioni e rimozioni, poi `approve RUN_ID` e `run --approved RUN_ID`. Anche una modifica della sola motivazione invalida un'approvazione pendente; a parità di ID già registrati nella baseline non richiede un nuovo bootstrap o un'approvazione aggiuntiva. Se esiste una copia corrente del file escluso, il piano ne prevede lo spostamento nello storico; il contenuto sorgente non viene cancellato. Le esclusioni attive producono sempre un avviso e codice **10** anche dopo un backup verificato: il file escluso non è stato salvato. Gli altri controlli e le soglie restano applicati.

Per compatibilità è ancora accettato il formato precedente, `"exclude_drive_ids": ["ID_DEL_FILE"]` con una `exclusion_reason` comune: viene convertito in oggetti con `id` e `reason`. Passando al nuovo formato, la proprietà globale può essere rimossa se non serve per i pattern `exclude`. Le baseline precedenti restano utilizzabili; approvazioni preparate con una versione precedente possono richiedere un nuovo piano.

### Verifica e limiti dei backend

Gli inventari contengono path, tipo, dimensione, mtime, ID, MD5 e formato esportato ove disponibili. Per Drive, la mappatura ID risolve i nomi in conflitto prima di confrontarli; negli altri inventari, collisioni e conflitti file/directory vengono rifiutati conservativamente anche su Linux. I timestamp vengono confrontati come istanti, indipendentemente dal fuso rappresentato, con tolleranza di un microsecondo. Due inventari pre-sync e due letture della sorgente durante la verifica rilevano cambiamenti; non costituiscono uno snapshot atomico.

Con la mappatura Drive, il trasferimento usa [rclone copyid](https://rclone.org/drive/#copyid) per leggere ogni oggetto corretto, preparandone i nuovi contenuti sotto `.backup-cloud/staging/<RUN_ID>/` nella destinazione. Solo file nuovi, modificati o non più verificabili vengono acquisiti. Prima di toccare `current/`, lo staging viene verificato e vengono ricontrollati entrambi i peer. Le rimozioni vengono spostate nello storico; `rclone move --backup-dir` applica i file preparati conservando le versioni sostituite. Questo percorso sostituisce il sync per nomi, che non distingue gli omonimi. Gli altri job continuano a usare `rclone sync --backup-dir`.

Per un export nativo privo di hash/dimensione, viene acquisito un solo file temporaneo locale, calcolato il suo hash e verificato il contenuto salvato. Dimensione e hash risultanti sono conservati nelle ricevute; non vengono spacciati per attributi forniti da Drive. Se metadati sorgente e ricevuta sono ancora validi, l'export non viene riscaricato. Senza un timestamp o hash sorgente affidabile, viene riacquisito a ogni run. `verify` controlla integralmente i byte del backup contro la ricevuta dell'export acquisito e ricontrolla i metadati Drive; non confronta due esportazioni nuove, che potrebbero avere differenze binarie pur rappresentando lo stesso documento. Resta il limite di assenza di snapshot atomico del provider.

Lo staging richiede spazio per i file da aggiornare; gli export senza dimensione richiedono inoltre spazio temporaneo locale per un file alla volta. Un fallimento prima del commit conserva `current/`; durante il commit è possibile uno stato parziale, senza rollback automatico. Gli staging incompleti hanno una pulizia separata dalla retention, descritta sotto: vengono riconosciuti tramite report e manifest, mai con una cancellazione indiscriminata della directory `.backup-cloud/`. Il nome locale non viene passato a Drive come criterio di scelta del file.

Per i job senza mappatura, la verifica normale confronta insiemi di file, dimensioni e hash comuni. Se mancano hash confrontabili o dimensioni, esegue `rclone check --download` sull'intero job. `verify.mode: "download"` lo richiede sempre: può comportare lettura completa, traffico e costi cloud. Le directory vuote vengono verificate quando il backend le supporta; se la sorgente ne contiene e il backend non può conservarle, il job viene bloccato. Per modifiche rilevate a dimensione e timestamp invariati, il trasferimento forza la rilettura dei file per evitare che il confronto rclone le salti.

Google Docs/Sheets/Slides sono esportati; inventario e trasferimento usano gli stessi formati. Shortcut Drive vengono normalmente scaricati come contenuti, non come symlink POSIX. I permessi di condivisione Drive non diventano permessi Linux. Non vengono salvati automaticamente commenti, cronologia Google o ACL di condivisione. Le opzioni operative rclone dall'ambiente vengono ignorate per evitare filtri o cancellazioni implicite; rimangono disponibili `RCLONE_CONFIG` e le variabili `RCLONE_CONFIG_*` per le credenziali e i remote già configurati.

Filesystem del disco esterno e fedeltà dei metadati restano da scegliere. In questa versione i **symlink locali e i file speciali bloccano la scansione**, anziché essere saltati o seguiti. Si copiano file ordinari, directory e timestamp supportati; non viene promessa la conservazione di proprietari, ACL, xattr o permessi POSIX. Non viene attivato `--metadata` implicitamente.

Il preflight verifica capacità del backend, accesso tramite inventario e riserva di spazio/quota se disponibile. Quota cloud non esposta: evento WARN e prosecuzione con la riserva non verificabile; un errore di autenticazione o scansione blocca. La scrivibilità remota non è garantibile in sola lettura: un diniego durante il trasferimento viene segnalato come errore, senza retention. Gli alias verso storage locale vengono risolti per i controlli di path; alias cloud che identificano lo stesso account/root non sono sempre riconoscibili. Evitare alias sovrapposti e non riconfigurare i remote durante un job o tra approvazione ed esecuzione.

## Stato, retention e ripristino

Lo stato risiede in `${XDG_STATE_HOME:-$HOME/.local/state}/backup-cloud/`, fuori dai peer: registro job, lock condiviso, e directory per job con baseline, report `runs/`, approvazioni, `metrics.json`, registri Drive dei nomi e contenuti, manifest `archives/` e `logs/events.jsonl`. Scritture atomiche con fsync e umask `077`. Tutti i job dello stesso host devono usare **la stessa root di stato**. Non è un lock distribuito: un solo host scrittore per destinazione.

Ogni archivio completato ha un manifest locale e una copia nella destinazione sotto `.backup-cloud/manifests/`. La retention elimina solo `history/<RUN_ID>` riconosciuti nel registro locale, con identità corretta, manifest di destinazione coerente e inventario ancora corrispondente. Directory sconosciute o archivi di trasferimenti falliti non vengono eliminati. Il cutoff riguarda il momento dell'archiviazione, mai il mtime originario del documento. Il primo bootstrap non applica retention.

Un errore di trasferimento/verifica può lasciare `current/` e `history/` parzialmente modificati: non esiste rollback automatico. La baseline precedente rimane e la replica resta bloccata finché un successivo backup riesce. Un errore di retention è distinto: i dati appena verificati restano validi, ma la manutenzione non viene dichiarata riuscita.

Per recuperare una versione senza sovrascrivere il backup, usare una nuova directory:

```bash
rclone copyto /percorso/backup/history/RUN_ID/Documenti/file.txt /percorso/recupero/file.txt
rclone copy /percorso/backup/history/RUN_ID/Cartella /percorso/recupero/Cartella
# Anche con remote: cloud_backup:backups/gdrive/history/RUN_ID/...
```

Lo storico contiene **solo file sostituiti o rimossi**, non snapshot completi giornalieri. Il ripristino a una data arbitraria richiede ricostruzione e non è automatizzato. Per la copia corrente usare `current/`. Conservare separatamente una copia protetta della root di stato: la replica raw dell'albero dati non la include. I manifest portabili documentano gli archivi, ma non ricostruiscono automaticamente baseline e autorizzazioni. Una directory scrivibile dallo stesso account non è immutabile.

## Pulizia dello staging

Un run riuscito rimuove il proprio staging. Dopo un backup Drive completato e verificato, il programma elimina anche i residui **riconosciuti** dei run precedenti. Un run fallito conserva temporaneamente il suo staging per diagnosi e possibile recupero; la pulizia automatica avviene solo al successivo backup riuscito, senza applicare i 90 giorni di retention dello storico a questi file temporanei.

Per vedere cosa verrebbe eliminato, poi rimuoverlo esplicitamente:

```bash
./backup-cloud --config config/gdrive-local.json staging-preview
./backup-cloud --config config/gdrive-local.json staging-clean
```

Questi comandi operano soltanto su `.backup-cloud/staging/<RUN_ID>/`, sotto lo stesso lock esclusivo dei backup. Non eseguono sync, non richiedono accesso alla sorgente e possono liberare spazio anche sotto la riserva configurata. Controllano comunque destinazione, mount/device, report di provenienza, identità del job e inventario. Non modificano `current/`, `history/`, baseline, mappature o approvazioni. I report rimangono e registrano la pulizia.

I nuovi staging hanno un manifest `.owner.json`, scritto prima di acquisire il primo file. Il processo rclone eredita i descrittori dei lock: anche se il processo Python viene terminato forzatamente, il lock resta occupato finché rclone termina. Una pulizia durante un trasferimento attivo restituisce 90 e non procede. I vecchi staging senza manifest sono riconosciuti solo tramite report e percorsi dei file registrati; i vecchi run rimasti `transferring` senza prova di lock ereditato restano esclusi, perché potrebbe esistere un processo figlio ancora attivo.

Directory sconosciute, identità diverse, manifest incoerenti e contenuti estranei vengono esclusi e riportati con il motivo; non sono cancellati automaticamente. Symlink e modifiche rilevate fra piano e cancellazione interrompono la pulizia. Un nuovo staging riconosciuto può contenere anche file parziali sotto `data/`: l'intera area è temporanea e non costituisce un backup valido.

Exit 10 segnala elementi esclusi da controllare. Exit 110 distingue un errore della pulizia automatica da un errore del backup: i dati appena verificati e la baseline rimangono validi, ma la manutenzione non viene dichiarata riuscita. Un successivo `staging-clean` riuscito può ripristinare lo stato operativo; non promuove mai dati di un run parziale. La replica raw non pulisce gli staging della sua sorgente: li copia come parte dell'albero, se presenti.

Un processo già avviato prima di questo aggiornamento continua a usare il codice precedente. Lasciarlo terminare; la nuova pulizia manuale e quella dei run successivi riconoscono anche i residui compatibili delle versioni precedenti.

## Notifiche

Log locale JSON Lines obbligatorio; email SMTP con STARTTLS e webhook HTTPS opzionali. Per impostazione predefinita vengono notificati blocchi, avvisi ed errori; `success: true` aggiunge gli esiti riusciti. Esempio da integrare nel JSON:

```json
{
  "notifications": {
    "success": true,
    "email": {
      "enabled": true,
      "host": "smtp.example.org",
      "port": 587,
      "from": "backup@example.org",
      "to": "utente@example.org",
      "username_env": "BACKUP_SMTP_USER",
      "password_env": "BACKUP_SMTP_PASSWORD"
    },
    "webhook": {"enabled": true, "url_env": "BACKUP_WEBHOOK_URL"}
  }
}
```

Impostare i segreti nell'ambiente protetto dell'utente/servizio, mai negli argomenti di processo o nel repository. Le notifiche contengono solo evento, job, run e codice di uscita, senza elenco dei documenti. Redirect webhook rifiutati. Errori di notifica sono registrati senza credenziali o diagnostica del provider e non trasformano un backup fallito in successo. La diagnostica rclone distingue remote mancanti, autenticazione scaduta, errori di rete, permessi e opzioni non supportate, senza riportare il testo grezzo che potrebbe contenere token/URL OAuth; per diagnosi dettagliate eseguire controlli rclone separati in un contesto protetto.

## Exit code

| Codice | Significato |
|---|---|
| 0 | Operazione riuscita |
| 10 | Backup verificato con avvisi |
| 20 | Blocco o approvazione richiesta/invalida |
| 30 | Configurazione o stato/I/O non valido |
| 40 | Sorgente o inventario non affidabile |
| 50 | Trasferimento fallito/interrotto |
| 60 | Verifica fallita |
| 70 | Retention fallita dopo verifica riuscita |
| 80 | Notifica fallita dopo operazione riuscita/con avvisi |
| 90 | Lock già occupato |
| 100 | Volume, spazio o destinazione locale non disponibile |
| 110 | Pulizia staging fallita dopo un backup verificato |

Un errore di notifica insieme a un errore del backup preserva il codice del backup e viene registrato separatamente. I codici 10 e 20 non vanno confusi: il primo indica dati verificati con avvisi, il secondo non autorizza l'operazione.

## Pianificazione opzionale del solo backup versioned

Gli esempi `systemd/backup-cloud@.service` e `.timer` non vengono installati o attivati automaticamente. Adattare prima `ExecStart` al proprio checkout, copiare un JSON versioned in `~/.config/backup-cloud/NOME.json`, completare bootstrap/approvazione manualmente e installare le unit utente. Quindi, se desiderato:

```bash
systemctl --user daemon-reload
systemctl --user enable --now backup-cloud@NOME.timer
systemctl --user status backup-cloud@NOME.timer
```

Il timer è giornaliero e persistente; il servizio considera 10 un esito valido con avvisi. Nessun timer o retry viene predisposto per la replica raw. Rclone deve essere configurato per lo stesso utente del servizio. L'esecuzione senza sessione attiva può richiedere lingering, da abilitare separatamente se desiderato. Non è necessario eseguire il programma come root.

## Sviluppo e verifiche

```bash
python3 -m unittest discover -s tests -v
bash -n backup-cloud scripts/pegaso-backup-cloud
shellcheck backup-cloud scripts/pegaso-backup-cloud
python3 -m py_compile backup_guard.py drive_mapping.py
systemd-analyze --user verify systemd/backup-cloud@.service systemd/backup-cloud@.timer
```

I test usano directory temporanee, `RCLONE_CONFIG=/dev/null`, backend locali, un remote alias isolato e un provider Drive simulato per ID con copie/move rclone effettivi su file locali; nessun Drive, credenziale o dato reale. Comprendono trasferimenti rclone effettivi, guasti simulati e controlli delle condizioni bloccanti. Nessun target numerico di coverage è imposto. La mappatura dell’inventario è stata verificata anche in sola lettura su un Drive reale; ciò non equivale al collaudo di un trasferimento completo in produzione. La compatibilità con uno specifico provider cloud deve essere collaudata in un'area dedicata prima dell'uso in produzione; non sono stati eseguiti trasferimenti di produzione verso account cloud reali.

| Requisiti | Implementazione | Verifica |
|---|---|---|
| RF-01 backup/versioni, raw mirror | `Rclone.sync`, `Job.run` | bootstrap/incrementale, raw, ripristino |
| RF-02 inventari e baseline | `normalize_inventory`, `drive_mapping.py`, `compare`, `Job.baseline` | metadati assenti, ordine variabile, omonimi, cartelle duplicate, prenotazioni persistenti, scansione fallita |
| RF-03 soglie/statistiche | `evaluate` | confini percentuali/assoluti, MAD zero, directory protette |
| RF-04 fail-closed | `Job.run`, stato dirty persistente | sorgente vuota, sync parziale, sorgente variabile |
| RF-05 approvazioni | `Job.approve`, binding in `Job.run` | invalidazione, scadenza, rifiuto, riuso |
| RF-06 retention | `Job.retention` | età di archiviazione, manifest, modifiche, directory sconosciute |
| RF-07 notifiche | `Job.event`, `Job.notify` | errori SMTP/webhook e assenza segreti nei log |
| RF-08 integrità/path/lock | `preflight`, `Rclone.verify`, `locked` | alias, symlink, mount assente, lock, modifica stessa dimensione/mtime |
| RF-09 pianificazione | unit `systemd/`, exit code CLI | validazione unit; raw manuale |

La specifica originale con il frammento Bash di partenza resta in `SPEC_BACKUP_GDRIVE_AGENT.md`; la sintassi implementata e i limiti effettivi sono documentati qui.
