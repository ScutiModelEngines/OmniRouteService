# OmniRouteService

OmniRoute is a self-hosted router that puts many LLM providers behind one OpenAI-compatible endpoint. The dashboard and API share LAN port `29651`. [Upstream OmniRoute](https://github.com/diegosouzapw/OmniRoute)

## Build model combos

Combos `combo/light`, `combo/standard`, `combo/heavy`, `combo/extreme`, `combo/chats`, `combo/video`, `combo/embeddings`, `combo/image` and `combo/music` (strategy `priority` for the chat combos `light` to `chats`, `round-robin` for the rest) are built from the live model list. Rerank, transcription and speech models get no combo, because the server rejects a combo name on those endpoints; call one directly.

1. In the dashboard create an API key with the `manage` scope, and save it as `OMNIROUTE_API_KEY=...` in `.env.client` (this file is not passed into the container, unlike `.env`).
2. Run `run.bat` and choose **2** for the weekly run (below).

To build the combos by hand instead: `uv run --no-project tools\combos.py pull` writes `_omniroute_models.csv`, one row per model, with a proposed `combo`. Chat models are tiered by name and size; a blank `combo` means no combo. Edit the file (row order inside a combo is the order of the list, the `combo/` prefix is added on push), then `uv run --no-project tools\combos.py push`.

The test also asks each chat model to call a tool (`tools` column of the log). `light`, `standard`, `heavy` and `extreme` then take only working models that did (a model already in a chat combo stays unless it is dead, paid or from a disabled source, so a rate limit or timeout does not remove it); a model that answered without calling it, or refuses tools, goes to `combo/chats`, for plain conversation. One reply can be luck either way, so a tool model that skipped the call once lands in `chats` until the next test. A log with no tool data (from before this test) leaves the tiers as they were.

### Weekly benchmark and adjustments

Run `run.bat` and choose **2** (or `run.bat weekly`). It asks every active connection to import its current model list (each keeps its own free-only setting), pulls the list and tests each combo model that is not known to be paid, then asks **Apply the results?** (push only the models that answered; a combo with none keeps its old list, minus names the server no longer lists) and **Score the sources?** (update the source scores from this test). `_omniroute_tests.csv` holds one row per model: `ok`, `auth`, `no_credit`, `not_found`, `rate_limit`, `timeout`, `server_error`, `connection`, `bad_request`, `bad_response`, `empty` or `error`.

Working chat models are pushed highest score first, then fastest. This replaces the row order of the CSV for those combos.

The test sends real requests, so it uses provider quota. The weekly run rewrites `_omniroute_models.csv`, so it drops hand edits. Embedding models also get a real request. Image, video and music generation costs money, so those only get a request without a prompt, which finds models the server rejects as invalid and nothing else. Outside the chat combos a model is removed only when it is clearly dead (`not_found`, `invalid`, `auth`, `no_credit`, `server_error`, `connection`).

### Source reliability

A source is the provider prefix of a model id (`naga`, `electronhub`). Answering yes to the score question scores every source into `_omniroute_sources.csv`: the percent of its models that answered (`rate_limit` and server cooldown results, "reset after", do not count; a source with mostly cooldown results is not scored that week), plus up to 10 points for use through combos in the last 7 days. A score under 20 is a failing week and gives a warning. Two failing weeks in a row disable the source: its models leave the chat combos and are tested only every 28 days. One passing test enables it again. `uv run --no-project tools\combos.py score` scores the last test log again; scoring the same log twice changes nothing. The limits are at the top of `tools/sources.py`.

### Free models

After a test, the `free` column of `_omniroute_tests.csv` says `yes` (the provider publishes a price of zero), `likely` ("free" in the name), `no` (it has a price, or the test was refused for lack of credit) or `unknown`. Push leaves out every `no`. A `yes` or an `ok` means free now, not forever.

`combo/embeddings` keeps only models whose vectors have `EMBED_DIM` numbers (top of `tools/combos.py`, 1024) and uses `priority`, so one model serves unless it fails. Vectors from different models are not comparable even at the same size: for a stored search index, call one model directly.

## Deploy

From Windows, run `run.bat` and choose **1 Deploy**, or run `run.bat deploy`. This copies the folder to `lex@scutiserver1.local:/media/ZimaOS-HD/Apps/ModelEngines/` for manual startup on the server. Deploy only from a folder with no local `.env` or `data/`, or it overwrites the server's copies.

## First run on the server

1. Open `/media/ZimaOS-HD/Apps/ModelEngines/OmniRouteService`. Copy `.env.example` to `.env` and restrict permissions with `chmod 600 .env`.
2. Leave `API_KEY_SECRET` empty to let OmniRoute generate one into `data/server.env`, or set it with the output of `openssl rand -hex 32`.
3. Run `docker compose up -d`, then open [http://scutiserver1.local:29651](http://scutiserver1.local:29651).

Back up `data/`, which holds SQLite and the stored provider keys. Keep a separate backup of `API_KEY_SECRET` once set.
