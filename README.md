# Tennis value log

Private-use log for the daily tennis value scan. This branch is separate from `main`, so pushing here never deploys the site.

- `scan.py`: pricing, log, grading and record (instructions at the top of the file)
- `log.json`: every play, with its price, fair price, result and closing fair price

Plays are never edited or deleted after they are logged; grading only fills in the result.
