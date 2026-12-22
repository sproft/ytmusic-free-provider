# Provider Watcher

Keeps the `ytmusic_free` provider installed in Music Assistant across container restarts and updates.

## Setup

1. Install this add-on.
2. On the **Info** tab, turn **Protection mode** off. The watcher needs Docker access to copy the provider into the Music Assistant container and restart it.
3. Start the add-on. Its log shows `Found the Music Assistant container`, then `Copied OK` and `MA restarted`.
4. In Music Assistant, go to **Settings → Music sources → Add** and add **YouTube Music (Free)**.

## Updates

Each version of this add-on installs the provider release with the same number. Updating the add-on, by hand or with the **Auto update** switch on the Info tab, is all it takes to get a new release.

The **Keep the ytmusic_free provider up to date** option on the Configuration tab is separate and off by default. With it on, the watcher also checks GitHub for a newer provider release between add-on updates.

## Options

- **Music Assistant container** (`ma_container`): leave at `auto`, which finds the Music Assistant add-on's container by its name. Enter an exact container name only if the log says that no container was found.
- **Music Assistant Python version** (`python_version`): leave at `auto`, which looks it up inside the Music Assistant container every time the provider is installed. Enter a value such as `python3.13` only if the log says it could not be found.

## Moving from the locally installed watcher

A watcher installed earlier with `install_watcher_addon.sh` shows under **Local add-ons**. Only one watcher may run, so stop and uninstall the local one, then install this one. The two keep separate settings, so set any options again. While both run, each logs a warning on start.

## Help

Report problems on this project's [issue tracker](https://github.com/sproft/ytmusic-free-provider/issues). The Music Assistant project does not support this provider.
