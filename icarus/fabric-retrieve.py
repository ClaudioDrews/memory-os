#!/usr/bin/env python3
"""fabric-retrieve.py -- Smart retrieval for fabric entries.

Given a query, returns the top N most relevant entries ranked by:
keyword match, project match, agent match, recency, tier, type match, ref chain.

Usage:
    python3 fabric-retrieve.py "billing issue" --max-results 5 --max-tokens 2000
    python3 fabric-retrieve.py "auth module" --agent icarus --project myapp
"""

import hashlib
import json
import sqlite3

import argparse
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

# Profile-aware paths: resolve through scripts/hermes_env when run standalone,
# else fall back to ~/.hermes for the default profile.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
try:
    from hermes_env import hermes_home, fabric_dir
    _HH = hermes_home
    _FD = fabric_dir
except ImportError:
    _HH = lambda: Path(os.environ.get("HERMES_HOME", "").strip() or Path.home() / ".hermes").expanduser()
    _FD = lambda: (_HH() / "fabric" if _HH() != Path.home() / ".hermes" else Path.home() / "fabric")

FABRIC_DIR = Path(os.environ.get("FABRIC_DIR", str(_FD())))
STATE_DB = Path(os.environ.get("STATE_DB_PATH", str(_HH() / "state.db")))

# ── SQLite fabric index (avoids glob+parse on every retrieval) ──────────

_INDEX_COLUMNS = (
    "entry_id", "agent", "type", "title", "summary", "body", "timestamp",
    "tags", "project", "tier", "status", "assigned_to", "refs",
    "duplicate_of", "mtime", "file_path",
)


def _db_value(value):
    """Store a frontmatter value in a TEXT column.

    YAML gives lists for tags/refs (Icarus writes tags as a JSON list) and may
    give dates or numbers for hand-written entries. sqlite3 cannot bind a
    list, and one such entry used to abort the whole index rebuild, which sent
    every recall to the read_recent fallback. Lists and dicts are stored as
    JSON and decoded again by _row_value.
    """
    if value is None:
        return ""
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(list(value) if isinstance(value, tuple) else value)
    return str(value)


def _row_value(value):
    if isinstance(value, str) and value[:1] in "[{":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _fabric_files(fabric_dir: Path):
    """Return [(path, rel_path, mtime)] for every fabric entry file, sorted."""
    files = []
    for d in (fabric_dir, fabric_dir / "cold"):
        try:
            for f in d.glob("*.md"):
                try:
                    files.append((f, str(f.relative_to(fabric_dir)), f.stat().st_mtime))
                except OSError:
                    continue
        except OSError:
            pass
    files.sort(key=lambda item: item[1])
    return files


def _ensure_fabric_index(fabric_dir: Path) -> sqlite3.Connection:
    """Return a connection to state.db with a fresh fabric_index table.

    The index is a cache of the fabric .md files. It is rebuilt whenever the
    set of files or any file's mtime differs from the signature stored with
    the last build, so an entry deleted, renamed or restored with an older
    mtime is never served from a stale row. A table built by an older version
    without the summary/duplicate_of columns is dropped and rebuilt. The
    rebuild runs in a transaction so a partial rebuild never becomes visible.
    """
    conn = sqlite3.connect(str(STATE_DB))
    conn.row_factory = sqlite3.Row

    existing = [row[1] for row in conn.execute("PRAGMA table_info(fabric_index)")]
    if existing and set(existing) != set(_INDEX_COLUMNS):
        conn.executescript("""
            DROP TABLE IF EXISTS fabric_fts;
            DROP TABLE IF EXISTS fabric_index;
            DROP TABLE IF EXISTS fabric_index_meta;
        """)

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS fabric_index (
            entry_id   TEXT PRIMARY KEY,
            agent      TEXT NOT NULL,
            type       TEXT,
            title      TEXT,
            summary    TEXT,
            body       TEXT,
            timestamp  TEXT,
            tags       TEXT,
            project    TEXT,
            tier       TEXT,
            status     TEXT,
            assigned_to TEXT,
            refs       TEXT,
            duplicate_of TEXT,
            mtime      REAL NOT NULL,
            file_path  TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS fabric_fts
            USING fts5(title, body, content=fabric_index, content_rowid=rowid);
        CREATE TABLE IF NOT EXISTS fabric_index_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    """)
    conn.commit()

    files = _fabric_files(fabric_dir)
    signature = hashlib.sha256(
        "\n".join(f"{rel}\t{mtime!r}" for _, rel, mtime in files).encode()
    ).hexdigest()
    stored = conn.execute(
        "SELECT value FROM fabric_index_meta WHERE key = 'signature'"
    ).fetchone()
    if stored is not None and stored[0] == signature:
        return conn  # index is fresh

    # Rebuild in a transaction
    conn.execute("BEGIN")
    conn.execute("DELETE FROM fabric_index")
    for f, rel_path, mtime in files:
        try:
            e = parse_entry(f)
        except OSError:
            continue
        if not e:
            continue
        conn.execute(f"""
            INSERT OR REPLACE INTO fabric_index ({", ".join(_INDEX_COLUMNS)})
            VALUES ({", ".join("?" for _ in _INDEX_COLUMNS)})
        """, (
            f"{e.get('agent','')}:{e.get('id','')}",
            _db_value(e.get("agent", "")),
            _db_value(e.get("type", "")),
            _db_value(e.get("title", "")),
            _db_value(e.get("summary", "")),
            _db_value(e.get("_body", "")),
            _db_value(e.get("timestamp", "")),
            _db_value(e.get("tags", "")),
            _db_value(e.get("project_id", e.get("project", ""))),
            _db_value(e.get("tier", "")),
            _db_value(e.get("status", "")),
            _db_value(e.get("assigned_to", "")),
            _db_value(e.get("refs", "")),
            _db_value(e.get("duplicate_of", "")),
            mtime,
            rel_path,
        ))
    conn.execute(
        "INSERT OR REPLACE INTO fabric_index_meta (key, value) VALUES ('signature', ?)",
        (signature,),
    )
    conn.commit()

    return conn


try:
    from .parsing import parse_entry, _strip_generated_obsidian_sections
except ImportError:
    from parsing import parse_entry, _strip_generated_obsidian_sections

# Letters and digits in any script: "[a-z0-9]+" split "fórmula" into "f" and
# "rmula", and those fragments matched unrelated entries.
_WORD = r"[^\W_]+"

STOP_WORDS = {"the", "a", "an", "is", "was", "are", "were", "be", "been", "being",
              "have", "has", "had", "do", "does", "did", "will", "would", "could",
              "should", "may", "might", "shall", "can", "to", "of", "in", "for",
              "on", "with", "at", "by", "from", "as", "into", "through", "during",
              "it", "its", "this", "that", "and", "or", "but", "not", "no", "if",
              "then", "than", "so", "up", "out", "about", "what", "which", "who",
              "how", "when", "where", "why", "i", "me", "my", "we", "our", "you"}
# Portuguese function words: the agent's users write in Portuguese too, and
# "de", "que", "para" used to count as matches.
STOP_WORDS |= {
    "o", "os", "as", "um", "uma", "uns", "umas", "de", "do", "da", "dos", "das",
    "em", "no", "na", "nos", "nas", "por", "pelo", "pela", "pelos", "pelas",
    "para", "pra", "com", "sem", "sob", "sobre", "ao", "aos", "à", "às", "e", "ou",
    "mas", "que", "se", "é", "foi", "ser", "são", "era", "está", "estão", "estar",
    "ter", "tem", "têm", "há", "qual", "quais", "quem", "como", "onde", "quando",
    "porque", "eu", "você", "voce", "ele", "ela", "eles", "elas", "nós",
    "meu", "minha", "meus", "minhas", "seu", "sua", "seus", "suas", "isso", "isto",
    "esse", "essa", "este", "esta", "aquele", "aquela", "já", "não", "nao", "sim",
    "mais", "menos", "muito", "também", "só", "me", "te", "lhe", "nosso", "nossa",
}

# Contractions of a preposition with an article or pronoun ("neste", "dessa",
# "daquele"), the remaining object pronouns, and the adverbs and discourse
# markers an answer is full of ("apenas", "portanto", "ainda"). They used to
# count as matches: a request to note a staging password recalled the
# PostgreSQL migration note because both say "banco" and "apenas", and the
# backup note because both say "ambiente" and "apenas".
STOP_WORDS |= {
    "mim", "ti", "si", "conosco", "comigo", "contigo", "lhes", "dele", "dela",
    "deles", "delas",
    "neste", "nesta", "nestes", "nestas", "nesse", "nessa", "nesses", "nessas",
    "deste", "desta", "destes", "destas", "desse", "dessa", "desses", "dessas",
    "daquele", "daquela", "daqueles", "daquelas", "naquele", "naquela",
    "naqueles", "naquelas", "num", "numa", "nuns", "numas", "dum", "duma",
    "nisto", "nisso", "disto", "disso",
    "apenas", "somente", "ainda", "então", "entao", "assim", "aqui", "ali", "lá",
    "la", "agora", "sempre", "nunca", "talvez", "certamente", "provavelmente",
    "basicamente", "realmente", "atualmente", "anteriormente", "posteriormente",
    "inicialmente", "finalmente", "portanto", "entretanto", "contudo", "porém",
    "porem", "logo", "ademais", "outrossim", "inclusive", "sobretudo",
    "principalmente", "obviamente", "claramente", "possivelmente",
    "eventualmente", "antigamente",
    "only", "just", "also", "still", "now", "here", "there", "always", "never",
    "maybe", "perhaps", "therefore", "however", "thus", "hence", "moreover",
    "furthermore", "already", "currently", "previously", "initially", "finally",
    "really", "basically", "actually", "certainly", "probably", "possibly",
    "usually", "often", "sometimes",
}

# Frequent general words. They appear in questions about anything ("em 30 dias
# uteis", "o cliente pode comprar") and say nothing about what an entry is
# about, so a match on one of them is not evidence for the gate. Accented and
# unaccented spellings are both listed: tokenize() compares words as written.
COMMON_WORDS = {
    # time and quantity
    "dia", "dias", "hoje", "ontem", "amanhã", "amanha", "semana", "semanas",
    "mês", "mes", "meses", "ano", "anos", "hora", "horas", "minuto", "minutos",
    "tempo", "vez", "vezes", "data", "datas", "segunda", "terça", "terca",
    "quarta", "quinta", "sexta", "sábado", "sabado", "domingo", "feira",
    "úteis", "uteis", "útil", "util", "número", "numero", "números", "numeros",
    "valor", "valores", "preço", "preco", "custo", "custos", "total",
    "quantidade", "muito", "muita", "muitos", "muitas", "pouco", "pouca",
    "poucos", "poucas", "todo", "toda", "todos", "todas", "tudo", "nada",
    "algum", "alguma", "alguns", "algumas", "nenhum", "nenhuma", "outro",
    "outra", "outros", "outras", "mesmo", "mesma", "cada", "qualquer",
    # people and generic things
    "pessoa", "pessoas", "gente", "cliente", "clientes", "usuário", "usuario",
    "usuários", "usuarios", "equipe", "time", "empresa", "empresas", "produto",
    "produtos", "serviço", "servico", "serviços", "servicos", "coisa", "coisas",
    "caso", "casos", "forma", "formas", "jeito", "modo", "maneira", "parte",
    "partes", "ponto", "pontos", "lado", "tipo", "tipos", "exemplo", "exemplos",
    "dúvida", "duvida", "dúvidas", "duvidas", "pergunta", "perguntas",
    "resposta", "respostas", "problema", "problemas", "solução", "solucao",
    "soluções", "solucoes", "tarefa", "tarefas", "trabalho", "trabalhos",
    # generic verbs
    "pode", "podem", "posso", "fazer", "faz", "feito", "feita", "usar", "usa",
    "usado", "usada", "usando", "ter", "tem", "teve", "ficar", "fica", "ficou",
    "dar", "dá", "dado", "ver", "vê", "vi", "dizer", "diz", "disse", "saber",
    "sabe", "querer", "quer", "quero", "precisar", "precisa", "preciso",
    "achar", "acha", "deixar", "deixa", "passar", "passa", "passou", "chegar",
    "chega", "chegou", "começar", "começa", "começou", "terminar", "termina",
    "terminou", "pedir", "pede", "pediu", "enviar", "envia", "enviado",
    "receber", "recebe", "recebido", "comprar", "compra", "comprado",
    "comprou", "vender", "vende", "vendido", "pagar", "paga", "pago",
    "mostrar", "mostra", "ajudar", "ajuda", "tentar", "tenta", "tentou",
    "funcionar", "funciona", "funcionou", "voltar", "volta", "voltou", "mudar",
    "muda", "mudou", "colocar", "coloca", "colocou", "tirar", "tira", "tirou",
    "pegar", "pega", "pegou", "manter", "continuar", "continua", "continuou",
    # generic qualifiers
    "bom", "boa", "bons", "boas", "ruim", "ruins", "melhor", "melhores",
    "pior", "piores", "grande", "grandes", "pequeno", "pequena", "pequenos",
    "pequenas", "novo", "nova", "novos", "novas", "velho", "velha", "primeiro",
    "primeira", "último", "ultimo", "última", "ultima", "próximo", "proximo",
    "próxima", "proxima", "anterior", "certo", "certa", "errado", "errada",
    "diferente", "fácil", "facil", "difícil", "dificil", "importante",
    "necessário", "necessario", "possível", "possivel", "atual",
}
# Naming and reporting words: "se chama", "o nome", "a informação" say nothing
# about what an entry is about, and the [sessions] layer already ignores them.
COMMON_WORDS |= {
    "chama", "chamar", "chame", "chamou", "nome", "nomes", "nomear",
    "informa", "informação", "informacoes", "informações", "informacao",
    "name", "names", "called", "information",
}
COMMON_WORDS |= {
    # time and quantity
    "day", "days", "today", "yesterday", "tomorrow", "week", "weeks", "month",
    "months", "year", "years", "hour", "hours", "minute", "minutes", "time",
    "times", "date", "dates", "monday", "tuesday", "wednesday", "thursday",
    "friday", "saturday", "sunday", "number", "numbers", "value", "values",
    "price", "cost", "costs", "total", "amount", "many", "much", "few", "all",
    "any", "some", "none", "other", "others", "same", "each", "every",
    # people and generic things
    "people", "person", "customer", "customers", "client", "clients", "user",
    "users", "team", "company", "companies", "product", "products", "service",
    "services", "thing", "things", "case", "cases", "way", "ways", "example",
    "examples", "question", "questions", "answer", "answers", "problem",
    "problems", "solution", "solutions", "task", "tasks", "work",
    # generic verbs
    "need", "needs", "want", "wants", "make", "made", "use", "used", "using",
    "get", "got", "know", "think", "see", "look", "say", "said", "tell",
    "told", "ask", "asked", "give", "gave", "take", "took", "keep", "kept",
    "find", "found", "buy", "bought", "sell", "sold", "pay", "paid", "send",
    "sent", "receive", "received", "show", "help", "try", "tried", "change",
    "changed", "start", "started", "stop", "stopped", "end", "ended",
    # generic qualifiers
    "good", "bad", "best", "worse", "worst", "big", "small", "new", "old",
    "first", "last", "next", "previous", "right", "wrong", "different",
    "easy", "hard", "important", "possible", "current",
}

# Words that say how to answer, not what is asked ("Responda em uma frase",
# "Please answer in one sentence"). They travel with the question and an entry
# that quotes the request back carries them too, so a match on one of them is
# not evidence either. Tight set: instruction and format words only, no
# content nouns. tokenize() compares words as written, so accented spellings
# are listed as they are written.
INSTRUCTION_WORDS = {
    "responda", "responder", "responde", "explique", "explicar", "resuma",
    "resumir", "liste", "listar", "informe", "informar", "diga", "escreva",
    "escrever", "detalhe", "detalhes", "breve", "curto", "curta", "longo",
    "longa", "frase", "frases", "texto", "palavras", "linhas", "parágrafo",
    "simples", "direto", "rápido", "favor", "obrigado", "obrigada", "olá", "oi",
    "please", "answer", "explain", "summarize", "summarise", "list", "describe",
    "write", "detail", "details", "brief", "short", "long", "sentence",
    "sentences", "words", "lines", "paragraph", "quick", "quickly", "simple",
    "thanks", "hello", "hi",
}

# Relevance gate: an entry is returned only when the query's own words appear
# in it (text, summary or tags), and enough of them are evidence. A common
# word (COMMON_WORDS), an instruction word (INSTRUCTION_WORDS) or a word most
# entries share (see _shared_tokens) is not evidence. Recency, agent, type and
# project bonuses rank relevant entries; they no longer make an unrelated
# entry relevant.
MIN_MATCHES_SHORT = 1   # queries with up to 3 content words
MIN_MATCHES_LONG = 2    # longer queries

CODE_WORDS = {"function", "bug", "error", "build", "deploy", "test", "code", "fix",
              "commit", "merge", "api", "endpoint", "module", "class", "method",
              "refactor", "debug", "compile", "runtime", "exception", "stack"}

CUSTOMER_WORDS = {"customer", "billing", "support", "ticket", "refund", "account",
                  "subscription", "payment", "invoice", "complaint", "resolution",
                  "escalation", "onboarding", "churn", "retention"}

HANDOFF_WORDS = {"handoff", "review", "reviewer", "pickup", "pending", "relay",
                 "assigned", "assignee", "revise", "revision", "feedback"}


def tokenize(text):
    words = {w for w in re.findall(_WORD, text.lower()) if len(w) > 1}
    return words - STOP_WORDS


def _entry_tokens(entry):
    """Content tokens of an entry's text, summary, title and tags."""
    text = f"{entry.get('_body', '')} {entry.get('summary', '')} {entry.get('title', '') or ''}"
    tokens = tokenize(text)
    for t in _as_list(entry.get("tags", [])):
        tokens |= tokenize(str(t))
    return tokens


def match_count(entry, query_tokens):
    """Query words found in the entry's text, summary or tags."""
    return len(query_tokens & _entry_tokens(entry))


def _shared_tokens(entries):
    """Words that most entries of the fabric contain.

    A word every entry has ("servidor" in a fabric about servers) cannot say
    which entry answers the query, so a match on it is not evidence. A word is
    shared when it appears in at least two entries and in at least three
    quarters of them (count * 4 >= len(entries) * 3). The old strict majority
    (count * 2 > len(entries)) flipped on a single added entry: "dados" in two
    of three entries was shared, in two of four it was not. With a single
    entry there is nothing to tell apart, so nothing is shared.
    """
    counts = {}
    for entry in entries:
        for token in _entry_tokens(entry):
            counts[token] = counts.get(token, 0) + 1
    return {token for token, count in counts.items() if count >= 2 and count * 4 >= len(entries) * 3}


def is_relevant(entry, query_tokens, shared_tokens=None):
    """True when enough of the query's words are evidence for this entry.

    ``shared_tokens`` are the words most entries of the fabric contain (see
    ``_shared_tokens``); they are not evidence either, and neither are the
    common and instruction words.
    """
    if not query_tokens:
        return False
    needed = MIN_MATCHES_SHORT if len(query_tokens) <= 3 else MIN_MATCHES_LONG
    matched = (query_tokens & _entry_tokens(entry)) - COMMON_WORDS - INSTRUCTION_WORDS
    if shared_tokens:
        matched -= shared_tokens
    return len(matched) >= needed


def _ngrams(tokens, n):
    if len(tokens) < n:
        return set()
    return {tuple(tokens[i:i + n]) for i in range(len(tokens) - n + 1)}


def age_hours(timestamp_str):
    if not timestamp_str:
        return 9999
    try:
        ts = datetime.fromisoformat(str(timestamp_str).replace("Z", "+00:00"))
        delta = datetime.now(timezone.utc) - ts
        return max(0, delta.total_seconds() / 3600)
    except (ValueError, AttributeError):
        return 9999


def _as_list(value):
    if not value:
        return []
    if isinstance(value, list):
        return value
    return [value]


def score_entry(entry, query_tokens, agent=None, project=None, relevant_refs=None):
    summary = str(entry.get("summary", ""))
    summary_lower = summary.lower()
    body = (entry.get("_body", "") + " " + summary).lower()
    entry_tokens = tokenize(body)
    summary_tokens = tokenize(summary_lower)
    entry_type = entry.get("type", "")
    query_text = " ".join(re.findall(_WORD, " ".join(sorted(query_tokens))))
    body_text = " ".join(re.findall(_WORD, body))
    query_seq = re.findall(_WORD, query_text)
    body_seq = re.findall(_WORD, body)

    score = 0.0

    # 1. Keyword match (body + summary)
    keyword_hits = len(query_tokens & entry_tokens)
    score += keyword_hits * 5  # keywords are the primary signal

    # 1a. Summary match is higher-signal than body text alone.
    summary_hits = len(query_tokens & summary_tokens)
    score += summary_hits * 3

    # 1b. Exact phrase and n-gram matches beat loose token overlap.
    raw_query = " ".join(re.findall(_WORD, entry.get("_query", "")))
    if raw_query and raw_query in body_text:
        score += 18
    if query_seq:
        body_bigrams = _ngrams(body_seq, 2)
        query_bigrams = _ngrams(query_seq, 2)
        score += len(query_bigrams & body_bigrams) * 4
        body_trigrams = _ngrams(body_seq, 3)
        query_trigrams = _ngrams(query_seq, 3)
        score += len(query_trigrams & body_trigrams) * 7

    # 1b. Tag match (tags are high-signal metadata)
    entry_tags = _as_list(entry.get("tags", []))
    tag_tokens = set()
    for t in entry_tags:
        tag_tokens.update(re.findall(_WORD, str(t).lower()))
    tag_hits = len(query_tokens & tag_tokens)
    score += tag_hits * 4

    # 2. Same project (check project_id field first, then fallback to keyword match)
    entry_project = entry.get("project_id", entry.get("project", ""))
    if project:
        project_lower = project.lower()
        if project_lower == str(entry_project).lower():
            score += 10  # exact project_id match
        elif project_lower in body:
            score += 8   # project name in body text
        elif any(project_lower in str(t).lower() for t in entry_tags):
            score += 8   # project name in tags

    # 3. Same agent
    if agent and entry.get("agent") == agent:
        score += 5

    # 4. Recency (secondary signal, should not override keyword match)
    hours = age_hours(entry.get("timestamp"))
    if hours < 1:
        score += 4
    elif hours < 24:
        score += 3
    elif hours < 168:  # 1 week
        score += 2
    elif hours < 720:  # 1 month
        score += 1

    # 5. Tier boost (light touch)
    tier = entry.get("tier", "")
    if tier == "hot":
        score += 2
    elif tier == "warm":
        score += 1

    # 6. Type match
    if query_tokens & CODE_WORDS:
        if entry_type in ("code-session", "review", "decision"):
            score += 5
    if query_tokens & CUSTOMER_WORDS:
        if entry_type in ("resolution", "task", "decision"):
            score += 5
    if query_tokens & HANDOFF_WORDS:
        if entry_type in ("task", "review", "resolution", "code-session"):
            score += 6
        elif entry_type == "session":
            score -= 3

    # Prefer source work artifacts over generic summaries.
    if entry_type in ("task", "review", "resolution", "code-session", "research"):
        score += 2
    elif entry_type == "decision":
        score += 1
    elif entry_type == "session":
        score -= 2

    # Structured workflow fields are high-signal for handoffs and follow-ups.
    if entry.get("status") == "open":
        score += 4
    if entry.get("assigned_to"):
        score += 2

    # Reviews reference the original work's keywords, which inflates their
    # keyword score. When the query isn't asking for reviews/feedback, penalize
    # type=review so the source entry ranks higher.
    REVIEW_QUERY_WORDS = {"review", "reviewed", "feedback", "issue", "fix", "must", "should", "approve", "reject", "lgtm"}
    if entry_type == "review":
        if query_tokens & REVIEW_QUERY_WORDS:
            # query IS about reviews — boost linking fields
            if entry.get("review_of"):
                score += 5
        else:
            # query is about the work itself — reviews are secondary
            score -= 4
    elif entry.get("review_of"):
        score += 3
    if entry.get("revises"):
        score += 4

    # 7. Ref chain
    if relevant_refs:
        entry_refs = _as_list(entry.get("refs", []))
        entry_id = entry.get("id", "")
        entry_agent = entry.get("agent", "")
        entry_cycle = str(entry.get("cycle", ""))
        for ref in relevant_refs:
            if ref in entry_refs:
                score += 3
        # Check if this entry is referenced by a relevant entry
        for ref_str in relevant_refs:
            if ":" in ref_str:
                ref_agent, ref_id = ref_str.split(":", 1)
                if ref_agent == entry_agent and (ref_id == entry_id or ref_id == entry_cycle):
                    score += 3
        linked_refs = [entry.get("review_of"), entry.get("revises")]
        for ref in linked_refs:
            if ref and ref in relevant_refs:
                score += 5

    return score


def deduplicate(entries):
    seen = {}
    result = []
    for e in entries:
        body = e.get("_body", "") or ""
        key = hashlib.sha256(body.encode()).hexdigest()
        existing = seen.get(key)
        if existing:
            # Keep the newer one
            if str(e.get("timestamp", "")) > str(existing.get("timestamp", "")):
                result.remove(existing)
                result.append(e)
                seen[key] = e
        else:
            seen[key] = e
            result.append(e)
    return result


def retrieve(query, max_results=5, max_tokens=2000, agent=None, project=None):
    if not FABRIC_DIR.exists():
        return []

    # Use SQLite index instead of glob+parse
    conn = _ensure_fabric_index(FABRIC_DIR)

    rows = conn.execute("""
        SELECT entry_id, agent, type, title, summary, body, timestamp, tags,
               project, tier, status, assigned_to, refs, duplicate_of,
               mtime, file_path
        FROM fabric_index
        ORDER BY mtime DESC
    """).fetchall()

    if not rows:
        return []

    # Convert rows to entry dicts matching score_entry field names
    entries = []
    for row in rows:
        e = dict(row)
        for key in ("tags", "refs"):
            e[key] = _row_value(e.get(key))
        e["_body"] = e.pop("body", "")
        e["_file"] = e.get("file_path", "")
        eid_parts = (e.get("entry_id") or ":").split(":", 1)
        e["id"] = eid_parts[1] if len(eid_parts) > 1 else ""
        entries.append(e)

    if not entries:
        return []

    query_tokens = tokenize(query)
    query_words = re.findall(_WORD, query.lower())
    normalized_query = " ".join(query_words)
    for e in entries:
        e["_query"] = normalized_query

    # First pass: score without ref chain
    scored = [(score_entry(e, query_tokens, agent, project), e) for e in entries]

    # Collect refs from top-scoring entries for ref chain boost
    scored.sort(key=lambda x: x[0], reverse=True)
    top_refs = set()
    for score, e in scored[:10]:
        if score > 0:
            refs = e.get("refs", [])
            if isinstance(refs, str):
                refs = [refs]
            top_refs.update(refs)
            eid = e.get("id", "")
            eagent = e.get("agent", "")
            if eid:
                top_refs.add(f"{eagent}:{eid}")

    # Second pass: rescore with ref chain
    if top_refs:
        scored = [(score_entry(e, query_tokens, agent, project, top_refs), e) for e in entries]
        scored.sort(key=lambda x: x[0], reverse=True)

    # Keep only entries that share the query's words (see is_relevant).
    shared_tokens = _shared_tokens(entries)
    scored = [(s, e) for s, e in scored if s > 0 and is_relevant(e, query_tokens, shared_tokens)]

    # Deduplicate
    deduped_entries = deduplicate([e for _, e in scored])
    # Reattach scores
    score_map = {id(e): s for s, e in scored}
    # Rebuild scored list preserving dedup order
    final = []
    for e in deduped_entries:
        # Find the score for this entry
        for s, orig in scored:
            if orig is e:
                final.append((s, e))
                break
    final.sort(key=lambda x: x[0], reverse=True)

    # Apply max_results
    final = final[:max_results]

    # Apply token budget (always enforced, including first entry)
    budget = max_tokens
    result = []
    for score, e in final:
        content = e.get("_full", "")
        tokens = len(content) // 4
        if tokens > budget:
            continue  # skip oversized entries, try next
        budget -= tokens
        result.append((score, e))

    return result


def format_results(results):
    lines = []
    for score, e in results:
        lines.append(f"# relevance: {score:.0f} | {e.get('agent','')} | {e.get('platform','')} | {e.get('type','')}")
        lines.append(e.get("_full", "").strip())
        lines.append("---")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Smart fabric retrieval")
    parser.add_argument("query", help="Search query or current task description")
    parser.add_argument("--max-results", type=int, default=5, help="Maximum entries to return")
    parser.add_argument("--max-tokens", type=int, default=2000, help="Token budget (chars/4)")
    parser.add_argument("--agent", default=None, help="Boost entries from this agent")
    parser.add_argument("--project", default=None, help="Boost entries from this project")
    parser.add_argument("--fabric-dir", default=None, help="Override fabric directory")
    args = parser.parse_args()

    global FABRIC_DIR
    if args.fabric_dir:
        FABRIC_DIR = Path(args.fabric_dir)

    results = retrieve(args.query, args.max_results, args.max_tokens, args.agent, args.project)

    if not results:
        print("no relevant entries found")
        sys.exit(0)

    print(format_results(results))


if __name__ == "__main__":
    main()
