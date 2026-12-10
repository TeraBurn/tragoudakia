# 🚗🎵 Τραγουδάκια (Tragoudakia)

**YouTube songs → MP3s for the car.**

A small app that runs only on your PC. Paste YouTube links (videos or whole
playlists) or type a song name, and it saves MP3s that car radios can play.
Greek titles are fully supported.

## Start it
Double-click **`Start Tragoudakia.bat`**. A black window opens (leave it open)
and your browser opens at http://127.0.0.1:8765. Close the black window to stop.

Each start also updates the downloader, which keeps it working when YouTube changes.

## Use it
1. **Search** for a song and press **+ Add** on the right result – or paste links
   (videos or playlists), one per line, and press **Get MP3s**.
2. Playlists go into their own folder, numbered `01 - …`, `02 - …` so the car plays them in order.
3. Songs are saved in the `MP3s` folder (you can change it with **Change folder…**).
4. Plug in a USB stick and press **Copy all songs to USB**.

**Keep a playlist up to date:** every playlist you download is listed under
*Your YouTube playlists*. Add songs to the playlist on YouTube, then press
**Check for new songs** – only the new ones are downloaded, even if the old ones
are already on the USB stick.

## Options
**Sound**
- **Volume: Even out** (default) – every song plays at the same loudness, with no
  distortion. **Softer** levels everything a bit lower to protect little ears.
- **Cut silence at start & end** – removes the quiet seconds before and after the music.
- **Cut talking & intros** – removes talking, skits and intros inside music videos,
  using the community database [SponsorBlock](https://sponsor.ajay.app).
- **Car mode** – lifts the quiet parts so they're heard over road noise.

**Names & pictures**
- **Tidy up song titles** – removes "(Official Video)", #hashtags and similar.
  Songs from YouTube Music get their real title, artist and album.
- **Cover picture** – a square picture the radio can show.
- **Greeklish names** – only for old radios that can't show Greek letters.

**Playlists & long videos**
- **Split long song collections** – videos of 10+ minutes with chapters
  (e.g. "1 hour of kids songs") become separate songs in their own folder.
  Cartoons and stories stay in one piece.
- **Skip songs downloaded before** – nothing is downloaded twice.
- **At once** (next to *Downloads*) – how many songs download at the same time.

YouTube's own sound is about 130–160 kbps, so 192 kbps already keeps all of it.

## Install on another PC
1. Install [Python](https://www.python.org/downloads/) (tick "Add python.exe to PATH").
2. Download this project (green **Code** button → **Download ZIP**) and unzip it.
3. Double-click **`Start Tragoudakia.bat`**. The first start takes a minute or two.

## Car radio tips
- Format the USB stick as **FAT32**.
- If the radio shows `????` instead of Greek letters, tick **Greeklish names**.
- If some songs won't play, untick **Cover picture**.
