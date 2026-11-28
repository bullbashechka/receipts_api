[Русская версия](README.ru.md)

# Receipts API

A service for keeping receipts and delivery notes. It stores cash-register receipts and Kazakhstan delivery notes of form Z-2 ("Накладная на отпуск запасов на сторону") that you enter by hand: header fields, lines, the confidence and source of every value and a journal of changes. From the receipts it builds a spending summary by category. Every document goes through automatic checks (arithmetic, VAT, BIN, duplicates), a person confirms it, and verified documents can be searched in a registry and exported to Excel. You can also upload photos, scans and PDFs of documents: they are stored, queued and picked up by a background worker (see "Uploading files" in the examples). A worker also reads the pictures: it straightens the photo, reads the text (the luna6 model, with Tesseract as the fallback), finds the type of the document, reads the QR code, extracts the fields with a language model (with a rule-based fallback) and gives every value a confidence (see "Recognition"). The service is being reworked into a system that recognises cash-register receipts and Z-2 delivery notes, as described in `PRD.md`; Documents also arrive from Telegram: the bot takes photos, files and albums and sends back the result of recognition (see "Telegram bot"); the later stages are in Plans.

Every user sees only their own documents. You sign in with email and password, and after that requests carry a JWT.

## Stack

Python 3.12, FastAPI, PostgreSQL, Redis, psycopg 3, Pydantic, Alembic, PyJWT, argon2, openpyxl (Excel), MinIO (S3 storage, boto3), Pillow, pillow-heif, pypdf and pypdfium2 (reading uploaded files), OpenCV and numpy (preprocessing, QR codes), Tesseract (fallback OCR), luna6 and OpenAI over httpx (recognition), the Telegram Bot API over httpx and segno (the QR code of the linking link), a web interface in plain ES modules without a build step (Onest and JetBrains Mono fonts), Docker, pytest, Playwright (browser tests), pip-tools (dependency lock files).

## Running it

```bash
git clone https://github.com/lgdtodaoxiao8/receipts_api.git
cd receipts_api
cp .env.example .env
```

Fill in the empty secrets in `.env`. Generate each one with `openssl rand -hex 32`:

- `POSTGRES_PASSWORD`: the database password;
- `REDIS_PASSWORD`: the Redis password;
- `JWT_SECRET`: the key that signs tokens. It must be at least 32 characters long. If it is empty or too short, the service refuses to start and says why, because a token signed with a weak key can be forged by anyone.

The passwords are inserted into connection addresses, so use letters and digits (the hex string from the command above is fine). If you pick a password by hand, encode special characters in it (`@` becomes `%40`). At startup the service checks the addresses and names the problem if one doesn't parse.

`APP_TIMEZONE` (`Asia/Almaty` by default) is the time zone in which a date and time without an offset are read. Change it only if you work in another zone. Recognition uses two outside services, both optional: `OPENAI_API_KEY` (and `OPENAI_BASE_URL`, `LLM_MODEL`) for the language model that extracts the fields, and `LUNA6_API_URL`, `LUNA6_API_KEY`, `LUNA6_MODEL` for the main OCR model. Without the OpenAI key the fields are extracted by rules ("fallback parse"), without luna6 settings the text is read by Tesseract ("fallback OCR"): the service works either way. For luna6 at OpenAI that is `LUNA6_API_URL=https://api.openai.com/v1` and `LUNA6_MODEL=gpt-6-luna`, with the same key in `LUNA6_API_KEY` and `OPENAI_API_KEY`. **The pictures of the pages go to luna6 and the recognised text goes to OpenAI.** A Z-2 contains personal data (names of the people who sign it, a sole proprietor's IIN), and sending such data abroad is regulated by law, so settle that before you use real documents; the service doesn't hide anything from the outside services. `OCR_BUDGET_SECONDS` and `PARSE_BUDGET_SECONDS` (45 each) limit how long one document may wait for luna6 and for the model before the fallback takes over; `TESSERACT_LANGS` and `TESSERACT_CMD` configure the fallback OCR.

Uploaded files go to MinIO. Set `MINIO_ROOT_USER` and `MINIO_ROOT_PASSWORD` in `.env` (any values, the password at least 8 characters). Compose gives the app the same pair, and for a run without Docker put the same values into `S3_ACCESS_KEY` and `S3_SECRET_KEY`. The bucket (`S3_BUCKET`) is created on the first start. `WORKER_CONCURRENCY` (2 by default) is how many documents one worker processes at the same time.

The Telegram bot is optional. To turn it on, create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and put `TELEGRAM_BOT_TOKEN` (a secret) and `TELEGRAM_BOT_USERNAME` (the bot's name without `@`) into `.env`. `WEB_APP_BASE_URL` is the address of the web application used in the bot's links: for a public domain the link comes as a button, for `localhost` and IP addresses (a local network) as plain text, and it opens only from a device on that network. One bot can run in one place only: two running instances with the same token get in each other's way. Without a token the `bot` service just waits, and connecting Telegram is hidden in the web application.

Then start everything in Docker:

```bash
docker compose up -d --build
```

Compose starts the API on port 8000, the main database on 5432, the test database on 5433, Redis on 6379, a separate Redis for tests on 6380, MinIO on 9000 (its admin console is on 9001), a separate MinIO for tests on 9002, two replicas of `worker`, the background processor of the queue, and one instance of `bot`, the Telegram bot (it publishes no ports). The databases, both Redis instances and both MinIO instances listen on `127.0.0.1` only, so nobody on the local network can reach them. Redis runs with a password and keeps its data in a volume. The test database lives in memory and is empty after every restart. `--build` rebuilds the API image, so the container gets the current code. The API container waits until the database passes its health check, applies the migrations and only then starts the server. Inside Docker the database and Redis addresses are set in `docker-compose.yml` with the service names `db` and `cache_redis`, so the localhost addresses in `.env` don't need changing.

Postgres sets its password when the database is first created, and changing `POSTGRES_PASSWORD` later doesn't change it. If you ran the project before this setting existed, recreate the database with `docker compose down -v`. That deletes its data.

The web interface once it's running: http://127.0.0.1:8000/ (the root redirects to `/ui/`). API docs: http://127.0.0.1:8000/docs

New expense categories are added by an administrator: `docker compose exec api python manage.py categories add --name "Stationery"` (`categories list` shows them all). The interface only lets people choose a category: one created by a user would appear for everybody.

For development with auto-reload, run only the database and Redis in Docker and the API on your machine:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
docker compose up -d db cache_redis minio
alembic upgrade head
fastapi dev api.py --no-proxy-headers
# in a second terminal:
python worker.py
# in a third one, if Telegram is set up:
python bot.py
```

In this mode the app takes the addresses from `.env`. Without `python worker.py` uploaded documents stay in the status "uploaded". The `--no-proxy-headers` flag makes the client address come from the connection: the application trusts `X-Forwarded-For` itself, and only from `TRUSTED_PROXIES` (see "Rate limits").

The worker needs [Tesseract](https://github.com/tesseract-ocr/tesseract) with the language packs `rus`, `kaz`, `eng` and the orientation data `osd` (`apt install tesseract-ocr tesseract-ocr-rus tesseract-ocr-kaz tesseract-ocr-eng tesseract-ocr-osd`; the Docker image has them). On Windows install the build from UB Mannheim and add the `kaz` file to its `tessdata` folder; the program is found in `%LOCALAPPDATA%\Programs\Tesseract-OCR` or `Program Files`, or set `TESSERACT_CMD`. To try the recognition on one file without a database, run `python scripts/recognize_file.py photo.jpg` (add `--no-llm` or `--no-luna6` to skip the outside services).

## Authentication

Register first:

```json
POST /auth/register

{
  "email": "user@mail.com",
  "password": "my-password"
}
```

```json
201 Created

{"id": 1, "email": "user@mail.com"}
```

Then sign in with the same credentials:

```json
POST /auth/login

{
  "email": "user@mail.com",
  "password": "my-password"
}
```

```json
200 OK

{"access_token": "eyJhbGciOi...", "refresh_token": "kq3R0n...", "token_type": "bearer"}
```

From then on, send the access token in a header with every request:

```
Authorization: Bearer eyJhbGciOi...
```

An access token lasts 15 minutes. When it expires, you get a new one with the refresh token, without entering the password again:

```json
POST /auth/refresh

{"refresh_token": "kq3R0n..."}
```

The response is a new token pair in the same shape as at sign-in. A refresh token lasts 30 days and works once, so next time use the one that came in the response.

Signing out revokes the refresh token. The answer is 204 with no body, even if the token was already invalid:

```json
POST /auth/logout

{"refresh_token": "kq3R0n..."}
```

`GET /me` returns the id and email of the access token's owner.

Emails are lowercased, so `User@Mail.com` and `user@mail.com` are the same account. The database enforces this as well: two accounts whose emails differ only in letter case can't exist. An email can be up to 100 characters, a password from 8 to 128.

In Swagger, click Authorize at the top of the page and paste the token without the word `Bearer`. Swagger then adds the header to every request.

## API

| Method | Path | Description | Token required |
|--------|------|-------------|----------------|
| POST | /auth/register | Register | no |
| POST | /auth/login | Sign in, get an access and a refresh token | no |
| POST | /auth/refresh | Get a new token pair with a refresh token | no |
| POST | /auth/logout | Sign out, revokes the refresh token | no |
| GET | /me | Current user | yes |
| POST | /documents | Enter a receipt or a Z-2 delivery note by hand | yes |
| POST | /documents/upload | Upload 1 to 20 files (JPG, PNG, HEIC, PDF): each becomes a document and is queued | yes |
| GET | /documents | Registry: your documents with filters, search and sorting, paginated; `newer_than=<id>` keeps only newer ones | yes |
| GET | /documents/summary | Registry summary: documents by status, verified this month, how many were read in a fallback mode | yes |
| GET | /documents/stats | Your spending by category over a period | yes |
| GET | /documents/{id} | One of your documents: fields, lines, confidence and source of every value | yes |
| PATCH | /documents/{id} | Edit the fields and lines of a document that needs review | yes |
| DELETE | /documents/{id} | Delete one of your documents, returns 204 with no body | yes |
| POST | /documents/{id}/confirm | Confirm a document and accept its warnings | yes |
| POST | /documents/{id}/unconfirm | Return a verified document to review | yes |
| POST | /documents/{id}/type | Choose the type (`receipt` or `z2`) of a document that needs review or failed; if its text is known, the fields are extracted again from it without new OCR | yes |
| POST | /documents/{id}/reprocess | Recognise again: queues the document, keeps what you corrected and extracts the rest anew | yes |
| POST | /documents/reprocess-degraded | Recognise again all your documents that were read by the fallback OCR or parsed by rules | yes |
| POST | /documents/{id}/attach | Attach the document (a second sheet photographed separately) to another one as its next pages; the other document is recognised again | yes |
| POST | /documents/{id}/manual | Open a document whose processing failed for manual entry | yes |
| GET | /documents/{id}/file | Download the original file | yes |
| GET | /documents/{id}/pages/{n}/image | A page as PNG, `variant=original` or `processed` | yes |
| GET | /documents/{id}/ocr-text | The recognised text, page by page, and where the current field values lie in it (`matches`) | yes |
| GET | /documents/{id}/export.xlsx | Download a verified document as Excel | yes |
| GET | /exports/registry.xlsx | Download the registry of verified documents as Excel | yes |
| GET | /documents/{id}/audit | Who changed what in a document, and when | yes |
| POST | /telegram/link-code | A one-time link and QR code that connect Telegram (valid for 15 minutes) | yes |
| GET | /telegram/link | Whether Telegram is connected, the user name and the date | yes |
| DELETE | /telegram/link | Disconnect Telegram, answers 204 | yes |
| GET | /vat-rates | VAT rates with the dates they apply | no |
| POST | /categories | Create a category | yes |
| GET | /categories | List categories | no |
| GET | /meta | Field descriptions, status and check names, time zone and thresholds for the interface | no |
| GET | /ping | Health check | no |

Response codes:

- 400: a line refers to a category or a VAT rate that doesn't exist;
- 401: no token, a broken or expired token, a refresh token that is unknown, already used or expired, wrong email or password at sign-in, or the token's user no longer exists;
- 404: the document doesn't exist or belongs to someone else;
- 409: the email is already registered, or a category with that name already exists; the document was changed in another window (an old `version`); the action isn't available in the document's current status; a document can't be confirmed until its warnings are accepted (the list is in `detail.warnings`);
- 413: the body of an upload is too large;
- 429: a limit is exceeded (see "Rate limits"), the `Retry-After` header says in how many seconds to try again;
- 422: the data failed validation (an amount with more than two decimals or above the limit, a quantity of zero or with more than three decimals, a BIN that isn't twelve digits, an impossible date, a field that belongs to the other document type, a category in a Z-2 line, more than 500 lines), or the period bounds have no time zone or the end comes before the start, or required fields aren't filled in at confirmation, or there are no verified documents to export to Excel or more than 5000 of them, or an upload has no files or more than twenty;
- 503: the file storage is down and an upload had no accepted file (the header `Retry-After: 30`), or a file can't be read from it, or the Telegram bot isn't configured (`POST /telegram/link-code`), or the database does not answer («Сервис временно недоступен, повторите позже», `Retry-After: 5`).

## Rate limits

Fixed-window counters live in Redis; a window starts with the first action.

| What | Limit |
|---|---|
| Sign-in: failed attempts per "address + email" pair | 5 a minute |
| Sign-in: all attempts from one address | 20 a minute |
| Registrations from one address | 10 an hour |
| Accepted files of a user (web and Telegram together) | 100 an hour |
| "Recognise again", a type change that parses again and "Reprocess all" (one press) | 30 an hour |
| A user's documents in "uploaded" and "processing" | no more than 200 at once |
| Telegram link code | 10 an hour per user |
| `/start` with a wrong code | 10 an hour per Telegram account |
| The instruction to an unlinked user in the bot | 1 a minute per chat |

- A refusal is 429 with `Retry-After` and the text «Слишком много запросов, повторите через N секунд (минут)». A successful sign-in doesn't spend the pair limit, and a block covers only the "address + email" pair, so someone guessing from another computer doesn't lock the owner out.
- Only accepted files spend the upload limit: duplicates and rejected files don't count. In the upload response a file over the limit has `error` «Превышен лимит загрузок» and `retry_after` in seconds; if every file of a request is rejected by a limit, the answer is 429. The web interface doesn't give such files up: they wait in the list («Превышен лимит загрузок. Продолжу в 14:32») and are sent by themselves, and a waiting file can be removed. The bot replies «Превышен лимит загрузок, повторите через N минут» and doesn't download the file.
- The cap of 200 documents is counted in the database and works without Redis. It also covers "Recognise again" and a type change that parses again. "Reprocess all" sends as many as fit, the oldest first, and reports `count` and `total`; the interface shows «Отправлено 150 из 230. Остальные отправьте, когда эти распознаются».
- Without Redis the other limits are not applied, and this is logged.
- The client address comes from the connection. `X-Forwarded-For` is read only if the connection comes from an address in `TRUSTED_PROXIES` (addresses and networks separated by commas, for example `10.0.0.5,172.18.0.0/16`), and the rightmost untrusted address is taken. **In Docker on a Mac** the application sees every request from the single Docker gateway address (checked: `172.17.0.1`), so the per-address limits are shared there: 20 sign-in attempts a minute and 10 registrations an hour for the whole team. To count them separately, put a reverse proxy in front of the application that writes the real address into `X-Forwarded-For`, and add its address to `TRUSTED_PROXIES`.

## Examples

All requests below are sent with the `Authorization` header.

Entering a receipt. `type` is `receipt` or `z2`, `fields` holds the header fields and `lines` the lines. Everything is optional, so a half-filled draft can be saved. A field of the other type is a 422. A date and time without a time zone, as printed on a receipt, is read in `APP_TIMEZONE`, and one with a zone is converted to it. A line's `quantity` is 1 if you leave it out. `discount` on a line and on the receipt is optional, and the amount of a line is meant to be quantity × price − discount. The service checks the arithmetic, the total, VAT, the BIN and more by itself (see "Checks" below), and computes an empty receipt total from the lines. With `confirm: true` the document is created verified straight away (see "Confirmation").

You don't specify the owner; the service takes it from the token.

```json
POST /documents

{
  "type": "receipt",
  "fields": {
    "seller_name": "Magnum",
    "seller_bin": "000740001307",
    "issued_at": "2026-09-26T19:12:03",
    "total": 650,
    "payment_method": "card"
  },
  "lines": [
    {"name": "milk", "quantity": 2, "price": 225, "amount": 450, "category_id": 1},
    {"name": "bread", "price": 200, "amount": 200}
  ]
}
```

The response is the saved document. Every value comes with its confidence (0 to 1) and its source: `user` for what a person typed, `computed` for what the service filled in itself (the default quantity), and in later stages `ocr_llm`, `ocr_rules` and `qr`. All fields of the type are listed, the empty ones with nulls. Amounts and quantities are strings, so no precision is lost. `status_name` is the status in Russian for the interface. `registry` holds the columns of the registry table, the same for a receipt and a Z-2. `checks` are the results of the checks (see "Checks" below), and `pages` stay empty until files can be received.

```json
201 Created

{
  "id": 1,
  "type": "receipt",
  "status": "needs_review",
  "status_name": "требует проверки",
  "source": "manual",
  "version": 1,
  "confirmed_at": null,
  "warnings_count": 0,
  "registry": {
    "doc_number": null, "doc_date": "2026-09-26", "counterparty_name": "Magnum",
    "counterparty_bin": "000740001307", "total": "650.00", "vat_total": null
  },
  "fields": {
    "seller_name": {"value": "Magnum", "confidence": 1.0, "source": "user"},
    "issued_at": {"value": "2026-09-26T19:12:03+05:00", "confidence": 1.0, "source": "user"},
    "total": {"value": "650.00", "confidence": 1.0, "source": "user"},
    "rnm": {"value": null, "confidence": null, "source": null}
  },
  "lines": [
    {
      "id": 1,
      "position": 1,
      "fields": {
        "name": {"value": "milk", "confidence": 1.0, "source": "user"},
        "quantity": {"value": "2.000", "confidence": 1.0, "source": "user"},
        "price": {"value": "225.00", "confidence": 1.0, "source": "user"},
        "amount": {"value": "450.00", "confidence": 1.0, "source": "user"},
        "category_id": {"value": 1, "confidence": 1.0, "source": "user"}
      }
    }
  ],
  "checks": [
    {"code": "REQUIRED_FIELDS", "result": "passed", "message": null, "fields": [], "details": null},
    {"code": "LINES_TOTAL", "result": "passed", "message": null, "fields": [], "details": null},
    {"code": "QR_MATCH", "result": "skipped", "message": "Сверка с QR-кодом недоступна", "fields": [], "details": null}
  ],
  "pages": []
}
```

(The example is shortened: the real response lists every field.) A new document starts as `needs_review`. Confirmation is described below: `POST /documents/{id}/confirm`, or `confirm: true` in the request itself.

Entering a Z-2 delivery note. The field codes follow the form: `qty_released` is column 6, `amount_with_vat` column 8, `vat_amount` column 9, and `line_no` (column 1) is the position if you leave it out. A Z-2 line has no category. The organisation in the header of the form is the counterparty of the document. `vat_rate` is a code from `GET /vat-rates`.

```json
POST /documents

{
  "type": "z2",
  "fields": {
    "org_name": "ТОО Поставщик",
    "org_bin": "000740001307",
    "doc_number": "15",
    "doc_date": "2026-03-01",
    "recipient_name": "ИП Иванов",
    "total_amount_with_vat": 120000,
    "amount_in_words": "Сто двадцать тысяч тенге 00 тиын",
    "prices_include_vat": true
  },
  "lines": [
    {"name": "Цемент", "unit": "меш", "qty_to_release": 10, "qty_released": 10, "price": 6000, "amount_with_vat": 60000, "vat_amount": 6428.57, "vat_rate": "vat16"},
    {"name": "Песок", "qty_released": 20, "price": 3000, "amount_with_vat": 60000}
  ]
}
```

Documents come back as a registry: in pages, with filters, search and sorting. Set the page size and offset with `limit` (1 to 100, 20 by default) and `offset`. Filters:

- `type` (`receipt`, `z2`), `status` (repeatable: `?status=needs_review&status=verified`), `source` (`web`, `telegram`, `manual`);
- `date_from` and `date_to`: the document date, both bounds included (`date_to=2026-03-31` includes 31 March);
- `counterparty`: twelve digits look for a BIN/IIN exactly, anything else is a part of the name, case-insensitive;
- `q`: a case-insensitive search through the number, the counterparty's name and BIN and the line names (`%` and `_` are searched as they are);
- `has_warnings` (`true` or `false`), `ids` (`?ids=3,5,8`);
- `sort`: `date`, `uploaded_at` or `total`, with a minus for descending; `-uploaded_at` by default, newest first.

The answer has `items`, with each document in full, `total_count`, the number of documents that match, and `verified_count`: how many of them (with the same filters but without `status`) would go to Excel: a number worth showing on the "Registry to Excel" button. Every document has a `registry` block with the columns of the table (number, date, counterparty, BIN/IIN and amounts), the same for a receipt and a Z-2.

```
GET /documents?status=needs_review&date_from=2026-03-01&date_to=2026-03-31&q=milk&sort=-total
```

Editing a document. It works only while the status is `needs_review`, and the request has to say which `version` you saw. Only the fields you send change, and `null` clears a field. `lines` replaces the list: a line with an `id` is updated, one without an `id` is added, and one that isn't in the list is deleted. A line describes itself in full, so a value you leave out of it becomes empty. The response is the whole document after the change.

```json
PATCH /documents/1

{
  "version": 1,
  "fields": {"total": 700, "seller_name": null},
  "lines": [
    {"id": 1, "name": "milk", "quantity": 2, "price": 230, "amount": 460},
    {"name": "cheese", "price": 240, "amount": 240}
  ]
}
```

- If the document was changed after the version you saw (another browser tab, say), you get 409 "Документ изменён в другом окне, обновите страницу" and nothing is saved. Every change raises `version` by one.
- In any other status you get 409 "Действие недоступно в статусе <name>".
- A value that changed gets confidence 1.0 and the source `user`. The values you didn't touch keep their own confidence and source.
- A request after which nothing differs from what is stored isn't a change: the version doesn't grow and the journal gets no entry.
- A line `id` that isn't one of the document's lines, a repeated one, or a field the type doesn't have gives 422 with the place of the error, such as `["body", "lines", 0, "id"]`.
- A category or a VAT rate that doesn't exist gives 400. The whole edit runs in one transaction, so nothing changes, journal included.

Checks. Every time a document is created or changed, the service checks it again and puts the result in `checks`. A check has a code, a result (`passed`, `failed`, or `skipped` when there isn't enough data), a message in Russian and the paths of the fields it concerns, for example `fields.total` or `lines[2].amount`. `warnings_count` is the number of failed checks plus the number of doubtful fields, that is, those with a confidence below `CONFIDENCE_THRESHOLD` (0.8 by default).

| Code | What it checks |
|------|----------------|
| `REQUIRED_FIELDS` | the required fields are filled in |
| `LINE_ARITHMETIC` | for a receipt line, quantity × price − discount = amount. A cash register prints the amount rounded either to the tiyn or to whole tenge (weighed goods), so both roundings pass. Z-2 is strict: 0.01 ₸ |
| `LINES_TOTAL` | the lines' sum less the receipt discount equals the total; for Z-2 the totals of columns 5, 6, 8 and 9 equal the sums of the lines |
| `NO_LINES` | the document has no lines. A receipt without lines can be confirmed, but its amount doesn't reach the breakdown by category |
| `VAT_AMOUNT` | a line's VAT equals the amount with VAT × p / (100 + p) for its rate p (zero for "no VAT" and "0%"); for a receipt, "of which VAT" equals the sum of the lines' VAT |
| `VAT_RATE_DATE` | a line's rate was in force on the document date (12% until 31.12.2025, 16% from 01.01.2026) |
| `BIN_CHECKSUM` | the BIN/IIN check digit |
| `WORDS_MATCH` | Z-2: the amount and the quantity in words (Russian and Kazakh) equal the totals |
| `QR_MATCH` | receipt: comparison with the QR code; always `skipped` for now, recognition will read QR codes |
| `DATE_RANGE` | the date isn't before 01.01.2015 and isn't later than tomorrow |
| `DUPLICATE` | "Looks like a duplicate of document No. N". For a receipt the fiscal sign matches, or the seller's BIN, number, date and total; for Z-2 the organisation's BIN (its name without a BIN), number and date. Only the later document gets the warning, and it is compared with documents in "needs review" and "verified" |

The service computes some values itself, and their source is `computed`: an empty receipt total (the lines' sum less the discount), the Z-2 totals, the VAT rate of a Z-2 line from its amounts (a dash in column 9 means "no VAT", a zero means "0%") and the "price includes VAT" flag. A computed receipt total is shown as a doubtful field (confidence 0.5): check it against the paper receipt. If you send a computed field in a `PATCH`, it is pinned as entered by you (source `user`, confidence 1.0) and isn't recomputed any more. A cleared field is computed again.

Checks are also recomputed without an edit of yours: when the VAT rate reference changes (`manage.py`), when a document that a duplicate warning pointed to is deleted, and when an edit of an earlier document makes a later one look like it. The document's version doesn't rise because of this. The checks of a verified document stay as they were until it is returned to review.

Confirmation. A person confirms, and only the warnings they saw: `acknowledged_warnings` lists their codes. An up-to-date `version` is required.

```json
POST /documents/1/confirm

{"version": 3, "acknowledged_warnings": ["LINES_TOTAL"]}
```

- 200: the document is `verified`, has `confirmed_at`, and the journal gets a `confirmed` entry with the list of accepted warnings.
- 422: required fields aren't filled in, or the document has no type. `loc` names the field: `["fields", "issued_at"]` or `["lines", 0, "name"]`.
- 409: there are failed checks that aren't in `acknowledged_warnings`. `detail.warnings` holds all current warnings (`code`, `message`, `fields`) so the interface can rebuild its dialog. If a new warning appeared while you were deciding, confirmation also returns 409. Doubtful (yellow) fields don't block confirmation. The same 409 comes for an old `version` and for a document that isn't in `needs_review`.
- After "unconfirm" the warnings have to be accepted again.

`POST /documents` accepts `confirm: true` and `acknowledged_warnings`: the document is created verified straight away, and if the rules are broken (422 or 409) it isn't created at all.

Returning a verified document to review. Without it a verified document can't be edited.

```
POST /documents/1/unconfirm
```

The answer is the document, now `needs_review`, with a higher `version`. For a document in any other status the answer is 409.

The journal. Every change leaves an entry made in the same transaction as the change.

```json
GET /documents/1/audit

[
  {
    "id": 1, "created_at": "2026-09-26T14:12:05Z", "actor": "user", "action": "created",
    "field_path": null, "old_value": null, "new_value": null,
    "details": {"source": "manual"}, "request_id": "9b1c0f0e-..."
  },
  {
    "id": 2, "created_at": "2026-09-26T14:20:41Z", "actor": "user", "action": "field_changed",
    "field_path": "fields.total", "old_value": "650.00", "new_value": "700.00",
    "details": null, "request_id": "3f7a52d1-..."
  }
]
```

`field_path` is `fields.<code>` for a header field, `lines[2].price` for a value in a line (positions count from 1, and Z-2 lines use the form's codes) and `lines.order` when lines were reordered. The actions are `created`, `field_changed`, `line_added`, `line_deleted`, `unconfirmed` and `deleted`; later stages add more. `request_id` is the one from the `X-Request-ID` header of the request that made the change, so the entry can be found in the logs.

Deleting a document. Only its owner can do it, in any status. The document goes away together with its lines, and the response has no body.

```
DELETE /documents/1
```

```
204 No Content
```

If the document doesn't exist or belongs to someone else, the answer is 404, the same as for `GET`. The journal doesn't go away: it gets a `deleted` entry that holds the whole document (the filled fields with their confidence and source, and the lines), enough to restore it by hand. The journal of a deleted document is no longer reachable through the API.

Spending summary. Sums the line amounts of receipts by category over a period and sorts by amount. The bounds are optional; without them it covers all time.

```
GET /documents/stats?period_start=2026-09-01T00:00:00Z&period_end=2026-10-01T00:00:00Z
```

```json
200 OK

[
  {"category_name": "food", "total_expenses": "12400.00", "items_count": 23},
  {"category_name": "drinks", "total_expenses": "3200.00", "items_count": 8},
  {"category_name": null, "total_expenses": "750.00", "items_count": 3}
]
```

The start of the period is included and the end isn't. That way neighbouring periods don't overlap and a receipt on the boundary isn't counted twice. The period is compared by the receipt's date and time as a moment. Lines without a category get their own row with `category_name` set to `null`. Only verified receipts count; add `include_unverified=true` to include those that wait for review. Z-2 delivery notes, lines without an amount and other users' receipts are never counted. A discount on the whole receipt is spread over its lines in proportion to their amounts (the tiyn are divided without loss), so every category shows what was really spent. A receipt without lines goes to "no category" with its whole total.

Excel export. Only verified documents are exported: the file goes on to other people, and a person must have confirmed the data in it.

```
GET /documents/1/export.xlsx
GET /exports/registry.xlsx?date_from=2026-03-01&date_to=2026-03-31&type=receipt
```

- One document: a "Документ" sheet with "field, value" pairs on top (all the fields of the form for a Z-2) and the lines below with column headings. The file name is `Чек_55_2026-03-10.xlsx` or `З-2_7_2026-03-10.xlsx`, and without a number `Чек_<id>_<date>.xlsx`; Cyrillic goes into `Content-Disposition` through `filename*`. A document that isn't `verified` gives 409.
- Registry: the sheets "Документы" and "Позиции" with no extra rows on top (they can be loaded into an accounting system) and a "Сведения" sheet with the export date, the filters and the number of exported and left-out documents, so it's clear why there are fewer than on screen. It takes the registry filters except `status`, `sort`, `limit` and `offset`. With no verified documents the answer is 422 "В выборке нет проверенных документов" (never an empty file), with more than 5000 it is 422 "Сузьте период: в выборке больше 5000 документов".
- Amounts and quantities are numbers with the formats `#,##0.00` and `#,##0.###` (a Russian Excel separates thousands with a space), dates are Excel dates, and a receipt's time is shown in `APP_TIMEZONE`. The receipt discount and a line discount stand in a "Скидка" column as printed on paper: Excel doesn't spread them, unlike the spending summary. Rate and category names replace their codes. Headings are frozen and the tables have an autofilter.
- Text is always stored as text: a line name "=1+1" from a recognised receipt won't turn into a formula. Control characters are stripped from text.

VAT rates. The reference is shared by all users and has no roles, so it isn't changed through the public API. It's read with `GET /vat-rates` and changed with a command:

```bash
docker compose exec api python manage.py vat-rates list
docker compose exec api python manage.py vat-rates add --code vat10 --name "10%" --percent 10 --from 2027-01-01
docker compose exec api python manage.py vat-rates close --code vat16 --to 2026-12-31
```

```json
GET /vat-rates

[
  {"code": "vat16", "name": "16%", "percent": "16.00", "valid_from": "2026-01-01", "valid_to": null},
  {"code": "vat12", "name": "12%", "percent": "12.00", "valid_from": null, "valid_to": "2025-12-31"},
  {"code": "novat", "name": "Без НДС", "percent": null, "valid_from": null, "valid_to": null}
]
```

`valid_from` and `valid_to` are included in the period, and an empty one means no limit. Five rates are added by a migration: 12% until 31.12.2025, 16% and 5% from 01.01.2026, 0% and "no VAT".

Uploading files. `files` is a multipart field with one to twenty files (JPG, PNG, HEIC or PDF, up to 10 MB each; a PDF up to 10 pages and not password protected; an image up to 50 megapixels). The format is read from the content, not from the name. The answer is `202` with a result for every file, in the order they were sent: `created`, `duplicate` (the same file was uploaded before, and the existing `document_id` comes back with its `document_status`) or `rejected` with the reason in `error` (and, for a limit, `retry_after`). If the storage is down and no file was accepted, the answer is `503` with `Retry-After: 30` and the same list. An accepted file becomes a document with the status "uploaded" and the type `unknown`. The worker decodes its pages and moves it to "needs review". Reading the fields from the picture is the next stage, so for now you choose the type and fill the fields in yourself.

```bash
curl -X POST http://127.0.0.1:8000/documents/upload \
  -H "Authorization: Bearer $TOKEN" \
  -F "files=@receipt.jpg" -F "files=@invoice.pdf"
```

```json
[
  {"filename": "receipt.jpg", "result": "created", "document_id": 42, "document_status": null, "error": null, "retry_after": null},
  {"filename": "invoice.pdf", "result": "rejected", "document_id": null, "document_status": null, "error": "PDF содержит больше 10 страниц", "retry_after": null}
]
```

What you can do with such a document. `POST /documents/{id}/type` with `{"version": 3, "type": "receipt"}` chooses the type; anything already filled in under the old type is replaced by empty fields. `POST /documents/{id}/reprocess` with `{"version": 3}` clears the fields and sends the document through the worker again; a type you chose stays, a type the system chose is forgotten. `POST /documents/{id}/manual` with `{"version": 3}` opens a document whose processing failed for manual entry. Each of them answers 409 for an old `version` or a wrong status. The original is at `GET /documents/{id}/file`, a page at `GET /documents/{id}/pages/1/image?variant=original`. A document entered by hand has no file, so `reprocess`, `file` and the images answer 409 or 404 for it.

## Recognition

A worker takes each uploaded document through these stages and saves the result of every one, so after a crash it continues with the first unfinished stage and doesn't call luna6 or the model again for the finished ones:

1. **Preprocessing** of every page: the photo is turned upright (Tesseract finds the orientation), cropped to the sheet if the sheet takes at least a fifth of the frame, straightened, converted to grey with CLAHE. A page that is too small or blurry or dark gets a warning ("Low resolution…", "The photo is blurry, retake it if you can"), but the document is read anyway.
2. **OCR**: luna6 reads the page (up to three pages at once, three attempts with 1 and 2 second pauses). Any failure sends the page to Tesseract, the fallback; the document is marked with `ocr_engine` `luna6`, `tesseract` or `mixed`. luna6 puts handwritten fragments between ⟦ ⟧ marks and writes a table row per line with the cells separated by " | ": otherwise a space would separate both the cells and the thousands, and "Итого 87 79 550,00" could be read as a quantity of 87 or of 79. If there is no text at all, the document gets the status "processing error" with the reason "No text found in the image".
3. **QR code**: the pages are searched for the QR code of a fiscal data operator. The link is only parsed and never opened. Promotional QR codes (payment, loyalty) are ignored.
4. **Type**: by marks in the text (RNM, FP, KKM / "Z-2", "отпуск разрешил"…), otherwise by the model, otherwise by the number of marks. A type you chose is never detected again.
5. **Fields**: the model returns every field with its own confidence under a strict JSON schema (an answer off the schema is repeated once, two in a row switch to the fallback parse). The text is passed as data, with the instruction to ignore anything it says. If the model is down, rules extract the total, date, BIN/IIN and number with confidence 0.5 and no lines. Answers are cached for 24 hours.
6. **Confidence** is the lowest of: the model's own estimate, 0.7 on a Tesseract page, 0.6 if the value isn't in the text or only in handwriting, and 0.4 if the field takes part in a failed check. The value from the QR code beats the one read from the photo (confidence 1.0, source `qr`; the photo's value stays in `qr.replaced`).
7. **Checks** run as for any document, with three added ones: `QR_MATCH` (the receipt against its QR code), `RETURN_RECEIPT` (a return receipt would be counted as spending) and `MULTIPLE_DOCUMENTS` (the file seems to hold more than one document).

The slow-service budget: 45 seconds to read the text and 45 to detect the type and parse; when it is spent the fallback starts at once, so a document never waits for minutes for a sluggish service.

A second sheet of an invoice photographed on its own becomes a separate document without a type, number, date or total. Such a sheet gets `continuation_of`: the document uploaded just before it (within 10 minutes, same source), and the card offers «Присоединить к № N». `POST /documents/{id}/attach` with `{"version": 3, "target_id": 12}` moves its file to document 12 as the next pages, deletes the sheet (its snapshot stays in the journal) and recognises document 12 again, keeping your edits. Uploading the same sheet file again is a duplicate of document 12. In Telegram the same is one button: the summary of a second sheet comes after the summary of its invoice and asks «Присоединить к № 12?», and after attaching the bot sends the summary of the joined invoice.

"Recognise again" keeps what you corrected (the fields you edited, and the lines if you changed them) and extracts everything else anew; if the system finds a different type this time, the old edits are dropped. When luna6 or OpenAI is back, `POST /documents/reprocess-degraded` sends the documents that were read in a fallback mode through the main pipeline again and answers `{count, total, document_ids}` (`count` is smaller than `total` if there wasn't enough room in processing).

## Telegram bot

The bot is the second way to send a document: photographing a receipt and forwarding it in the messenger is quicker than opening the site. Documents are checked and confirmed only in the web application. The bot receives messages by long polling (`getUpdates`), so no public address or webhook is needed, and it runs as a separate process, `python bot.py`.

- **Connecting.** On the "Telegram" screen the user presses "Connect Telegram", opens the one-time link (or scans the QR code) and presses "Start". One Telegram is connected to at most one account and the other way round; a new link of an account replaces the old one and the old chat is told. Only the SHA-256 of the code is stored.
- **Documents.** Photos and files (JPG, PNG, HEIC, PDF up to 10 MB; a multi-page PDF is one document) go through the same function as web uploads, with the source "Telegram"; a duplicate gets a link to the existing document. A file over 10 MB is refused without downloading it. An album gives one document per file and a single reply. The bot works in private chats only; an unconnected user gets instructions at most once a minute and their files are not downloaded.
- **Limits.** The upload limit is shared with the web upload. The bot checks it, and the cap of 200 documents in processing, before downloading a file; in an album the files that didn't fit are listed in the single reply. After 10 wrong link codes in an hour even the right one is refused.
- **The result.** After the first recognition the bot sends a summary: type, number and date, the counterparty with BIN/IIN, total and VAT, the number of lines and of fields to check, the status, a note about the fallback mode and a link to the card, or on failure the reason and advice. If the document has meanwhile been confirmed, deleted or sent to recognition again, the summary is not sent. After "Recognise again" or a type change in the web application there is no new summary. A poor-quality compressed photo gets the advice to send it as a file.
- **Commands.** `/start`, `/help`, `/status` (the last five documents from any channel), `/unlink`.
- **Reliability.** Each update, the long-polling offset and the reply are written to PostgreSQL in one transaction, so a restart neither accepts a file twice nor loses a reply. Replies and summaries live in an outbox table: a worker retries them after 5, 10, 20… seconds (at most 10 minutes), stops for a user who blocked the bot and marks them "expired" after 72 hours. A notification is written in the same transaction as the document's new status. Telegram being down for however long doesn't get in the way of intake and recognition.
- **Liveness.** `bot` answers `GET /health` (port `METRICS_PORT`, 9100) with 503 if there has been no successful `getUpdates` for more than two minutes.

## Web interface

The API serves the interface itself: http://127.0.0.1:8000/ redirects to `/ui/`. It is a single-page application in plain ES modules, with no build step and no framework (the `static/` directory), in Russian, designed for a window of 1280 px or wider; on a narrow screen (for example from a link in the Telegram bot) the screens stack into one column. Its look is described by the design system "Cheques and invoices" (in Russian, "Чеки и накладные"): tokens in `static/css/tokens.css`, styles in `static/css/app.css`, icons in `static/js/icons.js`, the Onest and JetBrains Mono fonts (SIL OFL, license texts next to them) in `static/fonts/`.

- **Sign-in and registration.** A sign-in lasts 30 days in every browser tab: the refresh token lives in `localStorage`, the access token only in page memory. A link to a document card without a session opens the sign-in screen and then the card. If the sign-in stops working mid-task, a "Sign in again" window appears over the screen and nothing typed is lost. "Sign out" signs out in all tabs at once.
- **Upload.** Files can be dropped anywhere in the window. Each file goes in its own request (three at a time) with its own progress; a file that is too big is rejected without being sent. A duplicate links to the existing document and, for one that failed, suggests "Reprocess". Uploading continues while you look at other screens. When the upload limit runs out or 200 documents are already in processing, the remaining files wait with a note saying when they will be sent by themselves. A line under the list says images and text go to luna6 and OpenAI.
- **Registry.** A status summary (a tile sets the filter), filters, search, sorting and pages, all kept in the address, so "Back" from a card returns the same selection. Rows being processed refresh every 3 seconds. New documents (from another tab or the bot) are not inserted into the table by themselves: a "New documents: N, show" banner appears above it. Bulk delete, "Registry to Excel" (with the number of verified documents) and "Reprocess all" for documents read in a fallback mode.
- **Document card.** The image on the left (wheel zoom, drag, pages, original / processed), fields, lines and checks on the right; the border between them can be dragged. Uncertain fields are yellow with a percentage, fields of failed checks red with the text of the check. Edits are saved automatically when you leave a field or a cell (there is no Save button), and a deleted line can be restored for 5 seconds. The "OCR text" tab highlights the value of the selected field, "History" shows the journal. At the bottom are the actions for the status: Confirm (with the warnings window), Unconfirm, Reprocess, Change type, Fill manually, Download Excel, Delete.
- **Manual entry.** The same form without an image: "Save" and "Save and confirm". Leaving a filled form asks for confirmation.
- **Expenses.** Spending by category over a period (this month, last month, this year or your own dates; the end is included) with a share and a total, optionally with unverified receipts. Return receipts are not subtracted yet.
- **Telegram.** Connecting by link or QR code with a countdown: the screen notices the link by itself, shows the name and the date, and disconnecting asks for confirmation. Without a configured bot there is nothing to connect.

Interface security: the `Content-Security-Policy` header (`default-src 'self'`) is set only on the interface pages, so Swagger at `/docs` works as before. The interface has no inline scripts, no `style` attributes and no resources from other domains, and data is rendered without `innerHTML`.

## Data schema

Fifteen tables:

- `users`: email (unique regardless of letter case), password hash, registration time;
- `documents`: one row per document: its owner, type (`receipt`, `z2`), status, source (`manual`, `web`, `telegram`), a version for edits, the uploaded file (name, format, SHA-256, number of pages), the number of the recognition run, who chose the type (`type_source`) and the reason of a processing error, the OCR engine and the parse mode, what recognition found besides the fields (QR data, flags), all fields in `fields` (JSONB, each as value, confidence and source), and a few columns copied from the fields for filters and sorting (number, date, counterparty name and BIN, total, VAT total, fiscal sign);
- `document_lines`: the lines of both types in one table, with the confidence and source of every value;
- `document_pages`: one row per page of an uploaded file: the keys of the original and the processed image, the recognised text, the OCR engine and the quality warnings; written by the worker;
- `document_stage_results`: the result of each recognition stage (QR code, type, extracted fields, and what to keep on recognising again) for a run number;
- `document_checks`: the results of the checks, one row per check of a document (`details` holds the numbers of similar documents for `DUPLICATE`);
- `document_audit`: the journal of changes;
- `vat_rates`: the VAT rates and the dates they apply;
- `categories`: the list of categories, shared by all users;
- `refresh_tokens`: hashes of issued refresh tokens, with their owners and expiry times;
- `telegram_links` and `telegram_link_codes`: the link between an account and Telegram, and the SHA-256 of a one-time code;
- `telegram_updates` and `telegram_state`: the bot's handled updates (with the results of album files) and the long-polling offset;
- `notifications_outbox`: the bot's replies and the summaries about documents, with the delivery status, the number of attempts and the time of the next one.

The foreign keys from documents to users, from lines, pages and checks to documents, and from refresh tokens to users are `ON DELETE CASCADE`. So when a document is deleted, Postgres removes its lines in the same transaction, and the code only has to delete one row. Deleting a user takes their documents and tokens with them in the same way. `document_audit` has no foreign key to `documents` on purpose, so the journal outlives a deleted document. It belongs to a user (`owner_id`) and goes away with them.

Lines are read with a `LEFT JOIN` on categories in the summary, so a line without a category doesn't disappear; its `category_name` is just empty.

The category list is filled by a migration: sixteen categories, enough for an ordinary supermarket receipt. New ones are added through the API.

## Design decisions

**Passwords are stored only as argon2 hashes.** Argon2 is deliberately slow and memory-hungry, so brute-forcing passwords from a leaked database takes a lot of time and money. The hash never appears in API responses: user data has its own response model that simply doesn't include it.

**JWT instead of sessions.** The token holds the user id and an expiry time, signed with a secret key. To check a request, the server only verifies the signature and doesn't need to hit the database. The downside of JWT is that an issued token can't be revoked before it expires, which is why the lifetime is short, 15 minutes, and there's a refresh token so you don't have to sign in that often.

**The refresh token is stored in the database as a hash.** It's a random string from `secrets`. A JWT wouldn't help here: the token has to be looked up in the database anyway, or it couldn't be revoked on sign-out. Only its SHA-256 goes into the table, so a leaked database is useless for signing in. Passwords use slow argon2, but a fast hash is enough here: a long random string can't be brute-forced, and the token has to be found by its hash on every refresh.

**Refresh token rotation.** Every refresh deletes the old token and gives the client a new one. The delete and the expiry check are a single `DELETE ... RETURNING` query, so two simultaneous requests with the same token can't both get a new pair. Deleting the old token and saving the new one happen in one transaction, and if the save fails, the old token keeps working.

**The document's owner comes from the token.** There is no `user_id` field in the request body. If there were, anyone could put in someone else's id and create documents in their name. The server reads the id from the signed token, and the client can't change it.

**Someone else's document returns 404, not 403.** A 403 would say "this document exists, but it isn't yours", confirming that it exists, and by walking through ids you could find out how many documents there are. A 404 looks the same for a document that belongs to someone else and one that doesn't exist, so it gives nothing away. Every document query filters by `user_id` right in SQL, so the code never even touches other people's data. The journal is read the same way.

**The same answer for a wrong email and a wrong password.** If "no such email" and "wrong password" were different responses, you could check whether a particular person has an account. So both cases return the same thing: 401, "wrong email or password". The response time is the same too. If the email is unknown, the password is checked against a precomputed dummy hash made with the same argon2 settings, so sign-in always runs exactly one argon2 check, and a slightly faster answer doesn't give away that the account doesn't exist.

**Separate models for registration and sign-in.** Registration checks that the password is 8 to 128 characters long. Sign-in only checks the upper limit. If sign-in also enforced the minimum, a short password would get a 422 instead of a 401, and the response would hint at the password rules. The upper limit applies everywhere: argon2 is slow, and a password several megabytes long would tie up the server.

**Which foreign key failed is read from the constraint name.** When a document is created or edited, the database can refuse for three reasons: a category doesn't exist, a VAT rate doesn't exist, or the user doesn't exist (for example, they were deleted while their token was still valid). Postgres reports which constraint failed, and based on its name the service answers 400 for the first two and 401 for the last one.

**NUMERIC instead of float for money.** `float` stores numbers in binary, and some decimal fractions can't be written in it exactly. That's where the classic `0.1 + 0.2 = 0.30000000000000004` comes from. On one receipt you won't notice, but across many transactions the error adds up. `NUMERIC` stores decimals exactly.

**Fields are stored as JSON, and some of them are copied into columns.** A receipt and a Z-2 have different fields (a dozen against about thirty), and the set keeps changing. A column for each would mean a migration for every change, so all fields of a document live in one `fields` column of type JSONB, each as `{value, confidence, source}`. Filters and sorting want ordinary indexed columns, though, so the few fields the registry needs (number, date, counterparty name and BIN, total, VAT total, fiscal sign) are also copied into columns. One function makes the copy on every write, and it is never edited separately, so the two can't disagree.

**One table of lines for both document types.** A receipt line and a Z-2 line share most of their data: name, quantity, price, amount, VAT. They live in one table, and the Z-2 graph names exist only in the API: graph 6 ("released") is stored in `quantity` and graph 8 ("amount with VAT") in `amount`. That way the registry, the search by line name and the Excel export are written once. Positions are unique within a document, but the check runs at the end of the transaction, so lines can swap places in one edit.

**Every value carries its confidence and source.** Recognition, which comes in later stages, won't be right every time, and the person has to see which fields to look at. So each value is stored with a confidence from 0 to 1 and a source: `user` for what a person typed, `computed` for what the service filled in itself (the default quantity of 1), and later `ocr_llm`, `ocr_rules` and `qr`. A value a person changes becomes `user` with confidence 1.0, and the values they didn't touch keep what they had.

**Two queries instead of N+1 when reading a list.** If you fetch the documents and then query each document's lines in a loop, twenty documents cost twenty-one database queries. Here it's two: first the documents, then the lines for all of them at once with `ANY`, grouped by document in Python. The total for the page is one more query.

**TIMESTAMPTZ instead of TIMESTAMP.** `TIMESTAMPTZ` stores a point in time in UTC and returns it in whatever time zone is needed. `TIMESTAMP` stores just the numbers on the clock with no zone, so two moments from different zones become indistinguishable. That's why the period bounds of the summary are accepted only with an explicit time zone. Otherwise the database would fill in the zone from the connection settings, and the result would depend on how the server is configured.

**A time without a zone is read in `APP_TIMEZONE`.** A receipt prints the time with no zone, so you can't demand one from the person typing it. A date and time without a zone is read in the zone from `APP_TIMEZONE` (`Asia/Almaty` by default), and one with a zone is converted to it. The receipt's date in the registry is the local one: a receipt at 01:00 on 2 March in Almaty is still 1 March in UTC. The `tzdata` package is in the dependencies on purpose: the slim Python image has no system time zone database, and older databases still put Almaty at UTC+6 instead of UTC+5.

**Validation on two levels.** Pydantic rejects bad data at the API boundary and returns a 422 naming the field. `CHECK` constraints in the database keep garbage out of the tables even if someone writes to them bypassing the API, from a script or psql.

**A value that passed the schema can't break the database.** The limits in the schemas match the columns: amounts up to 9 999 999 999 999,99 with two decimals, quantities with three, years from 1900 to 2100, a BIN of exactly twelve digits. Text can't contain the NUL character or a lone surrogate, because Postgres refuses those in text and in JSON, and without a check such a string would end in a 500. An error in the data is always a 422 that names the field. A BIN with a wrong check digit is still saved: that is a remark for the person (the checks of the next stage), not a reason to refuse a recognised document with a typo in it.

**Connection pool.** Opening a connection to Postgres takes tens of milliseconds, while a query itself takes about one. Opening a connection per request would spend almost the whole response time on that, and under load the database would drown in new processes. The pool keeps connections ready: a request takes a free one, does its work and gives it back.

**Edits are protected by a version and a row lock.** Two windows with the same document open must not overwrite each other. Every document has a `version` that grows with every change, and `PATCH` has to say which version it saw. The document's row is locked with `SELECT ... FOR UPDATE` for the length of the edit, so two simultaneous edits go one after the other: the second sees the new version and gets 409, and the first one's changes stay.

**An edit changes only what changed.** Fields that aren't in the request aren't touched, and `null` clears a field (Pydantic remembers which fields actually arrived, so a missing field and `null` are different things). Lines are replaced as a list, but by id: a line with an `id` is updated, one without is added, one that is missing is deleted. So the journal can say "the price in line 3 changed from 225 to 230" instead of "everything was deleted and written again", and the values nobody touched keep their confidence and source. A request after which nothing differs isn't a change: the version doesn't grow and the journal gets no entry.

**The journal is written in the same transaction as the change.** An entry exists if and only if the change happened: a rollback removes both. The journal has no foreign key to the documents, so it outlives a deleted document, and the `deleted` entry holds the whole document (filled fields with their confidence and source, and the lines), enough to restore it by hand. Only the owner reads it, and a deleted document's journal can no longer be reached through the API.

**A status changes with one conditional UPDATE.** `UPDATE documents SET status = new WHERE id = ... AND status = ANY(allowed)`: the check and the change can't be separated by another request. When two actions compete for one document (say "confirm" and "recognise again"), the second waits for the row, sees the new status, updates nothing and gets 409 that names the status. The table of allowed transitions follows the specification and lives in code, and asking for a transition outside it is a programming error, not a user error. Every status change also raises the version.

**Receipts became documents without changing ids.** The migration moves every old receipt into a manual receipt document and every item into a line, with the same ids, and moves the sequences past them. So `downgrade` brings the old tables back exactly, and new documents don't clash with migrated ones. A receipt without a total goes to "needs review" instead of "verified", because the total is required for confirmation. `downgrade` stops without changing anything if a document doesn't fit the old tables (no date, a line without a name or with a zero amount, a number that is too large) and names the documents instead of losing data silently. Documents that aren't manual receipts (Z-2 and everything uploaded later) don't fit the old tables and stay.

**Indexes.** The registry filters documents by owner and sorts them by creation time, the summary selects by the receipt's time, and later stages will filter by date and status and look for duplicates by fiscal sign or by BIN, number and date. All of these are indexed together with `user_id`. A search by part of a name uses a trigram index (`pg_trgm`), which works for Cyrillic and Kazakh letters too. Without indexes the database would read the whole table and check every row. With a thousand documents you won't notice; with a million it takes seconds. The price of an index is disk space and slightly slower inserts. The `q` search runs as a union of queries, one per column, so each branch takes its own trigram index. The `scripts/bench_registry.py --confirm` script creates 100 000 documents and times the typical registry queries against the limit of 300 ms for a page of 100 documents.

**Checks are not an edit.** The result lives in `document_checks` and the number of warnings in `documents.warnings_count`. A recheck doesn't raise the version and writes nothing to the journal. Checks are computed in the same transaction as the change, so a rollback removes them too. A verified document isn't rechecked: the person confirmed the picture they saw, and it can only be changed through "unconfirm".

**A person confirms, and only what they saw.** Instead of an "accept all warnings" flag, the client sends the codes of the warnings from its dialog. If a new one appeared while they were deciding (say, the same receipt arrived and the document became "a duplicate"), confirmation answers 409 with a fresh list instead of accepting what wasn't seen. The journal holds exactly what was accepted.

**Computed values never overwrite entered ones.** A total the service computed has the source `computed` and follows the lines. A total that was entered or pinned (you pin one by sending the computed value in a `PATCH`) is never recomputed, and a mismatch with the lines is caught by `LINES_TOTAL`. A computed receipt total is shown as doubtful: without checking it against the paper receipt, a typo in a line would go unnoticed.

**Only the new document sees a duplicate.** The later document gets the warning and the original stays clean. If the original is deleted, or an edit stops two documents from looking alike, the warning goes away: deleting and editing recheck the documents that pointed to them. Locks are taken in ascending order of document number, so two simultaneous saves never wait for each other.

**A document appears only after its file is stored.** At intake the format is read from the signature of the content (not from the name or `Content-Type`), and the size, the number of PDF pages, encryption and the size of an image come from headers only, so the API process never decodes a picture. The original goes to storage first. Then the document row and the journal entry are inserted in one transaction, and only after the commit the job goes to the queue. So there is never a document without a file, and the worker never looks for a row that isn't committed yet. Two simultaneous uploads of one file are settled by the unique index on the owner and the SHA-256: one document is created, the loser removes its object.

**A damaged picture is found by the worker.** A photo cut off in transit has an intact header, so it passes intake. The worker finds the damage when it decodes the file, and the document becomes a processing error with the reason "Файл повреждён". Untrusted files are decoded only in the worker, never in the API.

**The queue holds links, the database holds the truth.** The queue is a Redis Stream with a consumer group; retries wait in a sorted set until their time comes. Losing Redis loses no document: every minute a task puts documents that stayed "uploaded" for more than two minutes back into the queue, so after a flush all of them are processed. A job delivered twice does no harm, because a document is taken by a conditional `UPDATE` ("uploaded" to "recognising").

**A worker writes a result only with its lease.** Taking a document sets a random lease on it, and the result is written only if the lease is still the same. If the document was deleted meanwhile, or taken from a stuck worker by the return task, the late result is dropped and the pages it already wrote are cleaned up. A job is acknowledged only after the result is saved; an unacknowledged one is taken over by another worker after five minutes. A document that nobody has touched for ten minutes while "recognising" goes back to the queue. A document taken more than six times without ever finishing is given up on, so one bad file can't kill workers forever.

**Retries follow a table.** When the storage or the database fails, the document returns to the queue with a delay of 10, 20, 40, 80 and 160 seconds (plus or minus 20%), and after the sixth attempt it becomes a processing error whose text says what to press. Deleting a document is allowed in any status, including while it is processed.

**Periodic tasks don't run twice.** Each one takes a PostgreSQL advisory lock for its transaction, so a second worker skips the run. Once a day expired refresh tokens and Telegram link codes, records of bot updates older than seven days and storage objects older than 24 hours that belong to no document (leftovers of interrupted uploads) are deleted.

**A type chosen by a person is kept.** Without a recognised text the document has no type, so the person chooses it, and it is stored as chosen by the user. "Recognise again" clears the fields and edits but keeps that type, because a type the system got wrong once it would likely get wrong again.

**The bot neither loses nor repeats.** The record that an update is handled, the offset and everything that follows from it (the link, the document, the reply) go in one transaction, and the offset in memory moves only after the commit: if the database fails, Telegram sends the message again. The messages of an album are gathered for two seconds, and until they are accepted the offset stays on the first of them, so after a restart Telegram gives the album again and the files already accepted are skipped.

**A notification is a row in the database, not a call.** The pipeline never talks to Telegram: it writes the notification next to the status, and the sender in a worker takes rows in a short transaction (`FOR UPDATE SKIP LOCKED` plus a lease), sends outside it and records the result. Delivery is at least once: a crash between sending and recording repeats the message.

**What isn't supported yet.** A return receipt looks like an ordinary one, so its amount would be added to the spending instead of subtracted: refunds aren't supported. Comparison with the QR code (`QR_MATCH`) and the PRD rule that a field in a failed check gets a confidence of 0.4 arrive with recognition: for manually entered documents every value has a confidence of 1.0, and the checks themselves show the warnings.

## Logs

Every service (`api`, `worker`, `bot`) writes JSON to stdout, one object per line, so logs can be searched by field. A line has `timestamp` (UTC, ISO 8601), `level`, `service`, `message` and, when they are known, `request_id`, `user_id`, `duration_ms` and a few more fields (`document_id`, `job_id`, `stage`, `external_service` and others) that later stages will use. The level is set by `LOG_LEVEL` in `.env`, `INFO` by default. Migrations write their logs in the same format.

Each HTTP request leaves exactly one line: the method, the path template (`/documents/{document_id}`, not the real address), the status and the duration. Requests that work with one document also carry its `document_id`. Addresses that match no route are logged as `<unmatched>`.

Every response carries an `X-Request-ID` header. If the client sends its own id and it is up to 64 characters of letters, digits and hyphens, the server keeps it. Otherwise it makes up a UUID. The id goes into every log line of that request, including ones written from background threads, so a single search by `request_id` follows a request through the system.

An unexpected error returns 500 with the text `Внутренняя ошибка, код запроса <request_id>` ("Internal error, request code ..."). The traceback and the details go only to the log, under the same id, so the client never sees internals.

Passwords, tokens and keys are never logged on purpose. As a second line of defense, a filter in the log formatter masks anything that looks like a secret (`password=...`, JWT, `Bearer ...`, a Telegram bot token, a password inside a URL) with `***`. The loggers of HTTP clients and of SQL are kept at `WARNING`, because they write request addresses (a Telegram address contains the bot token) and query parameters.

## Dependencies and security checks

`requirements.in` and `requirements-dev.in` list the direct dependencies. `requirements.txt` and `requirements-dev.txt` are generated from them by `pip-compile` and pin every package, transitive ones included, with hashes. So every machine and the Docker image install exactly the same versions. Don't edit the `.txt` files by hand:

```bash
./scripts/lock.sh             # after changing a .in file
./scripts/lock.sh --upgrade   # update everything to the latest allowed versions
```

The script runs inside a `python:3.12-slim` container, so it only needs Docker and gives the same result everywhere. The lock is built for Linux, so packages needed only on Windows (such as `colorama`) are not in it.

`httpx2` in the dev dependencies is deliberate: Starlette's `TestClient` uses it, and with plain `httpx` it only works through a deprecation warning.

Two security checks are part of `./scripts/check.sh` (see below):

- `gitleaks` scans the whole git history for secrets. A test `JWT_SECRET` was committed to the history in the past. It has been removed from the code, but the history stays, so those three old findings are listed by fingerprint in `.gitleaksignore`. Any new finding fails the check. The old key must not be used on a real server. Install it with `brew install gitleaks`;
- `pip-audit` checks the pinned versions against vulnerability databases. A vulnerability that has no fixed version yet goes into `pip-audit-ignore.txt` with a reason and a review date. It runs through `./scripts/audit.sh` (it needs only Docker).

## Checks before main

There is no CI on GitHub: every check runs locally before each push to `main` and before merging a pull request into `main`:

```bash
./scripts/check.sh            # lock files, ruff format, ruff check, mypy, pytest, failure tests, pip-audit, gitleaks
./scripts/check.sh --fast     # only ruff, mypy and pytest, for use while working
```

To have it run on its own, enable the hook once in your clone: `git config core.hooksPath .githooks`. After that `git push` to `main` runs the full `check.sh` and stops the push if anything fails. Pushes to other branches skip it. Merging with the button on GitHub bypasses the hook, so run the script on the branch before merging.

## Tests

```bash
docker compose up -d test_db test_redis test_minio
pip install -r requirements-dev.txt
pytest
```

The tests take the database address and the Redis address from `pytest.ini` (the test database on port 5433, a separate Redis on 6380, the test MinIO on 9002) and never touch the main database. `JWT_SECRET` is generated at random on every run in `tests/conftest.py` and isn't stored anywhere. Before the first test, a session fixture runs `alembic upgrade head` against the test database, so you don't have to apply migrations by hand. The test database lives in memory and comes back empty every time its container is recreated; the fixture rebuilds the schema on the next run. The tests can be started from any directory. A full run takes about three minutes.

Compose reads `.env` as a whole, so even to start only the test services it needs `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `MINIO_ROOT_USER` and `MINIO_ROOT_PASSWORD` to be set there.

Almost all tests are integration tests: real HTTP requests through `TestClient` against real Postgres and Redis. A rule of a schema is checked through the endpoint that uses it, not by a separate unit test. There are only a few unit tests, for logic that can't be reached through the API (secret masking, the table of status transitions, picking the VAT rate on a date, parsing money, BINs and numbers in words). The tests live in `tests/`, one file per resource (`test_auth.py`, `test_categories.py`, `test_documents.py`, `test_documents_patch.py`, `test_documents_delete.py`, `test_documents_stats.py`, `test_document_statuses.py`, `test_document_checks.py`, `test_document_confirm.py`, `test_documents_registry.py`, `test_exports.py`, `test_vat_rates.py`, `test_system.py`, `test_telegram_link.py`, `test_telegram_client.py`, `test_bot.py`, `test_bot_files.py`, `test_bot_albums.py`, `test_notifications.py`) plus `test_amounts.py` and `test_words.py` (money, BIN, numbers in words), `test_config.py` and `test_logging.py`.

What's covered:

- entering a receipt and a Z-2, reading them back, the list with pagination and the type filter, the journal entry of every change, and rejecting invalid values (money, BIN, dates, text the database can't store, fields of the other document type);
- editing: single fields, clearing with `null`, replacing lines by id, reordering, what keeps its confidence and source, an old version (including two simultaneous edits of which exactly one goes through), a wrong status, and the rollback of the whole edit on a bad category or VAT rate;
- deleting with the snapshot in the journal, unconfirming (including two simultaneous requests), and that the table of status transitions matches the specification;
- the VAT rate reference, the `manage.py` command and picking the rate that applies on a date;
- the spending summary: the period boundaries, statuses, spreading the receipt discount over categories without losing a tiyn, a receipt without lines, and that Z-2 and other users' receipts are left out;
- the checks: each one on the examples from the spec (the two lines `2 × 150 = 300` and `1 × 200 = 210`, the BIN `000740001307`, a 12% rate before and after 01.01.2026, the amount in words), both roundings of a cash register, computed totals and rates, duplicates (including after the original is deleted or edited) and the recheck when the VAT reference changes;
- confirmation: required fields, accepted and new warnings, accepting again after unconfirm, creating a verified document that leaves no trace on refusal, and a simultaneous confirm and edit;
- the registry: every filter and sort, case-insensitive search and search with wildcards, the last day of a period and other users' documents;
- Excel: the file opens again, numbers, dates and formats, the file name and `filename*`, only verified documents, the summary sheet, formula protection, and 422 instead of an empty or too large file;
- recognition: retries and the circuit breaker, preprocessing (a page turned by 90° and 180°, a 7° tilt, a sheet on a dark table, the quality warnings), Tesseract (Russian, Kazakh, orientation), the luna6 client and the LLM client against a replaced server (two 503s and a success, a 400 without retries, an off-schema answer), the type detection, the rule-based parser, the confidence rules, the QR code (and that its link is never opened), the assembly of fields, the new checks, and the whole pipeline through the API: the fallback modes, an instruction hidden in the text, resuming after a crash without calling luna6 or the model again, recognising again with kept edits and the bulk action;
- uploading: each format, the format taken from the content and not the name, every error text, the limits (10 MB, 10 pages, 20 files, 50 megapixels), duplicates (also in one request, from two users, after a delete and in a simultaneous race), a body that is too large, a down storage (503) and a down Redis (the upload still succeeds);
- the storage client (retries with the delays of the spec, what counts as unavailable), the queue (one job to one consumer, taking over an unacknowledged job, a flushed Redis, delayed jobs) and original files and page images with their 404 and 503 cases;
- the worker: processing, a damaged file, a job delivered twice, a document deleted before and during processing, a late result of a taken-over document, the retry delays, giving up after six attempts, the heartbeat and a graceful stop; the periodic tasks (a flushed Redis with ten waiting documents, stuck documents, two workers, orphan objects, expired tokens);
- choosing a type, recognising again and filling in manually, including a competing confirm and recognise-again of which exactly one wins;
- registration, sign-in, `/me`, token refresh, single use of a refresh token, an expired refresh token, sign-out, a duplicate email in any letter case, a too long email or password and a too short password;
- that sign-in runs exactly one argon2 check whether the password is right or the email is unknown (the hasher is replaced by a counting wrapper), and that both kinds of failure return identical responses;
- that every protected endpoint returns 401 without a token, and that a token signed with a different key, without `sub`, with a non-numeric `sub` or expired is rejected;
- that a user can't see someone else's document by id, in the list, in the journal or in the summary, and can't edit, unconfirm or delete it;
- Telegram: the Bot API client against a replaced server, linking and unlinking, the bot's commands, accepting files and albums (including a restart in the middle of an album and a database failure), recording summaries, the retry schedule, cancellations, two senders at once;
- configuration: the service refuses to start with a short `JWT_SECRET` and doesn't print it, `.env.example` lists every variable of the spec and contains no secrets, and `.dockerignore` keeps `.env` out of the Docker image;
- logs: the `X-Request-ID` header (kept, replaced when invalid), exactly one record per request with the path template, a 500 for an unhandled error in a sync and an async route with the details only in the log, the request id inside records written from an async route, and that passwords and tokens never reach the logs through the whole sign-in, refresh and sign-out flow.

Browser tests of the interface live in `tests/e2e/` and run on Playwright: the real server is started in a thread on top of the test database and Redis, while luna6, OpenAI and Telegram are replaced. Install the browsers once with `playwright install chromium firefox` (the Playwright version is pinned to the browsers already cached in `~/Library/Caches/ms-playwright`). By default the tests run in Chromium; `E2E_BROWSERS=chromium,firefox pytest` runs both. If a browser is not installed, its tests are skipped. The browser time zone is deliberately set to New York to check that the screen shows Almaty time, and a security policy violation or a script error on the page fails the test. The other tests can be run on their own: `pytest tests --ignore=tests/e2e`.

### Failure tests

These tests start real `api`, `worker` and `bot` processes and "switch off" PostgreSQL, Redis, MinIO, luna6, OpenAI and Telegram one by one: small TCP proxies (`tests/failures/proxy.py`) stand between the processes and the services, and luna6, OpenAI and Telegram are replaced by fake HTTP servers. No container is stopped. A plain `pytest` skips these tests.

```bash
pytest -m failures                                          # only the tests with real processes
pytest -m "failures or scenario" --scenario-report reports/failure-tests.md
```

The second command runs every failure scenario (including the ordinary tests marked `scenario`) and writes a table "scenario, what was checked, result, time" grouped by the sections of the specification, ready to paste into slides. The full `./scripts/check.sh` does this itself. It needs the same test services and Tesseract (without it some scenarios show as skipped).

Before each test the tables and the cache are cleared. Before each test a user is also created automatically and their token is added to requests. Tests that need no such user are marked `@pytest.mark.no_auth`. Test order and repeated runs don't affect the results.

## Plans

- Remembering how you fix a category, so the same item gets it next time.
- A mode that never sends documents to outside services (Tesseract and rules only).
- Checking the QR parameters and the operators' domains against real receipts (the evaluation set of the specification).
- Measuring the upload of 20 files of 10 MB against a real MinIO: `scripts/bench_upload.py --confirm` (the server's own work takes about 0.8 s, writing to storage is added on top).
- A dark theme for the interface.

## License

MIT, see [LICENSE](LICENSE).
