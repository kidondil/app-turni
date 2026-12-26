# LAPS Turni: APK pilota Android

Il profilo `android-pilot` compila un APK di distribuzione interna (senza Play
Store), non un development client. Mantieni lo stesso pacchetto Android
(`it.laps.turni`) e la stessa chiave di firma per i futuri aggiornamenti
installabili sopra il primo APK. La PWA continua a essere pubblicata su Vercel
e non dipende da Expo Update.

## Prima configurazione (una sola volta)

Dal terminale, nella cartella `frontend`, esegui:

```sh
npm ci
npx eas-cli@latest login
npx eas-cli@latest whoami
npx eas-cli@latest init
npx eas-cli@latest update:configure
```

Accedi con il tuo account Expo e verifica che il progetto collegato sia
`@kidondil/laps-turni`. Se il progetto esiste, collega quello giusto; se non
esiste, crealo sotto `kidondil`. Verifica che il comando abbia inserito
`extra.eas.projectId` e `updates.url` in `app.json` e abbia conservato
`runtimeVersion.policy = fingerprint`. Il controllo degli aggiornamenti avviene
all'avvio senza attendere il download per mostrare la versione già disponibile.
Non condividere credenziali o chiavi di firma.

Nell'ambiente Expo **preview** del progetto, aggiungi la variabile di testo
`EXPO_PUBLIC_BACKEND_URL` con valore `https://app-turni.onrender.com`.
È l'indirizzo pubblico del backend già usato dalla PWA, non una chiave o un
segreto. Lo stesso ambiente va usato per la build e per gli OTA.

## Primo APK (quando si decide di avviare la build)

```sh
npx eas-cli@latest build --platform android --profile android-pilot
```

Al primo avvio della build, usa una chiave Android gestita nell'account Expo
del progetto. Il link di distribuzione interna può essere accessibile a
chiunque lo abbia: tienilo nel gruppo di prova oppure limita l'accesso
dai dettagli del progetto Expo.

Su un solo telefono Android: installa l'APK, accedi, controlla il calendario
e, come amministratore, apri un CSV da **Importa turni del mese**. Verifica
l'anteprima senza confermare un'importazione sui turni reali durante il test.
Esportazione del calendario e download del modello CSV restano sulla PWA.

Il file `.easignore` alla radice limita l'archivio della build al frontend
ed esclude i file locali di configurazione, le chiavi e i CSV. Dopo il
collegamento a Expo, prima della prima build, si può ispezionare l'archivio
con `npx eas-cli@latest build:inspect --platform android --profile android-pilot --stage archive --output ../eas-android-inspect`,
usando una cartella di destinazione non ancora esistente.

## Prova OTA

Dopo aver installato l'APK, pubblica una piccola modifica visibile, solo nel
canale pilota (un aggiornamento Android non pubblica la PWA):

```sh
npx eas-cli@latest update --platform android --channel android-pilot --environment preview --message "Prova OTA Android"
```

Apri l'app con la connessione attiva, poi chiudila completamente e riaprila
per applicare l'aggiornamento. Se cambia la parte nativa, il fingerprint
cambia: crea un nuovo APK, invece di usare un OTA per la build precedente.
