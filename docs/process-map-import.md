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
- The report is JSON on stdout. A refusal prints `{"refused": "..."}`, names the
  file and field, never prints file content, and exits 1.

Map files hold an organization's own names. Keep them outside this repository
and the image; supply them at run time.
