# IOTA Hub CLI guide

Use `iota-hub` to submit observations, manage drafts and download files from
IOTA Hub. Run `iota-hub guide` to read this guide in your terminal.

## Install

Requires Python 3.10 or newer on Windows, macOS or Linux.

Install with uv:

    uv tool install iota-hub

Or with pipx:

    pipx install iota-hub

To run a command without installing the tool, use `uvx iota-hub`, for example:

    uvx iota-hub --version

To upgrade to the latest release with uv:

    uv tool upgrade iota-hub

With pipx:

    pipx upgrade iota-hub

With uvx, ask for the latest release, since uvx can otherwise reuse a cached
older version:

    uvx iota-hub@latest --version

## Authenticate

Create an [API key](https://iota-hub.com/developers/keys), then run:

    iota-hub auth login

Paste your key at the hidden prompt. The CLI checks the key and saves it for
future commands.

    iota-hub auth status    # Show your settings and check the key
    iota-hub auth logout    # Remove the saved key and settings

For automation, set the `IOTA_HUB_API_KEY` environment variable instead.

## Submit an observation

Keep each observation's files in a separate folder, then run:

    iota-hub submit path/to/folder

Or run `iota-hub submit` from inside the folder.

The command uploads your files, runs the observer checks and submits the
observation when it is ready. If something needs attention, it leaves a
draft for you to finish in the CLI or web app.

| Option | Effect |
| ------ | ------ |
| `--draft` | Upload and run checks, but leave the observation as a draft. |
| `--dry-run` | Preview the files and API address without uploading anything. |
| `--no-wait` | Return the draft ID after uploading and starting checks. The command does not wait or submit. |
| `--timeout 900` | Set the wait for checks to 900 seconds. The default is 600. Request time is additional. |

### Which file goes where

The CLI selects files by their extensions and filenames:

| File | Filename requirements | Required |
| ---- | --------------------- | -------- |
| Report | One `.xlsx`, `.xls` or `.json` file | Yes |
| Light curve | One `.csv` file | For POS/UNSURE |
| Log | One `.txt` file with `log` in its name | For POS/UNSURE |
| VizieR data | One `.dat` file | No |
| Aperture record | One `.lc` or `.pymovie` file | No |

If more than one file matches, specify which one to use:

    iota-hub submit --lightcurve observation.csv

Use `--report`, `--lightcurve`, `--log`, `--vizier` or `--aperture-record`
followed by the file path. A relative path is relative to your current
directory, not to the observation folder. The CLI reports these problems
before uploading.

When you choose a file this way, the folder's other candidates for that slot
are not uploaded; the output lists them as not uploaded. To upload one of them
as an attachment anyway, add `--attach PATH`.

Negative (NEG) observations do not need a light curve or log. The CLI stops
before uploading if the folder has no report. If a POS or UNSURE observation is
missing its light curve or log, you get a draft that lists what it still needs.

Submit each station's observation from a separate folder. The CLI cannot split
a folder containing files for multiple stations.

### File names

The Hub expects each file to be named
`YYYYMMDD_<number>_<Name>_<LastName>[_<N>]_<POS|NEG|UNS>` plus its suffix:
`.xlsx` or `.xls` for the report, `.csv` for the light curve,
`.pyote_log.txt` for a PyOTE log, and `.pymovie` or `.lc` for the aperture
record. For example:

    20260926_33777_1999_RM158_Observer_POS.xlsx
    20260926_33777_1999_RM158_Observer_POS.csv
    20260926_33777_1999_RM158_Observer_POS.pyote_log.txt

Write a provisional designation with an underscore (`1999_RM158`) and use
`UNS` for an unsure result. If you observed from several stations, put the
station number after your last name, not after the result:
`20260926_33777_1999_RM158_Observer_2_POS.xlsx`.

The CLI selects files whatever their names. A name that is only incomplete or
has extra text is not a problem: the Hub keeps it on the draft and gives the
file its standard name after submission.

A "File names" finding (check 13) means a file may be the wrong one: its name,
or the recording the light curve was made from, points to another asteroid,
date, observer, station or result. Upload the right file with
`drafts files add`, or, if it is the right one, dismiss the finding with a
note. On a draft created by the CLI, this finding does not block submission:
it is shown labelled `does not block submission`, and the draft can still be
ready and submitted.

Other files in the folder are uploaded as attachments. You can include up to
25 attachments, each up to 50 MB. Executables and scripts are not allowed.
Use `--no-attachments` to exclude these extra files, or `--attach PATH` to add
an attachment explicitly (a relative `--attach` path is also relative to your
current directory). Files whose names start with a dot, files in
subfolders and symbolic links are excluded from automatic selection; skipped
links are listed as not uploaded.

## Read the result

The command prints an outcome:

| Outcome | Meaning |
| ------- | ------- |
| `submitted` | The observation has been submitted. |
| `ready` | The draft is ready to submit. You used `--draft` to keep it as a draft. |
| `needs_attention` | The draft has problems reported by the checks, missing information or a failed check run. |
| `draft` | You used `--no-wait`. Files are uploaded, but the command has not waited for checks. |

For an unfinished draft, the output includes a web link and commands for the
next steps. Conflicts with existing event files must be resolved in the web app.

### Skipped checks and the OWC link

Checks that could not run appear as warnings. They do not prevent submission
of a draft created by the CLI. On a draft created in the web app, a check that
failed with an error also has an open finding: dismiss it before submitting, or
`drafts submit` fails with `open_findings` (exit code `4`).

For example, check 12 ("Near predicted time") needs a link to the Occult
Watcher Cloud (OWC) event.

If the Hub cannot select an OWC event automatically, use one of these commands:

    iota-hub drafts owc <id> --pick <owc_event_id>  # Select a suggested event
    iota-hub drafts owc <id> --link <url-or-id>    # Link another OWC event
    iota-hub drafts owc <id> --none                # Continue without a link

## Fix and resubmit

List your drafts and inspect one using its observation ID:

    iota-hub drafts list
    iota-hub drafts show <id>

Replace a file or add an attachment:

    iota-hub drafts files add <id> lightcurve <path>
    iota-hub drafts files add <id> attachment <path>

Replacing a file in a draft automatically runs the checks again. To remove a
file:

    iota-hub drafts files rm <id> vizier --yes
    iota-hub drafts files rm <id> attachment <attachment_id> --yes

`--yes` confirms the removal; without it, the CLI asks on a terminal and
refuses (`confirmation_required`) when input is not a terminal.

If a finding is acceptable, dismiss it with an explanation. You can undo the
dismissal later:

    iota-hub drafts dismiss <id> <fingerprint> --note "why this is acceptable"
    iota-hub drafts dismiss <id> <fingerprint> --undo

Each finding has an identifier called a `fingerprint`, shown by `drafts show` (labeled `ID` on a terminal). Missing required files
or information must be supplied before submission.

Other draft commands:

| Command | Action |
| ------- | ------ |
| `iota-hub drafts confirm-asteroid <id>` | Confirm that the asteroid designation was entered correctly when no number was given. |
| `iota-hub drafts comment <id> "text"` | Set a comment for the reviewer. `--clear` removes it. |
| `iota-hub drafts owc-comment <id> "text"` | Set the remark shown publicly beside your report on OWC (at most 44 characters). `--clear` removes it. |
| `iota-hub drafts owc-signup <id> --pick <ref>` | If you signed up several stations on OWC, name the one this draft is for, using its `ref` in OWC's station list. `--none` means none of them; `--clear` removes the choice. |
| `iota-hub drafts check <id>` | Run checks and wait for the results. |
| `iota-hub drafts submit <id>` | Submit a ready draft. |
| `iota-hub drafts delete <id> --yes` | Delete an unsubmitted draft. |

If a comment starts with a dash, put `--` before it:

    iota-hub drafts owc-comment <id> -- "-5C and windy"

`drafts submit <id>` also succeeds if that observation is already submitted.

## Check for an existing observation

Before repeating a submission, check whether you already have a matching
draft or submitted observation:

    iota-hub observations check --asteroid-id 9721 --asteroid-name Doty --star-id 123456 --date 2018-03-05

Take the values from the report. The example matches the Doty example report,
whose star is `TYC 123456`:

- `--date` is the observation's UTC date, `YYYY-MM-DD`.
- `--asteroid-name` and `--star-id` must match the report as it spells them;
  case and repeated spaces are ignored. Write `1999 RM158`, not `1999RM158`.
- Add `--star-catalog TYC` or `--station 2` when needed to identify the
  observation. If the report's file name carries a station number
  (`..._Observer_2_POS.xlsx` or `..._POS-2.xlsx`), the Hub stores it: pass
  `--station 2`, or the lookup does not match.
- The Hub looks up the event only when you give `--asteroid-id`. Without it,
  a `none` result only means you have no matching draft or observation.

The result tells you whether your observation was found. If several match,
the newest is returned. Use the returned ID to continue the draft or update
the submission. If none was found, the result indicates whether a matching
event exists in the Hub.

## Update a submitted observation

Use the same file command to replace a submitted file:

    iota-hub drafts files add <id> lightcurve <path>

The observation's status changes to `amended`. If you replace the report,
it must still describe the same observation. Otherwise, the API rejects it
with `identity_changed` (exit code `2`). Uploading the current file again, with
the same name and contents, succeeds and changes nothing.

You can remove attachments you uploaded. Removing one added by a reviewer or
coordinator, or a main observation file, fails with `forbidden` (exit code `3`).

Once the event enters review, you can no longer change its files
(`already_processed`, exit code `1`). The observation's `status` is then
`locked`, so `observations show <id>` tells you before you upload. Contact a
coordinator if a correction is needed.

Replacing a file in a submitted observation runs the observer checks again,
but their results appear only on the observation's page on IOTA Hub, not in
the CLI.

## Read observations and download files

    iota-hub observations list --submission-status draft
    iota-hub observations show <id>
    iota-hub events list --date-from 2024-01-01 --date-to 2024-12-31
    iota-hub events show <id>
    iota-hub files download observation <id> -o ./downloads
    iota-hub files download event <id> --slot occelmnt -o ./downloads

Use `--help` on a command to see its filters and options.
`observations list` and `events list` return one page of results. Add `--all` to retrieve every page.

If a file being downloaded already exists, the command stops with
`file_exists` (exit code `1`) before downloading anything. Add `--force` to
overwrite existing files.
Without reviewer access, an event's file list is empty until the event is `COMPLETE`.

## Automation and agents

Add `--json` to get results as JSON on stdout. Errors are written as JSON to
stderr, with a `code`, `message`, `hint`, `details` and `exit_code`. Use the
error code in scripts, since message wording can change.

A `submit` that ends with `needs_attention` exits `4` but is a result, not an
error: the full JSON result is on stdout, and stderr holds the buffered
progress lines, not an error document.

The two `uploads` shapes differ. `submit --dry-run --json` lists
`uploads` as `[{slot, filename, path, size}]` (and `attachments` as
`[{filename, path, size}]`). `submit --json` returns `uploads` as
`{slot: filename}` and `attachments` as a list of filenames.

`auth status` exits `0` even when the key check fails, because it reports a
status. Scripts must read the reported check: the `Check` line, or `check` in
`auth status --json` (`valid` or the API's error code).

| Exit code | Meaning |
| --------- | ------- |
| `0` | Success |
| `1` | General error, including `already_processed`, local configuration problems (`invalid_config`) and existing download files (`file_exists`) |
| `2` | Invalid arguments or files, including ones the server rejects (`validation_error`), or `identity_changed` |
| `3` | Authentication or permission error |
| `4` | `submit` or `drafts submit` found the draft needs attention or not ready, or a wait timed out |
| `5` | Rate limit reached |
| `130` | Interrupted with Ctrl-C outside a prompt |

An interrupted run has no result to report, so it writes no JSON error. Check
for exit code `130` before parsing stderr as JSON. An interrupted `submit` may
leave a draft without naming it; run `iota-hub drafts list` before submitting
again. A Ctrl-C in the first moments of startup ends the process by signal
instead (a shell still reports `130`; Python's `subprocess` reports `-2`), so
treat that the same as `130`.

A successful `observations check` lookup exits with `0` even when nothing
matches. Read its JSON `found` field to distinguish the results:

| `found` | Meaning |
| ------- | ------- |
| `observation` | A matching draft or submission belongs to you. |
| `event` | No matching observation belongs to you, but a matching event exists. |
| `none` | Neither was found. |

The CLI retries temporary failures automatically and verifies file uploads.
Avoid rerunning an entire submission, which can create another draft. Check for
an existing observation before starting again.

Commands do not prompt when input is redirected or piped. Pass `--yes` to
confirm file removal or draft deletion in scripts; without it they fail with
`confirmation_required`. Output has no color when
piped or when using `--json`.

Agent instructions are available in
[SKILL.md](https://github.com/skycarl/iota-hub-python/blob/main/SKILL.md).

## Errors

Errors include a code and, when available, instructions for fixing the problem.
Common examples:

| Code | What to do |
| ---- | ---------- |
| `ambiguous_files` | Specify which file to use with the relevant file option. For attachments with the same filename, rename one. |
| `missing_files` | Add the report to the folder or correct the file path. |
| `invalid_extension` | Use a supported file type. |
| `not_a_directory` | Pass the path to a folder. |
| `not_writable` | Fix the permissions on the named path, or choose another. |
| `unknown_profile` | Check the profile name or create it with `auth login`. |
| `usage_error` | Check the command's `--help`. |
| `timeout` | Checks have not finished. Use `drafts show <id>` to check progress. |
| `unexpected_error` | Run the command again. If it fails the same way, report it with the command you ran. |

API error codes are listed in the
[API reference](https://iota-hub.com/developers/reference).

## Profiles

Use a named profile to save a key and API address together:

    iota-hub auth login --profile <name> --base-url <API base URL>
    iota-hub observations list --profile <name>

Every command, `auth login` and `auth logout` included, uses `--profile`, then
`IOTA_HUB_PROFILE`, then the config file's `default_profile` (the first profile
you saved), then `default`. Both auth commands print the profile they used. If
that profile already holds a key, `auth login` asks first on a terminal (`--yes`
skips the question); with a piped key, it replaces the key and says so. Logging
out of the default profile does not pick another: `auth logout` lists what remains,
and commands that name no profile use one named `default`, or else report that no
key is configured.

Command-line settings take precedence over environment variables, followed by
saved settings and defaults. A saved key stays with the API address saved
beside it:

- With a profile's key, `--base-url` or `IOTA_HUB_BASE_URL` must match the
  profile's address, or the command fails with `invalid_config`. To use
  another address, log in to a profile for it (`auth login --profile <name>
  --base-url <url>`), or set `IOTA_HUB_API_KEY` to a key for that address.
- `IOTA_HUB_API_KEY` takes the place of a profile's key, but it needs its
  own address: set `IOTA_HUB_BASE_URL` (or pass `--base-url`) with it. If
  the selected profile stores a non-production address, `IOTA_HUB_API_KEY`
  alone fails with `invalid_config`; unset it to use the profile's key.

`--base-url` takes the API address as shown on the Hub's developer page, with
or without its trailing `/public/v1`.

When using a non-default API address, the CLI prints `Target: <address>` on
stderr. With `--json`, this line and progress messages are held until the
command returns a result, including a `needs_attention` result (exit `4`). A
command that fails prints only the JSON error on stderr.
Settings are stored in:

    Linux     ~/.config/iota-hub/config.toml
    macOS     ~/Library/Application Support/iota-hub/config.toml
    Windows   %LOCALAPPDATA%\iota-hub\config.toml

On Linux and macOS, an absolute XDG_CONFIG_HOME moves the file to
$XDG_CONFIG_HOME/iota-hub/config.toml. Windows ignores XDG_CONFIG_HOME.

## Related documentation

- [Data submission requirements](https://iota-hub.com/data-submission)
- [API keys](https://iota-hub.com/developers/keys)
- [Python library guide](https://iota-hub.com/developers/library)
- [HTTP API guide](https://iota-hub.com/developers/api)
- [API reference](https://iota-hub.com/developers/reference)
- [Observer checks](https://iota-hub.com/developers/checks)
- [OpenAPI document](https://iota-hub.com/developers/openapi.json)
- [Source and client conventions](https://github.com/skycarl/iota-hub-python)
