# Loading a process map from a shell

`python -m mira.registry.process_map_import FILE [FILE...] [--dry-run]`

Each file is one map in the import format that `POST /api/registry/map/import`
accepts. The command does the same load from a shell.

- It needs an import operator approved by the corpus policy, named in
  `REGISTRY_IMPORT_OPERATOR`, like the other registry commands.
- Every file is read and validated first. If any file is bad, or two files share
  one `map.key`, nothing is loaded.
- `--dry-run` runs the same import and writes nothing. The report shows
  `"mode": "dry run"`; a real load shows `"mode": "applied"`.
- A second load of the same `map.key` updates that map by job id.
- The report is one line of JSON on stdout. For each map it gives `file`,
  `mode`, `map`, `created`, `dry_run`, `file_sha256` and `counts`. It does not
  list the tickets it placed or skipped; `counts.work` gives their numbers. The
  admin route still returns those lists.
- `kept_jobs` lists jobs that the file no longer has but that still hold placed
  work, so they were not deleted: each job id and its number of tickets. All
  these lists together take at most 20 KB. `kept_jobs_omitted` is the number
  of kept jobs left out of that map's list, and 0 when the list is complete.
- A refusal prints `{"refused": "..."}`, names the
  file and field, never prints file content, and exits 1.

Map files hold an organization's own names. Keep them outside this repository
and the image; supply them at run time.
