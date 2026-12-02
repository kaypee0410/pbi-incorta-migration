For every candidate, return {term, kind}. kind is one of abbreviation, code, domain_term, technical, ordinary_word. An ordinary English word gets kind ordinary_word and nothing else. For every other kind also return {meaning, note, evidence, confidence}. Use only the context; when unsure, say so in meaning and give low confidence.
meaning: the shortest expansion or definition (at most 8 words), no explanation. note: at most one short sentence, or empty.
evidence: at most 3 exact names from the context.
Answer each candidate on its own; do not merge two candidates into one answer. You may add phrases separately with kind 'phrase'.
