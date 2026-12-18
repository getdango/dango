# Changelog

All notable changes to Dango will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.0.15] - 2026-12-19

### Upgrade

- **Run `dango upgrade`, then `dango stop` and `dango start`.** The first sync after upgrading does some one-time work, each step safe to retry:
  - dlt sources (local projects; a server already keeps this state in the project): the first dlt sync copies the project's saved sync positions from `~/.dlt/pipelines` into `<project>/.dlt/pipelines` (only positions that match the project's warehouse) and says so. The old folders are left as they were. You can delete `~/.dlt/pipelines/<name>` once every project on this computer that used it has synced with 1.0.15. Delete it sooner and a project that has not synced yet has no position to copy: its sources that could load rows twice are refused (`sync_state_missing`, see Changed) until a `--full-refresh`. Keep the folder if you may go back to 1.0.14 without `DLT_DATA_DIR` (see below).
  - csv / local_files sources: each file's path below the source folder is recorded (new column `_dango_file_path` in the raw table, `file_key` in the file records). Dango checks the result before keeping it; if it cannot prove it, it changes nothing and says how to recover. One "column_added" schema-drift notice is expected, once.
  - A project whose file records already disagree with its rows is refused on the first plain sync (`file_records_disagree`); `dango sync <source> --full-refresh` fixes it.
- **If your last 1.0.14 sync of a source failed during the load**, the first 1.0.15 sync now moves the saved position up to the rows that were waiting to load, says so ("Saved position moved up to the data waiting to load"), and does not load them twice. Nothing to do.
- **A source whose last 1.0.14 run was a `--full-refresh` of a bare dlt resource** (a `dlt_native` function that returns one `@dlt.resource`, not a `dlt.source`) can append one batch twice on the first plain sync after upgrading. The sync may then fail on a unique-key check. Fix: `dango sync <source> --full-refresh`.
- **If you use Facebook Ads with an insights breakdown**, run `dango sync <source> --full-refresh` once after upgrading (see Fixed).
- **Staging and sources YAML written by 1.0.14 is treated as yours.** 1.0.14 kept no record of the files it wrote, so in an upgraded project Dango no longer adds inferred `not_null` checks to `dbt/models/staging/stg_<source>.yml`, and a table that appears in a source later is not added to `sources_<source>.yml`: the sync prints "Action needed" with the lines to add. For a file you never edited, Dango can write it again and keep it up to date from then on: see "Dango no longer rewrites a staging schema file you edited" and "A table that first appears in a later sync no longer breaks dbt" under Changed. If you move a sources file away, a table it lists that is no longer in the warehouse is left out of the new one: delete that table's `stg_<source>__<table>.sql` too, or dbt stops.
- **Going back to 1.0.14 after upgrading:** set `DLT_DATA_DIR=<project>/.dlt` for every 1.0.14 command that can sync, including `dango start` (scheduled and web syncs run in it). For example, in the project folder: `export DLT_DATA_DIR="$PWD/.dlt"` (PowerShell: `$env:DLT_DATA_DIR = "$PWD\.dlt"`), then `dango start` or `dango sync`. Unset it after you upgrade again. Without it, 1.0.14 reads the machine-wide `~/.dlt/pipelines` folder, continues from the position the project had when it was upgraded, and loads rows a second time; 1.0.15 cannot undo that. When you upgrade again, the first sync of each such source continues from the position the warehouse last loaded, keeps the project's older position under `.dlt/pipelines.replaced-<time>-<id>/` and says so. If neither position matches the warehouse, the sync is refused and names `dango sync <source> --full-refresh`.
- Servers: run `dango remote upgrade`. A server restore started from a client that has this version, against a server that does not, runs without the sync-lock check (the command warns).

### Changed

- **An `auth.yml` without a usable `enabled` value now keeps sign-in on.** Once sign-in has been set up (`.dango/auth.db` exists), a file that is empty, has no `enabled` line, or gives it a value such as a blank, a string, a list or a mapping asks for sign-in. A running server also keeps sign-in on if the file is removed; a file that is missing at startup is still written as `enabled: true`. To turn sign-in off, run `dango auth disable`; to record that it is on, run `dango auth enable`. If the file is missing, run `dango auth enable` first, then `dango auth disable`. If you do not know the password, run `dango auth reset-password <email>`. `enabled: false`, projects without `auth.db` and cloud servers behave as before.

- **Two sources can no longer share a name, and existing configs with a repeated name must be renamed.** Source names are not case-sensitive (`Sales` is stored as `sales`), and two entries with the same name wrote to the same tables, so each sync deleted the other entry's rows without any error. `sources.yml` with a repeated name (including names that differ only in case) now fails to load with a message naming the duplicated names and the file; run `dango source edit` and rename one entry. If your `sources.yml` already has such a pair, every command stops with that message until you rename one. `dango validate` reports the duplicate directly.

- **`dango source edit` now checks the file before saving it.** An edit that is valid YAML but not a valid `sources.yml` (for example `type: local_file`) used to be saved and reported as updated, and then every command failed. It now prints what is wrong in plain words, does not save, and leaves the original file as it was.

- **`/api/health` now reports Dango's own health instead of Metabase's.** The public endpoint answers 200 whenever the Dango web server is up, with a small body such as `{"status":"ok","components":{"dango":"ok","metabase":"starting","docker":"ok"}}`. Metabase (`ok`, `starting`, `unavailable`, `unknown`) and Docker (`ok`, `unavailable`, `not_applicable`, `unknown`) are coarse component states from short, cached checks, so a slow or restarting Metabase no longer makes the endpoint fail or hang. The body contains no versions, paths or error text. Cloud deploys wait for Dango on this endpoint and then for Metabase separately; restore, upgrade, migrate, resize and power-on still wait for Metabase to be ready before reporting healthy, and `dango remote backup verify-metabase` reads the Metabase component. Signed-in users can still reach Metabase's own health at `/metabase/api/health`.

- **Generated staging checks no longer fail a later run when the data changes.** A `not_null` check that Dango inferred from the first sync of a column with no blanks now only warns (`severity: warn`) instead of failing `dango run`. Checks on columns named `id`, `uuid` or `key`, and on columns the warehouse declares NOT NULL, still fail `dango run`; `dango sync` lists failed checks that did not stop the build and still succeeds; a failed check that made dbt skip models fails the sync (see below). `dango run` now says when a build succeeded with warned checks, and when every failure is a generated `not_null` on an ordinary column it tells you how to make those checks warnings.
- **Dango no longer rewrites a staging schema file you edited.** After a sync it adds inferred checks only to `dbt/models/staging/stg_<source>.yml` files that are still exactly what Dango last wrote (it keeps a SHA-256 of them in `.dango/state/staging_yaml_hashes.json`). A file you changed (a comment, a deleted check, any edit), and every file written by an earlier Dango version, is never touched, and a check you deleted stays deleted. Existing projects keep the checks already on disk: to make one a warning add `config: {severity: warn}` to it, or delete the file and run `dango sync` to regenerate it (this discards your edits to that file).

- **`dango sync` now fails when the dbt transform fails.** A sync whose dbt build skipped or failed models (for example a duplicate or blank key value made a key check fail, so the models below it were skipped) used to print the failure and still report success. It now exits with status 1, names the skipped or failed models and the failed tests, and the MCP `run_sync` tool and the cloud initial sync report the same failure. Failed checks that did not stop the build are still listed and do not fail the sync. If dbt exits with an error but writes no usable results, the build counts as failed. The sync webhook no longer sends a completed event for a sync whose transform failed.

- **`dango validate` no longer contacts the network for the dbt check.** It starts `dbt --help` instead of `dbt --version` (which asks PyPI for the latest versions) and shows the installed dbt-core version from local package metadata.

- **`dango web` and `dango serve` listen only on this computer when local authentication is turned off.** With `dango auth disable`, they now bind 127.0.0.1 unless you pass `--host`, and print one line saying so. To keep listening on the network, pass `--host 0.0.0.0`. `dango start`, cloud servers and projects with authentication on are unchanged.

- **An open live-updates connection now ends when its sign-in ends.** The dashboard's live-updates (WebSocket) connection used to stay open, and keep receiving sync progress and activity messages, after you logged out, an administrator deactivated the account or revoked its sessions, the password was changed, or the API key it used was revoked. Such a connection is now closed at once when the change is made in the web interface, and within 10 seconds when it is made another way (for example with `dango auth` commands) or the session expires. The page keeps retrying every few seconds, as it does when the server is unreachable, and reconnects after you sign in again. Connections made while authentication is turned off for a local request are unchanged.

- **A restore that brings back the warehouse now warns that the next sync can load duplicate rows. This is a known limitation made visible, not a fix.** Dango does not rebuild dlt's local pipeline state from the warehouse. Without that state an incremental source starts from the beginning, so an append-type table can get rows it already holds; sources that merge on a key or replace their tables are not duplicated. `dango backup restore`, `dango remote rollback` and `dango remote backup restore` (from Spaces, this needs the server to run this version) move the state aside and now say so. In a local project that is copied or moved without its `.dlt` folder, or whose dlt pipelines folder is deleted, a source that could load rows twice is no longer silently re-synced: its plain syncs are refused (`sync_state_missing`, see below). On a server (which sets `DLT_DATA_DIR`) that check does not run, and a deleted pipelines folder still makes the next sync start over. After the next sync of a restored project, check the affected tables for repeated keys. `--full-refresh` is not a general remedy: history the source can no longer return is lost.

- **Development only: CI now runs the unit tests on Windows.** The job is not a required check, and it fails while tests that do not yet pass on Windows remain. Several tests were made portable. Nothing in the installed package changes.

- **New refusals: Dango stops a plain sync instead of loading rows twice or skipping them.** Each refusal changes nothing, names the cause and the way out. The way out is almost always `dango sync <source> --full-refresh`, which reloads the source cleanly; it loses rows the source no longer returns (history the API has dropped). Do not delete the pipeline folder to get past a refusal: in a local project the next sync is then refused as well (`sync_state_missing`), and on a server, where that check does not run, the next sync starts over and can load rows twice.
  - `sync_state_missing` (local projects only): the warehouse holds a dlt source's data but the project has no saved sync position for it (a copied or moved project without `.dlt/`, a deleted or moved `.dlt/pipelines` folder, or two projects that shared the old machine-wide folder: both are refused). Not refused: a full refresh, a source whose selected resources all replace their table or merge on a key, and the first sync after a restore, which instead prints a yellow note that it starts over and how to check for duplicates. If the project was copied, copy its `.dlt` folder as well.
  - `sync_state_stale` (local projects only): after a downgrade to 1.0.14 and back (see Upgrade), neither the project's saved position nor the one 1.0.14 left in `~/.dlt/pipelines` is the one the warehouse last loaded, or that newer one cannot be used (made in another project folder, a link, or unreadable).
  - `aborted_partial_load`: a load failed for good on one table after other tables had been saved, or a source's sync failed after its load was written and the old position was put back (a `dlt_native` or `rest_api` source, or a built-in connector whose replace table's position carries over, such as zendesk after a ticket-field change), and a table that adds rows each sync was written. Plain syncs of that source (and of any source sharing its `pipeline_name`) are refused until `dango sync <source> --full-refresh`; the message also names the marker file you can delete to go on without one, and what that costs. Before, each retry stored the saved rows again.
  - Moved dataset: changing `dataset_name` of a source that loads incrementally refuses its plain syncs while the old dataset still holds a table a plain sync would not fully reload (run `dango sync <source> --full-refresh` first, or set the name back). Replace-only sources are not affected.
  - Shared datasets: a sync or full refresh that would replace, drop or empty a table that another source (or a removed source whose state is still in the project) loaded rows into is refused before anything is written. Appending or merging into a shared table is allowed with a note. A source whose `dataset_name` left a shared dataset must run `dango sync <source> --full-refresh` before its next plain sync.
  - Shared `pipeline_name`: `--full-refresh` of a dlt source is refused when another configured source uses the same `pipeline_name` (give each source its own); a plain sync prints the `dango validate` warning every time. A staged full refresh also no longer deletes the folder of another pipeline called `<pipeline>_fullrefresh_staging`. Syncs of two dlt sources that share a `pipeline_name` (the name is compared without regard to letter case) also no longer run at the same time, which stored rows twice: the second sync says so and waits up to 300 seconds for the first to finish; if it is still running then, the second is refused with `already_running` and nothing changed. Sources with no dlt pipeline (csv / local_files) take no pipeline lock.
  - Waiting data: a sync is refused before anything loads when rows left waiting by an interrupted or killed sync (or by 1.0.14) would empty a table that has rows, including a table the sync does not select. A replace table is no longer emptied behind an older waiting load, and an older failed run's waiting rows are no longer thrown away when listing them fails.
  - File sources (csv / local_files): a plain sync checks before writing that the raw table holds exactly the rows its file records say were loaded (`file_records_disagree`; it names file names, never paths). Rows deleted or added by hand, a dropped table with files still recorded, or an earlier stopped sync now give a refusal naming `dango sync <name> --full-refresh`; with no file left, `--allow-empty-replace` empties the table instead. A sync is never allowed to write into or replace a `raw_<name>.<name>` table the file loader did not make (one without `_dango_filename`, such as your own table; `table_not_made_by_loader`): the message names the table and the `ALTER TABLE ... RENAME TO ...` that keeps it.
- **An undo that is cut short is finished by the next sync.** If a sync is killed (or hits a locked file) while it undoes a refused run, the next sync of that source finishes the undo first and says so, instead of loading the same rows twice. If the undo cannot be finished, the sync stops with a message and loads nothing.
- **A restore that is not finished refuses server syncs, and `dango remote status` shows it.** `dango remote rollback`, `dango remote backup restore --from-local` and a restore from Spaces write `.dango/state/restore_incomplete.json` on the server before the first project file changes and remove it after the last step. While it exists, every sync on a server that runs 1.0.15 (CLI, scheduled, web, MCP) is refused with the way out (run the restore again, or `dango remote rollback --backup <safety>`), `dango remote status` prints a red "Restore not finished" line and the MCP `remote_status` tool returns `restore_unfinished`. If the marker cannot be written, the restore stops with nothing changed.
- **Ctrl+C now stops a running DuckDB statement.** Pressing Ctrl+C (or a stop signal) during a csv / local_files sync of a large file used to leave the sync waiting until DuckDB finished the statement. It now stops at once and keeps the previous data.
- **Each project keeps its own dlt sync state in `<project>/.dlt/pipelines`** instead of one machine-wide folder in your home directory. Before, two projects with a source of the same name shared that folder: a second project's first sync could skip history, and `dango source remove`, `dango db clean` or `--full-refresh` in one project could reset the other. See Upgrade for the one-time copy and for going back to 1.0.14. `dango db clean` clears only the project's own state.
- **`dango init` refuses to make a project in your home folder** (and in the top of a file system, or in or around dlt's own folder `~/.dlt` or `DLT_DATA_DIR`; `--force` does not override it). Nothing is changed and it says to run `dango init` in a folder of its own. A project made there by an earlier version used dlt's machine-wide `~/.dlt/pipelines` as its own, so `dango source remove`, `dango db clean` and `--full-refresh` could delete or rewrite the saved sync state of other dlt pipelines and 1.0.14 projects. They now delete, move and rewrite none of it, a local `dango backup restore` of such a project is refused with nothing restored, and every sync of such a project is refused (`project_in_shared_dlt_folder`) with the list of files to copy into a new folder. Run as root, root's own home folder is not counted. A server layout with `DLT_DATA_DIR=<project>/.dlt` is unaffected.
- **A `--full-refresh` that fails after its swap now says so truthfully.** A staged `--full-refresh` that fails after it replaced the tables no longer says the existing data was never touched. It says the tables were replaced and whether the new sync position was saved; if it was not, run the full refresh again before the next plain sync. The same advice is printed when Ctrl+C or a time limit stops it in that window. A position that cannot be saved is also written to the activity log. Until that full refresh is run again and finishes, plain syncs of the source (and of any source sharing its `pipeline_name`) are refused, because a plain sync would read the rows added since the previous sync again and tables that add rows each sync would store them twice. This also holds after a kill (including Windows' forced stop at a time limit) between the replacement and the saved position. Dango writes this stop just before the tables are replaced; if it cannot write it, nothing is replaced. If Ctrl+C or a stop signal arrives just as the replacement is committed, and Dango cannot tell whether it went through, the message says the tables "may already hold the refreshed rows" and gives the same advice.
- **Clearer messages.** After a load that failed part-way for good, the error no longer says to run the same command again; it says the written rows can be loaded a second time and how to reload cleanly. The first sync after a restore set its sync position aside says it starts over and how to check for duplicates. The full-refresh refusal for rows a removed resource left waiting names the way out. The `sync_state_missing` refusal names a restore as a possible cause. A refresh blocked by a view in the place of a table says so and never drops the view.
- **Sync time limits are enforced by whatever started the sync.** A scheduled sync uses its schedule's `timeout_minutes` (before, anything over 60 minutes was cut at 60) and a timed-out scheduled sync is recorded as `timeout`. A sync started from the web page or by the file watcher stops after 60 minutes and says so; the sync and every process it started are stopped and its records closed. The first sync after a cloud deploy now runs as a sync process under the same 60-minute limit. `dango remote sync` and the MCP `remote_sync` run under a 60-minute limit enforced on the server (exit 124) that covers the whole command: the load (of any source type, csv / local_files too), the dbt step and the steps after it, not only a dlt source's load. A remote sync that ran longer than an hour now ends at the limit; the limit cannot be raised, and the message advises a schedule with a larger `timeout_minutes` for a longer sync; a sync killed on the server (exit 137) is reported as outcome unknown with a hint. **`dango sync` run in a terminal no longer has a 60-minute limit on macOS and Linux** (as on Windows; Ctrl+C stops it), and MCP `run_sync` never had a working one. A scheduled sync now writes one execution record instead of two. The remote client now waits the limit plus the kill grace plus 120 seconds before it gives up.
- **Restore changes.** Local `dango backup restore` recognises the warehouse even when its name in the archive differs only in letter case (macOS, Windows), and refuses an archive holding two names this disk treats as one file (for example `a.csv` and `A.csv` from a Linux server backup): nothing is restored; rename or remove one of them in the archive. Server restores replace database files by rename (they need free space for the old and the new copy at once; a full disk now fails with the old file intact). A restore step that does not answer waits for the server's copy to end before it starts the site again; if the wait is cut short the site stays stopped: the server's restart guard starts it once the copy ends, if the guard is armed; otherwise run `dango remote repair` after the copy (repair refuses while a restore copy is still running). A local restore and a sync of the same project can no longer run at the same time. The safety backup a local restore makes no longer follows Windows folder junctions, and backups no longer include `.restore-tmp` leftovers. On Windows, restore replaces read-only files, and `dango upgrade` and the restore safety backup work.
- **`dango sync` and `dango run` work on a git clone of a project.** Dango's own `.gitignore` leaves `dbt/profiles.yml` out of version control, so a clone has none and dbt could not find the project's profile. They now recreate it, byte for byte as `dango init` writes it, from the `profile:` in `dbt/dbt_project.yml` (it says `Recreated dbt/profiles.yml`); the web upload, scheduler, MCP and file watcher do the same before they start dbt. A file or link already there is never replaced, and `dango validate` and `dango sync --dry-run` only report it. Dango refuses, with the reason and without writing, when `dbt/dbt_project.yml` is missing, is not valid YAML or does not name a plain profile (letters, digits and `_`). A hand-edited name that YAML reads as a boolean or null when unquoted (`profile: yes`, `on`, `true`, `null`) is one of those: quote it in `dbt_project.yml` or write `dbt/profiles.yml` yourself. If the file cannot be written (for example a read-only `dbt/` folder), `dango sync` and `dango run` stop and say so; the web upload, scheduler, MCP and file watcher leave dbt to report the missing profile.
- **New dbt profiles no longer list DuckDB extensions.** `dango init`, `dango dev` (its own dev profile), `dango deploy` and `dango remote resize` write `profiles.yml` without `httpfs` and `parquet`, so a new project's first transform works offline. A local project's existing `dbt/profiles.yml` is not rewritten; to transform offline, delete its `extensions:` block. A model that reads remote files still works online. dbt is now found beside the Python interpreter, then in the installed `dbt-core` package's scripts, then on PATH.
- **`dango init` and config saves keep your files.** A failed first `dango init` removes only what init wrote and lists what it kept. It no longer overwrites a `README.md`, `CLAUDE.md`, `AGENTS.md`, `COMPATIBILITY.md`, `SCALABILITY.md` or `.gitignore` that appears while it runs, and `dango init --force` keeps your project configuration. Saving `project.yml` or `sources.yml` no longer drops settings Dango does not recognise without a trace: a copy of the file is saved to `.dango/backups/comments/` first and the settings are named. `dango init --force` no longer makes every start warn about `.dango/backups`.
- **The dbt docs pages require the `dbt.view` permission.** `/dbt-docs`, `/manifest.json` and `/catalog.json` now check it (see Security).
- **`dango db clean` is more careful.** It drops a table only when Dango's loaders created it, keeps a table that does not look like the loader's own, keeps load history and leaves the raw dataset syncable, and copies every table it drops into a DuckDB file in `.dango/db-clean-copies/<time>/` first (with the SQL to load one back). Delete that folder when you no longer need it. `dango db status` no longer says `dango db clean` removes dbt staging tables, and the web Full Refresh asks for confirmation.
- **`dango deploy destroy` on your own server (BYOS) removes more.** It also removes the scheduled-backup timer, Dango's sudoers rules, the compose helper, and the restricted runner users and their network rules (a `dango-run` or `dango-nb` account Dango did not create is kept), checks for mounts before deleting server files, and reports an unfinished Docker teardown. Server setup and `dango remote upgrade` stop with an error when a `dango-run` or `dango-nb` account exists that Dango did not create; rename or remove that account and run the command again. The runner users no longer get subordinate user and group id ranges; `dango remote upgrade` removes existing ones.
- **`install.ps1` global mode**: when another `dango` comes first on PATH it names both, uses the new one in that window, offers to add the new Scripts folder to your saved PATH, and no longer says "works from anywhere". New projects' `COMPATIBILITY.md` no longer says native Windows is unsupported.

### Fixed

- **`dango remote backup` on a server without Spaces no longer blames a missing `cloud.yml`.** The server never has one; the warning now says no Spaces bucket is set on the server and to run `dango remote backup enable`. The `Off-site: NO` line is unchanged.
- **`dango remote backup restore` now prints the right hint for server variables:** `dango remote env set KEY=VALUE` (it printed `KEY VALUE`, which the command rejects).
- **A custom dlt source that loads no tables no longer gets the Google Analytics hint** ("Check your property ID, date range, or API permissions"). That hint is shown only for the Google Analytics source.
- **Row counts in sync messages say what they are:** the number is the row count, after the sync, of the tables that sync loaded into. It is not the rows the run added, and it is not the total the source holds: a table the sync wrote nothing to (for example an append table with no new rows) is not counted, so a plain sync can show a lower number than the warehouse holds. The messages now read "N rows in the tables this sync loaded" (CLI, activity log, schedule log, Slack, the source history column header and the MCP tool descriptions). The stored history value is unchanged.
- **`dango remote status` no longer shows "Last sync: N/A" after every sync.** It read a file nothing writes, so the line was always empty; it is removed, and the MCP `remote_status` result no longer has the always-empty `last_sync_per_source` key.
- **A remote sync stopped at the server's 60-minute limit no longer prints the server's raw result JSON** (CLI and MCP). The message and exit code (124) are unchanged.
- **Facebook Ads breakdowns keep every row.** With an insights breakdown (age and gender, country, platform and device, region, DMA, hourly), rows for the same ad and day used to overwrite each other. A breakdown value Facebook leaves out or returns as null is stored as `no_<column>`. If you use a breakdown, run `dango sync <source> --full-refresh` once after upgrading; until then recent days can show both the old combined row and the new breakdown rows.
- **A sync could store append rows twice after a failed save of its position.** This happened when `state.json` could not be saved right after dlt committed the extracted data (a Windows file lock, Ctrl+C or a kill at that moment). The saved position is now brought up to the waiting data before extracting; if that cannot be written, the sync stops without loading anything.
- **A `dlt_native` source whose function returns a single resource** no longer loads the rows of a `--full-refresh` a second time on the next plain sync. See Upgrade for a project whose last 1.0.14 run was such a refresh.
- **File sources (csv / local_files).** A sync no longer reports success when it could not remove the rows of a file that is gone: it is `partial`, names the file, keeps its rows and record, and tries again next sync. Dates and times in CSV files are no longer changed when loaded: a column holding an invalid time (such as `25:00:00` or `23:59:60`), `24:00:00`, or a value with a time zone or trailing text is now loaded as text, exactly as written; columns whose values are read unchanged keep their type. A later file with such a value is refused by name if the table already has a date or time column. A copied or moved project no longer reloads every file, a folder renamed only in letter case no longer refuses the sync, and changing the source folder keeps the rows of every file still in it (rows are now found by the file's path, not its name). A header-only file beside loaded files no longer makes every sync report an error.
- **The upload page deletes exactly the right rows.** Deleting a file removes only the rows that file loaded, never those of another file with the same name; its file list shows a copied or moved project's files as loaded. Deleting a link (symlink) removes the link, not the real file or its rows; a path through a linked folder or Windows junction is refused with a message naming the folder.
- **A local `dango backup restore` recognises the warehouse under its Windows short (8.3) name** and refuses an archive that holds two names for it.
- **Removing `.dango/auth.db` while the web server runs no longer leaves an empty auth database behind.**
- **Windows.** `.env` edits (Secrets page, `dango oauth setup`, the source wizard, source removal) keep LF line endings instead of turning the whole file into CRLF; `dango sync --full-refresh` with stdin redirected from NUL says it needs `--yes` instead of aborting at a prompt; the config loader can replace a read-only file; process checks no longer take an ended process for a live one (which could keep a dbt lock or a deploy lock held); and dbt is found outside a virtual environment when pip's scripts folder is not on PATH.
- **First-run fixes.** A new project's first transform no longer fails offline (see Changed; in an existing project, delete the `extensions:` block from `dbt/profiles.yml`). Ctrl+C at the setup wizard's questions cancels the wizard, and no longer saves the source; Ctrl+C after the source is saved says so. The credential-failure screen no longer says the source was saved when it was not. One "ports are still in use" error no longer advises `lsof ... | xargs kill -9` on every platform. The old-backup warning no longer lists `init-force-*` or `ssh-keys`.
- **A model change that fails no longer puts its old SQL back over a change another call saved meanwhile.**
- **A file `--full-refresh` no longer drops an older `<source>_pre_refresh_backup` table**, which can hold the only copy of some rows.
- **File discovery.** The upload page lists a source's files the way a sync does (`file_pattern`, `**`, hidden folders, links). The file watcher reads `watch_patterns` with the same rules, so `**` and patterns with a folder part now work.

- **A sync whose staging models could not be made now says so in its history.** When a source's data loaded but Dango could not generate its staging models, the sync history still showed a plain success. The entry still counts as a success, because the data did load, but it now also records why the models were not made (`staging_error`, with secrets masked). The web source history shows this in a yellow row, and `run_sync` lists the source under `staging_errors`. The exit code does not change.

- **A full refresh of a dlt source keeps the indexes you made on its tables.** A staged `--full-refresh` replaced each table and silently dropped every index on it. The indexes are now made again on the new table, in the same transaction. If the new rows break an index (for example a `UNIQUE` index), or no longer have a column it uses, the refresh stops and changes nothing. The message names the index and gives the `DROP INDEX` statement that removes it.

- **A stopped file load no longer leaves `_temp_` tables in the warehouse.** A csv / local_files sync now reads each file into a temporary table that only exists for that connection, so a hard kill cannot leave a `_temp_<source>_<number>` table behind (one would show up in Metabase). After a successful sync, Dango removes the ones an older version left, but only when every row in it is already in that source's table (compared column by column, each repeated row counted; the two load-time columns are not compared; both must be real tables, not views, with no collation such as `COLLATE NOCASE`). The sync output names each table it removes. A table must also look exactly like one of the old loader's copies: the loader's name and columns, one file, one load time just after the number in its name, and that file loaded for that source. So a table is removed only when nothing in it would be lost. Any other table stays, including your own copy of a source's table, even with a `_temp_` name. If a copy looks like Dango's but has rows that are not in the source's table, it is kept, with a note giving the statement that deletes it.

- **A plain sync after a stopped full refresh from an older version no longer says "No files found".** If a full refresh by Dango 1.0.14 or earlier was killed after it moved the table aside, the next plain sync said there were no files to load, even though the rows were still in `raw_<name>.<name>_pre_refresh_backup`. It now says that the files are recorded but the table is missing, names the kept copy, and tells you to run `dango sync <name> --full-refresh`, which keeps that copy.

- **`dango db status` no longer lists a table left by a full refresh as healthy.** A `<name>_pre_refresh_backup` table, or a `<name>_build_<id>_pre_refresh_backup` table left by a stopped refresh, now has a warning mark and a note. The note says what the table is, whether the source's own table still exists, and how to clear it.

- **A staging sources file restored from a backup is no longer treated as your edit.** Backups do not include `.dango/state`, so after you restored an older backup, the next sync said `sources_<source>.yml` had been edited and would not add new tables to it. Dango now remembers the hashes of earlier versions it wrote (up to 50 per file) and accepts any of them. A file you really edited is still left alone, and the message now also mentions a restored older backup as a possible cause.

- **A failed, stopped or killed sync no longer empties a replace table or a merge table.** Syncs of dlt sources (built-in connectors, `dlt_native` and `rest_api`) now load a replace table into the `<dataset>_staging` schema first, then copy it into the live table in one transaction. Each merge also runs in one transaction. Before, a replace table was emptied when the load started. It stayed empty if the sync then failed, was stopped with Ctrl+C or was killed, or hit the same error on every try (a full disk, a row the table refuses). A merge table could lose the rows being updated the same way. Now each replace or merge table keeps all its old rows or gets all its new rows. This also holds for a load that 1.0.14 started and did not finish: the first sync after the upgrade finishes it without emptying any table. Other changes: while a sync runs, a replace table takes about twice its size on disk, and the warehouse file does not shrink back afterwards. A sync that fails leaves a copy of the new rows in `<dataset>_staging` until the next successful sync. After a kill, some tables of a source can be new and others old until the next sync finishes. A source with only replace tables is now refused, with nothing written, when its `<dataset>_staging` schema holds data dlt did not put there (for example the kept data of a removed source called `<name>_staging`): copy what you need out of that schema, drop it, then sync again. A `replace_strategy` set in dlt's own config is no longer used for these syncs.

- **The staging cleanup at the end of a sync no longer runs during another sync's load.** It now holds the warehouse write lock and the sync lock of each source it cleans up. A source that another sync has started in the meantime keeps its staging schema, and nothing is cleaned up while another write holds the warehouse lock (the sync does not wait for it). The next successful sync cleans up what was left.

- **Cleaning up staging schemas no longer drops them with `CASCADE`.** After a sync, and around a `--full-refresh`, Dango removed dlt's temporary schemas together with everything in them, including a table you had put there, and any table elsewhere that used a sequence from them. It now drops dlt's own tables one by one and then the schema, and keeps what dlt did not make. If a sync's staging schema holds anything else, or something elsewhere depends on it, the whole schema is left in place. A `--full-refresh` whose leftover staging schema holds a table dlt did not make is refused with nothing changed. If dlt's record of a staging schema cannot be read, everything in it is kept.

- **A `--full-refresh` that does not reload every resource no longer discards rows still waiting to load.** When an earlier sync failed after extracting, those rows wait for the next sync, and the resource's incremental position has already moved past them. A full refresh that did not include that resource (for example after narrowing `resources:`) discarded the rows. It is now refused with nothing changed: run `dango sync <source>` first so they load, or include the resource in the refresh. Rows another source on the same `pipeline_name` left waiting also refuse the refresh, whatever their resource names; the message says to sync that source.

- **A `--full-refresh` of only the replace resources of a source no longer forgets where the other resources had got to.** It dropped the whole pipeline state, so the next sync loaded the rows of an append or merge resource you had left out a second time. The saved position of a resource of the source that the refresh does not run is now kept. If the source itself no longer defines the resource (for example because its settings only list what to load), its position is still dropped.

- **`dango validate` warns when two sources use the same dlt `pipeline_name`.** They share saved positions and rows waiting to load. Plain syncs are not blocked, but they run one at a time (a `--full-refresh` of such a source is refused; see Changed).

- **A `dango backup restore` run while a sync is running no longer lets later syncs silently skip rows.** A sync fetches data long before it takes the database lock the restore looked at, so a restore could finish underneath it; the failing sync then put its newer position back next to the older warehouse. A restore now takes every source's sync lock first and holds them all until it ends. If a sync is running it stops, names the source and the process, and changes nothing; a sync started during a restore is refused. A sync that has finished loading and is only doing its follow-up work (staging cleanup, model generation) holds no source lock, so it is not covered by this check.
- **A server restore (`dango remote backup restore`, `dango remote rollback`) now refuses while a sync is running on the server.** Only the local restore looked for running syncs, so a sync started over SSH could go on under a server restore and later syncs then skipped rows. The restore now takes every source's sync lock before it stops or changes anything and holds them until the project files are written; if a sync is running it names the source and the process on the server, and changes nothing. A sync started meanwhile is refused. The locks are let go if the restore fails or the connection drops. A server whose Dango is older than this release has no sync locks: the restore runs as before and warns that running syncs could not be checked. A restore of a Spaces backup uses the server's own code, so it checks only once the server is upgraded. As with the local restore, a sync that has finished loading and is only doing its follow-up work is not covered. Running Dango as root on a server also no longer leaves the sync lock folder or files owned by root.
- **Dango now warns when a stopped sync may have loaded some rows twice.** If a sync is stopped hard (for example the computer loses power or the process is killed) just after it writes new rows, but before it notes that the write finished, the next sync writes those rows again. This applies to append tables and merge tables (every dlt merge strategy: delete-insert, upsert, insert-only and scd2), and to the child tables dlt makes from lists inside their rows. For a merge table (other than upsert), the copies may or may not reach the table, depending on the strategy, so after the next successful sync Dango runs the read-only query described below. If it finds no row stored twice, that table is removed from the warning. Dango cannot tell such copies from rows the source really sent twice, so it does not delete anything. Instead, the next sync saves a warning that names the tables and gives a read-only query that lists the rows stored more than once; if the query returns no rows, nothing was stored twice. The warning shows in the sync output (also when the sync times out or fails), the sync history, `dango status`, the source details in the web UI and the MCP `list_sources` tool. After checking, clear it with `dango source clear-duplicate-warning <source>`; a successful `dango sync <source> --full-refresh` also clears the tables it reloads (a table it does not reload, for example of a resource left out with `resources:`, stays in the warning). Replace tables are not checked. Append tables and upsert tables stay in the warning until you clear it (for an upsert table, the query checks the whole table, because a later sync of the same keys gives both copies new load ids). This also applies to a table you switch to upsert while it is in the warning. If the warning cannot be saved, the sync stops before loading and nothing is written twice; it runs again once the warning can be saved, or after `dango sync <source> --full-refresh`. Backups do not include the warning, so a project restored from a backup does not show it.
- **A `dango backup restore` that is stopped partway no longer lets the next sync silently skip rows.** If the process was killed, or an exception or Ctrl+C landed at the moment dlt's state was being moved aside, the older warehouse could be left beside the newer sync state, and the rows loaded in between were never loaded again. The state is now moved aside before the warehouse is replaced, and put back if the warehouse is not replaced. Until the warehouse and the state are known to agree, a marker (`.dango/state/restore_incomplete.json`) makes every sync of the project fail with the restore command to run again; a killed restore leaves it behind, and so does a state directory that cannot be moved. The duplicate-rows warning above still applies to a restore that completes. Server restores (`dango remote ...`) do not use this marker.
- **A stopped command or a full disk no longer empties your files.** Dango used to rewrite some files in place, so a run stopped at the wrong moment (Ctrl+C, a crash, a closed laptop) or a full disk could leave the file empty. This affected your `schema.yml` docs and tests (updated after `dango run`), generated staging models and `sources_<source>.yml`, sync history, dbt model status, `sources.yml`, `.dlt/config.toml`, `.env` (OAuth setup) and a few other settings files. Dango now writes each of these to a temporary file next to it and swaps it in when complete, so the old file stays whole if anything goes wrong. A generated file that an earlier version left empty is now generated again instead of being treated as your own edit. A sync history file that cannot be read is kept next to the new one as `<source>.json.unreadable-<time>`, and history starts again instead of stopping for good. On a full disk, `dango run` says in plain words that the file was not changed. The file watcher also notices files saved this way.
- **A replace sync no longer empties a table when another process is writing to the warehouse.** A sync that started during a dbt run or another source's load could not count the rows it already had, so the empty-sync protection was skipped: a source that returned 0 rows emptied its table and the sync reported success. The sync now counts again once it has the write lock, just before it loads. If that count still fails, the sync stops with nothing loaded and a message saying to run it again (`--allow-empty-replace` works as before). The same check now also covers the retry a sync makes without a resource that failed: before, that retry could empty a replace table that returned no rows.

- **Syncs started from the web page or by a schedule no longer fail on Windows with a legacy code page.** On a locale such as cp1252, the background processes Dango starts could not write emoji or accented text to their log files, so a sync stopped with a `'charmap' codec can't encode character` error and was recorded as failed. Those processes (sync, web server, file watcher, notebooks, dbt and pip) now write UTF-8, which is what the log files were already read as. Run `dango stop` and `dango start` after upgrading. macOS and Linux with a UTF-8 locale see no change.

- **A remote command that writes a lot of error or log output no longer stalls.** Over SSH, Dango read all of a server command's normal output before any of its error output. Once a few megabytes of error output (which includes log lines) were waiting, the command stopped on the server until Dango timed out; for `dango remote sync --wait` that could hold the sync lock, with Metabase stopped, for up to an hour. Both are now read together. This applies to every server command run this way, and only the computer running Dango needs this version.

- **Generating the deploy SSH key no longer crashes on Windows with Python 3.11 and 3.12.** Key generation stopped with `module 'os' has no attribute 'fchmod'` and left an empty key file; running it again now works. On Windows the key is protected only by the permissions it inherits from its folder. Before a non-empty key is replaced, on any platform, a copy is now kept under `backups/ssh-keys/` beside it (for a project, `.dango/backups/ssh-keys/`); Dango does not delete these copies.

- **`dango deploy` and `dango remote push` now stop at the start on Windows itself.** They send files with rsync, which Windows does not provide, so deploy used to create a server and only then fail. They now say so before anything is created and point to WSL or a macOS or Linux computer. Nothing changes on macOS, Linux or WSL.

- **A server no longer stays stopped when your computer drops out of a restore, rollback, push or backup.** These commands stop the web app and Metabase on the server and start them again at the end. If your computer went to sleep, the terminal was closed or the network dropped part-way, the server finished its step but nothing started the services again, so the web app, dashboards and scheduled syncs stayed down until someone ran another command or the nightly backup. Now the server starts them by itself: about 10 minutes after the last progress, once no Dango step is still running there (it waits up to 2 hours for a long step). If that safety timer cannot be set up, the command says so and names `dango remote repair`. If your computer was only asleep and wakes up after the server started the site again, the command stops before its next step and says so, instead of copying files under the running site; a backup finished during that pause is not kept. Run `dango remote status`, then run the command again.
- **A push that died on this computer no longer blocks the next push for 30 minutes.** The deploy lock now records which process on which computer holds it. If that process has ended, the next `dango remote push` from the same computer takes over the lock without `--force`, says so, and finishes the build the earlier push left undone. A push that is still running, from this or another terminal, or a lock from another computer or an older Dango, is refused as before. The lock is also not taken over while a Dango step that the earlier push started (for example its dbt run) is still running on the server. The refusal no longer suggests `dango remote rollback` (nothing was changed); it says another push may be running and points to `dango remote status`.
- **`dango remote status` now says when the site is stopped.** It shows `dango-web` as `inactive` or `failed` (a stopped service used to show as `not-found`), says the web app, dashboards and scheduled syncs are down, and gives the command that starts them: `dango remote repair`. If a push, restore or backup may still be running, it says so first, because restarting in the middle would interrupt it.
- **The server's backup status file can no longer be left half-written.** The scheduled backup now writes its status file (last success, failure count) and its first-run marker to a temporary file and renames it into place. Before, a full disk or a stop during the write could leave the status file empty, which lost the last-success time and failure count.

- **A file source's folder is written to `sources.yml` with `/` on Windows.** Windows wrote relative folders with backslashes, which a Linux server or macOS reads as part of a name, so the folder was not found there. Existing backslashed values are now read as folders on macOS and Linux (unless something with exactly that name exists), and the next save of `sources.yml` on any computer writes them with `/`. Absolute paths are left as written. If you uploaded files through a server's web page while its `sources.yml` had backslashes, they are in a folder whose name contains the backslashes: after you push a `sources.yml` with `/`, move them into the nested folder before the next sync.

- **Change detection in `dango remote push` no longer reports unchanged models in subfolders as new and removed when the push is started from Windows.** The comparison used backslashes there, so a push listed them as both and rebuilt them, and a macro in a subfolder caused a full `dbt run`. The files copied to the server and removed from it were not affected. Push itself still needs rsync, so it does not run on Windows itself yet (see above).

- **Scripts in subfolders have the same name on Windows as everywhere else.** Windows listed them as `marketing\report.py`, so a `marketing/report.py` entry in `.dango/scripts.yml` (timeout, `env:`, `warehouse:`) was ignored, and a schedule created there saved a path a Linux server could not find. Names now use `/`, and entries already written with backslashes are still read on Windows. A `schedules.yml` already holding backslashes is rewritten with `/` the next time schedules are saved on Windows; push again afterwards.

- **Error messages for a file that fails to load now describe the problem without quoting the file.** For a `csv` or `local_files` source, a file that cannot be read or inserted is reported by file name, line number, column name where known, and the kind of problem (for example wrong number of columns, a value that does not convert to the column's type, or a file that is not UTF-8), in the terminal, sync logs, sync history, the activity log, the web UI, MCP results and scheduled-sync notifications. DuckDB's own message, which includes text from the file, is no longer passed on; open the file at the reported line to see the value. Messages already stored by earlier syncs and sync logs already written are not rewritten.

- **Connecting a data source no longer breaks the OAuth list, health checks and syncs.** A connection with a stored expiry (web sign-in for Google or Facebook, or `dango oauth facebook_ads`) raised an error when it was read back: the Secrets page list came back short or empty and a sync of that source stopped. Expiry times are now stored and compared in UTC, and connections saved by 1.0.14 or earlier work without signing in again. A Google connection has no expiry date (the value saved before was the lifetime of a short-lived access token), so none is shown for it. Expiry dates are shown as UTC dates.

- **Disconnecting a data source on the Secrets page no longer reports success when the credentials were not removed.** It now shows an error and records no "source disconnected" audit event.

- **A Google web sign-in that returns no refresh token is no longer saved or reported as connected.** Any connection already stored is left as it was, and the Secrets page asks you to connect again. Other web sign-in errors now show a sentence instead of a code.

- **Errors about an unreadable `.dlt/secrets.toml` or `config.toml` no longer include the parser's message,** which can quote lines of the file. They give the line and column for a file that is not valid TOML, and the Secrets page's connection routes log only the type of an error.

- **A Facebook web sign-in that returns no access token is no longer saved or reported as connected.** Any connection already stored is left as it was.


- **The web sign-in for a data source no longer says it connected when the credentials were not saved.** If `.dlt/secrets.toml` could not be read or written, the Secrets page reported success although nothing had been stored. It now says the credentials could not be saved and what to check, and no "source connected" audit event is recorded.

- **`dango remote sync --wait` no longer reports success for a failed sync.** The server prints the sync's own progress before its result, so the command could not read the result: it printed the output and exited 0 even when the sync had failed, and the MCP `remote_sync` tool answered `unknown` for syncs that had finished. Both now read the result from among that output, and the command exits 1 for a failed sync. When no result is received (lost connection, stopped process, cut-off output) the command exits 1 and says the outcome is unknown: check the sync history on the server before running it again. Only the computer running the command needs this version.

- **A `local_files` or `csv` source can now declare how its dates are written, and a sync warns about dates that could be read two ways.** DuckDB guesses day-first or month-first one file at a time and reads `05/06/26` as the year 2005, so dates like `03/04/2026` could load wrong with no message. Set `date_format` (for example `'%d/%m/%Y'`) and, for date-and-time columns, `timestamp_format` (for example `'%d/%m/%Y %H:%M:%S'`) on the source in `.dango/sources.yml`, in `dango source add` (it asks when the sampled files have such dates; the default keeps today's behaviour) or with the MCP `create_source` / `update_source` tools. With a format set, a file with a value that does not match it (a four-digit `%Y` rejects `05/06/26`) fails, and the other files still load; the reason names the column, setting and row, never a value. With no setting nothing changes except that the sync prints and records which file and column is ambiguous; `dango status`, `dango validate` and `validate_source` show the latest until the next sync that loads CSV files without a warning, or a format covers it. Rows already loaded stay as they are: run `dango sync <source> --full-refresh`. Limits: once a format is set, every date column of a source must use that layout (`YYYY-MM-DD` columns excepted), so columns with different layouts fail their files; `%f` (fractional seconds) cannot be declared; dates with dots are recognised only as `D.M.YYYY` unless the format itself has a dot; a column with any non-date text stays text; with no setting only the first 20,000 rows of each new file are checked.

- **A replaced file with an older or equal modification time is now loaded.** `local_files` and `csv` sources reloaded a file only when its time was newer than at the last load, so corrected data copied in with its original time was ignored. A file is now also reloaded when its size differs, or its time is more than 2 seconds older (a difference of an exact multiple of 15 minutes up to 26 hours, with the same size, is taken as a time-zone change). On the first sync after upgrading, only files that differ in this way from what was recorded are loaded again; if such a file no longer matches the table's columns or types, or is empty, the sync now says so instead of keeping the old rows silently. A replacement with the same size and the same time is still not seen; use `--full-refresh`.

- **`dango db clean` no longer drops a table you made under a name a removed source once used.** A recorded name was enough, so if you had put your own table in the place of a removed source's table, `db clean` dropped yours. A table is now dropped only if its columns are also the ones its loader creates: for dlt, `_dlt_id` with `_dlt_load_id` (nested tables: `_dlt_parent_id` and `_dlt_list_idx`) and no column dlt did not record for that name; for a file source, the `_dango_*` columns. Otherwise it is listed as "Kept" with the statement to remove it yourself, and the rest of its dlt schema is kept with it until you do. A copy of loaded data that still has all of these columns cannot be told apart and is still dropped (for a file source, even with columns of its own added). Some real leftovers are now kept too: tables loaded from Arrow or pandas data (dlt adds no columns to them), and a table with a column that only a `--full-refresh` brought and no later sync recorded.

- **A schedule's `script_path` is now checked as a real path inside `scripts/`.** It is resolved, including `..` and symlinks, and must lie within the project's `scripts/` directory, matching the check the Scripts page already uses. A schedule whose script resolves anywhere else is not activated or run; move the script into `scripts/`.

- **The Windows installer's global option now finds the folder `dango.exe` is installed in.** It looked for `Scripts` directly under Python's user folder, but pip installs it one level deeper (for example `Python312\Scripts`). When that folder was not already on PATH, the installer offered to add the wrong folder, printed a `dango.exe` path that did not exist, and with a new project did not initialise it. If you ran it before, add to your user PATH the folder printed by `python -c "import sysconfig; print(sysconfig.get_path('scripts', 'nt_user'))"` (use the Python you installed with), or run the installer again. The folder is also read correctly when its path has non-ASCII characters, such as an accented or Cyrillic user name, which could be garbled before. The option's description also no longer says it checks for package conflicts: the Windows installer has no such check.

- **The safety backup that `dango backup restore` takes can now be restored when the project has hard-linked files.** A file with two or more names among the backed-up files (for example when one folder under `custom_sources/` is a local Git clone of another) was stored in full once and then as a link, and restore refused the whole safety backup. Each name is now stored as an ordinary file with the full contents. A restore writes them as separate files, so they are no longer linked to each other. On Windows, a read-only hard-linked file that is still in the project stops a restore as described in the next entry. A safety backup taken by an earlier version is unchanged: restore still refuses it, and its files can be extracted by hand into an empty folder with `tar -xzf`.

- **Fewer duplicate rows after a sync that fails once its data is loaded (built-in connectors).** If something failed after dlt had committed the load (for example a timeout while Metabase restarted, or the row count could not be read), the previous incremental position was put back, so the next sync appended those rows a second time. For built-in connectors the new position is now kept when everything the run loaded is committed and no `replace` table may be built from the previous one (a first zendesk or pipedrive sync, for example, still restores it). `dlt_native` and `rest_api` sources behave as before. The sync still reports the failure. Rows already duplicated are not removed.

- **`dango init --force` keeps your project's configuration.** On a folder that is already a Dango project it keeps `.dango/project.yml` (project name, project id, ports and other settings), `.dango/sources.yml` and `.dango/monitors.yml`, and does not ask the setup questions again. Before it replaces the dbt project files, `docker-compose.yml`, the Metabase build files or the pre-commit config, it saves copies in `.dango/backups/init-force-<time>/` and prints where. It still turns login on; if that changes `project.yml`, the earlier version is among the copies. If `project.yml` or `sources.yml` cannot be read, or a copy cannot be saved, it stops without changing the project's files. If it fails or is cancelled after that, it puts the saved files back, first keeping any file that differs in `live-at-failure/` inside that copy folder, and deletes nothing inside the project's folders. The "already exists" message of plain `dango init` now says what `--force` does.

- **`dango init` stops instead of replacing files you already have.** In a folder that is not yet a Dango project, if a file init would overwrite with different content already exists (for example `dbt/dbt_project.yml`, `dbt/profiles.yml`, `docker-compose.yml` or `.pre-commit-config.yaml`), it lists those files, changes nothing and exits with status 1. Move or rename them, or use a new, empty folder; `--force` does not override this. On disks that ignore letter case, a failed init now also puts back a file such as `.GITIGNORE` that it had added to.

- **A `dango start` that fails now stops only what that run started.** It could stop this project's web server, file watcher and containers, for example when `dango start` was run again while a sync or notebook had the warehouse open, or after `platform.port` was changed. A busy warehouse now gives a plain message and stops nothing, a running web server is reported before any container is touched, and after any other unexpected error only the services started by that run are stopped. The advice for freeing a busy port now shows commands that the computer has (`netstat` and `taskkill` on Windows) instead of always `lsof`.

- **A local `dango backup restore` on Windows no longer stops at a read-only file.** Windows refuses to replace a read-only file, and Git marks its object files that way, so a restore of a project with a Git repository inside a backed-up folder (for example `custom_sources/`) stopped partway, and so did restoring the safety backup. Restore now makes such a file writable and replaces it; the new file is not read-only. A read-only file that also has another name (a hard link) is left unchanged and the restore stops with a message naming it. A file that cannot be replaced for another reason, such as one open in another program, still fails the restore, now with a message that names the file.

- **A scheduled sync that times out or ends in an error no longer keeps running in the background.** The job used to record the outcome and leave its sync process loading, so the next run could load the same rows a second time. Dango now stops that process, and the processes it started, before it records the outcome: on macOS and Linux the sync is first asked to stop (it finishes the load jobs already running and releases the warehouse) and is killed only if it has not ended after 60 seconds; on Windows it is ended at once. If a sync is killed in the very short moment between saving a step and recording that it did, an append-type table can still get some rows twice. If it is killed while loading a replace-type table, that table can be empty until the next sync fills it again.

- **Two syncs of the same source no longer run at the same time.** A second start (a double click on Sync, a schedule, `dango sync`, the file watcher or an agent) while a source was still syncing loaded the same rows again for incremental append-type tables. It now fails at once for that source, loads and changes nothing, and says that a sync of the source is already running, with that process's ID and start time; other sources in the same run still sync. Run it again when the first sync has finished. The guard is released when the syncing process ends, however it ends. Syncs run by an earlier Dango version that are still going are not seen.

- **The advice after a failed sync no longer sends you to `--full-refresh` without saying what it costs, and `dango source remove` now says what really stays.** For a schema or data-type error the first step was a full refresh, and the general error message listed it too. A full refresh replaces the source's tables with what the source returns now, so rows it no longer serves are lost. The general message no longer suggests it; the schema message offers it only as a last resort, with that warning. The `--full-refresh` confirmation, the MCP `run_sync` description and warnings, and the source wizard hints now say that rows the source can no longer return are lost. `dango source remove` named the kept data `raw.<name>` and `staging.<name>`, suggested a `dango db query` command that does not exist, and said `dango db clean` would remove it. It now lists the tables that are in the warehouse, says which of them `dango db clean` can remove and which it does not (dbt staging tables and custom datasets stay; if you drop the source's own tables by hand and add it again, make the first sync a `--full-refresh`), and, for a dataset another source also loads into, that a full refresh of that source can now remove those rows. The MCP `remove_source` tool returns the same lines in `warnings`.

- **A `--full-refresh` of a `local_files` or `csv` source now loads the files into a new table first and swaps it in at the end, so a stop or crash at any point leaves the old data in place.** Before, the refresh renamed your table to `<source>_pre_refresh_backup` before it loaded anything. A hard kill or crash then left a half-loaded table, with the old rows only in the backup, and the next full refresh was refused until you ran SQL by hand. Now the table and its file records change in one step, only after the new table passes the same checks as before. Until then, Metabase and other programs keep seeing the old table. A new table left by a killed run is hidden from models, monitors and the catalog, and the next full refresh of that source removes it. A `<source>_pre_refresh_backup` table left by an older version (or a table of your own with such a name) no longer blocks a full refresh and is never dropped or changed; the refresh prints one line saying it is still there and the statement that deletes it. A schema stored in other letter case (for example `Raw_Sales`) no longer makes a full refresh keep the old rows only in a backup, and plain syncs into such a schema now work.

- **A `--full-refresh` (without `--allow-empty-replace`) of a `local_files` or `csv` source in which a file fails to load no longer loses the rows that file had.** When some files loaded and another did not, the refresh reported a partial sync and deleted the backup of the previous table. Now, if the new table has no rows from a file the previous table had rows from, the previous table and file records are kept as they were and the sync fails, naming the files; fix them and run the full refresh again. A failed file that had no rows in the table still gives a partial result. Also, when the row count could not be read before a full refresh (for example while another program was writing to the warehouse), the table was dropped without a backup; it is now counted again first.

- **A `--full-refresh` of a `local_files` or `csv` source now keeps the indexes you added to the table.** The refresh went on as a plain sync when an index or a foreign key stopped it, and could report success without reloading your files. Now your indexes are created again on the new table. If the new rows break a `UNIQUE` index, nothing changes and the message names the index. A foreign key from another table to this one still stops the refresh with nothing changed, and the message gives the statements that keep that table's rows.

- **A `--full-refresh` of a `local_files` or `csv` source with `--allow-empty-replace` (or the saved `empty_sync_policy: allow`) no longer loses rows it cannot load again.** With that setting no backup was made, so an unreadable or mismatched file, a missing folder or an interrupt left the table without those rows. The previous table is now kept as in any full refresh and replaced only by a load that worked, or by an empty result when the files were read and have no rows (that now reports success). If no file matches, a full refresh keeps the rows; run `dango sync <source> --allow-empty-replace` without `--full-refresh` to remove them. Also, when a full refresh fails to load its files it now reports that failure instead of "returned 0 rows" with advice to use `--allow-empty-replace`, and for files that have only a header the advised command includes `--full-refresh`. And with or without that setting, a full refresh that could not clear the old file records no longer loads only the new files, drops the rows of the others and reports success.

- **A `--full-refresh` of a `local_files` or `csv` source no longer drops the rows of a file that now has none.** A file left with only a header (or blank lines, or a Parquet file with no rows), next to files that have rows, was reported as a success, and the rows the table held from it were gone. The previous table is now kept and the sync fails, naming the file. If those rows are meant to go, run it again with `--allow-empty-replace` (the saved `empty_sync_policy: allow` does the same). Files you deleted or renamed do not stop the refresh.

- **`dango backup restore` now works on Windows.** The check that keeps restored files inside the project compared paths as `/`-separated text, so on Windows no file was written and the restore ended as "Restore incomplete". It now compares paths the way the operating system does. A restore also no longer writes an archive entry whose name contains `..`, or, on Windows, one the system cannot use as a file name (a device name such as `NUL` or `aux.sql`, characters such as `:` or `\`, or a trailing dot or space); such entries are listed and the restore ends as incomplete.

- **Schedule errors, sync history labels and the row count chart now match what was recorded.** `GET /api/schedules` returned an empty `error` for each source of a failed run; it now returns that source's error text, with secrets masked as elsewhere in sync history. The sync history popup and the source details table showed partial and interrupted syncs as failed; they are now labelled Partial and Interrupted. The "Row Counts Over Time" card on the Data Pipeline Health dashboard added up table sizes across syncs and days, so it grew with every sync; it is now "Rows in Synced Tables by Day" and shows, for each day, each source's largest successful sync, summed across sources (0 when nothing was loaded). Dashboards you already provisioned keep the old card: delete the old dashboard in Metabase and run `dango dashboard provision` again (running it without deleting adds a second dashboard).

- **`dango remote reset-metabase` no longer deletes saved Metabase files when the old Metabase volume is still there.** It could report success after a removal that failed, or one that left the volume in place because another container was using it, and then delete `metabase.yml` and the saved admin credential. It now checks that the volume is gone first. If it is still there, or the check cannot be made, the command exits with an error, keeps both files, tries to start `dango-web` again and asks you to re-run it.

- **`dango start` with the web port busy no longer stops a running server on a system without `lsof` or `ps` (Windows).** It used to fail with `Unexpected error` and then roll back, stopping this project's web server and its containers. It now stops nothing: it says that this project's server is already running (run `dango stop`, then `dango start`), or that the port is in use and to close that program or change `platform.port`.

- **`dango start` and `dango stop` no longer stop another project's file watcher.** The cleanup of leftover watchers matched any project whose path began with this project's path (for example `shop` also matched `shop-dev`). It now matches only the exact project directory, with symlinks resolved.

- **A `dango start` interrupted while the web server is starting no longer leaves a server without a PID file.** The PID is now recorded as soon as the server process is created, so `dango stop` can find it.

- **A `dango backup restore` that fails or is interrupted after replacing the warehouse now still resets the local dlt state.** The state used to be moved aside only after every file had been written, so a restore that stopped partway left state newer than the restored data, and a later sync could miss rows without any error. The state is now moved aside and the duplicate-rows warning printed in that case too, and the restore still ends with its original error. If a pipeline's state cannot be moved, the restore names it and fails. A restore process that is killed outright (for example by closing the terminal or losing power) cannot do this: run the restore again before the next sync.

- **A sync after `--full-refresh` no longer reports failed once its data has loaded.** A staged `--full-refresh` records no total row count in the sync history, and a later plain sync of an API or database source (not `csv`, `local_files` or `dlt_native` sources) that read that entry loaded its rows and then failed with `'>' not supported between instances of 'NoneType' and 'int'`. The failure also put the source's incremental position back, so each further sync could load the same rows again into append tables. A missing or empty count in the history is now skipped. If you saw this error on an append source, the first sync after upgrading can load those rows once more: run that sync, check the tables for repeated rows, and if there are any run `dango sync <source> --full-refresh` to reload it (rows are lost if the source only keeps recent data, or if you loaded older rows with `--since` or `--backfill` from before its configured start date, unless you pass the same option again, so check that first).

- **`dango deploy destroy` on your own server no longer deletes through something mounted on it.** Before removing `/srv/dango` or the `dango` user's home directory, it now checks the server's mount table. If something is mounted at or inside either one, or the check cannot be made, those files are not deleted, the mount points are named, and you are asked to unmount them and run destroy again. Destroy also no longer reports success when the server could not be reached, or when removing its files or the `dango` user failed: it exits with an error and keeps `.dango/cloud.yml` (if the server no longer exists, delete that file yourself). Destroying a DigitalOcean deployment is unchanged.

- **`dango deploy destroy` on your own server no longer reports success while Docker still holds the project.** On a server without the compose helper, a Docker teardown that failed (for example because Docker was stopped) was ignored, and destroy went on to remove the server files and `.dango/cloud.yml`. Now, if the teardown fails, or a container or volume of this project is still on the server afterwards (Compose reports success even when a volume is still in use), destroy exits with an error, keeps the server files and `.dango/cloud.yml`, names what is left and says how to finish; run it again after that. A server where there is nothing to tear down (no compose file, a stack that was never created, or no Docker and no volume data) is still destroyed. On a server that uses the compose helper, destroy also no longer stops on every run when an earlier, interrupted run had already removed some of the helper's files. Destroying a DigitalOcean deployment is unchanged.

- **A `csv` or `local_files` sync no longer drops a table named `data` in its schema.** Syncing a file source not itself named `data` dropped `raw_<name>.data` if it existed, as cleanup of an old naming scheme that no published release used, so a table you created there, or one another source loaded into a shared dataset, was removed without a warning. It is now left alone, and a view of that name no longer makes the sync fail. Like any other table in the source's schema, it is counted in the source's rows and gets a staging model. A table already dropped is not brought back by this change: restore it from a backup or load it again.

- **A table that first appears in a later sync no longer breaks dbt.** `dbt/models/staging/sources_<source>.yml` was written once, so a new table got a staging model that dbt could not resolve and every build failed. Dango now appends the new tables to that file while it is still exactly what Dango wrote (line endings converted by git do not count as an edit); existing entries are not changed or removed. If you edited the file, or an earlier Dango version wrote it, Dango leaves it alone, names the file and the tables to add under `tables:`, and does not write the staging models of those tables until they are listed. **Existing projects:** every sources file already on disk is treated this way, so add new tables to it yourself; a project that already fails with `depends on a source named ... which was not found` is fixed by adding the named table. If you never edited a sources file, you can instead move it out of the `dbt/` folder (keep the copy rather than deleting it) and run `dango generate`: Dango writes it again with the tables now in the warehouse and keeps it up to date from then on. Edits in the old copy are not carried over. A table it lists that is no longer in the warehouse is left out: if that table still has a staging model (`stg_<source>__<table>.sql`), delete that model too, or dbt stops. Dango also no longer declares a table a second time when it writes a sources file and another of your schema files already declares that table. The record of what Dango wrote is kept in `.dango/state/`, so a copy of the project on another machine or a server treats the file as yours.

- **`dango db clean` no longer offers to drop your own schemas whose names merely start with `raw`.** It matched schema names with a pattern in which `_` stands for any character, so a schema such as `rawhistory` or `raw2024` was listed as orphaned and removed with the others. Now only the schema `raw` and schemas starting with `raw_` are candidates (case-sensitive, as before), and `dango db status`, the health page warning and the MCP orphan list follow the same rule. If you removed a source that loaded into a custom dataset such as `rawdata`, its tables are no longer listed or dropped either: drop them yourself if you do not want them.

- **`dango db clean` now drops a table only when the warehouse shows that Dango created it.** It used to drop every table in `raw` or a `raw_*` schema that no configured source claimed, including tables and schemas you made yourself (with `--yes`, without asking). A table is now dropped only if dlt's record in its own schema (`_dlt_version`) names it, or if it is a file source's `raw_<name>.<name>` table and that source has file records. Everything else, views included, is listed as "Kept" with the statement to remove it yourself; `dango db status`, the health page warning and the MCP orphan list follow the same rule. Some leftovers of removed sources have no record and are now kept too: tables that only a `--full-refresh` ever loaded (until a later sync records them), a file source's `_pre_refresh_backup` table, and the table of a file source whose files were all deleted in the web interface. In a schema where dlt keeps its record (`_dlt_version`), nothing is dropped while anything there is kept, so that a source added again still syncs; the "Kept" lines name what is held and why.

- **`dango db clean` keeps a configured source's file load history, and a source using the `raw` dataset can sync again after it.** Dropping a table named like a file source (in `raw`, or any table in `raw_<name>`) could delete that source's file records, so its next sync loaded the same rows again; records are now deleted only when the source's own table `raw_<name>.<name>` is dropped and no configured source has that name. A removed source with `dataset_name: raw` could not sync again after `db clean` ("Table ... does not exist"): while dlt's record in a schema stays, which in `raw` is always, the tables there now stay too, with a "Kept" line, so `db clean` no longer drops anything from the `raw` schema when it has that record; the source's local sync position stays with its data. The drops of one `db clean` now happen in one transaction: an interrupted clean leaves the warehouse as it was, and if a table cannot be dropped, nothing listed in its schema is dropped.

- **A full refresh no longer replaces or empties an existing table in a dataset that sources share (merge or append tables, and file sources).** A `dlt_native` source can set `dataset_name` to the dataset of another source. When another configured source (enabled or not) loads into the dataset, a merge or append source's `--full-refresh`, and the full refresh of a `csv` or `local_files` source, is now refused if a table it would replace or empty already exists there: nothing is dropped or loaded, and other sources still sync. This also applies when the two sources use different table names, which could be refreshed before. Tables that do not exist yet are created, and a dataset only one source loads into is refreshed as before. The message says how to give the sources separate datasets and load each one's history there. `dango validate` warns about sources that share a dataset. Normal syncs, and the full refresh of a source that only has `replace` tables, are unchanged.

- The cleanup at the end of a sync no longer deletes a schema only because its name looks like a staging schema (for example `<source>_staging`). It now removes only dlt's temporary merge staging schemas and empty ones; a schema you created yourself, or the schema a removed source left behind, is no longer removed by this cleanup.

- **A merge sync no longer writes its temporary staging tables over other data.** A source that loads with `merge` (or a `replace` that inserts from staging) uses the schema `<dataset>_staging`, for example `raw_orders_staging` for the source `orders`, and empties same-named tables there. If that schema holds anything other than dlt's own merge staging, such as the data kept from a removed source called `orders_staging` or tables you made yourself, that source is now not synced: nothing is written to the warehouse, the other sources still sync, and the message says to copy what you need into another schema, drop the staging schema and sync again. `append` loads, ordinary `replace` loads and merge staging left by earlier syncs are unaffected.

- **A server restore moves the old `notebooks/` aside only by a plain rename.** It could previously fall back to copying and then deleting the directory when the project directory was a separate mount, which could leave it half-moved if that failed. The restore now stops with a message and leaves `notebooks/` as it is when it cannot be renamed, and also when something is mounted inside it.

- **Server cleanup no longer deletes a leftover restore or backup directory that has something mounted in it.** The cleanup at the start of each backup, and the cleanup after a restore or backup, now leave such a directory in place with a warning, and also leave it when the server's mount table cannot be read. The backup or restore itself carries on. A directory kept this way stays under `/srv/dango/.restore` or `/tmp`; after unmounting, a later backup run from the CLI (`dango remote backup`, or the backup before a deploy) removes it once it is more than six hours old.

- **A source named `<x>_staging` no longer has its schema dropped when source `<x>` syncs, and a colliding pair is refused with a clear message.** The cleanup at the end of a sync dropped every `*_staging` schema of a source that had just synced, which included the schema of another configured source whose name or `dataset_name` ends in `_staging` (for example `a_staging` next to `a`). It now leaves any schema a configured source (enabled or not) loads into, and drops nothing when `sources.yml` cannot be read. Because dlt writes the merge-staging copies of `<x>` into `raw_<x>_staging` and empties the same-named tables there after every merge sync, `dango sync` now refuses to sync `<x>` while a source loads into that schema, with a message naming both sources and the fix (rename one of them, or set another `dataset_name`); `dango validate` warns about the pair. Other sources of the same sync run as usual.

- **A staged `--full-refresh` no longer drops a schema that another source uses.** A full refresh of a source `<x>` with merge or append tables stages its reload in `raw_<x>_fullrefresh_staging` (and `raw_<x>_fullrefresh_staging_staging`) and drops those schemas. It now stops with a message, changing nothing, when another source (enabled or not) loads into one of them, when `sources.yml` cannot be read, or when one of them holds tables or views without dlt's `_dlt_version` table. What an interrupted refresh left behind is still cleared, `dango validate` warns about such a pair of sources, and a sync without `--full-refresh` is unaffected.

- **`dango sync --full-refresh` now works for dataset names that dlt rewrites, and the empty-sync guard covers them.** dlt writes `raw-dash` as `raw_dash` and `x_` as `xx`, but Dango looked for the name as configured: the staged full refresh failed at the swap, and the row counts behind the empty-sync guard read an empty schema, so a replace-mode table in such a dataset was not protected from a sync that returned no rows. Dango now uses the schema dlt wrote.

- **`dango db clean` no longer drops the tables of a source that loads into a custom dataset.** A `dlt_native` source with `dataset_name: raw_custom` (or a name dlt rewrites, such as `Raw-Custom`, `Raw_Custom` or a source name ending in `_`) was treated as having no tables, so `dango db clean` listed all of its tables as orphaned and dropped them, together with their sync state; the next sync then loaded only newer rows and left a gap. `dango db clean`, the orphan report of the MCP `get_warehouse_health` tool and the health warning now take each source's schema from the same place the sync does, tables nested under a configured endpoint (`customer__sources`) count as that source's tables, and a `rest_api` source with endpoint blocks no longer stops the check. A schema that two sources share, whose sync state names a configured source, or whose sync state cannot be read is not dropped: `dango db clean` prints one line saying so. A table in a configured source's own schema that its configuration does not list (for example left from a removed endpoint) is now also kept, with a line saying so, when that schema's sync state belongs to the source; before, it was dropped. `dango db clean` now quotes the schema and table names it drops, and `dango db status` no longer lists a schema that `dango db clean` keeps as orphaned. `dango source remove` also recognises data in a schema dlt renamed, so it keeps the sync state while that data remains.

- **A source removed and cleaned no longer keeps its old sync position.** `dango db clean` now also clears the local sync state of the sources whose tables it drops, and `dango source remove` clears it when no data is left in the warehouse for that source (while the data remains, the state is kept so a source added again continues where it stopped). The state is removed only when it was created in this project folder; one created by another project, or one that cannot be checked, is kept and a line says so. Before this, removing a source, running `dango db clean` and adding the same source again loaded only rows newer than the old position and reported success with no table or a partial one. Sources of different projects that share a name on one computer still share their local sync state; give such sources different names. If a re-added source loads no rows, run `dango sync <name> --full-refresh`.

- **Adding a Google Ads source no longer breaks every dbt run until its first sync.** Setup used to write `stg_<name>__geo_names.sql`, which reads `raw_<name>.geographic_stats`, a table that does not exist until a sync loads it, so every dbt run in the project (including syncs of other sources) failed with a compile error. Setup now writes only the `geo_targets` seed, and the model is generated once `geographic_stats` exists. A project that added Google Ads on 1.0.14 or earlier and has not synced it yet keeps the `stg_<name>__geo_names.sql` it already has, so dbt still fails after the upgrade with `depends on a source named '<name>.geographic_stats'`: delete `dbt/models/staging/stg_<name>__geo_names.sql` (Dango writes it again once that table exists). A project that has already synced Google Ads is not affected.

- **`dango validate` checks the credential variable your source really uses.** It used to look for the registry's default variable (for example `STRIPE_API_KEY`) instead of the one stored in `sources.yml`, so it warned about a variable you do not use and stayed silent when the one you do use was missing. It also warns about misspelled keys inside a source block (for example `file_patern`), which were silently ignored, and lists generated staging files whose source is no longer in `sources.yml`.

- **`dango db clean` and `dango validate` list leftover staging files after a source is renamed or removed.** The generated `dbt/models/staging/` files of a source that is no longer configured made `dango run` fail after the old raw tables were cleaned. Both commands now list those files with the exact command that deletes them; nothing is deleted automatically.

- **Changing the `.env` no longer corrupts or loses other lines.** The Secrets page, `dango source remove` and `dango remote env set/delete` used to rebuild the whole `.env` from the values they had read, so a value with a quote or backslash (a service-account JSON, a Windows path) was escaped again on every second save, a value on several lines was cut, and every comment was dropped. They now change only the variable concerned and leave every other line exactly as it was; the Secrets page, the backup checks and log redaction read the file the way Dango itself loads it. A `.env` that an earlier version already damaged is not repaired automatically: re-enter that value.

- **The Secrets page and `dango remote env set` refuse a variable name that cannot be one line of a `.env`.** A name containing a space, tab, line break, `=` or `#` used to be written as extra or broken variables; it is now rejected with a clear message and nothing is written, and `dango source remove` leaves such a name in the `.env` for you to remove by hand. Dango now also requires python-dotenv 1.2.3 or newer, which escapes backslashes when it saves a value.

- **A file sync where one file fails to load now reports a failure instead of success.** When some files of a `csv` or `local_files` source loaded and another could not be read (for example a Windows Excel "CSV (Comma delimited)" export that is not UTF-8), or an updated file failed to reload, the sync printed "Synced", exited 0 and was recorded as successful. It is now recorded as `partial`: the summary names the failed files with a short reason, `dango sync` exits 1, scheduled and web syncs and notifications report a failure, and dbt and the post-sync steps are held back for that source until the file is fixed or removed. The files that did load stay loaded, and the next sync retries only the bad one. The sync summary of a dlt source that loaded only some of its resources now names the failed resources instead of "Unknown error".

- **A sync that cannot get the lock now says so plainly.** When another sync or a dbt run held the warehouse for the whole wait, a dlt source's sync failed with a "Connection Error: Cannot reach API ... check your internet connection" message. It now says that another sync or dbt run is using the warehouse and to try again shortly.

- **A file sync now takes turns with dbt runs, and a file's rows and bookkeeping are saved together.** Syncing a `csv` or `local_files` source now holds the same lock as dbt runs and dlt loads for the whole time it writes, so a dbt run started while a file is being loaded waits for the load instead of colliding with it, and a file sync started during a dbt run waits instead of stopping Metabase. A file sync that has to wait says so in one line. If the lock stays busy past the wait, the sync fails with a plain message and changes nothing. A file's rows and its "already loaded" record are now committed in one step, so a Ctrl+C or failure between them no longer leaves rows that the next sync loads a second time.

- **Dango now respects your telemetry opt-outs for dlt.** `DO_NOT_TRACK` (set to `1`, `true` or `yes`), `DANGO_TELEMETRY=false` and an explicit `RUNTIME__DLTHUB_TELEMETRY=false` now turn dlt's anonymous telemetry off, including in CI, containers and scripts where `~/.dango/config.yml` has no `dlt_telemetry` key. Until now Dango replaced `RUNTIME__DLTHUB_TELEMETRY=false` with `true` before each sync when the config file had no `dlt_telemetry` key (telemetry stays on by default), and ignored `DO_NOT_TRACK`. An environment variable can only turn telemetry off: `dlt_telemetry: false` in `~/.dango/config.yml` still wins over `RUNTIME__DLTHUB_TELEMETRY=true`, and `dango telemetry status` shows dlt as off while an opt-out variable is set. dlt decides once per process, so a dlt pipeline created before the variable was set in the same process is not affected. No setting is written to disk.

- **The Windows installer no longer shows a pip error in the middle of a good install.** `install.ps1` asked `pip.exe` to upgrade itself, which Windows does not allow, so first-time installs printed `ERROR: To modify pip, please run the following command` and then carried on. It now upgrades pip through the environment's Python (`python -m pip`), and a failed pip upgrade is only a warning. When `DANGO_INSTALL_SPEC` points the installers at a wheel or version, they now say so (`Installing Dango from <spec>...`) instead of naming PyPI; without it the messages are unchanged.

- **A Ctrl+C, a stop signal or a failed `--full-refresh` of a file source no longer loses the previous data.** Pressing Ctrl+C while a `local_files` or `csv` source loads was counted as one failed file: the sync carried on, reported success and, under `--full-refresh`, deleted the backup of the old table. It now stops, reports the sync as interrupted (exit 130) and puts the previous table and file list back; a SIGTERM during the sync is handled the same way. A full refresh that fails with an error also restores the previous table and file list instead of leaving only `<source>_pre_refresh_backup`. A leftover `<source>_pre_refresh_backup` table (for example after the process was killed) is no longer turned into a dbt staging model, a monitor or a catalog entry, so it no longer makes dbt fail; it is never deleted automatically. If an earlier run already generated `dbt/models/staging/stg_<source>__<source>_pre_refresh_backup.sql` and a monitor for the backup table, delete that file, remove the monitor named `<source>_<source>_pre_refresh_backup_row_count` from `.dango/monitors.yml`, and drop the leftover table once the live table is correct.

- **A failed load no longer makes the next sync load some rows twice, and a sync timeout during extraction is no longer retried.** When a sync failed after it had extracted data (the warehouse file was locked or read-only, the disk was full, or a normalize step failed), Dango rolled back dlt's record of how far the source had been read but kept the extracted data for the next run. The next run then read the same rows again and also loaded the kept data, so sources that append rows and read incrementally (the Zendesk event tables, REST API endpoints set to append, custom `dlt_native` sources) held those rows twice. Dango now keeps that record together with the kept data, so the next run loads it and reads only newer rows. A failure before any data was extracted still restores the record as before. A sync that ran past its time limit while it was still extracting used to be retried with no time limit; it now stops and is reported as a timeout. A `dlt_native` source also no longer prints the values of its `function_kwargs` (such as an API key) in the terminal and the sync logs; it prints the argument names only. Rows that an earlier failure already left in the data twice are not removed automatically.

- **`--full-refresh` no longer makes the next sync load rows twice, and no longer loads the append tables of a source with replace tables a second time.** After a `--full-refresh` of a source that appends rows (or merges without a key) and reads incrementally, Dango rebuilt the tables but left the position it reads from where it was, so the next sync read every row since that old position again and loaded it a second time. The refresh now moves that position to the end of the data it loaded, so the next sync reads only newer rows; the new position is saved only after the rebuilt tables are in place, and if it cannot be saved the refresh says so and running it again fixes that. A source that mixes `replace` tables with `append` or `merge` tables (for example a lookup table next to an events table) was refreshed by loading the append and merge rows on top of the old ones. It is now rebuilt like other sources: every table is replaced together, and the old tables are kept if the reload fails. A table that already holds duplicate rows is rebuilt by `--full-refresh`, and a normal sync after it adds each row once. A table that returns no rows in a `--full-refresh --allow-empty-replace` of a mixed source is now emptied instead of keeping its old rows; it stays in the warehouse and the next sync that returns rows fills it again. The same applies to any append or merge table that returns no rows in such a refresh: it used to be removed, and the next sync then failed with a missing table. Sources that append without a cursor still load all their rows again on every sync.

- **The web "Full Refresh" action now asks before it starts.** One click in a source's sync menu used to start it. It now says that the source's loaded tables are replaced with what the source returns now and that rows it can no longer return are lost; cancelling starts nothing. `dango db status` also no longer says `dango db clean` will remove orphaned dbt staging tables (`staging.stg_*`): it does not, and the status output now says they stay unless you drop them with a DuckDB client. What `dango db clean` removes is unchanged.

- **Dango now keeps a copy of a file before a change drops your comments from it.** Some commands and pages rewrite a whole YAML or TOML file and do not keep its comments: for example adding or changing a source, schedule, monitor, PII override or model description, saving an OAuth credential to `.dlt/secrets.toml`, `dango seed add` (`dbt_project.yml`), and the schema update after a dbt run for marts and intermediate model YAML. The rewrite is the same as before, but a file with your own comments is first copied to `.dango/backups/comments/<time>/`, and Dango prints where (in the server log for changes made in the web interface). Files without comments, or with only the comments Dango's templates write, are not copied. The copies are ignored by git and readable only by their owner where file modes apply; Dango does not delete them. If a copy cannot be saved, the file is not changed and Dango says why. Settings Dango does not recognise are still dropped, and no copy is made for them alone. Comments already lost cannot be recovered this way.
- **The MCP debug tools now report the dbt lock as held or free on Windows.** `get_platform_status` always showed the lock state as unknown there. It now tries the same lock Dango uses for dbt runs without waiting, releases it at once, and reports `held` true or false; it reports unknown only if that check itself fails. macOS and Linux are unchanged.


- **A webhook that cannot be reached no longer fills the `dango sync` output with error tracebacks.** Each failed delivery is now one short warning that names the webhook and the kind of error.
- **`dango schedule webhook test` no longer crashes on a webhook address it cannot read** (for example a port that is not a number). It prints one error line, like other failed tests.

- **A `rest_api` source added with the wizard now gets staging models.** Its endpoints were saved as `path`/`name` entries, which the staging model generator could not read, so the data loaded but no `stg_` model was written and the sync still reported success. The generator now uses each endpoint's name (or its path), and a failure to generate staging models for a source is shown in the sync output and the activity log.

- **A dbt build that the system stopped is no longer reported as a model error.** When dbt is killed by a signal, usually because the computer ran out of memory, `dango sync`, `dango run` and `dango snapshot run` now say it was stopped by the system and suggest freeing memory and retrying, instead of pointing at your model files.

- **A password reset now changes everything or nothing.** `dango auth reset-password` and the admin page's reset used to make three separate saves (the password, the user's sessions, their API keys), so a failure part-way could change the password while old sessions and keys still worked and the temporary password was never shown. They are now saved in one step, and the temporary password is shown only after it succeeds. Changing your own password on the web does the same, so a failed save no longer leaves old sessions and API keys working.

- **Metabase first setup recovers when it was stopped part-way, and its settings file is written safely.** If Dango stopped after saving the Metabase admin password but before writing `.dango/metabase.yml`, the next `dango start` could not sign in and `dango metabase repair-admin` could not help. Setup now tries the saved credential first and finishes. The one-time site URL update of `metabase.yml` is also written through a temporary file, so an interrupted write can no longer leave it empty.

- **`dango upgrade` always asks PyPI for the latest version.** It used to trust a version looked up up to 24 hours earlier (for example by `dango status`) and could say "Already at version" right after a release. A failed lookup is reported as a failure; `dango status` keeps using its cached lookup for the update notice.

- **`dango validate` no longer shows "API connection OK" for a provider it could not reach.** When the provider cannot be reached (or answers with a server error), the connectivity line is now a warning, "not checked", and syncs are still not blocked.

- **A later file in a `csv` or `local_files` source no longer has its values changed when it is loaded into a column of another type.** A file whose column type differed from the table's was accepted whenever DuckDB could convert it, even if the conversion changed the data: `0.99` became `1` in a whole-number column, `01234` became `1234` (zeros dropped), `2026-01-02 23:59:59` became a date (time dropped), a JSON object with an extra field lost that field, a date-and-time with a UTC offset (`10:00:00+02`) loaded into a column without one was moved to the clock of the machine that ran the sync, and `true`/`false` became `1`/`0` in a whole-number column (`1`/`0` became `true`/`false` in a true/false column), all reported as success. Such a file is now refused with the existing column type mismatch error, and the rows already loaded stay as they are; the error names the file, column and type, never a value, and says to run `dango sync <source> --full-refresh`. When a table is built in one run (the first sync, or a full refresh), each column gets one type for all of its files: the type they all agree on. When CSV files disagree, numbers stay numbers when no value changes: whole numbers and decimals (`10` in one file, `10.50` in another) load as DOUBLE when every value of every file, including past the first 20,480 rows, is exact in a DOUBLE (whole numbers up to 9,007,199,254,740,992 and decimals of up to 15 significant digits, written without a plus sign, leading zero, exponent or thousands separator), and ISO dates with ISO date-and-times load as TIMESTAMP (a date gets a midnight time). Otherwise the column is text, exactly as written in every file. **This changes some column types:** a column whose values would change as a number or timestamp (a 20-digit ID, `007` beside `1.5`, a date-and-time with an offset beside a date) now loads as text, so models that use it need a cast. A full refresh keeps a live column's type when every new value fits it unchanged (cast and back), and changes it only when a value does not. A JSON object column gets the fields of every file; any other JSON type difference (for example a whole number in one file and a decimal in another) is refused by name. A full refresh that changes the type of a live column prints one line for each changed column and lists it as `column: old -> new` in the load result: a column that becomes text makes `sum` and `where` on it fail in the models that use it, and `max`, `min` and `ORDER BY` switch to text order without an error, so add a cast. A table that already holds rows is never changed this way; a later file loads into a column the table holds as text as written. With `--allow-schema-changes`, a new column that two files type differently follows the same rule, and each file is checked against the new columns it adds. A file whose values survive the conversion unchanged (`10.0` or `+5` into an existing whole-number column, a whole number into a decimal column, a number into a text column) still loads. Whole numbers too big for a decimal column (a 20-digit ID, or an ID above 9,007,199,254,740,992 in a column with one decimal) are no longer rounded: a CSV column holding them is text, and a JSON one keeps them exact. A table that already holds changed values is not repaired: run `dango sync <source> --full-refresh` to rebuild it from the files.

- **A CSV with one short row no longer loads as a one-column table.** When a row in the first 20,480 rows of a file had fewer fields than the header, DuckDB could not find the delimiter and the whole file loaded as a single column named after the header line, reported as success (a row with more fields could load a single row of the file). A short row now gets empty values for the missing fields and the columns stay as in the header. A row with more fields than the header (in those first rows) fails that file by name (the other files still load) instead of loading wrong. Files without such rows, including files with an empty trailing header field, are read as before.

- **A value far down a CSV or JSON file that does not fit the type found from its first 20,480 rows no longer stops the whole sync or changes without a word.** A stray `N/A` after 30,000 numbers, or a new key after 25,000 JSON lines, used to fail the first load of the source on every sync, and a value DuckDB converts without an error changed silently (`2.5` in a column of whole numbers loaded as `3`, `007` as `7`, and a time in a date column was dropped). CSV and JSON files over 20 KB are now checked in one extra pass. In a CSV file, such a column is read so that no value changes: a late `2.5` among whole numbers makes it DOUBLE and a late time in a date column makes it TIMESTAMP when every value is exact in that type, and **anything else (a late `007`, a late number above 9,007,199,254,740,992) makes the column text** (models that use it need a cast). Against a table that holds the column in another type, the file is refused by name unless every value fits that type unchanged (a DOUBLE or TIMESTAMP column takes such a file); a value that cannot be converted at all (`N/A` in a number column) fails that file by name with its line, as before. A JSON file with such a value or key is read in full, so a key first seen late is kept (a 113 MB JSONL file with one late value went from about 2 to about 30 seconds, with the same memory). For a new table this is decided before the table is made, so a big JSON file with a late key that the other files of the run do not have is refused with them, as when the key is near the top of the file. A CSV file whose first quoted value (such as `"1,234"`, or a value over two lines) comes after those rows is now read with that quote character, instead of being split into the wrong fields or failing the sync. Known limits: whole numbers inside a nested JSON value are not checked; a late number in a JSON true/false column loads as true; a JSON column read as text because it holds whole numbers above 9,007,199,254,740,992 writes its decimals DuckDB's way (`1.50` as `1.5`).

- **File sources: clearer messages and blank files.** A file that is not UTF-8 (for example an Excel "CSV (Comma delimited)" export on Windows) now says to convert it to UTF-8. A file with a column whose name starts with `_dango_` (Dango's own columns, in any letter case) now fails by name with a message to rename the column, instead of advising to remove the source, and the other files still load. A previously loaded file that becomes empty is named in the result and keeps its earlier rows. A CSV file that holds only blank lines is now treated as a file with no rows (it no longer loads rows of empty values, and no longer decides the table's columns).

- **File sources now choose their files more carefully.** One file that cannot be read (for example a non-UTF-8 or binary CSV) no longer stops the whole source: the others load and the sync is `partial` with the file named. Excel lock files (`~$name.csv`) are skipped with a note, and a broken or looping symlink is skipped and named as a failed file (a plain sync is `partial`, a `--full-refresh` is refused); rows already loaded from a skipped or failed file stay, and a moved file keeps its old rows if its new copy cannot be loaded. Folders named like files are ignored. A symlink beside its target (such as `customers.csv` linking to the latest dated file) now loads the rows once, from the real file. A folder name with glob characters (`Sales [Q1]`) now matches its files, and `**` in `file_pattern` now reaches every folder level, the files directly in the folder included (use `*/*.csv` for the old one-level match). A previously loaded file that becomes empty or header-only is named in the sync error and keeps its earlier rows. The file watcher no longer ignores the data files of a project stored under a dot-folder such as `~/.work` (dbt model edits there still do not trigger a run), and ignores Excel lock files. Pattern matching still follows the system: `*.csv` does not match `A.CSV` on macOS and Linux (use `*` or `[cC][sS][vV]`).

- **`dango upgrade` and `dango backup restore` no longer crash on Windows.** On a project with a `.dango/metabase.yml`, the safety copy `dango upgrade` makes before it installs, and the safety backup a restore makes before it writes, stopped with an `AttributeError`, so nothing was upgraded or restored. Both now work there. The Metabase administrator password is still left out of the copies, and a `metabase.yml` that is a link, sits in a linked folder or has a second name is still left out with a warning.

- **On Windows, a new notebook is no longer created through a link at its name.** Creating or copying a notebook refuses a name where a link already exists, also when the link points to a file that does not exist. On Windows such a link used to be followed, and the new file was written where the link pointed, outside `notebooks/`. macOS and Linux already refused it.

- **Two commands that change the configuration at the same moment can no longer leave a configuration file damaged, and one no longer undoes the other.** Every change to `sources.yml`, `schedules.yml`, `project.yml`, `monitors.yml`, `.dlt/config.toml`, `.dlt/secrets.toml` and `.env` now reads the file again under one short lock and writes it through its own temporary file, so the second command keeps the first one's change. This covers `dango source add`, the source create, update, remove and enable/disable tools (also the MCP ones, which an agent may call several at a time), the credential and monitor files those write, the `.env` changes made by the Secrets page, `dango oauth setup` and `dango source remove`, the dbt documentation files the MCP model and source-table documentation tools change, which the column sync after every build, the test enrichment after a sync and the undo of a failed model change also write (two parallel calls used to lose one model's entry; a failed `dbt parse` used to put the whole file back and wipe what another call saved meanwhile, and now undoes only its own change: the file comes back byte for byte when nothing else wrote it, and another call's change to the same model is left alone), `dango project rename`, the MCP schedule tools, and `dango schedule add`, `remove`, `enable`, `disable` and `webhook add` and `remove`. Two sources of one type created at once used to be able to drop the type's section from `.dlt/config.toml`, and removing a source could delete a section that a new source of the same type was using. `dango source add` used to save the copy it read before its last question. `dango source edit` no longer drops a change another command saved while your editor was open: it does not save your edit over it, writes your edit to `.dango/sources.yml.edited-<time>` and says so, so nothing is lost either way. New projects also git-ignore the temporary files a killed write can leave next to `.env` and `.dlt/secrets.toml`.
- **Two syncs that generate staging files at the same moment no longer lose each other's records of what Dango wrote** (`.dango/state/staging_yaml_hashes.json`). A lost record made a later new table of that source need manual action and the message said the file was edited.
- **A source the file watcher or a file upload could not sync because it was already syncing is now synced once more.** The refused sync was never repeated, so a new file waited for the next trigger. The watcher now waits for that one source to be free and then syncs only that source, once (the watcher log says so); a file upload that asked for a sync is run again once the source is free (a plain sync only, not a full refresh or a date range). A Sources page click that is refused is not repeated: its message says to run it again.
- **The "sync queue timeout" message names what holds the lock.** A long dbt run, a restore or a load of a named source is now named, with its process and start time, instead of always saying another sync is running. A dbt run that a stopped Dango process left behind is recorded with the lock and is waited for (the lock names its process) instead of being started over.
- **`dango upgrade` and `dango backup restore` copies in `.dango/backups` are no longer reported as old backups.** The warning that tells you to restrict access or remove old backups now lists only files Dango did not make, and never names its own safety copies.
- **A custom source whose name in `sources.yml` differs from its function name is listed once in the web Sources list** instead of also showing a never-synced entry for the function.
- **A stopped or killed sync no longer leaves its bookkeeping open.** The execution row of a Sources page or scheduled sync whose process died is marked failed, a stop signal during a scheduled sync closes its row and removes its status file, a server start removes status files left by sync processes that no longer exist, and the dbt models of sources a scheduled sync loaded are marked stale before the coalesced dbt run starts.
- **`dango backup` no longer lists an empty archive, and restoring a cut-off archive says why.** The safety backup a restore makes is written under a temporary name and renamed when complete, so a stopped restore leaves no empty archive. A copy an interrupted restore left behind is listed as safe to delete and removed by the next restore. A truncated `.tar.gz` now fails with "the archive is incomplete or damaged" instead of only "Aborted!".
- **A changed `timeout_minutes` in `schedules.yml` now takes effect.** A schedule's stored job kept the timeout it was created with, also after a restart, so raising or lowering the value did nothing until the schedule's cron was changed too. A change to the timeout alone now replaces the stored job and keeps its next run time; a run that is going is not touched.

### Security

- Secrets from `.env` and `.dlt/secrets.toml` are now masked in `.dango/web.log` and in MCP tool error messages; webhook request addresses are no longer written to `dango.log`; "Invalid YAML" messages no longer repeat the line that failed to parse; and turning dlt telemetry off takes effect for the MCP server's next sync without a restart.
- The dbt docs pages (`/dbt-docs`, `/manifest.json`, `/catalog.json`) require the `dbt.view` permission.
- Cross-origin requests are now limited to Dango's own origins. In 1.0.14 and earlier, while you were signed in, a web page served from another port on your own computer could read your warehouse and act as you. In a local project Dango now accepts cross-origin requests only from `localhost`, `127.0.0.1` and `[::1]` on its own port; on a server, only from the server's own address (and from none if that address is unknown).
- A password or 2FA sign-in that completes at the same moment as a password reset no longer keeps a session.
- `dango deploy destroy` on your own server removes Dango's sudoers rules and runner users (see Changed).
- `opentelemetry-api` 1.46.0 is excluded (`!=1.46.0`): it makes every web request fail with a 500 error; 1.46.1 fixes it.

- **Secrets are now masked as log files are written.** Values from `.env` and `.dlt/secrets.toml` (six characters or longer) and secret-looking patterns such as passwords in connection URLs are now masked in the sync logs (`.dango/logs/sync_*.log`), in `.dango/logs/dango.log`, in the file watcher's `.dango/watcher.log`, in the output of `dango.platform.scheduling.sync_trigger` and in the dbt output and node messages returned by the MCP `run_transform` tool; `dango run` also masks the dbt node messages it prints. Because any value of those two files is masked, an ordinary setting kept there (a region or dataset name, say) shows as `[REDACTED]` too. Dango's own OAuth records in `secrets.toml` and the public fields of a Google service-account key are not treated as secrets, here or in the web and MCP log views. Logs written before upgrading are not changed, and masking is not complete protection, so still check a log before sharing it.

- **A file source's `file_pattern` can no longer point outside its folder when set by an agent or the wizard.** `create_source` and `update_source` (and so the MCP tools) and the source wizard now refuse a `file_pattern` that is absolute, starts with a drive letter or `\\`, or contains `..`; patterns for sub-folders such as `2026-*/*.csv` still work. A pattern already saved in `sources.yml` is not changed, and an update that touches such a source reports the problem.

- **`.dlt/secrets.toml` is now private and saved safely.** New files are created readable by you only (mode `0600` on macOS and Linux; Windows uses the folder's permissions), an existing file is tightened the next time Dango writes it, and every write goes through a temporary file, so a crash can no longer leave it empty.

- **The Metabase proxy no longer remembers cookies between requests.** Its shared HTTP client kept every cookie Metabase set, and could attach one to a later request that carried no cookie of its own, so a response cookie from one request could reach a request from another user. The client now refuses to store or send cookies; the signed-in user's own `metabase.SESSION` is still forwarded, and Metabase's cookies still reach the browser as before. The same applies to the client used for local health checks.

- **Failure messages that Dango stores or sends no longer include your data.** When a dbt model failed on a value (for example a text value cast to a number), the reason saved in sync history, the scheduler's run history, the activity log and `dango.log`, and sent to webhooks and the web UI, included DuckDB's message, which quotes the value. It now names the model and the kind of error (for example `model orders (Conversion Error)`). Your terminal and dbt's own log still show dbt's full message. In the same way, when dlt refuses a row because of a schema contract or a value it cannot convert, the message now names the table, the column and the rule, without the row's values.

- **Invite links now keep their token out of web server logs.** New links look like `https://<your-dango>/invite/#<token>`. The part after `#` stays in the browser, so it is not written to Dango's web log or to a proxy's access log. Links made before this release still work until they expire (72 hours).

- **A failed OAuth token exchange no longer shows your app secret, tokens or the raw provider reply.** This covers `dango oauth` for Facebook and Google, and connecting a source from the Secrets page. Before, the error could show the full request address (which holds the app secret and the token) or the provider's whole reply. Now it shows the HTTP status code and the provider's error message only, with any secret hidden. If Dango cannot reach the provider, it names the type of error only.

### Known issues

- **orjson advisories PYSEC-2026-4403, 4404, 4405 and 4406 are not fixed.** `orjson` 3.13.0 is installed through `dlt`, and as of 2026-12-14 no fixed orjson release exists. Dango's `pip-audit` ignores for these four advisories expire on 2027-01-10. They are in orjson's JSON reading and writing, which dlt uses for source data; use sources you trust until a fixed release is out.
- **MCP `run_sync` has no time limit.** It never had a working one. A sync started from a terminal has none either, on macOS, Linux and Windows (Ctrl+C stops it).
- **A remote sync killed with exit 137** (the 60-minute limit's kill, or an out-of-memory kill) is reported as "outcome unknown" with a hint, and can leave its history row `running` until the 24-hour stale cleanup. A scheduled source that never started because an earlier source used the whole limit gets a failed entry with the limit text instead of "not started".
- **CSV dates like `05/06/2026` are read per file, with a warning**, so one file can be read day-first and another month-first; a declared `date_format` is strict. **Airtable fields with the same name collapse into one column**, with a warning; rename the field.
- **A folder link inside a data folder lets a file source read files outside it**; a folder replaced by a link between the check and a delete is not caught. **On your own server with a widened local port range, notebook code can reach other services.** **On Windows, a link created in the project folder while `dango init` runs can make init create a new file where the link points;** it never overwrites a file.
- **On Windows, a failure at the instant dlt swaps a file can duplicate rows** (an upstream limitation).
- **A forced kill within milliseconds during table cleanup, followed by re-adding the same source, can skip older rows.**
- **Going back to 1.0.14 without `DLT_DATA_DIR` loads rows twice**, and 1.0.15 cannot undo that (see Upgrade). On the way back up, a source whose two saved positions both fail to match the warehouse is refused (`sync_state_stale`) until `dango sync <source> --full-refresh`; after such a full refresh in a dataset another source also loads into, that refusal can come back. If the computer's clock was set back between the 1.0.15 and the 1.0.14 sync, the check does not run and rows can load twice. Kept `.dlt/pipelines.replaced-*` folders accumulate (one per pipeline per round trip) and are never deleted automatically.
- **A project copied or moved before its first 1.0.15 sync, to a path that holds the source folder's name more than once** (for example a copy under `/work/src/old/` of a project whose csv folder is `src`), reloads every file of that source once on that sync; with a column you added to the raw table, that reload stops with the schema-mismatch message and keeps every row. Run that first sync from a path that holds the folder name once, or use `dango sync <source> --allow-schema-changes` (your column is empty on the reloaded rows) or `--full-refresh`.
- **Deleting a real file whose rows are recorded under a same-named link keeps the rows**; a date followed by a TAB in a DATE column is read as text.
- **A paused client can block server syncs**, `dango dashboard provision` can duplicate dashboards, and a partial retry rarely runs.
- **A source whose last 1.0.14 run was a full refresh of a bare dlt resource** duplicates one batch on the first plain sync (see Upgrade).

## [1.0.14] - 2026-11-13

This release hardens access control, backups, cloud servers and the Metabase and notebook paths. Read "Upgrade" before installing.

### Upgrade

| Installation | How to upgrade | Restart |
| --- | --- | --- |
| Local, recommended | `dango upgrade` | Not automatic: run `dango stop && dango start` afterwards |
| Local, direct pip | `python -m pip install --upgrade getdango` | Not automatic: run `dango stop && dango start` afterwards (a package install cannot update code a running process has already loaded) |
| Managed remote | `dango remote upgrade` | Automatic: the command stops, starts and health-checks the services |

Before you upgrade: Python 3.10 is no longer supported. Move to Python 3.11, 3.12 or 3.13 first; Pillow 13.0.0 or newer is now required. If your server uses a custom `MB_VERSION`, an administrator must first pin it with `dango-compose pin-metabase VERSION SHA256` as root on the server (see below).

First-start and upgrade work (each step is safe to retry; restarting, or running `dango remote upgrade` again, finishes anything left pending):

- **Metabase file-access lock.** Existing projects get the Metabase DuckDB connection restricted to the warehouse file at the next `dango start` or service restart (on a server, the restart that `dango remote upgrade` performs).
- **Metabase duplicate-collection repair.** On the first successful start after upgrading, Dango archives duplicate collection paths that are proven empty and have no children. It never deletes collections; duplicates with content, or whose contents cannot be checked, stay active and are reported in `.dango/state/metabase_collection_repair.json`. Local users must restart Dango after installing the new package for this to run.
- **Notebook WebSocket route (servers).** `dango remote upgrade` updates the notebook WebSocket route in the server's Caddyfile; if it cannot, it warns and you complete the indicated Caddyfile change. Downgrading a server to 1.0.13 or earlier leaves notebooks unable to connect through the protected route.
- **Script and notebook isolation, and the Docker helper (servers).** `dango remote upgrade` sets up and verifies the restricted users and the root-owned Docker helper. Until a server has been upgraded, it refuses to run scripts and notebooks instead of running them unisolated.
- **Interrupted upgrades (servers).** If an upgrade is interrupted while services are stopped, a server-side guard tries to restart `dango-web`; run `dango remote upgrade` again to finish.
- **Custom Metabase version (servers).** A server with a custom `MB_VERSION` needs an administrator-approved SHA-256 digest for that exact version. The first upgrade attempt reports the missing pin before building. As root on the server run `dango-compose pin-metabase VERSION SHA256` (exact version, verified jar digest), then run `dango remote upgrade` again. Fresh deploys with a custom `MB_VERSION` are refused: deploy the default version, pin the custom jar as root, set the version, then run `dango remote push`.
- **Existing local projects keep their old `Dockerfile.metabase`**, which is not digest-checked. Re-initialize the project to get the verified template (review local edits first).

### Added

- **Cloud: script and notebook isolation.** On cloud servers, user scripts and the notebook server run as restricted operating-system users, and a server without isolation set up refuses to run them. Scripts that write to the warehouse show an "Unisolated" badge. `dango remote isolation status|disable|enable` inspects the state and lets an administrator opt out and back in; both changes are written to the audit log, and `dango remote status` shows an `Isolation:` line.
- `dango remote upload LOCAL [REMOTE]` uploads one file into the server project's `data/` directory.
- `dango remote power-on` powers on a DigitalOcean server through the API when SSH cannot connect; `dango remote status` and resize report the power state.
- `dango remote push --allow-empty` overrides the new refusal to mirror an empty local directory over a non-empty server copy.
- `dango deploy --allow-ip` (repeatable) restricts web access to your address on DigitalOcean deploys without a domain; `--accept-http-exposure` acknowledges serving over plain HTTP. Without a domain, non-interactive deploys now require one of the two, and the deploy summary and `dango remote status` say when the server is HTTP-only. `dango remote domain set` reopens the web ports before requesting a certificate.
- `dango validate` warns about models that read files or URLs, and about scripts that write to the warehouse or use environment variables they do not declare.
- A server-side guard restarts `dango-web` if an upgrade or resize is interrupted.
- An open Metabase page recovers on its own after Metabase restarts; the maintenance page has a "Retry now" button.
- `dango init` asks one telemetry question covering Dango, dbt, dlt and Metabase. Answering no turns all four off, and the Metabase choice is applied when Metabase is set up.
- `SECURITY.md` explains how to report a vulnerability privately and aims to acknowledge a report within 14 days.
- The README now has a security and limitations section.

### Changed

- **Python 3.10 is no longer supported.** Dango requires Python 3.11 to 3.13 (installers, README and CI updated) and Pillow 13.0.0 or newer.
- **Cloud servers get a Python 3.11+ interpreter for the Dango venv.** A server's own root-owned Python 3.11 to 3.13 is used when it has one (Ubuntu 24.04); otherwise (Ubuntu 22.04 ships 3.10) a pinned CPython 3.12 build is downloaded from GitHub, checksum-verified and installed under `/opt/dango/python`. `dango remote upgrade` does this before stopping anything and rebuilds the venv on it, so 22.04 servers upgrade in place; if no interpreter can be provided, the upgrade is refused: services are not stopped and Dango is not changed. Upgrade your local `dango` first: an older client cannot do this step.
- **Backups now include all of `data/`, `notebooks/` and `scripts/`**, plus the auth, schedule, monitor, script, PII-override and Dango state files and databases. dlt load packages and WAL/temp files are excluded. Only regular files and directories are copied, and a failed copy now fails the backup instead of producing one without the data.
- **Restores are stricter.** `dango backup restore` refuses while Dango is running, restores only members of the backup (never `.env` or `.dlt/secrets.toml`), writes files atomically and removes stale WAL files. Server restores never switch authentication off, restore staging is private, and notebooks are replaced without following links.
- `dango upgrade` copies `.dango/` databases and settings (without the Metabase admin password) to `.dango/backups/pre-upgrade-<timestamp>/` before installing, and keeps the newest three.
- The Metabase DuckDB driver and the Metabase jar are verified against pinned checksums before use, and the Metabase image build requires the trusted build helper.
- Cloud servers: files under `/srv/dango` are owned by root, root only installs the requirements you push, steps that read project files run as the service user, and Docker is normally reached through a root-owned helper rather than membership of the `docker` group. A server where the helper cannot be installed keeps the old group access and shows a warning.
- `dango remote push` refuses to mirror an empty directory over a non-empty server copy, writes project files as the service user, and also pushes `.dango/scripts.yml`.
- The notebook (Marimo) proxy requires a same-origin request for state-changing calls.
- The project's own `dbt` is now used for run, docs, validate and the file watcher.
- Completed dlt load files that contain row data are no longer left on disk after a sync.
- DigitalOcean errors show the provider's own message, and the required token scopes are listed.
- Notebook, script and data-changing actions are attributed to the signed-in user in the audit log.
- **`dango remote migrate` is switched off.** It refuses before any network call and prints the manual path: `dango remote backup download --from-server`, `dango deploy destroy`, `dango deploy`, `dango remote backup restore --from-local`, then re-enter secrets and update DNS. Use `dango remote resize` to change the server size.
- `dango deploy` (DigitalOcean) and `dango remote status` warn about droplets tagged `dango` that this project's `cloud.yml` does not name (a deploy killed hard can leave one running). The warning lists their ids, names and creation times; nothing is deleted. It does nothing when no DigitalOcean token is configured or the lookup fails.

### Fixed

- **Metabase imports no longer create a duplicate collection on every start.** Collections are matched by their full path, and empty duplicates left by earlier versions are archived (see Upgrade).
- Validators reject values with a trailing newline, and the CSV loader quotes SQL identifiers.
- Generated models quote reserved words, and generated YAML escapes template delimiters.
- Cloud notebooks: the notebook server waits until it is ready under its base URL.
- Cloud: `dango remote upgrade` and resize recover from an interruption.
- Cloud: runner isolation now turns on during deploy and upgrade on cloud servers; push and restore re-apply it.
- Cloud: a directory a notebook creates and makes unreadable no longer stops push, upgrade or restore from re-applying runner permissions. Push, upgrade and restore hand the project to the service account first, which then repairs such a directory it owns; one still owned by the notebook user is skipped and named in a warning. The notebook ACL now also covers restored subdirectories and the session-cache files in `notebooks/__marimo__`.
- Cloud restore: a backup that holds Metabase data is refused, before anything changes, when the server has no Metabase volume (it used to report success and start Metabase empty). Restore warnings are now always shown, including after a successful `dango remote backup restore`, and a refused Spaces restore prints one clear line instead of a traceback.
- Cloud deploy no longer creates a duplicate droplet when DigitalOcean accepts a create request but the reply is lost or fails. Create requests are sent once, and the droplet is found again by its name. Provisioning also waits for the droplet's public IPv4 address, and Caddy stays stopped until its configuration is written.
- `dango remote push` and other rsync transfers verify the pinned host key, including on non-standard SSH ports.
- **Cloud backups: scheduled backups upload to Spaces on a server deployed with backups.** The server now reads its Spaces bucket and region from its own `.env` (`SPACES_BUCKET`, `SPACES_REGION`, written by `dango deploy`), with `.dango/cloud.yml` as a fallback; before, a server whose `cloud.yml` was never written kept every backup on the server. Both values are checked before use. `dango remote backup enable` writes the destination the server lacks.
- Cloud backups say plainly where they are: `dango remote backup`, `dango remote backup enable` and `dango remote status` print `Off-site: yes (Spaces <bucket>)` or `Off-site: NO: backups exist only on this server and are lost with it`, with the `dango remote backup download --from-server -o <file>` command to keep a copy. `dango remote backup enable` now also works on a BYOS server (local-only, and says so) and requires both `SPACES_ACCESS_KEY` and `SPACES_SECRET_KEY` when a bucket is configured.
- `.dango/cloud.yml` (your droplet, firewall and key ids) is no longer part of server backups, and `dango backup restore` of an older archive no longer overwrites your local copy.
- Backups list the names (never the values) of the server's `.env` variables and `.dlt/secrets.toml` keys in their manifest. `dango remote backup download` and `restore` print `secrets are not in this backup; re-enter: <names>`. `dango deploy destroy`, `dango remote resize` and `dango remote backup restore` remind you, before asking, that `.env` and `.dlt/secrets.toml` are not in backups and list the names the server holds.
- Failures in cleanup, hooks and crash recording that used to be swallowed are now logged.
- Runtime dependencies that Dango imports are now declared in the package metadata, and a wheel import check guards this.
- Cloud: a slow or failed spaCy model download no longer aborts a server venv rebuild or a fresh setup; it becomes a warning with the command to run by hand. `dango remote upgrade` warns about `/srv/dango/venv.untrusted-*` directories left by an interrupted rebuild and prints the `rm -rf` command to run as root once you have checked that no upgrade is running; Dango does not remove them itself.
- Cloud: a BYOS host whose `/srv` or `/srv/dango` already exists and is not a root-owned directory closed to other users (or has an ACL, or holds a venv the service account can change) is refused before any root setup step. This includes re-running `dango deploy --byos` on an existing 1.0.13 or earlier server, where `/srv/dango` is owned by the service account: update such a server with `dango remote upgrade`; for a new server use a fresh host or move `/srv/dango` aside first. Every failed BYOS setup step is now printed (a host without `flock` used to exit with no message).
- Cloud: while `dango-web` is not running yet (a fresh deploy), Caddy answers a short "Dango is starting" 503 with `Retry-After` instead of a bare 502. After a deploy with a domain, the summary says to point DNS first and how to restart Caddy if HTTPS stays down.
- `dango remote push` prints one clean line, like `dango remote status`, when the server connection is refused (for example a changed host key). A DigitalOcean create lookup that returns an unexpected answer still reports that the resource may exist.
- Cloud: `dango remote push` records an unfinished build on the server; a retry after a push that failed before its `dbt` build finished runs `dbt deps` and a full `dbt run` instead of reporting success on unchanged files.
- Cloud: `dango remote upgrade` run again at the installed version applies pending migrations and checks health; a failed migration or health check is reported instead of "healthy".
- Cloud backups: a scheduled backup whose Spaces upload cannot be verified keeps the local archive, does not run retention and is recorded as failed; the local manifest of a verified upload is now removed together with its archive.
- The SQL query endpoint interrupts a query that times out or is cancelled and closes its connection after the worker stops, and allows at most four queries at once (HTTP 429 beyond that).
- `dango remote env set|get|list|delete` works on servers created by `dango deploy`: the command connects as the `dango` user, which cannot call `runuser`, so it now runs the file scripts directly and stages the upload in a private temporary directory. Sessions as root are unchanged.

### Security

Security advisories for the following fixes are published with this release:

- Notebook WebSocket connections on cloud servers now require a signed-in user with notebook permission; `dango remote upgrade` updates existing servers (GHSA-f929-p2q2-cr9r).
- SQL queries, monitoring queries, agent-created models and Metabase's DuckDB connection can no longer read files on the server (GHSA-wfcx-9495-46q7).
- Agent-created sources can no longer reuse an existing credential or send it to an unvalidated host (GHSA-7fp5-4pqp-9r4r).
- An unreadable authentication setting no longer turns authentication off (GHSA-8hhf-mrw2-f633).
- `dango remote push` and `dango deploy` verify the server's pinned SSH host key for file transfers (GHSA-x2r8-3fx7-pgv8).
- Deploys without a domain require restricting web access by IP or explicitly accepting HTTP exposure (GHSA-7gwh-37gx-q49m).
- Restores remove stale write-ahead logs and fail on failed copies; backups fail when a copy fails (GHSA-w289-hqp6-m2w5).
- The notebook proxy no longer forwards Dango session cookies or API keys to the notebook server (GHSA-4fh5-vgx3-7m8v).
- With `auth.require_2fa`, users without TOTP get an enrollment-only session until setup is complete (GHSA-4fh5-vgx3-7m8v).
- Cloud servers require authentication even when the authentication setting file is missing or incomplete (GHSA-4fh5-vgx3-7m8v).

- Authentication fails closed: an unreadable auth setting no longer turns login off, and WebSocket connections are authenticated. `dango auth disable` keeps working locally.
- The SQL query endpoint and the monitoring and drill-down queries run on a restricted read-only connection that cannot read files. Metabase's DuckDB connection is restricted the same way.
- SQL in agent-created dbt models is validated: file, URL, settings and environment access is rejected.
- Source credentials are bound to the host they were configured for.
- Routes check permissions explicitly: manual source syncs, initial-sync controls, monitoring runs and table profiling need the matching permission, and webhook URLs are masked for non-admins.
- Secrets are redacted from log endpoint responses.
- With `auth.require_2fa`, a user who has not set up TOTP signs in to an enrollment-only session: it reaches TOTP setup, logout, password change and the account page only. The full session, API keys and the Metabase session come after the TOTP code is verified.
- OAuth sign-in requires a verified email (Google's `verified_email`, a verified GitHub `/user/emails` entry) and an account identifier; unverified identities are rejected before any account lookup or linking.
- A role change reports success only when every Metabase step succeeded. After a failed step the admin API answers 502 and `dango auth change-role` warns; the user's Metabase access (proxy and session bridge) stays suspended until re-applying the role succeeds. Role changes also delete the Metabase sessions Dango bridged for the user.
- On a cloud server the auth middleware requires credentials even when `.dango/auth.yml` is missing, empty or says `enabled: false` (503 when `auth.db` is missing), so middleware-only routes such as the dbt docs are not open.
- The script log page (`/scripts/<name>/logs/<run_id>`) and the script history and detail APIs redact known secret values and secret-looking patterns in stdout, stderr, run metadata and error text for every role; a failed scheduled script's error text is redacted when it is recorded, so the schedule history, WebSocket event and notification carry the redacted text too.
- `DELETE /api/sources/<name>/csv-files` deletes only files the source loads (the files its directory and `file_pattern` match, in a format the loader reads): never the warehouse, its WAL or temp files, `.dango` state, or a file outside the source's formats and file pattern. It no longer deletes a file whose database cleanup failed.
- Cloud servers: the deployment journal and the deploy timestamp are written and read as the service user, and the scheduled backup copies project directories through descriptors it opened with `O_NOFOLLOW`, so a link the service user plants (or swaps in during the copy) is not followed with root's access.
- Cloud servers: the deploy lock is a root-owned directory created with `mkdir`, and the backup-list, sync-history and size reads run as the service user, so a link or FIFO the service user plants at those paths is neither opened nor written through. A lock file left by an older Dango counts as a held lock: remove it on the server or use `--force`. A linked `data/` is backed up only for entries the service user owns.
- Shell use in the scheduled backup and in remote script execution was removed or tightened, and TLS is verified on the server health check.
- The notebook proxy and the server's notebook WebSocket route no longer pass the Dango session cookie, API key or CSRF header to the notebook server (an allow-list of headers goes through). The Metabase proxy forwards only `metabase.SESSION` and never an `Authorization` header, the dbt docs proxy forwards no cookie or `Authorization` header, and `/api/health` accepts GET only.
- Sync error text is redacted (known secret values and secret-looking patterns) when it is stored, when sync history and schedule history are read, and before WebSocket broadcast.
- API keys are revoked when a password is changed or reset, when sessions are revoked and when a user is deactivated; creating an API key asks for the current password.
- `GET /login` and `POST /api/initial-sync/start` use the configured session idle timeout and no longer extend an idle session; the initial-sync session path needs the CSRF header, a full session and an admin.
- Failed sign-ins also count per account across all addresses (the account locks after four times `auth.lockout.max_attempts` failures). Wrong passwords at change-password, 2FA setup/disable/recovery codes and API-key creation count as failed sign-ins. Failed TOTP or recovery codes are counted per account in `auth.db` with a growing lockout that a password sign-in does not reset, are written to the audit log, and a used TOTP time-step cannot be reused. Disabling 2FA needs a TOTP or recovery code, and `dango auth unlock` also clears the TOTP lock. Initial-sync, manual-sync and script-launch error text is redacted too.
- Deleting a file from a file source removes its rows and its metadata record in one transaction under the DuckDB write lock (a running sync makes it answer 409), script names are checked against the resolved `scripts/` directory and discovery's exclusions, and uploads are streamed with a 100 MB cap (Caddy also caps request bodies at 110 MB on newly written Caddyfiles).
- Server setup and the runner verification step refuse a host whose `fs.protected_hardlinks` is not 1, because root runs `chown -R` over directories the service users can write.

## [1.0.13] - 2026-10-08

### Fixed

- **Metabase renders again through Dango's `/metabase` page on new projects.** Projects created with Dango 1.0.8 through 1.0.12 use Metabase v0.62.18, whose JavaScript the proxy returned as compressed bytes without saying so, so the Dashboards tab showed a blank page in a modern browser. The proxy now asks Metabase for an encoding it can decode itself. Projects created before 1.0.8 (Metabase v0.59.1) were not affected.
- **`dango init --skip-wizard` (CI / scripted setups) now ends with a working Metabase.** Without `DANGO_ADMIN_EMAIL` it used to create the admin as `admin@localhost`, which Metabase rejects, so Metabase was never set up even though `dango start` said it was configured. See "Changed" for the new default. `dango start` now says plainly when it skipped Metabase setup, why, and the two commands that fix it.
- **`DANGO_ADMIN_PASSWORD` is honoured by `dango init --skip-wizard`** (it was ignored and a random password was generated).
- **`dango dashboard provision` works as documented.** It no longer asks for a Metabase password nobody knows; it uses the credential Dango already stores (`--username`/`--password` remain as overrides, and are never prompted).
- **A custom `metabase_port` now works end to end.** `dango start`'s final readiness check and its hints, `dango metabase save` / `load`, the dashboard import at startup, the web UI's service status probe on Windows and `/api/config` all use your configured port instead of assuming 3000.
- **`.env` files Dango writes are owner-only (0600)** and the temporary file used while writing is git-ignored (`.env*.tmp`).
- **Cloud: a lost Metabase admin credential on a server is now reported.** After a restore or migration the credential store may be empty or out of step with Metabase; `dango serve` now says so and prints the exact repair commands (it never repairs on its own). New: `dango remote metabase-repair-admin` runs the repair on the server over SSH. *(Same-server restore with an intact store is only reported once Metabase is healthy, within about three minutes of start.)*
- **Cloud: `dango remote sync` (without `--wait`) reports a failed start** (bad project directory, command exits immediately) instead of "Sync triggered", and a sync that takes longer than a few seconds no longer ends in an SSH error.
- **Cloud: `dango remote reset-metabase`** now removes the Metabase credential files that actually exist (it removed a path that never existed), accepts legacy 8-character project ids, checks the project id before stopping anything, and reports a failed `dango-web` start with how to recover.
- **Cloud: `dango remote backup restore <file>`** works for file names with spaces or quotes and no longer leaves a full copy of the archive in `/tmp` when a restore fails; an archive that does not look like a Dango backup now fails loudly instead of "restoring" nothing.
- **Cloud: `dango deploy` no longer fails on the first admin account.** The server could create the admin before its database migrations had finished; provisioning now waits for them.
- **Cloud: `dango deploy` checks that the chosen region/size is available** and says so before creating anything, instead of failing mid-provision.
- **Cloud: `dango remote push` no longer changes your server's ports or weakens its login timeouts.** Custom local ports are uploaded as the standard server ports (your local file is untouched, and a notice says what changed), and the server's cloud session limits (30 days, 60 minutes idle) survive every push; before, the first push silently reset them to the local 365 days / 24 hours.
- **Cloud: an invalid `auth:` section can no longer silently weaken login timeouts.** The server now logs a warning and, in cloud mode, falls back to the cloud limits (including at login and 2FA).
- **Cloud: `dango remote logs --service metabase` works** (it looked for a container named `metabase`; Compose names it per project). The first `dango deploy` also builds the Metabase image once instead of twice.
- The installer's "re-run this command" hints (`install.sh`, `install.ps1`) pointed at a host that does not resolve; they now show `https://getdango.dev/install.sh` / `install.ps1`.

### Security

- The project id read from a server is validated before it is used in any remote command (it was inserted unquoted into root shell commands). Values written to root shell commands in the scheduled-backup job, and user-supplied backup paths in `remote rollback` / `remote backup restore`, are now shell-quoted.

### Changed

- **`dango init --skip-wizard` now creates the admin as `admin@dango.test` when `DANGO_ADMIN_EMAIL` is not set** (it was `admin@localhost`). Scripts that log in with the old default must use the email printed by `init` or set `DANGO_ADMIN_EMAIL` explicitly. Existing projects are unchanged; a project whose admin is still `admin@localhost` gets a clear warning and fix at `dango start`. If you set a weak `DANGO_ADMIN_PASSWORD`, init now skips auth setup (it used to ignore the variable).
- `dango remote rollback --backup <path>` no longer lets the server's shell expand `~`, `$VAR` or wildcards in the path.
- The README now leads with the one-line installer (macOS/Linux; Windows command alongside) and shows the demo.

### Internal

- Real-Docker integration tests no longer leave a Docker volume and image behind; the test suite now guards that.

> **Cloud status:** the cloud items above were exercised on a live DigitalOcean server on 2026-10-07 (deploy, push, sync, backup, rollback, reset-metabase, lost-credential detection and repair, hostile project id). Not exercised live: Spaces backup download/restore, the scheduled-backup timer, and the single Metabase image build on first deploy; those are covered by automated tests only.

## [1.0.12] - 2026-10-05

### Fixed

- Projects whose Metabase admin password in `.dango/metabase.yml` had gone stale (for example after an earlier Metabase user sync or repair changed it) no longer fail every start with "Metabase credential migration is incomplete". `dango start` now recognises the working credential Dango already stores for the linked admin and adopts it, without changing anything in Metabase.
- If every stored copy of the Metabase admin password is lost, `dango start` now restores admin access automatically using Metabase's own offline reset tool. Metabase restarts briefly; dashboards, questions and all other Metabase data are kept. `dango metabase repair-admin` runs the same repair on demand.
- The credential migration messages are now accurate: only problems that can really fix themselves say "will retry on the next start", and a rejected credential is no longer retried (and failed) on every start.
- The Metabase admin account's password now has a single owner: generic user sync and `dango auth metabase-repair` no longer rotate it, and no code path stores a Metabase password that was never applied.

### Removed

- Dango no longer deletes the Metabase Docker volume (and no longer suggests `docker volume rm`) when it cannot sign in to an existing Metabase. Nothing is deleted automatically.

## [1.0.11] - 2026-10-04

### Fixed

- `dango start` and `dango serve` now wait for Metabase to be ready before migrating a legacy Metabase admin password and before importing dashboards. In 1.0.10 these steps ran while Metabase was still starting, so on projects created before 1.0.10 the credential migration never completed ("Metabase credential migration is incomplete" on every start, with failed Metabase logins and a failed dashboard import in the output). Upgraded projects now complete the migration on their first start; no data was affected. Restarts with nothing to migrate are unchanged and do not wait.

### Security

- The legacy Metabase admin password now actually moves out of `.dango/metabase.yml` into protected storage on the first start after upgrading, as intended in 1.0.10.

## [1.0.10] - 2026-10-04

### Added

- MCP server is now workflow-complete: about 50 tools in eight groups let a coding agent set up and operate a project, not just read it. Sources (`get_source_setup_schema`, `create_source` incl. importing a local file, `update_source`, `set_source_enabled`, `remove_source` with dry run, `validate_source`), models (`create_model`, `update_model`, `validate_model`, `remove_model`), docs (`docs_coverage`, `get_model_docs`, `get_source_docs`, `update_source_table_docs`, `generate_docs`), schedules (add/update/enable/remove/reload, reporting whether the running server picked the change up), diagnostics (`validate_project`, `get_logs`, `get_platform_status`, `get_warehouse_health`), governance (schema drift, PII scan/findings/overrides), and remote tools (`remote_status`, `remote_history`, `remote_logs`, `remote_query`, `remote_sync`, `remote_push`). `run_sync` and `run_transform` now match `dango sync` and `dango run`
- MCP tools never accept credentials: results report what to put in `.env` (or `dango oauth`) and redact anything that is not an environment variable name. `query` masks columns flagged as PII by name (a guardrail, not a security boundary). `remote_push` defaults to a dry run and needs `dry_run=False` and `confirm=True`. The remote tools are covered by automated tests but have not yet been verified against a live server
- The MCP server now sends usage `instructions` to the client, and a stdio integration test in CI guards the JSON-RPC stream against stray output
- Per-source `empty_sync_policy` (`block` or `allow`, default `block`) in `.dango/sources.yml`, a `dango sync --allow-empty-replace / --block-empty-replace` override for one run, a wizard prompt, and the same behavior for the web UI and scheduler
- `dango schedule status` now shows the real scheduler state (it was blank before)

### Fixed

- Replace-mode syncs that return no rows no longer lose data: the protection now blocks the write before anything is dropped (previously it reported "data preserved" after the data was already gone), and dbt models are no longer marked stale when a sync was blocked
- `--full-refresh` on merge/append sources no longer drops the destination before extraction; a failed refresh leaves the existing data in place
- `local_files`/`csv` sources: a sync no longer empties the table when every source file is missing (it fails with the empty-sync message; `--allow-empty-replace` forces it); a file that returns after being removed reloads; two matching files with the same name in different folders are refused with a clear error instead of silently overwriting each other's rows
- Google Sheets: an empty or cleared range now follows `empty_sync_policy` instead of crashing the sync
- A scheduler job's configured timeout is honored for scheduled scripts; interrupts during native-source syncs are handled the same way as other sources
- Saving schedules no longer wipes webhook settings; removing one source no longer deletes the shared `[sources.<type>]` config another source of that type uses; editing a model no longer wipes its `schema.yml` tests, and `tests`/`data_tests` are never both written to one column
- `dango doctor`, the web UI, and MCP `run_doctor` check each source's own credential variable (no more false "missing" or false "ok"); `run_doctor` is always fresh
- `dango remote sync` without `--wait` now actually starts the sync on the server and reports a failed start
- PII scanning no longer flags a low-cardinality column (such as a two-value `region`) from a single spurious match
- `dango start` no longer hangs for up to two minutes, then fails with a timeout, when the Metabase data volume was created by an earlier Dango release (or the project was renamed): Docker Compose's "Recreate (data will be lost)?" prompt can no longer block startup, and your existing Metabase data is kept
- `dango remote upgrade` and the Docker rebuild step of `dango remote push` now run their Docker commands under the server's own Compose project name, so an upgrade can no longer start a second, empty Metabase alongside the real one

### Security

- Metabase admin credentials are stored outside the project directory: the OS keychain where available, otherwise an owner-only file outside the project's sync and backup tree. Existing projects are migrated safely during `dango upgrade` and completed after startup, keeping the legacy copy until the protected one is verified
- Backup archives (cloud, scheduled, and local safety archives) no longer contain the Metabase administrator password, and archives from earlier versions are sanitized again on restore
- Sensitive local artifacts are gitignored in new and existing projects (applied during `dango init`, `dango upgrade`, and `dango start`), and Dango warns about local backup locations that may predate the protected format without opening, logging, or deleting them
- `.env` backups are created owner-only (`0600`) and covered by `.env*.backup` in `.gitignore`
- A literal secret pasted into a source's `*_env` field is never echoed in `dango doctor`, validation, or MCP results

### Changed

- `local_files` imports through MCP accept `~/` paths and always land in `data/uploads/<source_name>/`; the legacy `csv` source type is steered to `local_files` for new sources (existing `csv` sources keep working)
- MCP marts model names are free-form (`fct_`/`dim_` is a suggestion), and `list_models` labels models by their directory

## [1.0.9] - 2026-09-25

### Fixed

- Docker project identity upgrades now preserve a pre-1.0.8 project's existing Metabase volume even when its containers were previously stopped or Docker Desktop is temporarily unavailable, preventing an accidental empty replacement Metabase instance
- `dango start` now recognizes each project's actual Compose-built Metabase image instead of incorrectly reporting every existing project as a first-time build
- If Docker Compose times out after services have already started, Dango retains those services instead of immediately tearing them down and shows captured Compose output for actionable diagnosis
- Cloud backup and scheduled backup operations now use the project's persisted Compose identity for Metabase volumes and remote lifecycle commands

## [1.0.8] - 2026-09-22

- `dango deploy --byos` now ends with the backup notice: BYOS backups live only on the server and are lost with it, `dango remote backup download --from-server -o ./backup.tar.gz` saves a copy, and secrets are not in backups by default.
### Added

- Telemetry — `dango init` now asks for one-time, anonymous opt-in consent before sending an install ping; declining, running in CI, or setting `DO_NOT_TRACK`/`DANGO_TELEMETRY` skips it silently
- `dango telemetry` command (`status` / `on` / `off`) — control telemetry for Dango, dbt, dlt, and Metabase together with `--all`, or one at a time with `--provider`
- `/settings/telemetry` page — toggle telemetry status from the web UI, matching the CLI command
- MCP server — `dango mcp setup` configures Claude Code, Cursor, or Windsurf to talk to your Dango project; 15 tools cover reading (sources, schema, catalog, lineage, models, SQL, sync history, ad-hoc queries) and making changes (running syncs/transforms/doctor, adding sources/schedules, creating models) through the same functions the CLI itself uses
- `dango init` now generates both `CLAUDE.md` and `AGENTS.md` (identical content) in the project, so Cursor, Windsurf, and other AGENTS.md-aware tools get the same onboarding guidance Claude Code does — not just Claude Code
- `dango validate` now warns when model or column descriptions are missing or left as `# TODO` placeholders
- Deploy output now warns when backups aren't configured for BYOS/self-hosted deploys, with a link to the backup setup docs
- Data Pipeline Health dashboard now shows real sync history, dbt test results, and source counts instead of placeholder queries
- Git guardrail warnings (previously only on `dango remote push`) now also cover model/source/schedule creation — CLI wizards and MCP's mutation tools warn when run on a protected branch
- `dango status` now shows whether an MCP server process is running for the current project, alongside the existing web server, watcher, and Metabase rows
- `dango source inspect-state <name>` — a new read-only command that decodes and displays a source's dlt incremental sync state (the cursor value it's tracking per resource), useful for diagnosing why an incremental sync isn't picking up data you'd expect it to
- `dango docker-audit` — a new diagnostic command that lists every Dango-managed Docker resource on the machine (not just the current project), grouped by real Compose project identity, and classifies each as live, safe to clean, or needing manual attention

### Fixed

- dbt-core 1.10.22 → 1.11.14, dbt-duckdb 1.10.1 → 1.11.0, Metabase v0.59.1 → v0.62.18, Metabase DuckDB JDBC driver 1.5.3.0 → 1.5.4.0
- `dango generate` no longer rewrites every staging model file (and its timestamp) on every sync when nothing actually changed — previously this produced diff noise on every run even with no real schema changes. Manually customized models are also no longer overwritten by default; use the new `--force` flag to regenerate them anyway
- Sync progress: the UI no longer looks like it's stuck for up to ~90 seconds between a sync finishing and dbt starting — a "data loaded, running transforms" update now appears in between
- Metabase: `dango start`'s port pre-flight check now reads the project's configured Metabase/dbt-docs ports instead of always checking 3000/8081
- Metabase: first-run setup now targets the project's configured Metabase port instead of always defaulting to `localhost:3000`
- Metabase: dashboard card attachment fixed — the API endpoint it called was removed as of Metabase 0.47, so cards silently failed to attach while the CLI reported the dashboard as successfully provisioned
- `dango dashboard provision`: no longer hardcodes port 3000 or fails to find the project's DuckDB database in Metabase (name-based lookup never matched the actual connection name)
- MCP's `run_transform` tool now acquires the same DuckDB write lock as every other transform path, preventing warehouse corruption if it runs concurrently with a sync or scheduled job
- Process management: a tracked PID's start time is now verified before signaling it, so a stale PID file can no longer kill an unrelated process that has since reused the same PID
- Telemetry: dlt's telemetry setting now lives in machine-level config alongside dango/dbt/Metabase, instead of the project's own `.dlt/config.toml` — toggling telemetry no longer produces a git diff
- `dango init`: project names containing a dot (e.g. `my.project`) no longer produce a broken dbt project
- Scripts page: per-script execution timeout is now configurable per script instead of a hardcoded 5 minutes
- `dango source add`: selecting MySQL no longer crashes with a validation error and losing all entered configuration
- Scripts page: a script that times out or is killed now correctly shows the output it had already printed, instead of an empty log — a race between two competing reads of the same process output was discarding it
- `dango sync ... --full-refresh` on a merge-based source now actually clears cached incremental sync state, instead of only resetting the destination tables and leaving stale state behind that could prevent a full reload
- Docker project identity: a project's Compose identity is now a stable ID persisted once in `project.yml` at `dango init`, instead of a hash of its filesystem path — moving or renaming a project directory could previously produce a different identity and orphan its existing containers/volumes. Existing projects migrate automatically and losslessly on their next `dango start`/`dango stop`. `dango start`/`dango stop` also now verify a project's identity against Docker's own record of which directory actually created a given container before operating on it, and `dango stop` no longer reports success when containers were left running
- Metabase: the local `/metabase/` proxy could show a blank page (JS assets served as HTML instead of JavaScript) because Metabase's own Site URL setting never matched the path it was actually being served under — now set automatically during setup and on the first sync after upgrading
- Metabase: a second (and later) data source's tables could fail to appear in Metabase without manually clicking "Sync database schema now," even though the sync itself succeeded — the automatic post-sync refresh was polling the wrong readiness signal and could report a re-sync complete before it had actually finished
- Metabase: `dango sync`'s automatic post-Metabase-restart check could report the container ready before it could actually accept a login, causing the schema refresh that depends on that login to silently fail — the readiness check now confirms a real login succeeds, not just that the container is listening
- Metabase: `dango start`'s automatic dashboard restore no longer silently skips projects using the current `metabase/` export directory (it previously only checked for the legacy `dashboards/` path)
- `dango metabase load`'s rollback-on-failure no longer leaves orphaned cards behind in Metabase while reporting "Rollback complete - no changes applied"
- Google Sheets OAuth: `dango source add` no longer fails with `invalid_scope` immediately after completing the browser consent flow, when the very next step (listing sheet names) needed to refresh the just-issued token
- Google OAuth setup instructions (CLI panel and docs) now match Google's current "Google Auth Platform" Console UI (renamed and restructured from the old "OAuth consent screen" flow) instead of describing a UI that no longer exists
- CSV/local-files sources: a file with a value that can't convert to an existing column's type (e.g. text landing in a numeric column) is now rejected with a clear error, instead of being silently skipped while the sync still reports success
- CSV/local-files sources: the same type-mismatch check now also applies when syncing with `--allow-schema-changes`, which previously had no type protection at all
- CSV/local-files sources: a source directory or filename containing an apostrophe no longer breaks loading with a raw database error
- `dango source add`: pasting a long Google Sheets URL into the "Spreadsheet ID or URL" prompt no longer causes the terminal to redraw the line dozens of times
- `dango source add`: pressing Ctrl+C at the "Spreadsheet ID or URL" prompt now cancels cleanly like every other field, instead of showing a bare error message
- `dango source add`: choosing "Skip for now" at the OAuth setup prompt no longer crashes
- Metabase: schema sync triggered by `dango metabase refresh`, `dango model remove`, `dango sync`, and initial cloud onboarding now refreshes Metabase's connection first, so newly-changed tables reliably become visible — previously only 3 of 7 call sites did this
- Metabase: first-run setup no longer fails with "Metabase not ready after 60 seconds" on a slow cold start — readiness now confirms Metabase's own startup-complete log line first, with a realistic (measured, not guessed) timeout as a fallback
- Metabase: `refresh_metabase_connection()`'s post-restart readiness check now uses the same proven log-based signal as first-run setup, with a realistic timeout — previously a fixed 20-second budget was often too short for a real restart, silently skipping the post-sync schema refresh that makes new tables visible in Metabase
- `dango start` no longer kills another project's live server when the configured port is already in use — it now verifies the process is this project's own before stopping it, and shows a clear error if it can't confirm that instead
- `docker-compose.yml` is now regenerated from current config before every `dango start` — previously it was only written once at `dango init`, so changing `metabase_port`/`dbt_docs_port` afterward (including via this project's own suggested port-conflict fix) silently had no effect
- CSV and local-files sources (and a few related write paths) could fail a sync outright if Metabase happened to be querying the database at that exact moment — now retried automatically, and as a last resort Metabase is temporarily stopped to force a write window through rather than giving up
- `dango source add`'s final hint for how to sync a newly added source referenced a `--source` flag that doesn't exist (`dango sync --source my_api`), which errored immediately — the correct syntax, `dango sync my_api`, is used everywhere now (11 sites across 4 files had the same wrong pattern)
- A few error-recovery hints referenced commands that were renamed and never updated — `dango transform` (dbt build failures) is now `dango run`, and `dango restore <path>` (a failed-migration rollback hint) is now `dango backup restore <path>`

### Security

- Metabase: `MetabaseProvisioner` no longer defaults to a guessable admin username/password when none is supplied
- postcss-selector-parser updated 6.1.2 → 6.1.4, resolving Dependabot alert #7

### Changed

- MCP server setup (`dango mcp setup`) now configures Claude Code via its own `claude mcp add --scope local` command instead of writing directly into `~/.claude/settings.json` — the entry is now private to the current project instead of shared machine-wide across every Dango project. Cursor gets a project-scoped, git-committable `.cursor/mcp.json`. Windsurf keeps a machine-wide config (no per-project option exists in Windsurf itself), now with the current project's path included so at least one project is unambiguous. New `dango mcp remove` command reverses whatever `dango mcp setup` configured
- `dango source add --help` and `dango status`'s Metabase row no longer show a stale source count or a hardcoded port — both now read from the live configuration/registry
- `/settings/telemetry` and `dango telemetry status` now state plainly that the dango/dbt/dlt toggles apply machine-wide (shared across every Dango project) while the Metabase toggle applies only to the current project; `dango init` on any project after the first now prints a one-line note when it silently inherits a telemetry decision made elsewhere, instead of staying completely silent
- The first-run telemetry consent prompt no longer defaults to declining if you just press Enter — it keeps asking until you give a real yes/no. It also now states plainly that agreeing enables an ongoing periodic heartbeat, not just a one-time install ping
- `dango model add`/`dango source add` no longer print two separate warnings for the same "you're on a protected branch" condition — only the more complete one remains

## [1.0.7] - 2026-08-27

### Added

- `dango doctor` — credential health check command; shows ✓ OK / ✗ Missing / Expired / Unknown status for all configured sources at a glance
- Model wizard — interactive upstream table selection with CTE scaffold auto-generation; each selected table becomes a named CTE with `{{ ref(...) }}`
- Schedule wizard — weekday preset (Mon–Fri pre-selected) in `dango schedule add`; `dango schedule reload` command to apply config changes without restart
- Service account auth — `dango oauth google_sheets` and `dango oauth google_analytics` now offer a choice between browser OAuth and JSON key file (service account), useful for server deployments
- Script UI history — scheduled script runs now appear in the Scripts page with timestamp, status, and "View Log" link (previously always showed "not run")
- Script failure history — cancelled, timed-out, and pre-launch-failed script runs write history entries so failures are visible in the UI
- Secrets page partial masking — env var values show last 4 characters (`****efgh`) instead of blanket `***`
- Metabase Collection hierarchy — nested collections are now preserved correctly across `dango metabase save` / `dango metabase load` roundtrips
- Column descriptions — default descriptions for columns in 7 high-value sources (Google Ads, GA4, Google Sheets, Stripe, HubSpot, Facebook Ads, BigQuery) visible in the catalog
- Catalog module — catalog data access extracted to `dango/catalog/` for reuse by CLI and future consumers
- Notebook role access — editor role can now open notebooks not created by them
- Scripts cloud sync — scripts and `scripts/requirements.txt` synced to remote server on `dango remote push`; invalid script paths rejected with a clear error

### Fixed

- Scripts page: scheduled runs no longer permanently show "not run" — `.jsonl` history file written after every scheduled execution
- Scripts page: log viewer route (`/scripts/{name}/logs/{run_id}`) no longer 404s on scheduled runs — log files now written to the correct `runs/{run_id}/` path
- Secrets page: duplicate `/settings/variables` page removed; env vars consolidated into `/settings/secrets`; `/settings/variables` now redirects (301) to `/settings/secrets`
- DuckDB lock conflicts on local: syncs now retry up to 5 times with 10s backoff when Metabase holds the DuckDB connection (previously failed immediately)
- Schedule reload: source-list changes are now detected and applied; previously `dango schedule reload` only compared cron triggers, silently ignoring added/removed sources
- Google Sheets: empty range no longer silently bypasses empty-replace protection — raises a clear error instead of yielding no rows
- Service account validation: no longer returns `valid=True` when `google-auth` is not installed
- Model wizard: duplicate CTE alias no longer generated when two upstream table names collide twice (e.g. `stg_stripe_customers` + `stg_hubspot_customers` both mapping to `customers`)
- Sort/filter UI: broken on Schedules, Scripts, and Catalog pages after JS refactor — missing `app.js` script tag added to all three templates
- `InquirerPy` added to declared package dependencies — `dango oauth google_sheets` / `dango oauth google_analytics` no longer crash with `No module named 'InquirerPy'` on fresh installs

### Security

- PostCSS updated 8.5.10 → 8.5.26, resolving three Dependabot alerts for path traversal via `sourceMappingURL` in CSS comments (build-time only; not exploitable at runtime)

## [1.0.6] - 2026-08-19

### Added

- Script scheduling — cron-based scheduling for Python scripts in `scripts/` via `dango schedule add` (Script type)
- Scripts tab in web UI — list, run, cancel, and view logs for scripts; Scripts positioned before Schedules in nav
- dbt seed command — `dango transform seed` runs dbt seeds; seed tables appear in catalog with row counts and profiling
- Python 3.13 support
- Schedule-aware staleness detection — sources with a schedule show yellow "Stale" badge when last sync exceeds 2× the schedule interval; unscheduled sources always show "Synced"
- Per-table empty-replace protection — multi-resource dlt sources block syncs that would truncate individual tables with existing data
- Source row counts on Sources page
- Model row counts in catalog list API
- Seed profiling in catalog alongside dbt models
- Configurable backup retention, secrets exclusion from backups, and post-restore guidance
- Backup guards, CLI additions, and download/verify commands
- Activity log deduplication and sync history gap prevention (history written on lock timeout, exception, and poll timeout)
- `dlt` upgraded from 1.24.0 to 1.28.1

### Fixed

- Sources page: `dlt_native` sources crash with 500 when `incremental` capability is `null` — now shows correct sync mode label
- Sources page: `@dlt.source` decorated custom sources crash during import inspection — fixed by registering module in `sys.modules` before `exec_module()`
- Sources page: custom `dlt_native` sources in `custom_sources/` auto-discovered without manual config
- Sources page: "Incremental" label derived from actual write_disposition in DuckDB, not registry default
- Sources page: columns consistently aligned; Sync button repositioned as primary action
- Sources page: filter input now visible with border and padding; placeholder indicates filter scope
- Models page: "Run" button overwrote Schema column with "●Running" — fixed by targeting column via `data-column` attribute instead of `nth-child`
- Models page: "Last Run" column now sortable
- Schedules page: "Enabled" column now sortable
- Schedules page: schedule execution history error messages now visible when expanding failed rows
- Schedules page/Scripts page: filter inputs now visible and functional
- Catalog: tab navigation frozen when `sourceFilter` active — tab clicks now clear filter and update URL
- Catalog: 📖 dbt docs link opens in new tab instead of navigating in-place
- Catalog: default name-ascending sort on initial load
- Activity log: source column readable for coalesced dbt runs (bullet list instead of comma-joined)
- Notebooks: startup hang fixed; admin restart shows warning modal; background startup exceptions now logged
- Scheduled sync toast: "Unknown sync completed" replaced with correct source name
- DbtLock scope narrowed to write phase only — long-running API extract no longer blocks concurrent syncs
- DbtLock unlink race condition fixed — lock file no longer deleted while held by another process
- Metabase kept running during sync extract phase; stop/start narrowed to CLI sync and initial deploy only
- Scheduled sync lock timeout aligned with direct sync (60s → 300s)
- `run_with_resilience()` wired into all scheduled sync and dbt jobs (retry, backoff, timeout)
- Full refresh on merge/append sources: schema dropped before pipeline state for a true reload
- Double scrollbar on table pages fixed (`overflow-y: clip` on scroll container)
- Stale Tailwind CSS rebuilt — filter inputs and other utilities now render correctly
- Default name-ascending sort on Schedules, Scripts, and Catalog pages on first load
- Empty-replace protection: underscore-prefixed source name schema resolved via `pipeline.dataset_name`
- stdlib logger kwargs crash on `/api/sources` endpoint fixed
- DuckDB 1.5.2 → 1.5.4, Metabase JDBC driver 1.5.1.0 → 1.5.3.0, dbt-core 1.10.20 → 1.10.22, FastAPI unpinned

## [1.0.5] - 2026-06-25

### Added

- Sync queue — concurrent syncs wait instead of failing with "Lock unavailable," with queued status in the web UI (F-1)
- WebSocket sync phase events — UI shows "Processing..." during post-sync hooks instead of "Syncing..." (P1-2)
- Structured logging wired up — JSON logs to `.dango/logs/dango.log` with daily rotation, gzip compression, and `dango_version` field in every entry
- `dango_version` field in activity log, audit log, and sync subprocess headers
- Schedules page: sources displayed as alphabetically sorted bullet list instead of comma-separated text
- OAuth timeout with 120s limit, retry option, and provider-specific troubleshooting (Google Cloud Console checklist)
- Quality gate automated tests (`test_quality_gate.py`) — verifies version consistency across API responses, logging, and sync subprocesses
- Shared `timeAgoIso()` frontend utility in `static/js/utils.js`

### Fixed

- OAuth credentials saved only after token exchange succeeds, not before entry (P2-3)
- Cross-project port kill — `dango stop` scoped to current project via CWD verification, Docker containers filtered by compose project label (P0-3)
- Staging models generate explicit column lists instead of `SELECT *`, exclude `_dlt_*` and `_dango_*` internal columns, cast GA4 date columns from TIMESTAMPTZ to DATE (P7-2)
- Console log level set to WARNING — no more structlog INFO spam in terminal during sync
- Presidio CARDINAL, PRODUCT, MONEY entity warnings suppressed
- `dango source list` shows full source names without truncation
- Timestamp display unified across Sources and Schedules pages (relative < 24h, day+time < 7d, month+day beyond)
- Sync log filenames include source name and timestamp (was `sync_<uuid>.log`)
- Notebook startup waits indefinitely for marimo to respond (removed 10-second timeout that redirected to unready server)
- `configure_logging()` default `log_dir` respects `DANGO_PROJECT_ROOT` env var instead of CWD
- FastAPI version field uses `dango.__version__` instead of hardcoded `"0.1.0"`
- `DANGO_LOG_LEVEL=ERROR` scoped to CI workflow only, not global docs — prevents tests from silently breaking when env var is set
- `_is_marimo_responding()` no longer called twice in `start_marimo()` — removed redundant early-exit guard

### Removed

- `--source` flag from `dango sync` — use positional arg: `dango sync <name>`
- `--merge-queue` references from CLAUDE.md (not available in this environment)
- Duplicate `sync_started` event emission

## [1.0.4] - 2026-06-15

### Added

- Global sync status indicator in UI header — shows "Syncing N source(s)" on all pages (F-5)
- Activity log entries for CSV uploads, CSV deletes, and manual schedule triggers (P4-2)
- "View in Metabase" link in catalog table detail (P8-1)
- Empty sync protection — replace-mode syncs that return 0 rows when previous data existed now fail and preserve existing data instead of silently wiping it (P1-4)
- `--allow-empty-replace` hidden CLI flag to override empty sync protection when intentional
- Pytest session logging with timestamps and worktree IDs for crash diagnosis (P0-8)

### Fixed

- OAuth wizard: success message only shown after actual auth tokens obtained, not just client credentials (P2-2)
- OAuth wizard: warns and asks before continuing setup after failed/skipped OAuth (P2-4)
- OAuth wizard: "No" to continue exits cleanly instead of looping (P2-6)
- OAuth wizard: non-GA4 sources use YYYY-MM-DD format for start_date (P2-7)
- OAuth wizard: end-of-wizard block only shows incomplete steps (P8-3)
- OAuth port released after Ctrl+C — second attempt no longer fails with "port in use" (P2-1)
- Orphaned file watcher processes detected and killed on `dango start` and `dango stop` (P0-1)
- Metabase error messages show actual Docker volume name instead of placeholder (P0-2)
- Stale DbtLock from crashed processes auto-recovered on startup (P1-1)
- Geo targets seed auto-provisioned for existing Google Ads projects on sync (P3-1)
- GA4 date columns cast from TIMESTAMPTZ to DATE in staging models (P7-1)
- Empty dlt staging schemas (`raw_*_staging`) dropped from DuckDB after successful sync (P7-3)
- Schema drift banner Accept button restyled for visibility, CLI hint added (P8-2)
- Installer help text: removed outdated "(CSV or Stripe)" from `dango source add` (P6-4)
- Scheduled syncs no longer crash with "Bad file descriptor" after launching terminal closes (P0-9)
- `create_app()` no longer sets project_root from CWD at import time — prevents `.dango/` directories leaking into worktrees during pytest (P0-6)
- Audit log path no longer creates `.dango/logs/` in non-project directories (P0-6)
- `test_cli_start_guardrails` no longer kills real running services during pytest (P0-7)
- XSS fix: escape source name in drift banner onclick handler

### Removed

- SIGTERM signal handler from web/app.py — added in 1.0.3 for diagnostics, investigation concluded, no longer needed (P0-5)

### Changed

- Full refresh no longer drops the raw schema before loading — dlt's `write_disposition="replace"` handles table replacement. If an upstream API changes column types, the sync will fail with an error instead of silently recreating. Recovery: `dango db clean --source <name>` + re-sync.
- Pin `fastapi<0.137` — 0.137.0 changes `app.routes` internals, breaking route introspection tests

## [1.0.3] - 2026-06-11

### Added

- Activity log category field (`core` vs `auxiliary`) with UI filter dropdown on logs page
- Subprocess stderr captured to `.dango/logs/sync_*.log` files (was discarded to `/dev/null`)
- Scheduler now writes start/complete/fail/timeout/cancel events to activity log
- "Stale" status badge (yellow) on models page when upstream source sync fails
- Stale sync status files and old sync logs (>7 days) cleaned on server startup
- SIGTERM signal handler logs shutdown events to activity log for crash diagnostics

### Fixed

- "undefined synced successfully" toast when scheduled sync broadcasts missing source name
- Phantom toast notifications on server restart from stale sync status files
- Subprocess crashes now recorded in activity log and sync history (were silent)
- Source failure now cascades to mark downstream dbt models as stale
- Stale status does not overwrite error status on models (error is more severe)
- HTTP connection pooling for Metabase proxy, health checks, and Metabase API (prevents TCP port exhaustion from per-request connections)

## [1.0.2] - 2026-06-09

### Fixed

- `dango start` health check: use `/api/health` (public) instead of `/api/status` (requires auth) — eliminates 180s startup wait
- Staging schema test dedup: clean up duplicate `not_null` tests where both plain and configured (`severity: warn`) versions coexist — fixes dbt compilation error
- Schema drift CLI: add `dango governance accept <source>` remediation hint when breaking drift is detected
- Sources page: fix false "dbt is paused" label — dbt is not actually paused for drift
- Catalog API: add `last_run` and `status` from `dbt_model_status.json` so intermediate/marts models show "Last Updated" in the catalog
- Schema manager: generate default descriptions for new intermediate/marts models instead of empty strings

## [1.0.1] - 2026-06-08

### Fixed

- Duplicate `not_null` dbt tests causing compilation error on sync
- `dango start` timeout waiting for web UI (auth middleware blocking health check)
- Web UI display fixes (sources table count, catalog seed labels, logs filter naming)
- Cloud, health, governance, Metabase, and startup UX fixes
- Windows compatibility fixes for local code paths
- Review feedback: consistent API fields, type hints, async I/O

## [1.0.0] - 2026-06-07

### Added

#### Complete Data Platform

- Pre-configured stack: dlt (ingestion) + DuckDB (warehouse) + dbt (transformation) + Metabase (visualization) + Marimo (notebooks)
- One-command install and setup (`pip install getdango && dango init && dango start`)
- 33 data sources across 9 categories (Stripe, Google Sheets, Google Analytics, HubSpot, Salesforce, PostgreSQL, CSV, REST APIs, and more)
- Auto-generated dbt staging models from ingested sources
- Web dashboard for monitoring syncs, browsing data, and managing sources
- Metabase integration with auto-configured connections and schema sync
- DuckDB single-writer serialization for safe concurrent access

#### Authentication & Security

- User authentication with bcrypt password hashing and strength validation
- Role-based access control (admin, editor, viewer) with 29 granular permissions
- Two-factor authentication (TOTP) with QR code setup and recovery codes
- API key authentication for programmatic access (`dango_ak_*` prefix)
- Brute-force protection with account lockout (5 attempts / 15-minute window)
- Audit logging with 22 event types (login, logout, user CRUD, role changes, etc.)
- OAuth social login (Google, GitHub) with automatic account linking
- Session management with configurable idle and absolute timeouts
- CSRF protection on all state-mutating endpoints
- Invite-based user onboarding with expiring tokens
- First-login password change enforcement

#### Cloud Deployment

- One-command DigitalOcean provisioning (`dango deploy`)
- Bring Your Own Server support (`dango deploy --byos`) for any cloud provider
- Auto-TLS via Caddy with Let's Encrypt
- SSH key-based access (Ed25519) with trust-on-first-use validation
- IP allowlisting and firewall management (DO firewall + UFW for BYOS)
- Push-based deployment model with deploy lock and deployment journal
- Pre-deploy backups with rollback support
- Scheduled backups to DigitalOcean Spaces (S3-compatible)
- Remote server management (`dango remote status/logs/ssh/query`)
- Remote environment variable management (`dango remote env set/get/list/delete`)
- Domain management with DNS validation and auto-HTTPS
- In-place droplet resize and server migration
- Remote Dango version upgrade (`dango remote upgrade`)
- Git guardrails with branch and dirty-state checks before deploy

#### Data Catalog & Governance

- Interactive data catalog with column profiling and full-text search
- Schema drift detection with breaking-change protection and admin acceptance workflow
- PII scanning with Presidio and spaCy (targeted entity types for low false positives)
- Column-level data lineage visualization
- Impact analysis for downstream models
- PII override management for false positive suppression
- Drift and PII webhook notifications

#### Scheduling & Monitoring

- Cron-based scheduling with APScheduler and human-readable presets
- Schedule types: Sync + Transform, Sync Only, Transform Only
- Automatic retry with exponential backoff and configurable timeouts
- Thread-kill timeout enforcement with cancellation support
- Webhook notifications for sync results, schema drift, and PII detection
- Slack Block Kit message formatting
- SQL-based metric monitoring with trend detection (linear regression)
- Drill-down analysis with top contributor ranking
- Pre-built monitor templates for common sources
- Execution history tracking with 90-day retention

#### Notebooks

- Marimo notebook integration with headless server management
- Three starter templates (explore, quality, blank)
- DuckDB snapshot isolation for concurrent sync and notebook use
- File-level notebook locking with heartbeat refresh
- Idle auto-shutdown for notebook server
- HTTP and WebSocket reverse proxy to Marimo

#### Developer Experience

- 50+ CLI commands organized into logical groups
- Branch-based dbt development (`dango dev`) with isolated copy of production database
- Project validation (`dango validate`) for config, sources, dbt, and credentials
- Config validation for CI (`dango config validate`)
- File watcher for auto-syncing on local file changes
- CSV upload via web UI with schema mismatch detection
- Database health checks with disk usage breakdown
- Log rotation with gzip compression and configurable retention
- `dango cleanup` for removing old logs, dbt artifacts, and cache
- dbt snapshot support (`dango snapshot add/list/run`) for SCD Type 2 change tracking
- DuckDB snapshot management (`dango snapshot db`)
- Database migration framework (`dango migrate status/run`)
- Local Dango version upgrade (`dango upgrade`)

### Changed

- Complete rewrite from v0.1.x (not backwards compatible)

### Migration from v0.1.x

- v1.0.0 requires a new project. Run `dango init` to get started.
- Back up any v0.1.x data before upgrading.
- See [docs.getdango.dev](https://docs.getdango.dev) for the migration guide.

## [0.1.0] - 2025-12-17

### Added
- **MVP Release** - First stable release for early adopters
- **Google Ads** - Full OAuth support (tested and working)

### Changed
- Install scripts now available at `getdango.dev/install.sh` (shorter URL)
- Windows support fully tested and documented

### Notes
This is the v0.1.0 MVP release marking Dango as ready for early adopters. All OAuth sources (Google Sheets, GA4, Facebook Ads, Google Ads) are production-ready.

## [0.0.5] - 2025-12-08

### Added
- **Unreferenced Custom Sources Warning**
  - Detects Python files in `custom_sources/` not referenced in `sources.yml`
  - Shows actionable warning in `dango sync`, `dango validate`, and `dango source list`
  - Includes example configuration snippet to help users fix the issue
- **Dry Run Mode for Sync**
  - `dango sync --dry-run` shows what would be synced without executing
- **`__init__.py` in custom_sources/**
  - `dango init` now creates `__init__.py` for proper Python imports

### Fixed
- **Database validation check** now correctly counts tables across all schemas (not just `main`)
- **Model validation count** now shows accurate count instead of "unknown number of"
- **Skip message in sync** now correctly categorizes reasons:
  - "user-customized" for models where marker was removed
  - "tables pending" for tables not yet synced

## [0.0.4] - 2025-12-06

### Fixed
- Fixed version string mismatch between `pyproject.toml` and `__init__.py`

### Changed
- Install scripts now use PyPI (`pip install getdango`) instead of git tags

## [0.0.3] - 2025-12-05

### Added
- **OAuth Authentication**
  - Google Sheets OAuth with browser-based flow
  - Google Analytics (GA4) OAuth with browser-based flow
  - Facebook Ads OAuth with long-lived token support (60-day expiry)
  - `dango oauth <provider>` commands for all OAuth sources
  - Inline OAuth prompts during `dango source add` wizard

- **OAuth Token Management**
  - Token expiry tracking and validation
  - Pre-sync expiry warnings (7 days before expiration)
  - Expired token blocking with clear re-auth instructions
  - Facebook token auto-extend for still-valid tokens

- **Pre-flight Validation**
  - OAuth credential validation in `dango validate`
  - Shows pass/warn/fail status for each OAuth source

- **dlt_native Source Type**
  - Support for ANY dlt source via `type: dlt_native`
  - Custom source support from `custom_sources/` directory
  - Full dlt configuration control via `sources.yml`

### Changed
- Shopify support deferred (awaiting upstream dlt updates)
- Google Ads deferred to future release

### Notes
This release adds OAuth support for Google and Facebook data sources, enabling users to connect to Google Sheets, Google Analytics (GA4), and Facebook Ads with browser-based authentication flows.

## [0.0.2] - 2025-11-21

### Added
- **Bootstrap Installer Improvements**
  - Interactive installation mode selection (global vs virtual environment)
  - Custom virtual environment location support
  - Global installation with automatic PATH configuration on all platforms
  - Conflict detection for existing global installations
  - Comprehensive error handling and validation messages
  - PowerShell execution policy auto-detection and fix for Windows
  - PATH refresh in current PowerShell session for immediate use
  - Better shell detection using `$SHELL` variable on Unix systems

- **Windows Platform Support**
  - Complete Windows compatibility throughout the codebase
  - Platform-specific service health checks (HTTP on Windows, Docker on Mac/Linux)
  - Cross-platform file locking (msvcrt on Windows, fcntl on Unix)
  - DuckDB connection retry logic to handle Windows file locking
  - UTF-8 encoding for all file operations to prevent encoding errors

- **Documentation**
  - Complete Windows installation instructions with prerequisites
  - Expanded Python version requirements (3.10-3.12) with installation guides
  - Comprehensive troubleshooting section for both platforms
  - Platform-specific uninstall instructions
  - Enhanced PATH configuration guidance

### Fixed
- **Windows Compatibility**
  - UTF-8 encoding errors in file read/write operations
  - DuckDB file locking by Windows Explorer (dllhost.exe)
  - Docker Desktop performance issues with timeout handling
  - Service health check timeouts (switched to HTTP-based checks on Windows)
  - Frontend timeout handling (5s → 15s for slower Windows operations)
  - Cross-platform hostname detection (replaced Unix-only `os.uname()`)

- **Installer**
  - PATH not updating in current PowerShell session
  - Better Python version detection across all platforms (3.10-3.12 only)
  - User bin path detection on macOS/Linux for global installs
  - Removed direnv dependency to simplify installation UX
  - Fixed success message to acknowledge when venv is already activated

- **Service Management**
  - dbt-docs health check port correction (8080 → 8081)
  - Docker service status detection performance on Windows
  - Async parallel service status checks to improve performance

### Changed
- **Python Support**: Restricted to Python 3.10-3.12 (3.13+ not yet supported due to dependency compatibility, specifically DuckDB binary wheels)
- **Installer UX**: Softer messaging, clearer prompts, better validation and error messages
- **Documentation**: Restructured README with clear platform-specific sections

### Technical Details
- Modified files: 10 core files
- Total changes: +1,490 additions, -357 deletions
- Platform-specific code paths for Windows vs Mac/Linux
- HTTP-based health checks 10x faster than Docker commands on Windows

### Notes
This release focuses on Windows compatibility and installer improvements. All platforms now fully supported with optimized performance characteristics for each OS.

## [0.0.1] - 2025-11-14

### Added
- Initial pre-MVP preview release
- CLI framework with 9 core commands
- CSV and Stripe data source integration (fully tested)
- dbt auto-generation for staging models
- Web UI with FastAPI backend and live monitoring
- Metabase integration with auto-setup
- File watcher with auto-triggers for CSV and dbt changes
- Interactive wizards for project setup and source configuration
- DuckDB as embedded analytics database
- Docker Compose orchestration for services

### Core Commands
- `dango init` - Initialize new project with interactive wizard
- `dango source add/list/remove` - Manage data sources
- `dango sync` - Load data from sources with auto-dbt generation
- `dango start/stop/status` - Service management
- `dango run` - Run dbt transformations
- `dango model add` - Create intermediate/marts models with wizard
- `dango dashboard export/import` - Dashboard version control
- `dango validate` - Comprehensive project validation
- `dango config` - Configuration management

### Known Limitations
- **Only CSV and Stripe sources tested** in v0.0.1
- Other dlt sources available but not verified

### Notes
This is a **preview release** for early feedback. Not recommended for production use.

[1.0.0]: https://github.com/getdango/dango/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/getdango/dango/compare/v0.0.5...v0.1.0
[0.0.5]: https://github.com/getdango/dango/compare/v0.0.4...v0.0.5
[0.0.4]: https://github.com/getdango/dango/compare/v0.0.3...v0.0.4
[0.0.3]: https://github.com/getdango/dango/compare/v0.0.2...v0.0.3
[0.0.2]: https://github.com/getdango/dango/compare/v0.0.1...v0.0.2
[0.0.1]: https://github.com/getdango/dango/releases/tag/v0.0.1
