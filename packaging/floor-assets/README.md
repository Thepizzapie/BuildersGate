# builders-gate-floor-assets

The dashboard's studio floor: the cast sprites and room paintings under
`img/`. About 8MB of decoration, so it is a separate package rather than part
of every `builders-gate` install.

```bash
pip install "builders-gate[floor]"          # from an index
pip install -e packaging/floor-assets       # from this checkout
python packaging/build_floor_assets.py      # a wheel, in dist/
```

The dashboard (`bgate_ui.app`) resolves the floor's assets in this order:
this package if it imports, then `src/bgate_ui/static/img/floor` if a
local tree has them, else the floor draws its procedural fallback.

The version tracks the main package's `pyproject.toml`; bump both together.
