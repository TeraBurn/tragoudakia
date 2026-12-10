<p align="center"><img src="icon.png" width="96" alt=""></p>

# Τραγουδάκια (Tragoudakia)

**Τραγούδια από το YouTube σε MP3 για το αυτοκίνητο.** · *YouTube songs to MP3 for the car.*
[English below](#english)

Μια μικρή εφαρμογή για Windows. Γράφεις ένα τραγούδι ή επικολλάς συνδέσμους
YouTube (βίντεο ή ολόκληρες λίστες), και φτιάχνει MP3 που παίζουν τα
ραδιόφωνα αυτοκινήτου, με σωστά ελληνικά ονόματα. Μετά τα αντιγράφει σε USB.

## Κατέβασμα
1. Από τη σελίδα [**Releases**](../../releases/latest) κατέβασε το **`Tragoudakia.exe`**.
2. Διπλό κλικ. Δεν χρειάζεται εγκατάσταση.
   Την πρώτη φορά τα Windows μπορεί να πουν «Τα Windows προστάτευσαν τον υπολογιστή σας»:
   πάτα **Περισσότερες πληροφορίες → Εκτέλεση οπωσδήποτε**.

Όταν βγαίνει νέα έκδοση, η εφαρμογή δείχνει το κουμπί **Ενημέρωση τώρα**: με ένα
κλικ κατεβαίνει η νέα και ξανανοίγει μόνη της. Η έκδοση φαίνεται πάνω δίπλα στο όνομα.

## Χρήση
1. Γράψε ένα τραγούδι και πάτα **Enter** για αναζήτηση, μετά **+ Πρόσθεσε** – ή
   επικόλλησε συνδέσμους (ένας σε κάθε γραμμή) και πάτα **Πάρε τα MP3**.
2. Οι λίστες μπαίνουν σε δικό τους φάκελο, αριθμημένες (`01 - …`, `02 - …`) για να παίζουν με τη σειρά.
3. Τα τραγούδια αποθηκεύονται στο **Μουσική\Τραγουδάκια** (αλλάζει από τις Ρυθμίσεις).
4. Βάλε ένα USB στικάκι και πάτα **Αντιγραφή όλων στο USB**.

Στη λίστα «Τα τραγούδια σου» μπορείς να **ακούσεις** ένα τραγούδι ή να το **σβήσεις** (πάει στον Κάδο Ανακύκλωσης).

**Λίστες που μεγαλώνουν:** κάθε λίστα που κατεβάζεις μένει στο «Οι λίστες σου στο YouTube».
Πρόσθεσε τραγούδια στη λίστα στο YouTube και πάτα **Νέα τραγούδια;** – κατεβαίνουν μόνο τα καινούργια.

**Ήχος:** η προεπιλογή «Δυνατός & ίδιος σε όλα» κάνει όλα τα τραγούδια δυνατά και στην ίδια ένταση,
χωρίς παραμόρφωση. Υπάρχει και «Πολύ δυνατός για τον δρόμο», «Πιο απαλός» και «Όπως είναι στο YouTube».

Στις **⚙ Ρυθμίσεις**: κόψιμο σιωπής, κόψιμο ομιλιών μέσα σε video clips
([SponsorBlock](https://sponsor.ajay.app)), τακτοποίηση τίτλων, χωρισμός μεγάλων συλλογών
σε τραγούδια (τα παραμύθια μένουν ολόκληρα), εξώφυλλο, Greeklish για παλιά ραδιόφωνα,
ποιότητα, γλώσσα (ΕΛ / EN) και φάκελος.

**Συμβουλές για το ραδιόφωνο:** το στικάκι σε **FAT32**. Αν δείχνει `????` αντί για ελληνικά,
άνοιξε το **Greeklish**. Αν κάποια τραγούδια δεν παίζουν, κλείσε το **Εξώφυλλο**.

---

## English
A small Windows app: type a song or paste YouTube links (videos or whole playlists) and it makes
MP3s that car radios can play, with proper Greek names, then copies them to a USB stick.
Download **`Tragoudakia.exe`** from [Releases](../../releases/latest) and double-click it; nothing
to install. Switch the language with **ΕΛ / EN** at the top. When a new version is out, the app
shows an **Update now** button and updates itself.

## For developers
Run from source (Windows, Python 3.12+): double-click **`Start Tragoudakia.bat`**, or
```
py -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python app.py            (add --browser to use the web browser instead of a window)
```
Build the .exe locally: `pip install -r requirements-build.txt`, then `pyinstaller Tragoudakia.spec`.

**Publish a new version:** raise `APP_VERSION` in `version.py`, commit, then
`git tag v1.1.0 && git push origin main v1.1.0`. GitHub builds `Tragoudakia.exe`
([.github/workflows/release.yml](.github/workflows/release.yml)) and publishes the release;
the apps already installed offer it as an update. The YouTube downloader (yt-dlp) inside the
.exe also updates itself between versions.
