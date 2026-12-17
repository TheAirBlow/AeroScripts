# AeroScripts
Collection of useful miscellaneous scripts I personally use on a day-to-day basis.

## Installation
You need Python 3.11 or newer and git.

```bash
git clone https://github.com/TheAirBlow/Scripts.git
cd Scripts
./aerocli install --add-to-path
```

Restart your shell afterwards. `--add-to-path` appends the directory with the script links to your `rc` file. Skip the flag if you prefer to do it yourself:

```bash
export PATH="$HOME/.local/bin/aeroscripts:$PATH"
```

Everything lives in two places:

- the repo itself, with a `.venv` that is created on first use
- `~/.local/bin/aeroscripts/` for the script links, `~/.config/aeroscripts/` for one settings file per script and `~/.cache/aeroscripts/` for caches

Run `./aerocli doctor` if something does not work. `./aerocli unlink --remove-path` undoes the install, and your configs stay.

## Scripts
Scripts in a subfolder are linked as `<folder>-<name>`, so `scripts/discord/stats.py` becomes `discord-stats`. Every script has `--help`.

| Command | What it does |
| --- | --- |
| `adbsync` | synchronizes a local directory with a remote one through ADB |
| `bulkdl` | downloads every URL of a list file in parallel, with resume, retries, backoff and per-host headers |
| `deduplicate` | deletes duplicate files by sha256 and near-duplicate images by perceptual hash |
| `extsort` | moves files recursively into folders named after their extension |
| `fixnames` | fixes mojibake filenames and uppercase extensions |
| `git-clean` | cleans ignored files from every git repository below a directory |
| `hashify` | recursively renames files to their MD5 hash |
| `llmify` | combines a folder of files into one LLM-friendly prompt |
| `movloop` | generates a looping gif from a video |
| `scompress` | recursively compresses images, gifs and videos |
| `swearscan` | scans GitHub repos of users and orgs for swear words |
| `ytlyrics` | finds lyrics for a YouTube video and translates them, with a GUI when run without a URL |
| `ytmsync` | downloads a YouTube Music playlist and writes metadata and covers |
| `discord-stats` | turns DiscordChatExporter CSV files into message, reaction and sentiment statistics (`stats.json`) |
| `discord-charts` | renders leaderboards, activity charts and top reacted messages from the `discord-stats` output |
| `discord-dmrank` | signs in with your Discord token and counts the messages in every DM (`dm_ranking.json`) |
| `discord-dmboard` | renders the `discord-dmrank` output as leaderboard images |

### Discord workflows
Chat statistics: export channels with DiscordChatExporter as CSV, then run `discord-stats <folder>` and `discord-charts`. Pass `--no-sentiment` to skip the model, and `--emoji-font` to `discord-charts` if emoji render as boxes.

DM ranking: run `discord-dmrank` and then `discord-dmboard`. `discord-dmrank` needs your Discord user token (`--token`, `$DISCORD_TOKEN`, or `aerocli config discord-dmrank set token ...`) and lists your DMs itself. Discord's terms forbid automating user accounts, so use it at your own risk.

## Configuration
Each script reads its own file, `~/.config/aeroscripts/<command>.toml`. The file is flat and only holds the values you changed. A setting is picked from, in order:
1. the command-line flag
2. the environment variable `AERO_<COMMAND>_<KEY>`, for example `AERO_SCOMPRESS_JOBS=4`
3. the config file
4. the built-in default

`--help` shows the effective default for each flag. Manage the files with `aerocli`:

```bash
aerocli config scompress                      # show the file
aerocli config scompress set video_codec libx265
aerocli config scompress get video_codec
aerocli config scompress unset video_codec
aerocli config scompress edit                 # opens $EDITOR
aerocli config scompress path
```

Config files are created with mode 600 because some of them hold tokens, such as `token` for `discord-dmrank`, `token` for `swearscan` and `po_token` for `ytmsync`. `ytlyrics` has a Settings button in its window that edits its file.

`bulkdl` takes its per-host headers from the config file. Add them as a table keyed by a host substring:

```bash
aerocli config bulkdl set proxy socks5h://127.0.0.1:1080
aerocli config bulkdl set platform_headers '{ "example.com" = { "Referer" = "https://example.com/" } }'
```

It remembers finished downloads in `~/.cache/aeroscripts/`, keyed by a hash of the destination path. An entry disappears once the file is gone or its size changes. `aerocli cache` lists the caches and `aerocli cache clear [name]` removes them. `--trust-cache` (or the `trust_cache` setting) skips cached files even when they are missing or changed.

## How it works
Every Python script starts with:

```python
#!/usr/bin/env aerolaunch
# requires: Pillow numpy
```

[aerolaunch](aerolaunch) runs the script in the repo's `.venv`. It installs the packages from the root [requirements.txt](requirements.txt) once, then whatever the `# requires:` line lists the first time the script runs. Nothing else is installed up front, so heavy dependencies like torch only come in when you run `discord-stats`. `./aerocli deps` installs them ahead of time.

## License
[Mozilla Public License Version 2.0](LICENSE)
