# Jellyfin Torrent Manager

A small web app that downloads torrents and then moves or copies them to preset folders, such
as your Jellyfin libraries.

- Drop `.torrent` files or paste a magnet link. The download starts right away.
- Choose what happens afterwards: nothing, move, or copy to a destination. You can still change
  it while the torrent is downloading.
- Progress is shown live, and so is the log.
- Translates the subtitles of finished downloads with a language model of your choice.
- It continues where it was after a restart, a crash or a power cut.

## Install and update

On Linux, run this in the folder of the app, as the user that should own the downloads:

```sh
./install.sh
```

It asks what to do:

- **Fresh install** asks for the settings and suggests a value for most of them. It downloads
  [uv](https://docs.astral.sh/uv/) if you do not have it, and sets up a service if you want one.
  The app gets its own folder, by default `~/.local/share/jellyfin-torrent-manager`, with its
  `config.toml` and `data`.
- **Update** replaces the installed app with the version in this folder and restarts the
  service. Your settings and torrents stay. If the new version does not start, the old one is
  put back.

The commands for the service are [below](#run-it-in-the-background).

## Start without installing

You need [uv](https://docs.astral.sh/uv/) on Linux.

1. Edit `config.toml`: set `download_dir` and your destinations. The folders must exist.
2. Start the app from this folder:

   ```sh
   uv run jellyfin-torrent-manager
   ```

3. Open `http://<address of this computer>:8090`.

Use `--config <file>` for a config in another place. Ctrl-C closes the app and saves the
progress.

## Run it in the background

A systemd service starts the app with the computer and restarts it after a crash. It runs as
your own user. `install.sh` can set it up for you. To do it by hand, start the app once in a
terminal first, to see that the config is right, and close it again: it cannot run twice.

1. Create the service. Run this in the folder of the app, because it fills in the path:

   ```sh
   mkdir -p ~/.config/systemd/user
   cat > ~/.config/systemd/user/jellyfin-torrent-manager.service <<EOF
   [Unit]
   Description=Jellyfin Torrent Manager

   [Service]
   WorkingDirectory=$PWD
   ExecStart="$PWD/.venv/bin/jellyfin-torrent-manager"
   Restart=on-failure
   RestartSec=10

   [Install]
   WantedBy=default.target
   EOF
   ```

2. Start it, now and at every boot:

   ```sh
   systemctl --user daemon-reload
   systemctl --user enable --now jellyfin-torrent-manager
   sudo loginctl enable-linger $USER
   ```

   Without the last line it only runs while you are logged in.

| What | Command |
|---|---|
| Is it running? | `systemctl --user status jellyfin-torrent-manager` |
| Restart, for example after changing the config | `systemctl --user restart jellyfin-torrent-manager` |
| Stop | `systemctl --user stop jellyfin-torrent-manager` |
| Watch the log | `journalctl --user -u jellyfin-torrent-manager -f` |
| Remove it from the boot | `systemctl --user disable --now jellyfin-torrent-manager` |

If a disk with the download folder is not mounted yet, the service tries again every 10 seconds.

## Good to know

- **Seeding:** after "Do nothing" and "Copy" the torrent is shared until you press
  "Stop seeding". "Move" ends the sharing, because the files leave the download folder.
- **Nothing is overwritten.** If the name already exists in the destination, the job fails and
  says so. Choose another destination or clean up, then press "Retry".
- **Retry** continues with the step that failed. A failed copy is not downloaded again.
- **Copies in progress** are in a hidden folder called `.partial-…` in the destination. Jellyfin
  ignores it. The files get their real name once they are complete.
- **Series:** a destination with `type = "series"` in the config gets each episode in
  `Show/Season 01/`, together with its subtitles. The show and season come from the file names.
  You can correct them in the page until the files are moved.
  - An existing folder of the show or season is used, also if it is spelled a bit differently.
  - Episodes you already have are skipped, so a whole season only adds what is missing. Nothing in
    your library is replaced or deleted.
  - "Move" deletes what is left of the download: the skipped episodes, samples and files such as
    `.nfo`. The log lists them. "Copy" leaves the download as it is.
  - Other videos, such as a "making of", go to `Show/extras/`.
  - If the show or season is unclear, or you already have everything, the job fails and says so.
    The download is kept.
- **Permissions:** the user that runs the app needs write access to all the folders, and
  Jellyfin needs to be able to read the result.

## Translating subtitles

The **Subtitles** tab translates subtitles of completed downloads, for one film or a whole season.
It needs `ffmpeg` on this computer, which `install.sh` offers to install, and a language model.

1. Under "Language model", fill in the address of any server with an OpenAI-compatible address:
   Ollama (`http://<computer>:11434`), vLLM (`http://<computer>:8000`), llama.cpp, LM Studio or a
   paid service. The models it offers are found by themselves. Press "Test", and then "Save".
2. Choose a download, the language to translate from and to, and press "Translate".

- The result is a new file next to the video, such as `Film.ro.srt`. The video is not changed and
  existing subtitles are never overwritten: a second try becomes `Film.AI.ro.srt`.
- Translations are done one at a time, and continue after a restart.
- Subtitles inside the video and files next to it both work. Those that consist of pictures, as on
  Blu-rays and DVDs, cannot be translated.
- Reasoning is off by default, because it makes a film take many times longer. Some models cannot
  switch it off.
- The text of the subtitles is sent to the server you fill in. The key is never shown again, but
  everyone who can open the page can use the model.

## Behind an https proxy

Browsers only show notifications on https pages, and only while the page is open in a tab. Over
plain http everything else works.

The proxy needs to:

- forward WebSocket connections, for the live updates
- accept uploads of up to 10 MB, for big `.torrent` files (nginx allows 1 MB by default)
- pass on the `Host` header, or send `X-Forwarded-Host`. If it does neither, add the address of
  the page to the config: `allowed_origins = ["https://torrents.example.com"]`

**There is no login.** Everyone who can open the page can use it. If the proxy can be reached
from the internet, restrict the access there.

## Files

| Path | Contents |
|---|---|
| `config.toml` | Settings |
| `data/jobs.sqlite3` | The list of torrents and how far each one is |
| `data/translation.json` | The language model for subtitles, with its key |
| `data/app.log` | The log, with up to three older files |

## Tests

```sh
uv run pytest -n auto
```

They start the real app with a tracker and a seeder on this computer, and do not use the
internet.
