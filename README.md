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
1. Paste links, one per line (or type a song name, e.g. `Τα Κάλαντα`), then press **Get MP3s**.
2. Playlists go into their own folder, numbered `01 - …`, `02 - …` so the car plays them in order.
3. Songs are saved in the `MP3s` folder (you can change it with **Change folder…**).
4. Plug in a USB stick and press **Copy all songs to USB**.

## Options
- **Cut silence at start & end** (on by default) – removes the quiet seconds before
  the music starts and after it ends.
- **Even out volume** – quiet and loud songs play at a similar level.
- **Tidy up song titles** – removes "(Official Video)", #hashtags and similar.
- **Greeklish names** – only for old radios that can't show Greek letters.

## Install on another PC
1. Install [Python](https://www.python.org/downloads/) (tick "Add python.exe to PATH").
2. Download this project (green **Code** button → **Download ZIP**) and unzip it.
3. Double-click **`Start Tragoudakia.bat`**. The first start takes a minute or two.

## Car radio tips
- Format the USB stick as **FAT32**.
- If the radio shows `????` instead of Greek letters, tick **Greeklish names**.
- If some songs won't play, untick **Cover picture**.
