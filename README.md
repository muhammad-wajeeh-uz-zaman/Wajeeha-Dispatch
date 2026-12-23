# Wajeeha Dispatch

A Framework to remotely access tool-based LLM. 

Email in → job queue → **the AI picks the tool** → tool runs → results emailed back.

```
 email ──► ingest ──► jobs.txt ──► iterator (every 5 s) ──► AI decider ──► tool ──► reply email
            │  clean text            one job per line        LM Studio /     configs/*.json   + artifacts
            │  save attachments                              OpenAI-style    tools/*.exe      + log, job removed
            │  unpack zips                                   server
```

* Windows / macOS / Linux, pure Python (tkinter window), builds to a folder with PyInstaller.
* Nothing to download except Python packages: no model files are bundled; your own AI server does the thinking.

---

## Framework Architecture

<p align="center">
  <img
    src="images/WajeehaDispatch Framework.png"
    alt="WajeehaDispatch Framework Architecture"
    width="100%"
  />
</p>

<p align="center">
  <em>High-level overview of the WajeehaDispatch framework architecture and its components.</em>
</p>

---

## Tool

<p align="center">
  <img
    src="images/Tool.png"
    alt="WajeehaDispatch Tool"
    width="100%"
  />
</p>

<p align="center">
  <em>Software based on WajeehaDispatch Framework.</em>
</p>

---


## Quick start (from source)

```
pip install -r requirements.txt
python run_wajeeha_dispatch.py            # opens the window
python run_wajeeha_dispatch.py --check    # diagnostic report (also tests the AI server)
python run_wajeeha_dispatch.py --headless # no window (server / Raspberry Pi)
```

1. **Start your AI server** (LM Studio: load a model, then start its local server; default address `http://localhost:1234/v1`). An *instruct* model that follows JSON instructions well (Qwen-style models work) is what you want.
2. **AI tab** → press **Test connection / list models**. If you want a specific model, type its name under *Model* (blank = the first one the server lists). Set the read timeout high for a slow PC (default 7200 s).
3. **Try it tab**: type *"convert this image to icon"*, add a PNG, press **Dry run** to see what the AI would choose, or **Add to queue and run**.
4. **Email tab**: pick your provider, fill in the login, add **your own address** under *Allowed senders*, press **Test IMAP** / **Test SMTP**, tick **Enable email**, press **Save**, then **Start** (top right).
5. Send yourself an email: subject `convert this image to icon`, attach a PNG (or a zip of PNGs). You get the `.ico` back.

## How decisions are made

For each job the app first narrows the tools with plain code (only enabled tools whose accepted file types match the attachments; text-only tools when there are no files). The AI then receives the request, the file names and the remaining tools (name, description, parameters, examples) and answers with a JSON object: the tool, its arguments, a one-line reason.

* **The AI never runs anything.** Its answer must name an existing candidate tool, and the arguments are validated against that tool's schema (type, enum, min/max, pattern). A rejected answer is sent back to the AI to fix, up to *Retries on a bad answer* times (default 2). Answers that are not JSON are sent back too.
* **If the AI server is down** the job is not lost and the sender hears nothing yet: it waits (default 60 s), is tried again, and only after *max waits* (default 60, i.e. one hour) does the sender get an error.
* If the AI is switched off, or finds no tool, the sender gets a polite error listing what the tool set can do.
* **Make the AI better at your tools** by writing clear `description`s that differ from each other and by adding `examples` to each tool config: they are given to the model. Lower the temperature (AI tab) if answers are erratic; try *JSON mode: json_schema* if your server supports it.
* The decision prompt is `prompts/decide_tool.json`: edit it freely.

## Email: SMTP is not enough

SMTP only **sends**. Receiving jobs needs **IMAP**, so the mailbox needs both (same account). Use a dedicated mailbox for the bot.

| Provider | How to log in |
|---|---|
| Gmail | 2-Step Verification on → create an **App Password** → use it as the password. |
| Yahoo, AOL | Create an **app password** in the account's security page → use it as the password. |
| iCloud | **App-specific password**. (Server names are from memory: verify.) |
| Outlook.com / Hotmail / Live | Microsoft stopped accepting passwords (and app passwords) for IMAP/SMTP on personal accounts, so it needs **OAuth2**, see below. |
| Microsoft 365 (work/school) | OAuth2 with an app registration your admin allows. |
| Anything else | Choose *Custom* and type its IMAP/SMTP host, port and security. |

Presets fill the hosts for you; every field stays editable.

### Outlook.com / Hotmail (OAuth2) – one-time setup

> This follows Microsoft's documented device-code flow. The code is tested against a mock server, **not against Microsoft itself**. If a step differs in the portal, the idea is: public client + IMAP/SMTP scopes + sign in once.

1. Sign in at <https://entra.microsoft.com> (a free account is enough; you may be asked to create a free Azure/Entra tenant first) → **App registrations → New registration**.
2. *Supported account types*: **Personal Microsoft accounts only** (or "any organizational directory and personal Microsoft accounts"). Leave the redirect URI empty.
3. **Authentication → Advanced settings → Allow public client flows = Yes**.
4. If sign-in later complains about permissions: **API permissions → Add → Office 365 Exchange Online → Delegated → IMAP.AccessAsUser.All and SMTP.Send**.
5. Copy the **Application (client) ID** into the *Client ID* field on the Email tab (Provider: *Outlook.com / Hotmail / Live*).
6. Press **Sign in with Microsoft…**: a browser opens, the code is on your clipboard. Approve once. The refresh token is stored in your OS keychain.

### Who may send jobs (security)

This program runs tools because of an email, so:

* **Allowed senders is empty by default, and an empty list ignores every email.** Add addresses (`me@x.com`) or domains (`@x.com`).
* *Sender check* reads your mail server's SPF/DKIM verdict (only the top `Authentication-Results` header, which your own provider wrote). `lenient` rejects forged mail; `strict` requires a pass.
* Optional **shared token**: a word that must appear in the subject or body (it is removed from the text).
* Our own replies carry `Auto-Submitted` / `X-Wajeeha-Job` headers and are never treated as jobs, so mailing yourself cannot create a loop.
* Tools are started as an argument list, **never through a shell**. Text from an email can only become a *value* for a parameter you declared, validated against its schema. The AI cannot invent commands or flags.
* Archives are unpacked flat (no `../` tricks), symlinks skipped, password-protected ones rejected, and file-count / size limits are enforced on the bytes actually written.
* If your AI server is on another machine, email text is sent to it; keep it on `localhost` for private files.

## What an email turns into

Subject and body are both used; greetings, signatures, quoted replies, "Sent from my iPhone", disclaimers and HTML are stripped by rules (and optionally by the AI, see below). Attachments go to `data/files/<job id>/in/`; zip / tar / gz / 7z attachments are unpacked there automatically (the original goes to `in/_original/`). Signature pictures (inline images, `image001.png`…) are ignored.

One line in `data/jobs.txt`:

```json
{"id":"20261209-103000-a1b2","status":"pending","source":"email","sender":"me@example.com",
 "text":"Convert image to icon. please do it.",
 "files":[{"path":"files/20261209-103000-a1b2/in/logo.png","name":"logo.png","origin":"photos.zip"}],
 "attempts":0}
```

**Other modules (WhatsApp, text messages, scripts) just append to `jobs.txt`**: either that JSON, or simply a plain text line (it becomes a job with that text). Lines starting with `#` are ignored. `python run_wajeeha_dispatch.py --add-job "text" --file x.png` does it from the command line.

After the tool runs, the results are mailed back in the same thread. If there are several files, a blocked type (.exe, .js, …), or more than the size limit, they are zipped automatically. The job line is removed, an entry goes to the history, and `data/logs/jobs/<id>.log` keeps the whole story (cleaned text, what the AI answered, tool output, reply). `data/files/<id>/email.txt` keeps what arrived. Old job folders are deleted after *Keep job files (days)*.

If sending the reply fails, the job stays queued (`reply_pending`) and retries with back-off; if the app crashed mid-job, it is resumed on the next start.

## Adding tools

Drop a `.json` into `configs/` (one tool, a list of tools, or `{"tools": [...]}`); it is hot-reloaded. Mistakes are shown on the **Tools** tab without stopping the other tools.

Example: image conversion with **ffmpeg** (put `ffmpeg.exe` in `tools/`; a ready-made copy is `configs/_example_ffmpeg_image_convert.json.disabled`):

```json
{
  "name": "ffmpeg_image_convert",
  "description": "Convert an image to another format such as PNG, JPG, WebP, BMP, GIF or TIFF using ffmpeg",
  "type": "exe",
  "exec": {"windows": "ffmpeg.exe", "darwin": "ffmpeg", "linux": "ffmpeg"},
  "allow_path": true,
  "args": ["-hide_banner", "-loglevel", "error", "-y", "-i", "{input}", "-frames:v", "1", "{output_dir}/{stem}.{format}"],
  "accepts": [".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".ico"],
  "files": "per_file",
  "timeout": 120,
  "parameters": {"type": "object",
                 "properties": {"format": {"type": "string", "description": "target image format",
                                           "enum": ["png", "jpg", "jpeg", "webp", "bmp", "gif", "tiff"], "default": "png"}},
                 "required": ["format"]},
  "examples": [{"request": "convert this picture to jpg", "arguments": {"format": "jpg"}}]
}
```

* **`description` and `examples` matter most**: they are what the AI reads to choose. Keep descriptions of different tools clearly different (two tools with the same job confuse it).
* `exec` is looked up in `tools/` (a per-OS dictionary is fine); add `"allow_path": true` to allow a program from `PATH`. An `exec` list like `["python", "script.py"]` passes extra leading arguments.
* `files`: `per_file` (run once per matching file), `all_files` (one run with every file, e.g. zip) or `none` (no attachments needed). `accepts` lists extensions or `["*"]`.
* Placeholders: `{input}`, `{inputs}` (all files, as separate arguments), `{output_dir}`, `{input_dir}`, `{name}`, `{stem}`, `{ext}`, `{job_id}` and every declared parameter. Write results into `{output_dir}`: everything new there is mailed back. Exit code ≠ 0 means failure (stderr is reported). A tool may print a last line like `{"ok": true, "message": "done"}`.
* `needs_confirmation`: the sender gets "Reply YES or NO" and the job waits (24 h by default).
* `allowed_flags` + `{extra_args}`: lets the AI pass extra flags **from that allowlist only**, with path-like values refused.
* `type: "builtin"` runs a Python function from `builtin_tools.py` (`@builtin("name")`). The five built-in tools (image convert, image → icon, text extraction, zip, unzip) are examples of this.
* The older `tools.json` format with a `command` string is deliberately **not** accepted (it ran through a shell).

## The AI tab in detail

Any OpenAI-compatible server: LM Studio (`http://localhost:1234/v1`), llama.cpp server, Ollama (`/v1`). Settings: base URL, key, model, connect timeout (5 s, so "server not running" fails fast), read timeout (7200 s), temperature, top P, top K, max tokens, JSON mode and a free-form *extra parameters* object (`{"min_p": 0.05}`). Requests are queued one at a time. If a server rejects an optional field (e.g. `top_k`), the request is retried without it. Reasoning blocks (`<think>…</think>`) are stripped.

Optional extras on top of the decision (each switch separate; modes `off`, `only when rules are unsure`, `always`):

| Extra | Does |
|---|---|
| Clean the email text | turns a messy mail into a short instruction |
| Split email into jobs | one mail asking for two things → two jobs, each with its own files |
| Write the reply email | friendlier result text |
| Explain errors | plain-language failure reason |

Prompts are plain files in `prompts/` (placeholders such as `{subject}`, `{body}`, `{files}`, `{tools}`); add your own task file and point a slot at it in `settings.json`. They are written there on first start and never overwritten.

## Building binaries

PyInstaller cannot cross-compile: build **on** each OS.

```
pip install -r requirements.txt pyinstaller
python build.py                                   # → dist/WajeehaDispatch/ and a .zip
```

`.github/workflows/build.yml` does this for Windows, macOS and Linux (Actions → *build* → *Run workflow*).

* The first start copies the bundled `configs/`, `prompts/`, `tools/` next to the program (or into `~/WajeehaDispatch` when that folder is read-only, always on macOS `.app`). Edit those copies.
* Windows/macOS builds have no console; use `--headless` knowing output goes to `data/logs/app.log`, or build with `python build.py --console`.
* macOS: unsigned apps are blocked by Gatekeeper once (right-click → Open, or `xattr -cr WajeehaDispatch`).

## Folder layout

```
WajeehaDispatch(.exe)
configs/   tool definitions         prompts/  AI task prompts          tools/  your external programs
data/settings.json  jobs.txt  state.json  history.jsonl  secrets.json (only if no OS keychain)
data/files/<job id>/in|out/         data/logs/app.log   data/logs/jobs/<job id>.log
```

Environment variables: `WD_HOME` (app folder), `WD_IMAP_PASSWORD`, `WD_SMTP_PASSWORD`, `WD_NO_KEYRING=1`.


## Known limits

* Decisions are only as good as your model. Small models may need `examples` in the tool configs.
* The AI server must be running; jobs wait up to an hour for it, then fail with an error mail.
* Microsoft's OAuth endpoints and LM Studio itself were not available where this was built; those paths are tested against stand-ins only.
* One tool per job; chaining tools is a natural next step.
* Gmail OAuth is not offered (Google does not allow mail scopes in the device flow): use an app password.
* RAR archives are not supported (no safe pure-Python reader).
* Needle (Cactus's Jev like model) was tested, but not feasible in making decisions and setting parameters.
* Worked in almost all tasks on qwen-3-0.8b model @ Q4 Quantization at 16K context length. As I have low end pc, so time out was set to 7200 seconds.

## Licesne

MIT
