# YouTube webOS Cobalt AdFree — Official Icon Feed

Automated daily repack of [RF1705/youtube-webos-cobalt-adfree](https://github.com/RF1705/youtube-webos-cobalt-adfree) (both **stable** and **beta** releases) with the official LG webOS YouTube app icons and `#ffffff` launcher tile background, published directly to GitHub Pages.

## webOS Homebrew Channel

Add this repository URL in **Homebrew Channel** on your LG TV:

```
https://smart123s.github.io/youtube-webos-cobalt-adfree/repo.json
```

## How it works

1. `.github/workflows/update-pages.yml` runs daily at 04:00 UTC (and can be triggered manually via `workflow_dispatch`).
2. `scripts/build_pages.py` checks upstream's latest stable and beta releases against the live `state.json` on GitHub Pages.
3. If either release (or the icon assets) changed, it downloads the upstream `.ipk`s, swaps in the official LG webOS icons from `assets/` and sets `"iconColor": "#ffffff"` in `appinfo.json`, verifies the webOS IPK container (`0:5000`, `0775`, BSD `ar`), and deploys `repo.json` + `.ipk`s to GitHub Pages.
