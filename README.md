# Agentic Procurement Automation

A Slack-based procurement copilot wired to **OpenAI, LangGraph, PostgreSQL, and ERPNext**. Buyers can compare historical suppliers, investigate 3-way invoice mismatches, ask policy questions with citations, and stage Purchase Orders in a thread.

The core rule of the design is simple: **the LLM never writes to ERPNext**. It can read ERP records, run policy search, and stage an immutable proposal in PostgreSQL, but creating or submitting a Purchase Order only happens through deterministic Python code after an authorised person clicks a Slack button.

## What it does

- **Supplier comparisons:** compares recorded suppliers by historical unit price and on-time receipt history, supports exclusions and custom priorities, and saves shortlists so you can follow up with *"choose option 2"*.
- **Conversational order staging:** accepts direct supplier picks or delegated choices, resolves relative dates (*"next Friday"*), asks for missing fields, and handles revisions (*"make that 30 units"*) by superseding the old proposal and updating the Slack card.
- **Policy Q&A (local RAG):** embeds and retrieves sections from `src/procurement_agent/policy/northwind.md` using a local `BAAI/bge-small-en-v1.5` model and refuses answers whose citation IDs don't match retrieved sections.
- **3-way invoice matching:** checks submitted Purchase Invoices against Purchase Order rates and received quantities (`no_purchase_order`, `quantity`, `price`) in pure Python, and lets the research agent combine invoice exceptions, PO details, and policy citations in one pass.
- **Controlled ERP writes:** enforces an approver allowlist, SHA-256 payload fingerprints, atomic state transitions, and two-person submission for orders over `ORDER_SUBMIT_LIMIT` (default `5,000`).

Example thread:

> Which suppliers can provide S-66100? Compare price and delivery history.
>
> Buy 20 units of S-66100 from the cheapest supplier, needed next Friday.
>
> Make that 30 units.
>
> Check INV-DEMO against its purchase order and our invoice-match policy.

`S-66100` is from the supplied Mizan dataset; `ITEM-A` is used in the synthetic unit-test fixtures.

## Architecture

```mermaid
flowchart TD
    A[Slack message / /propose] --> B[Interpret intent + load thread state]
    B -->|Research: compare, explain, policy, invoice| C[LangGraph read-only tool loop]
    C --> D[Lazy ERPNext reads / local policy RAG]
    D -->|More context needed| C
    D --> E[Verify cited IDs & reply]
    B -->|Purchase or revision| F[Validate item, supplier, qty, date]
    F --> G[Stage fingerprinted proposal in Postgres & post Slack card]
    G -->|Authorised button click| H[ApprovalVault atomic claim + ERPNext create/submit]
```

### Key design choices

- **Stateless LangGraph loop:** `src/procurement_agent/agent/graph.py` keeps per-invocation evidence inside `BuyerGraphState` (no closure state, no graph checkpointing). Research is capped at 6 reasoning rounds and 10 tool calls across five read tools: `lookup_sellers`, `compare_suppliers`, `search_policy`, `check_invoices`, and `get_purchase_order`.
- **Lazy ERPNext reads:** `LazyErpRecords` (`src/procurement_agent/erp/records.py`) only queries the ERPNext tables a request actually needs (e.g., policy questions and greetings make zero ERP calls; comparisons skip invoices) and caches them for the duration of the message.
- **Separate stores & relational constraints:** `ConversationStore` (`agent/store.py`) owns multi-turn thread context (`buyer_conversations`, linked to its active proposal via FK), while `ApprovalVault` (`approvals/service.py`) owns `proposals` and `audit_events`. Schema changes are managed with Alembic, including a database check constraint on valid proposal statuses (`proposed`, `approved`, `executing`, `drafted`, `executed`, `rejected`, `superseded`) and FK cascades/indexes.
- **Idempotent, atomic ERP execution:** Slack buttons carry only `proposal_id`. On click, `ApprovalVault.approve_and_execute()` reloads the proposal with `SELECT ... FOR UPDATE`, verifies the approver allowlist and SHA-256 fingerprint, and claims the transition via a conditional `UPDATE ... WHERE status = ...` before calling `ErpNextDraftWriter`.
  - Orders at or below `ORDER_SUBMIT_LIMIT` are drafted and submitted in one click.
  - Larger orders are saved as drafts until a *different* authorised approver clicks **Submit order**.
  - Definite ERPNext 4xx rejections (`ErpRejectedError`) surface the parsed Frappe error message and roll the proposal back so it can be retried; ambiguous 5xx/timeout failures hold the row in `executing` to avoid creating duplicate Purchase Orders.
- **Shared ERPNext HTTP plumbing:** `ErpNextReadClient` and `ErpNextDraftWriter` inherit auth, headers, and Frappe `_server_messages` / `exception` parsing from `ErpNextHttpBase` (`src/procurement_agent/erp/http.py`).

## Tech stack

| Layer | Tools |
| --- | --- |
| Application & domain logic | Python 3.11+, Pydantic, pydantic-settings |
| Agent orchestration | LangGraph, LangChain, `langchain-openai` (`gpt-4.1-mini` default) |
| Policy retrieval (RAG) | `fastembed` (`BAAI/bge-small-en-v1.5`, in-process cosine similarity) |
| Slack interface | `slack-bolt` (Socket Mode), `slack-sdk` (`src/procurement_agent/slack/listener.py`) |
| ERP integration | ERPNext / Frappe REST API, `httpx`, `tenacity` |
| App database | PostgreSQL, SQLAlchemy 2.0, `psycopg`, Alembic |
| Tooling & CI | `uv`, `pytest`, `respx`, `ruff`, `mypy --strict`, GitHub Actions |

ERPNext runs in its own Docker stack (MariaDB + Redis). The app uses a separate PostgreSQL container; policy retrieval runs in-process rather than via a Postgres vector index.

## Local setup

You'll need Python 3.11+, `uv`, Docker Compose, an OpenAI API key, and a Slack app with Socket Mode, message events, a `/propose` slash command, and interactivity enabled.

1. Install dependencies and create your local `.env`:
   ```sh
   make install
   cp .env.example .env
   ```
2. Fill in OpenAI, Slack (`SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_SIGNING_SECRET`, `SLACK_CHANNEL_ID`, `SLACK_APPROVER_USER_IDS`), and ERPNext credentials in `.env`. Adjust `APP_TIMEZONE` and `ORDER_SUBMIT_LIMIT` if needed.
3. Start ERPNext and wait for it to come up:
   ```sh
   make up-erpnext
   make wait-erpnext
   ```
   Finish the initial company wizard at `http://localhost:8080`, then follow [docs/erpnext-discovery.md](docs/erpnext-discovery.md) and seed the demo data with `make seed`.
4. Start the app database, run Alembic migrations, and launch the Slack listener:
   ```sh
   make up-app
   make init-db
   make slack
   ```

ERPNext listens on `http://localhost:8080`; app PostgreSQL is exposed on port `5433`. See [docker/erpnext/README.md](docker/erpnext/README.md) for stack details.

Normal channel messages scope conversation state to `(channel, user, thread_ts)`; `/propose` commands scope per `(channel, user)` and carry context into replies if you continue in the posted message's thread.

## Testing & checks

```sh
uv run pytest -p no:capture
uv run mypy src
uv run ruff check src tests scripts alembic
uv run python scripts/eval_demo.py --live
```

- The unit and write-boundary test suite (79 tests) runs offline using scripted LangChain models, `respx` HTTP mocks, and SQLite. It covers approval concurrency, 4xx vs. 5xx ERP error handling, DB constraints/cascades, lazy ERP loading, 3-way invoice mismatches, policy citations, and Slack delivery/actions.
- `-p no:capture` avoids a macOS Conda/readline capture quirk.
- `scripts/eval_demo.py --live` calls the real configured OpenAI model against synthetic fixtures with a temporary SQLite vault and a recording writer (no Slack or ERPNext connection). The first policy query downloads the local FastEmbed model.

## Scope & caveats

- **Estimates, not live quotes:** prices come from each supplier's latest submitted PO, and delivery metrics reflect past receipts—not live stock, lead times, or confirmed availability.
- **Single-line exact codes:** purchase preparation handles one item per order and requires an exact ERP item code that already has purchase history. Currency conversion, taxes, and stock planning are out of scope.
- **Data provenance:** sample records come from findi360's synthetic Mizan dataset (CC BY 4.0). See [data/mizan/README.md](data/mizan/README.md) and [data/mizan/PROVENANCE.txt](data/mizan/PROVENANCE.txt).
