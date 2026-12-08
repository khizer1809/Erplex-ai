# Ask your ERP: a metadata-RAG chatbot that turns questions into safe SQL

Users ask for reports in plain English. The system finds the relevant parts of the database schema, has an LLM write
one SQL query, checks that query in code, runs it read-only as the signed-in user, and returns a table with a short
summary. Follow-up messages ("only last week", "also add the city") change the same report.

Built against a Frappe-based ERP, with one main record type, its child tables and a lookup table. The domain in this
repository (a "Partner Directory" with quotes and calls), its names and its sample data in `data/` are **invented**. The sample files are `data/*.sample.json`; your own `data/*.json` files are never committed.

## Run the tests

```
pip install -r requirements.txt
copy .env.example .env          # cp on macOS / Linux
python -c "import glob, shutil; [shutil.copy(f, f.replace('.sample', '')) for f in glob.glob('data/*.sample.json')]"
python -m unittest tests.test_core
```

The tests make no ERP or AI calls. Node.js is needed for the few that check the chat page.

## Run it against your own ERP

1. Fill `.env` with your ERP address, an API key, your record type and your OpenAI-compatible AI server.
2. Change the table names, value columns and domain words in `config.py`, `context.py` and `rag.py` to match your data.
3. `python ingest.py` reads your field definitions and builds the search index (it writes your own `data/*.json`).
4. In your ERP create a role called `Report Users` and give it to everyone who will use the chatbot (or change
   `CHAT_ROLE` in `webpage/deploy.py`). Then `python webpage/deploy.py doctypes`, then `scripts`, `schedule` and `page`, sets up the ERP side.
5. `python -m uvicorn server:app --host 127.0.0.1 --port 8008`

Do not open the backend to a network without HTTPS: users type their ERP password into it.

## What makes it different from document RAG

The knowledge base holds **no records and no documents**. It holds a description of the **schema**. Retrieval answers
"which tables and columns does this question need?", and the database answers the question itself. Figures come from
SQL, not from the model's memory.

## Architecture

```
Browser (chat UI inside the ERP, or served by the backend)
  |  POST /ask {question, conversation_id}
  v
FastAPI backend
  1. Router LLM       what kind of message is it, and what does it change?
  2. State merge      code (not the model) decides the report's filters, dates and grouping
  3. Retrieval        vector search + keyword search -> fusion -> cross-encoder re-ranking
  4. SQL generation   LLM, with retries that feed the rejection reason back
  5. SQL guard        parse to a syntax tree and allow-list everything
  6. Execution        server-side script in the ERP re-checks and runs it as the user
  7. Post-processing  totals, column order/hiding, summary text
  v
Table + summary + "Showing: ..." line listing the filters that were applied
```

## 1. Ingestion and chunking

Source: the ERP's own field definitions, fetched through its API.

Chunking is **structural, one chunk per schema object**, not fixed-size text splitting:

| Chunk | Content |
|---|---|
| Column | table, label, type, plain-language meaning, exact allowed values for select fields, link target, flag meaning |
| Child table | what it holds, the exact join condition, its column list |
| Child column | as for a column, plus which child table it belongs to |
| Lookup table and column | which link columns point to it and how to join |
| Standard columns | id, created, modified, owner |
| Overview | main table, all its columns, all child tables |
| Business rule | one chunk per rule, written by hand |

Each column's "meaning" is written once by an LLM from the field definition only (no record data), and a hand-written
override file wins over it. In a test of 14 loosely worded questions, the right column was in the top 12 results 9
times with bare facts and 12 times with meanings added.

Ingestion also writes:
- an **allow-list** of tables and columns, used by the SQL guard;
- a **value index**: the most common real values of name-like columns.

The vector collection is rebuilt beside the live one, checked, then swapped in, so a failed run leaves the old data
working.

**Keeping it current:** at most once an hour, after a reply, the backend compares field definitions with the
allow-list. Only new or changed entries are described and re-embedded. No restart.

## 2. Embeddings

- Model: `qwen3-embedding` through an OpenAI-compatible LiteLLM proxy (4096 dimensions).
- Documents are embedded as they are. Queries get an instruction prefix, as the model's authors recommend. On a test
  set the recommended wording found 43 of 46 fields, a custom one found 41.
- Vectors are L2-normalised and stored in ChromaDB with cosine distance (HNSW index).

## 3. Retrieval: hybrid search and re-ranking

1. **Dense search:** the 30 nearest chunks by meaning.
2. **Keyword search:** BM25 (k1 = 1.5, b = 0.75) over the same chunks. Snake-case names are split into words, so an
   exact column name is found even when meaning search misses it.
3. **Reciprocal rank fusion** (k = 60) merges the two lists.
4. **Cross-encoder re-ranking** (`cross-encoder/ms-marco-MiniLM-L-6-v2`) reads the question and each chunk together.
   If the model is unavailable, the fused order is used.
5. The best 12 chunks within a size budget are kept. The overview and **all business rules** are always added.

## 4. Value grounding

People type a first name or a loose spelling. The words of a question are matched (exact, prefix, then fuzzy) against
the value index, and the real stored values are given to the model as hints. Common words are skipped.

## 5. Intent routing

The first LLM call replies with a label and, for data requests, a small JSON object of **only what changed**:

`DATA` · `REPORT` (several tables) · `CHAT` · `ASK` (clarify) · `REMEMBER` · `FORGET`

Models do not always follow a format, so the parser tolerates markdown around labels, finds an instruction buried in a
sentence, accepts bare JSON, and asks once more if there is no label at all.

## 6. Conversation state

The model proposes changes; **code merges them**. Each chat keeps subject, metrics, date range, grouping, filters,
chosen fields, column layout and the last 5 turns.

- A value stays until the user changes or removes it.
- Dates such as "last week" are calculated by code in the business time zone.
- A word with two meanings triggers one clarifying question with buttons.
- The SQL must contain the state's dates, grouping and filters, or it is rejected.
- If nothing changed, the previous query is run again, so repeated requests give the same figures.

Longer context: the last 8 messages are sent as they are, older ones are folded into a rolling summary, and each user
can save standing preferences.

## 7. SQL generation

The prompt holds fixed rules, the retrieved schema chunks, format examples, the conversation state, grounded values
and the user's preferences. Temperature 0.

Each reply passes three checks: the **SQL guard**, **business-rule checks** (for mistakes such as double counting
when two child tables are joined) and **state checks**. A rejection is sent back to the model with the reason, for up
to 3 attempts. If the database itself refuses the query, one simpler rewrite is tried.

For "one table per category" requests, the model writes **one query with a placeholder**, and code runs it once per
value.

## 8. Safety

Model output is treated as untrusted.

**Backend guard** (syntax tree, via `sqlglot`):
- exactly one `SELECT` statement; no writes, schema changes or `UNION`;
- the only subquery allowed is `EXISTS`, under the same table and column rules;
- allow-listed tables and columns only, no `SELECT *`, at most 4 tables;
- only inner or left joins, only along the defined parent-child and link relationships;
- unknown functions are rejected; comments are stripped and identifiers quoted.

**ERP-side script:** checks the user's permission and the query again before running it.

**Identity:** users sign in with their ERP account. Queries and AI calls run under that user's session. Only a hash of
the chat token is stored, sessions expire after 8 hours, sign-in and questions are rate limited, and every query is
logged with the user's name. SQL is never sent to the browser.

**Keys:** with the relay enabled, the AI proxy key is kept in an ERP server script, not on the backend machine.
**Limitation:** when a call to the AI proxy fails, the ERP can record the request headers, **including the key**, in its
Error Log, which ERP administrators can read. Use a key with a small budget that you can replace, and check that log.

## 9. Results and interface

- Count reports get Grand Total rows and columns, calculated by code. Percentages, averages and scores are not added.
- Edit report panel: add fields by fuzzy search, sort, reorder, remove and restore columns.
- Spreadsheet download with protection against formula injection.
- Chat history with automatic titles, rename, delete, pin, search and a link per chat.
- Stop button while a question is being answered; edit, copy, save or share any earlier question with the admin.

## 10. Voice input

The page records audio and sends it to an ERP server script, which calls a Whisper model. The text is put in the input
box for the user to check; it is never sent by itself.

## 11. Where chats are stored

SQLite on the backend, or (`CHAT_STORE=erp`) custom record types in the ERP, written under the user's own session with
owner-only permissions. Records are blanked before they are deleted, because the ERP keeps deleted copies.

## 12. Scheduled reports

When a user schedules a report, its checked query is saved in the ERP with the dates replaced by placeholders, together
with its column layout. A cron server script on the ERP then runs due reports, re-checks every query with the same
rules, saves the result as a chat and emails it to the person who scheduled it. No AI call and no backend are needed
at run time.

## 13. Testing

- 162 unit tests: SQL guard, server-side scripts, totals, state merging, retrieval, parsing of model replies, retries,
  scheduled reports.

## 14. Known limitations

- The summary writer sees a sample of rows plus counts and totals computed in code. Its wording can still be wrong;
  the table is the source of truth.
- Raw SQL is not filtered by the ERP's row-level permissions.
- There is no "this data does not exist" reply from the SQL writer; it may choose a similar column.
- Requests for several separate tables are recognised by set phrases, so other wordings are missed.
- Some SQL features are not available because of the guard.
- Sessions and rate limits are held in memory, so the backend runs as a single process.
- Everyone who signs in or creates a schedule needs to reach the backend; only running a schedule works without it.
- The scheduled-report emails contain report data and are kept in the ERP's email queue.

## Stack

Python, FastAPI, ChromaDB, sqlglot, sentence-transformers, NumPy, SQLite, plain JavaScript, a LiteLLM proxy
(`gpt-oss-120b` for text, `qwen3-embedding` for vectors), Frappe server scripts.
