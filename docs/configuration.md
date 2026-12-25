# Configuration

Audio Journal Transcriber reads its settings from TOML files and environment variables. Configuration is loaded with the following priority, from highest to lowest:

1. `config.custom.toml` in the process working directory.
2. Environment variables prefixed with `TRANSCRIBER_`.
3. The packaged `config.default.toml`.

Only overrides belong in `config.custom.toml`; defaults should remain in the packaged file. Use [`config.custom.toml.example`](config.custom.toml.example) as a starting point. From the repository root:

```bash
cp docs/config.custom.toml.example config.custom.toml
```

The input directory must exist before the transcriber starts. The store directory is created when necessary.

Both service URLs are normalized to include a trailing slash. The audio service must expose an OpenAI-compatible `audio/transcriptions` endpoint. The text service must expose an OpenAI-compatible chat-completions endpoint.

## General settings

| Setting                          | Packaged default  | Description                                                                                                  |
| -------------------------------- | ----------------- | ------------------------------------------------------------------------------------------------------------ |
| `input_dir`                      | `/data/input`     | Directory tree scanned for new recordings. It must already exist.                                            |
| `store_dir`                      | `/data/store`     | Managed directory containing persistent bundles.                                                             |
| `min_length_seconds`             | `10.0`            | Reject recordings shorter than this duration. Use `0` to disable the check.                                  |
| `remove_short_files`             | `true`            | Remove recordings rejected by the minimum-duration check.                                                    |
| `merge_max_hours`                | `12.0`            | How many hours after the previous bundle's first recording a merge command can still select it. `0` disables merging. |
| `timezone`                       | `Europe/Brussels` | IANA timezone used when interpreting recording dates.                                                        |
| `safe_delete`                    | `true`            | Move deleted bundle content under `<store_dir>/_deleted` where supported instead of deleting it immediately. |

## Text settings

| Setting           | Packaged default | Description                                                                            |
| ----------------- | ---------------- | -------------------------------------------------------------------------------------- |
| `summary_enabled` | `true`           | Generate summaries and automatic bundle titles.                                        |
| `api_base_url`    | Required         | Base URL of the OpenAI-compatible text API.                                            |
| `api_key`         | Required         | Bearer token passed to the text API. Use a dummy value only if the service accepts it. |
| `model`           | Required         | Chat model used for summaries, titles, and voice-command interpretation.               |
| `extra_context`   | None             | Optional context applied to every summary.                                             |

The text connection values are currently required by the configuration model even when summary generation is disabled, because the same client interprets voice commands.

## Audio settings

| Setting        | Packaged default | Description                                          |
| -------------- | ---------------- | ---------------------------------------------------- |
| `api_base_url` | Required         | Base URL of the OpenAI-compatible transcription API. |
| `api_key`      | Required         | Bearer token passed to the transcription API.        |
| `model`        | Required         | Model sent to the transcription endpoint.            |
| `stream`       | Required         | Ask the service for streaming transcription output.  |

## HTTP settings

| Setting   | Packaged default | Description                                                                                  |
| --------- | ---------------- | -------------------------------------------------------------------------------------------- |
| `enabled` | `true`           | Expose the action-request API during the default continuous mode.                            |
| `host`    | `127.0.0.1`      | Listening interface. The container image overrides this with `0.0.0.0`.                       |
| `port`    | `8765`           | Listening TCP port.                                                                          |

The HTTP API accepts durable actions and reports their status; it does not execute bundle
mutations in the HTTP server thread. See [HTTP action requests](http-api.md) for its endpoints
and payloads.

## Job reports

In the default continuous mode, the transcriber can report each processing run to an HTTP endpoint, so that a recording stuck for days reaches whoever watches the reports instead of being retried every hour without anyone knowing. Reports are off until `url` is set.

| Setting           | Packaged default        | Description                                                                                             |
| ----------------- | ----------------------- | ------------------------------------------------------------------------------------------------------- |
| `url`             | None                    | Endpoint the reports are posted to. Reports are off while it is unset.                                  |
| `token`           | None                    | Bearer token sent with each report. Required when `url` is set.                                         |
| `job`             | `audio transcriber`     | The job's name, as the endpoint knows it.                                                               |
| `host`            | The machine's host name | The machine named in the report. Set it in a container, whose host name is a random identifier.          |
| `log`             | `the transcriber's log` | Where the transcriber's log is, for whoever reads a warning.                                            |
| `advice`          | Empty                   | What to check when a warning comes, in order, as a list of lines sent with each report.                 |
| `warn_after_days` | `7`                     | How long a recording may stay unfinished before a run counts as failed.                                 |
| `interval_hours`  | `24`                    | How often a report is sent while the status stays the same.                                             |

A run counts as failed when a recording it couldn't finish was recorded more than `warn_after_days` ago. Counting from the recording date means a short outage of a service the transcriber depends on, such as a transcription server on a PC that is switched off, isn't reported as a failure, and a restart doesn't reset the count. A bundle folder that can't be read, such as one whose `_metadata.md` is damaged or missing, counts as an unfinished recording, dated by the folder's name; without a date there, it counts as failed at once. A report is sent after the first run, whenever the status changes, and otherwise at most once per `interval_hours`, so an endpoint that warns at each failed report warns about once per interval while a problem lasts.

Each report is a JSON object posted with the token as a bearer token:

```json
{
  "job": "audio transcriber",
  "exit_status": 1,
  "summary": "1 recording unfinished for more than 7 days: 2026-12-06 09:52, GatherCommandsJob failed: AuthenticationError (HTTP 401).",
  "log": "the transcriber's log",
  "max_gap_hours": 168,
  "started_at": "2026-12-21T12:00:00+01:00",
  "host": "my-server",
  "advice": ["Check the text API key"]
}
```

`exit_status` is `0` when no recording has waited too long and `1` otherwise. `max_gap_hours` is `warn_after_days` in hours: an endpoint can warn when no report came for that long, which also covers a transcriber that stopped running. `advice` is left out when empty. The summary names recordings by their date and failures by the job and the error's kind only, never by title or error message, which can hold journal text. A report that can't be sent is logged as an error and tried again after the next run.

## Environment variables

Environment-variable names use `__` between nested sections and keys:

```bash
TRANSCRIBER_GENERAL__INPUT_DIR=/path/to/audio-inbox
TRANSCRIBER_GENERAL__STORE_DIR=/path/to/audio-journal
TRANSCRIBER_HTTP__ENABLED=true
TRANSCRIBER_HTTP__HOST=127.0.0.1
TRANSCRIBER_HTTP__PORT=8765
TRANSCRIBER_TEXT__SUMMARY_ENABLED=true
TRANSCRIBER_TEXT__API_BASE_URL=https://your-chat-service.example/v1
TRANSCRIBER_TEXT__API_KEY=replace-me
TRANSCRIBER_TEXT__MODEL=your-chat-model
TRANSCRIBER_AUDIO__API_BASE_URL=https://your-transcription-service.example/v1
TRANSCRIBER_AUDIO__API_KEY=replace-me
TRANSCRIBER_AUDIO__MODEL=your-transcription-model
TRANSCRIBER_AUDIO__STREAM=true
TRANSCRIBER_REPORT__URL=https://your-job-reports.example/job-report
TRANSCRIBER_REPORT__TOKEN=replace-me
TRANSCRIBER_REPORT__ADVICE='["Check the transcriber'"'"'s log", "Check the text service"]'
```

A list setting, such as `TRANSCRIBER_REPORT__ADVICE`, is given as JSON.

Environment variables override the packaged defaults, and `config.custom.toml` overrides both. A deployment can therefore manage its settings and credentials through the environment, while a value set by hand in `config.custom.toml` always wins.
