# Jellyfin Torrent Manager

A small web app that downloads torrents and then moves or copies them to preset folders, such
as your Jellyfin libraries.

- Drop `.torrent` files or paste a magnet link. The download starts right away.
- Choose what happens afterwards: nothing, move, or copy to a destination. You can still change
  it while the torrent is downloading.
- Progress is shown live, and so is the log.
- It continues where it was after a restart, a crash or a power cut.

## Start

You need [uv](https://docs.astral.sh/uv/) on Linux.

1. Edit `config.toml`: set `download_dir` and your destinations. The folders must exist.
2. Start the app from this folder:

   ```sh
   uv run jellyfin-torrent-manager
   ```

3. Open `http://<address of this computer>:8090`.

Use `--config <file>` for a config in another place. Ctrl-C closes the app and saves the
progress.

## Good to know

- **Seeding:** after "Do nothing" and "Copy" the torrent is shared until you press
  "Stop seeding". "Move" ends the sharing, because the files leave the download folder.
- **Nothing is overwritten.** If the name already exists in the destination, the job fails and
  says so. Choose another destination or clean up, then press "Retry".
- **Retry** continues with the step that failed. A failed copy is not downloaded again.
- **Copies in progress** are in a hidden folder called `.partial-…` in the destination. Jellyfin
  ignores it. The files get their real name once they are complete.
- **Permissions:** the user that runs the app needs write access to all the folders, and
  Jellyfin needs to be able to read the result.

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
| `data/app.log` | The log, with up to three older files |

## Tests

```sh
uv run pytest -n auto
```

They start the real app with a tracker and a seeder on this computer, and do not use the
internet.
