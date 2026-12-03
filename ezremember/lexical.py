import re
from unicodedata import normalize

import jieba


IDENTIFIER = re.compile(r"[^\W_]+(?:[._:/-]+[^\W_]+)*")
WORD = re.compile(r"[^\W_]+")
HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
HAN_RUN = re.compile(f"({HAN.pattern}+)")
TOKENIZER = jieba.Tokenizer()


def initialize_lexical(root):
    with TOKENIZER.lock:
        if not TOKENIZER.initialized:
            TOKENIZER.tmp_dir = str(root)
            TOKENIZER.cache_file = f"jieba-{jieba.__version__}.cache"
            TOKENIZER.initialize()


def normalized(text):
    return " ".join(normalize("NFKC", text).casefold().split())


def search_terms(text):
    # 保留原始标识符，也索引 camelCase、下划线和点号等分隔出的词。
    original = normalize("NFKC", text)
    terms = set()
    for index, segment in enumerate(HAN_RUN.split(original)):
        if index % 2:
            terms.update(TOKENIZER.cut_for_search(segment, HMM=False))
        else:
            for identifier in IDENTIFIER.findall(segment):
                parts = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", identifier)
                terms.add(identifier.casefold())
                terms.update(word.casefold() for word in WORD.findall(parts))
    if len(normalized(text)) > 1:
        terms = {term for term in terms if not (len(term) == 1 and HAN.fullmatch(term))}
    return sorted(terms)


def index_revision(db, revision, body, contexts, decision_key):
    fields = [("body", body), *(("contexts", label) for label in contexts)]
    if decision_key:
        fields.append(("decision_key", decision_key))
    with db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO revision_search_fields VALUES (%s, %s, %s, %s, %s)",
            [(revision, position, field, normalized(content), search_terms(content))
             for position, (field, content) in enumerate(fields)],
        )


def backfill_search(db):
    with db.cursor("lexical_backfill") as cursor:
        cursor.execute("""
            SELECT r.id, r.body, r.contexts, m.decision_key
            FROM revisions r JOIN memories m ON m.id = r.memory_id
            WHERE NOT EXISTS (
                SELECT 1 FROM revision_search_fields f WHERE f.revision = r.id AND f.position = 0
            )
        """)
        for row in cursor:
            index_revision(db, row["id"], row["body"], row["contexts"], row["decision_key"])
