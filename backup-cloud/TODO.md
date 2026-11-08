# Sviluppi futuri

Aggiornato al 2026-11-08. Questo documento distingue requisiti espressi dall'utente, proposte da valutare e decisioni ancora aperte. Non descrive funzionalità già disponibili. Il comportamento attuale è documentato in `README.md`; il contesto per riprendere il lavoro è in `HANDOFF.md`.

## Crittografia del backup e recupero indipendente dalla sorgente

**Stato: studio progettuale, implementazione non autorizzata.** L'utente ha chiesto di documentare la discussione come sviluppo futuro e di non modificare software o configurazioni per attivare la crittografia senza una sua richiesta esplicita. La richiesta di aggiornare questa documentazione non autorizza tale implementazione. Nomi di opzioni, formato del repository e JSON seguenti sono proposte, non interfacce utilizzabili oggi.

### Contesto e requisiti concordati

- Il caso iniziale è Google Drive → Koofr, con circa 10 GB di sorgente dichiarati dall'utente; il backup locale è stato avviato dall'utente, ma dimensione finale ed esito vanno verificati al momento opportuno.
- La modalità deve essere indipendente dal provider: sorgenti e destinazioni locali o remote supportate da rclone, subordinatamente alle capacità necessarie. Non promettere supporto indiscriminato a qualunque backend.
- L'utente vuole usare le proprie chiavi e un programma come GPG. Il formato `rclone crypt` non accetta direttamente chiavi OpenPGP.
- È accettabile usare il PC acceso per elaborare il backup; non serve funzionamento a PC spento.
- È accettabile un'area temporanea limitata al file corrente. Non occorre e non si vuole mantenere localmente una seconda copia completa dei circa 10 GB.
- Evitare una pipeline in streaming nella prima versione, se complica gestione degli errori, verifiche e ritentativi.
- Il recupero deve funzionare con perdita totale dell'accesso alla sorgente e del vecchio PC, disponendo di repository e materiale di decifratura.
- Servono strumenti CLI agevoli per esplorare, cercare, scegliere file/versioni e ripristinarli localmente decifrati.
- I controlli di inventario, soglie, approvazioni, locking e mancata promozione dei tentativi incompleti restano requisiti di sicurezza.

### Alternative discusse e orientamento corrente

1. **rclone crypt sopra un remote Koofr:** integrazione naturale con rclone, cifratura lato client di contenuti e nomi, ma formato e gestione delle chiavi propri di rclone. Non richiede di per sé una copia locale completa: la replica del backup locale era una proposta operativa distinta. È stata discussa anche la variante backup locale verificato → replica cifrata, che riutilizza lo storico locale.
2. **GPG per file con chiavi dell'utente:** proposta corrente, con temporanei su disco e caricamento del risultato cifrato. Permette di cifrare con la sola chiave pubblica, tenendo privata e passphrase fuori dal processo automatico. Eventuali firme richiederebbero invece una chiave privata di firma.
3. **Pipeline in streaming:** tecnicamente valutabile, anche con `rclone rcat`, ma rinviata su indicazione dell'utente. Non confondere l'esclusione della pipeline con il divieto di leggere a blocchi per calcolare hash.

Non è stata decisa l'adozione di archivi monolitici, repository restic/Borg o Koofr Vault. Non introdurli come scelte già approvate.

Se si rivalutasse `crypt`: usare un remote separato sopra una sottocartella esclusiva del provider, nomi `standard` e cifratura delle directory; tutte le operazioni, compresi storico, staging e manifest, dovrebbero passare attraverso quella vista. Conservare password di cifratura e salt personalizzato in password manager e copia offline, distinti dalle credenziali del provider; il salt personalizzato è necessario al recupero. La password offuscata in `rclone.conf` non è una protezione robusta del file: valutare configurazione cifrata e sblocco automatico. La rotazione non va fatta cambiando semplicemente la password dello stesso remote: richiede una strategia di ricifratura e destinazione distinta. Verificare hash con rilettura/`cryptcheck`, capacità di move/copy, nomi lunghi espansi dalla cifratura, ripresa, retention e recupero da macchina nuova. Né `crypt` né GPG proteggono retroattivamente i dati già presenti in chiaro su Drive o disco locale.

### Flusso proposto: un file alla volta

1. Scansione completa della sorgente, confronto con baseline e destinazione, piano, soglie ed eventuale approvazione.
2. Identificazione dei contenuti già acquisiti e verificabili, da riutilizzare senza nuova cifratura/upload.
3. Per ogni file nuovo/modificato: acquisizione/export in area temporanea privata, misura e SHA-256 del contenuto originale, cifratura GPG in un secondo file, controllo dell'esito e SHA-256 del cifrato.
4. Eliminazione del temporaneo in chiaro dopo cifratura riuscita; upload del cifrato con nome opaco; verifica dell'oggetto remoto, ricevuta persistente; eliminazione del temporaneo cifrato prima del file successivo.
5. Nuovo controllo degli inventari, produzione e upload del manifest completo cifrato; pubblicazione finale di un indicatore di completamento verificabile.
6. Avanzamento della baseline solo dopo verifica e completamento; retention solo dopo successo. Un marker remoto non rende transazionali tutte le operazioni: definire riconciliazione e verifica dopo crash.

Picco locale previsto: circa due volte il file più grande, più overhead GPG, manifest, stato e riserva. Originale e cifrato coesistono durante la cifratura. Dimensioni degli export possono essere sconosciute: definire controllo dello spazio durante download/cifratura e arresto prima di esaurire il volume. La cancellazione ordinaria dei temporanei non promette cancellazione sicura, soprattutto su SSD; valutare disco/workspace cifrato e swap.

Continuare sugli altri file dopo errori individuali, senza dichiarare completo il run. Conservare e riconoscere sul cloud gli oggetti verificati riutilizzabili; non accumulare temporanei di più file sul PC. Dopo un crash può restare il file corrente: pulizia limitata ad aree di proprietà accertata. Fallimenti di scansione, integrità, chiavi e sicurezza restano bloccanti.

### Oggetti, identità e incrementalità

I nomi casuali sono una proposta per evitare di pubblicare nomi originali; l'utente ha espresso perplessità. Il modello deve distinguere:

| Elemento | Esempio | Significato |
|---|---|---|
| Percorso originale | `Documenti/relazione.docx` | Nome e collocazione ricostruibili |
| Identità logica | `F001` | File riconosciuto fra esecuzioni |
| Identità della sorgente | ID provider, quando affidabile | Associazione al file logico, nel contesto della sorgente |
| Oggetto cifrato | `O103.gpg` | Una versione del contenuto già acquisita |

Esempio: run 1 associa `F001` a `O101`; una modifica nel run 2 produce `O103`; una rinomina riconoscibile nel run 3 cambia il percorso, mantenendo `F001` e `O103`. Un file invariato riutilizza lo stesso oggetto. GPG non va rieseguito per riconoscere l'uguaglianza del contenuto: usare firme sorgente, hash e ricevute già registrati, tenendo conto degli export Google non necessariamente riproducibili byte per byte.

Con ID persistenti affidabili riconoscere rinomine/spostamenti; senza tali ID usare prudentemente il percorso e trattare una rinomina come rimozione più aggiunta, salvo prove ulteriori. Un hash uguale dimostra contenuto uguale, non identità logica. Non promettere ricostruzione universale delle rinomine o identificazione infallibile di cancellazione/ricreazione fra due scansioni. Omonimi e shortcut richiedono anche il contesto della sorgente.

Ogni manifest completato descriverebbe **l'intero inventario** di quel backup. Sono incrementali i contenuti caricati, non la necessità di applicare una catena di delta: il manifest selezionato e tutti gli oggetti referenziati devono bastare al ripristino. Lo stesso oggetto in molti run non rappresenta molte versioni del contenuto. Percorsi e rinomine possono avere una storia distinta.

### Formato del repository e manifest proposti

```text
REPOSITORY/
├── objects/
│   └── OBJECT_UUID.gpg
└── runs/
    └── RUN_ID/
        ├── manifest.json.gpg
        └── completed.json
```

JSON UTF-8 cifrato con GPG; niente serializzazioni eseguibili o dipendenze dal programma per leggere il formato dopo decifratura. Questo schema è illustrativo e usa segnaposto:

```json
{
  "format": "pegaso-encrypted-backup",
  "format_version": 1,
  "repository_id": "REPOSITORY_UUID",
  "run_id": "RUN_ID",
  "parent_run_id": "RUN_PRECEDENTE",
  "created_at": "2026-11-08T15:30:00Z",
  "source": {"type": "drive", "identity": "IDENTITA_SORGENTE"},
  "entries": [
    {
      "file_id": "F001",
      "source_id": "ID_PROVIDER_SE_DISPONIBILE",
      "path": "Documenti/relazione.docx",
      "type": "file",
      "mtime": "2026-11-08T10:20:00Z",
      "object_id": "O103",
      "plaintext_size": 48200,
      "plaintext_sha256": "HASH_ORIGINALE"
    },
    {"path": "CartellaVuota", "type": "directory"}
  ],
  "objects": {
    "O103": {
      "path": "objects/O103.gpg",
      "ciphertext_size": 48700,
      "ciphertext_sha256": "HASH_CIFRATO",
      "recipient_fingerprints": ["FINGERPRINT_DESTINATARIA"]
    }
  }
}
```

`parent_run_id` sarebbe informativo, non indispensabile al ripristino del run. Includere esclusioni con motivazioni, limitazioni degli export/shortcut, rappresentazione delle directory e versioni dei formati. Definire precisione dei timestamp, percorsi, Unicode, campi obbligatori/opzionali e gestione delle future versioni.

Il manifest cifrato contiene percorsi, hash originali e associazioni. `completed.json` sarebbe scritto per ultimo e conterrebbe solo riferimenti, dimensione e hash del manifest cifrato, senza nomi originali. L'hash verifica coerenza, non autenticità contro un avversario che sostituisce manifest e marker: firme e protezione da rollback sono decisioni aperte. Quantità, dimensioni e tempi degli oggetti restano in parte osservabili.

### Configurazione ipotizzata

Un nuovo job e una directory dedicata separano il formato cifrato da `current/history` esistenti. Mantenere soglie ed esclusioni pertinenti. Il JSON seguente **non è accettato dal programma attuale**:

```json
{
  "schema_version": 1,
  "job_id": "gdrive-koofr-gpg",
  "mode": "versioned",
  "source": "GDrive bzimage.it:",
  "destination": "koofr:backups/gdrive-gpg",
  "retention_days": 90,
  "bootstrap_requires_approval": true,
  "encryption": {
    "type": "gpg",
    "recipients": [
      {
        "fingerprint": "FINGERPRINT_COMPLETA",
        "public_key_file": "~/.config/backup-cloud/chiave-pubblica.asc"
      }
    ]
  },
  "workspace": {
    "directory": "~/.cache/backup-cloud/gdrive-koofr-gpg",
    "min_free_bytes": 1073741824
  },
  "verify": {"mode": "ciphertext_download"}
}
```

Fingerprint completa e validazione delle chiavi pubbliche, con gestione di subkey, scadenze e revoche note. Niente chiavi private/passphrase nel JSON del backup. Più destinatari consentirebbero una chiave aggiuntiva di recupero. Definire pinning, aggiornamenti e rotazione delle chiavi; aggiungere un destinatario alla configurazione non rende leggibili automaticamente tutti gli oggetti vecchi a quel destinatario.

I nomi e la versione dello schema di configurazione sono ancora proposti. Valutare se estendere `versioned` o introdurre una modalità/formato esplicito; `raw` non deve acquisire implicitamente una seconda retention.

### Verifica, retention e stato locale

- La verifica automatica con sola chiave pubblica confronta i byte cifrati caricati con quelli prodotti; non dimostra la decifrabilità. Etichettare distintamente verifica del trasferimento e prova di ripristino.
- Con chiave privata disponibile, decifrare e controllare l'hash originale. Pianificare un vero recupero da un'altra macchina prima dell'adozione.
- Lo stato locale contiene baseline, ricevute, associazioni e report: occupa poco rispetto ai documenti, ma può esporre nomi originali. Definire protezione e copia di recupero cifrata.
- Con perdita dello stato e sola chiave pubblica non si possono leggere i manifest: serve una ricostruzione assistita con chiave privata, senza indovinare mappature o promuovere dati incompleti.
- Conservare le versioni per 90 giorni dalla sostituzione/rimozione, non dal mtime originale. Definire come conciliare tale regola con manifest completi mantenuti per data.
- Non eliminare mai oggetti referenziati da un manifest conservato; mantenere almeno l'ultimo backup completo. Garbage collection, oggetti orfani e run incompleti richiedono proprietà verificabile, riferimenti controllati e periodo di sicurezza da definire.
- La crittografia non impedisce cancellazioni con credenziali compromesse e non rende immutabile il repository. Restano utili copie indipendenti e protezioni lato provider.

### CLI proposta per consultazione, selezione e recupero

Un ramo `repo` deve funzionare senza `--config` del job e senza connessione alla sorgente. `--repository` accetta percorsi locali o rclone, così anche una copia locale completa dell'archivio è recuperabile. Tutti i comandi seguenti sono futuri:

```bash
pegaso-backup-cloud repo --repository koofr:backups/gdrive-gpg runs
pegaso-backup-cloud repo --repository koofr:backups/gdrive-gpg find --name '*relazione*' --scope all
pegaso-backup-cloud repo --repository koofr:backups/gdrive-gpg versions --file-id F001
pegaso-backup-cloud repo --repository koofr:backups/gdrive-gpg select --file-id F001 --run latest --out recupero.json
pegaso-backup-cloud repo --repository koofr:backups/gdrive-gpg select --path 'Documenti/' --recursive --at '2026-11-05T23:59:59+01:00' --out recupero.json
pegaso-backup-cloud repo --repository koofr:backups/gdrive-gpg restore --selection recupero.json --to ~/recuperati --dry-run
pegaso-backup-cloud repo --repository koofr:backups/gdrive-gpg restore --selection recupero.json --to ~/recuperati
```

- `runs`: esecuzioni completate, data, esito e conteggi; distinguere incompleti e corrotti. Nessun recupero deve promuovere automaticamente un run parziale.
- `find`: nomi e percorsi originali, ID, prima/ultima presenza, versioni e presenza nell'ultimo backup; opzioni proposte `--name`, `--path`, `--ignore-case`, `--scope latest|all`, `--run`, `--json`. Ricercare anche nomi precedenti quando collegabili. Non è una ricerca nel testo dei documenti.
- `versions`: raggruppare il contenuto invariato presente in più run, mostrare separatamente rinomine, timestamp originale e data del backup. Non attribuire identità certa a rinomine su sorgenti che non la forniscono.
- `select`: uno o più `--file-id`, oppure percorso/cartella con `--recursive`; produrre un JSON ispezionabile con repository, manifest, oggetti, percorsi, dimensioni e hash. Nessun segreto, ma nomi leggibili. Legare la selezione a manifest specifici, non rivalutare `latest` al momento del restore.
- Selettori temporali mutuamente esclusivi: `--run latest` (default, ultimo run completo), `--run RUN_ID`, `--at TIMESTAMP` (ultimo completo entro l'istante), `--last-existing` (ultima versione disponibile anche se rimossa in seguito). Non fare fallback silenzioso da `latest` allo storico. Preferire timestamp con fuso esplicito; comportamento delle sole date da decidere.
- `restore`: validare selezione contro manifest/repository, scaricare, verificare hash cifrato, decifrare, verificare hash originale, ricostruire percorsi sotto `--to`; report di recuperati/saltati/falliti. Prevedere `--on-conflict fail|skip|rename|overwrite`, default senza sovrascrittura. Recuperi di più versioni in directory distinte.
- Rifiutare traversal, percorsi assoluti malevoli, symlink e collisioni del filesystem di ripristino; pubblicare il file recuperato solo dopo verifiche riuscite.
- Catalogo locale ricostruibile dai manifest, aggiornato senza scaricare contenuti. Consultazione e recupero richiedono accesso alla chiave privata per decifrare i manifest. Portachiavi utente o `--gpg-home` proposto; definire cifratura/cache dell'indice e pulizia.
- Il recupero deve bastare con accesso al repository, chiave privata/passphrase, GPG e strumento/documentazione: niente dipendenze obbligatorie dal vecchio PC, dal job o da Drive.

### Convenzione wildcard proposta per `--name`

Semantica portabile di Python `fnmatch.fnmatchcase`, applicata all'intero nome base senza directory; sensibile alle maiuscole salvo `--ignore-case`:

| Pattern | Significato |
|---|---|
| `*` | Zero o più caratteri |
| `?` | Esattamente un carattere |
| `[abc]` | Un carattere nell'insieme |
| `[0-9]` | Una cifra |
| `[!abc]` | Un carattere fuori dall'insieme |

Esempi: `--name '*relazione*'`, `--name 'relazione*'`, `--name '*.pdf'`, `--name 'foto_??.jpg'`. Quotare il pattern per impedirne l'espansione dalla shell locale. `--name-literal 'relazione[finale].pdf'` proposto per corrispondenza esatta. Non sono espressioni regolari. Restano da specificare Unicode/case folding e semantica di `--path`, separatori `/`, `*` rispetto alle sottocartelle e `**`, anche in combinazione con `--recursive`.

### Decisioni aperte e ordine del lavoro

- [ ] Approvazione esplicita dell'utente prima di implementare; confermare GPG, layout opaco e formato dei manifest.
- [ ] Configurazione definitiva, compatibilità delle versioni, modalità supportate e comportamento senza cifratura; nessuna migrazione implicita.
- [ ] Contratto dei backend, ID stabili/percorsi, shortcut, omonimi, export e directory vuote.
- [ ] Chiavi pubbliche importate in portachiavi isolato o portachiavi utente; selezione delle subkey, revoche note, scadenze, destinatari multipli e rotazione.
- [ ] Autenticità di manifest/marker e del catalogo, firme facoltative con chiave separata, rischio di sostituzione e rollback. La sola cifratura a chiave pubblica non autentica il produttore del backup.
- [ ] Limiti del workspace, riserva locale vs quota remota, export senza dimensione, gestione di file più grandi dello spazio disponibile, temporanei e interruzioni.
- [ ] Protocollo di upload/completamento e riconciliazione fra manifest remoto e baseline locale dopo crash; ripresa con/senza stato.
- [ ] Regole esatte di retention e garbage collection, riferimenti protetti, grace period e capacità richiesta sul cloud.
- [ ] Costo delle verifiche, stato preciso esposto nel report, piano di prove periodiche di decifratura.
- [ ] Specifica finale della CLI, combinazioni filtri/selettori, wildcard di percorso, ordinamento, paginazione, JSON e codici di uscita.
- [ ] Protezione di indice, selezioni, report e stato locale; formati portabili e ripristino senza repository originale collegato.
- [ ] Recupero selettivo e storico, conflitti, directory vuote, permessi/metadati e test su filesystem diversi.

Ordine proposto dopo autorizzazione: definire schema/protocollo e recupero documentato; fixture GPG locali; implementare insieme writer e reader; aggiungere CLI di ricerca/selezione/restore; collaudare errori/ripresa/retention e recupero su un ambiente nuovo; solo infine prova controllata sul provider reale. Nessuna chiave o dato reale nei test.

### Riferimenti tecnici consultati

- [rclone crypt](https://rclone.org/crypt/): livello di cifratura, nomi, metadati, chiavi e limiti.
- [rclone cryptcheck](https://rclone.org/commands/rclone_cryptcheck/): verifica del formato crypt, non verifica di oggetti GPG.
- [Configurazione cifrata rclone](https://rclone.org/docs/#configuration-encryption): distinta dalla cifratura dei contenuti. Nel programma attuale `RCLONE_CONFIG_PASS` è mantenuta dal filtro d'ambiente; `RCLONE_PASSWORD_COMMAND` è filtrata. Questo problema riguarda l'alternativa crypt/configurazione, non implica una scelta già fatta per GPG.
- [Operazioni GnuPG](https://www.gnupg.org/documentation/manuals/gnupg/Operational-GPG-Commands.html): cifratura a destinatari, decifratura, firme.
- [Identificazione chiavi GnuPG](https://www.gnupg.org/documentation/manuals/gnupg/Specify-a-User-ID.html): fingerprint per automazione.
- [rclone rcat](https://rclone.org/commands/rclone_rcat/): alternativa streaming discussa e rinviata.
