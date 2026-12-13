# iPhone Foto Transfer

Kopieer foto's en video's van je iPhone naar een USB-stick, via de kabel, zonder iCloud en zonder internet.
Voor Linux en Windows.

![Foto's kiezen](docs/raster.png)

## Wat het doet

- **iPhone lezen via de kabel.** De app vraagt je de iPhone te ontgrendelen en op *Vertrouw* te tikken.
- **Kiezen per foto, per maand of alles.** Klik op een foto om hem te kiezen, vink een maand aan in de zijbalk, of gebruik *Selecteer alles*.
- **Live Photos.** De bijbehorende video gaat mee (of niet, met één schakelaar).
- **HEIC naar JPG.** Optioneel, met behoud van datum en EXIF.
- **Veilig kopiëren.** Elk bestand wordt na het kopiëren opnieuw van de stick gelezen en met SHA-256 vergeleken met het origineel.
- **Geen dubbele.** Wat al op de stick staat, wordt overgeslagen. Je kunt dus gerust later nog eens importeren.
- **Bestemming naar keuze.** Een USB-stick, de map Afbeeldingen op deze computer, of elke andere map of schijf via *Andere map kiezen…*.
- **Bekijken.** Het oogje rechtsboven op elke tegel opent de foto groot. Video's en Live Photos spelen af. Pijltjes = vorige/volgende, spatie = meenemen aan/uit.
- **Swipen.** Beoordeel foto's één voor één: naar rechts = meenemen, naar links = niet meenemen, omhoog of omlaag = twijfel (die bekijk je aan het eind opnieuw). Werkt ook met de pijltjestoetsen; Backspace zet de vorige terug.
- **Opslag van de iPhone.** Model, iOS-versie en hoeveel ruimte er nog vrij is, met een waarschuwing als hij bijna vol is.
- **Snel.** De app gebruikt de miniaturen die iOS zelf bewaart en meerdere verbindingen tegelijk. 14.500 items inlezen duurt ongeveer 3 seconden.
- **Netjes ontkoppelen.** Eén knop ontkoppelt iPhone en stick.
- **Nooit wissen.** De app schrijft niets op de iPhone en wist er niets. Alles blijft op je telefoon staan.

Bestanden komen op de bestemming in `iPhone-fotos/JJJJ/JJJJ-MM/`.

### Opruimen

De zijbalk toont wat je waarschijnlijk niet wilt meenemen. Met één knop gaat het uit je selectie.

| Categorie | Wat |
|---|---|
| Alleen in iCloud | Items waarvan het origineel alleen in iCloud staat (*iCloud-opslag optimaliseren*). Die kunnen niet via de kabel; zet op de iPhone *Download en bewaar originelen* aan. |
| Dubbele | Exacte kopieën (zelfde grootte en inhoud). De oudste blijft. |
| Gelijkende foto's | Foto's die vlak na elkaar zijn genomen en bijna hetzelfde zijn. De scherpste is gemarkeerd als **BEWAREN**. |
| Screenshots | Schermafbeeldingen (PNG). |
| Live Photos | Hoeveel ruimte de video's van Live Photos innemen. Neem eventueel alleen de foto mee. |
| Grote video's | Video's van 500 MB of meer. |

Opruimen haalt items alleen uit de import. Op de iPhone verandert niets.

![Opruimen](docs/opruimen.png)

## Installeren

### Windows

1. Installeer **Apple Apparaten** (Apple Devices) uit de Microsoft Store, of iTunes. Daarmee komt het USB-stuurprogramma van Apple mee.
2. Download `iPhone-Foto-Transfer-Windows.zip` bij [Releases](../../releases), pak uit en start `iPhone Foto Transfer.exe`.

### Linux (Ubuntu, Debian)

```bash
sudo apt install python3-gi gir1.2-adw-1 gir1.2-gtk-4.0 python3-venv ffmpeg usbmuxd
git clone https://github.com/Kurt-Adam20/iphone-foto-transfer.git
cd iphone-foto-transfer
./install-linux.sh
```

Daarna staat *iPhone Foto Transfer* in je appmenu.

Optioneel, voor een koppeling die het besturingssysteem zelf als alleen-lezen afdwingt:
`sudo apt install ifuse libimobiledevice-utils`. De app gebruikt dat dan automatisch.

## Hoe de iPhone gelezen wordt

| Manier | Waar | Opmerking |
|---|---|---|
| `ifuse -o ro` | Linux, als geïnstalleerd | Koppeling is alleen-lezen |
| AFC via [pymobiledevice3](https://github.com/doronz88/pymobiledevice3) | Linux en Windows | De app gebruikt alleen lees-opdrachten |
| gvfs-afc | Linux (GNOME) | Reserve |

## Testen zonder iPhone

```bash
python tools/make_testdata.py testdata
./start.sh --bron testdata/DCIM --doel testdata/stick
```

De Windows-build in GitHub Actions doet precies dit: hij start de app met nepfoto's, kopieert, maakt een screenshot en start daarna ook de gebouwde `.exe`.

## Techniek

Python, GTK4 en libadwaita. Pillow en pillow-heif voor HEIC, ffmpeg voor videominiaturen.
Miniaturen worden lokaal bewaard (`~/.cache/iphone-foto-transfer` of `%LOCALAPPDATA%\iPhoneFotoTransfer`) en mogen gewist worden.
Lettertype: [Inter](https://rsms.me/inter/) (SIL Open Font License, zie `fonts/`).

![Klaar](docs/klaar.png)

## Licentie

MIT
