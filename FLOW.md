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