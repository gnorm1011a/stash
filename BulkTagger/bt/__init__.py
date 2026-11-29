"""BulkTagger backend package.

Layout:
    config    paths / Stash URL
    stash     Stash GraphQL + HTTP client (timeouts, keep-alive, typed errors)
    catalog   cached tag / performer / studio catalog
    vectors   crash-safe append-only numpy vector stores
    scan      background embedding scans (phash / face / clip)
    groups    clustering (phash, face, clip) with cached linkage
    suggest   tag + performer suggestions (calibrated)
    cooccur   tag co-occurrence matrix
    pool      pool loading
    ops       apply / undo with an async worker queue
    app       HTTP routing, static files, image proxy
"""
