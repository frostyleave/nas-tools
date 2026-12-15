UPDATE "INDEXER_SITES" SET "SEARCH" = REPLACE("SEARCH", '"path": "torrents.php"', '"path": "torrents.php?view=list"') WHERE "ID" = 'audiences' AND "SEARCH" LIKE '%"path": "torrents.php"%';
