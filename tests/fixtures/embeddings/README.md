# Embedding fixtures

MiniLM (all-MiniLM-L6-v2) vectors for the semantic merge tests in
`tests/unit/cluster/test_merge_cases.py` (research 04 section 11.2, cases 4 and 7).

The build box cannot download models (Hugging Face is blocked, D-23), so the vectors are made
once on a machine with the `ml` extra and committed:

```
pip install -e ".[ml]"
python scripts/gen_embedding_fixtures.py
git add tests/fixtures/embeddings/minilm_merge_cases.json
```

Until `minilm_merge_cases.json` exists, every test marked `needs_model` is skipped
(`tests/conftest.py`). The file maps `sha1(text)` to a 384-float vector, where `text` is exactly
what the clusterer embeds: `embed_text(title_norm, snippet=None)`.
