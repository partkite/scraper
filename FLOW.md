The flow is:

1. `python scraper.py` — scrapes all products, tries to embed inline. Most will get embedded, some might get skipped if the queue fills up.

2. `python -m partpilot.embeddings.generate` — runs from the `partpilot/` directory, queries `WHERE embedding IS NULL`, and backfills everything that was missed. Also rebuilds the HNSW index at the end.

So after a full rescrape, the recommended sequence is:

```bash
# from scraper/
python scraper.py --only robu.in

# then from partpilot/
python -m embeddings.generate
```

The second step is a no-op if everything was already embedded inline.

## HNSW Index After Partial Runs

If `generate.py` was run previously and the HNSW index already exists, the `CREATE INDEX IF NOT EXISTS` at the end of the script will be a no-op — meaning newly added embeddings won't be in the index. After the script finishes, run:

```sql
-- Non-blocking (safe while API is running)
REINDEX INDEX CONCURRENTLY scraped_data_embedding_hnsw_idx;

-- Or blocking (faster, use when API is down)
REINDEX INDEX scraped_data_embedding_hnsw_idx;
