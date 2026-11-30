# Pawlstep

Miniature Local-only model control harness. Small LLMs and low power hardware are difficult to get good result from and often context is so small connecting it to an IDE immediately wipes out all context. This harness gives access to some basic tools so your lightweight LLM can be more than a chatbot. simple edits, read and create files, basic research, and one-at-a-time email parsing via IMAP and SMTP.  

Pawlstep is a small tool-using harness for a local model on very small GPUs and moderate RAM. Test server specs are at the bottom of the page. Speed improves with better hardware. Past a certain point, a larger harness is a better fit.

Run the agent from the terminal in the folder you want to edit. The model server can be local or on another computer on your network. There's no LSP, no indexer, no skill catalog, no subagents, no vector store, and no cloud API.

The harness can expose these tools to the model:

- `read_file`, `grep`, `edit_file`, `write_file` set in `[agent] file_tools` (config)
- `web_search` when a search endpoint is configured. See [Search](#search).
- `mail_folders`, `list_mail`, `read_mail`, `create_draft`, `send_mail` when mail is enabled. See [Mail](#mail).

### File tools
With `file_tools = "none"`, no local file tools are listed. `"read"` lists `read_file` and `grep`. `"all"` also lists `edit_file` and `write_file`. Hidden files and directories stay out of reach through the file tools.

`edit_file` takes exact text that occurs once or a small unified diff. `write_file` creates a file, or replaces one with `overwrite = true`.

Large tool results are truncated for the prompt and stashed under `.agent/`. Work is bounded to eight tool turns and two argument repairs per prompt.

## Requirements
- Python 3.11+
- LLM installed and accessible

## Quick start

- unzip and install to `~/local-agent/`

> Edit `~/local-agent/config.toml` before the first run if the server or workspace is not local.

```bash
cd /folder/you/want/to/edit
python3 /path/to/local-agent/selftest.py
python3 /path/to/local-agent/agent.py
```

For a cron job, run one prompt and exit:

```bash
cd /folder/you/want/to/edit
python3 /path/to/local-agent/agent.py /path/to/local-agent/config.toml --prompt "Check unread mail and draft replies"
```

At the `>` prompt:

```text
/help
```

Commands:

```text
/help              show this
/exit              quit
/clear             start a fresh prompt
/models            list model IDs reported by the server
/model [NAME]      show or set the model ID sent to the server
/ctx N             change the local context budget
/workspace PATH    change the file sandbox root
/tools             list exposed tool names
/mode draft|send|prompt  set mail sending mode
/mailtest          list mail folders to check the connection
/stats             show token estimates and recent request log
```

`/ctx N` only changes this harness's compaction budget. With Ollama, `num_ctx` is applied per request. The `llama-server` context size is set by `-c` at startup. Restart the server to change it there.

## Backends

Set `backend` in `config.toml` for Ollama:

```toml
[ollama]
backend = "ollama"
host = "http://127.0.0.1:11434"
model = "qwen3:4b"
```

Or for an OpenAI-compatible server:

```toml
[ollama]
backend = "llamacpp"
host = "http://192.168.1.20:8081"
model = "local-model"
```

`ollama` uses native `/api/chat`. `llamacpp` uses `/v1/chat/completions` and appends `/v1` automatically.

`/models` lists the model ID reported by the server. A `llama-server` process reports only its loaded model. Other GGUF files are not enumerated. Changing the name with `/model NAME` does not load a different file. Start the server with the desired model.

With Ollama, `/model NAME` requires an exact installed model name. A warning appears when the server does not report the name.

## Context and speed

The `[turn N]` line shows:

- estimated and actual prompt tokens
- cached prompt tokens
- output tokens
- generation speed in tokens/second

For `llamacpp`, the harness reads speed from the server `timings` object, which excludes prefill. Ollama's `eval_duration` also excludes prefill. When timings are absent, the harness uses wall-clock speed.

`prompt ~X est / Y actual` shows the local estimate against the server count. The estimate is only a guard against silent truncation. The actual count is authoritative. If the server logs prompt truncation, lower `num_ctx` or shorten the prompt.

`cached` increases when the server reuses the unchanged prefix. Keep the harness process running between turns to preserve it.

Recommended starting point for a small GPU (GTX 1050ti 4G tested):

```toml
num_ctx = 4096
num_predict = 512
think = false
keep_alive = "30m"
```

## Search

MCP schemas are not sent to the model. One compact `web_search` tool is exposed, and the MCP server is started on first use.

Remote MCP over SSH:

```toml
[search]
ssh_host = "user@search-server"
server_path = "/path/to/searxng-mcp.py"
tool_name = "auto"
```

The harness runs `ssh user@search-server python3 /path/to/searxng-mcp.py` and calls `tools/list`. The first tool with `search` in its name is used. Use an explicit tool name if you prefer.

Same machine:

```toml
[search]
command = "python3"
args = ["/path/to/searxng-mcp.py"]
tool_name = "auto"
```

Plain JSON-RPC HTTP endpoint:

```toml
[search]
http_url = "http://127.0.0.1:8765/mcp"
tool_name = "auto"
```

SSE-only MCP endpoints are not supported by this minimal client. Leave `ssh_host`, `command`, and `http_url` empty to disable `web_search`.

## Mail

Mail is off unless enabled:

```toml
[mail]
enabled = true
send_policy = "prompt"
draft_target = "imap"
draft_dir = ".agent/drafts"
host = "127.0.0.1"
user = "you@example.com"
password_env = "LOCAL_AGENT_MAIL_PASSWORD"
imap_port = 993
smtp_port = 465
imap_ssl = true
smtp_ssl = true
```

Set the password outside the config file:

```bash
read -rs -p 'Mail password: ' LOCAL_AGENT_MAIL_PASSWORD
export LOCAL_AGENT_MAIL_PASSWORD
```

**password_env**  
Name of an environment variable that holds the password. The example above exports `LOCAL_AGENT_MAIL_PASSWORD`.

**password_file**  
Alternative to `password_env`. Put one line with the password in that file.

When the mail server is reachable only from another machine, forward IMAP and SMTP through SSH:

```toml
[mail]
enabled = true
ssh_host = "user@mail-gateway"
host = "127.0.0.1"
imap_port = 993
smtp_port = 465
```

**host**, **imap_port**, **smtp_port**  
Interpreted from the SSH host's side when `ssh_host` is set.

**local_imap_port**, **local_smtp_port**  
Opened on demand when `ssh_host` is set. The tunnel is closed on exit.

Reads use IMAP `BODY.PEEK`, so listing and reading do not mark messages as seen. After a successful reply, the source UID is marked or deleted by the harness. The model has no control over that step.

**send_policy**  
Controls all outgoing mail, whichever outgoing tool is called.

- `prompt`: the REPL prints the message and waits for `y/N`. With no terminal, a draft is created instead of blocking.
- `send`: mail is sent immediately with no prompt. `create_draft` is not exposed, and a draft request is sent instead.
- `draft`: no mail is sent. `send_mail` is not exposed, and a send request is turned into a draft and stored in the email account drafts folder instead.

**allow_new_mail**  
Set to `true` to expose recipient and subject fields for new mail. Set to `false` to allow replies only.

New mail uses an alias from `[mail.contacts]`.

```toml
[mail.contacts]
me = "you@example.com",
john = "john@example.com"
```

With that table, `email me the results of ...` the recipient field contains `me`, `email john...`, etc. Pawlstep expands `me` to `you@example.com` before sending. The model doesn't write the email address itself. An alias that is not in the table is rejected. A prompt containing `email me` overrides the *send_policy* setting and sends new mail over SMTP.

`/mode draft`, `/mode send`, and `/mode prompt` change this for the current session.

**draft_target**  
Set to `imap` to append drafts to the account's Drafts folder over IMAP. The Drafts folder is found by its `\Drafts` attribute or by a name containing `draft`. The `\Draft` and `\Seen` flags are added. Open the message in your mail client, edit it, and send it from there.

Set to `file` to write a local `.eml` file to `draft_dir` instead. If IMAP draft upload fails, the same local file is written and the error path is reported.

**reply_folder**  
Sets the folder used for replies and cleanup. The model has no folder argument.

For a reply, provide only `body` and `reply_to_uid`. The harness fetches that message with `BODY.PEEK`, fills in `To` from the original `From` header, fills in `Subject`, quotes up to `quote_chars` characters of the original, and carries `In-Reply-To` and `References`. Non-actionable UIDs are rejected. No reply address is supplied by the model.

**actionable_only**  
Set to `true` to leave out mail without a question, request, or urgent problem. Newsletters, notifications, automatic senders, statements, and thank-yous are ignored. A reply to a hidden UID is rejected by the harness. Set it to `false` to list all mail.

**after_reply**  
Set to `read` to mark the source `\Seen` after success. Set to `delete` to expunge it after a successful send. A draft only marks it read.

**draft_disclaimer**, **send_disclaimer**  
Appended to every draft and send by the tool. Set either to an empty string to disable it.

URLs in your own reply text must come from a `web_search` result in the same run. `create_draft` and `send_mail` reject other URLs with an error, so either search first or leave the URL out. Placeholders such as `[Your Name]`, `{{your_name}}`, and `TODO` are also rejected. Quoted text from `reply_to_uid` is not checked.

The mail tools can list folders, list messages, read one message, create a draft, and send one message. Cleanup is internal. The model has no delete or mark-read tool.

**escalation_to**  
Receives an email whenever the prompt stops without a proper answer: LLM error, empty response, no answer after search, repair limit, or step limit. A `no messages in ...` or `no actionable messages in ...` result counts as an empty mailbox and does not trigger escalation. The message contains the prompt, reason, last error, tool calls, and last reply. It is sent over SMTP even when `send_policy` is `draft`. Leave it empty to disable.

Use `/mailtest` to list folders and check credentials, host, ports, and TLS settings.

## llama.cpp for MoE models

For models with experts kept in system RAM, run `llama-server` directly. Ollama is simpler for small models that fit fully in VRAM.

Use a Vulkan prebuilt or a CUDA 12.x build with older NVIDIA cards at compute capability 6.1. CUDA 13 dropped Pascal support.

```bash
cmake -B build -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=61
cmake --build build --config Release -j "$(nproc)"
```

Start a bounded server. Set `--n-cpu-moe` to the model's layer count. The value below is an example:

```bash
llama-server -m model.gguf --jinja \
  -ngl 99 --n-cpu-moe 48 -np 1 -c 4096 -fa on \
  -ctk q8_0 -ctv q8_0 -t 6 -tb 12 \
  --host 0.0.0.0 --port 8081
```

Sweep the offload value if you want more speed:

```bash
llama-bench -m model.gguf \
  -ngl 99 -ncmoe 48,44,40,36 -p 256 -n 64
```

Read prompt and generation speeds separately. Generation is usually memory-bandwidth bound when experts are kept in system RAM. Adding RAM increases model capacity, not generation speed.

Use `--host 127.0.0.1` instead of `--host 0.0.0.0` if clients only connect from the same machine.

## Limits

- Backups are written under `.agent/backups`.
- One tool call per reply.
- The model has no tool for message moves.

This harness is for bounded prompts: read a file, find a line, make one edit, search a few results, read one message, draft one reply. It is not a mailbox daemon or a refactoring agent.

## Files

- `agent.py` — REPL and bounded agent loop
- `llm.py` — Ollama native and OpenAI-compatible clients, model listing, timing extraction
- `budget.py` — token estimation, calibration, compaction, request log
- `tools.py` — file, search, and mail tools with strict validation
- `mail.py` — IMAP/SMTP client with optional SSH forwarding
- `mcp.py` — lazy MCP stdio/HTTP client
- `config.toml` — all settings
- `selftest.py` — offline checks


## Test Environment

| Machine | CPU | Cores / threads | RAM total | RAM available | Swap | SIMD |
|---|---|---:|---:|---:|---|---|
| LLM server | i7-8700 @ 3.20GHz | 6 / 12 | 30 GiB | 25 GiB | 4 GiB total, 2 GiB used | AVX2, no AVX-512 |
| Desktop / harness | i7-8700T @ 2.40GHz | 6 / 12 | 15 GiB | 5.6 GiB | 2 GiB total, 2 GiB used | AVX2 |

| Machine | GPU | VRAM | Compute | Driver |
|---|---|---:|---:|---|
| LLM server | GTX 1050 Ti | 4 GiB | 6.1 | 580.196.07 |
| Desktop / harness | no NVIDIA GPU detected | — | — | — |


## Performance

Single-run, warm weights, thinking off, 4096 context, over LAN:

| Test | Prompt tokens | Prompt t/s | Output tokens | Gen t/s | Wall |
|---|---:|---:|---:|---:|---:|
| Short reply | 18 | 24.4 | 2 | 10.3 | 0.9s |
| 100-word answer | 25 | 26.1 | 106 | 10.2 | 11.2s |
| 813-token prompt | 813 | 45.6 | 32 | 8.4 | 21.6s |

Tool runs:

| Prompt | Turn 1 | Turn 2 |
|---|---:|---:|
| Read config, answer | 9.2 t/s | 7.8 t/s |
| Web search, summarize | 9.2 t/s | 8.1 t/s |

**Takeaway:** generation is roughly **8–10 t/s** on this test environment. Prompt processing is roughly **25–45 t/s** depending on length. Long prompts cost most of their time in prefill, not network.  Accuracy of responses was reasonably good for the prompts given.

* Numbers are taken from the server timings, so network time is excluded from the t/s columns.

## Model

- [Qwen3-30B-A3B-UD-IQ3_XXS.gguf](https://huggingface.co/unsloth/Qwen3-30B-A3B-GGUF/blob/main/Qwen3-30B-A3B-UD-IQ3_XXS.gguf)

Smaller models can provide faster tokens per second(15-ish), but I found this model is the best speed and accuracy compromise.

## License
MIT
